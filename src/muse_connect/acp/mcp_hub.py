"""Connect the MCP servers supplied by an ACP client and expose their tools."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from .security import _redact_secrets
from .tools import ToolExecutionResult

if TYPE_CHECKING:
    from muse_connect.proxy import ProxyManager


@dataclass
class McpToolDescriptor:
    qualified_name: str
    server_name: str
    tool_name: str
    description: str
    input_schema: dict[str, Any]
    read_only_hint: bool


@dataclass
class _Server:
    name: str
    transport: str
    namespace: str
    config: dict[str, Any] = field(default_factory=dict)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    session: ClientSession | None = None
    tools: dict[str, McpToolDescriptor] = field(default_factory=dict)
    error: str | None = None
    reconnect_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.transport,
            "connected": self.session is not None,
            "tool_count": len(self.tools) if self.session is not None else 0,
            "error": self.error,
        }


def _string_map(value: Any, field_name: str) -> dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, dict):
        pairs = value.items()
    elif isinstance(value, list) and all(isinstance(pair, dict) for pair in value):
        pairs = ((pair.get("name"), pair.get("value")) for pair in value)
    else:
        raise ValueError(f"MCP {field_name} must be a mapping or a list of name/value entries.")
    result: dict[str, str] = {}
    for name, item in pairs:
        if not isinstance(name, str) or not isinstance(item, str) or not name:
            raise ValueError(f"MCP {field_name} entries require a string name and value.")
        result[name] = item
    return result


def _is_loopback(host: str) -> bool:
    if host.lower().rstrip(".") == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def _identifier(name: str, fallback: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_") or fallback


def _unique(preferred: str, taken: set[str]) -> str:
    name = preferred
    suffix = 2
    while name in taken:
        name = f"{preferred}_{suffix}"
        suffix += 1
    return name


def _error_detail(error: BaseException) -> str:
    if isinstance(error, BaseExceptionGroup):
        return "; ".join(_error_detail(exc) for exc in error.exceptions)
    return _redact_secrets(str(error) or type(error).__name__)


def _format_result(result: types.CallToolResult) -> str:
    parts: list[str] = []
    included_structure = False
    for item in result.content:
        if isinstance(item, types.TextContent):
            parts.append(item.text)
            if result.structuredContent is not None and item.text.lstrip().startswith("{"):
                with suppress(ValueError, RecursionError):
                    included_structure |= json.loads(item.text) == result.structuredContent
        elif isinstance(item, types.EmbeddedResource):
            resource = item.resource
            parts.append(
                resource.text
                if isinstance(resource, types.TextResourceContents)
                else f"[Binary resource: {resource.uri}]"
            )
        elif isinstance(item, types.ResourceLink):
            parts.append(f"{item.name}: {item.uri}")
        elif isinstance(item, types.ImageContent | types.AudioContent):
            parts.append(f"[{item.type}: {item.mimeType}]")
    if result.structuredContent is not None and not included_structure:
        parts.append(json.dumps(result.structuredContent, ensure_ascii=False, indent=2))
    output = "\n".join(parts)
    return _redact_secrets(output or ("MCP tool reported an error." if result.isError else ""))


class McpHub:
    def __init__(
        self,
        *,
        connect_timeout_sec: float = 15.0,
        call_timeout_sec: float = 120.0,
        proxy_manager: ProxyManager | None = None,
    ):
        self._connect_timeout_sec = connect_timeout_sec
        self._call_timeout_sec = call_timeout_sec
        self._proxy_manager = proxy_manager
        self._servers: dict[str, _Server] = {}
        self._lifecycle = asyncio.Lock()

    async def _open_session(
        self, stack: AsyncExitStack, transport: str, config: dict[str, Any]
    ) -> ClientSession:
        if transport == "stdio":
            command = config.get("command")
            args = config.get("args", [])
            if not isinstance(command, str) or not command.strip():
                raise ValueError("A stdio MCP server requires a command.")
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                raise ValueError("MCP args must be a list of strings.")
            parameters = StdioServerParameters(
                command=command, args=args, env=_string_map(config.get("env"), "env")
            )
            read, write = await stack.enter_async_context(stdio_client(parameters))
        elif transport in {"http", "sse"}:
            url = config.get("url")
            if not isinstance(url, str):
                raise ValueError("An HTTP or SSE MCP server requires a URL.")
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError(
                    "An HTTP or SSE MCP server requires an HTTP(S) URL with a hostname."
                )
            headers = _string_map(config.get("headers"), "headers")
            extra_client: dict[str, Any] = {}
            if self._proxy_manager is not None:
                extra_client["proxy"] = self._proxy_manager.resolve("muse", target_url=url)
                trust_env = False
            else:
                trust_env = not _is_loopback(parsed.hostname)
            if transport == "http":
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        headers=headers,
                        timeout=httpx.Timeout(30.0, read=300.0),
                        trust_env=trust_env,
                        **extra_client,
                    )
                )
                read, write, _ = await stack.enter_async_context(
                    streamable_http_client(url, http_client=client)
                )
            else:

                def client_factory(headers=None, timeout=None, auth=None):
                    return httpx.AsyncClient(
                        headers=headers,
                        timeout=timeout,
                        auth=auth,
                        trust_env=trust_env,
                        **extra_client,
                    )

                read, write = await stack.enter_async_context(
                    sse_client(
                        url,
                        headers=headers,
                        httpx_client_factory=client_factory,
                    )
                )
        else:
            raise ValueError(f"Unsupported MCP transport: {transport}")
        return await stack.enter_async_context(ClientSession(read, write))

    async def _run_server(self, server: _Server, config: dict[str, Any]) -> None:
        # The SDK's transport and ClientSession both enter AnyIO cancel scopes.
        # This task owns their entire lifetime across ACP connect/call/close requests.
        try:
            async with AsyncExitStack() as stack:
                session = await self._open_session(stack, server.transport, config)
                initialize = await session.initialize()
                if initialize.capabilities.tools is not None:
                    await self._discover_tools(server, session)
                if not server.stop.is_set():
                    server.session = session
                    server.ready.set()
                    await server.stop.wait()
        except Exception as exc:
            if not server.stop.is_set():
                server.error = _error_detail(exc)
        finally:
            server.session = None
            if not server.stop.is_set() and server.error is None:
                server.error = "MCP server disconnected."
            server.ready.set()

    async def _discover_tools(self, server: _Server, session: ClientSession) -> None:
        params = None
        seen_cursors: set[str] = set()
        names: set[str] = set()
        while True:
            result = await session.list_tools(params=params)
            for tool in result.tools:
                name = _unique(_identifier(tool.name, "tool"), names)
                names.add(name)
                qualified = f"mcp__{server.namespace}__{name}"
                server.tools[qualified] = McpToolDescriptor(
                    qualified,
                    server.name,
                    tool.name,
                    tool.description or "",
                    tool.inputSchema,
                    tool.annotations is not None and tool.annotations.readOnlyHint is True,
                )
            if not result.nextCursor:
                break
            if result.nextCursor in seen_cursors:
                raise ValueError("MCP server repeated a tools/list cursor.")
            seen_cursors.add(result.nextCursor)
            params = types.PaginatedRequestParams(cursor=result.nextCursor)

    async def _wait_ready(self, server: _Server) -> None:
        if server.task is None:
            return
        try:
            await asyncio.wait_for(server.ready.wait(), timeout=self._connect_timeout_sec)
        except (TimeoutError, asyncio.CancelledError) as exc:
            server.stop.set()
            server.task.cancel()
            if isinstance(exc, asyncio.CancelledError):
                raise
            server.error = (
                f"MCP connection timed out after {self._connect_timeout_sec:g} seconds."
            )

    async def connect_servers(
        self, server_configs: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        requested: list[str] = []
        pending: list[_Server] = []
        async with self._lifecycle:
            for index, config in enumerate(server_configs, 1):
                if not isinstance(config, dict):
                    config = {}
                name = config.get("name")
                named = isinstance(name, str) and bool(name.strip())
                name = name if named else f"server_{index}"
                requested.append(name)
                previous = self._servers.get(name)
                if previous is not None and previous.task is not None and not previous.task.done():
                    continue
                taken = {server.namespace for key, server in self._servers.items() if key != name}
                transport = str(config.get("type", "stdio"))
                server = self._servers[name] = _Server(
                    name,
                    transport,
                    _unique(_identifier(name, "server"), taken),
                    dict(config),
                )
                if not named:
                    server.error = "An MCP server requires a name."
                    continue
                server.task = asyncio.create_task(
                    self._run_server(server, config), name=f"acp-mcp-{server.namespace}"
                )
                pending.append(server)
            if pending:
                await asyncio.gather(*(self._wait_ready(server) for server in pending))
            return {name: self._servers[name].status() for name in requested}

    def list_tools(self) -> list[McpToolDescriptor]:
        return [
            tool
            for server in self._servers.values()
            if server.session is not None
            for tool in server.tools.values()
        ]

    def status_summary(self) -> list[dict[str, Any]]:
        return [server.status() for server in self._servers.values()]

    def _lookup(self, qualified_name: str) -> tuple[ClientSession, McpToolDescriptor] | None:
        for server in self._servers.values():
            if server.session is not None and qualified_name in server.tools:
                return server.session, server.tools[qualified_name]
        return None

    def _lookup_server(self, qualified_name: str) -> tuple[_Server, McpToolDescriptor] | None:
        for server in self._servers.values():
            if qualified_name in server.tools:
                return server, server.tools[qualified_name]
        return None

    def is_read_only(self, qualified_name: str) -> bool:
        tool = self._lookup(qualified_name)
        return tool is not None and tool[1].read_only_hint

    async def _call_once(
        self, server: _Server, descriptor: McpToolDescriptor, arguments: dict[str, Any]
    ) -> ToolExecutionResult:
        session = server.session
        if session is None:
            raise ConnectionError("MCP server disconnected.")
        async with asyncio.timeout(self._call_timeout_sec):
            result = await session.call_tool(descriptor.tool_name, arguments=arguments)
        return ToolExecutionResult(not result.isError, _format_result(result))

    async def _reconnect(
        self, server: _Server, failed_session: ClientSession | None
    ) -> bool:
        async with server.reconnect_lock:
            if server.session is not None and server.session is not failed_session:
                return True
            old_task = server.task
            server.stop.set()
            if old_task is not None and not old_task.done():
                old_task.cancel()
            if old_task is not None:
                await asyncio.gather(old_task, return_exceptions=True)
            server.stop = asyncio.Event()
            server.ready = asyncio.Event()
            server.session = None
            server.error = None
            server.tools.clear()
            if not server.config:
                server.error = "MCP server configuration is unavailable."
                return False
            server.task = asyncio.create_task(
                self._run_server(server, server.config),
                name=f"acp-mcp-{server.namespace}",
            )
            await self._wait_ready(server)
            return server.session is not None

    async def call_tool(
        self, qualified_name: str, arguments: dict[str, Any]
    ) -> ToolExecutionResult:
        match = self._lookup_server(qualified_name)
        if match is None:
            return ToolExecutionResult(
                False, _redact_secrets(f"Unknown or unavailable MCP tool: {qualified_name}")
            )
        server, descriptor = match
        if server.session is None and not await self._reconnect(server, None):
            return ToolExecutionResult(
                False, server.error or "Unknown or unavailable MCP tool: " + qualified_name
            )
        session = server.session
        try:
            return await self._call_once(server, descriptor, arguments)
        except TimeoutError:
            return ToolExecutionResult(
                False, f"MCP tool call timed out after {self._call_timeout_sec:g} seconds."
            )
        except Exception as exc:
            if await self._reconnect(server, session):
                retry_descriptor = server.tools.get(qualified_name, descriptor)
                try:
                    return await self._call_once(server, retry_descriptor, arguments)
                except TimeoutError:
                    return ToolExecutionResult(
                        False,
                        f"MCP tool call timed out after {self._call_timeout_sec:g} seconds.",
                    )
                except Exception as retry_exc:
                    return ToolExecutionResult(False, _error_detail(retry_exc))
            return ToolExecutionResult(False, _error_detail(exc))

    async def close(self) -> None:
        async with self._lifecycle:
            for server in self._servers.values():
                server.stop.set()
            await asyncio.gather(
                *(server.task for server in self._servers.values() if server.task is not None),
                return_exceptions=True,
            )
            self._servers.clear()
