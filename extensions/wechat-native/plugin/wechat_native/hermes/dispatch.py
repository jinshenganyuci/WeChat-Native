"""Owner-only, durable deliveries independent of the normal reply pump.

Only the gateway's verified operator turn or a signed scheduled occurrence can
supply a request identity. The journal stores no text, local names or secret.
A lost POST only allows a receipt lookup. A documented pre-admission
rejection may be retried after rechecking both the owner and the payload.
"""
from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
import hmac
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from typing import Callable

from ..core.access import AccessError, _person
from . import owner_room, pairing_manager as manager
from .delivery_policy import TargetPolicyError, require_target, sandbox_allows
from .outbound import Unsendable, attachment_hint
from ..core.outbox import prepare_parts
from ..core.phone import _valid_mention
from .phone import PhoneError
from ..core.pump import _digest
from ..core.splitter import split_text
from ..core.receipts import (
    _DENIED, _PROOF, _journal, _probe, _proof_ok, _row, _submit, _upload,
)


def _private_dir(root):
    m = root.stat()
    return (root.is_absolute() and root.resolve(strict=True) == root and stat.S_ISDIR(m.st_mode)
            and m.st_uid == os.geteuid() and not m.st_mode & 0o077)


def owner_id(service) -> str:
    """Resolve the pinned primary from the current binding, never a supplied sender ID."""
    from ..compat.native import (
        is_delegated_child_context, bound_session_env, get_hermes_home, get_process_hermes_home,
    )

    try:
        rec = manager.current()
        if rec and (not rec['enabled'] or getattr(service.phone, 'enrollment', None) != rec):
            raise AccessError("手机配对已停用或发生变化。")
        owner_home = service.profiles.root
        if (is_delegated_child_context() or get_hermes_home() != owner_home
                or get_process_hermes_home() != owner_home or owner_home != Path(os.environ["WN_OWNER_HOME"])
                or bound_session_env("HERMES_SESSION_PROFILE") not in ("", "default")
                or service.root != (rec['state'] if rec else Path(os.environ['WN_STATE'])) or not _private_dir(service.root)
                or service.access.path != service.root / "grants.sqlite"
                or service.access.phone is not service.phone):
            raise AccessError(_DENIED)
        with service.access._db() as db:
            grant = service.access._row(db)
            # Pending changes to the phone's friend list do not invalidate
            # this committed owner. Initial enrollment requires a successful PUT.
            if (not grant or not _person(grant["wxid"]) or grant["profile"] != "default"
                    or grant["identity"] != service.profiles.identity("default", create=False)):
                raise AccessError("未找到与当前默认智能体匹配的管理员绑定。")
            owner = grant["wxid"]
        # Room verification re-opens the grants store to validate the original event.
        if owner_room.current.get():
            if not owner_room.live(service, owner):
                raise AccessError(_DENIED)
        elif bound_session_env("HERMES_SESSION_PLATFORM") == "wechat_native":
            from . import webctx
            dm = (bound_session_env("HERMES_SESSION_CHAT_TYPE") == "dm"
                  and bound_session_env("HERMES_SESSION_USER_ID") == owner
                  and bound_session_env("HERMES_SESSION_CHAT_ID") == owner)
            if not dm and not webctx.current(service):
                raise AccessError(_DENIED)
        return owner
    except (AttributeError, OSError, RuntimeError, KeyError, TypeError, ValueError, sqlite3.Error):
        raise AccessError("无法读取微信管理员绑定或配对记录。") from None


