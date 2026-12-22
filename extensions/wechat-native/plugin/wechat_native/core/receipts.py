"""Native delivery limits, durable receipt queries and media checkpoints."""
from __future__ import annotations

from contextlib import closing, contextmanager
import os
from pathlib import Path
import re
import sqlite3
import time

from .phone import PhoneError, _ACTION_ERRORS, _action_id
from .pump import _private

_SCHEMA = """
CREATE TABLE IF NOT EXISTS wn_dispatch (
    idem TEXT PRIMARY KEY, scope TEXT NOT NULL, digest TEXT NOT NULL, expires INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'ready', upload TEXT, action TEXT, due INTEGER
);
CREATE INDEX IF NOT EXISTS wn_dispatch_due ON wn_dispatch(scope,due) WHERE due IS NOT NULL;
CREATE TABLE IF NOT EXISTS wn_dispatch_recipients (
    request TEXT PRIMARY KEY, recipients TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wn_dispatch_issue (
    idem TEXT PRIMARY KEY, code TEXT NOT NULL
);
"""
_DENIED = "当前身份没有主动投递权限。"
_PROOF = re.compile("[a-f0-9]{64}")
_EVENT = re.compile("[a-f0-9]{48}")
_ROOM = re.compile("[A-Za-z0-9_-]{1,128}@chatroom")


def _proof_ok(source, external, event_id, confirmation):
    if not isinstance(event_id, str) or not isinstance(confirmation, str):
        return False
    if source == "cron":
        return not event_id and _PROOF.fullmatch(confirmation)
    if source == "owner_room":
        return _EVENT.fullmatch(event_id) and _PROOF.fullmatch(confirmation)
    if source == "owner_dm":
        if not _EVENT.fullmatch(event_id):
            return False
        if not external:
            return not confirmation
        return (_PROOF.fullmatch(confirmation) or (
            re.fullmatch("[a-f0-9]{48}:[a-f0-9]{8}", confirmation) and not confirmation.startswith(event_id + ":")))
    return (source == "webui" and not event_id
            and (_PROOF.fullmatch(confirmation) if external else not confirmation))


@contextmanager
def _journal(root):
    path = root / "dispatch.sqlite"
    os.close(_private(path))
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise sqlite3.OperationalError("dispatch WAL unavailable")
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(_SCHEMA)
        yield db


def claim_recipients(root, request, recipients):
    """Pin an explicit retry to its resolved IDs before any recipient is contacted."""
    with _journal(root) as db, db:
        db.execute("INSERT OR IGNORE INTO wn_dispatch_recipients VALUES (?,?)", (request, recipients))
        return db.execute("SELECT recipients FROM wn_dispatch_recipients WHERE request=?",
                          (request,)).fetchone()[0] == recipients


def _row(db, key):
    return db.execute("""SELECT d.*, i.code AS reason FROM wn_dispatch d
                      LEFT JOIN wn_dispatch_issue i USING(idem) WHERE d.idem=?""", (key,)).fetchone()


# Retain stable daemon states, never private phone data or arbitrary reason strings.
_RECEIPT_REASONS = {
    "pending_evidence", "native_id_missing", "receipt_timeout", "daemon_restart", "binding_changed",
    "deadline", "dependency_failed", "target_denied", "cancelled_by_client", "pre_submit_failed",
    "unsupported_capability", "room_member_changed", "not_a_friend", "directory_unavailable",
}


def _reason(db, key, code):
    if code:
        db.execute("INSERT OR REPLACE INTO wn_dispatch_issue(idem, code) VALUES(?,?)", (key, code))
    else:
        db.execute("DELETE FROM wn_dispatch_issue WHERE idem=?", (key,))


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
        updated = db.execute("""UPDATE wn_dispatch SET action=?, state=?, due=?, upload=NULL WHERE idem=?
                             AND state='unknown' AND (action IS NULL OR action=?)""",
                             (ident, status, int(time.time()) + 30 if status == "unknown" else None, key, ident))
        if updated.rowcount:
            reason = action.get("reason_code")
            if not isinstance(reason, str) or reason not in _RECEIPT_REASONS:
                reason = state
            _reason(db, key, None if status == "sent" else reason)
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

    def transfer(handle):
        return phone.upload_media(Path(part["path"]), part["type"], part["filename"],
                                  sha256=part["sha256"], upload_id=handle,
                                  checkpoint=checkpoint, cancelled=cancelled)

    handle = _row(db, key)["upload"]
    try:
        content = transfer(handle)
    except PhoneError as exc:
        # A phone upload handle can expire while the preceding message waits
        # for its receipt. Re-stage only this unsubmitted immutable file.
        if handle is None or exc.status not in (404, 410):
            raise
        with db:
            if not db.execute("""UPDATE wn_dispatch SET upload=NULL WHERE idem=?
                              AND upload=? AND state='ready' AND action IS NULL""", (key, handle)).rowcount:
                raise PhoneError(409, "in_progress") from None
        content = transfer(None)
    if (content.keys() != {"type", "media_id", "sha256"} or content["type"] not in (part["type"], "file")
            or content["sha256"] != part["sha256"] or not _action_id(content["media_id"])):
        raise PhoneError(0, "invalid_upload_receipt")
    return content


def _submit(db, phone, key, request, *, expires, **proof):
    with db:
        if not db.execute("""UPDATE wn_dispatch SET state='unknown',due=?,expires=?
                         WHERE idem=? AND state='ready'""", (int(time.time()) + 30, expires, key)).rowcount:
            return
        _reason(db, key, None)
    # From here on a process death, timeout or missing by-key result can only
    # lead to lookup. Never infer that a lost HTTP response means 'unsent'.
    try:
        if "reply_to_event_id" in request:
            receipt = phone.submit(key, request)
        else:
            receipt = phone.submit_delivery(key, request, **proof)
    except PhoneError as exc:
        # Preserve ambiguity on a transport failure or an unclassified server
        # error. A matching phone receipt always wins a race with this update.
        local = {"request_too_large", "invalid_mention", "disabled", "invalid_delivery"}
        known = local | _ACTION_ERRORS | {"tls", "transport"}
        code = exc.code if exc.code in known else f"http_{exc.status}" if exc.status else "receipt_missing"
        # Only these exact daemon responses guarantee a transient rejection
        # before admission. A generic 503 may have happened after commit.
        if exc.retryable_rejection:
            state = "retryable"
        elif code in local or exc.rejected:
            state = "failed"
        else:
            state = "unknown"
        with db:
            updated = db.execute("""UPDATE wn_dispatch SET state=?,due=? WHERE idem=?
                                 AND state='unknown' AND action IS NULL""",
                                 (state, int(time.time()) + 30 if state == "unknown" else None, key))
            if updated.rowcount:
                _reason(db, key, code)
        return
    _record(db, request["binding"], key, receipt)
