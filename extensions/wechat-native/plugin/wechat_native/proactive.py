"""Owner-initiated WeChat delivery. A model can propose, never approve, a recipient."""
from __future__ import annotations

from dataclasses import dataclass
from collections import OrderedDict
from pathlib import Path
import hashlib
import json
import re
import threading
import time
import unicodedata

from . import favorites, proactive_pending as pending
from .access import AccessError, _person
from .outbound import Unsendable, attachment_hint
from .proactive_pending import Invalid, digest

TOOL = "wechat_send"
_DENIED = "只有管理员的微信私聊和 WebUI 主智能体可以使用主动发送。"
_UNAVAILABLE = "无法核实本次请求的结果，请先检查微信或任务记录，避免重复发送。"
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
_CARDS = OrderedDict()
_LOCK = threading.RLock()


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


def _cache(key, text=None):
    with _LOCK:
        now = time.monotonic()
        while _CARDS and next(iter(_CARDS.values()))[0] < now:
            _CARDS.popitem(last=False)
        if text is not None:
            _CARDS.pop(key, None)
            _CARDS[key] = (now + pending.TTL, text)
            if len(_CARDS) > 64:
                _CARDS.popitem(last=False)
        return _CARDS.get(key, (0, None))[1]


def card(ticket):
    if favorites.owner_ticket(ticket):
        return _cache(("owner_dm", ticket.thread, ticket.event["event_id"]))


def web_card(session_id, turn_id):
    return _cache(("webui", session_id, turn_id))


@dataclass(frozen=True)
class Actor:
    source: str
    owner: str
    session: str
    turn: str
    words: str
    binding: dict
    live: object

    @property
    def scope(self):
        return digest([self.source, self.owner, self.session, self.binding])

    def guard(self, service):
        from . import dispatch
        if (not self.live() or self.source not in ("owner_dm", "webui")
                or not self.session or not self.turn or not self.owner
                or service.phone.binding != self.binding or dispatch.owner_id(service) != self.owner):
            raise Invalid(_DENIED)


def _dm(service, event, token, words, live):
    if not live() or not favorites._verified_owner(service, event, token):
        raise Invalid(_DENIED)
    thread = hashlib.sha256(token.partition(".")[0].encode()).hexdigest()[:24]
    return Actor("owner_dm", event["data"]["sender_id"], thread, event["event_id"], words, event["binding"],
                 lambda: live() and favorites._verified_owner(service, event, token))


def _context():
    from agent.delegation_context import is_delegated_child_context
    from gateway.session_context import bound_session_env
    from hermes_constants import get_hermes_home
    from hermes_cli.plugin_session import fork_origin
    if is_delegated_child_context() or fork_origin() or bound_session_env("HERMES_CRON_SESSION"):
        raise Invalid(_DENIED)
    turn = favorites._SCOPE.get()
    if turn:
        adapter, ticket, prepared = turn
        service = adapter.service
        event, token = ticket.event, ticket.token
        sender = event["data"]["sender_id"]
        expected = {"PLATFORM": "wechat_native", "USER_ID": sender, "ACTOR_ID": sender, "CHAT_ID": sender,
                    "CHAT_TYPE": "dm", "THREAD_ID": ticket.thread, "MESSAGE_ID": event["event_id"]}

        def live():
            return (service is not None and adapter.service is service and adapter.halt and not adapter.halt.is_set()
                    and adapter._tickets.get(event["event_id"]) is ticket and favorites.owner_ticket(ticket)
                    and get_hermes_home() == service.profiles.path("default")
                    and all(bound_session_env("HERMES_SESSION_" + k) == v for k, v in expected.items())
                    and bound_session_env("HERMES_SESSION_PROFILE") in ("", "default"))

        words = favorites.owner_words(event, prepared)
        if _control(words) and event["data"]["kind"] != "text":
            raise Invalid(_DENIED)
        return service, _dm(service, event, token, words, live)
    from . import dispatch, webctx
    from .service import Service
    evidence = webctx.current()
    if not evidence:
        raise Invalid(_DENIED)
    sid, turn_id, words = evidence
    service = Service()
    return service, Actor("webui", dispatch.owner_id(service), sid, turn_id, words, service.phone.binding,
                          lambda: webctx.current() == evidence)


