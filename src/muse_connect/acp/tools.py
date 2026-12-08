"""Workspace-scoped file, shell, and web tools for ACP."""

from __future__ import annotations

import asyncio
import difflib
import fnmatch
import heapq
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from html.parser import HTMLParser
from itertools import islice
from pathlib import Path
from typing import Any

import httpx

from .background import BackgroundShellManager, _start_shell, _terminate_shell
from .security import SandboxError, SecurityPolicy

_IGNORED_DIRS = frozenset(
    {".git", "node_modules", ".venv", "__pycache__", ".mypy_cache", ".ruff_cache", "dist", "build"}
)
_REFUSE_OVERWRITE = (
    "Refusing to overwrite existing file before read_file has been called on it in this session."
)
_READ_LIMIT = 128 * 1024
_SHELL_LIMIT = 64 * 1024
_DIFF_LIMIT = 64 * 1024
_FETCH_LIMIT = 5 * 1024 * 1024
_TRUNCATED = "\n… (truncated)"


@dataclass
class ToolExecutionResult:
    ok: bool
    output: str
    diff: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class _FileChange:
    path: Path
    before: str | None
    after: str


class _BinaryFile(ValueError):
    def __init__(self, path: Path):
        super().__init__(f"Binary or non-UTF-8 file: {path.name}")


def _bounded_text(parts: Iterable[str], limit: int) -> str:
    buffer = bytearray()
    marker = _TRUNCATED.encode()
    for part in parts:
        block = part.encode("utf-8")
        remaining = limit - len(buffer)
        if len(block) > remaining:
            buffer.extend(block[:remaining])
            return buffer[: limit - len(marker)].decode("utf-8", errors="ignore") + _TRUNCATED
        buffer.extend(block)
    return buffer.decode("utf-8")


def _require_file(path: Path) -> None:
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError(f"Expected a regular file: {path.name}")


def _text_lines(path: Path) -> Iterator[str]:
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if "\0" in line:
                    raise _BinaryFile(path)
                yield line.removesuffix("\n")
    except UnicodeDecodeError as exc:
        raise _BinaryFile(path) from exc


def _file_content(path: Path) -> str:
    _require_file(path)
    try:
        content = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _BinaryFile(path) from exc
    if "\0" in content:
        raise _BinaryFile(path)
    return content