def _secret():
    try:
        rec = manager.current()
        if rec and not rec['enabled']:
            raise AccessError("手机配对已停用。")
        device = rec['device'] if rec else Path(os.environ['WN_DEVICE'])
        if not _private_dir(device):
            raise AccessError("微信投递密钥目录的属主或权限不安全。")
        fd = os.open(device / "delivery.key", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            m = os.fstat(fd)
            if (not stat.S_ISREG(m.st_mode) or m.st_nlink != 1 or m.st_uid != os.geteuid()
                    or stat.S_IMODE(m.st_mode) != 0o600):
                raise AccessError("微信投递密钥文件的属主或权限不安全。")
            raw = stream.read(66).decode("ascii").removesuffix("\n")
            if not _PROOF.fullmatch(raw):
                raise AccessError("微信投递密钥格式错误。")
            return bytes.fromhex(raw)
    except FileNotFoundError:
        raise AccessError("未找到当前配对的微信投递密钥。") from None
    except (OSError, KeyError, ValueError, RuntimeError):
        raise AccessError("无法读取微信投递密钥或配对配置。") from None


def authorization_tag(service, payload: bytes) -> str:
    owner_id(service)
    return hmac.digest(_secret(), b"wn-cron-authorization-v1\n" + payload, "sha256").hex()


def reconcile_pending(service):
    """Bounded receipt-only check for the existing grant monitor. Never issues new sends."""
    if not (service.root / "dispatch.sqlite").is_file():
        return 0
    owner_id(service)
    now = int(time.time())
    with _journal(service.root) as db:
        rows = db.execute("""SELECT idem FROM wn_dispatch WHERE scope=? AND due<=? AND expires>?
                          AND state='unknown' ORDER BY due LIMIT 4""",
                          (service.access.scope, now, now - 7 * 86400)).fetchall()
        for row in rows:
            key = row["idem"]
            with db:
                db.execute("UPDATE wn_dispatch SET due=? WHERE idem=? AND state='unknown'", (now + 60, key))
            with suppress(PhoneError):
                _probe(db, service.phone, key)
        return len(rows)


# Only expose known protocol errors. The underlying exceptions can contain local paths.
_REASONS = {
    "invalid_media": "附件内容、大小或文件名不符合手机要求，或快照已变化。",
    "invalid_upload": "附件上传记录无效。",
    "invalid_upload_receipt": "手机返回的附件上传回执与原件不符。",
    "media_storage": "附件无法读取或缓存空间不足。",
    "media_cache_full": "手机媒体缓存已达容量上限，请稍后重试。",
    "media_too_large": "附件超过手机传输上限。",
    "invalid_payload": "微信正文或附件无法分段发送。",
    "invalid_mention": "群、成员名单或原生 @ 格式无效。",
    "invalid_content": "手机拒绝了消息格式或投递期限已过。",
    "invalid_request": "手机拒绝了请求格式。",
    "receipt_mismatch": "手机回执与本次投递不匹配。",
    "receipt_timeout": "等待手机回执超时。",
    "pending_evidence": "微信尚未返回可核实的发送凭据。",
    "native_id_missing": "微信尚未返回消息编号。",
    "transport": "无法连接手机或连接中断。",
    "tls": "手机连接的证书验证失败。",
    "not_ready": "手机服务或微信尚未就绪。",
    "service_not_ready": "手机服务尚未就绪。",
    "wechat_not_ready": "手机微信处于离线状态。",
    "unsupported_capability": "当前手机或微信不支持此操作。",
    "unsupported_cron_mention": "当前手机端不支持定时任务原生群 @，请升级手机端。",
    "unsupported_dm_direct": "当前手机端不支持管理员私聊直接外发，请升级手机端。",
    "unsupported_room_direct": "当前手机端不支持管理员在群里主动外发或原生 @，请升级手机端。",
    "unsupported_empty_mention": "当前手机端不支持只 @ 成员而不带正文，请升级手机端。",
    "binding_mismatch": "手机配对已变化。",
    "ledger_mismatch": "手机配对的发送账本已变化。",
    "identity_unverified": "手机尚未核实微信登录账号。",
    "binding_changed": "手机配对已变化。",
    "deadline": "手机发送期限已过。",
    "expired": "发送期限已过。",
    "dependency_failed": "上一条微信消息尚未成功。",
    "target_denied": "手机未授权该收件人或当前外发身份。",
    "room_member_changed": "群成员或群名片已变更，请重新核实提醒对象。",
    "not_a_friend": "收件人已非当前微信好友。",
    "directory_unavailable": "手机暂时无法核实好友或群成员，请稍后重试。",
    "queue_full": "手机发送队列已满。",
    "insufficient_storage": "手机可用存储空间不足。",
    "pre_submit_failed": "手机在提交给微信前已停止本次发送。",
    "cancelled": "本次操作已取消。",
    "cancelled_by_client": "本次操作已取消。",
    "queued": "消息仍在手机队列中。",
    "preparing": "手机正在准备发送。",
    "submitting": "手机正在向微信提交。",
    "failed": "手机回执显示发送失败。",
    "conflict": "同一操作编号已用于不同内容，请检查原回执。",
    "journal": "微信发送记录无法读写。",
    "in_progress": "同一附件正在上传。",
    "idempotency_conflict": "手机已登记同一操作编号，本次提交被拒绝，请检查原记录。",
    "request_too_large": "本次微信操作超过手机端的请求大小上限。",
    "payload_too_large": "本次微信操作超过手机端的请求大小上限。",
    "scope_denied": "手机未向当前配对授予微信发送权限。",
    "unauthenticated": "手机拒绝了当前配对凭据。",
    "disabled": "当前手机配对已停用。",
    "unknown": "手机未能确认微信的实际发送结果。",
}


def _failure(result, code, *, state="failed", message=None):
    message = message or _REASONS.get(code) or f"微信投递异常（{code}）。"
    if state == "unknown":
        message += "尚未核实最终回执，请勿重复发送。"
    if result["sent"]:
        message += f"已核实成功 {result['sent']} 条，共 {result['parts']} 条。"
    return {**result, "state": state, "code": code, "message": message}


def _mention_parts(ids, text, *, individual=False):
    """Keep every native member and the complete body across wire-size boundaries."""
    *labels, body = text.split("\u2005")
    labels = [label + "\u2005" for label in labels]
    # Every native mention must fit with at least one name. Put any continuation
    # after the last mention, without duplicating the report for each member.
    if len(body) + max(map(len, labels)) > 8000:
        chunks = split_text(body)
        if not chunks:
            raise ValueError("blank continuation")
        first, *tail = chunks
    else:
        first, tail = body, []
    # The 64 KiB JSON frame includes the binding, signed proof, target and
    # possible dependency. Leave 4 KiB for those bounded envelope fields.
    def size(value):
        return len(json.dumps(value, ensure_ascii=False).encode())

    char_budget, byte_budget = 8000 - len(first), (60 << 10) - size(first)
    parts = []
    members, prefixes = [], []
    chars = used = 0

    def emit(fragment):
        field = {"member_id": members[0]} if len(members) == 1 else {"member_ids": members}
        parts.append({"type": "mention", **field, "text": "".join(prefixes) + fragment})

    for uid, label in zip(ids, labels, strict=True):
        cost = size(label) + len(uid) + 3
        if members and (individual or len(members) == 512 or chars + len(label) > char_budget
                        or used + cost > byte_budget):
            # v0.10 needs a nonempty body for each single-member notification.
            emit(first if individual else "")
            members, prefixes = [], []
            chars = used = 0
        members.append(uid)
        prefixes.append(label)
        chars += len(label)
        used += cost
    emit(first)
    return parts + tail


def _mention(part):
    return isinstance(part, dict) and part["type"] == "mention"


def _plan_digest(target, parts, confirmation):
    summary = [p if isinstance(p, str) or _mention(p) else (p["type"], p["sha256"], p["filename"]) for p in parts]
    return _digest(target, summary, confirmation)


def _choose_parts(phone, target, ids, text, items, prior, confirmation):
    if not ids:
        return items, None
    parts = _mention_parts(ids, text) + items
    if len(ids) == 1 or not text.rpartition("\u2005")[2].strip():
        return parts, None
    # A v0.10 fallback is a durable sequence of distinct native mentions. On
    # replay use the original shape even after the phone has been upgraded.
    if prior:
        if prior["digest"] == _plan_digest(target, parts, confirmation):
            return parts, "batch"
    else:
        try:
            phone.require_capability("room_mention_batch", "send", timeout=2)
            return parts, "batch"
        except PhoneError as exc:
            if exc.code != "unsupported_capability":
                raise
    return _mention_parts(ids, text, individual=True) + items, "individual"


def _check_support(phone, source, confirmation, part):
    def require(name, error):
        try:
            phone.require_capability(name, "send", timeout=2)
        except PhoneError as exc:
            if exc.code == "unsupported_capability":
                raise PhoneError(422, error) from None
            raise

    if source == "owner_dm" and _PROOF.fullmatch(confirmation):
        require("owner_dm_direct", "unsupported_dm_direct")
    if source == "owner_room" and confirmation:
        require("owner_room_direct", "unsupported_room_direct")
    if _mention(part):
        require("room_mention", "unsupported_capability")
        if source == "cron":
            require("room_mention_cron", "unsupported_cron_mention")
        if "member_ids" in part:
            require("room_mention_batch", "unsupported_capability")
        elif not part["text"].partition("\u2005")[2].strip():
            require("room_mention_batch", "unsupported_empty_mention")


def _claim(db, scope, keys, digest):
    """Reserve one immutable plan. Only a confirmed non-admission can be reopened."""
    with db:
        db.executemany("""INSERT OR IGNORE INTO wn_dispatch(idem,scope,digest,expires)
                          VALUES(?,?,?,0)""", [(k, scope, digest) for k in keys])
        if any(_row(db, k)["digest"] != digest for k in keys):
            db.rollback()
            return False
        db.executemany("""UPDATE wn_dispatch SET state='ready'
                        WHERE idem=? AND state='retryable' AND action IS NULL""", [(k,) for k in keys])
        return True


def _stage_pending(db, phone, keys, parts, allowed, cancelled):
    """Stage every file before the first new POST, never ahead of a lost receipt."""
    payloads = {}
    for key, part in zip(keys, parts):
        if _row(db, key)["state"] != "ready":
            continue
        if not allowed():
            raise AccessError(_DENIED)
        if _mention(part):
            payloads[key] = part
        elif isinstance(part, str):
            payloads[key] = {"type": "text", "text": part}
        else:
            payloads[key] = _upload(db, phone, key, part, cancelled)
    return payloads


def _wait(db, phone, key, until, active):
    wait = 0.15
    row = _row(db, key)
    while row["state"] == "unknown" and time.monotonic() < until and active():
        time.sleep(min(wait, max(0, until - time.monotonic())))
        try:
            _probe(db, phone, key)
        except PhoneError as exc:
            if exc.code == "receipt_mismatch":
                raise
        row = _row(db, key)
        wait = min(2, wait * 1.7)
    return row


def deliver(service, *, source: str, target: str, operation: str, text: str = "", media=(),
            event_id: str = "", confirmation: str = "", member_id: str = "", member_ids=None,
            live: Callable[[], bool], timeout: float = 35) -> dict:
    """Submit one authorized action. Only a retry should reuse its operation ID."""
    owned = []
    result = {"state": "denied", "sent": 0, "parts": 0}
    try:
        owner = owner_id(service)
        reply = source == "owner_room" and confirmation == ""

        def authorized_target():
            scope = owner_room.current.get()
            if source == "owner_room":
                # Both room transports are bound to the real incoming event.
                # The legacy unsigned reply is restricted to its own chat.
                if not scope or scope[1].event["event_id"] != event_id or not owner_room.live(service, owner):
                    return False
                if reply:
                    return scope[1].chat == target and not member_id and not member_ids
            elif scope:
                return False
            if not _proof_ok(source, target not in (owner, "filehelper"), event_id, confirmation):
                return False
            require_target(owner, target, service=service)
            return True

        if (not isinstance(operation, str) or not operation.strip() or not 0 < timeout <= 600
                or not callable(live) or not live() or not authorized_target()):
            return result
        if not isinstance(media, (list, tuple)) or not isinstance(text, str) or "\0" in text:
            return _failure(result, "invalid_payload")
        if (not isinstance(member_id, str) or (member_ids is not None and
                (member_id or not isinstance(member_ids, (list, tuple)) or not member_ids))):
            return _failure(result, "invalid_mention")
        ids = list(member_ids) if member_ids else ([member_id] if member_id else [])
        if ids and not _valid_mention(target, ids, text, assembled=True):
            return _failure(result, "invalid_mention")
        if not reply:
            _secret()
        binding, phone = service.phone.binding, service.phone

        def allowed():
            return (live() and service.phone is phone and phone.binding == binding
                    and authorized_target() and owner_id(service) == owner)

        items = [{"type": "text", "text": text}] if text and not ids else []
        for item in media:
            if not isinstance(item, dict):
                try:
                    item = service.spool.snapshot(Path(item), service.profiles.path("default"), True)
                except (TypeError, ValueError, OSError, PhoneError, Unsendable) as exc:
                    return _failure(result, "invalid_media", message=attachment_hint(exc))
                owned.append(Path(item["path"]))
            if item.keys() != {"type", "path", "sha256", "filename"}:
                return _failure(result, "invalid_media")
            items.append(item)
        prepared = prepare_parts(items, service.spool.root)
        if items and not prepared:
            return _failure(result, "invalid_media" if media else "invalid_payload")

        def key(index):
            return _digest("wn-delivery-v1", binding, source, owner, operation, index)

        with _journal(service.root) as db:
            prior = _row(db, key(0))
            parts, mode = _choose_parts(phone, target, ids, text, prepared, prior, confirmation)
            if not parts:
                return _failure(result, "invalid_payload")
            if mode:
                result["mention_mode"] = mode
            result["parts"] = len(parts)
            keys = [key(index) for index in range(len(parts))]
            if not _claim(db, service.access.scope, keys, _plan_digest(target, parts, confirmation)):
                return _failure(result, "conflict", state="conflict")
            if prior and prior["state"] != "ready":
                result["replayed"] = True

            def cancelled():
                # Runs on each 128 KiB read. Check the active grant before each
                # attachment and POST, not by querying SQLite on each block.
                return service.phone is not phone or phone.binding != binding

            payloads = {}
            for index, k in enumerate(keys):
                row = _row(db, k)
                if row["state"] == "ready":
                    if k not in payloads:
                        payloads = _stage_pending(db, phone, keys[index:], parts[index:], allowed, cancelled)
                    if k not in payloads:
                        # A concurrent request claimed this segment during staging.
                        row = _row(db, k)
                if row["state"] == "ready" and k in payloads:
                    if not allowed():
                        return result
                    content = payloads[k]
                    _check_support(phone, source, confirmation, content)
                    if (_mention(content) or source in ("owner_dm", "owner_room")) and not allowed():
                        return result
                    # Each action's offline-queue deadline begins after the
                    # actual file transfer and the preceding action's receipt.
                    expires = int(time.time()) + 600
                    request = {"binding": binding, "action": "send", "content": content,
                               "target": {"type": "room" if target.endswith("@chatroom") else "contact", "id": target},
                               "offline_policy": "reject" if _mention(content) else "queue_until_deadline",
                               "deadline": datetime.fromtimestamp(expires, timezone.utc).isoformat()}
                    if result["sent"]:
                        request["depends_on_action_id"] = result["action_id"]
                    if reply:
                        request["reply_to_event_id"] = event_id
                        proof = {}
                    else:
                        proof = dict(channel=source, owner_id=owner, origin_event_id=event_id,
                                     confirmation=confirmation, secret=_secret())
                    result.pop("replayed", None)
                    result["state"] = "unknown"
                    _submit(db, phone, k, request, expires=expires, **proof)
                if _row(db, k)["state"] == "unknown":
                    result["state"] = "unknown"
                # A completed part should not consume a later part's receipt budget.
                row = _wait(db, phone, k, time.monotonic() + timeout, allowed)
                if row["state"] != "sent":
                    if row["action"]:
                        result["action_id"] = row["action"]
                    if row["state"] == "retryable":
                        return _failure({**result, "retryable": True}, row["reason"])
                    if row["state"] == "ready":
                        return _failure(result, "in_progress", state="unknown")
                    return _failure(result, row["reason"] or "receipt_timeout", state=row["state"])
                result.update(state="denied", action_id=row["action"], sent=result["sent"] + 1)
        return {**result, "state": "sent"}
    except AccessError as exc:
        if result["state"] == "unknown":
            return _failure(result, "unknown", state="unknown")
        code = exc.code if isinstance(exc, TargetPolicyError) else "delivery_access"
        return _failure(result, code, state="denied", message=str(exc) or _DENIED)
    except (OSError, KeyError, AttributeError, TypeError, ValueError, RuntimeError, sqlite3.Error, PhoneError, Unsendable) as exc:
        state = "unknown" if result["state"] == "unknown" else "failed"
        if isinstance(exc, PhoneError):
            code = f"http_{exc.status}" if exc.code == "http" else exc.code
            if code == "in_progress":
                state = "unknown"
        elif isinstance(exc, (sqlite3.Error, OSError)):
            code = "journal"
        else:
            code = "invalid_payload"
        return _failure(result, code, state=state)
    finally:
        for path in owned:
            with suppress(OSError, Unsendable):
                service.spool.discard(path)
