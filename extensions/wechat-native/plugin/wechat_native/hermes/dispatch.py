"""Owner-only, durable deliveries independent of the normal reply pump.

Only the gateway's verified operator turn or a signed scheduled occurrence can
supply a request identity. The journal stores no text, local names or secret.
Once a POST is claimed, even a contradictory 404 only permits another lookup.
"""
from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
import hmac
import os
from pathlib import Path
import sqlite3
import stat
import time
from typing import Callable

from ..core.access import AccessError, _person
from . import pairing_manager as manager
from .delivery_policy import sandbox_allows
from .outbound import Unsendable
from ..core.outbox import prepare_parts
from ..core.phone import _valid_mention
from .phone import PhoneError
from ..core.pump import _digest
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
            raise AccessError(_DENIED)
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
            if (not grant or not _person(grant["wxid"]) or grant["profile"] != "default"
                    or service.access._pending(db)
                    or grant["identity"] != service.profiles.identity("default", create=False)):
                raise AccessError(_DENIED)
            if bound_session_env("HERMES_SESSION_PLATFORM") == "wechat_native":
                if (bound_session_env("HERMES_SESSION_CHAT_TYPE") != "dm"
                        or bound_session_env("HERMES_SESSION_USER_ID") != grant["wxid"]
                        or bound_session_env("HERMES_SESSION_CHAT_ID") != grant["wxid"]):
                    raise AccessError(_DENIED)
            return grant["wxid"]
    except (AttributeError, OSError, RuntimeError, KeyError, TypeError, ValueError):
        raise AccessError(_DENIED) from None


