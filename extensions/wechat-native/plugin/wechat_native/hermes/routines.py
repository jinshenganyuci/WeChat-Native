"""Admin-only, bound WeChat Native routes for the native Hermes scheduler."""
from __future__ import annotations

from contextlib import closing, suppress
from contextvars import ContextVar
import hashlib
import hmac
import os
from pathlib import Path
import re
import sqlite3

from . import dispatch
from ..core.access import AccessError
from ..core.addressing import _FILE, _SELF
from ..core.reminders import (
    _AUTH, _DENIED, _SCOPE, _ROOM, _TOOLS, _json, requested_target, routine_recipient, unique_target, valid_target,
)
from .phone import PhoneError
from ..core.pump import _private

_EXECUTION_ID = re.compile(r"[a-f0-9]{32}")
_JOB_ID = re.compile(r"[a-f0-9]{12}")
_EVENT_ID = re.compile(r"[a-f0-9]{48}")
_CONFIRM = re.compile(r"[a-f0-9]{8}")
_TAG = re.compile(r"[a-f0-9]{64}")
_WECHAT = re.compile(r"微信|wechat|@chatroom|wxid_|文件传输助手|文件助手|filehelper", re.I)
_CONFIRMED = ContextVar("wn_confirmed_routine", default=None)


def _store_is_primary(service):
    from ..compat.native import _current_cron_store
    return _current_cron_store().cron_dir.resolve() == service.profiles.root.resolve() / "cron"


def _target(job):
    from ..compat.native import _normalize_deliver_value

    return unique_target(_normalize_deliver_value(job.get("deliver")))


def _address_is_current(service, actual, owner):
    if actual in (owner, "filehelper"):
        return True
    from .proactive import lookup
    room = bool(_ROOM.fullmatch(actual))
    rows = lookup(service, actual)
    return (any(r["id"] == actual and r["type"] == ("room" if room else "contact") for r in rows)
            and (not room or isinstance(service.phone.members(actual, limit=1).get("items"), list)))


def _resolve(service, query, owner):
    """Resolve the human's address once. Never use model arguments to disambiguate it."""
    from .proactive import lookup
    if query == owner or query.casefold() in _SELF | {"owner", "我本人"}:
        return owner
    if query.casefold() in _FILE:
        return "filehelper"
    hits = {row["id"] for row in lookup(service, query)
            if row["type"] == ("room" if _ROOM.fullmatch(row["id"]) else "contact")
            and (query == row["id"] or query in row.get("name", "").split(" / "))}
    if len(hits) != 1:
        raise ValueError("微信例行任务收件人未找到或重名，请指定好友或群的完整名称或 ID。")
    actual, = hits
    if (not valid_target(actual) or actual in ("owner", "filehelper")
            or (_ROOM.fullmatch(actual) and not isinstance(service.phone.members(actual, limit=1).get("items"), list))):
        raise ValueError(_DENIED)
    return actual


def _tag(service, active_owner, target, job):
    from ..compat.native import JOB_DEFINITION_FIELDS, _normalize_job_record
    # Normalize fields the same way the scheduler/store reads them. Distinguish
    # authored fields from counters and runtime state, which change at every run.
    normalized = _normalize_job_record(job)
    authored = {key: normalized.get(key) for key in
                ((JOB_DEFINITION_FIELDS - {"schedule_display"}) | {"interpreter"})}
    material = ["routine-job-v1", service.phone.binding, active_owner, target,
                normalized.get("id"), normalized.get("created_at"), authored,
                (normalized.get("repeat") or {}).get("times")]
    return dispatch.authorization_tag(service, _json(material))


def authorized_targets(service, job):
    """Verify a signed definition, never runtime prompt text or the model's proposed target.

    The runner separately checks execution identity, liveness and directory membership.
    Existing native jobs keep their implicit right to their single signed recipient.
    """
    try:
        if not _store_is_primary(service) or job.get("profile") not in (None, "", "default"):
            return frozenset()
        owner = dispatch.owner_id(service)
        if _AUTH in job and _TOOLS not in job:
            candidate = _target(job)
            target = owner if candidate == "owner" else candidate
            tag, material = job[_AUTH], target
        elif _TOOLS in job and _AUTH not in job:
            record = job[_TOOLS]
            if (type(record) is not dict or record.keys() != {"targets", "tag"}
                    or type(record["targets"]) is not list or len(record["targets"]) != 1):
                return frozenset()
            target, = record["targets"]
            tag, material = record["tag"], [_TOOLS, record["targets"]]
        else:
            return frozenset()
        if (valid_target(target) and target != "owner" and isinstance(tag, str) and _TAG.fullmatch(tag)
                and hmac.compare_digest(tag, _tag(service, owner, material, job))
                and dispatch.sandbox_allows(owner, target, service=service)):
            return frozenset((target,))
    except (AccessError, AttributeError, KeyError, OSError, TypeError, ValueError):
        pass
    return frozenset()