def invalidate(service, event, token):
    actor = _dm(service, event, token, "", lambda: True)
    pending.invalidate_scope(service, actor.scope)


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


def _resolve(service, actor, query):
    instruction = _instructions(actor.words)
    key = query.casefold()
    if key in _SELF or query == actor.owner:
        if not _addresses(instruction, _SELF | {actor.owner, "我本人"}):
            raise Invalid("请明确指定发送给管理员本人。")
        return [{"id": actor.owner, "type": "contact", "name": "管理员本人"}]
    if key in _FILE:
        if not _addresses(instruction, _FILE):
            raise Invalid("请明确指定文件传输助手。")
        return [{"id": "filehelper", "type": "contact", "name": "文件传输助手"}]
    choices = lookup(service, query)
    if len(choices) == 1 and choices[0]["id"] == actor.owner and not _addresses(instruction, {query}):
        raise Invalid("请在发送要求中明确指定管理员本人。")
    return choices


def _spec(args):
    allowed = {"action", "target", "prompt", "name", "schedule"}
    if set(args) - allowed:
        raise Invalid("定时任务请指定执行时间和任务内容。")
    spec = {"schedule": _value(args.get("schedule"), 160),
            "prompt": _value(args.get("prompt"), 10000, multiline=True)}
    if "name" in args:
        spec["name"] = _value(args["name"], 120)
    return spec


def _payload(service, actor, args, choices):
    if args["action"] == "schedule":
        if not scheduled_intent(actor.words):
            raise Invalid("请在本轮明确要求创建定时任务。")
        return dict(choices=choices, spec=_spec(args))
    if set(args) - {"action", "target", "text", "media"}:
        raise Invalid("发送参数不正确。")
    text = _value(args.get("text", ""), 32000, optional=True, multiline=True)
    files = args.get("media", [])
    if not isinstance(files, list) or len(files) > 10 or (not text.strip() and not files):
        raise Invalid("请提供要发送的文字或最多 10 个附件。")
    payload = dict(choices=choices, text=text, media=[])
    if not files:
        return payload
    try:
        # A tool argument hasn't passed through the Gateway's MEDIA extractor.
        from gateway.platforms.base import validate_media_delivery_path
        for filename in files:
            path = Path(_value(filename, 4096)).expanduser().absolute()
            resolved = validate_media_delivery_path(str(path))
            if not resolved:
                raise Unsendable("文件不存在，或 Hermes 的媒体策略不允许发送此文件。")
            item = service.spool.snapshot(Path(resolved), service.profiles.path("default"), True, filename=path.name)
            payload["media"].append(item)
    except Exception as exc:
        pending.discard(service, payload)
        raise Invalid(attachment_hint(exc)) from None
    return payload


def _preview(body, code):
    choices = body["choices"]
    many = len(choices) > 1
    lines = ["微信发送确认单 · 尚未发送" if "spec" not in body else "微信定时任务确认单 · 尚未创建"]
    if many:
        lines += ["找到多个候选，请先选择唯一收件人。"]
        lines += [f"{i}. {_display(r)}" for i, r in enumerate(choices, start=1)]
    else:
        lines += [_display(choices[0])]
    if "spec" in body:
        spec = body["spec"]
        lines += ["任务名称　" + spec.get("name", "未命名"), "执行时间　" + spec["schedule"],
                  "任务内容", spec["prompt"], "确认后将按上述目标定时投递，无需再次确认。"]
    else:
        if body["text"]:
            lines += ["拟发送正文", body["text"]]
        for file in body["media"]:
            size = Path(file["path"]).stat().st_size
            label = {"video": "视频", "native_gif": "GIF", "image": "图片", "file": "文件"}[file["type"]]
            if file["type"] != "file":
                label += "（不兼容时发送原文件）"
            lines += [f"附件　{file['filename']} · {label} · {size} 字节", "SHA-256 " + file["sha256"]]
    lines += ["请在当前对话 10 分钟内单独回复", f"选择发送 {code} 序号" if many else f"确认发送 {code}", f"取消发送 {code}"]
    return "\n".join(lines)


