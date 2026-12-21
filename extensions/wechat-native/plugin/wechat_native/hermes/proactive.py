"""Owner-initiated WeChat delivery from verified Hermes turns and private messages."""
from __future__ import annotations

from dataclasses import dataclass
from collections import OrderedDict
from pathlib import Path
import hashlib
import json
import os
import re
import threading
import time

from ..core import mentions, proactive_pending as pending
from . import favorites
from ..core.access import AccessError
from ..core.addressing import (
    _FILE, _NEGATIVE, _SELF, _SEND, _addresses, _control, _display, _instructions,
    _value, check_direct_content, direct_recipient, intent, is_command, lookup, mention_intent, scheduled_intent,
)
from .outbound import Unsendable, attachment_hint
from ..core.proactive_pending import Invalid, digest

TOOL = "wechat_send"
_DENIED = "请使用管理员的微信私聊，或在本人登录的 Hermes 桌面端或网页版主智能体中调用微信。"
_UNAVAILABLE = "无法核实本次请求的结果，请先检查微信或任务记录，避免重复发送。"
_REVIEW = re.compile(r"/?查看微信草稿[ \t]+([a-fA-F0-9]{32})")
_PICK = re.compile(r"(?:选(?:择)?\s*第?|第)\s*([1-9]\d?|[一二三四五六七八九十]|十[一二三四五六])\s*(?:个|位|号)?[。.]?")
_RESTRICTED = ("已识别管理员身份。Hermes 当前设置只允许发给管理员本人和文件传输助手，没有发送或创建任务。"
               "请在默认智能体的「连接 → 消息平台 → WeChat Native → 微信主动投递」检查「允许主动投递到好友和群」，"
               "并在手机「Hermes 配对」检查「主动外发授权」。开启后可在本对话重新发起。")
_CARDS = OrderedDict()
_LOCK = threading.RLock()


def _cache(key, text=None, state=None):
    with _LOCK:
        now = time.monotonic()
        while _CARDS and next(iter(_CARDS.values()))[0] < now:
            _CARDS.popitem(last=False)
        # A later search or selection in the same turn must not obscure a delivery receipt.
        if text is not None and not (key in _CARDS and _CARDS[key][2] in ("sent", "scheduled", "unknown")):
            _CARDS.pop(key, None)
            _CARDS[key] = (now + pending.TTL, text, state)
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
    from ..compat.native import (
        is_delegated_child_context, bound_session_env, get_hermes_home, fork_origin,
    )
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
    # Both Hermes GUI clients use the existing signed webui delivery channel.
    return service, Actor("webui", dispatch.owner_id(service), sid, turn_id, words, service.phone.binding.copy(),
                          lambda: webctx.current() == evidence)


def invalidate(service, event, token):
    actor = _dm(service, event, token, "", lambda: True)
    pending.invalidate_scope(service, actor.scope)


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


def _gui_choices(service, actor, query, mention):
    # Resolve exactly what the owner typed, even if a model has already searched
    # and passed the ID of one of several people sharing that name.
    original = direct_recipient(actor.words)
    if original.casefold() in _SELF | _FILE or original == actor.owner:
        if original.casefold() in _FILE:
            matches = query.casefold() in _FILE
        else:
            matches = query.casefold() in _SELF or query == actor.owner
        return _resolve(service, actor, query) if matches else []
    choices = [mentions.room(service, original)] if mention else _resolve(service, actor, original)
    instruction = _instructions(actor.words)
    if re.search(r"(?:微信群聊?|群聊?\s+)\s*" + re.escape(original), instruction):
        choices = [row for row in choices if row["type"] == "room"]
    elif re.search(r"好友\s*" + re.escape(original), instruction):
        choices = [row for row in choices if row["type"] == "contact"]
    # Directory search is fuzzy. A lone substring hit is not a verified address.
    choices = [row for row in choices if original == row["id"] or original in row["name"].split(" / ")]
    ids = [row["id"] for row in choices]
    if ((original.startswith("wxid_") or original.endswith("@chatroom")) and ids != [original]
            or query != original and query not in ids):
        raise Invalid("工具收件人与本轮指定的名称或 ID 不一致，没有发送。")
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


