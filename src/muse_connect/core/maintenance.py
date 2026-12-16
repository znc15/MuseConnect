"""Background maintenance: media retention and bounded uploads."""

from __future__ import annotations

import mimetypes
import os
import re
import time
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException, UploadFile

from muse_connect.models import Attachment, AttachmentKind

_COPY_CHUNK = 1024 * 1024
_UPLOAD_KINDS = {
    "image": AttachmentKind.IMAGE,
    "audio": AttachmentKind.AUDIO,
    "video": AttachmentKind.VIDEO,
}


def cleanup_expired_media(
    media_dir: Path, *, retention_hours: int, protected_names: set[str] | None = None
) -> int:
    """Delete media files older than the retention window."""
    if retention_hours <= 0 or not media_dir.is_dir():
        return 0
    cutoff = time.time() - retention_hours * 3600
    protected = protected_names or set()
    removed = 0
    for root, dirnames, filenames in os.walk(media_dir, topdown=False):
        base = Path(root)
        for filename in filenames:
            path = base / filename
            if filename in protected or path.relative_to(media_dir).as_posix() in protected:
                continue
            try:
                if not path.is_file() or path.stat().st_mtime >= cutoff:
                    continue
                path.unlink()
            except OSError:
                continue
            removed += 1
        for dirname in dirnames:
            subdir = base / dirname
            try:
                subdir.rmdir()
            except OSError:
                continue
    return removed


def _safe_filename(raw: str | None) -> str:
    return (raw or "").replace("\\", "/").rsplit("/", 1)[-1] or "attachment"


def _suffix_for(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    return suffix if re.fullmatch(r"\.[a-z0-9]{1,12}", suffix) else ""


def save_uploads_checked(
    files: Sequence[UploadFile],
    directory: Path,
    *,
    max_file_bytes: int,
    max_files: int,
) -> list[Attachment]:
    """Stream uploads to disk, enforcing per-file size and file-count limits."""
    if len(files) > max_files:
        raise HTTPException(400, f"一次最多上传 {max_files} 个文件。")
    directory.mkdir(parents=True, exist_ok=True)
    attachments: list[Attachment] = []
    written: list[Path] = []
    limit_mb = max_file_bytes // (1024 * 1024)
    try:
        for upload in files:
            filename = _safe_filename(upload.filename)
            guessed_type = mimetypes.guess_type(filename)[0]
            mime_type = upload.content_type or guessed_type or "application/octet-stream"
            kind = _UPLOAD_KINDS.get(mime_type.partition("/")[0], AttachmentKind.FILE)
            destination = directory / f"{uuid4().hex}{_suffix_for(filename)}"
            size = 0
            source = upload.file
            source.seek(0)
            with destination.open("xb") as output:
                written.append(destination)
                while chunk := source.read(_COPY_CHUNK):
                    size += len(chunk)
                    if size > max_file_bytes:
                        raise HTTPException(413, f"单个文件不能超过 {limit_mb} MB。")
                    output.write(chunk)
            attachments.append(
                Attachment(
                    kind=kind,
                    filename=filename,
                    mime_type=mime_type,
                    local_path=str(destination),
                    size_bytes=size,
                )
            )
    except BaseException:
        for path in written:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
        raise
    return attachments
