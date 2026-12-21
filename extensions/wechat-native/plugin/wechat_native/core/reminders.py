"""Native reminder targets. The caller supplies the scheduler's normalized delivery string."""
import json
import re

from .access import _person
from .addressing import _NEGATIVE, _NO_UPDATE, _parts, direct_recipient
from .proactive_pending import Invalid

_AUTH = "_wn_delivery"
_TOOLS = "_wn_tools"
_DENIED = "WeChat Native 例行任务仅可由管理员创建，收件人必须明确锁定。"
_SCOPE = "当前设置只允许管理员本人或文件传输助手作为例行任务收件人。"
_ROOM = re.compile(r"[A-Za-z0-9_-]{1,128}@chatroom")
_TOOL_TARGET = re.compile(
    r"""(?<![a-z0-9_])(?:wechat_send|mcp__wechat_native__send)\s*[({]\s*["']?target["']?\s*[:=]\s*"""
    r"""(?P<quote>["']?)(?P<target>[^"'\s,，)}]{1,128})(?P=quote)(?=\s*[,，)}])""", re.I)


def routine_recipient(words):
    """Handle a literal tool instruction as well as a natural-language recipient."""
    # A tool example quoted in the message body cannot change the recipient.
    instruction, _ = _parts(words)
    matches = [m for m in _TOOL_TARGET.finditer(words) if m.start() < len(instruction)]
    if not matches:
        return direct_recipient(words)
    if len(matches) != 1 or _NEGATIVE.search(_NO_UPDATE.sub("", words)):
        raise Invalid(_DENIED)
    return matches[0]["target"]


def valid_target(value):
    return bool(isinstance(value, str) and
                (value in ("owner", "filehelper") or _person(value) or _ROOM.fullmatch(value)))


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def requested_target(delivery):
    """Return a slot and its untrusted address. Only a resolved ID can be signed."""
    candidate = None
    for index, token in enumerate(delivery.split(",")):
        lane, _, value = token.strip().partition(":")
        if lane.casefold() == "wechat_native":
            if candidate is not None or ":" in value or not value.isprintable():
                raise ValueError(_DENIED)
            candidate = (index, value.strip() or "owner")
    return candidate


def unique_target(delivery):
    candidate = requested_target(delivery)
    if not candidate or not valid_target(candidate[1]):
        raise ValueError(_DENIED)
    return candidate[1]