def _payload(service, args, choices):
    if args["action"] == "schedule":
        return dict(choices=choices, spec=_spec(args))
    if args["action"] != "send" or set(args) - {"action", "target", "text", "media", "member"}:
        raise Invalid("发送参数不正确。")
    text = _value(args.get("text", ""), 32000, optional=True, multiline=True)
    files = args.get("media", [])
    if not isinstance(files, list) or len(files) > 10 or (not text.strip() and not files):
        raise Invalid("请提供要发送的文字或最多 10 个附件。")
    if "member" in args:
        if len(choices) != 1 or files:
            raise Invalid("原生 @ 需要唯一的目标群和一条文字消息，请分开发送附件。")
        return mentions.prepare(service, choices[0], args["member"], text)
    payload = dict(choices=choices, text=text, media=[])
    if not files:
        return payload
    try:
        # A tool argument hasn't passed through the Gateway's MEDIA extractor.
        from ..compat.native import validate_media_delivery_path
        for filename in files:
            path = Path(_value(filename, 4096)).expanduser()
            if not path.is_absolute():
                raise Unsendable("请先用来源工具把文件下载到 Hermes 可读的目录，再提供本地绝对路径。")
            resolved = validate_media_delivery_path(str(path))
            if not resolved:
                raise Unsendable("文件不存在，或 Hermes 的媒体策略不允许发送此文件。")
            item = service.spool.snapshot(Path(resolved), service.profiles.path("default"), True, filename=path.name)
            payload["media"].append(item)
    except Exception as exc:
        pending.discard(service, payload)
        raise Invalid(attachment_hint(exc)) from None
    return payload


def prepare_draft(args):
    """MCP can stage bytes, never authorize delivery or mint a confirmation code."""
    from . import dispatch
    from .service import Service
    denied = {"state": "denied", "message": "无法创建草稿。请检查主智能体、微信配对、目标和参数。"}
    if os.environ.get("WN_MCP_ENABLED") != "1":
        return {"state": "denied", "message": "尚未为主智能体启用微信 MCP 草稿服务。"}
    body = None
    try:
        service = Service()
        owner = dispatch.owner_id(service)
        binding = service.phone.binding.copy()
        query = _value(args.get("target"), 128)
        if query in _SELF or query == owner:
            choices = [{"id": owner, "type": "contact", "name": "管理员本人"}]
        elif query.casefold() in _FILE:
            choices = [{"id": "filehelper", "type": "contact", "name": "文件传输助手"}]
        elif "member" in args:
            choices = [mentions.room(service, query)]
        else:
            choices = lookup(service, query)
        if not choices:
            return denied
        body = _payload(service, args, choices)
        if dispatch.owner_id(service) != owner or service.phone.binding != binding:
            return denied
        handle = pending.draft(service, owner, binding, body)
        body = None  # The ledger now owns the attachment snapshots.
        return {"state": "draft", "draft_id": handle, "message": (
            f"草稿已保存，尚未发送或创建任务。请在 10 分钟内向 Hermes 默认智能体发送“查看微信草稿 {handle}”，"
            "核对后另行确认。")}
    except Exception:
        # Never pass directory matches, file details or exceptions to the MCP client.
        return denied
    finally:
        if body is not None:
            pending.discard(service, body)


