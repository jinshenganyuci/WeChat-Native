"""Sign the owner's task definition. Its automatic routes and its tool actions are independent."""
from __future__ import annotations

from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import re
import sqlite3

from . import dispatch
from .delivery_policy import TARGET_POLICY_CODES, TargetPolicyError
from .phone import PhoneError
from ..core.access import AccessError
from ..core.pump import _private
from ..core.reminders import (
    _AUTH, _DENIED, _ROOM, _TOOLS, _json, requested_targets, targets, valid_target,
)
from ..core.spool import Unsendable

_EXECUTION_ID = re.compile(r"[a-f0-9]{32}")
_JOB_ID = re.compile(r"[a-f0-9]{12}")
_TAG = re.compile(r"[a-f0-9]{64}")
_OWNER_SCOPE = "owner-v2"
_SOURCES = ("webui", "owner_dm", "owner_room", "mcp")
_MANUAL = "_wn_manual"
_CLOCK = {"name", "schedule", "schedule_display", "timezone", "catch_up", "jitter_seconds", "grace_minutes"}


def _store_is_primary(service):
    from ..compat.native import _current_cron_store
    return _current_cron_store().cron_dir.resolve() == service.profiles.root.resolve() / "cron"


def direct_schedule_consent(job=None):
    """An operator DM authorizes this call only. Never persist an approval in the session."""
    from ..compat import native
    from . import cron_tools, favorites, proactive

    turn = favorites._SCOPE.get()
    if not turn or native.viewer_turn.get() is not None:
        return False  # WebUI also opens historical WeChat conversations.
    adapter, ticket, _ = turn
    event = native._SESSION_TURN_EVENT.get()
    source = getattr(event, "source", None)
    if (not source or getattr(event, "internal", False) or native.bound_turn_origin()
            or getattr(event, "message_id", None) != ticket.event["event_id"]
            or not ticket.matches(source) or not favorites.owner_ticket(ticket)
            or (getattr(adapter.gateway_runner, "adapters", None) or {}).get(adapter.platform) is not adapter
            or native.in_delegated_child(include_subprocesses=True) or native.detached_fork_origin()
            or cron_tools.in_execution() or native.current_cron_execution()):
        raise AccessError("当前会话无法核实微信管理员私聊，未保存定时任务。")
    service, actor = proactive._context()
    if (service is not adapter.service or actor.source != "owner_dm"
            or actor.turn != ticket.event["event_id"] or not _store_is_primary(service)):
        raise AccessError(_DENIED)
    actor.guard(service)
    if job is not None:
        if job.get("profile") not in (None, "", "default"):
            raise AccessError(_DENIED)
        # Removing the tag must not turn a signed route into a local-only job.
        needs_grant = _AUTH in job or _TOOLS in job or any(
            requested_targets(native._normalize_deliver_value(job.get(key)))
            for key in ("deliver", "failure_deliver"))
        if needs_grant and not grant(service, job):
            raise AccessError("原任务的微信授权校验失败，未修改或恢复任务。")
    return True


def _address_is_current(service, actual, owner):
    if actual in (owner, "filehelper"):
        return True
    from .proactive import lookup
    kind = "room" if _ROOM.fullmatch(actual) else "contact"
    return any(r["id"] == actual and r["type"] == kind for r in lookup(service, actual))


# Wire schemas are deliberately independent of the installed scheduler. A
# missing optional host field must not append a new null to every old proof.
_V108 = frozenset("""
    name prompt skills skill model provider base_url script no_agent monitor_script
    monitor_url context_from schedule deliver origin enabled_toolsets workdir
    attach_to_session reasoning_effort failure_deliver timezone grace_minutes
    jitter_seconds catch_up wrap_response interpreter
""".split())
_DEFAULTED = "enabled_toolsets_defaulted"
_V111 = _V108 | {_DEFAULTED}


