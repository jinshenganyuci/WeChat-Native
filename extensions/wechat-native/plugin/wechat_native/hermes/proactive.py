"""Execute structured actions for a live owner or a verified owner job.

Only the adapter authenticates callers. No conversation text is parsed, signed,
saved or matched against arguments. Each destination has its own real receipt.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time

from ..core import mentions, proactive_pending as pending
from ..core.access import AccessError
from ..core.receipts import claim_recipients
from ..core.addressing import _FILE, _ROOM_ID, _SELF, _display, _value, lookup, unique
from ..core.proactive_pending import Ambiguous, Invalid, digest
from . import dispatch, favorites, owner_room
from .outbound import Unsendable, attachment_hint
from .phone import PhoneError

TOOL = "wechat_send"
_DENIED = "当前调用未通过微信管理员身份校验。"
_RESTRICTED = "本配对的主动外发已关闭，目标限管理员本人和文件传输助手。"
_UNAVAILABLE = "尚未核实完整微信回执，请使用原请求标识查询或重试，避免重复发送。"
_CARDS = OrderedDict()
_LOCK = threading.RLock()


@dataclass(frozen=True)
class Actor:
    source: str
    owner: str
    session: str
    turn: str
    binding: dict
    live: object
    room_id: str = ""

    @property
    def scope(self):
        values = [self.source, self.owner, self.session, self.binding]
        if self.room_id:
            values.append(self.room_id)
        return digest(values)

    def guard(self, service):
        if (self.source not in ("owner_dm", "owner_room", "webui", "cron", "mcp") or not self.session
                or (self.source == "owner_room" and not self.room_id)
                or not isinstance(self.room_id, str)
                or (self.room_id and (self.source not in ("owner_room", "cron")
                                      or not _ROOM_ID.fullmatch(self.room_id)))
                or not self.turn or not self.owner or not self.live()
                or service.phone.binding != self.binding or dispatch.owner_id(service) != self.owner):
            raise AccessError(_DENIED)


def _dm(service, event, token, live):
    if not live() or not favorites._verified_owner(service, event, token):
        raise AccessError(_DENIED)
    thread = hashlib.sha256(token.partition(".")[0].encode()).hexdigest()[:24]
    return Actor("owner_dm", event["data"]["sender_id"], thread, event["event_id"], event["binding"].copy(),
                 lambda: live() and favorites._verified_owner(service, event, token))


def _context():
    from ..compat.native import is_delegated_child_context, bound_session_env, get_hermes_home, fork_origin
    if is_delegated_child_context() or fork_origin() or bound_session_env("HERMES_CRON_SESSION"):
        raise AccessError(_DENIED)
    scope = owner_room.current.get()
    if scope:
        adapter, ticket = scope
        service = adapter.service
        event = ticket.event
        sender = event["data"]["sender_id"]

        def room_live():
            return owner_room.current.get() is scope and owner_room.live(service, sender)

        if not room_live():
            raise AccessError(_DENIED)
        return service, Actor("owner_room", sender, ticket.thread, event["event_id"],
                              event["binding"].copy(), room_live, room_id=ticket.chat)
    turn = favorites._SCOPE.get()
    if turn:
        adapter, ticket, _ = turn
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

        return service, _dm(service, event, token, live)
    from . import webctx
    from .service import Service
    evidence = webctx.current()
    if not evidence:
        raise AccessError(_DENIED)
    sid, turn_id = evidence
    service = Service()
    return service, Actor("webui", dispatch.owner_id(service), sid, turn_id, service.phone.binding.copy(),
                          lambda: webctx.current() == evidence)


def resolve(service, owner, query, *, room=False):
    query = _value(query, 256)
    if not room and (query.casefold() in _SELF or query == owner):
        return {"id": owner, "type": "contact", "name": "管理员本人"}
    if not room and query.casefold() in _FILE:
        return {"id": "filehelper", "type": "contact", "name": "文件传输助手"}
    rows = lookup(service, query)
    if room:
        rows = [r for r in rows if r["type"] == "room"]
    return unique(rows, query)


def _source_room(actor, query):
    if query in ("current_room", "本群") or (actor.room_id and query == actor.room_id):
        if not actor.room_id:
            raise Invalid("当前会话或任务没有已核实的微信来源群。")
        return {"type": "room", "name": "本群", "id": actor.room_id}


def _destination(service, actor, query, *, room=False):
    query = _value(query, 256)
    return _source_room(actor, query) or resolve(service, actor.owner, query, room=room)


def _list(args, key, *, optional=False):
    other = key + "s"
    if key in args and other in args:
        raise Invalid(f"请只传 {key} 或 {other} 中的一项。")
    values = args.get(key, args.get(other, []))
    if isinstance(values, str) and key in args:
        values = [values]
    if not isinstance(values, list) or (not optional and not values):
        raise Invalid("请提供微信收件人。" if key == "target" else "请提供群成员。")
    return list(dict.fromkeys(_value(v, 256) for v in values))


def _snapshot(service, files):
    result = []
    try:
        for filename in files:
            from ..compat.native import validate_media_delivery_path
            path = Path(_value(filename)).expanduser()
            if not path.is_absolute():
                raise Unsendable("请先用来源工具把文件下载到 Hermes 可读的目录，再提供本地绝对路径。")
            resolved = validate_media_delivery_path(str(path))
            if not resolved:
                raise Unsendable("文件不存在、当前环境不可见或 Hermes 媒体策略不允许发送。")
            result.append(service.spool.snapshot(Path(resolved), service.profiles.path("default"), True,
                                                 filename=path.name))
        return result
    except Exception as exc:
        pending.discard(service, {"media": result})
        reason = "附件路径无效。" if isinstance(exc, Invalid) else attachment_hint(exc)
        raise Invalid(f"第 {len(result)+1} 个附件处理失败。{reason}") from None


def _plan(service, actor, args):
    scheduling = args["action"] == "schedule"
    if scheduling and actor.source == "cron":
        raise AccessError("不能在后台递归创建微信定时任务。")
    queries = _list(args, "target", optional=scheduling)
    members = [] if scheduling else _list(args, "member", optional=True)
    choices = {}
    for query in queries:
        row = _destination(service, actor, query, room=bool(members))
        choices[row["id"]] = row
    actor.guard(service)
    if actor.source == "owner_room" and not scheduling:
        if set(choices) != {actor.room_id}:
            raise AccessError("手机的群消息回复通道只能即时回复原群。定时任务支持其他收件人。")
        if members:
            raise Invalid("手机的即时原群回复接口不支持原生 @。定时投递支持原生 @。")
    elif any(not dispatch.sandbox_allows(actor.owner, uid, service=service) for uid in choices):
        raise AccessError(_RESTRICTED)
    body = {"choices": list(choices.values())}
    if "request_id" in args:
        body["request_id"] = _value(args["request_id"])
    if scheduling:
        spec = {"schedule": _value(args.get("schedule")),
                "prompt": _value(args.get("prompt"), multiline=True)}
        if "name" in args:
            spec["name"] = _value(args["name"])
        body["spec"] = spec
        return body
    text = _value(args.get("text", ""), optional=True, multiline=True)
    files = args.get("media", [])
    if not isinstance(files, list):
        raise Invalid("media 应为文件路径列表。")
    if not text.strip() and not files and not members:
        raise Invalid("需要消息正文、附件或要 @ 的群成员。")
    if members and "\u2005" in text:
        raise Invalid("原生 @ 的正文含有保留的成员分隔符 U+2005。")
    # Resolve all destinations and mentions before the first external side effect.
    people = {uid: mentions.resolve(service, row, members) for uid, row in choices.items()} if members else {}
    body.update(text=text, people=people, media=_snapshot(service, files))
    return body


def _retry_key(actor, request_id):
    # The scheduler may reuse a key on every occurrence. Explicit retries by a
    # human (including a new admin DM) survive turn and transport restarts.
    return digest(["wechat-request-v2", actor.scope, actor.turn if actor.source == "cron" else None, request_id])


def _send_one(service, actor, body, row):
    actor.guard(service)
    uid = row["id"]
    people = body["people"].get(uid, [])
    ids = [person["id"] for person in people]
    text = "".join(f"@{person['name']}\u2005" for person in people) + body["text"]
    # Recreating a snapshot gives it a new local path. Use immutable file identity instead.
    attachments = [[item[k] for k in ("filename", "type", "sha256")] for item in body["media"]]
    explicit = body.get("request_id")
    if explicit:
        action = ["request", _retry_key(actor, explicit)]
    else:
        action = ["content", actor.turn, ids, body["text"], attachments]
    operation = digest(["wechat-tool-v2", actor.scope, uid, action])
    channel = "webui" if actor.source == "mcp" else actor.source
    proof = ""
    if channel != "owner_room" and (channel == "cron" or uid not in (actor.owner, "filehelper")):
        proof = digest(["owner-action-v2", actor.source, operation])
    options = {}
    if len(ids) == 1:
        options["member_id"] = ids[0]
    elif ids:
        options["member_ids"] = ids
    result = dispatch.deliver(service, source=channel, target=uid, operation=operation,
                              text=text, media=body["media"], event_id=actor.turn if channel in ("owner_dm", "owner_room") else "",
                              confirmation=proof, live=actor.live, timeout=160 if channel == "cron" else 35, **options)
    state = result["state"]
    destination = "本群" if actor.source == "owner_room" else _display(row)
    if state == "sent":
        note = "（已有回执，未重复发送）" if result.get("replayed") else ""
        if result.get("mention_mode") == "individual":
            note += "（手机端按成员分别原生 @）"
        message = f"微信已确认发送给{destination}，共 {result['sent']} 条。{note}"
    else:
        reason = result.get("message") or {
            "denied": "当前身份、配对或投递范围已变化。", "unknown": _UNAVAILABLE,
            "conflict": "相同操作编号已用于不同内容，请检查原回执。",
        }.get(state, "未取得全部成功回执。")
        message = f"{destination} 已确认 {result.get('sent', 0)} 条。{reason}"
    return {**result, "target": uid, "message": message}


def _execute(service, actor, body):
    actor.guard(service)
    if "spec" in body:
        from . import routines
        try:
            job = routines.create_direct(service, actor, body, actor.turn)
        except ValueError as exc:
            raise Invalid(str(exc) or "定时任务参数不正确。") from None
        return {"state": "scheduled", "job_id": job["id"], "targets": [r["id"] for r in body["choices"]],
                "message": f"已创建微信定时任务，任务编号 {job['id']}。"}
    if request_id := body.get("request_id"):
        recipients = digest(sorted(row["id"] for row in body["choices"]))
        if not claim_recipients(service.root, _retry_key(actor, request_id), recipients):
            return {"state": "conflict", "code": "recipient_changed", "sent": 0,
                    "message": "同一请求编号对应的收件人已变化，未向新对象重发。"}
    results = []
    for row in body["choices"]:
        try:
            item = _send_one(service, actor, body, row)
        except AccessError:
            item = {"target": row["id"], "state": "denied", "message": _DENIED}
        results.append(item)
        if item["state"] == "denied" and not actor.live():
            break
    if len(body["choices"]) == 1:
        return results[0]
    states = {item["state"] for item in results}
    status = ("unknown" if "unknown" in states else next(iter(states)) if len(states) == 1 else "partial")
    return {"state": status, "results": results, "sent": sum(item.get("sent", 0) for item in results),
            "unattempted": [row["id"] for row in body["choices"][len(results):]],
            "message": "\n".join(item["message"] for item in results)}


_FIELDS = {
    "search": {"target"}, "members": {"target", "member"},
    "send": {"target", "targets", "text", "media", "member", "members", "request_id"},
    "schedule": {"target", "targets", "schedule", "prompt", "name", "request_id"},
}


def _request(service, actor, args, *, preview_only=False):
    actor.guard(service)
    action = args.get("action") if isinstance(args, dict) else None
    if not isinstance(action, str) or action not in _FIELDS or set(args) - {"action"} - _FIELDS[action]:
        raise Invalid("不支持的微信操作或参数。")
    if action in ("search", "members"):
        if action == "search":
            query = _value(args.get("target", ""), 256, optional=True)
            room = _source_room(actor, query)
            rows = [room] if room else lookup(service, query)
        else:
            row = _destination(service, actor, args.get("target"), room=True)
            rows = mentions.members(service, row["id"], args.get("member", ""))
        actor.guard(service)
        return {"state": "contacts" if action == "search" else "members", "items": rows,
                "message": f"共查到 {len(rows)} 项。"}
    body = _plan(service, actor, args)
    try:
        if preview_only:
            actor.guard(service)
            return {"state": "draft", "targets": body["choices"], "attachments": len(body.get("media", [])),
                    "message": "仅预览，未发送或创建任务。"}
        return _execute(service, actor, body)
    finally:
        pending.discard(service, body)


def _failure(exc):
    if isinstance(exc, Ambiguous):
        return {"state": "choose", "items": exc.items, "room": exc.room,
                "message": str(exc) + "请结合上下文使用候选 ID，仍不明确时再询问本人。"}
    if isinstance(exc, AccessError):
        return {"state": "denied", "message": str(exc) or _DENIED}
    if isinstance(exc, Invalid):
        return {"state": "failed", "code": "invalid_argument", "message": str(exc)}
    if isinstance(exc, PhoneError):
        return {"state": "failed", "code": exc.code,
                "message": dispatch._REASONS.get(exc.code, f"手机接口请求失败（HTTP {exc.status}）。")}
    if isinstance(exc, (sqlite3.Error, OSError)):
        return {"state": "failed", "code": "storage", "message": "微信配对文件、附件或发送记录无法读写。"}
    return {"state": "unknown", "message": _UNAVAILABLE}


def preview(service, actor, args):
    try:
        return _request(service, actor, args, preview_only=True)
    except Exception as exc:
        return _failure(exc)


def card(ticket):
    if favorites.owner_ticket(ticket) or owner_room.eligible(ticket):
        with _LOCK:
            saved = _CARDS.pop((ticket.thread, ticket.event["event_id"]), None)
            if saved and saved[0] > time.monotonic():
                return "\n".join(saved[1].values())


def _run(service, actor, args):
    try:
        result = _request(service, actor, args)
    except Exception as exc:
        result = _failure(exc)
    # A completed tool reply must not be uploaded again by the final MEDIA
    # handler. Leave room scheduling and ordinary conversation to the agent.
    action = args.get("action") if isinstance(args, dict) else None
    if ((actor.source == "owner_dm" and action in ("send", "schedule") and result.get("state") != "choose")
            or (actor.source == "owner_room" and action == "send"
                and (result.get("sent") or result.get("state") == "unknown"))):
        with _LOCK:
            key = actor.session, actor.turn
            now = time.monotonic()
            while _CARDS and next(iter(_CARDS.values()))[0] <= now:
                _CARDS.popitem(last=False)
            _, receipts = _CARDS.setdefault(key, (now + 600, {}))
            receipts[result.get("action_id") or result.get("job_id") or result["message"]] = result["message"]
    return result


def _tool(args, **_):
    try:
        from . import cron_tools
        if cron_tools.in_execution():
            result = cron_tools.run(args)
        else:
            service, actor = _context()
            result = _run(service, actor, args)
    except (AccessError, Invalid):
        result = {"error": _DENIED}
    except Exception as exc:
        result = _failure(exc)
    return json.dumps(result, ensure_ascii=False)


def register_tool(ctx):
    description = ("使用本人默认智能体或其定时任务进行微信操作。结合对话和工具结果自行确定目标与内容。"
                   "search 查好友和群，members 查群成员。send 直接发给 target 指定的姓名、备注、微信 ID 或群 ID，"
                   "多个对象传 targets 数组。member 或 members 用于群内原生 @，可只提醒或附带正文和文件。"
                   "AList、UC 等先用相应工具准备本地文件，media 传绝对路径。不同内容可连续调用。"
                   "schedule 按 Hermes 时间表达式创建任务，in 1m 表示一分钟后执行一次，every 1m 表示每分钟执行。指定目标自动投递最终报告，不指定时可在运行中按条件选人推送。"
                   "管理员在微信群原生 @ 时可直接创建任务，投递回本群用 target=current_room，到期返回 MEDIA:绝对路径 可发文件。"
                   "即时回复本群用普通回复、MEDIA:绝对路径 或 send(target=current_room)。"
                   "重试沿用 request_id，主动再发相同内容可用不同编号。按每个目标的回执报告结果，unknown 不代表成功。")
    string = {"type": "string"}
    strings = {"type": "array", "items": string}
    one_or_more = {"anyOf": [string, strings]}
    ctx.register_tool(name=TOOL, toolset=TOOL, description=description, handler=_tool,
        default_platforms=("cli", "desktop", "wechat_native_owner_turn"),
        schema={"name": TOOL, "description": description, "parameters": {
            "type": "object", "required": ["action"], "additionalProperties": False,
            "properties": {"action": {"type": "string", "enum": list(_FIELDS)},
                           "target": one_or_more, "targets": strings, "member": one_or_more, "members": strings,
                           "text": string, "media": strings, "name": string, "prompt": string, "schedule": string,
                           "request_id": string}}})