def _preview(body, code):
    choices = body["choices"]
    many = len(choices) > 1
    if body.get("direct_choice"):
        verb = "创建定时任务" if "spec" in body else "发送"
        return "\n".join(["找到多个收件人，请选择一位。",
                          *(f"{i}. {_display(r)}" for i, r in enumerate(choices, 1)),
                          f"10 分钟内在本对话回复“选第 2 个”等序号即{verb}，或回复“取消发送”。"])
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
        if "member" in body:
            member = body["member"]
            lines += [f"原生 @ 群成员　{member['name']}（{member['id']}）"]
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
    direct = actor.source == "webui" and not code
    if direct and (origin != actor.turn) != (body.get("direct_choice") is True):
        raise Invalid(_DENIED)
    if not personal:
        if not direct and (not code or origin == actor.turn):
            raise Invalid(_DENIED)
        current = [item for item in lookup(service, target) if item["id"] == target]
        if current != [row]:
            raise Invalid("联系人已变更或已不在通讯录中。没有发送，请重新核实。")
    if not dispatch.sandbox_allows(actor.owner, target, service=service):
        raise Invalid(_RESTRICTED)
    if "member" in body:
        mentions.verify(service, target, body["member"])
    if code or direct:
        # The approved bytes are bound to the immutable copy, never to the
        # original path. Detect corruption before dispatch starts any upload.
        from ..core.outbox import prepare_parts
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
            if direct:
                result = routines.create_direct(service, actor, body, origin)
            else:
                result = routines.create_confirmed(service, actor.owner, target, body["spec"],
                                                   origin if private else "", actor.turn if private and not personal else "",
                                                   code if not personal else "", request_id=origin)
        except ValueError as exc:
            raise Invalid("定时任务未创建，请检查收件人和执行时间。") from exc
        return {"state": "scheduled", "message": f"已创建微信定时任务，固定投递到{_display(row)}。任务编号 {result['id']}"}
    confirmation = ""
    if not personal:
        if direct:
            # The journal binds the recipient, parts, member and stable content hashes.
            # Never include the randomized spool path in the admission proof.
            confirmation = digest(["gui-direct-v1", actor.scope, origin, actor.turn, actor.words])
        else:
            confirmation = (actor.turn + ":" + code) if private else digest([actor.scope, origin, actor.turn, code, body])
    result = dispatch.deliver(service, source=actor.source, target=target,
                              operation=origin if private else digest([actor.scope, origin]),
                              text=body["text"], media=body["media"], event_id=origin if private else "",
                              confirmation=confirmation, live=actor.live,
                              **({"member_id": body["member"]["id"]} if "member" in body else {}))
    state = result["state"]
    if state == "sent":
        reply = f"微信已确认发送给{_display(row)}，共 {result['sent']} 条。"
    elif state == "unknown":
        reply = "暂未收到完整微信回执，已停止继续发送。请先核实，不要重复发送。"
    elif state == "denied":
        reply = "微信拒绝了这次发送，请检查权限和目标。"
    elif state == "conflict":
        reply = "本次请求已被使用，请先检查原发送结果。"
    elif result.get("code") == "unsupported_capability":
        reply = "手机未就绪或不支持原生群 @，没有改发普通文字。"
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
            return {"state": "cancelled", "message": "已取消，没有发送或创建任务。"}
        return _deliver(service, actor, body, origin, code)
    finally:
        pending.discard(service, body)


def _request(service, actor, args):
    actor.guard(service)
    control = _control(actor.words)
    if control:
        # Neither code nor selection nor the confirm/cancel decision comes from the model.
        return _control_request(service, actor, control)
    if actor.source == "webui":
        words = actor.words.strip()
        if selection := _PICK.fullmatch(words):
            n = selection[1]
            index = int(n) if n.isdecimal() else (10 if len(n) == 2 else 0) + "〇一二三四五六七八九十".index(n[-1])
            return _control_request(service, actor, ("选择", None, index))
        if words == "取消发送":
            return _control_request(service, actor, ("取消", None, None))
    review = _REVIEW.fullmatch(actor.words.strip())
    if review:
        # Only a committed GUI message can claim a draft. Tool parameters are ignored.
        body, code = pending.adopt(service, actor, review[1].lower())
        return {"state": "choose" if len(body["choices"]) > 1 else "pending", "message": _preview(body, code)}
    if not isinstance(args, dict) or args.get("action") not in ("send", "search", "members", "schedule"):
        raise Invalid("请在原对话中明确指定微信操作。")
    query = _value(args.get("target"), 128)
    if not intent(actor.words):
        raise Invalid("请先明确要求查找微信联系人或发送微信消息。")
    if args["action"] == "members":
        row = mentions.room(service, query)
        rows = mentions.members(service, row["id"], args.get("member"))
        actor.guard(service)
        return {"state": "members", "items": rows, "message": _display(row) + "\n" +
                ("\n".join(f"{m['name']}（{m['id']}）" for m in rows) or "没有找到匹配的群成员。")}
    if args["action"] == "search":
        rows = lookup(service, query)
        actor.guard(service)
        return {"state": "contacts", "items": rows, "message":
                ("微信通讯录匹配项\n" + "\n".join(_display(row) for row in rows)) if rows else "没有找到匹配的好友或群。"}
    instruction = _instructions(actor.words)
    mention = mention_intent(actor.words)
    if _NEGATIVE.search(instruction) or not (_SEND.search(instruction) or mention):
        raise Invalid("本轮没有明确的微信发送请求。")
    if mention != ("member" in args) or (mention and args["action"] != "send"):
        raise Invalid("请在本轮明确指定微信群、被 @ 的一位成员和正文，使用 member 参数。不能改发普通文字。")
    if args["action"] == "schedule" and not scheduled_intent(actor.words):
        raise Invalid("请在本轮明确要求创建定时任务。")
    if scheduled_intent(actor.words) and args["action"] == "send" and not re.search(r"现在就发|立即发送", instruction):
        raise Invalid("检测到定时要求，不能立即发送。请改用定时任务。")
    if actor.source == "webui":
        pending.reject_previous(service, actor)
        if args["action"] == "send":
            check_direct_content(actor.words, args.get("text", ""), args.get("media"), args.get("member"))
        choices = _gui_choices(service, actor, query, mention)
    else:
        choices = [mentions.room(service, query)] if mention else _resolve(service, actor, query)
    if not choices:
        raise Invalid("没有找到符合条件的微信好友或群，没有发送。")
    actor.guard(service)
    from . import dispatch
    if actor.source == "webui" and not any(
            dispatch.sandbox_allows(actor.owner, row["id"], service=service) for row in choices):
        raise Invalid(_RESTRICTED)
    body = _payload(service, args, choices)
    saved = False
    try:
        actor.guard(service)
        if actor.source == "webui":
            pending.supersede_choices(service, actor)
        if len(choices) != 1 or (actor.source == "owner_dm" and choices[0]["id"] not in (actor.owner, "filehelper")):
            if actor.source == "webui":
                body["direct_choice"] = True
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
        # otherwise ordinary reply. After a verified GUI send request, surface
        # the policy decision directly so the model cannot mislabel the session.
        render = (_control(actor.words) is not None or _REVIEW.fullmatch(actor.words.strip()) is not None
                  or (actor.source == "webui" and str(problem) == _RESTRICTED))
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
                _cache(key, result["message"], result["state"])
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
        from . import cron_tools
        if cron_tools.in_execution():
            return json.dumps(cron_tools.run(args), ensure_ascii=False)
        service, actor = _context()
        result = _run(service, actor, args)
        if result.get("state") in ("pending", "choose"):
            # The native final-output hook prints the immutable card. The model
            # receives no capability code and cannot fabricate a follow-up turn.
            result = {"state": result["state"], "message": (
                "有多个候选，等待本人在原对话选择收件人。" if result["state"] == "choose"
                else "已生成确认单，尚未发送或创建定时任务。")}
    except Exception:
        result = {"error": _DENIED}
    return json.dumps(result, ensure_ascii=False)


