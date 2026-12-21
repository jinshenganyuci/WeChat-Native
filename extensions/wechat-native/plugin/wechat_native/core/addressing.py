"""Native send intent, exact addressee matching and bounded directory lookup."""
import re
import unicodedata

from .access import _person
from .proactive_pending import Invalid

_CONTROL = re.compile(r"/?(?:(确认|取消)发送[ \t]+([a-fA-F0-9]{8})|选择发送[ \t]+([a-fA-F0-9]{8})[ \t]+([1-9][0-9]?))")
_ROOM_ID = r"[A-Za-z0-9_-]{1,128}@chatroom"
_ROOM_LABEL = r"群(?:聊)?[ \t]*(?:ID|号)"
_CLAUSE = r"[^，。！？、,!?；;：:「“\r\n]"
_ROOM_ADDRESS = rf"(?:在|到|往|向|去|给){_CLAUSE}{{0,80}}?(?:群(?:聊)?(?:里|内|中)?|{_ROOM_ID})[ \t]*"
# Require an explicit conjunction after a send phrase. Bare @ text can be the message body.
_SEND_AND_MENTION = (r"转?发(?:送)?(?:一?条|个)?(?:微信|消息|信息|通知|文字)"
                     r"[ \t]*(?:[，,][ \t]*)?(?:并且?|同时|顺便|然后|再)[ \t]*")
_MENTION = re.compile(rf"{_ROOM_ADDRESS}(?:{_SEND_AND_MENTION})?"
                      r"(?:[@＠][ \t]*(?!chatroom\b)|艾特[ \t]*)[^\s@＠，。！？、,!?；;：:]", re.I)
_SEND = re.compile(r"发给|发送|发(?:个|一|下|条|图|文|视|语|到|消息|微信)|转发|通知|推送|投递|传给|捎给|告诉|提醒|给.{1,80}?发|\bsend\b"
                   rf"|{_ROOM_ADDRESS}(?:转?发|推送|传送)", re.I)
_LOOKUP = re.compile(rf"通讯录|联系人|微信好友|微信群|群聊|群名|群成员|{_ROOM_LABEL}|wxid|微信号|(?:找|搜|查).{{0,30}}微信", re.I)
_SEND_TO = r"(?:(?:转?发(?:送|(?:个|一?条)?(?:消息|微信))?|推送|投递|传送)(?:给|到|至)|传给|捎给|\bsend\s+to)"
_TO_PERSON = r"(?:给|(?:向|往)(?=我(?:的)?微信))"
_ADDRESSEE = re.compile(rf"{_TO_PERSON}[^给，。！？、,!?；;\n]{{1,128}}?(?:转?发|传送|推送)|{_SEND_TO}", re.I)
_RECIPIENT_END = r"(?=$|[\s，。！？、,!?；;]|[一这那][条张份个段组套则])"
_SCHEDULE = re.compile(r"定时|例行|一次性任务|计划任务|每(?:隔)?[0-9一二三四五六七八九十半两]*(?:天|日|周|月|晚|早|小时|分钟|秒)|"
                       r"明[天早晚]|后天|今[天早晚](?:[^，。！？]{0,12})[0-9一二三四五六七八九十两]+[点时]|"
                       r"(?<!\d)[0-9]{1,2}[：:][0-9]{2}(?!\d)|分钟后|小时后|到点|\bcron\b", re.I)
_ROUTINE = re.compile(r"提醒|定时|例行任务|\bcron\b", re.I)
_NEGATIVE = re.compile(r"别发|别给|不要发|不要给|不用发|先不发|不发送|暂不发|取消发送|误发|如何发|怎么发|怎么给|只查|只搜索|只看|do not send|don't send"
                       r"|(?:不要|别|禁止|不用|不能|先不|暂不)(?:再|帮我|用|使用|通过|往|向|在|去)*微信"
                       r"|(?:不要|禁止|别|不许|不能|暂不|不用)(?:再)?(?:转发|投递|推送|发送)"
                       r"|(?:查看|看看|搜索|找一下|查一下).{0,80}?(?:发的|发送的|发过的|给.{1,32}?的)(?:消息|信息|微信|记录)"
                       rf"|(?:不要|别|不用|先不|暂不)(?:帮我)?(?:{_ROOM_ADDRESS}(?:转?发|推送|传送|[@＠]|艾特)"
                       rf"|{_TO_PERSON}|{_SEND_TO}|(?:把|将){_CLAUSE}{{1,128}}?(?:{_SEND_TO}|发送|推送))", re.I)