def _fields(job, legacy):
    from ..compat.native import JOB_DEFINITION_FIELDS

    # Unknown, populated definition fields are signed too, including false,
    # zero and []. Never try a smaller schema that drops a supplied value.
    fields = _V108 if legacy else _V111
    extra = (JOB_DEFINITION_FIELDS | {"owner_plugin"}) - fields - {"schedule_display"}
    return fields | {k for k in extra if job.get(k) is not None}


def _tag(service, active_owner, target, job, *, legacy=False):
    from ..compat.native import _normalize_job_record
    normalized = _normalize_job_record(job)
    authored = {key: normalized.get(key) for key in _fields(normalized, legacy)}
    material = ["routine-job-v1", service.phone.binding, active_owner, target,
                normalized.get("id"), normalized.get("created_at"), authored,
                (normalized.get("repeat") or {}).get("times")]
    return dispatch.authorization_tag(service, _json(material))


@dataclass(frozen=True)
class Grant:
    tag: str
    routes: tuple[str, ...]
    failures: tuple[str, ...]
    legacy_receipt: bool = False
    room_id: str = ""


def _owner_tag(service, owner, key, room_id, job, *, legacy=False):
    # The creation room is independent of automatic destinations and origin
    # metadata. Keep the original signed material for all non-room tasks.
    material = [key, _OWNER_SCOPE]
    if room_id:
        material.append(room_id)
    return _tag(service, owner, material, job, legacy=legacy)


def _matches(proof, sign, *args):
    job = args[-1]
    if hmac.compare_digest(proof, sign(*args)):
        return True
    return job.get(_DEFAULTED) is None and hmac.compare_digest(proof, sign(*args, legacy=True))


def _owner_record(key, tag, room_id):
    if key == _AUTH:
        return {"room_id": room_id, "tag": tag} if room_id else tag
    record = {"scope": "owner", "tag": tag}
    if room_id:
        record["room_id"] = room_id
    return record


def _definition_grant(service, job, owner):
    """Return only authenticated authority. No prompt or user text selects its scope."""
    from ..compat.native import _normalize_deliver_value

    if (not _store_is_primary(service) or job.get("profile") not in (None, "", "default")
            or (_AUTH in job) == (_TOOLS in job)):
        return None
    routes = targets(_normalize_deliver_value(job.get("deliver")))
    failures = targets(_normalize_deliver_value(job.get("failure_deliver")))
    key = _AUTH if routes or failures else _TOOLS
    if key not in job or (key == _TOOLS and job.get("no_agent")):
        return None
    record = job[key]
    tag = record.get("tag") if type(record) is dict else record
    room_id = record.get("room_id", "") if type(record) is dict else ""
    if (not isinstance(tag, str) or not _TAG.fullmatch(tag)
            or not isinstance(room_id, str) or (room_id and not _ROOM.fullmatch(room_id))):
        return None
    if (record == _owner_record(key, tag, room_id)
            and _matches(tag, _owner_tag, service, owner, key, room_id, job)):
        return Grant(tag, routes, failures, room_id=room_id)
    if key == _AUTH and isinstance(record, str) and len(routes) == 1:
        # Previous native grants authenticated the same owner (default GUI,
        # dashboard or verified admin DM), but signed a single automatic route.
        # Verify that exact material. It does not constrain independent tools.
        actual = owner if routes[0] == "owner" else routes[0]
        if _matches(tag, _tag, service, owner, actual, job):
            return Grant(tag, routes, failures, legacy_receipt=True)
    if (key == _TOOLS and type(record) is dict and record.keys() == {"targets", "tag"}
            and type(record["targets"]) is list and len(record["targets"]) == 1
            and valid_target(record["targets"][0])):
        # Only verified GUI/dashboard owners could issue v0.11 tool grants.
        # Verify the original signature before recognizing that provenance.
        if _matches(tag, _tag, service, owner, [_TOOLS, record["targets"]], job):
            return Grant(tag, (), ())
    return None


