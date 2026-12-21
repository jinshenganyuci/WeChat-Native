"""Native delivery limits, durable receipt queries and media checkpoints."""
from __future__ import annotations

from contextlib import closing, contextmanager
import os
from pathlib import Path
import re
import sqlite3
import time

from .access import AccessError, _person
from .phone import PhoneError, _action_id
from .pump import _private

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