def _check_owner(service, actor, owner, actual):
    # Directory resolution may block. Recheck every changing condition before sealing.
    if actor:
        actor.guard(service)
    if dispatch.owner_id(service) != owner or not _store_is_primary(service):
        raise ValueError(_DENIED)
    if not dispatch.sandbox_allows(owner, actual, service=service):
        raise ValueError(_SCOPE)


def _reschedule(job, key, service, actor, owner):
    """When only the clock changes, keep the already signed ID, even after a rename."""
    from ..compat.native import get_job

    if key not in job or (actor and actor.source != "webui"):
        return False
    previous = get_job(job["id"])
    if not previous or previous.get(key) != job[key]:
        return False
    targets = authorized_targets(service, previous)
    if len(targets) != 1:
        return False
    target, = targets
    material = target if key == _AUTH else [_TOOLS, [target]]
    probe = dict(job)
    for field in ("schedule", "timezone", "grace_minutes", "jitter_seconds", "catch_up", "repeat"):
        probe[field] = previous.get(field)
    tag = previous[key] if key == _AUTH else previous[key]["tag"]
    if not hmac.compare_digest(tag, _tag(service, owner, material, probe)):
        return False
    if not _address_is_current(service, target, owner):
        raise ValueError(_DENIED)
    _check_owner(service, actor, owner, target)
    tag = _tag(service, owner, material, job)
    job[key] = tag if key == _AUTH else {"targets": [target], "tag": tag}
    return True


def _bind_tools(job, dashboard):
    """An otherwise ordinary local/Telegram job may call WeChat conditionally."""
    from . import proactive
    from .service import Service

    actor = None
    try:
        if dashboard:
            words = job.get("prompt")
            if not words or not _WECHAT.search(words):
                job.pop(_TOOLS, None)
                return
            service = Service()
        else:
            service, actor = proactive._context()
            actor.guard(service)
            if actor.source != "webui":
                raise proactive.Invalid(_DENIED)
            words = actor.words
        owner = dispatch.owner_id(service)
        if not _store_is_primary(service) or job.get("profile") not in (None, "", "default"):
            raise proactive.Invalid(_DENIED)
    except (AccessError, proactive.Invalid, OSError, PhoneError):
        if _TOOLS in job:
            raise ValueError(_DENIED) from None
        # Absence of a paired default profile must not affect other Cron jobs.
        return
    if _reschedule(job, _TOOLS, service, actor, owner):
        return
    if not _WECHAT.search(words) or job.get("no_agent"):
        job.pop(_TOOLS, None)
        return
    try:
        query = routine_recipient(words)
    except proactive.Invalid:
        # Merely mentioning WeChat (e.g. reading news) grants no delivery right.
        job.pop(_TOOLS, None)
        return
    target = _resolve(service, query, owner)
    _check_owner(service, actor, owner, target)
    tag = _tag(service, owner, [_TOOLS, [target]], job)
    job[_TOOLS] = {"targets": [target], "tag": tag}