def _action_definition(job, *, legacy=False):
    """Fields that affect what an already claimed occurrence may do."""
    from ..compat.native import _normalize_job_record
    normalized = _normalize_job_record(job)
    fields = (_fields(normalized, legacy) - _CLOCK) | {"id", "created_at", "interpreter"}
    return {key: normalized.get(key) for key in fields}


def _manual_tag(service, owner, verified, job, *, legacy=False):
    stamp, prompt = job.get("manual_run_at"), job.get("manual_run_prompt")
    if not (isinstance(stamp, str) and stamp and isinstance(prompt, str) and prompt):
        raise ValueError("缺少本次运行的时间或临时要求。")
    material = ["routine-manual-v1", service.phone.binding, owner, verified.room_id,
                _action_definition(job, legacy=legacy), stamp, prompt]
    return dispatch.authorization_tag(service, _json(material))


def manual_signer(job, prompt=None):
    """Carry an authenticated manual claim across Hermes' asynchronous tool dispatch.

    Only the private claimed copy receives the transition proof. It is consumed before
    starting a worker. Neither the saved job nor the model receives it.
    """
    from ..compat.native import bound_session_env, fork_origin, get_job, in_delegated_child
    from . import proactive
    from .service import Service

    proof = job.pop("_wn_claim", None)
    try:
        if prompt and proof:
            if in_delegated_child(include_subprocesses=True) or fork_origin() or bound_session_env("HERMES_CRON_SESSION"):
                raise AccessError(_DENIED)
            service = Service()
        else:
            service, actor = proactive._context()
            if actor.source not in _SOURCES:
                raise AccessError(_DENIED)
            actor.guard(service)
        owner = dispatch.owner_id(service)
        verified = grant(service, job)
        fire_claim = job.get("fire_claim") or {}
        claim, stamp = fire_claim.get("by"), fire_claim.get("at")
        if not verified or not claim or not stamp:
            raise AccessError(_DENIED)
        tag = dispatch.authorization_tag(service, _json(["manual-claim-v1", verified.tag, claim]))
        if not prompt:
            job["_wn_claim"] = tag
            return
        current = get_job(job["id"])
        if (not current or claim != (current.get("fire_claim") or {}).get("by")
                or not still_authorized(service, job, verified, current)
                or (proof and not hmac.compare_digest(proof, tag))):
            raise AccessError(_DENIED)
        job.update(manual_run_at=stamp, manual_run_prompt=prompt)
        job[_MANUAL] = _manual_tag(service, owner, verified, job)
    except (AccessError, proactive.Invalid, PhoneError, OSError, TypeError, ValueError):
        if prompt:
            raise ValueError("未核实此次临时要求的发起人或手动执行记录。") from None


@contextmanager
def isolate_execution(job):
    """A scheduled occurrence has its own identity even when called from a live turn."""
    from ..compat.native import bound_session_env, fork_origin, in_delegated_child
    from ..compat.native import mask_session_context
    from . import favorites, owner_room

    if "_unstarted_undo" in job and (
            in_delegated_child(include_subprocesses=True) or fork_origin()
            or bound_session_env("HERMES_CRON_SESSION")):
        raise ValueError("独立子智能体或定时任务不能手动触发已有的管理员微信任务。")
    # The native async Cron tool copies the complete parent context. Clear
    # inherited chat tickets for both direct delivery and the Cron tool path.
    with mask_session_context():
        room = owner_room.current.set(None)
        dm = favorites._SCOPE.set(None)
        try:
            yield
        finally:
            favorites._SCOPE.reset(dm)
            owner_room.current.reset(room)


def _verify(service, job, owner):
    verified = _definition_grant(service, job, owner)
    if verified and job.get("manual_run_prompt"):
        proof = job.get(_MANUAL)
        if not (isinstance(proof, str) and _TAG.fullmatch(proof)
                and _matches(proof, _manual_tag, service, owner, verified, job)):
            return None
    return verified


