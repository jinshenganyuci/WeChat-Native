"""Authorize a live, authenticated owner turn on the Hermes gateway."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import logging
import os
from pathlib import Path


logger = logging.getLogger("wechat_native.webctx")
_history_source = ContextVar("wechat_native_authenticated_history_source", default=None)


def _submitted_owner(row, session_id, admission_id, submission_id, generation, owner, same_owner,
                     *, operator_profile=None):
    """Verify admission provenance without reading the conversation or its attachments."""
    if (row is None or row.status != "started" or row.generation != generation
            or row.target_session_id != session_id or row.admission_id != admission_id
            or row.request_id != submission_id or not row.principal_id
            or not same_owner(row.principal_id, owner)):
        return None
    payload = row.payload
    # The gateway binds viewer_turn for interactive submissions. The stored
    # admission must itself be the owner's input, even when a queue combines
    # a viewer prompt with an automation completion. A client label, reply
    # format or UI feature flag is never a credential.
    if (not isinstance(payload, dict) or submission_id.startswith("hosted:")
            or payload.get("finite") or payload.get("unattended") or payload.get("hermes_launched")
            or any(k in payload for k in ("local_automation_v1", "kanban_card_v1",
                                          "api_turn_v1", "native_text_v1"))):
        return None
    if operator_profile is None:
        if "local_operator_v1" in payload:
            return None
    elif payload.get("local_operator_v1") != {"principal_id": row.principal_id, "profile_id": operator_profile,
                                              "session_id": session_id}:
        return None
    flags = payload.get("cli_turn_v1", {})
    if not isinstance(flags, dict) or "turn_author" in flags:
        return None
    if (payload.get("display_v1") or {}).get("kind") == "hidden" and not flags.get("goal_resume"):
        return None
    return True


def _stamp(authority, live, session_id, admission_id):
    with live.event_stream.lock:
        claim = live.event_stream.execution or {}
        generation = claim.get("execution_generation")
        if (generation is None or claim.get("admission_id") != admission_id
                or claim.get("authority_epoch") != authority.epoch
                or authority.sessions.get(session_id) is not live
                or authority.executing.get(session_id) != generation
                or authority.delivered_stops.get(session_id) == generation
                or authority.pending_stops.get(session_id) == generation):
            return None
        return generation


def _wechat_origin(source, service):
    """Resolve the source room using the current pairing's committed owner grant."""
    from ..core.addressing import _ROOM_ID

    if getattr(source, "profile", None) not in (None, "", "default"):
        return None
    if service is None:
        from .service import Service
        service = Service()
    # A formerly private owner session cannot recover its native privileges
    # after the room has switched to a dedicated public profile.
    identity = (service.access.room_session_identity("default", source.user_id, source.chat_id)
                if source.chat_type == "group" else service.access.room_session_identity("default"))
    if not identity or (source.user_id, source.thread_id) != identity:
        return None
    if source.chat_type == "dm" and source.chat_id == source.user_id:
        return ""
    if source.chat_type == "group" and _ROOM_ID.fullmatch(source.chat_id):
        return source.chat_id
    return None


def _wechat_history(source, live, env, session_id, service):
    platform = env("HERMES_SESSION_PLATFORM")
    if platform == "local":
        if (getattr(source, "detached_route", None) != live.route
                or env("HERMES_SESSION_CHAT_TYPE") != "dm" or env("HERMES_SESSION_CHAT_ID") != session_id):
            return None
    elif (platform != "wechat_native" or getattr(source, "detached_route", None)
          or env("HERMES_SESSION_CHAT_TYPE") != source.chat_type or env("HERMES_SESSION_CHAT_ID") != source.chat_id):
        return None
    if env("HERMES_SESSION_ACTOR_ID") != source.user_id:
        return None
    return _wechat_origin(source, service)


def _owner_execution():
    from ..compat.native import (
        _gateway_runner_ref, active_authority, admission_author, current_execution,
        executing_admission, fork_origin, get_hermes_home, get_process_hermes_home,
        host_owner_subject, in_delegated_child, viewer_turn,
    )

    live = viewer_turn.get()
    if (live is None or executing_admission.get() is not True or admission_author.get() is not None
            or in_delegated_child(include_subprocesses=True) or fork_origin() or current_execution()):
        return None
    home = get_hermes_home()
    if home != get_process_hermes_home() or home != Path(os.environ["WN_OWNER_HOME"]):
        return None
    owner = host_owner_subject()
    runner = _gateway_runner_ref()
    authority = active_authority(runner) if runner is not None else None
    if not owner or authority is None or authority.profile_id != str(home):
        return None
    return authority, live, owner