def _atomic_write(change: _FileChange) -> None:
    path = change.path
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".muse-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(change.after.encode("utf-8"))
        if change.before is not None and os.name != "nt":
            temporary.chmod(stat.S_IMODE(path.stat().st_mode))
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _text_arg(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string.")
    return value


def _edit_content(text: str, old_text: Any, new_text: Any, edits: Any, replace_all: bool) -> str:
    if not isinstance(replace_all, bool):
        raise ValueError("replace_all must be a boolean.")
    if edits is None:
        edits = [{"old_text": old_text, "new_text": new_text}]
    elif old_text is not None or new_text is not None:
        raise ValueError("Provide either edits or a single old_text and new_text.")
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits must be a non-empty list.")
    for number, edit in enumerate(edits, 1):
        if not isinstance(edit, dict):
            raise ValueError(f"Edit {number} must be an object with old_text and new_text.")
        old = _text_arg(edit.get("old_text"), f"Edit {number} old_text")
        new = _text_arg(edit.get("new_text"), f"Edit {number} new_text")
        if not old:
            raise ValueError(f"Edit {number}: old_text must not be empty.")
        start = text.find(old)
        if start < 0:
            raise ValueError(f"Edit {number}: old_text was not found.")
        if not replace_all and text.find(old, start + 1) >= 0:
            raise ValueError(
                f"Edit {number}: old_text matches more than once; use a more specific match or replace_all."
            )
        text = text.replace(old, new, -1 if replace_all else 1)
    return text


def _glob_matcher(pattern: str, *, basename: bool = False) -> Callable[[Path], bool]:
    pattern = pattern.replace("\\", "/").removeprefix("./")
    components = pattern.split("/")
    if not pattern or Path(pattern).is_absolute() or ".." in components:
        raise ValueError("Glob must be a non-empty relative pattern within its search path.")
    if basename and len(components) == 1:
        return lambda path: fnmatch.fnmatch(path.name, pattern)

    def matches(path: Path) -> bool:
        parts = path.parts
        positions = {0}
        for component in components:
            if component == "**":
                positions = set(range(min(positions), len(parts) + 1))
            else:
                positions = {
                    index + 1
                    for index in positions
                    if index < len(parts) and fnmatch.fnmatch(parts[index], component)
                }
            if not positions:
                return False
        return len(parts) in positions

    return matches


class _ReadableHTML(HTMLParser):
    _BLOCKS = frozenset(
        {
            "article",
            "br",
            "div",
            "footer",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "header",
            "hr",
            "li",
            "main",
            "p",
            "pre",
            "section",
            "table",
            "td",
            "th",
            "title",
            "tr",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._hidden = ""
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._hidden = tag
        elif not self._hidden and tag in self._BLOCKS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._hidden == tag:
            self._hidden = ""
        elif not self._hidden and tag in self._BLOCKS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self._parts.append(re.sub(r"\s+", " ", data))

    def text(self) -> str:
        return "\n".join(line.strip() for line in "".join(self._parts).splitlines() if line.strip())


class LocalToolbox:
    def __init__(
        self,
        workspace_root: Path,
        policy: SecurityPolicy,
        bg_shells: BackgroundShellManager,
        *,
        proxy: str | None = None,
    ):
        self.workspace_root = policy.resolve_path(str(workspace_root.resolve()))
        self.policy = policy
        self.bg_shells = bg_shells
        self.proxy = proxy
        self.read_files: set[Path] = set()
        self.modified_files: list[str] = []
        self._readers = {
            "list_files": self._list_files,
            "read_file": self._read_file,
            "search_files": self._search_files,
            "glob_files": self._glob_files,
        }

    def _display_path(self, path: Path) -> str:
        if path.is_relative_to(self.workspace_root):
            return path.relative_to(self.workspace_root).as_posix()
        return path.as_posix()

    def _walk(
        self, root: Path, *, max_depth: int | None = None, include_hidden: bool = True
    ) -> Iterator[tuple[Path, Path, os.stat_result]]:
        def visit(directory: Path, ancestors: set[Path], depth: int):
            if max_depth is not None and depth >= max_depth:
                return
            try:
                entries = sorted(
                    directory.iterdir(), key=lambda path: (path.name.casefold(), path.name)
                )
            except OSError:
                if depth == 0:
                    raise
                return
            for entry in entries:
                if not include_hidden and entry.name.startswith("."):
                    continue
                try:
                    target = self.policy.resolve_path(str(entry))
                    info = target.stat()
                except (OSError, RuntimeError):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if (
                        entry.name.casefold() in _IGNORED_DIRS
                        or target.name.casefold() in _IGNORED_DIRS
                    ):
                        continue
                    yield entry, target, info
                    if target not in ancestors:
                        yield from visit(entry, ancestors | {target}, depth + 1)
                elif stat.S_ISREG(info.st_mode):
                    yield entry, target, info

        yield from visit(root, {root}, 0)

    def _list_files(
        self, path: str = ".", max_depth: int = 3, include_hidden: bool = False
    ) -> ToolExecutionResult:
        root = self.policy.resolve_path(path)
        if not root.is_dir():
            _require_file(root)
            return ToolExecutionResult(True, self._display_path(root))
        entries = [
            self._display_path(entry) + ("/" if stat.S_ISDIR(info.st_mode) else "")
            for entry, _, info in islice(
                self._walk(root, max_depth=max_depth, include_hidden=include_hidden), 501
            )
        ]
        if len(entries) > 500:
            entries[500:] = ["… (listing truncated)"]
        return ToolExecutionResult(True, "\n".join(entries) or "No visible entries.")

    def _read_file(
        self, path: str, start_line: int = 1, end_line: int = 400
    ) -> ToolExecutionResult:
        target = self.policy.resolve_path(path)
        _require_file(target)
        if start_line < 1 or end_line < start_line:
            raise ValueError("Line range must satisfy 1 <= start_line <= end_line.")
        with closing(_text_lines(target)) as lines:
            output = _bounded_text(
                (
                    self.policy.redact_secrets(f"{number}: {line}\n")
                    for number, line in enumerate(
                        islice(lines, start_line - 1, end_line), start_line
                    )
                ),
                _READ_LIMIT,
            )
        self.read_files.add(target)
        return ToolExecutionResult(True, output.removesuffix("\n"))

    def _search_files(
        self,
        query: str,
        path: str = ".",
        glob: str | None = None,
        case_sensitive: bool = False,
        regex: bool = False,
        max_results: int = 50,
    ) -> ToolExecutionResult:
        if not query:
            raise ValueError("Search query must not be empty.")
        root = self.policy.resolve_path(path)
        info = root.stat()
        is_dir = stat.S_ISDIR(info.st_mode)
        if not is_dir:
            _require_file(root)
        matches_path = _glob_matcher(glob, basename=True) if glob is not None else lambda _: True
        if regex:
            search = re.compile(query, 0 if case_sensitive else re.IGNORECASE).search
        elif case_sensitive:
            search = lambda line: query in line  # noqa: E731
        else:
            folded_query = query.casefold()
            search = lambda line: folded_query in line.casefold()  # noqa: E731
        paths = self._walk(root) if is_dir else iter([(root, root, info)])

        def hits() -> Iterator[str]:
            count = 0
            for entry, target, item in paths:
                relative = entry.relative_to(root) if is_dir else Path(entry.name)
                if not stat.S_ISREG(item.st_mode) or not matches_path(relative):
                    continue
                file_hits: list[str] = []
                try:
                    with closing(_text_lines(target)) as lines:
                        for line_number, line in enumerate(lines, 1):
                            if search(line):
                                file_hits.append(
                                    f"{self._display_path(entry)}:{line_number}: {line[:2000]}\n"
                                )
                                if count + len(file_hits) >= max_results:
                                    break
                except (OSError, _BinaryFile):
                    continue
                yield from file_hits
                count += len(file_hits)
                if count >= max_results:
                    break

        output = _bounded_text(hits(), _READ_LIMIT).removesuffix("\n") if max_results > 0 else ""
        return ToolExecutionResult(True, output or "No matches.")

    def _glob_files(self, pattern: str, path: str = ".") -> ToolExecutionResult:
        root = self.policy.resolve_path(path)
        if not root.is_dir():
            raise ValueError(f"Expected a directory: {path}")
        matches = _glob_matcher(pattern)
        candidates = (
            (-info.st_mtime_ns, self._display_path(entry))
            for entry, _, info in self._walk(root)
            if stat.S_ISREG(info.st_mode) and matches(entry.relative_to(root))
        )
        output = "\n".join(name for _, name in heapq.nsmallest(200, candidates))
        return ToolExecutionResult(True, output or "No matches.")

    def _prepare_change(
        self, tool_name: str, args: dict[str, Any], *, require_read: bool
    ) -> _FileChange:
        path = self.policy.resolve_path(args["path"])
        if tool_name == "write_file":
            after = _text_arg(args["content"], "content")
            before = None
            if path.exists():
                if require_read and path not in self.read_files:
                    raise SandboxError(_REFUSE_OVERWRITE)
                before = _file_content(path)
        else:
            before = _file_content(path)
            after = _edit_content(
                before,
                args.get("old_text"),
                args.get("new_text"),
                args.get("edits"),
                args.get("replace_all", False),
            )
        return _FileChange(path, before, after)

    def _diff(self, change: _FileChange) -> str:
        path = self._display_path(change.path)
        before = f"a/{path}" if change.before is not None else "/dev/null"
        after = f"b/{path}"
        if change.before is None and not change.after:
            return self.policy.redact_secrets(f"--- {before}\n+++ {after}\n")
        lines = difflib.unified_diff(
            (change.before or "").splitlines(keepends=True),
            change.after.splitlines(keepends=True),
            fromfile=before,
            tofile=after,
        )
        return _bounded_text(
            (
                self.policy.redact_secrets(
                    line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                )
                for line in lines
            ),
            _DIFF_LIMIT,
        )

    def preview_diff(self, tool_name: str, args: dict[str, Any]) -> str | None:
        if tool_name not in {"write_file", "edit_file"}:
            return None
        try:
            return self._diff(self._prepare_change(tool_name, args, require_read=False))
        except (KeyError, OSError, TypeError, ValueError, RuntimeError):
            return None

    def _change_file(self, tool_name: str, args: dict[str, Any]) -> ToolExecutionResult:
        change = self._prepare_change(tool_name, args, require_read=True)
        name = self._display_path(change.path)
        if change.before == change.after:
            return ToolExecutionResult(True, f"No changes to {name}.", diff="")
        diff = self._diff(change)
        _atomic_write(change)
        if tool_name == "write_file":
            self.read_files.add(change.path)
        if name not in self.modified_files:
            self.modified_files.append(name)
        action = "Wrote" if tool_name == "write_file" else "Edited"
        return ToolExecutionResult(
            True, f"{action} {name}.", diff, {"path": self.policy.redact_secrets(name)}
        )

    async def _run_shell(
        self,
        command: str,
        cwd: str | None = None,
        timeout_sec: float = 120,
        background: bool = False,
    ) -> ToolExecutionResult:
        if not _text_arg(command, "command").strip():
            raise ValueError("Shell command must not be empty.")
        directory = self.policy.resolve_path(cwd) if cwd is not None else self.workspace_root
        if background:
            shell_id = await self.bg_shells.spawn(command, directory)
            return ToolExecutionResult(
                True,
                f"Started background shell {shell_id}.",
                metadata={"shell_id": shell_id, "running": True},
            )
        timeout = min(600.0, float(timeout_sec))
        if timeout <= 0:
            raise ValueError("timeout_sec must be positive.")
        process = await _start_shell(command, directory)
        buffer = bytearray()
        truncated = False

        async def capture() -> int:
            nonlocal truncated
            assert process.stdout is not None
            while block := await process.stdout.read(16 * 1024):
                remaining = _SHELL_LIMIT - len(buffer)
                buffer.extend(block[:remaining])
                truncated |= len(block) > remaining
            return await process.wait()

        reader = asyncio.create_task(capture(), name="acp-shell-output")
        timed_out = False
        try:
            code = await asyncio.wait_for(asyncio.shield(reader), timeout)
        except (TimeoutError, asyncio.CancelledError, OSError) as exc:
            try:
                await _terminate_shell(process)
            finally:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
            if not isinstance(exc, TimeoutError):
                raise
            timed_out = True
            code = process.returncode
        header = f"Exit code: {code}"
        if timed_out:
            header = f"Shell timed out after {timeout:g} seconds. {header}"
        output = _bounded_text(
            (
                self.policy.redact_secrets(
                    header + "\n" + buffer.decode("utf-8", errors="replace")
                ),
                _TRUNCATED if truncated else "",
            ),
            _SHELL_LIMIT,
        )
        return ToolExecutionResult(
            code == 0 and not timed_out,
            output.removesuffix("\n"),
            metadata={"exit_code": code, "timed_out": timed_out},
        )

    async def _shell_output(
        self, shell_id: str, wait_sec: float = 0.0, limit_chars: int = 8000
    ) -> ToolExecutionResult:
        status = await self.bg_shells.read_output(
            shell_id, wait_sec=wait_sec, limit_chars=limit_chars
        )
        return ToolExecutionResult(True, status.pop("output"), metadata=status)

    async def _kill_shell(self, shell_id: str) -> ToolExecutionResult:
        status = await self.bg_shells.kill(shell_id)
        message = (
            f"Terminated {shell_id}." if status["killed"] else f"{shell_id} has already exited."
        )
        return ToolExecutionResult(True, message, metadata=status)

    async def _fetch(self, url: str, max_chars: int = 20000) -> ToolExecutionResult:
        max_chars = max(0, max_chars)

        async def validate(target: str) -> None:
            valid, reason = await asyncio.to_thread(self.policy.validate_fetch_url, target)
            if not valid:
                raise SandboxError(reason)

        await validate(url)
        first_request = True

        async def validate_request(request: httpx.Request) -> None:
            # HTTPX invokes request hooks before sending each redirect hop, not
            # just after the destination has already received a request.
            nonlocal first_request
            if first_request:
                first_request = False
                if str(request.url) == url:
                    return
            await validate(str(request.url))

        async with (
            httpx.AsyncClient(
                proxy=self.proxy,
                trust_env=False,
                follow_redirects=True,
                timeout=30.0,
                event_hooks={"request": [validate_request]},
            ) as client,
            client.stream("GET", url) as response,
        ):
            response.raise_for_status()
            content_type = (
                response.headers.get("content-type", "").partition(";")[0].strip().lower()
            )
            if content_type and not (
                content_type.startswith("text/")
                or content_type in {"application/xhtml+xml", "application/xml", "application/json"}
                or content_type.endswith(("+json", "+xml"))
            ):
                raise ValueError(f"Unsupported response type for text fetch: {content_type}")
            data = bytearray()
            async for block in response.aiter_bytes(chunk_size=64 * 1024):
                data.extend(block[: _FETCH_LIMIT - len(data)])
                if len(data) >= _FETCH_LIMIT:
                    break
            text = data.decode(response.encoding or "utf-8", errors="replace")
            if content_type in {"text/html", "application/xhtml+xml"} or (
                not content_type and text.lstrip().startswith("<")
            ):
                parser = _ReadableHTML()
                parser.feed(text)
                parser.close()
                text = parser.text()
            final_url = self.policy.redact_secrets(str(response.url))
        return ToolExecutionResult(
            True, self.policy.redact_secrets(text)[:max_chars], metadata={"url": final_url}
        )

    async def execute(self, tool_name: str, args: dict[str, Any]) -> ToolExecutionResult:
        """Execute a call after the session has applied its approval decision."""
        try:
            if tool_name in self._readers:
                result = await asyncio.to_thread(self._readers[tool_name], **args)
            elif tool_name in {"write_file", "edit_file"}:
                result = self._change_file(tool_name, args)
            elif tool_name == "run_shell":
                result = await self._run_shell(**args)
            elif tool_name == "shell_output":
                result = await self._shell_output(**args)
            elif tool_name == "kill_shell":
                result = await self._kill_shell(**args)
            elif tool_name == "web_fetch":
                result = await self._fetch(**args)
            else:
                result = ToolExecutionResult(False, f"Unknown local tool: {tool_name}")
        except KeyError as exc:
            detail = str(exc.args[0])
            result = ToolExecutionResult(
                False,
                detail
                if detail.startswith("Unknown shell ID:")
                else f"Missing required argument: {detail}",
            )
        except (
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            httpx.HTTPError,
            httpx.InvalidURL,
            re.error,
        ) as exc:
            result = ToolExecutionResult(False, str(exc) or type(exc).__name__)
        result.output = self.policy.redact_secrets(result.output)
        return result