_BODY_DELIMITER = re.compile(r'(?<!\d)[：:](?!//)|[：:](?!\d|//)|[「『“‘"]|(?:正文|内容)(?:是|为)')
_LABEL_END = re.compile(rf"{_ROOM_LABEL}[ \t]*$", re.I)
_LABELLED_ROOM = re.compile(
    rf"[ \t]*(?P<quote>`?)(?P<room>{_ROOM_ID})(?P=quote)[ \t]*(?=$|[，。；,;]|转?发|推送|传送|[@＠]|艾特)", re.I)
_NO_UPDATE = re.compile(r"(?:没有|没|无)(?:任何)?(?:更新|新内容|新消息|变化)(?:的?时候?)?[\s，,则就]*"
                        r"(?:不要|不用|无需|不|别)(?:再)?(?:发送|推送|发)(?:消息|通知)?(?=$|[，。；,;或\s])")
_QUOTED_ADDRESS = re.compile(
    r"(?:给|在|向|往|去|到|至)(?:指定(?:的)?)?(?:微信)?(?:好友|联系人|群聊?)?\s*$")
_QUOTED_NAME = re.compile(r'(?P<open>[「『“‘"])(?P<label>[^「」『』“”‘’"\r\n]{1,128})(?P<close>[」』”’"])'
                          r"(?=\s*(?:$|发|转发|推送|传送|投递|[@＠]|艾特|里|内|中|[，。；,;：:]))")
_SELF = {"我", "我自己", "我微信", "我的微信", "本人", "管理员", "管理员本人", "自己", "me", "self"}
_FILE = {"文件传输助手", "文件助手", "filehelper"}
_MAX_CONTACTS = 16


def _control(text):
    hit = _CONTROL.fullmatch(text.strip()) if isinstance(text, str) else None
    return ((hit[1] or "选择"), (hit[2] or hit[3]).lower(), int(hit[4]) if hit[4] else None) if hit else None


def _parts(text):
    # A colon after the job heading introduces the instruction, not a literal WeChat body.
    text = re.sub(r"^([^，。！？：:\n]{0,24}(?:定时|例行|一次性|计划)任务)\s*[：:]", r"\1 ", text, count=1)
    delimiter = _BODY_DELIMITER.search(text)
    if delimiter is None:
        return text, ""
    # Skip the first colon only when it introduces a labelled, exact room ID
    # followed by the action. Keep the next delimiter as the start of the body.
    pos = delimiter.start()
    if (_QUOTED_ADDRESS.search(text[:pos]) and (name := _QUOTED_NAME.match(text, pos))
            and name["open"] + name["close"] in ('「」', '『』', '“”', '‘’', '""')):
        text = text[:pos] + name["label"] + text[name.end():]
        delimiter = _BODY_DELIMITER.search(text)
        if delimiter is None:
            return text, ""
        pos = delimiter.start()
    if (delimiter.group() in ("：", ":") and _LABEL_END.search(text[:pos])
            and (address := _LABELLED_ROOM.match(text, delimiter.end()))):
        # Desktop may render the ID as inline code. Only normalize that exact
        # ID for intent detection, so quotes in message bodies stay inert.
        text = f"{text[:pos]} {address['room']} {text[address.end():]}"
        delimiter = _BODY_DELIMITER.search(text)
        if delimiter is None:
            return text, ""
    return text[:delimiter.start()], text[delimiter.start():]


def _instructions(text):
    instruction = _parts(text)[0]
    return _NO_UPDATE.sub("", instruction) if _SCHEDULE.search(instruction) else instruction


_DIRECT = re.compile(
    rf"(?:给|向|像(?=我的微信群)|往|(?<!现)在|去|到(?=微信群|群))\s*(?P<before>[^给向往在去到，。！？、,!?；;\n]{{1,160}}?)\s*"
    rf"(?=(?:转?发(?:送)?|推送|传送|投递)(?!工具|[给到至送发群里内中部门])|[@＠](?!chatroom\b)|艾特)"
    rf"|(?:{_SEND_TO}|通知|告诉)\s*(?P<after>[^，。！？、,!?；;\n]{{1,160}})", re.I)
_UNSPECIFIED = {"他", "她", "它", "他们", "她们", "这个人", "那个人", "这个群", "那个群", "群", "好友", "群聊"}


