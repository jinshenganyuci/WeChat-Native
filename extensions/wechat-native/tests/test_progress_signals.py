from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from wechat_native import progress_signals


class SignalTests(unittest.TestCase):
    def setUp(self):
        self.handlers = {}
        progress_signals.register(SimpleNamespace(register_hook=self.handlers.__setitem__))
        self.assertEqual(set(self.handlers), {"on_tool_start", "post_tool_call",
                                             "on_human_input_request", "on_human_input_resolved"})
        self.start = self.handlers["on_tool_start"]
        self.complete = self.handlers["post_tool_call"]

    @contextmanager
    def turn(self, profile="default", *, group=False):
        expected = SimpleNamespace(platform="wechat_native", profile=profile, message_id="origin",
                                   chat_type="group" if group else "dm", chat_id="chat",
                                   user_id="sender", thread_id="thread")
        source = SimpleNamespace(**vars(expected))
        event = SimpleNamespace(message_id="origin", source=source, user_id="sender", internal=False)
        source_context = ContextVar("test_event", default=None)
        source_context.set(event)
        env = {"HERMES_SESSION_PLATFORM": "wechat_native", "HERMES_SESSION_MESSAGE_ID": "origin",
               "HERMES_SESSION_ACTOR_ID": "sender", "HERMES_SESSION_PROFILE": profile,
               "HERMES_SESSION_ID": "session", "HERMES_CRON_SESSION": ""}
        root = Path("/example/hermes")
        metadata = SimpleNamespace(delegated=False, home=root if profile == "default" else root / "profiles" / profile)
        modules = {
            "agent.delegation_context": SimpleNamespace(is_delegated_child_context=lambda: metadata.delegated),
            "gateway.session_context": SimpleNamespace(_SESSION_TURN_EVENT=source_context, bound_session_env=env.get),
            "hermes_constants": SimpleNamespace(get_hermes_home=lambda: metadata.home),
        }
        ticket = SimpleNamespace(profile=profile, event={"event_id": "origin", "data": {"sender_id": "sender"}},
                                 matches=lambda candidate: vars(candidate) == vars(expected))
        adapter = SimpleNamespace(service=SimpleNamespace(profiles=SimpleNamespace(root=root)), halt=Event(),
                                  _tickets={"origin": ticket}, platform="wechat_native")
        adapter.gateway_runner = SimpleNamespace(adapters={"wechat_native": adapter})
        updates = []
        with patch.dict(sys.modules, modules):
            marker = progress_signals.begin(adapter, ticket, updates.append)
            try:
                yield SimpleNamespace(updates=updates, metadata=metadata, adapter=adapter, env=env, event=event,
                                      source_context=source_context)
            finally:
                progress_signals.end(marker)

    def test_known_tools_use_fixed_labels(self):
        with self.turn() as turn:
            tools = {"web_search": "search", "browser_exec": "browse", "write_file": "file",
                     "vision_analyze": "image", "image_generate": "generate", "video_analyze": "video",
                     "mcp__private_service__secret_tool_name": "tool"}
            for tool_name, stage in tools.items():
                self.start(tool_name=tool_name, tool_call_id="call", session_id="session",
                           args={"sensitive content": "/path/to/secret"})
                self.complete(tool_call_id="call", session_id="session", result="private")
                self.assertEqual(turn.updates[-2:], [stage, "thinking"])
            self.assertEqual(len(turn.updates), 2 * len(tools))

    def test_human_input_takes_priority_and_restores_actual_stage(self):
        with self.turn() as turn:
            self.start(tool_name="read_file", tool_call_id="1", session_id="session")
            waiting = self.handlers["on_human_input_request"]
            resolved = self.handlers["on_human_input_resolved"]
            waiting(request_id="a", session_id="session", prompt="sensitive command")
            waiting(request_id="b", session_id="session")
            resolved(request_id="a", session_id="session")
            resolved(request_id="b", session_id="unrelated")
            self.assertEqual(turn.updates, ["file", "approval"])
            resolved(request_id="b", session_id="session", outcome="private")
            self.assertEqual(turn.updates, ["file", "approval", "file"])

    def test_tool_bridge_does_not_hide_specific_stage(self):
        with self.turn() as turn:
            self.start(tool_name="tool_call", tool_call_id="outer", session_id="session")
            self.start(tool_name="web_search", tool_call_id="nested", session_id="session")
            self.complete(tool_call_id="nested", session_id="session")
            self.complete(tool_call_id="outer", session_id="session")
            self.assertEqual(turn.updates, ["tool", "search", "tool", "thinking"])

    def test_parallel_tools_keep_the_oldest_active_stage(self):
        with self.turn(group=True) as turn:
            self.start(tool_name="web_search", tool_call_id="1", session_id="session")
            self.start(tool_name="read_file", tool_call_id="2", session_id="session")
            self.complete(tool_call_id="blocked", session_id="session")
            self.assertEqual(turn.updates, ["search"])
            self.complete(tool_call_id="1", session_id="session")
            self.complete(tool_call_id="2", session_id="session")
            self.assertEqual(turn.updates, ["search", "file", "thinking"])

    def test_if_available_hooks_accept_the_exact_friend_profile(self):
        with self.turn(profile="alice") as turn:
            self.start(tool_name="web_search", tool_call_id="1", session_id="session")
            turn.env["HERMES_SESSION_PROFILE"] = "bob"
            self.complete(tool_call_id="1", session_id="session")
            self.assertEqual(turn.updates, ["search"])
            turn.env["HERMES_SESSION_PROFILE"] = "alice"
            self.complete(tool_call_id="1", session_id="session")
            self.assertEqual(turn.updates, ["search", "thinking"])

    def test_no_updates_without_all_foreground_identity_checks(self):
        with self.turn() as turn:
            def start(session_id="session", call_id="1"):
                self.start(tool_name="web_search", tool_call_id=call_id, session_id=session_id)
                self.assertEqual(turn.updates, [])

            start(session_id="background")
            start(call_id="")
            with patch.dict(turn.env, HERMES_SESSION_ACTOR_ID=""):
                start()
            with patch.dict(turn.env, HERMES_CRON_SESSION="1"):
                start()
            with patch.object(turn.event, "internal", True):
                start()
            with patch.object(turn.event.source, "chat_id", "unrelated"):
                start()
            token = turn.source_context.set(None)
            try:
                start()
            finally:
                turn.source_context.reset(token)
            with patch.object(turn.metadata, "delegated", True):
                start()
            with patch.object(turn.metadata, "home", Path("/unrelated")):
                start()
            with patch.dict(turn.adapter._tickets, origin=object()):
                start()
            with patch.dict(turn.adapter.gateway_runner.adapters, wechat_native=object()):
                start()
            turn.adapter.halt.set()
            start()

    def test_context_copied_by_worker_is_invalid_after_turn_ends(self):
        with self.turn() as turn:
            worker = copy_context()
            worker.run(self.start, tool_name="web_search", tool_call_id="1", session_id="session")
            observer_modules = {name: sys.modules[name] for name in
                                ("agent.delegation_context", "gateway.session_context", "hermes_constants")}
        with patch.dict(sys.modules, observer_modules):
            worker.run(self.complete, tool_call_id="1", session_id="session")
            worker.run(self.start, tool_name="write_file", tool_call_id="2", session_id="session")
        self.assertEqual(turn.updates, ["search"])

    def test_new_turn_with_same_call_id_has_independent_state(self):
        with self.turn() as first:
            self.start(tool_name="web_search", tool_call_id="1", session_id="session")
            with self.turn() as second:
                self.start(tool_name="read_file", tool_call_id="1", session_id="session")
                self.complete(tool_call_id="1", session_id="session")
                self.assertEqual(second.updates, ["file", "thinking"])
            self.assertEqual(first.updates, ["search"])
            self.complete(tool_call_id="1", session_id="session")
            self.assertEqual(first.updates, ["search", "thinking"])
