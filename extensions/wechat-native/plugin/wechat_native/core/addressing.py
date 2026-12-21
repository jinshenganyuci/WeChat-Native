"""Native send intent, exact addressee matching and bounded directory lookup."""
import re
import unicodedata

from .access import _person
from .proactive_pending import Invalid

_CONTROL = re.compile(r"/?(?:(确认|取消)发送[ \t]+([a-fA-F0-9]{8})|选择发送[ \t]+([a-fA-F0-9]{8})[ \t]+([1-9][0-9]?))")
_SEND = re.compile(r"发给|发送|发(?:个|一|下|条|图|文|视|语|到|消息|微信)|转发|通知|推送|传给|捎给|告诉|提醒|给.{1,80}?发|\bsend\b", re.I)
_LOOKUP = re.compile(r"通讯录|联系人|微信好友|微信群|群聊|群名|群号|wxid|微信号|(?:找|搜|查).{0,30}微信", re.I)
_SEND_TO = r"(?:转?发(?:送|(?:个|一条)?(?:消息|微信))?(?:给|到)|传给|推送(?:给|到)|\bsend\s+to)"
_ADDRESSEE = re.compile(rf"给[^给，。！？、,!?；;\n]{{1,128}}?(?:转?发|传送|推送)|{_SEND_TO}", re.I)
_RECIPIENT_END = r"(?=$|[\s，。！？、,!?；;]|[一这那][条张份个段组套则])"
_SCHEDULE = re.compile(r"定时|例行|每(?:隔)?[0-9一二三四五六七八九十半两]*(?:天|日|周|月|晚|早|小时|分钟|秒)|"
                       r"明[天早晚]|后天|今[天早晚](?:[^，。！？]{0,12})[0-9一二三四五六七八九十两]+[点时]|"
                       r"(?<!\d)[0-9]{1,2}[：:][0-9]{2}(?!\d)|分钟后|小时后|到点|\bcron\b", re.I)
_ROUTINE = re.compile(r"提醒|定时|例行任务|\bcron\b", re.I)
_NEGATIVE = re.compile(r"别发|别给|不要发|不要给|不用发|先不发|不发送|暂不发|取消发送|误发|如何发|怎么发|怎么给|只查|只搜索|只看|do not send|don't send", re.I)
_SELF = {"我", "我自己", "本人", "管理员", "管理员本人", "自己", "me", "self"}
_FILE = {"文件传输助手", "文件助手", "filehelper"}
_MAX_CONTACTS = 16


def _control(text):
    hit = _CONTROL.fullmatch(text.strip()) if isinstance(text, str) else None
    return ((hit[1] or "选择"), (hit[2] or hit[3]).lower(), int(hit[4]) if hit[4] else None) if hit else None


def _instructions(text):
    # Leave HH:MM intact while separating customary message-body delimiters.
    return re.split(r"(?<!\d)[：:]|[：:](?!\d)|[「“]|(?:正文|内容)(?:是|为)", text, maxsplit=1)[0]


def intent(text):
    if not isinstance(text, str):
        return False
    if _control(text):
        return True
    instruction = _instructions(text)
    if (_SCHEDULE.search(instruction) and not _NEGATIVE.search(instruction) and
            (_SEND.search(instruction) or _ROUTINE.search(instruction))):
        return True
    # "给我发张照片" in an ordinary conversation is a reply request.
    if (re.search(r"给我发(?!送?[给到])|发(?:送)?给我", instruction) and not _LOOKUP.search(instruction)
            and not re.search(r"微信|文件助手|文件传输助手|filehelper|@chatroom|wxid_", instruction, re.I)):
        return False
    return bool(_LOOKUP.search(instruction) or (_SEND.search(instruction) and (
        _ADDRESSEE.search(instruction) or re.search(
            r"微信|文件助手|文件传输助手|filehelper|群|@chatroom|wxid_|告诉.{1,30}[，：:]", text, re.I))))


def scheduled_intent(text):
    return isinstance(text, str) and bool(_SCHEDULE.search(_instructions(text)))


def is_command(event):
    data = event["data"]
    return data.get("kind") == "text" and bool(_control(data.get("text")))


def _value(value, limit, *, optional=False, multiline=False):
    if (not isinstance(value, str) or len(value) > limit or (not optional and not value.strip())
            or any(unicodedata.category(c) in ("Cc", "Cs") and
                   (not multiline or c not in "\t\r\n") for c in value)):
        raise Invalid("请检查收件人、正文或附件格式和长度。")
    return value if multiline else value.strip()


def _label(value):
    return "".join(c for c in (value or "") if not unicodedata.category(c).startswith("C")
                   and c not in "\u2028\u2029").strip()[:128]


def _display(row):
    return f"{'群聊' if row['type']=='room' else '好友'} · {row['name']}（{row['id']}）"


def lookup(service, query):
    """Resolve through the current clone directory. Never guess from a truncated result."""
    query = _value(query, 128)
    hits = {}
    cursor = ""
    for _ in range(4):
        page = service.phone.contacts(q=query, cursor=cursor, limit=100)
        for item in page["items"]:
            target = item["target"]
            wxid = target.get("id")
            if not isinstance(wxid, str):
                continue
            if not ((target.get("type") == "contact" and _person(wxid) and item.get("is_friend") is True)
                    or (target.get("type") == "room" and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}@chatroom", wxid))):
                continue
            labels = [_label(item.get(k)) for k in ("remark", "nickname")]
            name = " / ".join(dict.fromkeys(filter(None, labels))) or _label(item.get("display_name")) or wxid
            hits[wxid] = {"type": target["type"], "id": wxid, "name": name}
        cursor = page.get("next_cursor")
        if not cursor:
            break
        if len(hits) > _MAX_CONTACTS:
            break
    if query in hits and (query.startswith("wxid_") or query.endswith("@chatroom")):
        return [hits[query]]
    if cursor or len(hits) > _MAX_CONTACTS:
        names = "\n".join(_display(r) for r in list(hits.values())[:_MAX_CONTACTS])
        raise Invalid("匹配结果过多，未选择收件人。请提供更完整的名称、wxid 或群 ID。\n" + names)
    return list(hits.values())


def _addresses(instruction, names):
    """Check the addressee in the first delivery phrase, excluding the message body."""
    hit = _ADDRESSEE.search(instruction)
    if hit is None:
        return False
    label = "(?:" + "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True)) + ")"
    return bool(re.match(
        rf"给\s*{label}\s*(?:的微信\s*)?(?:转?发|传送|推送)(?!送?[给到])"
        rf"|{_SEND_TO}\s*{label}(?:的微信)?{_RECIPIENT_END}",
        instruction[hit.start():], re.I))