def direct_recipient(words):
    """Extract the owner's original search term. Never narrow a name to a model-selected ID."""
    instruction = _NO_UPDATE.sub("", _instructions(words))
    hit = _DIRECT.search(instruction)
    if not hit or _NEGATIVE.search(instruction) or not (_SEND.search(instruction) or mention_intent(words)):
        raise Invalid("请在本轮明确指定要发送到的微信好友或群。")
    raw = (hit["before"] or hit["after"]).strip()
    if hit["after"]:
        raw = re.split(r"\s+(?:说|内容|正文|告诉|提醒)|(?:一条|一份|一个)(?:消息|微信|通知|文件)", raw, maxsplit=1)[0]
    # Strip only address syntax. Keep the group suffix in names like “日报群”.
    raw = re.sub(r"^指定(?:的)?(?=微信群|微信好友)", "", raw)
    if re.match(r"^(?:我的?)?微信群聊?", raw):
        raw = re.sub(r"[里内中]$", "", raw)
    raw = re.sub(r"^(?:(?:我的?)?微信(?:群聊?|好友|联系人)\s*|(?:好友|联系人)\s*|群聊?\s+)", "", raw).strip()
    raw = re.sub(rf"^(?:{_ROOM_LABEL}|群聊?|好友|微信号)\s*(?=[\x60]?(?:{_ROOM_ID}|wxid_))", "", raw, flags=re.I)
    raw = re.sub(r"(?<=群)[里内中]$", "", raw).strip().strip("\x60")
    if raw in {"我微信里", "我的微信里", "我微信上", "我的微信上"}:
        raw = raw[:-1]
    if not raw or raw in _UNSPECIFIED:
        raise Invalid("请在本轮明确指定收件人的名称、微信 ID 或群 ID。")
    return _value(raw, 128)


def check_direct_content(words, text, media, member):
    """A literal instruction cannot be replaced by tool output or additional files."""
    instruction, body = _parts(words)
    if member is not None:
        match = _MENTION.search(instruction)
        if not match or not re.match(re.escape(_value(member, 128)) + r"(?=$|[\s，。！？、,!?；;]|说|发消息|发送)",
                                     instruction[match.end()-1:]):
            raise Invalid("请使用本轮明确指定的群成员昵称或微信 ID。")
    if not body:
        said = re.search(r"(?:消息|微信|通知|文字|发(?:送)?)\s*[，,]?\s*说\s*(.+)$", instruction)
        body = said[1] if said else ""
        # Short plain-text requests often omit the colon entirely, e.g. “在日报群发在”.
        address = _DIRECT.search(instruction)
        if (not body and address and address["before"] and member is None
                and not re.search(r"把|查|整理|生成|转发|下载|文件|附件|图片|视频|照片|报告|数据|更新|日志|新闻|结果", instruction)):
            tail = instruction[address.end():].strip()
            plain = re.fullmatch(r"发(?:送)?\s*(?!送|一|个|条|下|消息|微信|通知|给|到|\s)([^，。！？,!?\s]{1,16})", tail)
            if plain:
                body = plain[1]
    else:
        body = re.sub(r"^(?:(?:正文|内容)(?:是|为))?\s*[：:]?\s*", "", body)
    body = body.strip()
    if len(body) >= 2 and body[0]+body[-1] in ('「」', '『』', '“”', '‘’', '""'):
        body = body[1:-1]
    if body and (text != body or (media and not re.search(r"文件|附件|图片|视频|照片|报告|文档", instruction))):
        raise Invalid("请原样使用本轮指定的微信正文，不能添加其他内容或附件。")


def mention_intent(text):
    """Recognize a request to mention someone in a group, excluding quoted body text."""
    if not isinstance(text, str):
        return False
    instruction = _instructions(text)
    return bool(_MENTION.search(instruction) and not _NEGATIVE.search(instruction))


def intent(text):
    if not isinstance(text, str):
        return False
    if _control(text):
        return True
    instruction = _instructions(text)
    if _MENTION.search(instruction) and not _NEGATIVE.search(instruction):
        return True
    if (_SCHEDULE.search(instruction) and not _NEGATIVE.search(instruction) and
            (_SEND.search(instruction) or _ROUTINE.search(instruction))):
        return True
    # "给我发张照片" in an ordinary conversation is a reply request.
    if (re.search(r"给我发(?!送?[给到])|发(?:送|(?:个|一?条)?消息)?给我", instruction) and not _LOOKUP.search(instruction)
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
                    or (target.get("type") == "room" and re.fullmatch(_ROOM_ID, wxid))):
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
        rf"{_TO_PERSON}\s*{label}\s*(?:的?微信[里上]?\s*)?(?:转?发|传送|推送)(?!送?[给到])"
        rf"|{_SEND_TO}\s*{label}(?:的?微信[里上]?)?{_RECIPIENT_END}",
        instruction[hit.start():], re.I))
