"""Media transfers over the same pinned phone connection as the event stream.

Uploads and downloads are scoped to one immutable binding. A persisted upload
ID is a transfer checkpoint, never proof that an action should be submitted.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import time
import unicodedata
from typing import TYPE_CHECKING

from .phone_status import PhoneError, _action_id, _require
from .private_file import prepare_private_file

if TYPE_CHECKING:
    from .phone import Phone

_CHUNK = 1 << 20
_READ = 128 << 10
_RECOVERIES = 2
# The Android handoff stores an attachment length as a signed Java int.
_MAX_LENGTH = (1 << 31) - 1
_MIME = {"file": ("application/octet-stream", "application/pdf", "text/plain"),
         "image": ("image/jpeg", "image/png"), "native_gif": ("image/gif",),
         "video": ("video/mp4",)}
# Native sticker messages have one event kind, independent of the original
# codec. Outgoing native GIF actions still require an actual GIF.
_RECEIVE_MIME = {**_MIME, "native_gif": (*_MIME["native_gif"], *_MIME["image"], "image/webp")}
_SUFFIX = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
           "image/webp": ".webp", "video/mp4": ".mp4"}
_PROBE = 24  # MP4 extended header, major brand and version.
_UNAVAILABLE = {"pending": "media_pending", "thumbnail": "thumbnail_only",
                "unavailable": "media_unavailable", "too_large": "media_too_large"}


def _name(name):
    _require(isinstance(name, str) and name not in ("", ".", "..") and name == name.strip()
             and not any(c in "/\\:" or unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in name)
             and len(name.encode()) <= 255, "invalid_media")
    return name


def _size(kind, size):
    _require(type(size) is int and size > 0, "invalid_media")
    if size > _MAX_LENGTH:
        raise PhoneError(413, "media_too_large")


def _check_clip(capability, mime, size):
    if mime not in capability["mime_types"]:
        raise PhoneError(422, "unsupported_capability")
    if size > capability["max_bytes"]:
        raise PhoneError(413, "media_too_large")


def _mp4(magic):
    # Only check the leading brand. The phone streams the complete ftyp and
    # sample tables, including those in files whose moov box follows mdat.
    if magic[4:8] != b"ftyp":
        return False
    end = int.from_bytes(magic[:4], "big")
    start = 8
    if end == 1:
        start, end = 16, int.from_bytes(magic[8:16], "big")
    return (len(magic) >= start + 8 and end >= start + 8 and end % 4 == 0
            and magic[start:start + 4] != b"qt  ")


def _mime(kind, magic, *, incoming=False):
    if kind == "file":
        return "application/octet-stream"
    if kind == "image" or (kind == "native_gif" and incoming):
        if magic.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if magic.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
    if kind == "native_gif" and magic.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if (kind == "native_gif" and incoming and magic.startswith(b"RIFF") and magic[8:12] == b"WEBP"
            and magic[12:16] in (b"VP8 ", b"VP8L", b"VP8X")):
        return "image/webp"
    if kind == "video" and _mp4(magic):
        return "video/mp4"
    raise PhoneError(422, "invalid_media")


def _reference(obj, kind, *, incoming=False):
    allowed = _RECEIVE_MIME if incoming else _MIME
    _require(obj.get("kind") == kind and obj.get("mime_type") in allowed[kind]
             and obj.get("quality") == "original"
             and isinstance(obj.get("media_id"), str) and re.fullmatch("m_[0-9a-f]{32}", obj["media_id"])
             and isinstance(obj.get("sha256"), str) and re.fullmatch("[0-9a-f]{64}", obj["sha256"]),
             "invalid_media")
    _size(kind, obj.get("bytes"))


def _offset(res, limit):
    values = res.headers.get_all("Upload-Offset")
    _require(values and len(values) == 1 and re.fullmatch(r"0|[1-9][0-9]{0,9}", values[0])
             and int(values[0]) <= limit, "invalid_offset")
    return int(values[0])


def _check_cancel(cancelled):
    if cancelled and cancelled():
        raise PhoneError(0, "cancelled")


def _transient(exc):
    # A service/proxy 5xx may be transient. Explicit permission, binding
    # and media denials are final even if the status code is misleading.
    return exc.code == "transport" or (exc.status in (500, 502, 503, 504)
           and exc.code in ("http", "service_not_ready", "wechat_not_ready", "not_ready"))


def _transfer(phone, source, size, upload_id, checkpoint, cancelled, declaration):
    """Resume only at a server-confirmed durable offset, including after lost PATCH replies."""
    if upload_id is None:
        # Older daemons ignore this header and start at offset zero. A complete
        # cache hit still requires the same digest-checked /complete receipt.
        reuse = {"X-Media-Reuse": "1"}
        try:
            created = phone._json("POST", "uploads", expected=201, body=declaration, headers=reuse)
        except PhoneError as exc:
            # The server explicitly rejected the declaration before allocating
            # a handle. Never apply this branch to a chunk, completion or send.
            if (exc.status, exc.code) != (422, "invalid_media") or declaration["kind"] == "file":
                raise
            _check_cancel(cancelled)
            declaration = dict(declaration, kind="file", mime_type="application/octet-stream")
            created = phone._json("POST", "uploads", expected=201, body=declaration, headers=reuse)
        offset = created.get("offset")
        _require(type(offset) is int and offset in (0, size))
        upload_id = created.get("upload_id")
        _require(isinstance(upload_id, str) and re.fullmatch("u_[0-9a-f]{32}", upload_id))
        if checkpoint:
            checkpoint(upload_id)
    else:
        _require(isinstance(upload_id, str) and re.fullmatch("u_[0-9a-f]{32}", upload_id), "invalid_upload")
        offset = None
    path = "uploads/" + upload_id
    recoveries = 0
    while offset != size:
        _check_cancel(cancelled)
        try:
            if offset is None:
                with phone._response("HEAD", path, binary=True) as res:
                    offset = _offset(res, size)
                continue
            source.seek(offset)
            chunk = source.read(min(_CHUNK, size - offset))
            _require(len(chunk) == min(_CHUNK, size - offset), "invalid_media")
            with phone._response("PATCH", path, headers={"Upload-Offset": str(offset)},
                                 binary=True, body=chunk, expected=204) as res:
                offset += len(chunk)
                _require(_offset(res, size) == offset, "invalid_offset")
        except PhoneError as exc:
            if recoveries >= _RECOVERIES or not (_transient(exc) or exc.code == "offset_mismatch"):
                raise
            recoveries += 1
            offset = None
            time.sleep(0.2 * recoveries)
    _check_cancel(cancelled)
    # The server can re-open this same completed upload by its original ID.
    obj = phone._json("POST", path + "/complete", timeout=120)
    kind, mime = declaration["kind"], declaration["mime_type"]
    if obj.get("kind") == "file" and kind != "file":
        # One-way fallback during upload, before an action exists. The same
        # immutable bytes, name and handle must survive receipt loss and resume.
        kind, mime = "file", "application/octet-stream"
    _reference(obj, kind)
    _require(obj["media_id"] == "m_" + upload_id[2:] and obj["mime_type"] == mime
             and all(obj.get(k) == declaration[k] for k in ("bytes", "sha256", "filename")), "invalid_media")
    return {"type": kind, "media_id": obj["media_id"], "sha256": obj["sha256"]}


def upload(phone: Phone, path, kind, filename, sha256, upload_id, checkpoint, cancelled):
    _require(isinstance(kind, str) and kind in _MIME, "invalid_media")
    _check_cancel(cancelled)
    path = Path(path)
    filename = _name(path.name if filename is None else filename)
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(path, flags), "rb") as source:
            info = os.fstat(source.fileno())
            _require(stat.S_ISREG(info.st_mode), "invalid_media")
            _size(kind, info.st_size)
            mime = _mime(kind, source.read(_PROBE))
            if kind == "video" and upload_id is None:
                try:
                    _check_clip(phone.require_capability(kind, "send"), mime, info.st_size)
                except PhoneError as exc:
                    if exc.code not in ("unsupported_capability", "media_too_large"):
                        raise
                    kind, mime = "file", "application/octet-stream"
            source.seek(0)
            digest = hashlib.sha256()
            remaining = info.st_size
            while remaining:
                _check_cancel(cancelled)
                block = source.read(min(_READ, remaining))
                _require(block, "invalid_media")
                digest.update(block)
                remaining -= len(block)
            _require(not source.read(1) and (sha256 is None or digest.hexdigest() == sha256), "invalid_media")
            declaration = {"binding": phone.binding, "kind": kind, "filename": filename,
                           "bytes": info.st_size, "sha256": digest.hexdigest(), "mime_type": mime}
            _check_cancel(cancelled)
            return _transfer(phone, source, info.st_size, upload_id, checkpoint, cancelled, declaration)
    except (OSError, ValueError):
        raise PhoneError(0, "media_storage") from None


def _download(phone, obj, dest):
    """A ranged stream avoids a second full read at the phone per local buffer."""
    path = "media/" + obj["media_id"]
    size, digest = obj["bytes"], obj["sha256"]
    tag = '"' + digest + '"'
    actual = hashlib.sha256()
    offset = 0
    for attempt in range(_RECOVERIES + 1):
        try:
            headers = {"Range": f"bytes={offset}-{size - 1}", "If-Range": tag}
            with phone._response("GET", path, headers=headers, expected=206, binary=True) as res:
                expected = {"Content-Range": f"bytes {offset}-{size - 1}/{size}",
                            "Content-Length": str(size - offset), "ETag": tag, "X-Content-SHA256": digest}
                _require(all(res.headers.get_all(k) == [v] for k, v in expected.items())
                         and "Content-Encoding" not in res.headers and "Transfer-Encoding" not in res.headers,
                         "invalid_media")
                while offset < size:
                    data = res.read(min(_READ, size - offset))
                    _require(data, "transport")
                    try:
                        _require(dest.write(data) == len(data), "media_storage")
                    except OSError:
                        raise PhoneError(0, "media_storage") from None
                    actual.update(data)
                    offset += len(data)
            break
        except PhoneError as exc:
            if not _transient(exc) or attempt == _RECOVERIES or offset == size:
                raise
            time.sleep(0.2 * (attempt + 1))
    _require(offset == size and actual.hexdigest() == digest, "invalid_media")
    if obj["kind"] != "file":
        dest.seek(0)
        _require(_mime(obj["kind"], dest.read(_PROBE), incoming=True) == obj["mime_type"], "invalid_media")


def _save(phone, obj, directory):
    # Keep untrusted names strictly as metadata. Never expose the path of a
    # partial download to an agent or overwrite an existing attachment.
    suffix = _SUFFIX.get(obj["mime_type"], Path(obj["filename"]).suffix)
    if not re.fullmatch(r"\.[a-zA-Z0-9]{1,24}", suffix):
        suffix = ".bin"
    name = secrets.token_hex(16) + suffix
    directory = Path(directory)
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(dfd)
        _require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, "media_storage")
        partial = "." + name + ".partial"
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW
        fd = os.open(partial, flags, 0o600, dir_fd=dfd)
        try:
            with os.fdopen(fd, "w+b") as dest:
                prepare_private_file(dest.fileno())
                _download(phone, obj, dest)
                dest.flush()
                os.fsync(dest.fileno())
            os.link(partial, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
        finally:
            os.unlink(partial, dir_fd=dfd)
    finally:
        os.close(dfd)
    return directory / name


def fetch(phone: Phone, event, directory, *, quoted=False):
    _require(isinstance(event, dict) and event.get("type") == "message"
             and isinstance(event.get("data"), dict) and event["data"].get("direction") == "incoming"
             and _action_id(event.get("event_id")), "invalid_event")
    phone._check(event.get("binding"))
    if quoted:
        from .access import quoted_media_attested

        _require(quoted_media_attested(event["data"]), "invalid_event")
        kind = event["data"]["quoted"]["kind"]
    else:
        kind = event["data"].get("kind")
    _require(isinstance(kind, str) and kind in _MIME, "invalid_event")
    event_id = event["event_id"]
    capability = phone.require_capability(kind, "receive") if kind == "video" else None
    reading_bytes = False
    try:
        obj = phone._json("POST", f"events/{event_id}/media", timeout=60)
        _require(obj.get("event_id") == event_id and obj.get("kind") == kind, "invalid_media")
        state = obj.get("state")
        _require(isinstance(state, str))
        if state in _UNAVAILABLE:
            # A valid native reply is distinct from a missing event, an
            # expired media handle or a failure before any HTTP response.
            raise PhoneError(200, _UNAVAILABLE[state])
        _require(state == "ready")
        _reference(obj, kind, incoming=True)
        # Apply the caller's download budget before anything reaches disk.
        try:
            phone.validate_media_size(obj["bytes"])
        except ValueError:
            raise PhoneError(413, "media_too_large") from None
        if capability is not None:
            _check_clip(capability, obj["mime_type"], obj["bytes"])
        _name(obj.get("filename"))
        reading_bytes = True
        path = _save(phone, obj, directory)
    except PhoneError as exc:
        # Preserve explicit authorization and binding errors even if paired
        # with an unexpected HTTP status. Never retry a different locator.
        if exc.code not in ("http", "not_found", "media_expired", "payload_too_large", "invalid_content"):
            raise
        code = {404: "media_handle_missing" if reading_bytes else "media_event_missing",
                410: "media_expired", 413: "media_too_large",
                422: "invalid_media"}.get(exc.status)
        if code:
            raise PhoneError(exc.status, code) from None
        raise
    except (OSError, ValueError):
        raise PhoneError(0, "media_storage") from None
    result = {k: obj[k] for k in ("media_id", "kind", "mime_type", "bytes", "filename", "sha256", "quality")}
    return {**result, "path": path}