def still_authorized(service, snapshot, verified, current):
    """Validate both complete signatures before comparing the work, including the original room.

    The scheduler removes single-run instructions after the run. The signed snapshot still
    authenticates those exact instructions while its queued report is being delivered.
    """
    present = grant(service, current)
    return bool(present and present.room_id == verified.room_id and (
        present == verified or _action_definition(snapshot) == _action_definition(current))
        and grant(service, snapshot) == verified)


def grant(service, job):
    try:
        return _verify(service, job, dispatch.owner_id(service))
    except (AccessError, AttributeError, KeyError, TypeError, ValueError):
        return None


def owner_authorized(service, job):
    return grant(service, job) is not None


def authorized_targets(service, job):
    """Automatic report routes only. A tool-only job has no automatic recipients."""
    verified = grant(service, job)
    if not verified:
        return frozenset()
    owner = dispatch.owner_id(service)
    return frozenset(owner if ref == "owner" else ref for ref in verified.routes)


def _canonical(service, owner, delivery, slots, known_ids, room_id, verified_ids):
    """Resolve only explicit scheduler routes. Preserve other platforms and ordering."""
    from . import proactive
    lanes = delivery.split(",")
    seen = set()
    for index, ref in slots:
        if ref == "owner":
            actual = owner
        elif ref in ("current_room", "本群", room_id):
            if not room_id:
                raise ValueError("当前任务没有已核实的微信来源群。")
            actual = room_id
        elif ref in known_ids:
            # A previous save or create_direct already selected an ID. Never
            # redirect a stale ID to a different person's matching nickname.
            actual = ref
            if ref not in verified_ids and not _address_is_current(service, actual, owner):
                raise ValueError("已选的微信收件人不在当前通讯录中。")
        else:
            actual = proactive.resolve(service, owner, ref)["id"]
        if not valid_target(actual):
            raise ValueError("微信收件人 ID 无效。")
        if actual not in verified_ids:
            dispatch.require_target(owner, actual, service=service)
        if actual in seen:
            lanes[index] = ""
        else:
            seen.add(actual)
            lanes[index] = ("wechat_native" if ref == "owner" and ":" not in lanes[index]
                            else "wechat_native:" + ("owner" if ref == "owner" else actual))
    return ",".join(lane for lane in lanes if lane.strip()), seen


def _expand_all(delivery):
    if any(target.strip().casefold() == "all" for target in delivery.split(",")):
        return delivery + ",wechat_native:owner"
    return delivery


def _explicit_room(job, updated_fields):
    from ..compat.native import _normalize_deliver_value
    for key in {"deliver", "failure_deliver"}.intersection(updated_fields or ()):
        value = _normalize_deliver_value(job.get(key))
        if (any(slot.strip() == "origin" for slot in value.split(","))
                or any(ref in ("current_room", "本群") for _, ref in requested_targets(value))):
            return True
    return False


