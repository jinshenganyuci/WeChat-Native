"""Map tool lifecycle callbacks of a verified foreground turn to display stages."""
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock


_TOOL_STAGES = {
    "web_search": "search", "x_search": "search",
    "web_extract": "browse", "browser_exec": "browse", "browser_cdp": "browse",
    "browser_dialog": "browse", "browser_vault": "browse",
    "read_file": "file", "write_file": "file", "patch": "file", "search_files": "file",
    "vision_analyze": "image", "image_generate": "generate",
    "video_analyze": "video", "video_generate": "video",
    "xai_video_edit": "video", "xai_video_extend": "video",
}
_CURRENT = ContextVar("wechat_native_progress_turn", default=None)


@dataclass(eq=False, repr=False)
class _Turn:
    adapter: object
    ticket: object
    update: object
    service: object
    halt: object
    home: object
    active: bool = True
    lock: object = field(default_factory=Lock)
    calls: dict[str, str] = field(default_factory=dict)
    waiting: set[str] = field(default_factory=set)

    def stage(self):
        if self.waiting:
            return "approval"
        # A deferred tool may be wrapped in the generic tool_call bridge.
        return next((value for value in self.calls.values() if value != "tool"),
                    "tool" if self.calls else "thinking")

    def matches(self, session_id):
        from agent.delegation_context import is_delegated_child_context
        from gateway.session_context import _SESSION_TURN_EVENT, bound_session_env
        from hermes_constants import get_hermes_home

        adapter, ticket = self.adapter, self.ticket
        key = ticket.event["event_id"]
        if (not self.active or adapter.service is not self.service or adapter.halt is not self.halt
                or self.halt is None or self.halt.is_set() or adapter._tickets.get(key) is not ticket
                or (getattr(adapter.gateway_runner, "adapters", None) or {}).get(adapter.platform) is not adapter
                or is_delegated_child_context() or get_hermes_home() != self.home):
            return False
        event = _SESSION_TURN_EVENT.get()
        source = getattr(event, "source", None)
        return (source is not None and getattr(event, "message_id", None) == key
                and ticket.matches(source) and not getattr(event, "internal", False)
                and bound_session_env("HERMES_SESSION_PLATFORM") == "wechat_native"
                and bound_session_env("HERMES_SESSION_MESSAGE_ID") == key
                and bound_session_env("HERMES_SESSION_ACTOR_ID") == ticket.event["data"]["sender_id"]
                and (bound_session_env("HERMES_SESSION_PROFILE") or "default") == ticket.profile
                and bound_session_env("HERMES_CRON_SESSION") == ""
                and bool(session_id) and session_id == bound_session_env("HERMES_SESSION_ID"))


def begin(adapter, ticket, update):
    """Bind the observer before Hermes snapshots the context for its workers."""
    service = adapter.service
    root = service.profiles.root
    home = root if ticket.profile == "default" else root / "profiles" / ticket.profile
    turn = _Turn(adapter, ticket, update, service, adapter.halt, home)
    return _CURRENT.set(turn)


def end(marker):
    """Invalidate copies held by tool threads before resetting this context."""
    turn = _CURRENT.get()
    try:
        with turn.lock:
            turn.active = False
            turn.calls.clear()
            turn.waiting.clear()
    finally:
        _CURRENT.reset(marker)


def _observe(tool_call_id, session_id, stage, *, human=False):
    turn = _CURRENT.get()
    if turn is None or type(tool_call_id) is not str or not tool_call_id:
        return
    with turn.lock:
        if not turn.matches(session_id):
            return
        previous = turn.stage()
        if human:
            if stage is None:
                turn.waiting.discard(tool_call_id)
            else:
                turn.waiting.add(tool_call_id)
        elif stage is None:
            turn.calls.pop(tool_call_id, None)
        else:
            turn.calls[tool_call_id] = stage
        current = turn.stage()
        if previous != current:
            turn.update(current)


def _tool_started(*, tool_name=None, tool_call_id=None, session_id=None, **_ignored):
    stage = _TOOL_STAGES.get(tool_name, "tool") if type(tool_name) is str else "tool"
    _observe(tool_call_id, session_id, stage)


def _tool_completed(*, tool_call_id=None, session_id=None, **_ignored):
    _observe(tool_call_id, session_id, None)


def _waiting(*, request_id=None, session_id=None, **_ignored):
    _observe(request_id, session_id, "approval", human=True)


def _resolved(*, request_id=None, session_id=None, **_ignored):
    _observe(request_id, session_id, None, human=True)


def register(ctx):
    ctx.register_hook("on_tool_start", _tool_started)
    ctx.register_hook("post_tool_call", _tool_completed)
    ctx.register_hook("on_human_input_request", _waiting)
    ctx.register_hook("on_human_input_resolved", _resolved)
