"""Resolve structured contact arguments against the active phone directory."""
import re
import unicodedata

from .access import _person
from .proactive_pending import Ambiguous, Invalid

_ROOM_ID = re.compile(r"[A-Za-z0-9_-]{1,128}@chatroom")
_SELF = {"我", "我自己", "我本人", "我微信", "我的微信", "本人", "管理员", "管理员本人", "自己", "me", "self", "owner"}
_FILE = {"文件传输助手", "文件助手", "filehelper"}


def _value(value, limit=None, *, optional=False, multiline=False):
    if (not isinstance(value, str) or (limit is not None and len(value) > limit)
            or (not optional and not value.strip()) or any(
                unicodedata.category(c) in ("Cc", "Cs") and not (multiline and c in "\t\r\n") for c in value)):
        raise Invalid("参数应为有效的字符串。" + (f"最多 {limit} 个字符。" if limit else ""))
    return value if multiline else value.strip()


def _label(value):
    return "".join(c for c in (value or "") if not unicodedata.category(c).startswith("C")
                   and c not in "\u2028\u2029").strip()


def _display(row):
    return f"{'群聊' if row['type']=='room' else '好友'} · {row['name']}（{row['id']}）"


def directory(fetch, query):
    cursor, seen = "", set()
    while True:
        page = fetch(q=query, cursor=cursor, limit=200)
        yield from page["items"]
        cursor = page.get("next_cursor")
        if not cursor:
            return
        if cursor in seen:
            raise Invalid("手机通讯录分页游标重复，无法核实完整结果。")
        seen.add(cursor)


def lookup(service, query):
    query = _value(query, 256, optional=True)
    hits = {}
    for item in directory(service.phone.contacts, query):
        target = item["target"]
        uid, kind = target.get("id"), target.get("type")
        if not (isinstance(uid, str) and (
                kind == "contact" and _person(uid) and item.get("is_friend") is True
                or kind == "room" and _ROOM_ID.fullmatch(uid))):
            continue
        labels = [_label(item.get(k)) for k in ("remark", "nickname")]
        name = " / ".join(dict.fromkeys(filter(None, labels))) or _label(item.get("display_name")) or uid
        hits[uid] = {"type": kind, "id": uid, "name": name}
        if uid == query and (query.startswith("wxid_") or _ROOM_ID.fullmatch(query)):
            return [hits[uid]]
    return list(hits.values())


def unique(rows, query, *, room=None):
    """IDs take precedence. A directory substring must never redirect a stale ID."""
    exact = [row for row in rows if query == row["id"]]
    if not exact and not (query.startswith("wxid_") or query.endswith("@chatroom")):
        exact = [row for row in rows if query in row["name"].split(" / ")] or rows
    if not exact:
        raise Invalid("未在目标群找到该成员。" if room else "未在当前微信通讯录中找到该好友或群。")
    if len(exact) > 1:
        raise Ambiguous("匹配到多个群成员。" if room else "匹配到多个好友或群。", exact, room=room)
    return exact[0]