def _deliver(service, actor, body, origin, code=""):
    from . import dispatch
    actor.guard(service)
    row = body["choices"][0]
    target = row["id"]
    personal = target in ("filehelper", actor.owner)
    if not personal:
        if not code or origin == actor.turn:
            raise Invalid(_DENIED)
        current = [item for item in lookup(service, target) if item["id"] == target]
        if current != [row]:
            raise Invalid("联系人已变更或已不在通讯录中。没有发送，请重新核实。")
    if not dispatch.sandbox_allows(actor.owner, target):
        raise Invalid("当前设置只允许管理员本人和文件传输助手。本次未发送，也没有创建定时任务。")
    if code:
        # The approved bytes are bound to the immutable copy, never to the
        # original path. Detect corruption before dispatch starts any upload.
        from .outbox import prepare_parts
        media = body.get("media", [])
        if media and not prepare_parts(media, service.spool.root):
            raise Invalid("附件已失效，请重新发起。")
        for item in media:
            with Path(item["path"]).open("rb") as file:
                if hashlib.file_digest(file, "sha256").hexdigest() != item["sha256"]:
                    raise Invalid("附件内容已变化，没有发送。")
    actor.guard(service)
    private = actor.source == "owner_dm"
    if "spec" in body:
        from . import routines
        try:
            result = routines.create_confirmed(service, actor.owner, target, body["spec"],
                                               origin if private else "", actor.turn if private and not personal else "",
                                               code if not personal else "", request_id=origin)
        except ValueError as exc:
            raise Invalid("定时任务未创建，请检查收件人和执行时间。") from exc
        return {"state": "scheduled", "message": f"已创建微信定时任务，固定投递到{_display(row)}。任务编号 {result['id']}"}
    confirmation = ""
    if not personal:
        confirmation = (actor.turn + ":" + code) if private else digest([actor.scope, origin, actor.turn, code, body])
    result = dispatch.deliver(service, source=actor.source, target=target,
                              operation=origin if private else digest([actor.scope, origin]),
                              text=body["text"], media=body["media"], event_id=origin if private else "",
                              confirmation=confirmation, live=actor.live)
    state = result["state"]
    if state == "sent":
        reply = f"微信已确认发送给{_display(row)}，共 {result['sent']} 条。"
    elif state == "unknown":
        reply = "暂未收到完整微信回执，已停止继续发送。请先核实，不要重复发送。"
    elif state == "denied":
        reply = "微信拒绝了这次发送，请检查权限和目标。"
    elif state == "conflict":
        reply = "本次请求已被使用，请先检查原发送结果。"
    else:
        reply = f"微信发送未全部完成，已确认 {result.get('sent', 0)} 条。请先检查微信。"
    return {"state": state, "message": reply}


def _control_request(service, actor, control):
    action, code, index = control
    body, origin, next_code = pending.take(service, actor, code, action, index)
    if next_code:
        return {"state": "pending", "message": _preview(body, next_code)}
    try:
        if action == "取消":
            return {"state": "cancelled", "message": "已取消这份确认单，没有发送或创建任务。"}
        return _deliver(service, actor, body, origin, code)
    finally:
        pending.discard(service, body)


