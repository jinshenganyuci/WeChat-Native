"""Durable consumer for one explicitly paired WeChat Native stream.

The phone owns send outcomes. We commit the single right to POST before doing
I/O. An interruption after that point only permits a lookup by the original
key, even if the lookup currently returns 404.
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import datetime as dt
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from typing import Callable, NamedTuple

from .access import ProfileUnavailable, inbound_sender, quoted_media_attested
from .outbox import OUTBOUND_MEDIA_KINDS, Upload, prepare_parts, transient
from .phone import Phone, PhoneError
from .splitter import split_text


log = logging.getLogger("wechat_native")
_PROFILE_BACKOFF = (1, 3, 8, 15, 25, 25, 25)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS wn_profile_retry (
    scope TEXT NOT NULL, seq INTEGER NOT NULL, due REAL NOT NULL, attempts INTEGER NOT NULL,
    PRIMARY KEY(scope,seq)
);
CREATE TABLE IF NOT EXISTS wn_cursor (
    scope TEXT PRIMARY KEY, pos INTEGER NOT NULL DEFAULT 0, acked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS wn_inbox (
    scope TEXT NOT NULL, seq INTEGER NOT NULL, event_id TEXT NOT NULL, message_id TEXT NOT NULL,
    raw TEXT, grant TEXT, expires REAL NOT NULL, state TEXT NOT NULL,
    PRIMARY KEY(scope,seq), UNIQUE(scope,event_id), UNIQUE(scope,message_id)
);
CREATE TABLE IF NOT EXISTS wn_outbox (
    scope TEXT NOT NULL, seq INTEGER NOT NULL, part INTEGER NOT NULL, idem TEXT NOT NULL UNIQUE,
    body TEXT, state TEXT NOT NULL, action TEXT, due REAL, probes INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(scope,seq,part), FOREIGN KEY(scope,seq) REFERENCES wn_inbox(scope,seq)
);
-- Additive migration. Never mix local paths or upload handles into text.
CREATE TABLE IF NOT EXISTS wn_media (
    idem TEXT PRIMARY KEY REFERENCES wn_outbox(idem), kind TEXT NOT NULL, path TEXT NOT NULL,
    filename TEXT NOT NULL, sha256 TEXT NOT NULL, upload_id TEXT,
    retry_at REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS wn_media_path ON wn_media(path);
CREATE INDEX IF NOT EXISTS wn_probe ON wn_outbox(scope,due) WHERE due IS NOT NULL;
CREATE INDEX IF NOT EXISTS wn_work ON wn_inbox(scope,state,seq);
"""
_TERMINAL = {"sent", "failed", "cancelled", "expired"}
# Match the phone ledger's replyWindow. An individual pending send still has
# a much shorter deadline and rechecks its account and authorization before POST.
REPLY_WINDOW = 7 * 86400


class QuotedMedia(NamedTuple):
    event: dict
    allowed: Callable[[], bool]
    via_quote: bool = False


def _digest(*values) -> str:
    encoded = json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _inbound(event: dict) -> float:
    """Reject unverified group triggers and stale commands before invoking a callback."""
    if event.get("type") != "message" or not inbound_sender(event.get("data")):
        return 0
    try:
        stamp = dt.datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return 0
        created = stamp.timestamp()
    except (KeyError, AttributeError, ValueError, OverflowError, OSError):
        return 0
    now = time.time()
    return created + REPLY_WINDOW if now - REPLY_WINDOW < created <= now + 60 else 0


def _private(path: Path) -> int:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.geteuid() or info.st_mode & 0o077):
        os.close(fd)
        raise PermissionError("unsafe pump file")
    return fd