def _secret():
    try:
        rec = manager.current()
        if rec and not rec['enabled']:
            raise AccessError(_DENIED)
        device = rec['device'] if rec else Path(os.environ['WN_DEVICE'])
        if not _private_dir(device):
            raise AccessError(_DENIED)
        fd = os.open(device / "delivery.key", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            m = os.fstat(fd)
            if (not stat.S_ISREG(m.st_mode) or m.st_nlink != 1 or m.st_uid != os.geteuid()
                    or stat.S_IMODE(m.st_mode) != 0o600):
                raise AccessError(_DENIED)
            raw = stream.read(66).decode("ascii").removesuffix("\n")
            if not _PROOF.fullmatch(raw):
                raise AccessError(_DENIED)
            return bytes.fromhex(raw)
    except (OSError, KeyError, ValueError, RuntimeError):
        raise AccessError(_DENIED) from None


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


def deliver(service, *, source: str, target: str, operation: str, text: str = "", media=(),
            event_id: str = "", confirmation: str = "", member_id: str = "",
            live: Callable[[], bool], timeout: float = 35, cron_tool: bool = False) -> dict:
    """Synchronous API for an already authorized request. Run in a worker.

    The caller owns any supplied Spool snapshots and can discard them on return.
    Only an authorized primary agent can supply raw paths.
    """
    owned = []
    result = {"state": "denied", "sent": 0, "parts": 0}
    try:
        owner = owner_id(service)
        if (not sandbox_allows(owner, target, service=service) or not isinstance(operation, str) or not operation.strip()
                or len(operation) > 2048 or not 0 < timeout <= 600
                or not _proof_ok(source, target not in (owner, "filehelper"), event_id, confirmation)
                or not callable(live) or not live()):
            return result
        if not isinstance(member_id, str) or (member_id and (
                source not in ("owner_dm", "webui") or media or not _valid_mention(target, member_id, text))):
            return result
        _secret()  # Fail closed before copying or uploading media when the deployment is not provisioned.
        binding, phone = service.phone.binding, service.phone

        def allowed():
            return (live() and service.phone is phone and phone.binding == binding
                    and sandbox_allows(owner, target, service=service) and owner_id(service) == owner)

        if (not isinstance(media, (list, tuple)) or len(media) > 10 or not isinstance(text, str)
                or len(text) > 256_000 or "\0" in text):
            return {**result, "state": "failed", "code": "invalid_payload"}
        items = [{"type": "text", "text": text}] if text else []
        for item in media:
            if not isinstance(item, dict):
                item = service.spool.snapshot(Path(item), service.profiles.path("default"), True)
                owned.append(Path(item["path"]))
            if item.keys() != {"type", "path", "sha256", "filename"}:
                return {**result, "state": "failed", "code": "invalid_media"}
            items.append(item)
        # A mention is a single native operation. Splitting or a text fallback
        # would change what the user approved and discard the mention metadata.
        mention = {"type": "mention", "member_id": member_id, "text": text} if member_id else None
        parts = [mention] if mention is not None else prepare_parts(items, service.spool.root)
        if not parts or len(parts) > 100:
            return {**result, "state": "failed", "code": "invalid_payload"}
        result["parts"] = len(parts)
        # Pin one complete plan before uploading any bytes, including attachment
        # order and hashes. A caller cannot replace just the tail after a crash.
        summary = ([mention] if mention is not None else
                   [p if isinstance(p, str) else (p["type"], p["sha256"], p["filename"]) for p in parts])
        digest = _digest(target, summary, confirmation)
        op = event_id if source == "owner_dm" else operation
        keys = [_digest("wn-delivery-v1", binding, source, owner, op, i) for i in range(len(parts))]
        expires = int(time.time()) + 600
        with _journal(service.root) as db:
            with db:
                db.execute("""INSERT OR IGNORE INTO wn_dispatch(idem,scope,digest,expires)
                              VALUES(?,?,?,?)""", (keys[0], service.access.scope, digest, expires))
                if _row(db, keys[0])["digest"] != digest:
                    return {**result, "state": "conflict"}
                db.executemany("""INSERT OR IGNORE INTO wn_dispatch(idem,scope,digest,expires)
                                  VALUES(?,?,?,?)""", [(k, service.access.scope, digest, expires) for k in keys[1:]])
                if any(_row(db, k)["digest"] != digest for k in keys[1:]):
                    return {**result, "state": "conflict"}
                if source == "cron" and cron_tool:
                    # Claim the automatic delivery slot in the same transaction as
                    # the plan. The queue may run after a restart or a lost receipt.
                    db.execute("INSERT OR IGNORE INTO wn_cron_tools(idem,parts) VALUES(?,?)",
                               (_digest(keys[0], target), len(keys)))
            expires = _row(db, keys[0])["expires"]
            payloads = {}
            # Validate all attachments and get phone-side handles before the
            # first text is allowed to leave this process.
            for k, part in zip(keys, parts):
                if _row(db, k)["state"] != "ready":
                    continue
                if not allowed() or time.time() >= expires:
                    return result
                if mention is not None:
                    payloads[k] = mention
                elif isinstance(part, str):
                    payloads[k] = {"type": "text", "text": part}
                else:
                    payloads[k] = _upload(db, phone, k, part,
                                          lambda: time.time() >= expires or service.phone is not phone
                                          or phone.binding != binding)
            # A long transfer uses the original grant deadline. Only start the
            # synchronous receipt wait once every attachment is ready.
            until = time.monotonic() + timeout
            for key in keys:
                state = _row(db, key)["state"]
                if state == "ready":
                    if time.time() >= expires or time.monotonic() >= until:
                        return {**result, "state": "failed", "code": "expired"}
                    if not allowed():
                        return result
                    if mention is not None:
                        try:
                            phone.require_capability("room_mention", "send", timeout=2)
                        except PhoneError as exc:
                            if exc.code == "unsupported_capability":
                                return {**result, "state": "failed", "code": exc.code}
                            return {**result, "state": "failed"}
                        if not allowed():
                            return result
                        if time.time() >= expires or time.monotonic() >= until:
                            return {**result, "state": "failed", "code": "expired"}
                    request = {"binding": binding, "action": "send", "content": payloads[key],
                               "target": {"type": "room" if target.endswith("@chatroom") else "contact", "id": target},
                               "offline_policy": "reject" if mention is not None else "queue_until_deadline",
                               "deadline": datetime.fromtimestamp(expires, timezone.utc).isoformat()}
                    if result["sent"]:
                        request["depends_on_action_id"] = result["action_id"]
                    secret = _secret()
                    result["state"] = "unknown"
                    _submit(db, phone, key, request, channel=source, owner_id=owner, origin_event_id=event_id,
                            confirmation=confirmation, secret=secret)
                wait = 0.15
                row = _row(db, key)
                while row["state"] == "unknown" and time.monotonic() < until:
                    result["state"] = "unknown"
                    if not live() or phone.binding != binding:
                        return result
                    time.sleep(min(wait, max(0, until - time.monotonic())))
                    with suppress(PhoneError):
                        _probe(db, phone, key)
                    row = _row(db, key)
                    wait = min(2, wait * 1.7)
                if row["state"] != "sent":
                    return {**result, "state": row["state"]}
                result.update(action_id=row["action"], sent=result["sent"] + 1)
        return {**result, "state": "sent"}
    except AccessError:
        return result
    except (OSError, KeyError, AttributeError, TypeError, ValueError, RuntimeError, sqlite3.Error, PhoneError, Unsendable):
        return {**result, "state": "unknown" if result["state"] == "unknown" else "failed"}
    finally:
        for path in owned:
            with suppress(OSError, Unsendable):
                service.spool.discard(path)