def register_tool(ctx):
    description = ("管理员在 Hermes 桌面端、网页版默认智能体或本人微信私聊中主动发微信或搜索分身通讯录。"
                   "本人在 Hermes 默认智能体明确指定后直接发送或创建任务，无需确认码。target 使用本人提供的"
                   "姓名、备注、微信 ID、群名或群 ID，不能替用户在重名结果中挑选。收到“选第 2 个”等选择时仅传 action=select。"
                   "只有本轮明确要求发给本人或文件传输助手，才使用这两个收件人。"
                   "用 search 查好友和群，members 按 target 群、member 姓名或 ID 查群成员。"
                   "send 支持文字及附件。转发 AList、UC 等网盘文件时先用来源工具下载到 Hermes，再传本地绝对路径。"
                   "发送查询结果时先调用对应工具，将结果整理为正文或文件。图片、GIF 和视频优先原生发送，不兼容时保留原文件。"
                   "原生群 @ 用 send，member 指定一名成员，text 仅填 @ 之后的正文，不混附件，不得改用普通文字冒充提醒。"
                   "仅管理员微信私聊对外发送和手动查看草稿保留确认单。收到用户单独发送的查看微信草稿、选择发送、确认发送或取消发送指令，"
                   "分别调用 review、select、confirm 或 cancel，只传 action，由系统读取原消息。"
                   "定时投递用 schedule 或原生 cronjob。本人授权的后台任务也可按条件直接用 send 给指定目标推送，"
                   "例如有 Telegram 更新才推送，无更新保持静默。避免在同一任务中既主动发又重复投递。"
                   "回执未知时先核实，避免重发或宣称成功。")
    ctx.register_tool(name=TOOL, toolset=TOOL, description=description, handler=_tool,
        default_platforms=("cli", "desktop", "wechat_native_owner_turn"),
        schema={"name": TOOL, "description": description, "parameters": {
            "type": "object", "required": ["action"], "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["search", "members", "send", "schedule", "review", "select", "confirm", "cancel"]},
                "target": {"type": "string", "maxLength": 128},
                "member": {"type": "string", "maxLength": 128, "description": "群成员昵称或微信 ID。仅用于群内 @ 或查询成员。"},
                "text": {"type": "string", "maxLength": 32000},
                "media": {"type": "array", "maxItems": 10, "items": {"type": "string"},
                          "description": "要发送的普通文件的绝对路径数组。"},
                "name": {"type": "string", "maxLength": 120},
                "prompt": {"type": "string", "maxLength": 10000},
                "schedule": {"type": "string", "maxLength": 160, "description": "Hermes cronjob 的 schedule 字符串。"},
            }}})
