"""Bridge Muse chat resources to locally served attachments."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import unquote

from curl_cffi import CurlError
from muse_cli.gateway import GatewayError, media_path

from muse_connect.models import Attachment, AttachmentKind

_LOG = logging.getLogger(__name__)
_SANDBOX_REF = re.compile(r"sandbox://[^\s)\]\"'>]+")
_UNSAFE_NAME = re.compile(r"[^a-zA-Z0-9._-]+")


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def attachment_resources(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Read the same resource shapes as muse-cli's event_resources and uploads."""
    payload = _object(event.get("payload"))
    data = _object(payload.get("data"))
    found: dict[str, dict[str, Any]] = {}

    def add(item: Any, kind: str, *, user_upload: bool = False) -> None:
        item = {"path": item} if isinstance(item, str) else _object(item)
        if item.get("missing"):
            return
        ref = item.get("path") or _object(item.get("variants")).get("original")
        if not isinstance(ref, str) or not ref:
            return
        if user_upload and "://" not in ref and not ref.startswith("/media/raw/"):
            ref = "sandbox://" + ref.lstrip("/")
        if not (ref.startswith("sandbox://") or "/media/raw/" in ref):
            return
        try:
            canonical = media_path(ref)
        except ValueError:
            return
        row = found.setdefault(canonical, {"path": ref, "canonical": canonical, "kind": kind})
        mime = item.get("mime") or item.get("mime_type")
        filename = item.get("filename")
        if isinstance(mime, str) and mime:
            row["mime"] = mime
        if isinstance(filename, str) and filename:
            row["filename"] = filename

    for key, value in data.items():
        if isinstance(value, list):
            for item in value:
                add(item, key.rstrip("s"))
        elif isinstance(value, dict):
            add(value, key)
    for source in (event.get("resources"), payload.get("resources")):
        if isinstance(source, list):
            for item in source:
                add(item, "file")
    uploads = _object(payload.get("metadata")).get("attachments")
    if isinstance(uploads, list):
        for item in uploads:
            add(item, "file", user_upload=True)
    for value in (
        payload.get("fallback_text"),
        data.get("fallback_text"),
        payload.get("display_text"),
        payload.get("content"),
    ):
        if isinstance(value, str):
            for ref in _SANDBOX_REF.findall(value):
                add(ref, "file")
    return list(found.values())


def _basename(name: str) -> str:
    return PurePosixPath(name.replace("\\", "/")).name


def _save_media(media_dir: Path, name: str, data: bytes) -> Path:
    """Reserve a fresh name even if several resources share a basename."""
    name = PurePosixPath(_basename(name))
    stem = _UNSAFE_NAME.sub("_", name.stem).strip("._-")[:90] or "download"
    suffix = _UNSAFE_NAME.sub("_", name.suffix)[:16]
    media_dir.mkdir(parents=True, exist_ok=True)
    # The prefix also keeps device names such as CON or NUL safe on Windows.
    with NamedTemporaryFile(
        prefix=f"muse-{stem}-", suffix=suffix, dir=media_dir, delete=False
    ) as file:
        path = Path(file.name)
        try:
            file.write(data)
            file.flush()
        except OSError:
            file.close()
            with suppress(OSError):
                path.unlink(missing_ok=True)
            raise
    return path.resolve()


def _kind(mime: str, resource_kind: str) -> AttachmentKind:
    if resource_kind == "voice":
        return AttachmentKind.VOICE
    for kind in (AttachmentKind.IMAGE, AttachmentKind.AUDIO, AttachmentKind.VIDEO):
        if mime.startswith(f"{kind.value}/") or resource_kind == kind.value:
            return kind
    return AttachmentKind.FILE


async def extract_attachments_from_event(
    gw: Any,
    event: dict[str, Any],
    media_dir: Path,
    *,
    download: Callable[[str], bytes] | None = None,
) -> list[Attachment]:
    """Download files using the SDK's Noise-tunnel media helper."""
    attachments: list[Attachment] = []
    for resource in attachment_resources(event):
        name = resource.get("filename") or _basename(unquote(resource["canonical"]))
        mime = resource.get("mime") or mimetypes.guess_type(name)[0] or "application/octet-stream"
        if not PurePosixPath(_basename(name)).suffix:
            name += mimetypes.guess_extension(mime) or ""
        try:
            data = await asyncio.to_thread(download or gw.download_file, resource["canonical"])
            path = await asyncio.to_thread(_save_media, media_dir, name, data)
        except GatewayError as exc:
            if exc.status == 401:
                raise
            _LOG.warning("Muse media download failed (HTTP %s)", exc.status)
            continue
        except (OSError, CurlError, ValueError) as exc:
            _LOG.warning("Muse media download failed (%s)", type(exc).__name__)
            continue
        attachments.append(
            Attachment(
                kind=_kind(mime, resource["kind"]),
                filename=path.name,
                mime_type=mime,
                local_path=str(path),
                url=f"/api/media/{path.name}",
                size_bytes=len(data),
                source_ref=resource["path"],
            )
        )
    return attachments


async def prepare_outbound_items(
    gw: Any, text: str, attachments: list[Attachment] | None
) -> list[dict[str, Any]]:
    # 0.3.25 ships only text items for chat.stream and exposes no upload route.
    # Pass existing Muse references and file context without leaking local paths.
    if attachments:
        lines = []
        for attachment in attachments:
            name = " ".join(_basename(attachment.filename).split()) or "attachment"
            size = f"，{attachment.size_bytes} 字节" if attachment.size_bytes is not None else ""
            ref = attachment.source_ref or ""
            context = ref if _SANDBOX_REF.fullmatch(ref) else "仅提供文件信息，未传输文件内容"
            lines.append(
                f"- {name}（{attachment.kind.value}，{attachment.mime_type}{size}）：{context}"
            )
        text = "\n\n".join(part for part in (text, "附件：\n" + "\n".join(lines)) if part)
    return [{"type": "text", "text": text}]