def bind(job, *, dashboard=False):
    """Authorize one final candidate outside the native store's write lock."""
    from . import proactive
    from ..compat.native import _normalize_deliver_value

    confirmed = _CONFIRMED.get()
    actor = None
    try:
        delivery = _normalize_deliver_value(job.get("deliver"))
        other = _normalize_deliver_value(job.get("failure_deliver")) if job.get("failure_deliver") else ""
        route = requested_target(delivery)
        if route is None:
            # Implicit origin and failure-only routes must not bypass the native lock.
            origin = job.get("origin") or {}
            if (confirmed is not None or requested_target(other) or _AUTH in job or
                    ("origin" in (delivery + "," + other).split(",") and isinstance(origin, dict)
                     and origin.get("platform") == "wechat_native")):
                raise ValueError(_DENIED)
            return _bind_tools(job, dashboard)
        slot, candidate = route
        if confirmed is not None:
            service, _, _, actor = confirmed
        elif dashboard:
            from .service import Service
            service = Service()
        else:
            service, actor = proactive._context()
            actor.guard(service)
        owner = dispatch.owner_id(service)
        if not _store_is_primary(service) or job.get("profile") not in (None, "", "default"):
            raise ValueError(_DENIED)
        if other and other not in ("local", "wechat_native", "wechat_native:" + candidate):
            raise ValueError(_DENIED)

        if confirmed is not None:
            if candidate != confirmed[2] or owner != confirmed[1]:
                raise ValueError(_DENIED)
            actual = candidate
            if not _address_is_current(service, actual, owner):
                raise ValueError(_DENIED)
        elif _reschedule(job, _AUTH, service, actor, owner):
            return
        elif dashboard:
            actual = _resolve(service, candidate, owner)
        elif actor.source == "webui":
            # Only the admitted owner's original text may choose a recipient.
            if not _WECHAT.search(actor.words):
                raise ValueError("请在当前 Hermes 消息中明确要求通过微信接收例行任务结果。")
            try:
                query = routine_recipient(actor.words)
            except proactive.Invalid:
                if candidate not in ("owner", owner) or not re.search(r"提醒我|通知我", actor.words):
                    raise
                query = "owner"
            actual = _resolve(service, query, owner)
            if candidate not in (actual, query) and not (
                    candidate == "owner" and (actual == owner or ":" not in delivery.split(",")[slot])):
                raise ValueError(_DENIED)
        elif actor.source == "owner_dm":
            actual = owner if candidate == "owner" else candidate
            if actual not in (owner, "filehelper") or (actual == "filehelper" and not any(
                    key in actor.words.casefold() for key in _FILE)):
                raise ValueError(_DENIED)
        else:
            raise ValueError(_DENIED)

        _check_owner(service, actor, owner, actual)
        # Canonicalize a display name before persistence. A later rename, or a
        # newly added namesake, cannot redirect a scheduled delivery.
        if candidate != actual and not (candidate == "owner" and actual == owner):
            lanes = delivery.split(",")
            lanes[slot] = "wechat_native:" + actual
            job["deliver"] = ",".join(lanes)
            candidate = actual
        if actual != owner:
            job["failure_deliver"] = "local"
        elif other and other != "local" and candidate != "owner":
            job["failure_deliver"] = "wechat_native:" + candidate
        job.pop(_TOOLS, None)
        job[_AUTH] = _tag(service, owner, actual, job)
    except PhoneError:
        raise ValueError("无法核实微信收件人，请确认手机通道在线后重试。") from None
    except (AccessError, proactive.Invalid):
        raise ValueError(_DENIED) from None


def create_direct(service, actor, body, origin):
    """The verified desktop/WebUI owner has already chosen this exact address."""
    actor.guard(service)
    if (actor.source != "webui" or not origin or len(body.get("choices", ())) != 1
            or (origin != actor.turn and body.get("direct_choice") is not True)):
        raise ValueError(_DENIED)
    request_id = hashlib.sha256(_json(["webui", actor.scope, origin])).hexdigest()
    return _create(service, actor.owner, body["choices"][0]["id"], body["spec"],
                   "", "", "", request_id=request_id, actor=actor)


def create_confirmed(service, owner, target, spec, origin_event_id, confirm_event_id, code, *, request_id):
    """Keep the previous two-turn evidence path for private WeChat messages."""
    return _create(service, owner, target, spec, origin_event_id, confirm_event_id, code, request_id=request_id)


def _create(service, owner, target, spec, origin_event_id, confirm_event_id, code, *, request_id, actor=None):
    """Create through native cron after a verified, one-use administrator turn."""
    from ..compat.native import get_job, _scan_cron_prompt, create_job_with_scheduler_registration

    try:
        if (owner != dispatch.owner_id(service) or not _store_is_primary(service) or not valid_target(target)
                or target == "owner" or not dispatch.sandbox_allows(owner, target, service=service)
                or not isinstance(request_id, str) or not request_id or len(request_id) > 256
                or not isinstance(spec, dict) or not {"prompt", "schedule"} <= spec.keys()
                or set(spec) - {"prompt", "schedule", "name"}
                or any(not isinstance(value, str) or not value.strip() or "\0" in value
                       or len(value) > {"prompt": 10000, "schedule": 160, "name": 120}[key]
                       for key, value in spec.items())):
            raise ValueError(_DENIED)
        if origin_event_id and (not _EVENT_ID.fullmatch(origin_event_id) or request_id != origin_event_id):
            raise ValueError(_DENIED)
        if actor is None and target not in (owner, "filehelper"):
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
            token = _CONFIRMED.set((service, owner, target, actor))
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
    from ..compat.native import get_job, get_execution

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
                or not dispatch.sandbox_allows(owner, actual, service=service) or (for_failure and actual != owner)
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
                from ..compat.native import get_status
                row = get_status(execution_id)
                if not row or row.get("status") != "delivering":
                    return False
            return current.get(_AUTH) == lock and hmac.compare_digest(
                lock, _tag(service, owner, actual, current))

        if not live():
            return "denied"
        from . import cron_tools
        prior = cron_tools.delivery_state(service, job, actual)
        if prior is not None:
            return prior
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