def _admission(authority, live, event, owner, *, session_id=None):
    from ..compat.native import admission_submission, same_owner

    admission_id = event.message_id
    submission_id = admission_submission(event).get("submission_id")
    if not isinstance(admission_id, str) or not admission_id or not isinstance(submission_id, str) or not submission_id:
        return None
    historical = session_id is None
    if historical:
        # The WX conversation ID is independent of Hermes' persistent session ID.
        with live.event_stream.lock:
            claim = live.event_stream.execution or {}
            if claim.get("admission_id") != admission_id or claim.get("authority_epoch") != authority.epoch:
                return None
        row = authority.persistence.admissions.get(admission_id=admission_id)
        session_id = getattr(row, "target_session_id", None)
    if not session_id:
        return None
    generation = _stamp(authority, live, session_id, admission_id)
    if generation is None:
        return None
    if not historical:
        row = authority.persistence.admissions.get(admission_id=admission_id)
    if not _submitted_owner(row, session_id, admission_id, submission_id, generation, owner, same_owner,
                            operator_profile=authority.profile_id if historical else None):
        return None
    return session_id, admission_id, generation


def _history_ingress(service, event):
    execution = _owner_execution()
    if not execution:
        return None
    authority, live, owner = execution
    source = event.source
    if (event.internal or source is None or source is not live.source or source.platform.value != "wechat_native"
            or getattr(source, "detached_route", None)):
        return None
    proof = _admission(authority, live, event, owner)
    if proof is None or _wechat_origin(source, service) is None:
        return None
    session_id, admission_id, generation = proof
    if _stamp(authority, live, session_id, admission_id) != generation:
        return None
    return live


@contextmanager
def claim_history(service, event):
    """Fresh owner proof for a viewer admission on a restored WeChat route."""
    live = None
    try:
        live = _history_ingress(service, event)
    except Exception as exc:
        logger.warning("Hermes history input context unavailable (%s)", type(exc).__name__)
    if live is None or event.source.role_authorized:
        yield
        return
    from ..compat.native import replace_source

    # The shared LiveSession source is used by native/background work too.
    # Grant a role only to this specific, verified viewer event.
    original = event.source
    source = replace_source(original, role_authorized=True)
    event.source = source
    marker = _history_source.set((live, event, original, source))
    try:
        yield
    finally:
        _history_source.reset(marker)
        event.source = original


def _current(service=None, *, for_source=None):
    from ..compat.native import (
        _SESSION_TURN_EVENT, active_policy, bound_session_env, bound_session_key, bound_turn_origin, same_owner,
    )
    env = bound_session_env
    platform = env("HERMES_SESSION_PLATFORM")
    if (platform not in {"local", "wechat_native"}
            or env("HERMES_SESSION_PROFILE") not in {"", "default"} or env("HERMES_CRON_SESSION")):
        return None

    execution = _owner_execution()
    if not execution:
        return None
    authority, live, owner = execution
    policy = active_policy()
    actor = env("HERMES_SESSION_ACTOR_ID")
    if not actor or not live.route or live.route != bound_session_key():
        return None
    event = _SESSION_TURN_EVENT.get()
    source = getattr(event, "source", None)
    history = _history_source.get()
    copied = (history is not None and history[0] is live and history[1] is event
              and history[2] is live.source and history[3] is source)
    if (event is None or source is None or event.internal or bound_turn_origin()
            or (source is not live.source and not copied)
            or (for_source is not None and source is not for_source)):
        return None
    historical = source.platform.value == "wechat_native"
    if historical:
        # Native chat sources have no LOCAL policy. For a detached chat, only
        # the session environment is rewritten to LOCAL by the gateway.
        if policy is not None:
            return None
    elif (platform != "local" or env("HERMES_SESSION_CHAT_TYPE") != "dm"
          or not policy or policy.source not in {"gui", "tui", "cli"} or not same_owner(actor, owner)
          or source.platform.value != "local" or source.chat_type != "dm"
          or source.chat_id != env("HERMES_SESSION_CHAT_ID") or not source.user_id
          or not same_owner(source.user_id, owner)):
        return None
    proof = _admission(authority, live, event, owner, session_id=None if historical else source.chat_id)
    if not proof:
        return None
    session_id, admission_id, generation = proof
    room = _wechat_history(source, live, env, session_id, service) if historical else None
    if (_stamp(authority, live, session_id, admission_id) != generation
            or env("HERMES_SESSION_ACTOR_ID") != actor or (historical and room is None)):
        return None
    return (session_id, admission_id, room) if historical else (session_id, admission_id)


def current(service=None, *, for_source=None) -> tuple[str, str] | tuple[str, str, str] | None:
    """Return the authenticated session and durable admission ID, or deny."""
    try:
        return _current(service, for_source=for_source)
    except Exception as exc:
        logger.warning("Hermes owner context unavailable (%s)", type(exc).__name__)
        return None
