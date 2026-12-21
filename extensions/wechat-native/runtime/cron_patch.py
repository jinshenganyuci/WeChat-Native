#!/usr/bin/env python3
"""Stage digest-pinned Hermes runtime overlays without editing the input tree."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sys
import tempfile


# Resolve the already registered adapter in the active profile. A route's
# platform prefix identifies a request, not an authorization.
_BIND = '''_wn_dashboard = ContextVar("wn_dashboard", default=False)


def _wn_default_deliver(deliver):
    if deliver in (None, "origin"):
        # Only the verified owner turn can seal this implicit private destination.
        from gateway.session_context import bound_session_env
        if (bound_session_env("HERMES_SESSION_PLATFORM") == "wechat_native"
                and bound_session_env("HERMES_SESSION_CHAT_TYPE") == "dm"):
            return "wechat_native"
    return deliver


def _wn_delivery_requested(job):
    from cron.scheduler_delivery import _normalize_deliver_value
    lanes = [token.strip().casefold() for key in ("deliver", "failure_deliver")
             for token in _normalize_deliver_value(job.get(key)).split(",")]
    origin = job.get("origin")
    return (any(lane.partition(":")[0] == "wechat_native" for lane in lanes)
            or ("origin" in lanes and isinstance(origin, dict)
                and origin.get("platform") == "wechat_native"))


def _bind_wn_routine(job):
    if not _wn_delivery_requested(job):
        return
    if getattr(_jobs_lock_state, "depth", 0):
        raise ValueError("WeChat Native recipient verification requires an unlocked cron store")
    from cron.scheduler_delivery import _registry_entry
    entry = _registry_entry("wechat_native")
    binder = getattr(getattr(entry, "adapter_factory", None), "bind_native_routine", None)
    if binder is None:
        raise ValueError("WeChat Native delivery requires a connected administrator profile")
    binder(job, dashboard=_wn_dashboard.get())


'''

_DEFAULT = '    deliver = _wn_default_deliver(deliver)\n'

_UPDATE_BEFORE = '''        _fill_missing_next_run(updated)
        _reject_terminal_activation(job, updated, job_id)
        jobs[i] = updated
        save_jobs(jobs)
        return _normalize_job_record(updated)

    return _with_job(job_id, apply)
'''

_UPDATE_AFTER = '''        _fill_missing_next_run(updated)
        _reject_terminal_activation(job, updated, job_id)
        # Runtime updates such as counters, receipts and pause/resume neither
        # approve a recipient nor change the original authorization.
        from cron.job_definition import JOB_DEFINITION_FIELDS
        if set(updates).intersection(JOB_DEFINITION_FIELDS | {"repeat", "interpreter", "created_at", "_wn_delivery"}):
            if _wn_delivery_requested(updated):
                return auth_pending, copy.deepcopy(job), copy.deepcopy(updated)
            updated.pop("_wn_delivery", None)
        jobs[i] = updated
        save_jobs(jobs)
        return _normalize_job_record(updated)

    auth_pending = object()
    result = _with_job(job_id, apply)
    if not (isinstance(result, tuple) and len(result) == 3 and result[0] is auth_pending):
        return result
    _, observed, authorized = result
    # No phone requests under the global jobs lock. Capture the native store's
    # exact observed version and fail if ANY concurrent writer changed it.
    _bind_wn_routine(authorized)

    def commit(jobs, i, job):
        if job != observed:
            raise ValueError("Cron job changed while verifying the WeChat Native recipient. Refresh and try again.")
        jobs[i] = authorized
        save_jobs(jobs)
        return _normalize_job_record(authorized)

    committed = _with_job(job_id, commit)
    if committed is None:
        raise ValueError("Cron job was removed while verifying the WeChat Native recipient. Refresh and try again.")
    return committed
'''

_WEB_CALL = '''    with _cron_store_scope(home) as cron_jobs:
        if func_name == "create_paused_draft":
            result = create_paused_draft(*args, **kwargs)
        elif func_name == "create_job":
            from cron.scheduler import create_job_with_scheduler_registration
            result = create_job_with_scheduler_registration(*args, **kwargs)
        else:
            result = getattr(cron_jobs, func_name)(*args, **kwargs)
        heartbeat_age = cron_jobs.get_ticker_heartbeat_age()
'''

_WEB = '''    # Authenticated WebUI requests can lock a destination only in the default
    # profile. Keep authorization request-local and reset it on errors too.
    with _cron_store_scope(home) as cron_jobs:
        marker = cron_jobs._wn_dashboard.set(profile_name == "default" and func_name in (
            "create_paused_draft", "create_job", "update_job"))
        try:
            if func_name == "create_paused_draft":
                result = create_paused_draft(*args, **kwargs)
            elif func_name == "create_job":
                from cron.scheduler import create_job_with_scheduler_registration
                result = create_job_with_scheduler_registration(*args, **kwargs)
            else:
                result = getattr(cron_jobs, func_name)(*args, **kwargs)
        finally:
            cron_jobs._wn_dashboard.reset(marker)
        heartbeat_age = cron_jobs.get_ticker_heartbeat_age()
'''

_DRAFT_BEFORE = '''    with _fire_job_lock("paused-drafts") as locked:
        if not locked:
            raise ValueError("Could not lock the routine store. Retry saving paused.")
        with _jobs_lock():
            for job in load_jobs():
                saved = job.get("paused_draft")
                if not isinstance(saved, dict) or saved.get("id") != draft_id:
                    continue
                if saved != receipt or job.get("enabled") or job.get("state") != "paused" or job.get("next_run_at"):
                    raise PausedDraftConflict("This routine was already saved. Open it in Routines to review or edit it.")
                return job
            try:
                _retired_draft(draft_id).lstat()
            except FileNotFoundError:
                return create_job(**fields, _paused_draft=receipt)
            raise PausedDraftConflict("This routine was deleted. Start a new draft to create another routine.")
'''

# Upstream Save Paused normally calls create_job under a global write lock.
# Keep replay and tombstones under the native fire fence. Only a new WeChat
# proposal needs two passes, comparing the native receipt again before saving.
_DRAFT_AFTER = '''    from cron.jobs import _wn_default_deliver, _wn_delivery_requested
    needs_preparation = _wn_delivery_requested({**fields, "deliver": _wn_default_deliver(fields.get("deliver"))})
    prepared = None
    while True:
        with _fire_job_lock("paused-drafts") as locked:
            if not locked:
                raise ValueError("Could not lock the routine store. Retry saving paused.")
            with _jobs_lock():
                jobs = load_jobs()
                for job in jobs:
                    saved = job.get("paused_draft")
                    if not isinstance(saved, dict) or saved.get("id") != draft_id:
                        continue
                    if saved != receipt or job.get("enabled") or job.get("state") != "paused" or job.get("next_run_at"):
                        raise PausedDraftConflict("This routine was already saved. Open it in Routines to review or edit it.")
                    return job
                try:
                    _retired_draft(draft_id).lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise PausedDraftConflict("This routine was deleted. Start a new draft to create another routine.")
                if not needs_preparation:
                    return create_job(**fields, _paused_draft=receipt)
                if prepared is not None:
                    save_jobs(jobs + [prepared])
                    return prepared
        prepared = create_job(**fields, _paused_draft=receipt, _wn_prepare_only=True)
'''

_IMPLICIT_HOMES = '''def _implicit_home_platforms(names):
    """WeChat Native accepts explicitly authorized jobs, never implicit fan-out."""
    return [name for name in names if name.casefold() != "wechat_native"]


'''

_LIVE = '''        if t.platform_name.lower() == "wechat_native":
            # Keep native credential redaction, media checks and worker handoff,
            # then make one bound call. Never fall back to a standalone send.
            callback = getattr(t.runtime_adapter, "deliver_native_routine", None)
            try:
                outcome = callback(job, target, cleaned_delivery_content, media_files,
                                   for_failure=for_failure, force_document=t.force_document
                                   ) if t.live_adapter_ready and callback else "offline"
            except Exception:
                outcome = "unknown"
            if outcome == "sent":
                reached += 1
            else:
                if outcome == "unknown":
                    unverified_targets.append("wechat_native")
                reason = outcome if outcome in ("offline", "denied", "failed", "conflict", "unknown") else "failed"
                delivery_errors.append("WeChat Native delivery " + reason)
            continue
'''


def _insert(anchor: str, content: str) -> tuple[str, str]:
    return anchor, content + anchor


_NEW_ROW = '''            self._persistence_for_key(session_key).sessions.create(
                NewSession(**spec, origin=None if origin_json is None else json.loads(origin_json)))
'''
_FILE_NEW_ROW = '''            store = self._persistence_for_key(session_key)
            # create() is an upsert. Only a genuinely new WeChat conversation
            # gets a default project, never a restored or manually moved row.
            file_session = None
            if spec.get("source") == "wechat_native" and spec.get("chat_type") in ("dm", "group"):
                try:
                    # The owner adapter also serves routed friends. Only use the
                    # loaded implementation, keeping the target store local.
                    from gateway.platform_registry import registered_trait
                    if store.sessions.get(spec["session_id"]) is None:
                        factory = registered_trait("wechat_native", "adapter_factory")
                        file_session = getattr(factory, "file_new_session", None)
                except Exception as exc:
                    logger.warning("WeChat project lookup failed (%s)", type(exc).__name__)
            store.sessions.create(
                NewSession(**spec, origin=None if origin_json is None else json.loads(origin_json)))
            if file_session is not None:
                try:
                    file_session(store, spec["session_id"])
                except Exception as exc:
                    logger.warning("WeChat project assignment failed (%s)", type(exc).__name__)
'''
_PROJECT_ROW = _insert(
    '        "source": s.source, "archived": bool(s.archived), "pinned": bool(s.pinned),',
    '        **({"chat_type": "group"} if s.source == "wechat_native" and s.chat_type == "group" else {}),\n',
)
_PROJECT_EDITS = {
    "gateway/session_recovery.py": (_NEW_ROW, _FILE_NEW_ROW),
    "tui_gateway/methods_projects.py": _PROJECT_ROW,
}


_CREATE = "    with _jobs_lock():\n        save_jobs(load_jobs() + [job])"
_JOBS_COMMON = (
    _insert("def create_job(\n", _BIND),
    _insert('    if deliver is None:\n        deliver = "origin" if origin else "local"', _DEFAULT),
    (_UPDATE_BEFORE, _UPDATE_AFTER),
)
_JOBS_LATEST = (
    ('    _paused_draft: Optional[dict[str, str]] = None,\n) -> dict[str, Any]:',
     '    _paused_draft: Optional[dict[str, str]] = None,\n'
     '    _wn_prepare_only: bool = False,\n) -> dict[str, Any]:'),
    _insert(_CREATE, "    _bind_wn_routine(job)\n    if _wn_prepare_only:\n        return job\n"),
)
_DELIVERY = (
    _insert("def _iter_home_target_platforms():", _IMPLICIT_HOMES),
    ("        deliverable = list(_iter_home_target_platforms())\n"
     "        unloaded = [n for n in _unloaded._unloaded_home_platforms() if n not in deliverable]",
     "        deliverable = _implicit_home_platforms(_iter_home_target_platforms())\n"
     "        unloaded = [n for n in _implicit_home_platforms(_unloaded._unloaded_home_platforms())\n"
     "                    if n not in deliverable]"),
    ("    return [p for p in _iter_home_target_platforms() if _get_home_target_chat_id(p)]",
     "    return [p for p in _implicit_home_platforms(_iter_home_target_platforms()) if _get_home_target_chat_id(p)]"),
    ("            _unloaded._note_unloaded_homes(_unloaded._unloaded_home_platforms(), skipped)",
     "            _unloaded._note_unloaded_homes(_implicit_home_platforms(_unloaded._unloaded_home_platforms()), skipped)"),
    _insert("        target_errors: list = []\n        delivered = t.live_adapter_ready", _LIVE),
)
_WEB_LEGACY_CALL = _WEB_CALL.replace(
    '        if func_name == "create_paused_draft":\n'
    '            result = create_paused_draft(*args, **kwargs)\n'
    '        elif func_name == "create_job":',
    '        if func_name == "create_job":',
)
_WEB_LEGACY = _WEB.replace(
    '            "create_paused_draft", "create_job", "update_job"))',
    '            "create_job", "update_job"))',
).replace(
    '            if func_name == "create_paused_draft":\n'
    '                result = create_paused_draft(*args, **kwargs)\n'
    '            elif func_name == "create_job":',
    '            if func_name == "create_job":',
)
_FILES = {
    "v1.0.4": {
        "cron/jobs.py": (
            "91e9fe440fedc101ac87f1f086ad10ea7e0d9cecf0b997373267d37be4f67c41",
            _JOBS_COMMON + (_insert(_CREATE, "    _bind_wn_routine(job)\n"),),
        ),
        "cron/job_definition.py": (
            "4734388d4b6898963a2a310a5a6019f1bd8e5bffd5c9327ed0816f353bfb2869", (),
        ),
        "cron/scheduler_delivery.py": (
            "68fab935a95239fa5fd0cc45864890157e76a961df9702b524e290c2b5ba5f04", _DELIVERY,
        ),
        "hermes_cli/web_server_cron.py": (
            "399864fb26943d8527b3e0a9ea8413f3e44d70db430fdc962b1ad84a91aec61f",
            ((_WEB_LEGACY_CALL, _WEB_LEGACY),),
        ),
        "gateway/session_recovery.py": (
            "42e2356a46f330e58915402dd934ad889e52411809b91e6083884f8091f88a4f",
            (_PROJECT_EDITS["gateway/session_recovery.py"],),
        ),
        "tui_gateway/methods_projects.py": (
            "f8d8bcb72154320927b825a11231b1a1618e1c1bdf1f93c8f109c55977f0ec08", (_PROJECT_ROW,),
        ),
    },
    "v1.0.8": {
        "cron/jobs.py": (
            "e091a310655fad002984b5c1801a1c0867f4ba9151e98f61822231e2f7c030a1",
            _JOBS_COMMON + _JOBS_LATEST,
        ),
        "cron/job_definition.py": (
            "2bf1769a798114905fb8e01a59b0c491738adce3127a545c86fc085a7fbfc11f", ((_DRAFT_BEFORE, _DRAFT_AFTER),),
        ),
        "cron/scheduler_delivery.py": (
            "6998285915dbd3675e06bceec6ad4cffc5c6028ef36faec1f77b234f4708a296", _DELIVERY,
        ),
        "hermes_cli/web_server_cron.py": (
            "53488fd7d6af66baa987f54e4d167ea8639f44447490618be61e369b4fe8608b", ((_WEB_CALL, _WEB),),
        ),
        "gateway/session_recovery.py": (
            "37d1dcdc2879d8c02035efd33df20a85fe5d514b4d36a5cea2ed8344071e13da",
            (_PROJECT_EDITS["gateway/session_recovery.py"],),
        ),
        "tui_gateway/methods_projects.py": (
            "6b4590cb9c09e478fb5faba77f193309a66e41862bf0f7e242cec833deace183", (_PROJECT_ROW,),
        ),
    },
}


def _read_source(source: Path, name: str) -> bytes:
    path = source / name
    if source == Path("/opt/wn-upstream") and name in _PROJECT_EDITS and not path.exists():
        # Older built-in images back up only the four cron files. Undo our
        # exact project edit, if present, before checking the pristine digest.
        data = (Path("/opt/hermes") / name).read_bytes()
        before, after = _PROJECT_EDITS[name]
        return data.replace(after.encode(), before.encode(), 1)
    return path.read_bytes()


def stage(source: Path, output: Path) -> None:
    source, output = source.resolve(strict=True), output.resolve()
    if source == output or source in output.parents:
        raise ValueError("A separate output directory is required")
    files = {name: _read_source(source, name) for name in next(iter(_FILES.values()))}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    matrix = next((entries for entries in _FILES.values()
                   if all(hashes[name] == digest for name, (digest, _) in entries.items())), None)
    if matrix is None:
        raise ValueError("Unsupported Hermes runtime files. Refusing mixed versions or changed source.")
    ready = {}
    for name, (_, changes) in matrix.items():
        target = output / name
        if target.resolve() != target or target.is_symlink():
            raise ValueError(f"Unrecognized output path: {name}")
        body = files[name].decode("utf-8")
        for anchor, replacement in changes:
            if body.count(anchor) != 1:
                raise ValueError(f"Ambiguous runtime anchor in {name}")
            body = body.replace(anchor, replacement, 1)
        compile(body, name, "exec")
        ready[target] = body
    for path, body in ready.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                tmp = Path(stream.name)
                stream.write(body.encode("utf-8"))
                os.fchmod(stream.fileno(), 0o644)
            os.replace(tmp, path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        print(path, hashlib.sha256(body.encode()).hexdigest())


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Usage: python3 -B cron_patch.py PRISTINE_HERMES_ROOT NEW_FRAMEWORK_OVERLAY")
    stage(Path(sys.argv[1]), Path(sys.argv[2]))
