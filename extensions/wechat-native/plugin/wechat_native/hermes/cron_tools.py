"""WeChat tool authority for a running Hermes Cron occurrence, independent of viewer turns."""
from __future__ import annotations

import sqlite3

from ..compat import native
from ..core.access import AccessError
from . import dispatch, favorites, owner_room, routines
from .phone import PhoneError

_DENIED = "无法核实本次定时执行的身份，或任务已撤销、停止或变更。"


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
            or native.is_delegated_child_context() or native.in_delegated_child(include_subprocesses=True)
            or native.fork_origin() or native.bound_session_env("HERMES_SESSION_PROFILE") not in ("", "default")
            or favorites._SCOPE.get() or owner_room.current.get()
            or native.bound_session_env("HERMES_SESSION_PLATFORM") == "wechat_native"):
        return False
    # Direct scheduler runs have no session. A gateway-bound run must agree
    # with the scheduler's private execution context, not a supplied session ID.
    session = native.current_execution()
    return session is None or (len(session) == 4 and session[2:] == (execution.job_id, execution.execution_id)
                               and session[0].profile_id == str(native.get_hermes_home()))


def context():
    """Shared credential for the current occurrence, including in-process MCP calls."""
    from . import proactive
    from .service import Service

    execution = native.current_cron_execution()
    if not _bound(execution):
        raise AccessError(_DENIED)
    jid, eid = execution.job_id, execution.execution_id
    snapshot = native._current_cron_execution_job()
    if not snapshot or snapshot.get("id") != jid:
        raise AccessError(_DENIED)
    service = Service()
    owner = dispatch.owner_id(service)
    verified = routines.grant(service, snapshot)
    if not verified:
        raise AccessError(_DENIED)

    def live():
        if (native.current_cron_execution() != execution or not _bound(execution)
                or native.cancel_requested(eid) or dispatch.owner_id(service) != owner):
            return False
        job, row = native.get_job(jid), native.get_execution(eid)
        return bool(row and row.get("status") == "running" and row.get("job_id") == jid
                    and job and job.get("id") == jid and not job.get("paused_at")
                    and job.get("enabled", True) and job.get("state") != "paused"
                    and routines.still_authorized(service, snapshot, verified, job))

    if not live():
        raise AccessError(_DENIED)
    actor = proactive.Actor("cron", owner, jid, eid, service.phone.binding.copy(), live,
                            room_id=verified.room_id)
    return service, actor


def _invoke(args):
    from . import proactive
    try:
        service, actor = context()
        if not isinstance(args, dict) or args.get("action") not in ("send", "search", "members"):
            return {"error": "本次运行不能递归创建微信定时任务。"}
        return proactive._run(service, actor, args)
    except AccessError as exc:
        return {"error": str(exc) or _DENIED}
    except proactive.Invalid as exc:
        return {"error": str(exc)}
    except PhoneError:
        return {"error": "无法连接手机或核实微信收件人。"}
    except (sqlite3.Error, OSError):
        return {"error": "读取定时任务记录、手机配对状态或附件失败。"}
    except (AttributeError, KeyError, RuntimeError, TypeError, ValueError):
        return {"error": "定时任务或发送参数无效，无法完成微信调用。"}


def report_send(result):
    if result.get("state") != "sent":
        # Fixed categories only. Tool errors can include file names or user text.
        execution = native.current_cron_execution()
        if execution and _bound(execution):
            reason = {
                "partial": "部分目标未送达", "unknown": "未能确认手机回执，请勿重复发送",
                "denied": "微信拒绝投递", "choose": "未能确定收件人",
                "conflict": "收件人发生变化", "failed": "发送失败",
            }.get(result.get("state"), "任务授权或发送参数校验失败")
            native.report_cron_failure(execution.execution_id, reason)


def run(args):
    result = _invoke(args)
    if isinstance(args, dict) and args.get("action") == "send":
        report_send(result)
    return result
