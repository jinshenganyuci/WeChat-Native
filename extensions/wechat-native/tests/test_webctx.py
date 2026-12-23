import json
import os
import sys
import tempfile
import threading
import unittest
from contextvars import ContextVar
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from wechat_native import webctx


def module(name, **attributes):
    result = ModuleType(name)
    vars(result).update(attributes)
    return result


class WebTurnTests(unittest.TestCase):
    def setUp(self):
        self.home = Path("/srv/hermes/test-home")
        self.env = {"HERMES_SESSION_PLATFORM": "local", "HERMES_SESSION_CHAT_TYPE": "dm",
                    "HERMES_SESSION_CHAT_ID": "local-test", "HERMES_SESSION_ACTOR_ID": "uid:1000"}
        self.source = SimpleNamespace(user_id="uid:1000", chat_id="local-test", chat_type="dm",
                                      platform=SimpleNamespace(value="local"))
        self.event = SimpleNamespace(internal=False, source=self.source, message_id="admission-test",
                                     text="processed prompt includes tool output and quoted content")
        self.live = SimpleNamespace(route="agent:main:local:local-test", source=self.source,
                                    event_stream=SimpleNamespace(lock=threading.Lock(), execution={
                                        "authority_epoch": 9, "execution_generation": 2,
                                        "admission_id": "admission-test",
                                    }))
        self.row = SimpleNamespace(status="started", generation=2, target_session_id="local-test",
                                   admission_id="admission-test", request_id="submit-test",
                                   principal_id="uid:1000", payload={"text": "继续发吧", "surface_v1": {
                                       "client": {"name": "hermes-webapp", "kind": "webapp"}
                                   }})
        self.read = Mock(return_value=self.row)
        self.authority = SimpleNamespace(profile_id=str(self.home), sessions={"local-test": self.live},
                                         executing={"local-test": 2}, epoch=9, delivered_stops={}, pending_stops={},
                                         persistence=SimpleNamespace(admissions=SimpleNamespace(get=self.read)))
        self.policy = SimpleNamespace(source="gui", platform="desktop")
        self.delegated = Mock(return_value=False)
        self.fork = Mock(return_value="")
        self.cron = Mock(return_value=None)
        self.origin = Mock(return_value=None)
        self.runtime_home = Mock(return_value=self.home)
        self.submission_id = self.row.request_id
        self.viewer = ContextVar("viewer_turn", default=self.live)
        self.executing = ContextVar("executing_admission", default=True)
        self.author = ContextVar("admission_author", default=None)
        self.modules = {
            "gateway.owner_identity": module("gateway.owner_identity", host_owner_subject=lambda: "uid:1000",
                                             same_owner=lambda stored, caller: stored == caller),
            "gateway.run": module("gateway.run", _gateway_runner_ref=lambda: object()),
            "gateway.session_authorities": module("gateway.session_authorities",
                                                  active_authority=lambda _runner: self.authority),
            "gateway.session_context": module(
                "gateway.session_context", _SESSION_TURN_EVENT=ContextVar("event", default=self.event),
                bound_session_env=lambda key: self.env.get(key, ""), bound_session_key=lambda: self.live.route,
                bound_turn_origin=self.origin),
            "gateway.session_cron": module("gateway.session_cron", current_execution=self.cron),
            "gateway.session_identity": module("gateway.session_identity", replace_source=lambda source, **fields:
                                               SimpleNamespace(**{**vars(source), **fields})),
            "gateway.session_display": module("gateway.session_display",
                                              admission_submission=lambda event: {"submission_id": self.submission_id}),
            "gateway.session_ingress": module("gateway.session_ingress", admission_author=self.author,
                                              executing_admission=self.executing, viewer_turn=self.viewer),
            "gateway.session_policy": module("gateway.session_policy", active_policy=lambda: self.policy),
            "hermes_cli.plugin_session": module("hermes_cli.plugin_session", fork_origin=self.fork,
                                                in_delegated_child=self.delegated),
            "hermes_constants": module("hermes_constants", get_hermes_home=self.runtime_home,
                                       get_process_hermes_home=lambda: self.home),
        }
        mocks = patch.dict(sys.modules, self.modules)
        mocks.start()
        self.addCleanup(mocks.stop)
        env = patch.dict(os.environ, WN_OWNER_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)

    def test_live_owner_browser_authenticates_admission_not_message(self):
        self.assertEqual(webctx.current(), ("local-test", "admission-test"))
        self.read.assert_called_once_with(admission_id="admission-test")

    def test_desktop_owner_uses_structured_destination_and_composed_content(self):
        from wechat_native import dispatch, proactive
        from wechat_native.hermes import service

        room = "555@chatroom"
        self.row.payload.update(
            surface_v1={"client": {"name": "hermes-webapp", "kind": "webapp", "version": "1.0.8"},
                        "surface": "desktop"},
            cli_turn_v1={"clarify_batch": True},
            text=f"你现在像我的微信群 群 ID： `{room}` 发送一条消息 说 在",
        )
        delegate = module("agent.delegation_context", is_delegated_child_context=lambda: False)
        self.enterContext(patch.dict(sys.modules, {delegate.__name__: delegate}))
        self.enterContext(patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        phone = SimpleNamespace(binding={"account_id": "test"}, contacts=Mock(return_value={
            "items": [{"target": {"type": "room", "id": room}, "nickname": "日报群"}]}))
        self.enterContext(patch.object(service, "Service", return_value=SimpleNamespace(root=root, phone=phone)))
        self.enterContext(patch.object(dispatch, "owner_id", return_value="wxid_owner"))
        send = self.enterContext(patch.object(dispatch, "deliver", return_value={"state": "sent", "sent": 1}))
        args = {"action": "send", "target": room, "text": "根据上下文整理的更新"}
        for extra in ({"target": "222@chatroom"}, {"actor": "owner"}, {"confirmation": "forged"}):
            result = json.loads(proactive._tool({**args, **extra}))
            self.assertEqual(result.get("state"), "failed", result)
        send.assert_not_called()
        result = json.loads(proactive._tool(args))
        self.assertEqual(result.get("state"), "sent", result)
        self.assertIn(room, result["message"])
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["target"], room)
        self.assertEqual(send.call_args.kwargs["text"], args["text"])
        self.assertRegex(send.call_args.kwargs["confirmation"], "^[a-f0-9]{64}$")
        self.assertFalse((root / "send-approval.sqlite").exists())
        self.row.principal_id = "uid:2000"
        self.assertIn("error", json.loads(proactive._tool(args)))
        send.assert_called_once()

    def test_native_desktop_requires_the_same_active_owner_admission(self):
        self.row.payload["surface_v1"]["client"] = {"name": "hermes-desktop", "kind": "desktop", "version": "1.0.8"}
        self.row.payload["cli_turn_v1"] = {"clarify_batch": True}
        self.assertEqual(webctx.current(), ("local-test", "admission-test"))
        self.row.payload["surface_v1"]["surface"] = "desktop"
        self.assertEqual(webctx.current(), ("local-test", "admission-test"))
        self.row.principal_id = "uid:3000"
        self.assertIsNone(webctx.current())
        self.row.principal_id = "uid:1000"
        self.authority.pending_stops["local-test"] = 2
        self.assertIsNone(webctx.current())

    def test_authenticated_viewer_is_independent_of_presentation_and_client_metadata(self):
        for extra in ({}, {"surface_v1": {"surface": "desktop"}},
                      {"surface_v1": {"surface": "hud"}},
                      {"surface_v1": {"client": {"name": "other", "kind": "webapp"}}},
                      {"surface_v1": {"surface": "voice-live", "voice_context": "刚才说到星河"}},
                      {"surface_v1": {"interrupted": True}},
                      {"surface_v1": {"voice_turn": True, "voice_aside": {"spoken": True}}},
                      {"cli_turn_v1": {"api_text": "工具上下文", "clarify_batch": True}},
                      {"cli_turn_v1": {"goal_resume": "resume-id"}, "display_v1": {"kind": "hidden"}},
                      {"display_v1": {"reply_to": {"text": "上次的附件"}}},
                      {"future_presentation_v2": {"format": "compact"}}):
            with self.subTest(fields=extra):
                self.row.payload = {"text": "继续发吧", **extra}
                self.assertEqual(webctx.current(), ("local-test", "admission-test"))
                self.row.principal_id = "uid:other"
                self.assertIsNone(webctx.current())
                self.row.principal_id = "uid:1000"

    def test_interactive_terminal_requires_the_same_authenticated_gateway_turn(self):
        for surface in ("cli", "tui"):
            self.policy.source = self.policy.platform = surface
            self.row.payload = {"text": "查通讯录", "surface_v1": {"surface": surface}}
            self.assertEqual(webctx.current(), ("local-test", "admission-test"))
            token = self.viewer.set(None)
            try:
                self.assertIsNone(webctx.current())
            finally:
                self.viewer.reset(token)

    def wechat_history(self, *, group=True, detached=False):
        self.policy = None
        self.source.platform.value = "wechat_native"
        self.source.chat_type = "group" if group else "dm"
        self.source.user_id = "wxid_owner"
        self.source.chat_id = "556677@chatroom" if group else self.source.user_id
        self.source.thread_id = "granted-thread"
        self.source.profile = "default"
        self.source.role_authorized = False
        self.live.route = "agent:main:detached:local-test" if detached else "agent:main:wechat_native:active"
        if detached:
            self.source.detached_route = self.live.route
        self.env.update(HERMES_SESSION_PLATFORM="local" if detached else "wechat_native",
                        HERMES_SESSION_ACTOR_ID=self.source.user_id,
                        HERMES_SESSION_CHAT_TYPE="dm" if detached else self.source.chat_type,
                        HERMES_SESSION_CHAT_ID="local-test" if detached else self.source.chat_id)
        self.row.payload["local_operator_v1"] = {
            "profile_id": str(self.home), "session_id": "local-test", "principal_id": "uid:1000"}
        grants = Mock(return_value=(self.source.user_id, self.source.thread_id))
        return SimpleNamespace(access=SimpleNamespace(room_session_identity=grants), phone=SimpleNamespace(
            binding={"account_id": "test"}))

    def test_owner_continues_native_group_history_from_the_authenticated_viewer(self):
        from wechat_native import dispatch, proactive
        from wechat_native.hermes import service

        paired = self.wechat_history()
        with patch.object(service, "Service", return_value=paired), patch.object(
                dispatch, "owner_id", return_value=self.source.user_id):
            current, actor = proactive._context()
            self.assertIs(current, paired)
            self.assertEqual((actor.source, actor.session, actor.turn, actor.room_id),
                             ("webui", "local-test", "admission-test", self.source.chat_id))
            self.assertEqual(proactive._source_room(actor, "本群")["id"], self.source.chat_id)
            actor.guard(paired)
            self.authority.pending_stops["local-test"] = 2
            with self.assertRaises(proactive.AccessError):
                actor.guard(paired)

    def test_detached_and_private_owner_history_retain_their_origins(self):
        paired = self.wechat_history(detached=True)
        self.assertEqual(webctx.current(paired), ("local-test", "admission-test", self.source.chat_id))
        del self.source.detached_route
        paired = self.wechat_history(group=False)
        self.assertEqual(webctx.current(paired), ("local-test", "admission-test", ""))

    def test_pre_group_history_cannot_authorize_native_delivery_after_room_rebinding(self):
        paired = self.wechat_history()
        verifier = paired.access.room_session_identity
        self.assertEqual(webctx.current(paired), ("local-test", "admission-test", self.source.chat_id))
        verifier.assert_called_once_with("default", self.source.user_id, self.source.chat_id)
        verifier.return_value = None
        self.assertIsNone(webctx.current(paired))

    def test_wechat_viewer_cannot_borrow_someone_elses_conversation_or_operator_context(self):
        paired = self.wechat_history()
        self.assertIsNone(webctx.current(paired, for_source=SimpleNamespace(**vars(self.source))))
        operator = self.row.payload.pop("local_operator_v1")
        self.assertIsNone(webctx.current(paired))
        self.row.payload["local_operator_v1"] = {**operator, "session_id": "wrong"}
        self.assertIsNone(webctx.current(paired))
        self.row.payload["local_operator_v1"] = operator
        self.row.principal_id = "uid:2000"
        self.assertIsNone(webctx.current(paired))
        self.row.principal_id = "uid:1000"
        self.source.profile = "friend"
        self.assertIsNone(webctx.current(paired))
        self.source.profile = "default"
        self.source.user_id = self.env["HERMES_SESSION_ACTOR_ID"] = "wxid_friend"
        self.assertIsNone(webctx.current(paired))
        self.source.user_id = self.env["HERMES_SESSION_ACTOR_ID"] = "wxid_owner"
        self.source.thread_id = "revoked-grant"
        self.assertIsNone(webctx.current(paired))
        self.source.thread_id = "granted-thread"
        self.delegated.return_value = True
        self.assertIsNone(webctx.current(paired))

    def test_cold_owner_history_reauthorizes_only_the_authenticated_viewer_event(self):
        paired = self.wechat_history()
        with webctx.claim_history(paired, self.event):
            current = self.event.source
            self.assertIsNot(current, self.source)
            self.assertTrue(current.role_authorized)
            self.assertFalse(self.source.role_authorized)
            self.assertEqual(webctx.current(paired, for_source=current),
                             ("local-test", "admission-test", self.source.chat_id))
            self.assertIsNone(webctx.current(paired, for_source=self.source))
        self.assertIs(self.event.source, self.source)
        self.assertFalse(self.source.role_authorized)
        self.row.principal_id = "uid:2000"
        with webctx.claim_history(paired, self.event):
            self.assertFalse(self.event.source.role_authorized)

    def test_friend_profile_and_borrowed_actor_are_denied(self):
        self.runtime_home.return_value = self.home / "friend"
        self.assertIsNone(webctx.current())
        self.runtime_home.return_value = self.home
        self.env["HERMES_SESSION_ACTOR_ID"] = "uid:3333"
        self.assertIsNone(webctx.current())
        self.env["HERMES_SESSION_ACTOR_ID"] = ""
        self.assertIsNone(webctx.current())
        self.read.assert_not_called()

    def test_delegated_automation_and_cron_ineligible(self):
        for self.policy.source in ("oneshot", "tool", "acp", "cron", "bot_room", "a2a"):
            self.assertIsNone(webctx.current())
        self.policy.source = "gui"
        for marker, present, absent in ((self.delegated, True, False), (self.fork, "background_review", ""),
                                        (self.cron, ("cron",), None), (self.origin, "automation", None)):
            marker.return_value = present
            self.assertIsNone(webctx.current())
            marker.return_value = absent
        token = self.author.set({"id": "foreign-case"})
        try:
            self.assertIsNone(webctx.current())
        finally:
            self.author.reset(token)
        token = self.viewer.set(None)
        try:
            self.assertIsNone(webctx.current())
        finally:
            self.viewer.reset(token)
        self.read.assert_not_called()

    def test_foreign_admission_and_background_producers_never_inherit_owner(self):
        self.row.request_id = "other-submission"
        self.assertIsNone(webctx.current())
        self.row.request_id = "submit-test"
        self.row.principal_id = "uid:3333"
        self.assertIsNone(webctx.current())
        self.row.principal_id = "uid:1000"
        payload = self.row.payload
        for extra in ({"display_v1": {"kind": "hidden"}}, {"finite": True}, {"local_operator_v1": {}},
                      {"cli_turn_v1": {"turn_author": {}}}, {"kanban_card_v1": {}}, {"unattended": True},
                      {"hermes_launched": True}, {"api_turn_v1": {}}, {"native_text_v1": {}},
                      {"local_automation_v1": {"identity": "worker"}}):
            with self.subTest(extra=extra):
                self.row.payload = {**payload, **extra}
                self.assertIsNone(webctx.current())
        self.row.payload = payload
        self.submission_id = self.row.request_id = "hosted:automated"
        self.assertIsNone(webctx.current())

    def test_stop_or_turn_change_fences_out_even_after_retrieval(self):
        self.authority.delivered_stops["local-test"] = 2
        self.assertIsNone(webctx.current())
        self.read.assert_not_called()
        self.authority.delivered_stops.clear()

        def rollover(**_):
            self.authority.executing["local-test"] = 3
            return self.row

        self.read.side_effect = rollover
        self.assertIsNone(webctx.current())
        self.read.assert_called_once()

    def test_no_output_replacement_and_attachment_only_turn_does_not_require_text(self):
        self.row.payload.pop("text")
        self.row.payload["attachments_v1"] = [{"type": "file"}]
        self.assertEqual(webctx.current(), ("local-test", "admission-test"))
        self.assertFalse(hasattr(webctx, "_transform_llm_output"))
