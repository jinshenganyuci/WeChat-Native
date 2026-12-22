"""Owner-only access to favorites in the paired WeChat account."""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from urllib.parse import urlsplit

from .access import AccessError, command_text
from .phone import PhoneError, signed_favorite
from .pump import _inbound

TOOL = "wechat_favorites"
KINDS = ("text", "note", "link", "image", "file", "chat", "video", "voice", "other")
_LABELS = dict(zip(KINDS, ("文字", "笔记", "链接", "图片", "文件", "聊天", "视频", "语音", "其他")))
_TYPES = {**{key: key for key in KINDS}, **{val: key for key, val in _LABELS.items()},
          "文章": "link", "聊天消息": "chat"}
_ACTIONS = ("list", "search", "detail", "add_text", "add_note", "add_link", "add_message")
_DENIED = "微信收藏仅供管理员本人和本人创建的定时任务使用。"
_HELP = ("微信收藏用法\n/收藏 列表 [类型]\n/收藏 搜索 关键词\n/收藏 查看 ID\n"
         "/收藏 文字 内容\n/收藏 笔记 内容\n/收藏 链接 https://…\n"
         "/收藏 上一条\n或原生引用一条你发来的消息，再回复 /收藏。")


class FavoriteError(ValueError):
    """Fixed wording suitable for an owner response."""


