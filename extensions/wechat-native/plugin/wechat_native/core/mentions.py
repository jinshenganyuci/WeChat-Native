"""Resolve an individual against one room. Never use private address-book notes as public text."""
import unicodedata

from .access import _person
from .addressing import _MAX_CONTACTS, _value, lookup
from .phone import PhoneError
from .proactive_pending import Invalid


_BROADCAST = {"all", "所有人", "全体成员", "everyone"}


def room(service, query):
    rows = [row for row in lookup(service, query) if row["type"] == "room"]
    if len(rows) != 1:
        raise Invalid("请先查找并指定唯一微信群，重名时请用完整群 ID。")
    return rows[0]


def _nickname(item, member_id):
    name = item.get("nickname")
    if (not isinstance(name, str) or not 1 <= len(name) <= 128 or name.strip() != name
            or name.casefold() in _BROADCAST or any(c in "@＠\u2028\u2029\u2005" or
                unicodedata.category(c).startswith("C") for c in name)):
        return member_id
    return name


def members(service, room_id, query):
    query = _value(query, 128)
    if query.lstrip("@＠").strip().casefold() in _BROADCAST:
        raise Invalid("一次只能 @ 一名群成员，不能 @ 所有人。")
    rows = {}
    cursor = ""
    for _ in range(4):
        page = service.phone.members(room_id, q=query, cursor=cursor, limit=100)
        for item in page["items"]:
            target = item["target"]
            uid = target.get("id")
            if target.get("type") == "contact" and _person(uid) and uid.casefold() not in _BROADCAST:
                rows[uid] = {"id": uid, "name": _nickname(item, uid)}
        cursor = page.get("next_cursor")
        if not cursor or len(rows) > _MAX_CONTACTS:
            break
    if query in rows and query.startswith("wxid_"):
        return [rows[query]]
    if cursor or len(rows) > _MAX_CONTACTS:
        raise Invalid("匹配的群成员过多，请使用更完整的昵称或微信 ID。")
    return list(rows.values())


def prepare(service, row, query, text):
    if row["type"] != "room":
        raise Invalid("只能在已指定的微信群内 @ 单个成员。")
    try:
        service.phone.require_capability("room_mention", "send")
        choices = members(service, row["id"], query)
    except PhoneError:
        raise Invalid("手机未就绪或不支持原生群 @，请检查分身 Hook 和守护进程。没有改发普通文字。") from None
    if not choices:
        raise Invalid("这个群里没有匹配的成员，请核对群和成员。")
    if len(choices) != 1:
        raise Invalid("群成员重名，请指定唯一的微信 ID。\n" + "\n".join(
            f"{member['name']}（{member['id']}）" for member in choices))
    member = choices[0]
    if not text.strip() or "\u2005" in text or len(f"@{member['name']}\u2005{text}") > 8000:
        raise Invalid("请提供 @ 之后的正文，整条消息最多 8000 个字符。")
    return {"choices": [row], "member": member, "text": f"@{member['name']}\u2005{text}", "media": []}


def verify(service, room_id, member):
    try:
        service.phone.require_capability("room_mention", "send")
        current = members(service, room_id, member["id"])
    except PhoneError:
        raise Invalid("无法核实当前群成员或手机 @ 能力，没有发送。") from None
    if [row for row in current if row["id"] == member["id"]] != [member]:
        raise Invalid("被 @ 的成员已变更或已离群。没有发送，请重新核实。")
