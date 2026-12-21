"""Native reminder targets. The caller supplies the scheduler's normalized delivery string."""
import json
import re

from .access import _person

_AUTH = "_wn_delivery"
_DENIED = "WeChat Native 例行任务仅可由管理员创建，收件人必须明确锁定。"
_SCOPE = "当前设置只允许管理员本人或文件传输助手作为例行任务收件人。"
_ROOM = re.compile(r"[A-Za-z0-9_-]{1,128}@chatroom")


def valid_target(value):
    return bool(isinstance(value, str) and
                (value in ("owner", "filehelper") or _person(value) or _ROOM.fullmatch(value)))


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def unique_target(delivery):
    candidates = []
    for token in delivery.split(","):
        lane, _, value = token.strip().partition(":")
        if lane.casefold() == "wechat_native":
            candidate = value.strip() or "owner"
            if not valid_target(candidate):
                raise ValueError(_DENIED)
            candidates.append(candidate)
    if len(candidates) != 1:
        raise ValueError(_DENIED)
    return candidates[0]
