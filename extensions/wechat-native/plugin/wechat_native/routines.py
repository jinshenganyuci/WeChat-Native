"""Admin-only, bound WeChat Native routes for the native Hermes scheduler."""
from __future__ import annotations

from contextlib import closing, suppress
from contextvars import ContextVar
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3

from . import dispatch
from .access import AccessError, _person
from .phone import PhoneError
from .pump import _private

_AUTH = "_wn_delivery"
_DENIED = "WeChat Native 例行任务仅可由管理员创建，收件人必须明确锁定。"
_SCOPE = "当前设置只允许管理员本人或文件传输助手作为例行任务收件人。"
_ROOM = re.compile(r"[A-Za-z0-9_-]{1,128}@chatroom")
_EXECUTION_ID = re.compile(r"[a-f0-9]{32}")
_JOB_ID = re.compile(r"[a-f0-9]{12}")
_EVENT_ID = re.compile(r"[a-f0-9]{48}")
_CONFIRM = re.compile(r"[a-f0-9]{8}")
_TAG = re.compile(r"[a-f0-9]{64}")
_CONFIRMED = ContextVar("wn_confirmed_routine", default=None)


def valid_target(value):
    return bool(isinstance(value, str) and
                (value in ("owner", "filehelper") or _person(value) or _ROOM.fullmatch(value)))


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def _store_is_primary(service):
    from cron.jobs import _current_cron_store
    return _current_cron_store().cron_dir.resolve() == service.profiles.root.resolve() / "cron"


def _target(job):
    from cron.scheduler_delivery import _normalize_deliver_value

    candidates = []
    for token in _normalize_deliver_value(job.get("deliver")).split(","):
        lane, _, value = token.strip().partition(":")
        if lane.casefold() == "wechat_native":
            candidate = value.strip() or "owner"
            if not valid_target(candidate):
                raise ValueError(_DENIED)
            candidates.append(candidate)
    if len(candidates) != 1:
        raise ValueError(_DENIED)
    return candidates[0]


def _address_is_current(service, actual, owner):
    if actual in (owner, "filehelper"):
        return True
    from .proactive import lookup
    room = bool(_ROOM.fullmatch(actual))
    rows = lookup(service, actual)
    return (any(r["id"] == actual and r["type"] == ("room" if room else "contact") for r in rows)
            and (not room or isinstance(service.phone.members(actual, limit=1).get("items"), list)))


def _tag(service, active_owner, target, job):
    from cron.job_definition import JOB_DEFINITION_FIELDS
    from cron.jobs import _normalize_job_record
    # Normalize fields the same way the scheduler/store reads them. Distinguish
    # authored fields from counters and runtime state, which change at every run.
    normalized = _normalize_job_record(job)
    authored = {key: normalized.get(key) for key in
                ((JOB_DEFINITION_FIELDS - {"schedule_display"}) | {"interpreter"})}
    material = ["routine-job-v1", service.phone.binding, active_owner, target,
                normalized.get("id"), normalized.get("created_at"), authored,
                (normalized.get("repeat") or {}).get("times")]
    return dispatch.authorization_tag(service, _json(material))


