"""Authorize proactive tools in a live Hermes Desktop or WebUI owner turn."""
from __future__ import annotations

import logging
import os
from pathlib import Path


logger = logging.getLogger("wechat_native.webctx")
_WEB_PAYLOAD_FIELDS = {"text", "attachments_v1", "surface_v1", "display_v1", "finite", "cli_turn_v1"}
_GUI_CLIENTS = (("hermes-webapp", "webapp"), ("hermes-desktop", "desktop"))


def _submitted_text(row, session_id, admission_id, submission_id, generation, owner, same_owner):
    """Use the committed submit text. Tool inputs, quotes and prompt additions are untrusted."""
    if (row is None or row.status != "started" or row.generation != generation
            or row.target_session_id != session_id or row.admission_id != admission_id
            or row.request_id != submission_id or not row.principal_id
            or not same_owner(row.principal_id, owner)):
        return None
    payload = row.payload
    if (not isinstance(payload, dict) or not set(payload) <= _WEB_PAYLOAD_FIELDS
            or payload.get("finite", False) is not False or submission_id.startswith("hosted:")
            or (payload.get("display_v1") or {}).get("kind")):
        return None
    # Both GUI clients can declare support for batched clarify questions.
    # Reject all other cli flags, including authors, automation and tool overrides.
    if "cli_turn_v1" in payload:
        flags = payload["cli_turn_v1"]
        if not isinstance(flags, dict) or set(flags) != {"clarify_batch"} or flags["clarify_batch"] is not True:
            return None
    # The gateway stamps the connection's announced client on the admission. It narrows the
    # surface after owner verification and is never used as an authentication credential.
    surface = payload.get("surface_v1")
    # A regular GUI submission can also specify the desktop reply format.
    # This is distinct from the authenticated client's kind (including webapp).
    if (not isinstance(surface, dict) or "client" not in surface
            or set(surface) - {"client", "surface"} or surface.get("surface", "desktop") != "desktop"):
        return None
    client = surface["client"]
    if not isinstance(client, dict) or (client.get("name"), client.get("kind")) not in _GUI_CLIENTS:
        return None
    value = payload.get("text")
    return value if isinstance(value, str) and value.strip() else None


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


def _current():
    from ..compat.native import (
        _SESSION_TURN_EVENT, bound_session_env, bound_session_key, bound_turn_origin,
    )
    env = bound_session_env
    if (env("HERMES_SESSION_PLATFORM") != "local" or env("HERMES_SESSION_CHAT_TYPE") != "dm"
            or env("HERMES_SESSION_PROFILE") not in {"", "default"} or env("HERMES_CRON_SESSION")):
        return None

    from ..compat.native import (
        host_owner_subject, same_owner, current_execution, admission_submission, admission_author,
        executing_admission, viewer_turn, active_policy, fork_origin, in_delegated_child,
        get_hermes_home, get_process_hermes_home,
    )

    live = viewer_turn.get()
    if (live is None or executing_admission.get() is not True or admission_author.get() is not None
            or in_delegated_child(include_subprocesses=True) or fork_origin() or current_execution()):
        return None
    home = get_hermes_home()
    if home != get_process_hermes_home() or home != Path(os.environ["WN_OWNER_HOME"]):
        return None
    policy = active_policy()
    session_id = env("HERMES_SESSION_CHAT_ID")
    owner = host_owner_subject()
    actor = env("HERMES_SESSION_ACTOR_ID")
    if (not policy or policy.source != "gui" or policy.platform != "desktop"
            or not session_id or not owner or not actor or not same_owner(actor, owner)
            or not live.route or live.route != bound_session_key()):
        return None
    event = _SESSION_TURN_EVENT.get()
    source = getattr(event, "source", None)
    if (event is None or event.internal or bound_turn_origin() or source is not live.source
            or source.platform.value != "local" or source.chat_type != "dm"
            or source.chat_id != session_id or not source.user_id or not same_owner(source.user_id, owner)):
        return None
    admission_id = event.message_id
    submission_id = admission_submission(event).get("submission_id")
    if not isinstance(admission_id, str) or not admission_id or not isinstance(submission_id, str) or not submission_id:
        return None
    from ..compat.native import _gateway_runner_ref, active_authority
    runner = _gateway_runner_ref()
    authority = active_authority(runner) if runner is not None else None
    if authority is None or authority.profile_id != str(home):
        return None
    generation = _stamp(authority, live, session_id, admission_id)
    if generation is None:
        return None
    # Storage reads run outside the stream lock. A stopped or completed turn loses its claim.
    row = authority.persistence.admissions.get(admission_id=admission_id)
    user_text = _submitted_text(row, session_id, admission_id, submission_id, generation, owner, same_owner)
    if (user_text is None or _stamp(authority, live, session_id, admission_id) != generation
            or env("HERMES_SESSION_ACTOR_ID") != actor):
        return None
    return session_id, admission_id, user_text


def current() -> tuple[str, str, str] | None:
    """Return logical session ID, durable admission ID and authenticated user input, or deny."""
    try:
        return _current()
    except Exception as exc:
        logger.debug("Hermes GUI context unavailable (%s)", type(exc).__name__)
        return None


def _transform_llm_output(**_kwargs):
    active = current()
    if active is None:
        return None
    # The dashboard resolves this late hook through the public plugin namespace.
    from .. import proactive
    return proactive.web_card(active[0], active[1])


def register(ctx):
    ctx.register_hook("transform_llm_output", _transform_llm_output)
