"""Execute structured actions for a live owner or a verified owner job.

Only the adapter authenticates callers. No conversation text is parsed, signed,
saved or matched against arguments. Each destination has its own real receipt.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3

from ..core import mentions, proactive_pending as pending
from ..core.access import AccessError
from ..core.receipts import claim_recipients
from ..core.addressing import _FILE, _ROOM_ID, _SELF, _display, _label, _value, lookup, matches_name, unique
from ..core.proactive_pending import Ambiguous, Invalid, digest
from . import dispatch, favorites, owner_room
from .outbound import Unsendable, attachment_hint
from .phone import PhoneError
from .turn_context import receipt_lock as _LOCK, receipts as _CARDS

TOOL = "wechat_send"
_DENIED = "当前调用未通过微信管理员身份校验。"
_UNAVAILABLE = "尚未核实完整微信回执，请使用原请求标识查询或重试，避免重复发送。"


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
                or (self.room_id and (self.source not in ("owner_room", "webui", "cron")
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
    sid, turn_id, *room = evidence
    service = Service()
    return service, Actor("webui", dispatch.owner_id(service), sid, turn_id, service.phone.binding.copy(),
                          lambda: webctx.current(service) == evidence, room_id=room[0] if room else "")


def resolve(service, owner, query, *, room=False):
    query = _value(query, 256)
    alias = query.casefold()
    if not room and (alias in _SELF or alias in _FILE or query == owner):
        personal = query == owner or alias in _SELF
        row = {"id": owner if personal else "filehelper", "type": "contact",
               "name": "管理员本人" if personal else "文件传输助手"}
        # Preserve canonical IDs, but don't let a conversational alias hide
        # a real room or contact with exactly the same name.
        if query not in (owner, "owner", "filehelper"):
            collisions = [r for r in lookup(service, query)
                          if r["id"] != row["id"] and (r["id"] == query or matches_name(r, query))]
            if collisions:
                raise Ambiguous("该名称与本人或文件传输助手的别称相同。", [row, *collisions])
        return row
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
    if key == "target" and not optional and all(isinstance(v, str) for v in values):
        # Validate each send target independently in _destination. A malformed
        # name must not veto a different recipient's valid message.
        return list(dict.fromkeys(values))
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
                path.stat()
                if not path.is_file():
                    raise Unsendable("请选择可读取的普通文件。")
                raise Unsendable("Hermes 媒体策略不允许发送此路径下的文件。")
            result.append(service.spool.snapshot(Path(resolved), service.profiles.path("default"), True,
                                                 filename=path.name))
        return result
    except Exception as exc:
        pending.discard(service, {"media": result})
        reason = "附件路径无效。" if isinstance(exc, Invalid) else attachment_hint(exc)
        raise Invalid(f"第 {len(result)+1} 个附件处理失败。{reason}") from None


def _live_call_id():
    # Hermes binds this context separately for each invocation, including
    # concurrent calls and the in-process MCP bridge. Never trust tool arguments.
    try:
        from ..compat.native import _approval_tool_call_id
        call_id = _approval_tool_call_id.get(None)
    except (ImportError, AttributeError):
        return None
    return call_id if isinstance(call_id, str) and call_id else None


def _plain_room_reply(actor, uid, members):
    return actor.source == "owner_room" and uid == actor.room_id and not members


@dataclass
class _Target:
    query: str
    row: dict | None = None
    issue: dict | None = None

    @property
    def target(self):
        return self.row["id"] if self.row else _label(self.query[:256])


def _plan(service, actor, args):
    scheduling = args["action"] == "schedule"
    if scheduling and actor.source == "cron":
        raise AccessError("不能在后台递归创建微信定时任务。")
    queries = _list(args, "target", optional=scheduling)
    body = {}
    if "request_id" in args:
        body["request_id"] = _value(args["request_id"])
    if scheduling:
        # A job has one definition. Never silently remove a destination from it.
        if "target" not in args and "targets" not in args:
            if actor.room_id:
                queries = ["current_room"]
            elif actor.source == "owner_dm":
                queries = [actor.owner]
        choices = {}
        for query in queries:
            row = _destination(service, actor, query)
            dispatch.require_target(actor.owner, row["id"], service=service)
            choices[row["id"]] = row
        actor.guard(service)
        spec = {"schedule": _value(args.get("schedule")),
                "prompt": _value(args.get("prompt"), multiline=True)}
        if "name" in args:
            spec["name"] = _value(args["name"])
        body.update(spec=spec, choices=list(choices.values()))
        return body

    members = _list(args, "member", optional=True)
    text = _value(args.get("text", ""), optional=True, multiline=True)
    files = args.get("media", [])
    if not isinstance(files, list):
        raise Invalid("media 应为文件路径列表。")
    if not text.strip() and not files and not members:
        raise Invalid("需要消息正文、附件或要 @ 的群成员。")

    # Each recipient is independent. Preserve order and return unresolved
    # candidates for the agent without forwarding to a guessed recipient.
    targets, seen = [], set()
    for query in queries:
        item = _Target(query)
        try:
            item.row = _destination(service, actor, query, room=bool(members) and len(queries) == 1)
            if item.target in seen:
                continue
            seen.add(item.target)
        except (Invalid, PhoneError, AccessError) as exc:
            item.issue = _failure(exc)
        targets.append(item)
    actor.guard(service)
    has_room = any(t.row and t.row["type"] == "room" for t in targets)
    people, choices = {}, []
    for item in targets:
        if item.issue:
            continue
        row = item.row
        try:
            if not _plain_room_reply(actor, item.target, members):
                dispatch.require_target(actor.owner, item.target, service=service)
            if members and row["type"] == "room":
                if "\u2005" in text:
                    raise Invalid("原生 @ 的正文含有保留的成员分隔符 U+2005。")
                people[item.target] = mentions.resolve(service, row, members)
            elif members and (not has_room or not (text.strip() or files)):
                raise Invalid("原生 @ 需要微信群目标。好友只能接收消息正文或附件。")
            choices.append(row)
        except (Invalid, PhoneError, AccessError) as exc:
            item.issue = _failure(exc)
    actor.guard(service)
    # Files are shared across all recipients. A failed snapshot must never
    # produce a caption-only delivery or an incomplete set of attachments.
    body.update(choices=choices, targets=targets, people=people, text=text,
                call_id=_live_call_id() if actor.source != "mcp" else None,
                media=_snapshot(service, files) if choices else [])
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
    if key := body.get("retry_key"):
        action = ["request", key]
    else:
        # Older hosts without a tool call ID still need a deterministic
        # fallback. Stdio supplies the connection + RPC ID in actor.turn.
        attachments = [[item[k] for k in ("filename", "type", "sha256")] for item in body["media"]]
        action = ["content", actor.turn, ids, body["text"], attachments]
    operation = digest(["wechat-tool-v2", actor.scope, uid, action])
    channel = "webui" if actor.source == "mcp" else actor.source
    proof = ""
    if (not _plain_room_reply(actor, uid, ids)
            and (channel in ("owner_room", "cron") or uid not in (actor.owner, "filehelper"))):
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
    if actor.source == "owner_room":
        # A receipt shown in a group must not reveal private contact details.
        destination = {actor.room_id: "本群", actor.owner: "管理员本人", "filehelper": "文件传输助手"}.get(
            uid, "指定群聊" if row["type"] == "room" else "指定好友")
    else:
        destination = _display(row)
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
    return operation, {**result, "target": uid, "message": message}


def _handled_files(result, media):
    """The dispatcher commits a prefix and stops on the first unconfirmed part."""
    sent = result.get("sent", 0)
    total = result.get("parts", sent)
    # A lost response does not establish whether the phone sent this part.
    # An unclaimed upload, in contrast, cannot have reached WeChat yet.
    pending_post = result["state"] == "unknown" and result.get("code") != "in_progress" and total > sent
    remaining = max(0, total - sent - int(pending_post))
    # Attachments follow every text and mention part.
    covered = max(0, len(media) - remaining) if sent or pending_post else 0
    return {(item["filename"], item["sha256"]) for item in media[:covered]}


def _execute(service, actor, body, records):
    actor.guard(service)
    if "spec" in body:
        from . import routines
        try:
            job = routines.create_direct(service, actor, body, actor.turn)
        except ValueError as exc:
            raise Invalid(str(exc) or "定时任务参数不正确。") from None
        return {"state": "scheduled", "job_id": job["id"], "targets": [r["id"] for r in body["choices"]],
                "message": f"已创建微信定时任务，任务编号 {job['id']}。"}
    targets = body["targets"]
    if request_id := body.get("request_id"):
        body["retry_key"] = _retry_key(actor, request_id)
    elif call_id := body.get("call_id"):
        body["retry_key"] = digest(["wechat-invocation-v1", actor.scope, actor.turn, call_id])
    if body["choices"] and "retry_key" in body:
        # Pin all resolved recipients, even those temporarily unavailable.
        # Once a room roster or a policy recovers, a retry may finish that
        # recipient while returning the original receipts for the others.
        recipients = digest(sorted(target.target for target in targets if target.row))
        if not claim_recipients(service.root, body["retry_key"], recipients):
            return {"state": "conflict", "code": "recipient_changed", "sent": 0,
                    "message": "同一请求编号对应的收件人已变化，未向新对象重发。"}
    results = []
    here = actor.room_id if actor.source == "owner_room" else actor.owner
    for index, target in enumerate(targets, 1):
        operation = None
        if target.issue:
            item = {**target.issue, "target": target.target, "sent": 0}
        else:
            try:
                operation, item = _send_one(service, actor, body, target.row)
            except (AccessError, Invalid, PhoneError, sqlite3.Error, OSError) as exc:
                item = {**_failure(exc), "target": target.target, "sent": 0}
        if len(targets) > 1:
            item["message"] = f"第 {index} 个目标：{item['message']}"
        if records is not None:
            files = _handled_files(item, body["media"]) if target.target == here else set()
            # A rejected change to a request must not mask an earlier success.
            if item["state"] == "conflict":
                operation = None
            records[operation or item["message"]] = (item["message"], files)
        results.append(item)
        if item["state"] == "denied" and not actor.live():
            break
    if len(targets) == 1:
        return results[0]
    states = {item["state"] for item in results}
    status = ("unknown" if "unknown" in states else next(iter(states)) if len(states) == 1 else "partial")
    return {"state": status, "results": results, "sent": sum(item.get("sent", 0) for item in results),
            "unattempted": [target.target for target in targets[len(results):]],
            "message": "\n".join(item["message"] for item in results)}


_FIELDS = {
    "search": {"target"}, "members": {"target", "member"},
    "room_model": {"target", "model"},
    "send": {"target", "targets", "text", "media", "member", "members", "request_id"},
    "schedule": {"target", "targets", "schedule", "prompt", "name", "request_id"},
}


def _room_model(service, actor, args):
    """Only a live, private WeChat owner turn can inspect or edit group models."""
    def guard():
        if actor.source != "owner_dm" or not favorites._SCOPE.get():
            raise AccessError("请在管理员微信私聊中管理群模型。")
        current, live = _context()
        if (current is not service or live.source != "owner_dm" or live.scope != actor.scope
                or live.turn != actor.turn):
            raise AccessError(_DENIED)
        live.guard(current)

    guard()
    target = _value(args.get("target", ""), 256, optional=True)
    if "model" in args and not target:
        raise Invalid("修改模型需要指定已授权群。")
    rooms = service.access.room_profiles()
    guard()
    if target:
        if _ROOM_ID.fullmatch(target):
            rooms = [row for row in rooms if row["room"] == target]
        else:
            rooms = [row for row in rooms if target in (row["profile"], row["nickname"])]
        if not rooms:
            raise Invalid("未找到对应的已授权群。可不传参数查看已授权群及模型。")
    if "model" not in args:
        return {"state": "room_models", "items": rooms, "message": f"查到 {len(rooms)} 个已授权群。"}
    if len(rooms) != 1:
        return {"state": "choose", "items": rooms, "message": "存在同名群，请使用完整群 ID 指定目标。"}
    row = rooms[0]
    model = service.access.room_model(row["room"], _value(args["model"], 256),
                                      expected_profile=row["profile"], guard=guard)
    return {"state": "updated", "room": row["room"], "profile": row["profile"], "model": model,
            "message": f"已将群智能体 {row['profile']} 的默认模型改为 {model}。"}


def _request(service, actor, args, *, preview_only=False, records=None):
    actor.guard(service)
    action = args.get("action") if isinstance(args, dict) else None
    if not isinstance(action, str) or action not in _FIELDS or set(args) - {"action"} - _FIELDS[action]:
        raise Invalid("不支持的微信操作或参数。")
    if action == "room_model":
        if preview_only:
            raise AccessError(_DENIED)
        return _room_model(service, actor, args)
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
            for target in body.get("targets", []):
                if target.issue:
                    return target.issue
            return {"state": "draft", "targets": body["choices"], "attachments": len(body.get("media", [])),
                    "message": "仅预览，未发送或创建任务。"}
        return _execute(service, actor, body, records)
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


@dataclass(frozen=True)
class ReplyReceipt:
    text: str
    files: frozenset[tuple[str, str]]


def clear_card(ticket):
    with _LOCK:
        return _CARDS.pop((ticket.thread, ticket.event["event_id"]), None)


def card(ticket):
    if favorites.owner_ticket(ticket) or owner_room.eligible(ticket):
        saved = clear_card(ticket)
        if saved:
            return ReplyReceipt("\n".join(text for text, _ in saved.values()),
                                frozenset(pair for _, files in saved.values() for pair in files))


def _run(service, actor, args):
    records = {} if actor.source in ("owner_dm", "owner_room") else None
    try:
        result = _request(service, actor, args, records=records)
    except Exception as exc:
        result = _failure(exc)
    # Keep replies independent of delivery results, and never suppress
    # attachments delivered to someone other than this conversation.
    action = args.get("action") if isinstance(args, dict) else None
    if ((actor.source == "owner_dm" and action in ("send", "schedule") and result.get("state") != "choose")
            or (actor.source == "owner_room" and action == "send"
                and (result.get("sent") or result.get("state") == "unknown"))):
        with _LOCK:
            key = actor.session, actor.turn
            if not records:
                records = {result.get("job_id") or result["message"]: (result["message"], set())}
            # A successful check of the same operation supersedes a previous
            # uncertain receipt, even when its original action ID was lost.
            _CARDS.setdefault(key, {}).update(records)
    return result


def _tool(args, **_):
    try:
        from . import cron_tools
        if cron_tools.in_execution():
            result = cron_tools.run(args)
        else:
            service, actor = _context()
            result = _run(service, actor, args)
    except (AccessError, Invalid) as exc:
        result = {"error": str(exc) or _DENIED}
    except Exception as exc:
        result = _failure(exc)
    return json.dumps(result, ensure_ascii=False)


def register_tool(ctx):
    description = ("使用本人默认智能体或其定时任务进行微信操作。结合对话和工具结果自行确定目标与内容。"
                   "search 查好友和群，members 查群成员。send 直接发给 target 指定的姓名、备注、微信 ID 或群 ID，"
                   "多目标传 targets 数组，逐个查看回执。重名或模糊候选结合上下文选 ID，仅补发未发的目标。"
                   "member 或 members 用于群内原生 @，支持群名片、昵称或 ID。混发时好友收到普通正文或文件。"
                   "AList、UC 等先用相应工具准备本地文件，media 传绝对路径。不同内容可连续调用。"
                   "schedule 按 Hermes 时间表达式创建任务，in 1m 表示一分钟后执行一次，every 1m 表示每分钟执行。"
                   "微信私聊或群聊中省略目标默认投递回原会话。传 targets=[] 仅在运行中按条件选人推送，不自动投递报告。"
                   "管理员在未开启群智能体的群里也可直接发送、跨群发送、原生 @ 和创建任务。本群用 target=current_room。"
                   "仅管理员微信私聊中可用 room_model 查看已授权群的档案和模型。要切换模型时传 target 指定群 ID、"
                   "完整群名或档案名，model 传该群当前供应商的模型 ID。"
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
                           "request_id": string, "model": string}}})