def bind(job, *, dashboard=False, request=None, updated_fields=None):
    """Authenticate the creator before granting tools. Called outside the store lock."""
    from ..compat.native import _normalize_deliver_value
    from . import proactive
    from .service import Service

    delivery = _normalize_deliver_value(job.get("deliver"))
    other = _normalize_deliver_value(job.get("failure_deliver")) if job.get("failure_deliver") else ""
    slots, fail_slots = requested_targets(delivery), requested_targets(other)
    origin = job.get("origin")
    has_origin = any(part.strip() == "origin" for part in (delivery + "," + other).split(","))
    native_origin = has_origin and isinstance(origin, dict) and origin.get("platform") == "wechat_native"
    required = bool(native_origin or slots or fail_slots or _AUTH in job or _TOOLS in job or request is not None)
    actor = None
    room_id = ""
    try:
        if request is not None:
            service, actor = request
        elif dashboard:
            service = Service()
        else:
            service, actor = proactive._context()
        if actor is not None:
            if actor.source not in _SOURCES:
                raise AccessError(_DENIED)
            actor.guard(service)
            if actor.source == "owner_room" or (actor.source == "webui" and getattr(actor, "room_id", "")):
                room_id = getattr(actor, "room_id", "")
                if not isinstance(room_id, str) or not _ROOM.fullmatch(room_id):
                    raise AccessError(_DENIED)
        elif not dashboard:
            raise AccessError(_DENIED)
        owner = dispatch.owner_id(service)
        if not _store_is_primary(service) or job.get("profile") not in (None, "", "default"):
            raise AccessError(_DENIED)
    except (AccessError, proactive.Invalid, OSError, PhoneError) as exc:
        if required:
            if isinstance(exc, AccessError) and str(exc):
                raise ValueError(str(exc)) from None
            raise ValueError(_DENIED) from None
        # Local jobs from unrelated profiles and unauthenticated turns can continue
        # without ever inheriting the primary user's WeChat credentials.
        return

    # Stage changes so an unavailable optional integration cannot leave a
    # partially-added recipient on a local or other-channel job.
    saved, job = job, job.copy()
    try:
        known_ids = set()
        verified_routes, verified_failures = set(), set()
        verified = None
        if request is None and (_AUTH in job or _TOOLS in job):
            # Changing the clock from another chat must not silently retarget
            # current_room. Only a verified prior job proves its original room.
            from ..compat.native import get_job
            previous = get_job(job["id"])
            if previous and (verified := grant(service, previous)):
                known_ids.update(verified.routes + verified.failures)
                verified_routes.update(verified.routes)
                verified_failures.update(verified.failures)
                if not (room_id and _explicit_room(job, updated_fields)):
                    room_id = verified.room_id
        if job.get("manual_run_prompt") and "manual_run_prompt" in (updated_fields or ()):
            # A transient instruction never grants an unsigned task access, nor
            # does it change the signed definition used by future occurrences.
            if (not verified or "manual_run_at" not in updated_fields
                    or _definition_grant(service, job, owner) != verified):
                raise ValueError("无法核实手动运行的原任务或附加要求。")
            saved[_MANUAL] = _manual_tag(service, owner, verified, job)
            return
        # An explicit all is distinct from an implicit fallback for a missing
        # origin. Persist the owner's route only after verifying the creator.
        delivery, other = _expand_all(delivery), _expand_all(other)
        if room_id:
            # Native creates normally arrive with the default already expanded.
            # Updates and mixed route lists may still include literal origin.
            def from_room(value):
                return ",".join("wechat_native:current_room" if part.strip() == "origin" else part
                                for part in value.split(","))

            delivery = from_room(delivery if job.get("deliver") is not None else "origin")
            other = from_room(other)
        elif native_origin:
            raise ValueError("微信原会话不能作为未经核实的定时投递目标。")
        slots, fail_slots = requested_targets(delivery), requested_targets(other)
        if request is not None or dashboard:
            # Dashboard selections and pre-resolved tool calls carry IDs.
            # A chat-authored route can still be a directory search by name.
            known_ids.update(ref for _, ref in slots + fail_slots)
        if slots:
            job["deliver"], recipients = _canonical(service, owner, delivery, slots, known_ids, room_id, verified_routes)
            # A failure notification can contain internal details. Use the
            # scheduler's explicit override when supplied, never leak it to a
            # newly selected external chat by default.
            if not other and recipients != {owner}:
                job["failure_deliver"] = "local"
        if fail_slots:
            job["failure_deliver"], _ = _canonical(service, owner, other, fail_slots, known_ids, room_id, verified_failures)
        if actor is not None:
            actor.guard(service)
        if dispatch.owner_id(service) != owner or not _store_is_primary(service):
            raise AccessError(_DENIED)
        job.pop(_AUTH, None)
        job.pop(_TOOLS, None)
        key = _AUTH if slots or fail_slots else _TOOLS
        if key == _AUTH or not job.get("no_agent"):
            tag = _owner_tag(service, owner, key, room_id, job)
            job[key] = _owner_record(key, tag, room_id)
            if job.get("manual_run_prompt") and not grant(service, job):
                raise ValueError("本次手动运行的临时要求与已保存的任务不一致。")
        saved.pop(_AUTH, None)
        saved.pop(_TOOLS, None)
        saved.update(job)
    except PhoneError:
        raise ValueError("无法核实微信收件人，请确认手机通道在线后重试。") from None
    except proactive.Invalid as exc:
        raise ValueError(str(exc)) from None
    except AccessError as exc:
        if required:
            raise ValueError(str(exc) or _DENIED) from None


