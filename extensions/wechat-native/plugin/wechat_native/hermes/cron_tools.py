"""WeChat tool authority for a running Hermes Cron occurrence, independent of viewer turns."""
from __future__ import annotations

import sqlite3

from ..compat import native
from ..core.access import AccessError
from ..core.pump import _digest
from ..core.receipts import _journal, _row
from . import dispatch, favorites, routines
from .phone import PhoneError

_DENIED = "本次执行没有该微信收件人的定时投递授权。"


def in_execution():
    # These hints select the stricter path. Neither is itself a credential.
    if native.bound_session_env("HERMES_CRON_SESSION") or native.current_execution():
        return True
    # A sessionless scheduler can carry just the execution context. Ordinary
    # viewer turns and WeChat replies must not depend on loading the scheduler.
    return not native.bound_session_env("HERMES_SESSION_PLATFORM") and bool(native.current_cron_execution())


def _bound(execution):
    if (not execution or execution.profile != "default"
            or not routines._JOB_ID.fullmatch(execution.job_id)
            or not routines._EXECUTION_ID.fullmatch(execution.execution_id)
            or native.in_delegated_child(include_subprocesses=True) or native.fork_origin()
            or favorites._SCOPE.get() or native.bound_session_env("HERMES_SESSION_PLATFORM") == "wechat_native"):
        return False
    # Direct scheduler runs have no session. A gateway-bound run must agree
    # with the scheduler's private execution context, not a supplied session ID.
    session = native.current_execution()
    return session is None or (len(session) == 4 and session[2:] == (execution.job_id, execution.execution_id)
                               and session[0].profile_id == str(native.get_hermes_home()))


def _grant(job):
    return job.get(routines._AUTH) or job.get(routines._TOOLS, {}).get("tag")


def _send(args):
    from . import proactive
    from .service import Service

    execution = native.current_cron_execution()
    if not _bound(execution):
        raise AccessError(_DENIED)
    jid, eid = execution.job_id, execution.execution_id
    snapshot = native._current_cron_execution_job()
    if not snapshot or snapshot.get("id") != jid or snapshot.get("manual_run_prompt"):
        raise AccessError(_DENIED)
    service = Service()
    owner = dispatch.owner_id(service)
    targets = routines.authorized_targets(service, snapshot)
    if len(targets) != 1:
        raise AccessError(_DENIED)
    actual, = targets
    lock = _grant(snapshot)

    def live():
        if (native.current_cron_execution() != execution or not _bound(execution)
                or native.cancel_requested(eid) or dispatch.owner_id(service) != owner):
            return False
        job, row = native.get_job(jid), native.get_execution(eid)
        return bool(row and row.get("status") == "running" and row.get("job_id") == jid
                    and job and job.get("id") == jid and not job.get("paused_at")
                    and job.get("enabled", True) and job.get("state") != "paused"
                    and lock == _grant(job) and routines.authorized_targets(service, job) == targets)

    if not live() or not isinstance(args, dict) or args.get("action") not in ("send", "search"):
        raise AccessError(_DENIED)
    query = proactive._value(args.get("target"), 128)
    if ((query != actual and routines._resolve(service, query, owner) != actual)
            or not routines._address_is_current(service, actual, owner) or not live()):
        raise AccessError(_DENIED)
    address = {"id": actual, "type": "room" if actual.endswith("@chatroom") else "contact"}
    if args["action"] == "search":
        return {"state": "found", "items": [address]}
    if "member" in args:
        return {"error": "手机的定时通道不支持原生群 @，未发送。"}
    if str(args.get("text", "")).strip().upper() == "[SILENT]":
        return {"state": "silent"}
    body = proactive._payload(service, args, [address])
    try:
        proof = dispatch.authorization_tag(service, routines._json(["routine-occurrence-v1", lock, eid, actual]))
        return dispatch.deliver(service, source="cron", target=actual, operation=f"{jid}:{eid}",
                                text=body["text"], media=body["media"], confirmation=proof,
                                cron_tool=True, live=live, timeout=160)
    finally:
        proactive.pending.discard(service, body)


def run(args):
    try:
        return _send(args)
    except PhoneError:
        return {"error": "无法核实手机状态或微信收件人。"}
    except (AccessError, AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        return {"error": _DENIED}


def delivery_state(service, job, target):
    """Suppress the native summary only if a tool claimed this exact occurrence.

    Read the original multipart receipts, including later reconciliation. Never
    substitute a generated summary for a part whose receipt is still unknown.
    """
    try:
        if not (service.root / "dispatch.sqlite").is_file():
            return None
        owner = dispatch.owner_id(service)
        operation = f"{job['id']}:{job['execution_id']}"

        def key(index):
            return _digest("wn-delivery-v1", service.phone.binding, "cron", owner, operation, index)

        with _journal(service.root) as db:
            plan = db.execute("SELECT parts FROM wn_cron_tools WHERE idem=?",
                              (_digest(key(0), target),)).fetchone()
            if not plan:
                return None
            if not 1 <= plan["parts"] <= 100:
                return "unknown"
            states = {r["state"] if (r := _row(db, key(i))) else "unknown" for i in range(plan["parts"])}
            if states == {"sent"}:
                return "sent"
            return "unknown" if states & {"unknown", "ready"} else "failed"
    except (sqlite3.Error, AccessError, OSError):
        return "unknown"