def bind(job, *, dashboard=False):
    """Authorize one final candidate outside the native store's write lock."""
    from . import proactive

    confirmed = _CONFIRMED.get()
    actor = None
    try:
        if confirmed is not None:
            service = confirmed[0]
        elif dashboard:
            from .service import Service
            service = Service()
        else:
            service, actor = proactive._context()
            actor.guard(service)
        owner = dispatch.owner_id(service)
        if not _store_is_primary(service):
            raise ValueError(_DENIED)
        candidate = _target(job)
        actual = owner if candidate == "owner" else candidate
        if confirmed is not None and confirmed[1:] != (owner, actual):
            raise ValueError(_DENIED)
        if not dispatch.sandbox_allows(owner, actual):
            raise ValueError(_SCOPE)
        if actual not in (owner, "filehelper"):
            if not (confirmed is not None or dashboard) or not _address_is_current(service, actual, owner):
                raise ValueError(_DENIED)
        if actor:
            # A language model cannot select even File Transfer silently.
            if actual == "filehelper" and not any(
                    key in actor.words.casefold() for key in ("filehelper", "文件传输助手", "文件助手")):
                raise ValueError(_DENIED)
            if actor.source == "webui" and ("微信" not in actor.words and
                                             "wechat" not in actor.words.casefold()):
                raise ValueError("请在当前 WebUI 消息明确要求通过微信接收例行任务结果。")
            actor.guard(service)
        # A slow phone lookup must not leave a stale owner or destination
        # policy attached to an otherwise valid definition.
        if (dispatch.owner_id(service) != owner or not _store_is_primary(service)
                or not dispatch.sandbox_allows(owner, actual)):
            raise ValueError(_DENIED)
        from cron.scheduler_delivery import _normalize_deliver_value
        other = _normalize_deliver_value(job.get("failure_deliver")) if job.get("failure_deliver") else ""
        if other and other not in ("local", "wechat_native", "wechat_native:" + candidate):
            raise ValueError(_DENIED)
        if actual != owner:
            job["failure_deliver"] = "local"
        elif other == "wechat_native" and candidate != "owner":
            job["failure_deliver"] = "wechat_native:" + candidate
        job[_AUTH] = _tag(service, owner, actual, job)
    except PhoneError:
        raise ValueError("无法核实微信收件人，请确认手机通道在线后重试。") from None
    except (AccessError, proactive.Invalid):
        raise ValueError(_DENIED) from None


