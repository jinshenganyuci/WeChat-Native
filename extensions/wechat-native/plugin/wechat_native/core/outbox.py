"""Prepare an ordered reply and move only its attachment bytes off the event thread."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from typing import Callable
import unicodedata

from .phone import Phone, PhoneError
from .splitter import split_text


OUTBOUND_MEDIA_KINDS = ("image", "native_gif", "file", "video")


def _staged(path: Path, root: Path) -> bool:
    """The gateway owns the spool. Never accept a model-supplied source path."""
    try:
        if (path.parent.parent != root or not re.fullmatch(r"[0-9a-f]{32}", path.parent.name)
                or path.resolve(strict=True) != path):
            return False
        for directory in (root, path.parent):
            meta = directory.stat()
            if meta.st_uid != os.geteuid() or meta.st_mode & 0o077:
                return False
        info = path.stat()
        return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and info.st_nlink == 1 and info.st_size > 0 and not info.st_mode & 0o077)
    except (OSError, ValueError, RuntimeError):
        return False


def prepare_parts(parts: list[dict], root: Path) -> list[str | dict]:
    """Validate the whole batch before any text prefix can reach the queue."""
    if not isinstance(parts, list):
        return []
    chunks = []
    for item in parts:
        if not isinstance(item, dict):
            return []
        part = dict(item)
        if part.get("type") in ("text", "quote"):
            if not isinstance(part.get("text"), str):
                return []
            pieces = split_text(part["text"])
            if part["type"] == "quote":
                # The only legal reference is the authenticated inbox event.
                # A recipient, remote ID or quote body supplied by a caller
                # cannot redirect it. Only the leading segment is a quote.
                if chunks or not pieces or part.keys() != {"type", "text"}:
                    return []
                chunks.append({"type": "quote", "text": pieces.pop(0)})
            chunks.extend(pieces)
            continue
        if (part.get("type") not in OUTBOUND_MEDIA_KINDS
                or not all(isinstance(part.get(k), str) for k in ("path", "filename", "sha256"))
                or not re.fullmatch(r"[0-9a-f]{64}", part["sha256"])):
            return []
        name = part["filename"]
        if (name in ("", ".", "..") or name.strip() != name
                or any(c in "/\\:" or unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in name)
                or len(name.encode()) > 255
                or Path(part["path"]).name != name or not _staged(Path(part["path"]), root)):
            return []
        chunks.append(part)
    return chunks


class Upload:
    """One in-flight transfer. This worker has no authority to post an action."""

    def __init__(self, row: sqlite3.Row, root: Path, phone: Phone, binding: dict,
                 stopping: Callable[[], bool], checkpoint: Callable[[str], None],
                 executor: ThreadPoolExecutor, wake: threading.Event):
        self.row = row
        self.cancel = threading.Event()

        def cancelled():
            return (self.cancel.is_set() or stopping() or row["expires"] <= time.time()
                    or phone.binding != binding)

        def transfer():
            path = Path(row["path"])
            if cancelled() or not _staged(path, root):
                raise PhoneError(0, "invalid_upload")
            content = phone.upload_media(path, row["kind"], row["filename"], sha256=row["sha256"],
                                         upload_id=row["upload_id"], checkpoint=checkpoint,
                                         cancelled=cancelled)
            if (not isinstance(content, dict) or content.keys() != {"type", "media_id", "sha256"}
                    or content["type"] not in (row["kind"], "file") or content["sha256"] != row["sha256"]
                    or not isinstance(content["media_id"], str) or not content["media_id"]):
                raise PhoneError(0, "invalid_upload_receipt")
            return content

        self.future: Future[dict] = executor.submit(transfer)
        self.future.add_done_callback(lambda _: wake.set())


def transient(exc: Exception) -> bool:
    return isinstance(exc, PhoneError) and (
        exc.status in (408, 429, 500, 502, 503, 504) or (exc.status == 0 and exc.code == "transport"))
