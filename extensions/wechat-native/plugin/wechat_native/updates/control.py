"""Versioned local slots and an atomic selection, owned by the signed-in operator."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from . import package
from .package import UpdateError, require, version

_MANIFEST = Path(__file__).with_name("manifest.json")
_TOKEN = re.compile(r"[a-f0-9]{40}")
_BASE = "builtin"
_IMAGE_REQUIRED = "本次需要更新 Docker 镜像。新版包含界面、宿主适配或加载器变更。"


def _base():
    return package.verify(_MANIFEST.read_bytes())


def _dir(home, create=False):
    # Only ever follow an absolute, canonical, owner-controlled profile.
    require(home.is_absolute() and home.resolve(strict=True) == home)
    info = home.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o022)
    path = home
    for name in ("wechat-native-private", "updates"):
        path /= name
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    return path


def _check(fd):
    info = os.fstat(fd)
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600, "更新文件权限异常。")


def _read(path, limit=4096):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        _check(stream.fileno())
        data = stream.read(limit + 1)
    require(0 < len(data) <= limit)
    return data


def _write(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".stage-")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, 0o600)
            _check(fd)
            stream.write(data)
            stream.flush()
            os.fsync(fd)
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp)


@contextmanager
def _lock(home):
    root = _dir(home, True)
    with os.fdopen(os.open(root / "update.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                           0o600), "rb+") as stream:
        fd = stream.fileno()
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not info.st_size and info.st_uid == os.geteuid():
            os.fchmod(fd, 0o600)
        _check(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateError("另一个插件更新正在进行。") from None
        yield root


def _revision(value):
    return isinstance(value, str) and (value == _BASE or _TOKEN.fullmatch(value))


def _initial(base):
    return {"base": base, "active": _BASE, "previous": "", "pending": False, "reverted": False}


def _state(root, base):
    try:
        state = package.parse(_read(root / "selection.json"))
    except FileNotFoundError:
        return _initial(base)
    require(isinstance(state, dict) and set(state) == set(_initial(base))
            and _revision(state["active"]) and (state["previous"] == "" or _revision(state["previous"]))
            and type(state["pending"]) is bool and type(state["reverted"]) is bool)
    # A newer image owns its own known-good baseline, even if data is reused.
    return state if state["base"] == base else _initial(base)


def _save(root, state):
    _write(root / "selection.json", package.canonical(state))


def _slot(root, base, rev):
    require(_revision(rev))
    if rev == _BASE:
        return base, {}
    doc, sources = package.unpack(_read(root / (rev + ".tgz"), package.MAX_PACKAGE), rev)
    require(doc["contract"] == base["contract"], _IMAGE_REQUIRED)
    require(version(doc["version"]) > version(base["version"]), "升级版本必须高于镜像内置版本。")
    return doc, sources


def _started(pid):
    return Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()[19].decode("ascii")


def _running(root, base):
    try:
        info = package.parse(_read(root / "running.json"))
        pid = info["pid"]
        if (type(pid) is int and pid > 0 and info["started"] == _started(pid)
                and info["base"] == base and _revision(info["revision"])):
            return info["revision"]
    except (OSError, ValueError, KeyError, IndexError, TypeError, UpdateError):
        pass
    return ""


def mark_running(revision, *, stopped=False):
    """Called by the actual plugin worker. A staged file or restart PID is not proof."""
    try:
        home = Path(os.environ["WN_OWNER_HOME"])
        if not _MANIFEST.is_file():
            return
        root = _dir(home, not stopped)
        base = _base()
        state = _state(root, base)
        if revision != state["active"]:
            return
        path = root / "running.json"
        pid = os.getpid()
        if stopped:
            if package.parse(_read(path))["pid"] == pid:
                path.unlink()
            return
        _write(path, package.canonical({"base": base, "revision": revision,
                                        "pid": pid, "started": _started(pid)}))
        if state["pending"]:
            with _lock(home):
                if _state(root, base) == state:
                    _save(root, dict(state, pending=False))
    except Exception:
        # Update diagnostics must never interrupt the message pump.
        return


def _view(root, base, state):
    active = state["active"]
    current = _slot(root, base, active)[0]["version"]
    view = {"builtin": base["version"], "current": current, "state": "current"}
    if state["previous"]:
        try:
            view["previous"] = _slot(root, base, state["previous"])[0]["version"]
        except (OSError, UpdateError):
            if active != _BASE:
                view["previous"] = base["version"]
    running = _running(root, base)
    if running:
        try:
            view["running"] = _slot(root, base, running)[0]["version"]
        except (OSError, UpdateError):
            pass
    if state["pending"] and running and running != active:
        view.update(state="pending", message="等待消息网关加载所选版本。停用时会在下次启用后生效。")
    elif state["pending"] and not running:
        # A stopped or disabled gateway cannot acknowledge a restart. Keep the
        # selected slot visible and reversible instead of trapping the owner in
        # a permanent pending state. The next worker will load this slot.
        view.update(state="staged", message="版本已暂存，消息网关下次启用时生效。")
    elif state["reverted"]:
        view.update(state="rolled_back", message="已恢复到之前验证过的版本。")
    return view


def _load(root, base):
    try:
        state = _state(root, base)
        return state, _view(root, base, state)
    except (UpdateError, OSError):
        # A damaged bundle cannot disable image-owned recovery routes.
        state = dict(_initial(base), reverted=True)
        return state, dict(_view(root, base, state), message="本地更新记录或包校验失败，使用镜像内置版本。")


def _offer(view, base):
    rev, doc = package.latest()
    if doc["contract"] != base["contract"]:
        return dict(view, state="image_required", available=doc["version"], message=_IMAGE_REQUIRED)
    if version(doc["version"]) <= version(view["current"]):
        return dict(view, state="current", message="没有可升级的新版本。")
    return dict(view, state="available", revision=rev, available=doc["version"], message="")


def _restart():
    # Ask the same host facility as the system action. A busy gateway can
    # refuse, in which case the UI can retry or cancel by rolling back.
    try:
        from hermes_cli.web_server_gateway import _restart_gateway_after
        return _restart_gateway_after("default", what="WeChat Native update",
                                      label="WeChat Native").get("restart_started") is True
    except Exception:
        return False


def _stage(root, base, state, view, action, expected, revision):
    require(view["current"] == expected, "当前版本已变化，请刷新插件状态。")
    if action == "install":
        require(view["state"] != "pending", "请先完成上一次插件切换或回滚。")
        require(isinstance(revision, str) and _TOKEN.fullmatch(revision))
        tip, candidate = package.latest()
        require(tip == revision, "可用版本已经改变，请重新检查更新。")
        if candidate["contract"] != base["contract"]:
            return None, dict(view, state="image_required", message=_IMAGE_REQUIRED)
        require(version(candidate["version"]) > version(expected), "当前版本无需升级。")
        raw = package.archive(revision)
        doc, sources = package.unpack(raw, revision)
        require(doc == candidate, "下载的版本与检查结果不一致。")
        from .loader import preflight
        preflight(sources)
        _write(root / (revision + ".tgz"), raw)
        require(_slot(root, base, revision)[0] == candidate)
        new = dict(state, active=revision, previous=state["active"], reverted=False, pending=True)
    else:
        require(view.get("previous"), "当前没有可恢复的旧版本。")
        revision = state["previous"] if view["previous"] != base["version"] else _BASE
        doc, sources = _slot(root, base, revision)
        require(doc["version"] == view["previous"])
        if sources:
            from .loader import preflight
            preflight(sources)
        new = dict(state, active=revision, previous="", reverted=True, pending=True)
    _save(root, new)
    # Delete only inactive updater-owned archives, never device state.
    keep = {new["active"], new["previous"], _running(root, base)}
    for path in root.glob("*.tgz"):
        if _TOKEN.fullmatch(path.stem) and path.stem not in keep:
            with suppress(OSError, UpdateError):
                _check_path = path.lstat()
                if stat.S_ISREG(_check_path.st_mode) and _check_path.st_uid == os.geteuid():
                    path.unlink()
    return new, _view(root, base, new)


def operation(home, action, *, expected=None, revision=None):
    base = _base()
    if action in ("status", "check"):
        try:
            root = _dir(home)
        except FileNotFoundError:
            view = {"state": "current", "current": base["version"], "builtin": base["version"]}
        else:
            _, view = _load(root, base)
        return _offer(view, base) if action == "check" and view["state"] != "pending" else view
    require(action in ("install", "rollback"))
    with _lock(home) as root:
        state, view = _load(root, base)
        new, view = _stage(root, base, state, view, action, expected, revision)
    if new is not None:
        view["restart_started"] = _restart()
    return view
