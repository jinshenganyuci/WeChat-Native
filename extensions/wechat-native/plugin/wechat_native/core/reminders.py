"""Parse the scheduler's structured route list. Never interpret conversation or task text."""
import json
import re

from .access import _person

_AUTH = "_wn_delivery"
_TOOLS = "_wn_tools"
_DENIED = "无法核实微信定时任务的创建人或任务授权。"
_SCOPE = "当前设置只允许管理员本人或文件传输助手作为例行任务收件人。"
_ROOM = re.compile(r"[A-Za-z0-9_-]{1,128}@chatroom")


def valid_target(value):
    return bool(isinstance(value, str) and
                (value in ("owner", "filehelper") or _person(value) or _ROOM.fullmatch(value)))


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def requested_targets(delivery):
    """Return every explicit WeChat slot, preserving the other platforms and their order."""
    result = []
    for index, token in enumerate(delivery.split(",")):
        lane, sep, value = token.strip().partition(":")
        if lane.casefold() != "wechat_native":
            continue
        if sep and (not value.strip() or ":" in value or not value.isprintable()):
            raise ValueError("微信定时投递地址无效，请使用群或好友的名称、ID 或管理员默认地址。")
        result.append((index, value.strip() if sep else "owner"))
    return result


def targets(delivery):
    """Persisted addresses must be IDs or reserved aliases, never unresolved searches."""
    values = tuple(value for _, value in requested_targets(delivery))
    if not all(map(valid_target, values)):
        raise ValueError("微信定时投递地址尚未解析成有效的好友或群 ID。")
    return values