def _verified_owner(service, event, token, *, allow_room=False):
    """Keep the direct-message check for the private sender. Rooms need a real mention."""
    try:
        return bool(token and event["binding"] == service.phone.binding and _inbound(event)
                    and (allow_room or event["data"]["conversation"]["type"] == "contact")
                    and service.route(event) == token
                    and service.access.destination(event, token) == ("default", True))
    except (AccessError, AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return False


def owner_ticket(ticket):
    data = ticket.event["data"]
    return (ticket.owner and ticket.profile == "default" and data["direction"] == "incoming"
            and data["conversation"] == {"type": "contact", "id": data["sender_id"]})


def _text(args, key, cap, *, required=False, multiline=False):
    value = args.get(key, "")
    if (not isinstance(value, str) or len(value) > cap
            or any(unicodedata.category(c) in ("Cc", "Cs") and (not multiline or c not in "\n\t\r")
                   for c in value)):
        raise FavoriteError("收藏参数格式不正确。")
    value = value.strip()
    if required and not value:
        raise FavoriteError("缺少必填的收藏参数。")
    return value


def _id(val):
    return isinstance(val, str) and bool(re.fullmatch(r"[1-9][0-9]{0,18}", val)) and int(val) < 2**63


def _source(service, origin, token, mode, guard):
    if not origin:
        raise FavoriteError("此操作需要微信聊天中的上一条或引用消息，也可提供已知的微信来源事件 ID。")
    data = origin["data"]
    seq = origin.get("seq")
    if type(seq) is not int or seq < 2:
        raise FavoriteError("当前微信会话还没有可核实的上一条消息。")
    quote_id = None
    if mode == "quoted":
        quote = data.get("quoted")
        if not isinstance(quote, dict) or not _id(quote.get("message_id")):
            raise FavoriteError("这条引用没有可识别的原消息。")
        quote_id = quote["message_id"]
    # Walk the actual phone stream backwards. Other chats and action receipts
    # can occupy many pages between two messages from the same administrator.
    before = seq - 1
    while before > 0:
        guard()
        size = min(before, 200)
        while True:
            # A retained message may share the requested page with a purged prefix.
            # Narrow the page on the read-only cursor error, preserving its right edge.
            start = before - size
            try:
                items = service.phone.page(start, size)["items"]
                break
            except PhoneError as exc:
                if exc.status != 410:
                    raise
                if size <= 1:
                    raise FavoriteError("手机上已找不到可供收藏的微信原消息。") from None
                guard()
                size //= 2
        guard()
        for candidate in reversed(items):
            other = candidate.get("data", {})
            if (candidate.get("type") != "message" or other.get("direction") != "incoming"
                    or type(candidate.get("seq")) is not int or not start < candidate["seq"] <= before
                    or other.get("conversation") != data["conversation"]
                    or other.get("sender_id") != data["sender_id"]
                    or (quote_id and other.get("message_id") != quote_id)):
                continue
            candidate_token = service.route(candidate)
            if (candidate_token and candidate_token.partition(".")[0] == token.partition(".")[0]
                    and _verified_owner(service, candidate, candidate_token, allow_room=True)):
                return candidate["event_id"]
            # Never silently substitute an older message if the actual one is stale.
            raise FavoriteError("没有找到仍然有效的微信原消息，可能已过期或授权已变更。")
        before = start
    raise FavoriteError("没有找到可核实的原消息。只能引用本聊天中机器人实际收到的管理员消息。")


def _arguments(action, args):
    allowed = {
        "list": {"kind", "limit", "cursor"},
        "search": {"q", "kind", "limit", "cursor"},
        "detail": {"id"},
        "add_text": {"text"},
        "add_note": {"text"},
        "add_link": {"url", "title"},
        "add_message": {"source", "source_event_id"},
    }
    if not isinstance(action, str) or action not in allowed or set(args) - allowed[action]:
        raise FavoriteError("不支持的收藏操作或参数。")
    body = {}
    if action in ("list", "search"):
        kind = _text(args, "kind", 16)
        if kind and kind not in KINDS:
            raise FavoriteError("不支持该收藏类型。")
        if kind:
            body["kind"] = kind
        if action == "search":
            body["q"] = _text(args, "q", 128, required=True)
        if "limit" in args:
            limit = args["limit"]
            if type(limit) is not int or not 1 <= limit <= 20:
                raise FavoriteError("每次可读取 1 到 20 条收藏。")
            body["limit"] = limit
        else:
            body["limit"] = 10
        cursor = _text(args, "cursor", 256)
        if cursor and not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", cursor):
            raise FavoriteError("收藏分页参数不正确。")
        if cursor:
            body["cursor"] = cursor
    elif action == "detail":
        item_id = _text(args, "id", 19, required=True)
        if not _id(item_id):
            raise FavoriteError("收藏 ID 必须是正整数。")
        body["id"] = item_id
    elif action == "add_message":
        if "source_event_id" in args:
            source = _text(args, "source_event_id", 48, required=True)
            if "source" in args or not re.fullmatch(r"[a-f0-9]{48}", source):
                raise FavoriteError("请指定单一有效的微信来源事件 ID。")
            body = {"kind": "message", "source_event_id": source}
        elif "source" in args and args["source"] not in ("previous", "quoted"):
            raise FavoriteError("微信消息来源应为 previous 或 quoted。")
    elif action in ("add_text", "add_note"):
        body = {"kind": action.removeprefix("add_"), "text": _text(args, "text", 4000, required=True, multiline=True)}
    elif action == "add_link":
        url = _text(args, "url", 2048, required=True)
        try:
            parsed = urlsplit(url)
            if (len(url.encode("utf-8")) > 2048 or not url.startswith(("http://", "https://")) or not parsed.hostname
                    or parsed.username is not None or any(c.isspace() or c in "\\<>" for c in url)):
                raise ValueError()
            _ = parsed.port
        except ValueError:
            raise FavoriteError("只支持完整的 HTTP 或 HTTPS 收藏链接。") from None
        body = {"kind": "link", "url": url}
        title = _text(args, "title", 200)
        if title:
            body["title"] = title
    return body


def _result(result, *, write):
    if not isinstance(result, dict):
        raise PhoneError(0, "invalid_favorite_response")
    if write:
        state, item_id = result.get("state"), result.get("id")
        if (state not in ("synced", "local", "unknown", "unavailable")
                or (item_id is not None and not _id(item_id))
                or ((state in ("synced", "local")) != _id(item_id))):
            raise PhoneError(0, "invalid_favorite_response")
        return {"state": state, **({"id": item_id} if item_id else {})}
    items, cursor = result.get("items"), result.get("next_cursor", "")
    if (not isinstance(items, list) or len(items) > 20 or not isinstance(cursor, str)
            or (cursor and not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", cursor))):
        raise PhoneError(0, "invalid_favorite_response")
    safe = []
    for item in items:
        if (not isinstance(item, dict) or not _id(item.get("id")) or item.get("kind") not in KINDS
                or type(item.get("synced")) is not bool):
            raise PhoneError(0, "invalid_favorite_response")
        datum = {key: item[key] for key in ("id", "kind", "synced")}
        for key, cap in (("title", 200), ("text", 4000), ("url", 2048)):
            field = item.get(key)
            if field is not None and (not isinstance(field, str) or len(field) > cap):
                raise PhoneError(0, "invalid_favorite_response")
            if field:
                datum[key] = field
        if type(item.get("updated_ms")) is int and 0 <= item["updated_ms"] < 2**63:
            datum["updated_ms"] = item["updated_ms"]
        safe.append(datum)
    return {"items": safe, **({"next_cursor": cursor} if cursor else {})}


def _query_pages(phone, body, guard, sign):
    # A filtered native scan can produce zero matches and a next cursor.
    # Continue bounded empty scans; do not let one chat crawl the full store.
    seen = {body.get("cursor", "")}
    deadline = time.monotonic() + 8
    for n in range(4):
        page = _result(phone.favorites_query(sign(body)), write=False)
        guard()
        cursor = page.get("next_cursor")
        if cursor in seen:
            raise PhoneError(0, "invalid_favorite_response")
        if page["items"] or not cursor or n == 3 or time.monotonic() >= deadline:
            return page
        seen.add(cursor)
        body = {**body, "cursor": cursor}


def _execute(service, action, args, *, owner, scope, turn, guard, secret, origin=None, token=None,
             request_id=None):
    """Execute structured input only. Caller identity comes from the live host, never tool arguments."""
    guard()
    body = _arguments(action, args)
    write = action.startswith("add_")
    phone = service.phone
    binding = phone.binding.copy()
    attempted = False
    try:
        try:
            phone.require_capability("favorites_owner", "send" if write else "read")
        except PhoneError as exc:
            if exc.code != "unsupported_capability":
                raise
            # Older phones can authenticate a real DM on their own. Never
            # fall back on a rejected signature, a transport error or a group.
            if not origin or not _verified_owner(service, origin, token):
                raise FavoriteError("当前手机仅支持管理员私聊收藏，请更新手机端以使用其他入口。") from None
            signing_key = None
        else:
            signing_key = secret()

        def sign(payload, key=""):
            guard()
            if phone.binding != binding:
                raise FavoriteError("手机配对已变化，已停止收藏操作。")
            return signed_favorite(payload, binding, owner, signing_key, key=key) if signing_key else payload

        if action == "add_message" and "source_event_id" not in body:
            mode = args.get("source") or ("quoted" if origin and origin["data"].get("quoted") else "previous")
            body = {"kind": "message", "source_event_id": _source(service, origin, token, mode, guard)}
        if origin:
            body["origin_event_id"] = origin["event_id"]
        if not write:
            return _query_pages(phone, body, guard, sign)
        # Bind the default retry key to the individual operation, not just
        # the incoming message. A second note or link needs a separate receipt.
        operation = ["request", request_id] if request_id else ["content", body]
        key = hashlib.sha256(json.dumps(["favorite.v2", binding, owner, scope, turn, operation],
                                        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        payload = sign(body, key)
        attempted = True
        result = _result(phone.favorites_add(payload, key), write=True)
        guard()
        if result["state"] in ("local", "unknown"):
            # Only a bound receipt permits a status lookup with the same key.
            try:
                check = _result(phone.favorites_add(payload, key), write=True)
                if check["state"] == "synced" or (check["state"] == "local" and result["state"] == "unknown"):
                    if result.get("id", check["id"]) == check["id"]:
                        result = check
            except PhoneError:
                pass
            guard()
        return result
    except PhoneError as exc:
        guard()
        if exc.code in ("binding_mismatch", "ledger_mismatch"):
            raise FavoriteError("手机配对已变化，已停止收藏操作。") from None
        if exc.status in (401, 403):
            raise FavoriteError("手机拒绝了收藏请求，请核对当前配对、管理员和手机授权。") from None
        if attempted and exc.status in (0, 500, 502, 503, 504):
            return {"state": "unknown", "note": "没有拿到收藏确认。请先在微信收藏中核实，避免重复添加。"}
        if attempted and exc.status == 409:
            raise FavoriteError("此收藏请求编号已用于另一项操作，请核对原回执。") from None
        if exc.status == 410:
            raise FavoriteError("收藏分页已失效，请从第一页重新读取。") from None
        if exc.code in ("transport", "tls", "not_ready") or exc.status in (502, 503, 504):
            raise FavoriteError("无法连接手机或微信尚未就绪，暂时无法访问收藏。") from None
        if exc.code == "invalid_favorite_response":
            raise FavoriteError("手机返回的收藏数据无效，暂不可用。") from None
        raise FavoriteError(f"微信收藏暂不可用（HTTP {exc.status}）。") from None


def is_command(event):
    data = event["data"]
    return (data["kind"] in ("text", "quote")
            and bool(re.match(r"^/收藏(?=\s|$)", command_text(data).lstrip())))


def command(service, event, token, *, live, secret):
    if not is_command(event):
        return None

    def verified():
        return live() and _verified_owner(service, event, token, allow_room=True)

    def guard():
        if not verified():
            raise FavoriteError(_DENIED)

    if not verified():
        return ""
    data = event["data"]
    words = command_text(data).strip().split(maxsplit=1)
    if len(words) == 1:
        if data["kind"] != "quote":
            return _HELP
        action, args = "add_message", {"source": "quoted"}
    else:
        parts = words[1].split(maxsplit=1)
        cmd = parts[0]
        value = parts[1].strip() if len(parts) == 2 else ""
        if cmd == "列表":
            kind = _TYPES.get(value) if value else None
            if value and not kind:
                return "该收藏类型不受支持。"
            action, args = "list", ({"kind": kind} if kind else {})
        elif cmd == "搜索":
            action, args = "search", {"q": value}
        elif cmd == "查看":
            action, args = "detail", {"id": value}
        elif cmd in ("文字", "笔记", "链接"):
            action = {"文字": "add_text", "笔记": "add_note", "链接": "add_link"}[cmd]
            args = {"url" if cmd == "链接" else "text": value}
        elif cmd == "上一条" and not value:
            action, args = "add_message", {"source": "previous"}
        else:
            return _HELP
    try:
        result = _execute(service, action, args, owner=data["sender_id"], scope=data["conversation"],
                          turn=event["event_id"], origin=event, token=token, guard=guard, secret=secret)
    except (FavoriteError, AccessError) as exc:
        return str(exc) if verified() else ""
    if action.startswith("add_"):
        message = {"synced": "已添加到微信收藏，已确认同步。", "local": "已添加到手机微信收藏，云端同步尚未确认。",
                   "unknown": "暂未确认是否收藏成功。请先到微信收藏核实，避免重复添加。",
                   "unavailable": "微信未能完成这次收藏。"}[result["state"]]
        return message + (" ID " + result["id"] if result.get("id") else "")
    if not result["items"]:
        if result.get("next_cursor"):
            return "已搜索最近几页，未找到匹配项。还有较早的收藏尚未检查。"
        return "没有找到符合条件的微信收藏。"
    lines = []
    for item in result["items"]:
        line = f"{item['id']} · {_LABELS[item['kind']]}"
        if item.get("title"):
            line += " · " + item["title"]
        if item.get("text"):
            line += "\n" + item["text"][:4000 if action == "detail" else 180]
        if item.get("url"):
            line += "\n" + item["url"]
        lines.append(line)
    if result.get("next_cursor"):
        lines.append("还有更多结果，可以缩小关键词或指定类型。")
    return "\n\n".join(lines)