def _request(service, actor, args):
    actor.guard(service)
    control = _control(actor.words)
    if control:
        # Neither code nor selection nor the confirm/cancel decision comes from the model.
        return _control_request(service, actor, control)
    if not isinstance(args, dict) or args.get("action") not in ("send", "search", "schedule"):
        raise Invalid("请在原对话中单独回复确认单上的完整指令。")
    query = _value(args.get("target"), 128)
    if not intent(actor.words):
        raise Invalid("请先明确要求查找微信联系人或发送微信消息。")
    if args["action"] == "search":
        rows = lookup(service, query)
        actor.guard(service)
        return {"state": "contacts", "items": rows, "message":
                ("微信通讯录匹配项\n" + "\n".join(_display(row) for row in rows)) if rows else "没有找到匹配的好友或群。"}
    instruction = _instructions(actor.words)
    if not _SEND.search(instruction) or _NEGATIVE.search(instruction):
        raise Invalid("本轮没有明确的微信发送请求。")
    if scheduled_intent(actor.words) and args["action"] == "send" and not re.search(r"现在就发|立即发送", instruction):
        raise Invalid("检测到定时要求，不能立即发送。请改用定时任务。")
    choices = _resolve(service, actor, query)
    if not choices:
        raise Invalid("没有找到符合条件的微信好友或群，没有发送。")
    actor.guard(service)
    body = _payload(service, actor, args, choices)
    saved = False
    try:
        actor.guard(service)
        if len(choices) != 1 or choices[0]["id"] not in (actor.owner, "filehelper"):
            code = pending.issue(service, actor, body)
            saved = True
            return {"state": "choose" if len(choices) > 1 else "pending", "message": _preview(body, code)}
        return _deliver(service, actor, body, actor.turn)
    finally:
        if not saved:
            pending.discard(service, body)


def _run(service, actor, args):
    key = (actor.source, actor.session, actor.turn)
    render = True
    try:
        result = _request(service, actor, args)
        actor.guard(service)
    except Invalid as problem:
        result = {"state": "denied", "message": str(problem)}
        # Reject a model's unauthorized tool attempt without replacing an
        # otherwise ordinary reply. Explicit user decisions still get a receipt.
        render = _control(actor.words) is not None
    except AccessError:
        return {"error": _DENIED}
    except Exception:
        result = {"state": "unknown", "message": _UNAVAILABLE}
    if not actor.live():
        return {"error": _DENIED}
    if render:
        with _LOCK:
            old = _cache(key)
            if not old or result["state"] in ("pending", "choose", "sent", "scheduled", "cancelled"):
                _cache(key, result["message"])
    return result


def command(service, event, token, *, live):
    if not is_command(event):
        return None
    try:
        actor = _dm(service, event, token, event["data"]["text"], live)
        return _run(service, actor, {}).get("message", "")
    except (Invalid, AccessError):
        return ""


def _tool(args, **_):
    try:
        service, actor = _context()
        result = _run(service, actor, args)
        if result.get("state") in ("pending", "choose"):
            # The native final-output hook prints the immutable card. The model
            # receives no capability code and cannot fabricate a follow-up turn.
            result = {"state": result["state"], "message": "已生成确认单，尚未发送或创建定时任务。"}
    except Exception:
        result = {"error": _DENIED}
    return json.dumps(result, ensure_ascii=False)


def register_tool(ctx):
    description = ("仅供管理员主动发微信或搜索分身通讯录。本轮须明确要求发送或查找。target 可使用本轮或会话上文明确的"
                   "姓名、备注、微信 ID、群名或群 ID。重名时使用原始称呼，由用户选择。用户已明确选择候选时使用该候选的 ID。"
                   "只有本轮明确要求发给本人或文件传输助手，才使用这两个收件人。"
                   "send 支持文字及附件，图片、GIF 和视频优先原生发送，不兼容时保留原文件。"
                   "发给其他好友和群时，系统会显示确认单。选择、确认和取消由用户在原对话中另发一条消息完成。"
                   "指定好友或群定时投递用 schedule，指定本人用原生 cronjob。回执未知时先核实，避免重发或宣称成功。")
    ctx.register_tool(name=TOOL, toolset=TOOL, description=description, handler=_tool,
        default_platforms=("cli", "desktop", "wechat_native_owner_turn"),
        schema={"name": TOOL, "description": description, "parameters": {
            "type": "object", "required": ["action"], "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["search", "send", "schedule", "select", "confirm", "cancel"]},
                "target": {"type": "string", "maxLength": 128},
                "text": {"type": "string", "maxLength": 32000},
                "media": {"type": "array", "maxItems": 10, "items": {"type": "string"},
                          "description": "要发送的普通文件的绝对路径数组。"},
                "name": {"type": "string", "maxLength": 120},
                "prompt": {"type": "string", "maxLength": 10000},
                "schedule": {"type": "string", "maxLength": 160, "description": "Hermes cronjob 的 schedule 字符串。"},
            }}})
