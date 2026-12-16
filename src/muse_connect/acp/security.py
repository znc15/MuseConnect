"""Workspace path, tool approval, and outbound URL checks for ACP."""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import socket
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

ApprovalMode = Literal["ask", "read_only", "auto"]

_READ_TOOLS = frozenset({"list_files", "read_file", "search_files", "glob_files", "shell_output"})
_WRITE_TOOLS = frozenset({"write_file", "edit_file", "kill_shell"})
_READ_COMMANDS = frozenset(
    {
        "ls",
        "dir",
        "cat",
        "type",
        "head",
        "tail",
        "wc",
        "grep",
        "rg",
        "find",
        "pwd",
        "echo",
        "which",
        "where",
        "whoami",
        "uname",
        "stat",
        "file",
        "tree",
    }
)
_VERSION_COMMANDS = frozenset({"python", "python3", "node", "npm", "uv", "cargo", "go", "rustc"})
_SHELL_OPERATORS = re.compile(r"[|;&><`\r\n\x00]|\$\(")
_POSIX_EXPANSION = re.compile(r"\$[\w{[?@#!*$-]")
_CMD_EXPANSION = re.compile(r"\^|%[^%]+%|![^!]+!")
_FIND_MUTATIONS = frozenset(
    {"-exec", "-execdir", "-delete", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
)
_GIT_REF_QUERIES = ("--contains", "--no-contains", "--merged", "--no-merged", "--points-at")
_SYSTEM_MANAGERS = frozenset({"brew", "apt", "apt-get", "yum", "dnf", "choco", "winget", "scoop"})
_FAKE_IP = ipaddress.IPv4Network("198.18.0.0/15")
_SECRET_PATTERNS = (
    (
        re.compile(
            r"(\bhatch_sess[ \t]*=[ \t]*)"
            r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s;\"',&]+)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(\b[A-Za-z0-9_]*(?:SECRET|TOKEN|API_KEYS?|PASSWORD|COOKIE)\b[\"']?[ \t]*[=:][ \t]*)"
            r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s;\"',&]+)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(\bAuthorization[\"']?[ \t]*:[ \t]*[\"']?Bearer[ \t]+)[^\s\"',;]+", re.IGNORECASE
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"\b(?:sk-|ghp_|xoxb-)[A-Za-z0-9_-]+"), "[REDACTED]"),
    (re.compile(r"\bbot\d+:[A-Za-z0-9_-]+"), "[REDACTED]"),
    (re.compile(r"(\bhttps?://[^:/@\s]+:)[^@\s/?#]+(@)", re.IGNORECASE), r"\1[REDACTED]\2"),
)


class SandboxError(PermissionError):
    """A requested operation is outside the workspace policy."""


def _redact_secrets(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _unquote(token: str) -> str:
    return token[1:-1] if len(token) >= 2 and token[0] == token[-1] in "\"'" else token


def _executable(token: str) -> str:
    return re.sub(r"\.(?:exe|bat|cmd|com)$", "", re.split(r"[/\\]", token)[-1].lower())


def _has_options(
    args: list[str], *long_options: str, short: str = "", abbreviations: bool = False
) -> bool:
    for arg in args:
        option = arg.split("=", 1)[0]
        if option.startswith("--") and option != "--":
            if any(
                option == name or (abbreviations and name.startswith(option))
                for name in long_options
            ):
                return True
        elif option.startswith("-") and any(flag in option[1:] for flag in short):
            return True
    return False


def _git_ref_listing(args: list[str], *, tags: bool) -> bool:
    """Both git branch and git tag create refs when given a bare name."""
    listing = False
    values = False
    for arg in args:
        flag, equals, _ = arg.partition("=")
        if flag in {"--list", "-l"} and not equals:
            listing = True
        elif flag in _GIT_REF_QUERIES:
            listing = True
            values = not equals
        elif flag in {
            "--sort",
            "--format",
            "--color",
            "--column",
            "--ignore-case",
            "--no-color",
            "--no-column",
        }:
            values = flag in {"--sort", "--format"} and not equals
        elif not tags and flag in {
            "-a",
            "-r",
            "-v",
            "-vv",
            "--all",
            "--remotes",
            "--verbose",
            "--show-current",
        }:
            values = False
        elif tags and re.fullmatch(r"-n\d*", arg):
            values = False
        elif (listing or values) and not arg.startswith("-"):
            values = False
        elif arg == "--" and listing:
            return True  # Remaining arguments are ref patterns, not options.
        else:
            return False
    return True


def _readonly_git(args: list[str]) -> bool:
    if not args:
        return False
    subcommand, *flags = args
    if subcommand in {"branch", "tag"}:
        return _git_ref_listing(flags, tags=subcommand == "tag")
    if subcommand not in {"status", "diff", "log", "show", "rev-parse", "ls-files", "describe"}:
        return False
    return not _has_options(flags, "--output", "--ext-diff", "--textconv", abbreviations=True)


def _shell_segments(command: str) -> list[list[str]]:
    # Preserve the separation between commands even when an install follows `&&` or a newline.
    lexer = shlex.shlex(command, posix=os.name != "nt", punctuation_chars="|;&()<>\r\n")
    lexer.whitespace = " \t"
    lexer.whitespace_split = True
    lexer.commenters = ""
    segments: list[list[str]] = [[]]
    try:
        for token in lexer:
            if token and all(char in "|;&()\r\n" for char in token):
                segments.append([])
            else:
                segments[-1].append(_unquote(token))
    except ValueError:
        return []
    return segments


def _global_install(tokens: list[str]) -> bool:
    # Common literal prefixes, e.g. `sudo apt install` and `env KEY=value pip install`.
    while tokens and (
        _executable(tokens[0]) in {"sudo", "doas", "env", "command", "call"}
        or re.match(r"^\w+=", tokens[0])
    ):
        tokens = tokens[1:]
    if not tokens:
        return False
    binary, *args = tokens
    command = _executable(binary)
    action = next((arg for arg in args if not arg.startswith("-")), "")
    pip = re.fullmatch(r"pip(?:3(?:\.\d+)?)?", command)
    python_pip = re.fullmatch(r"python(?:3(?:\.\d+)?)?", command) and args[:2] == ["-m", "pip"]
    if (pip and action == "install") or (python_pip and "install" in args[2:]):
        in_venv = bool(os.environ.get("VIRTUAL_ENV")) or any(
            piece in {".venv", "venv"} for piece in re.split(r"[/\\]", binary.lower())[:-1]
        )
        return not in_venv or _has_options(args, "--system", "--break-system-packages")
    if command == "uv":
        words = [arg for arg in args if not arg.startswith("-")]
        return words[:2] == ["tool", "install"] or (
            words[:2] == ["pip", "install"] and _has_options(args, "--system")
        )
    if command in {"npm", "pnpm"}:
        verbs = {"i", "install"} if command == "npm" else {"add", "i", "install"}
        return any(arg in verbs for arg in args) and (
            _has_options(args, "--global", short="g")
            or "--location=global" in args
            or any(args[i : i + 2] == ["--location", "global"] for i in range(len(args)))
        )
    if command == "yarn":
        return args[:2] == ["global", "add"]
    if command == "pacman":
        return any(arg.startswith("-S") or arg == "--sync" for arg in args)
    if command == "apk":
        return action == "add"
    return command in _SYSTEM_MANAGERS and action == "install"


def _public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if isinstance(address, ipaddress.IPv4Address) and address in _FAKE_IP:
        return True
    return address.is_global and not (address.is_multicast or address.is_reserved)


class SecurityPolicy:
    def __init__(
        self,
        workspace_root: Path,
        *,
        approval_mode: ApprovalMode = "ask",
        allow_outside_cwd: bool = False,
    ):
        if approval_mode not in {"ask", "read_only", "auto"}:
            raise ValueError(f"Unknown approval mode: {approval_mode}")
        self.workspace_root = workspace_root.expanduser().resolve()
        self.approval_mode = approval_mode
        self.allow_outside_cwd = allow_outside_cwd

    def resolve_path(self, raw_path: str) -> Path:
        path = Path(raw_path)
        if self.allow_outside_cwd:
            path = path.expanduser()
        target = (self.workspace_root / path).resolve(strict=False)
        if not self.allow_outside_cwd and not target.is_relative_to(self.workspace_root):
            raise SandboxError(f"Path is outside the workspace: {raw_path}")
        return target

    def is_readonly_command(self, command: str) -> bool:
        if not command.strip() or _SHELL_OPERATORS.search(command):
            return False
        if (_CMD_EXPANSION if os.name == "nt" else _POSIX_EXPANSION).search(command):
            return False
        if os.name == "nt" and command.count('"') % 2:
            return False
        try:
            binary, *args = [
                _unquote(token) for token in shlex.split(command, posix=os.name != "nt")
            ]
        except ValueError:
            return False
        if "/" in binary or "\\" in binary or ":" in binary:
            return False
        name = _executable(binary) if os.name == "nt" else binary
        if name in _READ_COMMANDS:
            if name == "find":
                return _FIND_MUTATIONS.isdisjoint(args)
            if name == "env":
                return all(arg in {"-0", "--null", "--help", "--version"} for arg in args)
            if name == "rg":
                return not _has_options(args, "--pre")
            if name == "tree":
                return not _has_options(args, "--output", short="o")
            return True
        if name == "git":
            return _readonly_git(args)
        if name in _VERSION_COMMANDS:
            return args in (["--version"], ["-V"]) or (
                name in {"npm", "uv", "go"} and args == ["version"]
            )
        if name == "ruff" and args[:1] == ["check"]:
            return not _has_options(
                args[1:], "--fix", "--fix-only", "--add-noqa", "--output-file", short="o"
            )
        if name == "mypy":
            return not _has_options(args, "--html-report", "--xml-report", "--junit-xml")
        if name == "tsc":
            flags = [arg.lower() for arg in args]
            return (
                "--noemit" in flags
                and "--noemit=false" not in flags
                and not any(flags[i : i + 2] == ["--noemit", "false"] for i in range(len(flags)))
                and not _has_options(
                    flags, "--build", "--tsbuildinfofile", "--incremental", short="b"
                )
            )
        return False

    def is_global_package_install(self, command: str) -> bool:
        return any(_global_install(tokens) for tokens in _shell_segments(command))

    def decide_tool_action(
        self, tool_name: str, args: dict[str, Any], *, mcp_read_only: bool = False
    ) -> Literal["allow", "ask", "deny"]:
        if tool_name in _READ_TOOLS:
            return "allow"
        if tool_name == "web_fetch":
            valid, _ = self.validate_fetch_url(str(args.get("url", "")))
            return ("allow" if self.approval_mode == "auto" else "ask") if valid else "deny"
        if tool_name == "run_shell":
            command = str(args.get("command", ""))
            if self.is_global_package_install(command):
                return "ask"
            if self.approval_mode == "auto" or self.is_readonly_command(command):
                return "allow"
        elif tool_name.startswith("mcp__"):
            if mcp_read_only:
                return "allow"
        elif tool_name not in _WRITE_TOOLS:
            return "deny"
        return {"read_only": "deny", "ask": "ask", "auto": "allow"}[self.approval_mode]

    def validate_fetch_url(self, url: str) -> tuple[bool, str]:
        if "\\" in url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
            return False, "Fetch URL contains invalid characters."
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                return False, "Fetch requires an HTTP(S) URL with a hostname."
            host = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
            port = parsed.port
        except (ValueError, UnicodeError):
            return False, "Invalid fetch URL."
        if (
            not host
            or "%" in host
            or host in {"localhost", "local", "internal"}
            or host.endswith((".localhost", ".local", ".internal"))
        ):
            return False, "Fetch hostname is local or internal."
        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            try:
                results = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                addresses = [ipaddress.ip_address(item[4][0]) for item in results]
            except (OSError, ValueError):
                return False, f"Could not resolve fetch hostname: {host}."
        if not addresses or not all(_public_address(address) for address in addresses):
            return False, "Fetch destination is a private or reserved network address."
        return True, ""

    def redact_secrets(self, text: str) -> str:
        return _redact_secrets(text)