def create_confirmed(service, owner, target, spec, origin_event_id, confirm_event_id, code, *, request_id):
    """Create through native cron after a verified, one-use administrator turn."""
    from cron.jobs import get_job
    from cron.prompt_scan import _scan_cron_prompt
    from cron.scheduler import create_job_with_scheduler_registration

    try:
        if (owner != dispatch.owner_id(service) or not _store_is_primary(service) or not valid_target(target)
                or target == "owner" or not dispatch.sandbox_allows(owner, target)
                or not isinstance(request_id, str) or not request_id or len(request_id) > 256
                or not isinstance(spec, dict) or not {"prompt", "schedule"} <= spec.keys()
                or set(spec) - {"prompt", "schedule", "name"}
                or any(not isinstance(value, str) or not value.strip() or "\0" in value
                       or len(value) > {"prompt": 10000, "schedule": 160, "name": 120}[key]
                       for key, value in spec.items())):
            raise ValueError(_DENIED)
        if origin_event_id and (not _EVENT_ID.fullmatch(origin_event_id) or request_id != origin_event_id):
            raise ValueError(_DENIED)
        if target not in (owner, "filehelper"):
            if (not _CONFIRM.fullmatch(code) or (origin_event_id or confirm_event_id) and
                    (not _EVENT_ID.fullmatch(origin_event_id) or not _EVENT_ID.fullmatch(confirm_event_id)
                     or origin_event_id == confirm_event_id)):
                raise ValueError(_DENIED)
        elif code or confirm_event_id:
            raise ValueError(_DENIED)
        if _scan_cron_prompt(spec["prompt"]):
            raise ValueError("例行任务内容未通过 Hermes 安全检查。")
        proof = hashlib.sha256(_json([service.phone.binding, owner, request_id])).hexdigest()
        digest = hashlib.sha256(_json([target, spec])).hexdigest()
        path = service.root / "routine-requests.sqlite"
        os.close(_private(path))
        with closing(sqlite3.connect(path, timeout=5)) as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise ValueError(_DENIED)
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS requests (
                           proof TEXT PRIMARY KEY, digest TEXT NOT NULL, job_id TEXT)""")
                claim = db.execute("INSERT OR IGNORE INTO requests(proof,digest) VALUES (?,?)",
                                   (proof, digest)).rowcount
            if not claim:
                row = db.execute("SELECT digest,job_id FROM requests WHERE proof=?", (proof,)).fetchone()
                if row and row[0] == digest and row[1] and (job := get_job(row[1])):
                    if _target(job) == target and job.get(_AUTH) == _tag(service, owner, target, job):
                        return {field: job.get(field) for field in ("id", "name", "next_run_at")}
                raise ValueError("此请求已有记录，请先查看例行任务，避免重复创建。")
            token = _CONFIRMED.set((service, owner, target))
            try:
                job = create_job_with_scheduler_registration(**spec, deliver="wechat_native:" + target,
                                                              wrap_response=False)
            finally:
                _CONFIRMED.reset(token)
            with db:
                db.execute("UPDATE requests SET job_id=? WHERE proof=?", (job["id"], proof))
            return {field: job.get(field) for field in ("id", "name", "next_run_at")}
    except (AccessError, OSError, TypeError, sqlite3.Error):
        raise ValueError(_DENIED) from None


def deliver(adapter, job, target, text, media_files, *, for_failure=False, force_document=False):
    """Run one already-scheduled native occurrence through the durable dispatcher."""
    from cron.jobs import get_job
    from cron.executions import get_execution

    owned = []
    try:
        service = adapter.service
        if service is None or not _store_is_primary(service):
            return "denied"
        owner = dispatch.owner_id(service)
        ident, execution_id = job.get("id", ""), job.get("execution_id", "")
        candidate = _target(job)
        actual = owner if candidate == "owner" else candidate
        lock = job.get(_AUTH)
        if (not _JOB_ID.fullmatch(ident) or not _EXECUTION_ID.fullmatch(execution_id)
                or not isinstance(lock, str) or not _TAG.fullmatch(lock)
                or target.get("platform") != "wechat_native" or target.get("chat_id") != candidate
                or target.get("thread_id") is not None
                or not dispatch.sandbox_allows(owner, actual) or (for_failure and actual != owner)
                or not hmac.compare_digest(lock, _tag(service, owner, actual, job))):
            return "denied"
        try:
            if not _address_is_current(service, actual, owner):
                return "denied"
        except PhoneError:
            return "offline"

        def live():
            if (adapter.service is not service or adapter.halt is None or adapter.halt.is_set()
                    or not _store_is_primary(service) or dispatch.owner_id(service) != owner):
                return False
            current, run = get_job(ident), get_execution(execution_id)
            if (not current or not run or run.get("job_id") != ident
                    or run.get("status") not in ("claimed", "running", "completed", "failed")
                    or current.get("paused_at") or current.get("state") == "paused"
                    or not (current.get("enabled", True) or current.get("state") == "completed")):
                return False
            if run.get("status") in ("completed", "failed"):
                from cron.delivery_queue import get_status
                row = get_status(execution_id)
                if not row or row.get("status") != "delivering":
                    return False
            return current.get(_AUTH) == lock and hmac.compare_digest(
                lock, _tag(service, owner, actual, current))

        if not live():
            return "denied"
        paths = []
        for filename, is_voice in media_files:
            # Phase 2 intentionally retired native outgoing voice bubbles.
            if is_voice or force_document:
                item = service.spool.snapshot(Path(filename), service.profiles.path("default"), True, document=True)
                owned.append(Path(item["path"]))
                paths.append(item)
            else:
                paths.append(filename)
        confirmation = dispatch.authorization_tag(service, _json(["routine-occurrence-v1", lock, execution_id, actual]))
        result = dispatch.deliver(service, source="cron", target=actual, operation=f"{ident}:{execution_id}",
                                  text=text, media=paths, confirmation=confirmation, live=live, timeout=160)
        return result["state"]
    except (AccessError, OSError, KeyError, TypeError, AttributeError, ValueError):
        return "denied"
    finally:
        for path in owned:
            with suppress(Exception):
                service.spool.discard(path)
