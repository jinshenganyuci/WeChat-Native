"""Immutable attachment snapshots for one authenticated, routed final reply."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import time
import tempfile

from .phone import PhoneError
from .private_file import prepare_private_file
from .pump import REPLY_WINDOW
from .transport_media import _PROBE, _mp4, _name, _size

_ATTEMPT = re.compile("[a-f0-9]{32}")


class Unsendable(Exception):
    """Only fixed, user-safe reasons. Never include an exception, path or URL."""


def attachment_hint(exc):
    if isinstance(exc, Unsendable) and exc.args:
        reason = exc.args[0]
    elif isinstance(exc, FileNotFoundError):
        reason = "文件已不存在，请重新生成后发送。"
    elif isinstance(exc, IsADirectoryError):
        reason = "请选择可读取的普通文件。"
    elif isinstance(exc, PermissionError):
        reason = "无法读取附件或写入私有缓存，请检查文件权限。"
    elif isinstance(exc, PhoneError) and exc.code == "media_too_large":
        reason = "文件长度超过手机端支持的传输范围。"
    elif isinstance(exc, PhoneError) and exc.code == "invalid_media":
        reason = "文件为空或文件名不受支持。"
    else:
        reason = "无法完成附件预处理，请稍后重试。"
    return "附件未发送。" + reason


@contextmanager
def _source(path, home, owner):
    """Use the path supplied by Hermes. Only friend agents share a restricted profile."""
    path = path.expanduser()
    if not stat.S_ISREG(path.stat().st_mode):
        raise Unsendable("请选择可读取的普通文件。")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Unsendable("请选择可读取的普通文件。")
        # Resolve the open descriptor on Linux, including symlinked parents.
        fd = Path(f"/proc/self/fd/{stream.fileno()}")
        opened = (fd if fd.is_symlink() else path).resolve(strict=True)
        private = [home / "wechat-native-private"]
        private.extend(Path(os.environ[key]).resolve() for key in ("WN_DEVICE", "WN_STATE") if os.getenv(key))
        if any(opened.is_relative_to(root) for root in private):
            raise Unsendable("微信通道的凭据和内部账本不能作为附件发送。")
        if not owner:
            # Friend profiles run under the same UID. A link to another profile's
            # inode cannot establish ownership of its contents.
            if not opened.is_relative_to(home) or info.st_nlink > 1:
                raise Unsendable("无法确认附件属于当前好友。")
            if opened.relative_to(home).parts[0] in ("memories", "sessions", "auth.json", ".env", "config.yaml"):
                raise Unsendable("不能把智能体的记忆或配置作为附件发送。")
        yield stream, info


def _type(path: Path, head: bytes, document: bool, image: bool):
    # Only nominate a presentation. The phone inspects the complete, hashed
    # original before any action exists and can return it as a plain file.
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "native_gif"
    if not document:
        if head.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
            return "image"
        if not image and path.suffix.lower() == ".mp4" and _mp4(head):
            return "video"
    return "file"


def _copy(source, target, info):
    digest = hashlib.sha256()
    with os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as dest:
        prepare_private_file(dest.fileno())
        while block := source.read(1 << 18):
            if dest.tell() + len(block) > info.st_size:
                raise Unsendable("复制期间文件发生变化，请等待生成完成后重试。")
            dest.write(block)
            digest.update(block)
        if dest.tell() != info.st_size or os.fstat(source.fileno()).st_ctime_ns != info.st_ctime_ns:
            raise Unsendable("复制期间文件发生变化，请等待生成完成后重试。")
        dest.flush()
        os.fsync(dest.fileno())
    return digest.hexdigest()


class Spool:
    def __init__(self, root):
        self.root = Path(root) / "outgoing"

    def discard(self, path):
        if (path.parent.parent != self.root or not _ATTEMPT.fullmatch(path.parent.name)
                or path.parent.resolve() != path.parent):
            raise Unsendable
        path.unlink(missing_ok=True)
        with suppress(FileNotFoundError):
            path.parent.rmdir()

    def sweep(self):
        # A restart must not discard a committed attachment waiting on its
        # predecessor's receipt. Leave a margin for clock skew and recovery.
        if not self.root.exists() or self.root.resolve() != self.root:
            return
        limit = time.time() - REPLY_WINDOW - 86400
        for entry in self.root.iterdir():
            if not _ATTEMPT.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
                continue
            with suppress(OSError):
                if entry.stat().st_mtime < limit:
                    for file in entry.iterdir():
                        if file.is_file() and not file.is_symlink():
                            self.discard(file)
                    entry.rmdir()

    def snapshot(self, path, home, owner, *, filename=None, document=False, image=False):
        name = _name(filename or path.name)
        with _source(path, home, owner) as (source, info):
            kind = _type(Path(name), source.read(_PROBE), document, image)
            source.seek(0)
            _size(kind, info.st_size)
            return self._save(source, info, name, kind)

    def _prepare_root(self):
        self.root.mkdir(mode=0o700, exist_ok=True)
        aux = self.root.stat()
        if (aux.st_mode & 0o077 or aux.st_uid != os.geteuid()
                or self.root.resolve(strict=True) != self.root):
            raise Unsendable("附件私有缓存的目录权限或属主不安全。")

    def receive(self, filename, expected, write):
        """Fetch into an unnamed descriptor, never a path from a user or tool."""
        name = _name(filename)
        _size("file", expected)
        self._prepare_root()
        with tempfile.TemporaryFile(dir=self.root) as source:
            space = os.fstatvfs(source.fileno())
            if space.f_bavail * space.f_frsize < expected * 2:
                raise Unsendable("暂存空间不足，无法接收并校验此附件。")
            count = write(source)
            source.flush()
            info = os.fstat(source.fileno())
            if count != expected or info.st_size != expected:
                raise Unsendable("实际文件大小和资源服务提供的信息不一致，请重新查询。")
            source.seek(0)
            kind = _type(Path(name), source.read(_PROBE), False, False)
            source.seek(0)
            return self._save(source, info, name, kind)

    def _save(self, source, info, name, kind):
        self._prepare_root()
        target = self.root / secrets.token_hex(16) / name
        target.parent.mkdir(mode=0o700)
        try:
            digest = _copy(source, target, info)
            for directory in (target.parent, self.root):
                fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            return dict(type=kind, filename=name, path=str(target), sha256=digest)
        except BaseException:
            self.discard(target)
            raise
