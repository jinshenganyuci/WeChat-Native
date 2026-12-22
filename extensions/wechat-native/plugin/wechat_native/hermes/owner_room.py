"""An owner mention belongs to one live gateway turn, never to the whole room."""
from contextvars import ContextVar

from ..core.access import AccessError
from ..core.pump import _inbound

current = ContextVar("wechat_native_owner_room", default=None)


def eligible(ticket):
    return (ticket.owner is True and ticket.profile == "default"
            and ticket.event["data"]["conversation"]["type"] == "room"
            and bool(_inbound(ticket.event)))


def begin(adapter, ticket):
    return current.set((adapter, ticket) if eligible(ticket) else None)


def live(service, owner):
    from ..compat import native

    scope = current.get()
    if not scope:
        return False
    adapter, ticket = scope
    try:
        event = ticket.event
        expected = {"PLATFORM": "wechat_native", "USER_ID": owner, "ACTOR_ID": owner,
                    "CHAT_TYPE": "group", "CHAT_ID": ticket.chat,
                    "THREAD_ID": ticket.thread, "MESSAGE_ID": event["event_id"]}
        return (service is not None and adapter.service is service and adapter.halt is not None
                and not adapter.halt.is_set() and adapter._tickets.get(event["event_id"]) is ticket
                and eligible(ticket) and event["data"]["sender_id"] == owner
                and event["binding"] == service.phone.binding and bool(ticket.token)
                and not native.is_delegated_child_context() and not native.fork_origin()
                and not native.bound_session_env("HERMES_CRON_SESSION")
                and native.get_hermes_home() == service.profiles.path("default")
                and native.bound_session_env("HERMES_SESSION_PROFILE") in ("", "default")
                and all(native.bound_session_env("HERMES_SESSION_" + k) == v for k, v in expected.items())
                and service.route(event) == ticket.token
                and service.access.destination(event, ticket.token) == ("default", True))
    except (AccessError, AttributeError, KeyError, TypeError, ValueError):
        return False
