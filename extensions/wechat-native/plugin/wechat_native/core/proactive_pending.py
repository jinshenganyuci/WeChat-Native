"""One-shot recipient choice and approval, scoped to an authenticated conversation."""
from contextlib import closing, contextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

from .access import _private

TTL = 600
_INVALID = "确认单无效、已处理或已过期。请在原对话中重新发起。"


class Invalid(ValueError):
    """A fixed, safe message for the administrator."""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def discard(service, body):
    for item in body.get("media", ()):
        with suppress(Exception):
            service.spool.discard(Path(item["path"]))


@contextmanager
def _db(service):
    path = Path(service.root) / "send-approval.sqlite"
    os.close(_private(path))
    expired = []
    with closing(sqlite3.connect(path, timeout=5, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.execute("""CREATE TABLE IF NOT EXISTS approvals(
            scope TEXT, origin TEXT, issued_by TEXT, code TEXT UNIQUE, expires INTEGER,
            body TEXT, checksum TEXT, PRIMARY KEY(scope, origin))""")
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        for row in db.execute("SELECT body FROM approvals WHERE expires<=? AND body IS NOT NULL", (now,)):
            expired.append(json.loads(row[0]))
        db.execute("UPDATE approvals SET body=NULL,code=NULL WHERE expires<=? AND body IS NOT NULL", (now,))
        db.execute("DELETE FROM approvals WHERE expires<?", (now-86400,))
        # Expired records are swept even if a presented code subsequently fails verification.
        db.commit()
        for body in expired:
            discard(service, body)
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def issue(service, actor, body):
    origin = actor.turn
    code = None if body.get("direct_choice") else secrets.token_hex(4)
    with _db(service) as db:
        if db.execute("SELECT 1 FROM approvals WHERE scope=? AND origin=?", (actor.scope, origin)).fetchone():
            raise Invalid("本条消息已生成确认单，请查看原确认单。")
        db.execute("INSERT INTO approvals VALUES(?,?,?,?,?,?,?)",
                   (actor.scope, origin, origin, code, time.time() + TTL, json.dumps(body), digest(body)))
    return code


def reject_previous(service, actor):
    """A replay of an older proposal, including one from before the upgrade, cannot auto-send."""
    if not (Path(service.root) / "send-approval.sqlite").exists():
        return
    with _db(service) as db:
        if db.execute("SELECT 1 FROM approvals WHERE scope=? AND origin=?", (actor.scope, actor.turn)).fetchone():
            raise Invalid("本轮已有收件人选择或确认单，不能重复执行。")


def supersede_choices(service, actor):
    """After a fresh GUI instruction, a bare selection must not revive an old send."""
    if actor.source != "webui" or not (Path(service.root) / "send-approval.sqlite").exists():
        return
    with _db(service) as db:
        # Only GUI choices store a body with no code under this scope. Drafts
        # use their own scope, and reviewed drafts and legacy approvals have codes.
        match = "scope=? AND origin<>? AND code IS NULL AND body IS NOT NULL"
        args = (actor.scope, actor.turn)
        rows = db.execute("SELECT body FROM approvals WHERE " + match, args).fetchall()
        db.execute("UPDATE approvals SET body=NULL WHERE " + match, args)
    for row in rows:
        discard(service, json.loads(row[0]))


def take(service, actor, code, action, index=None):
    """Linearize confirmation before network I/O. Even a lost response cannot reuse this code."""
    with _db(service) as db:
        direct = code is None
        if direct:
            if actor.source != "webui" or action not in ("选择", "取消"):
                raise Invalid(_INVALID)
            # Never fall back to an older item when the latest one was consumed.
            row = db.execute("SELECT * FROM approvals WHERE scope=? ORDER BY rowid DESC LIMIT 1",
                             (actor.scope,)).fetchone()
        else:
            row = db.execute("SELECT * FROM approvals WHERE scope=? AND code=?", (actor.scope, code)).fetchone()
        if (not row or actor.turn in (row["origin"], row["issued_by"])
                or row["expires"] <= time.time() or not row["body"]):
            raise Invalid(_INVALID)
        body = json.loads(row["body"])
        if digest(body) != row["checksum"] or direct != (body.get("direct_choice") is True):
            raise Invalid(_INVALID)
        next_code = None
        choices = body["choices"]
        if action == "选择":
            if len(choices) < 2 or not 1 <= index <= len(choices):
                raise Invalid("请选择确认单中列出的序号。")
            body["choices"] = [choices[index-1]]
            if not direct:
                next_code = secrets.token_hex(4)
        elif action == "确认":
            if len(choices) != 1:
                raise Invalid("请先选择唯一的收件人。")
        elif action != "取消":
            raise Invalid(_INVALID)
        # Erase the content as soon as the last approval is used or cancelled.
        db.execute("""UPDATE approvals SET code=?,issued_by=?,body=?,checksum=?,expires=?
                   WHERE scope=? AND origin=?""",
                   (next_code, actor.turn, json.dumps(body) if next_code else None,
                    digest(body), time.time() + TTL, actor.scope, row["origin"]))
    return body, row["origin"], next_code


def invalidate_scope(service, scope):
    path = Path(service.root) / "send-approval.sqlite"
    if not path.exists():
        return
    with _db(service) as db:
        old = db.execute("SELECT body FROM approvals WHERE scope=? AND body IS NOT NULL", (scope,)).fetchall()
        db.execute("UPDATE approvals SET body=NULL,code=NULL WHERE scope=?", (scope,))
    for row in old:
        discard(service, json.loads(row[0]))


def _draft_scope(owner, binding):
    # A draft is never an approval. No MCP client can choose the destination session.
    return digest(["mcp-draft-v1", owner, binding])


def draft(service, owner, binding, body):
    handle = secrets.token_hex(16)
    scope = _draft_scope(owner, binding)
    with _db(service) as db:
        if db.execute("SELECT count(*) FROM approvals WHERE scope=? AND body IS NOT NULL", (scope,)).fetchone()[0] >= 32:
            raise Invalid("待审草稿过多，请先处理已有草稿。")
        db.execute("INSERT INTO approvals VALUES(?,?,?,?,?,?,?)",
                   (scope, handle, handle, None, time.time() + TTL, json.dumps(body), digest(body)))
    return handle


def adopt(service, actor, handle):
    """Move a draft to one live owner admission, issuing a fresh, private approval code."""
    if actor.source != "webui":
        raise Invalid(_INVALID)
    scope = _draft_scope(actor.owner, actor.binding)
    with _db(service) as db:
        row = db.execute("SELECT body, checksum, expires FROM approvals WHERE scope=? AND origin=? AND code IS NULL",
                         (scope, handle)).fetchone()
        if not row or not row[0] or row[2] <= time.time():
            raise Invalid("草稿不存在、已领取或已过期。请重新创建。")
        body = json.loads(row[0])
        if digest(body) != row[1]:
            raise Invalid(_INVALID)
        if db.execute("SELECT 1 FROM approvals WHERE scope=? AND origin=?", (actor.scope, actor.turn)).fetchone():
            raise Invalid("本条消息已有确认单，请在新消息中查看草稿。")
        code = secrets.token_hex(4)
        db.execute("""UPDATE approvals SET scope=?,origin=?,issued_by=?,code=?,expires=?
                      WHERE scope=? AND origin=?""",
                   (actor.scope, actor.turn, actor.turn, code, time.time() + TTL, scope, handle))
    return body, code