def _registration_pending(job_id):
    return ValueError(f"任务 {job_id} 已保存，但尚未核实调度器注册结果。请检查原任务，避免重复创建。")


def create_direct(service, actor, body, origin):
    """Create a native job with zero or more automatic targets, scoped to one action."""
    from ..compat.native import get_job, _scan_cron_prompt, create_job_with_scheduler_registration

    actor.guard(service)
    if actor.source not in _SOURCES or not origin or origin != actor.turn or not _store_is_primary(service):
        raise ValueError(_DENIED)
    ordered = list(dict.fromkeys(row["id"] for row in body["choices"]))
    if not all(valid_target(target) for target in ordered):
        raise ValueError("微信定时任务包含无效的目标 ID。")
    spec = body["spec"]
    if (not isinstance(spec, dict) or not {"prompt", "schedule"} <= spec.keys()
            or set(spec) - {"prompt", "schedule", "name"}
            or any(not isinstance(v, str) or not v.strip() or "\0" in v for v in spec.values())):
        raise ValueError("请提供有效的定时任务时间和任务内容。")
    if problem := _scan_cron_prompt(spec["prompt"]):
        raise ValueError("Hermes 定时任务安全检查未通过。" + problem)
    try:
        from ..compat.native import _wn_request_binding
    except (ImportError, AttributeError):
        raise ValueError("Hermes 尚未安装匹配版本的微信定时任务适配器。") from None
    digest = hashlib.sha256(_json([ordered, spec])).hexdigest()
    operation = body.get("request_id") or [origin, digest]
    proof = hashlib.sha256(_json(["routine-request-v2", actor.scope, operation])).hexdigest()
    path = service.root / "routine-requests.sqlite"
    os.close(_private(path))
    with closing(sqlite3.connect(path, timeout=5)) as db:
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise ValueError("无法打开定时任务去重记录。")
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS owner_requests (
                       proof TEXT PRIMARY KEY, digest TEXT NOT NULL, job_id TEXT,
                       registered INTEGER NOT NULL DEFAULT 0, grant_tag TEXT)""")
            if "grant_tag" not in {r[1] for r in db.execute("PRAGMA table_info(owner_requests)")}:
                db.execute("ALTER TABLE owner_requests ADD COLUMN grant_tag TEXT")
            claim = db.execute("INSERT OR IGNORE INTO owner_requests(proof,digest) VALUES (?,?)",
                               (proof, digest)).rowcount
        if not claim:
            row = db.execute("SELECT digest,job_id,registered,grant_tag FROM owner_requests WHERE proof=?",
                             (proof,)).fetchone()
            if (row and row[0] == digest and row[1] and (job := get_job(row[1]))
                    and (verified := grant(service, job))):
                if not row[3] or not hmac.compare_digest(row[3], verified.tag):
                    raise ValueError("原任务定义已变更或缺少创建时签名，未重复创建任务。")
                if not row[2]:
                    raise _registration_pending(row[1])
                return {field: job.get(field) for field in ("id", "name", "next_run_at")}
            raise ValueError("此请求已有记录，请先查看例行任务，避免重复创建。")

        job_id = created_grant = None

        def seal(job, *, dashboard=False):
            nonlocal job_id, created_grant
            if job_id is not None:
                raise ValueError("同一调度请求不能重复注册。")
            bind(job, request=(service, actor))
            created_grant = grant(service, job)
            if not created_grant:
                raise ValueError("未能核实微信任务的签名。")
            # Record the ID before the scheduler commits, even if its subsequent
            # registration fails. Never duplicate a saved job after a lost reply.
            with db:
                db.execute("UPDATE owner_requests SET job_id=?,grant_tag=? WHERE proof=?",
                           (job["id"], created_grant.tag, proof))
            job_id = job["id"]

        token = _wn_request_binding.set(seal)
        try:
            delivery = ",".join("wechat_native:" + target for target in ordered) or "local"
            job = create_job_with_scheduler_registration(**spec, deliver=delivery, wrap_response=False)
        except Exception:
            if job_id and get_job(job_id):
                raise _registration_pending(job_id) from None
            with db:
                db.execute("DELETE FROM owner_requests WHERE proof=?", (proof,))
            raise
        finally:
            _wn_request_binding.reset(token)
        if not created_grant or job_id != job.get("id") or grant(service, job) != created_grant:
            raise ValueError("未能核实微信任务的保存和签名状态。")
        with db:
            db.execute("UPDATE owner_requests SET registered=1 WHERE proof=?", (proof,))
        return {field: job.get(field) for field in ("id", "name", "next_run_at")}


def deliver(adapter, job, target, text, media_files, *, for_failure=False, force_document=False):
    """Dispatch one native result. A tool call never consumes this route's receipt."""
    from ..compat.native import get_job, get_execution, cancel_requested

    owned = []
    try:
        service = adapter.service
        if service is None:
            return "offline"
        owner = dispatch.owner_id(service)
        ident, execution_id = job.get("id", ""), job.get("execution_id", "")
        verified = grant(service, job)
        if (not verified or not _JOB_ID.fullmatch(ident) or not _EXECUTION_ID.fullmatch(execution_id)
                or target.get("platform") != "wechat_native" or target.get("thread_id") is not None):
            return "denied"
        candidate = target.get("chat_id")
        lane = verified.failures if for_failure else verified.routes
        if for_failure and not job.get("failure_deliver"):
            lane = verified.routes
        if candidate not in lane:
            return "denied"
        actual = owner if candidate == "owner" else candidate
        dispatch.require_target(owner, actual, service=service)

        def live():
            if (adapter.service is not service or adapter.halt is None or adapter.halt.is_set()
                    or cancel_requested(execution_id) or dispatch.owner_id(service) != owner):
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
            return still_authorized(service, job, verified, current)

        if not live():
            return "denied"
        # A signed source room need not appear among saved contacts. The phone
        # checks the exact room ID at send time and returns the final receipt.
        if actual != verified.room_id and not _address_is_current(service, actual, owner):
            return "target_missing"
        paths = []
        for filename, is_voice in media_files:
            if is_voice or force_document:
                item = service.spool.snapshot(Path(filename), service.profiles.path("default"), True, document=True)
                owned.append(Path(item["path"]))
                paths.append(item)
            else:
                paths.append(filename)
        proof = dispatch.authorization_tag(service, _json(["routine-occurrence-v1", verified.tag, execution_id, actual]))
        kind = "failure" if for_failure else "report"
        # Old native grants are single-route. Preserve the key of any receipt
        # already recorded before an upgrade, including an in-flight response.
        operation = (f"{ident}:{execution_id}" if verified.legacy_receipt
                     else f"routine-result-v2:{ident}:{execution_id}:{kind}:{actual}")
        result = dispatch.deliver(service, source="cron", target=actual, operation=operation,
                                  text=text, media=paths, confirmation=proof, live=live, timeout=160)
        code = result.get("code")
        if ((result["state"] == "failed" and code in dispatch._REASONS)
                or (result["state"] == "denied" and code in TARGET_POLICY_CODES)):
            return code
        return result["state"]
    except PhoneError as exc:
        return exc.code if exc.code in dispatch._REASONS else "offline"
    except (Unsendable, FileNotFoundError, PermissionError):
        return "invalid_media"
    except TargetPolicyError as exc:
        return exc.code
    except AccessError:
        return "denied"
    except (OSError, KeyError, TypeError, AttributeError, ValueError, sqlite3.Error):
        return "failed"
    finally:
        for path in owned:
            with suppress(Exception):
                service.spool.discard(path)
