"""Owner-only, durable deliveries independent of the normal reply pump.

Only the gateway's verified operator turn or a signed scheduled occurrence can
supply a request identity. The journal stores no text, local names or secret.
Once a POST is claimed, even a contradictory 404 only permits another lookup.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
import hashlib
import hmac
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Callable

from .access import AccessError, _person
from . import pairing_manager as manager
from .outbound import Unsendable
from .outbox import prepare_parts
from .phone import PhoneError, _action_id
from .pump import _digest, _private

_SCHEMA = """
CREATE TABLE IF NOT EXISTS wn_dispatch (
    idem TEXT PRIMARY KEY, scope TEXT NOT NULL, digest TEXT NOT NULL, expires INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'ready', upload TEXT, action TEXT, due INTEGER
);
CREATE INDEX IF NOT EXISTS wn_dispatch_due ON wn_dispatch(scope,due) WHERE due IS NOT NULL;
"""
_DENIED = "当前身份没有主动投递权限。"
_PROOF = re.compile("[a-f0-9]{64}")
_EVENT = re.compile("[a-f0-9]{48}")
_ROOM = re.compile("[A-Za-z0-9_-]{1,128}@chatroom")


def _private_dir(root):
    m = root.stat()
    return (root.is_absolute() and root.resolve(strict=True) == root and stat.S_ISDIR(m.st_mode)
            and m.st_uid == os.geteuid() and not m.st_mode & 0o077)


def owner_id(service) -> str:
    """Resolve the pinned primary from the current binding, never a supplied sender ID."""
    from agent.delegation_context import is_delegated_child_context
    from gateway.session_context import bound_session_env
    from hermes_constants import get_hermes_home, get_process_hermes_home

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


def sandbox_allows(owner: str, target: str) -> bool:
    return bool(_person(owner) and isinstance(target, str) and (
        target in (owner, "filehelper") or (
            os.environ.get("WN_DELIVERY_SCOPE") == "confirmed" and (_person(target) or _ROOM.fullmatch(target)))))


def _proof_ok(source, external, event_id, confirmation):
    if not isinstance(event_id, str) or not isinstance(confirmation, str):
        return False
    if source == "cron":
        return not event_id and _PROOF.fullmatch(confirmation)
    if source == "owner_dm":
        if not _EVENT.fullmatch(event_id):
            return False
        if not external:
            return not confirmation
        return (re.fullmatch("[a-f0-9]{48}:[a-f0-9]{8}", confirmation)
                and not confirmation.startswith(event_id + ":"))
    return (source == "webui" and not event_id
            and (_PROOF.fullmatch(confirmation) if external else not confirmation))


@contextmanager
def _journal(root):
    path = root / "dispatch.sqlite"
    os.close(_private(path))
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise AccessError(_DENIED)
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(_SCHEMA)
        yield db


def _row(db, key):
    return db.execute("SELECT * FROM wn_dispatch WHERE idem=?", (key,)).fetchone()


def _record(db, binding, key, action):
    if not action:
        return
    ident = action.get("action_id")
    state = action.get("state")
    if (action.get("binding") != binding or not _action_id(ident) or
            state not in ("queued", "preparing", "submitting", "unknown", "sent", "failed", "cancelled", "expired")):
        raise PhoneError(409, "receipt_mismatch")
    # A late 'queued' response must not undo an earlier successful probe.
    status = "failed" if state in ("failed", "cancelled", "expired") else state
    if status not in ("sent", "failed"):
        status = "unknown"
    with db:
        db.execute("""UPDATE wn_dispatch SET action=?, state=?, due=? WHERE idem=?
                  AND state='unknown' AND (action IS NULL OR action=?)""",
                   (ident, status, int(time.time()) + 30 if status == "unknown" else None, key, ident))
    if _row(db, key)["action"] != ident:
        raise PhoneError(409, "receipt_mismatch")


def _probe(db, phone, key):
    action = phone.by_key(key)
    if action:
        _record(db, phone.binding, key, action)
        if action["state"] == "unknown" and _row(db, key)["state"] == "unknown":
            _record(db, phone.binding, key, phone.reconcile(action["action_id"]))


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


def _upload(db, phone, key, part, cancelled):
    def checkpoint(handle):
        with db:
            if not db.execute("""UPDATE wn_dispatch SET upload=? WHERE idem=?
                              AND upload IS NULL AND state='ready'""", (handle, key)).rowcount:
                raise PhoneError(409, "in_progress")

    content = phone.upload_media(Path(part["path"]), part["type"], part["filename"],
                                 sha256=part["sha256"], upload_id=_row(db, key)["upload"],
                                 checkpoint=checkpoint, cancelled=cancelled)
    if (content.keys() != {"type", "media_id", "sha256"} or content["type"] not in (part["type"], "file")
            or content["sha256"] != part["sha256"] or not _action_id(content["media_id"])):
        raise PhoneError(0, "invalid_upload_receipt")
    return content


def _submit(db, phone, key, request, **proof):
    with db:
        if not db.execute("""UPDATE wn_dispatch SET state='unknown',due=?,upload=NULL
                         WHERE idem=? AND state='ready'""", (int(time.time()) + 30, key)).rowcount:
            return
    # From here on a process death, timeout or missing by-key result can only
    # lead to lookup. Never infer that a lost HTTP response means 'unsent'.
    try:
        receipt = phone.submit_delivery(key, request, **proof)
    except PhoneError as exc:
        if exc.code == "http" and exc.status in (400, 401, 403, 409, 410, 422):
            with db:
                db.execute("""UPDATE wn_dispatch SET state='failed',due=NULL WHERE idem=?
                              AND state='unknown' AND action IS NULL""", (key,))
        return
    _record(db, request["binding"], key, receipt)


def deliver(service, *, source: str, target: str, operation: str, text: str = "", media=(),
            event_id: str = "", confirmation: str = "", live: Callable[[], bool], timeout: float = 35) -> dict:
    """Synchronous API for an already authorized request. Run in a worker.

    The caller owns any supplied Spool snapshots and can discard them on return.
    Only an authorized primary agent can supply raw paths.
    """
    owned = []
    result = {"state": "denied", "sent": 0, "parts": 0}
    try:
        owner = owner_id(service)
        if (not sandbox_allows(owner, target) or not isinstance(operation, str) or not operation.strip()
                or len(operation) > 2048 or not 0 < timeout <= 600
                or not _proof_ok(source, target not in (owner, "filehelper"), event_id, confirmation)
                or not callable(live) or not live()):
            return result
        _secret()  # Fail closed before copying or uploading media when the deployment is not provisioned.
        binding, phone = service.phone.binding, service.phone

        def allowed():
            return (live() and service.phone is phone and phone.binding == binding
                    and sandbox_allows(owner, target) and owner_id(service) == owner)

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
        parts = prepare_parts(items, service.spool.root)
        if not parts or len(parts) > 100:
            return {**result, "state": "failed", "code": "invalid_payload"}
        result["parts"] = len(parts)
        # Pin one complete plan before uploading any bytes, including attachment
        # order and hashes. A caller cannot replace just the tail after a crash.
        summary = [p if isinstance(p, str) else (p["type"], p["sha256"], p["filename"]) for p in parts]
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
            expires = _row(db, keys[0])["expires"]
            payloads = {}
            # Validate all attachments and get phone-side handles before the
            # first text is allowed to leave this process.
            for k, part in zip(keys, parts):
                if _row(db, k)["state"] != "ready":
                    continue
                if not allowed() or time.time() >= expires:
                    return result
                if isinstance(part, str):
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
                    request = {"binding": binding, "action": "send", "content": payloads[key],
                               "target": {"type": "room" if target.endswith("@chatroom") else "contact", "id": target},
                               "offline_policy": "queue_until_deadline",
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
