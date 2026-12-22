"""Prepare real mentions from public room membership, never from private notes."""
from functools import partial
import unicodedata

from .access import _person
from .addressing import _value, directory, unique
from .proactive_pending import Invalid

_BROADCAST = {"all", "所有人", "全体成员", "everyone"}


def _nickname(name):
    if (not isinstance(name, str) or not 1 <= len(name) <= 128 or name.strip() != name
            or name.casefold() in _BROADCAST or any(c in "@＠\u2028\u2029\u2005" or
                unicodedata.category(c).startswith("C") for c in name)):
        return None
    return name


def members(service, room_id, query=""):
    query = _value(query, 256, optional=True)
    rows = {}
    for item in directory(partial(service.phone.members, room_id), query):
        target = item["target"]
        uid = target.get("id")
        if target.get("type") == "contact" and _person(uid) and uid.casefold() not in _BROADCAST:
            # Older phones may put a private contact remark in display_name.
            # Only use public names for the text of a native mention.
            labels = list(dict.fromkeys(filter(None, (_nickname(item.get(k)) for k in ("room_nickname", "nickname")))))
            rows[uid] = {"id": uid, "name": labels[0] if labels else uid}
            if len(labels) > 1:
                rows[uid]["labels"] = labels
            if query == uid and query.startswith("wxid_"):
                return [rows[uid]]
    return list(rows.values())


def resolve(service, row, queries):
    if row["type"] != "room":
        raise Invalid("原生 @ 需要微信群目标。")
    room_id = row["id"]
    people = {}
    for query in queries:
        if query.casefold() in _BROADCAST:
            raise Invalid("当前微信接口需要指定实际群成员，尚不支持原生全员广播。")
        person = unique(members(service, room_id, query), query, room=room_id)
        people[person["id"]] = person
    return list(people.values())