class Pump:
    def __init__(self, db_path: Path, phone: Phone, route: Callable[[dict], str | None],
                 reply: Callable[[dict, str], str | None | Future[str | None]], *,
                 cleanup_media: Callable[[Path], None] | None = None):
        self.phone, self.route, self.reply = phone, route, reply
        self.admit, self.preflight = route, None
        self.reply_pair = None
        self.binding = dict(phone.binding)
        self.scope = _digest("wechat_native", self.binding)
        self._guard = threading.Lock()
        self._writer: int | None = None
        self._initial = True
        self.on_ready = None
        self._pending: dict[int, Future[str | None]] = {}
        self._wake = threading.Event()
        self._closed = threading.Event()
        self._stop: threading.Event | None = None
        self.last_error = ""
        path = Path(db_path)
        self._outgoing = path.parent.resolve() / "outgoing"
        self._cleanup_media = cleanup_media
        self._upload: Upload | None = None
        self._transfers = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wn-upload")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(_private(path))
        self._lockfile = path.with_name(path.name + ".writer")
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        try:
            if self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("WAL unavailable")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.executescript(_SCHEMA)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO wn_cursor(scope) VALUES(?)", (self.scope,))
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self._closed.set()
        self._wake.set()
        with self._guard:
            if self._upload:
                self._upload.cancel.set()
        # A checkpoint waits for the same guard as step(). Drain the worker
        # outside it, keeping the writer lease until its last PATCH has ended.
        self._transfers.shutdown(wait=True, cancel_futures=True)
        with self._guard:
            pending, self._pending = self._pending, {}
            try:
                if self._writer is not None:
                    self._scrub_unknown()
            finally:
                self._release_writer()
                self.db.close()
        # Cancellation callbacks can re-enter the adapter. Never call them under the guard.
        for future in pending.values():
            future.cancel()

    def _stopping(self):
        return self._closed.is_set() or (self._stop is not None and self._stop.is_set())

    def _scrub_unknown(self):
        with self.db:
            self.db.execute("""UPDATE wn_inbox SET raw=NULL,grant=NULL WHERE scope=?
                AND state='reply_unknown' AND raw IS NOT NULL""", (self.scope,))

    def _claim_writer(self):
        if self._writer is not None:
            return
        fd = _private(self._lockfile)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Retain this file lock across steps while any async turn owns an
            # input. On fresh acquisition no previous worker can still stage.
            self._scrub_unknown()
        except BaseException:
            os.close(fd)
            raise
        self._writer = fd

    def _release_writer(self):
        if self._writer is not None:
            os.close(self._writer)
            self._writer = None

    def _handoff(self):
        # Only the exclusive writer can advance a cursor. Ignore messages owned
        # by the other console without erasing receipts or moving an ACK back.
        rec = getattr(self.phone, 'enrollment', None)
        if isinstance(rec, dict) and rec.get('cursor', 0) > 0:
            with self.db:
                self.db.execute('UPDATE wn_cursor SET pos=max(pos, ?) WHERE scope=?',
                                (rec['cursor'], self.scope))

    def _cursor(self):
        return self.db.execute("SELECT pos,acked FROM wn_cursor WHERE scope=?", (self.scope,)).fetchone()

    def _receive(self):
        after, acked = self._cursor()
        page = self.phone.page(after)
        items = page["items"]
        pos = page["next_after"]
        if (page["binding"] != self.binding or pos != after + len(items)
                or any(e["binding"] != self.binding or e["seq"] != n
                       for n, e in enumerate(items, after + 1))):
            raise PhoneError(409, "stream_gap")
        accepted = []
        for event in items:
            expires = _inbound(event)
            if expires:
                grant = self.admit(event)
                if grant:
                    accepted.append((self.scope, event["seq"], event["event_id"],
                                     event["data"]["message_id"], json.dumps(event), grant, expires))
        if items:
            with self.db:
                self.db.executemany("""INSERT INTO wn_inbox
                    (scope,seq,event_id,message_id,raw,grant,expires,state)
                    VALUES(?,?,?,?,?,?,?,'accepted') ON CONFLICT DO NOTHING""", accepted)
                self.db.execute("UPDATE wn_cursor SET pos=? WHERE scope=?", (pos, self.scope))
        # Retry the last unconfirmed ACK even after restart against an empty page.
        if pos > acked:
            self.phone.ack(pos)
            with self.db:
                self.db.execute("UPDATE wn_cursor SET acked=? WHERE scope=?", (pos, self.scope))
        return page["has_more"]

    def _finish(self, seq, state):
        # Caller owns the transaction. Keep deduplication keys, discard message bodies.
        self.db.execute("DELETE FROM wn_profile_retry WHERE scope=? AND seq=?", (self.scope, seq))
        self.db.execute("""UPDATE wn_inbox SET state=?,raw=NULL,grant=NULL
                          WHERE scope=? AND seq=?""", (state, self.scope, seq))
        self.db.execute("""UPDATE wn_outbox SET state='cancelled',body=NULL,due=NULL
                          WHERE scope=? AND seq=? AND state IN ('ready','quote_ready','upload')""", (self.scope, seq))

    def _current(self, row):
        if (self.phone.binding == self.binding and row["expires"] > time.time()
                and self.route(json.loads(row["raw"])) == row["grant"]):
            return True
        with self.db:
            self._finish(row["seq"], "stale")
        return False

    def _enqueue(self, row, chunks, *, quote=None):
        """The caller commits every part and the inbox transition together."""
        seq = row["seq"]
        data = json.loads(row["raw"])["data"]
        quote = (data["conversation"]["type"] == "room" or data["kind"] == "quote") if quote is None else quote
        text_seen = False
        for n, chunk in enumerate(chunks):
            key = _digest(self.scope, row["message_id"], n)
            explicit = isinstance(chunk, dict) and chunk["type"] == "quote"
            if explicit:
                chunk = chunk["text"]
            media = isinstance(chunk, dict)
            # Persist intent across restarts without keeping a second copy of
            # the original message. Attachments never become quote payloads.
            state = "upload" if media else "quote_ready" if not text_seen and (explicit or quote) else "ready"
            if not media:
                text_seen = True
            self.db.execute("""INSERT INTO wn_outbox(scope,seq,part,idem,body,state)
                VALUES(?,?,?,?,?,?)""", (self.scope, seq, n, key, None if media else chunk, state))
            if media:
                self.db.execute("""INSERT INTO wn_media(idem,kind,path,filename,sha256)
                    VALUES(?,?,?,?,?)""", (key, chunk["type"], chunk["path"],
                                           chunk["filename"], chunk["sha256"]))
        self.db.execute("""UPDATE wn_inbox SET state='sending'
                        WHERE scope=? AND seq=?""", (self.scope, seq))

    def stage(self, event: dict, token: str, text: str) -> bool:
        return self.stage_parts(event, token, [{"type": "text", "text": text}])

    def quoted_media(self, event: dict, token: str, *, owner: bool = False) -> QuotedMedia | None:
        """Resolve a quote through this live turn, with a fallback for earlier phones."""
        data = event["data"]
        ref = data.get("quoted")
        if (data["kind"] != "quote" or not isinstance(ref, dict) or ref.get("available") is not True
                or not isinstance(ref.get("kind"), str) or ref["kind"] not in OUTBOUND_MEDIA_KINDS
                or not isinstance(ref.get("message_id"), str)
                or not re.fullmatch(r"[1-9][0-9]{0,18}", ref["message_id"])
                or int(ref["message_id"]) >= 2**63 or not self.live_turn(event, token)):
            return None
        if "quoted_media" in data:
            if not quoted_media_attested(data):
                return None
            # Use the current quote event only. The daemon and Hook resolve
            # its verified reference internally, including after a retry.
            return QuotedMedia(event, lambda: self.live_turn(event, token), via_quote=True)
        # The opaque event ID and sequence come from this binding's own ledger.
        # Never interpret a quoted path, sender or event ID as a credential.
        with self._guard:
            if self._stopping():
                return None
            row = self.db.execute("""SELECT seq,event_id FROM wn_inbox WHERE scope=?
                AND message_id=? AND seq<? AND expires>?""",
                (self.scope, ref["message_id"], event["seq"], time.time())).fetchone()
        if row is None:
            return None
        # Re-read exactly that event. Do not hold the writer lock across I/O,
        # consume a stream position, handle a command or re-run the old turn.
        page = self.phone.page(row["seq"] - 1, limit=1)
        if page.get("binding") != self.binding or len(page["items"]) != 1:
            return None
        source = page["items"][0]
        if (source.get("event_id") != row["event_id"] or source.get("seq") != row["seq"]
                or source.get("binding") != self.binding or not _inbound(source)):
            return None
        original = source["data"]
        if (original["message_id"] != ref["message_id"] or original["kind"] != ref["kind"]
                or original["conversation"] != data["conversation"]):
            return None
        # A verified owner may resolve exact messages already admitted in
        # that room. No other profile's cache or history is consulted.
        cross_author = original["sender_id"] != data["sender_id"]
        if cross_author and (not owner or data["conversation"]["type"] != "room"):
            return None
        grant = self.route(source)
        if not grant or not cross_author and grant.partition(".")[0] != token.partition(".")[0]:
            return None

        def still_allowed():
            return bool(_inbound(source) and self.route(source) == grant and self.live_turn(event, token))

        return QuotedMedia(source, still_allowed) if still_allowed() else None

    def live_turn(self, event: dict, token: str) -> bool:
        """Authorize ephemeral feedback without ever consuming the final batch."""
        with self._guard:
            pending = self._pending.get(event["seq"])
            if (self._writer is None or self._stopping() or pending is None or pending.done()
                    or self.phone.binding != self.binding or event["binding"] != self.binding):
                return False
            row = self.db.execute("""SELECT raw,grant,expires FROM wn_inbox WHERE scope=? AND seq=?
                AND state='reply_unknown' AND raw IS NOT NULL""", (self.scope, event["seq"])).fetchone()
            return bool(row and row["expires"] > time.time() and row["grant"] == token
                        and json.loads(row["raw"]) == event and self.route(event) == token)

    def stage_parts(self, event: dict, token: str, parts: list[dict], *, quote=None) -> bool:
        """Accept one final response from a live turn. Only the pump posts it."""
        seq = event.get("seq") if isinstance(event, dict) else None
        if type(seq) is not int or not isinstance(token, str) or not token or self._stopping():
            return False
        chunks = prepare_parts(parts, self._outgoing)
        if not chunks:
            return False
        with self._guard:
            future = self._pending.get(seq)
            if (future is None or future.done() or self._stopping()
                    or self._writer is None or self.phone.binding != self.binding):
                return False
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                row = self.db.execute("""SELECT * FROM wn_inbox WHERE scope=? AND seq=?
                    AND state='reply_unknown' AND raw IS NOT NULL""", (self.scope, seq)).fetchone()
                if row is None or row["grant"] != token or json.loads(row["raw"]) != event:
                    return False
                if self.route(event) != token or row["expires"] <= time.time():
                    self._finish(seq, "stale")
                    return False
                self._enqueue(row, chunks, quote=quote)
                if self._stopping() or future.done():
                    self.db.rollback()
                    return False
            self._wake.set()
            return True

    def _reap(self):
        for seq, future in list(self._pending.items()):
            if not future.done():
                continue
            failed = future.cancelled() or future.exception() is not None
            state = "reply_unknown" if failed else "steered" if future.result() == "steered" else "ignored"
            # A turn can fail after staging, or after the phone already
            # accepted its response. Its completion must never undo either.
            with self.db:
                self.db.execute("""UPDATE wn_inbox SET state=?,raw=NULL,grant=NULL
                    WHERE scope=? AND seq=? AND state='reply_unknown'""",
                    (state, self.scope, seq))
            del self._pending[seq]

    def _ready(self):
        # Preserve order within the speaker lease, without blocking other users.
        return self.db.execute("""SELECT i.* FROM wn_inbox i LEFT JOIN wn_profile_retry r USING(scope,seq)
            WHERE i.scope=? AND i.state='accepted' AND (r.due IS NULL OR r.due<=?)
            AND NOT EXISTS (SELECT 1 FROM wn_profile_retry p JOIN wn_inbox prev USING(scope,seq)
                WHERE p.scope=i.scope AND p.seq<i.seq AND prev.state='accepted'
                AND substr(prev.grant,1,instr(prev.grant,'.'))=substr(i.grant,1,instr(i.grant,'.')))
            ORDER BY i.seq LIMIT 1""", (self.scope, time.time())).fetchone()

    def _companion(self, row, event):
        # Desktop uploads can be committed AFTER their caption. Only two
        # adjacent entries in the same native poll may share a private turn.
        if not self.reply_pair or event["data"]["conversation"]["type"] != "contact":
            return None
        other = self.db.execute("""SELECT * FROM wn_inbox WHERE scope=? AND seq=?
            AND state='accepted' AND expires>?""", (self.scope, row["seq"] + 1, time.time())).fetchone()
        if other is None or other["grant"].partition(".")[0] != row["grant"].partition(".")[0]:
            return None
        following = json.loads(other["raw"])
        first, second = event["data"], following["data"]
        if (event["occurred_at"] != following["occurred_at"] or event["binding"] != following["binding"]
                or first["sender_id"] != second["sender_id"] or first["conversation"] != second["conversation"]
                or {first["kind"], second["kind"]} != {"text", "file"}):
            return None
        # Preserve the normal command path for /new, /voice, grants etc.
        text = first if first["kind"] == "text" else second
        if not text["text"].strip() or text["text"].lstrip().casefold().startswith(("/", "@file:", "@image:", "@url:")):
            return None
        try:
            if self.preflight and not self.preflight(following, other["grant"]):
                return None
        except ProfileUnavailable:
            return None  # The second event retains its independent retry budget.
        if self.route(following) != other["grant"]:
            return None
        return following, other["grant"]

    def _generate(self):
        row = self._ready()
        if row is None:
            return
        seq = row["seq"]
        if self.preflight and row["expires"] > time.time():
            try:
                if not self.preflight(json.loads(row["raw"]), row["grant"]):
                    with self.db:
                        self._finish(seq, "stale")
                    return
            except ProfileUnavailable as exc:
                with self.db:
                    previous = self.db.execute("SELECT attempts FROM wn_profile_retry WHERE scope=? AND seq=?",
                                               (self.scope, seq)).fetchone()
                    n = previous[0] if previous else 0
                    if n >= len(_PROFILE_BACKOFF):
                        self._finish(seq, "profile_failed")
                        log.error("profile_failed seq=%s reason=%s", seq, exc)
                    else:
                        due = min(row["expires"], time.time() + _PROFILE_BACKOFF[n])
                        self.db.execute("INSERT OR REPLACE INTO wn_profile_retry VALUES (?,?,?,?)",
                                        (self.scope, seq, due, n + 1))
                        log.warning("profile_retry seq=%s attempt=%d reason=%s", seq, n + 1, exc)
                return
        if not self._current(row):
            return
        event = json.loads(row["raw"])
        companion = self._companion(row, event)
        last = seq + 1 if companion else seq
        # Generation can execute an administrative command. A process crash here
        # leaves a visible indeterminate outcome, never a second tool invocation.
        with self.db:
            self.db.execute("DELETE FROM wn_profile_retry WHERE scope=? AND seq BETWEEN ? AND ?",
                            (self.scope, seq, last))
            self.db.execute("""UPDATE wn_inbox SET state='reply_unknown'
                               WHERE scope=? AND seq BETWEEN ? AND ?""", (self.scope, seq, last))
        try:
            text = (self.reply_pair(event, row["grant"], companion) if companion
                    else self.reply(event, row["grant"]))
            if companion:
                if not isinstance(text, Future):
                    raise TypeError("A document pair requires asynchronous dispatch")
                self._pending[last] = text
            if isinstance(text, Future):
                self._pending[seq] = text
                text.add_done_callback(lambda _, wake=self._wake: wake.set())
                return
            chunks = split_text(text) if text else []
        except BaseException:
            with self.db:
                self._finish(seq, "reply_unknown")
                if companion:
                    self._finish(last, "reply_unknown")
            raise
        with self.db:
            if not chunks:
                self._finish(seq, "ignored")
                return
            self._enqueue(row, chunks)

    def _record(self, row, action):
        if action["binding"] != self.binding or (row["action"] and row["action"] != action["action_id"]):
            raise PhoneError(409, "receipt_mismatch")
        state = action["state"]
        seq = row["seq"]
        due = None if state in _TERMINAL else time.time() + (30 if state == "unknown" else 2)
        with self.db:
            self.db.execute("UPDATE wn_outbox SET action=?,state=?,due=? WHERE idem=?",
                            (action["action_id"], state, due, row["idem"]))
            if state in _TERMINAL:
                if state != "sent" or not self.db.execute("""SELECT 1 FROM wn_outbox
                        WHERE scope=? AND seq=? AND state!='sent'""",
                        (self.scope, seq)).fetchone():
                    self._finish(seq, state)

    def _probe(self):
        if self.phone.binding != self.binding:
            raise PhoneError(409, "binding_mismatch")
        row = self.db.execute("""SELECT o.*,i.expires FROM wn_outbox o JOIN wn_inbox i USING(scope,seq)
            WHERE o.scope=? AND o.due<=? AND o.state NOT IN ('ready','quote_ready','upload')
            ORDER BY o.due LIMIT 1""", (self.scope, time.time())).fetchone()
        if row is None:
            return
        # Schedule *before* the call so a broken lookup cannot starve other rows.
        due = time.time() + min(300, 2 << min(row["probes"], 8))
        if due > row["expires"] + 7 * 86400:
            due = None
        with self.db:
            self.db.execute("UPDATE wn_outbox SET due=?,probes=probes+1 WHERE idem=?", (due, row["idem"]))
            if due is None:
                self._finish(row["seq"], "unresolved")
                return
        action = self.phone.by_key(row["idem"])
        if action is None:
            return
        self._record(row, action)
        if action["state"] == "unknown":
            checked = self.phone.reconcile(action["action_id"])
            if checked["action_id"] != action["action_id"]:
                raise PhoneError(409, "receipt_mismatch")
            self._record(row, checked)

    def _next_part(self):
        now = time.time()
        return self.db.execute("""SELECT i.*,o.part,o.idem,o.body,o.action,o.probes,o.state AS part_state,
                m.kind,m.path,m.filename,m.sha256,m.upload_id,m.attempts
            FROM wn_inbox i JOIN wn_outbox o USING(scope,seq)
            LEFT JOIN wn_media m ON o.idem=m.idem
            WHERE i.scope=? AND i.state='sending' AND (o.due IS NULL OR o.due<=?) AND
                (o.state IN ('ready','quote_ready') OR (o.state='upload' AND ? AND m.retry_at<=?))
            AND NOT EXISTS(SELECT 1 FROM wn_outbox p WHERE p.scope=o.scope AND p.seq=o.seq
                AND p.part<o.part AND p.state!='sent') ORDER BY i.seq,o.part LIMIT 1""",
            (self.scope, now, self._upload is None, now)).fetchone()

    def _collect_media(self):
        # A previous unknown part may still need days of receipt probes. Pending
        # files lose their authority at the original event deadline regardless.
        now = time.time()
        expired = self.db.execute("""SELECT DISTINCT i.seq FROM wn_inbox i
            JOIN wn_outbox o USING(scope,seq) WHERE i.scope=? AND i.state='sending'
            AND o.state='upload' AND i.expires<=?""", (self.scope, now)).fetchall()
        with self.db:
            for seq, in expired:
                self._finish(seq, "stale")
        # Retain each path until the callback has succeeded. A crash after
        # unlink is harmless because missing files count as already cleaned.
        rows = self.db.execute("""SELECT m.idem,m.path FROM wn_media m JOIN wn_outbox o USING(idem)
            WHERE o.scope=? AND o.state!='upload' AND m.retry_at<=? LIMIT 32""",
            (self.scope, now)).fetchall()
        for key, name in rows:
            if self._upload and self._upload.row["path"] == name:
                continue
            if self._cleanup_media and not self.db.execute(
                    "SELECT 1 FROM wn_media WHERE path=? AND idem!=?", (name, key)).fetchone():
                try:
                    self._cleanup_media(Path(name))
                except FileNotFoundError:
                    pass
                except Exception:
                    with self.db:
                        self.db.execute("UPDATE wn_media SET retry_at=? WHERE idem=?", (now + 60, key))
                    continue
            with self.db:
                self.db.execute("DELETE FROM wn_media WHERE idem=?", (key,))

    def _start_upload(self, row):
        def checkpoint(upload_id):
            # The server allocates the handle once. Persist it before the first
            # chunk, then let HEAD decide where every later attempt resumes.
            with self._guard:
                if (self._stopping() or not self._current(row) or not isinstance(upload_id, str)
                        or not 0 < len(upload_id) <= 256):
                    raise PhoneError(0, "cancelled")
                with self.db:
                    changed = self.db.execute("""UPDATE wn_media SET upload_id=?
                        WHERE idem=? AND upload_id IS NULL""", (upload_id, row["idem"]))
                    if changed.rowcount != 1:
                        raise PhoneError(0, "checkpoint_conflict")

        self._upload = Upload(row, self._outgoing, self.phone, self.binding, self._stopping,
                              checkpoint, self._transfers, self._wake)

    def _complete_upload(self, job: Upload):
        row = job.row
        self._upload = None
        if self._stopping() or job.cancel.is_set() or not self._current(row):
            return
        try:
            content = job.future.result()
        except Exception as exc:
            with self.db:
                if isinstance(exc, PhoneError) and row["upload_id"] and exc.status in (404, 410):
                    # No action has been submitted for this part yet. An expired
                    # handle can be replaced by uploading the same snapshot.
                    self.db.execute("UPDATE wn_media SET upload_id=NULL WHERE idem=?", (row["idem"],))
                elif transient(exc):
                    retry = time.time() + min(60, 2 << min(row["attempts"], 5))
                    self.db.execute("""UPDATE wn_media SET attempts=attempts+1,retry_at=?
                        WHERE idem=?""", (min(retry, row["expires"]), row["idem"]))
                else:
                    self.db.execute("UPDATE wn_outbox SET state='failed' WHERE idem=?", (row["idem"],))
                    self._finish(row["seq"], "failed")
            return
        self._post(row, content)

    def _send(self):
        if self._upload:
            if self._upload.future.done():
                self._complete_upload(self._upload)
                return
            if not self._upload.cancel.is_set() and not self._current(self._upload.row):
                self._upload.cancel.set()
        row = self._next_part()
        if row is None or not self._current(row):
            return
        if row["part_state"] == "upload":
            # Stop unsent audio entries from older releases without touching
            # the lookup-only path for any already-submitted action.
            if row["kind"] not in OUTBOUND_MEDIA_KINDS:
                with self.db:
                    self.db.execute("UPDATE wn_outbox SET state='rejected',due=NULL WHERE idem=?",
                                    (row["idem"],))
                    self._finish(row["seq"], "rejected")
                return
            self._start_upload(row)
            return
        kind = "quote" if row["part_state"] == "quote_ready" else "text"
        self._post(row, {"type": kind, "text": row["body"]})

    def _post(self, row, content):
        if self._stopping():
            return
        if content["type"] in ("video", "quote"):
            # A preflight capability probe cannot have submitted an action.
            # Only quote formatting is optional. Preserve the authenticated
            # reply anchor, order, content and idempotency key on fallback.
            try:
                self.phone.require_capability(content["type"], "send")
            except PhoneError as exc:
                if exc.code != "unsupported_capability":
                    raise
                if content["type"] == "quote":
                    content = {"type": "text", "text": content["text"]}
                else:
                    with self.db:
                        self.db.execute("UPDATE wn_outbox SET state='rejected',body=NULL WHERE idem=?",
                                        (row["idem"],))
                        self._finish(row["seq"], "rejected")
                    return
            if self._stopping() or not self._current(row):
                return
        event = json.loads(row["raw"])
        deadline = dt.datetime.fromtimestamp(min(row["expires"], time.time() + 600), dt.timezone.utc)
        request = {"binding": self.binding, "action": "send", "target": event["data"]["conversation"],
                   "reply_to_event_id": row["event_id"], "deadline": deadline.isoformat(),
                   "offline_policy": "queue_until_deadline", "content": content}
        with self.db:
            changed = self.db.execute("""UPDATE wn_outbox SET state='unknown',body=NULL,due=?
                WHERE idem=? AND state IN ('ready','quote_ready','upload')""", (time.time(), row["idem"]))
            if changed.rowcount != 1:
                return
        try:
            action = self.phone.submit(row["idem"], request)
        except PhoneError as exc:
            if exc.retryable_rejection:
                # The phone explicitly declined before registering an action.
                # Keep the original binding, grant, content and operation key.
                # Recheck the grant again before posting the same part.
                retry = min(row["expires"], time.time() + min(60, 2 << min(row["probes"], 5)))
                with self.db:
                    self.db.execute("""UPDATE wn_outbox SET state=?,body=?,due=?,probes=probes+1
                                    WHERE idem=? AND state='unknown' AND action IS NULL""",
                                    (row["part_state"], row["body"], retry, row["idem"]))
                return
            if exc.rejected:
                with self.db:
                    self.db.execute("UPDATE wn_outbox SET state='rejected',due=NULL WHERE idem=?", (row["idem"],))
                    self._finish(row["seq"], "rejected")
            raise
        self._record(row, action)

    def step(self, stop: threading.Event | None = None) -> bool:
        """One page and at most one probe, generation and POST. Never wait for SSE."""
        with self._guard:
            if stop is not None:
                self._stop = stop
            if self._stopping():
                return False
            self._wake.clear()
            if self.phone.binding != self.binding:
                raise PhoneError(409, "binding_mismatch")
            self._claim_writer()
            try:
                if self._initial:
                    self._handoff()
                    self._initial = False
                self._reap()
                try:
                    more = self._receive()
                    if self.on_ready:
                        self.on_ready()
                        self.on_ready = None
                except PhoneError:
                    # A stale page cursor or missing ACK does not erase in-flight
                    # lookups. The key endpoint independently checks the binding.
                    self._probe()
                    raise
                if self._stopping():
                    return False
                self._probe()
                if self._stopping():
                    return False
                self._generate()
                if self._stopping():
                    return False
                self._send()
                return bool(more or self._next_part() or self._ready())
            finally:
                try:
                    self._collect_media()
                finally:
                    if not self._pending and not self._upload:
                        self._release_writer()

    def run(self, stop: threading.Event):
        """SSE is a hint. Only contiguous pages advance the saved cursor."""
        delay = 1
        while not stop.is_set() and not self._closed.is_set():
            try:
                more = self.step(stop)
                self.last_error = ""
                delay = 1
                if self._stopping() or more:
                    continue
                if self._pending or self._upload:
                    # A local reply cannot wake the phone's SSE connection.
                    # Continue checking inbound and receipts while turns run.
                    self._wake.wait(0.5)
                    continue
                due = self.db.execute("""SELECT min(due) FROM (
                    SELECT min(due) AS due FROM wn_outbox WHERE scope=?
                    UNION ALL SELECT min(r.due) FROM wn_profile_retry r JOIN wn_inbox i USING(scope,seq)
                    WHERE r.scope=? AND i.state='accepted'
                    UNION ALL SELECT min(m.retry_at) FROM wn_media m JOIN wn_outbox o USING(idem)
                    WHERE o.scope=? AND o.state='upload' AND m.retry_at>0)""",
                    (self.scope, self.scope, self.scope)).fetchone()[0]
                if due is not None and due - time.time() < 30:
                    stop.wait(max(0.1, min(3, due - time.time())))
                    continue
                stream = self.phone.hints(self._cursor()[0])
                try:
                    if next(stream, None) is None:
                        stop.wait(1)
                finally:
                    stream.close()
            except Exception as exc:
                # No raw exception: SQL, model and network details may contain private data.
                self.last_error = (f"phone_{exc.status}" if isinstance(exc, PhoneError)
                                   else "worker_error")
                stop.wait(delay)
                delay = min(delay * 2, 30)
