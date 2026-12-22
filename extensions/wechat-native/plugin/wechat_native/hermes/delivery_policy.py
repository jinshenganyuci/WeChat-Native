"""Private, live authorization for owner-directed external delivery from the primary profile."""
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat

from ..core.access import AccessError, _person
from ..core.phone import _valid_binding
from ..core.receipts import _ROOM
from . import pairing_manager as files


_ENV = "WN_DELIVERY_SCOPE"
_FILENAME = "delivery-policy.json"
_HEX = re.compile(r"[0-9a-f]{64}")


class PolicyError(RuntimeError):
    pass


TARGET_POLICY_CODES = frozenset({
    "delivery_policy_disabled", "delivery_policy_changed", "delivery_policy_unavailable",
})


class TargetPolicyError(AccessError):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _legacy_binding():
    directory = files._directory(Path(os.environ["WN_DEVICE"]))
    fd = os.open(directory / "binding.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        # Legacy pairing also accepts a public-readable binding descriptor.
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or info.st_mode & 0o022 or not 0 < info.st_size <= 65536):
            raise PolicyError("delivery_policy_unavailable")
        raw = stream.read(65537)
    if len(raw) != info.st_size:
        raise PolicyError("delivery_policy_unavailable")
    return json.loads(raw, object_pairs_hook=files._dict)


def _context(service, expected_owner=None):
    from .dispatch import owner_id

    owner = owner_id(service)
    if expected_owner is not None and owner != expected_owner:
        raise PolicyError("delivery_policy_changed")
    # The session identifier changes with the effective grant, even if the
    # same wxid later becomes administrator again.
    identity = service.access.room_session_identity("default")
    if not identity or identity[0] != owner:
        raise PolicyError("delivery_policy_changed")
    phone = service.phone
    binding = phone.binding
    enrollment = phone.enrollment
    current_binding = enrollment["binding"] if enrollment else _legacy_binding()
    if not _valid_binding(binding) or not _valid_binding(current_binding) or binding != current_binding or not phone._active():
        raise PolicyError("delivery_policy_changed")
    root = files._directory(service.root)
    return root, _digest([str(root), identity, binding]), enrollment["generation"] if enrollment else ""


def _saved(path):
    try:
        record = files._read_json(path)
    except FileNotFoundError:
        return None
    if (type(record) is not dict or record.keys() != {"scope", "revision", "enabled"}
            or type(record["enabled"]) is not bool or any(
                type(record[key]) is not str or not _HEX.fullmatch(record[key]) for key in ("scope", "revision"))):
        raise PolicyError("delivery_policy_unavailable")
    return record


def _view(context, record):
    _, scope, generation = context
    return {
        "enabled": record is None or (record["scope"] == scope and record["enabled"]),
        "editable": True,
        "binding_token": _digest([scope, generation, record["revision"] if record else None]),
    }


_UNAVAILABLE = (AccessError, AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error)


def snapshot(service, *, binding_token=None, enabled=None):
    try:
        context = _context(service)
        configured = os.environ.get(_ENV)
        if configured is not None:
            if binding_token is not None:
                raise PolicyError("delivery_policy_fixed")
            return {"enabled": configured == "confirmed", "editable": False, "binding_token": ""}
        path = context[0] / _FILENAME
        if binding_token is None:
            return _view(context, _saved(path))
        if type(binding_token) is not str or not _HEX.fullmatch(binding_token) or type(enabled) is not bool:
            raise PolicyError("delivery_policy_changed")
        fd = files._open(context[0] / "delivery-policy.lock", lock=True)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            view = _view(context, _saved(path))
            if not hmac.compare_digest(view["binding_token"], binding_token) or _context(service) != context:
                raise PolicyError("delivery_policy_changed")
            if _ENV in os.environ:
                raise PolicyError("delivery_policy_fixed")
            if enabled == view["enabled"] and path.exists():
                return view
            record = {"scope": context[1], "revision": secrets.token_hex(32), "enabled": enabled}
            files._write(path, record)
            if _context(service) != context:
                raise PolicyError("delivery_policy_changed")
            return _view(context, record)
        finally:
            os.close(fd)
    except PolicyError:
        raise
    except _UNAVAILABLE:
        raise PolicyError("delivery_policy_unavailable") from None


def _require_external(service, owner):
    configured = os.environ.get(_ENV)
    if configured is not None:
        if configured == "confirmed":
            return
        if configured == "owner_only":
            raise TargetPolicyError("delivery_policy_disabled", "WN_DELIVERY_SCOPE 已限制为管理员本人和文件传输助手。")
        raise TargetPolicyError("delivery_policy_unavailable", "WN_DELIVERY_SCOPE 配置无效，需使用 confirmed 或 owner_only。")
    try:
        path = files._directory(service.root) / _FILENAME
        record = _saved(path)
        scope = _context(service, owner)[1]
    except PolicyError as exc:
        if str(exc) == "delivery_policy_changed":
            raise TargetPolicyError("delivery_policy_changed", "手机配对或管理员绑定已变化，请检查当前配对。") from None
        raise TargetPolicyError("delivery_policy_unavailable", "无法核实微信主动外发设置，请检查配对与设置文件。") from None
    except _UNAVAILABLE:
        raise TargetPolicyError("delivery_policy_unavailable", "无法读取微信主动外发设置，请检查配对与设置文件。") from None
    if record is not None:
        if record["scope"] != scope:
            raise TargetPolicyError("delivery_policy_changed", "外发设置属于之前的配对或管理员，请在当前配对下重新设置。")
        if not record["enabled"]:
            raise TargetPolicyError("delivery_policy_disabled", "本配对的主动外发已关闭，目标限管理员本人和文件传输助手。")


def external_allowed(service, owner):
    try:
        _require_external(service, owner)
        return True
    except AccessError:
        return False


def require_target(owner: str, target: str, *, service=None) -> None:
    if not _person(owner):
        raise AccessError("当前管理员微信 ID 无效。")
    if target in (owner, "filehelper"):
        return
    if not isinstance(target, str) or not (_person(target) or _ROOM.fullmatch(target)):
        raise AccessError("无效的微信好友或群 ID。")
    _require_external(service, owner)


def sandbox_allows(owner: str, target: str, *, service=None) -> bool:
    try:
        require_target(owner, target, service=service)
        return True
    except AccessError:
        return False
