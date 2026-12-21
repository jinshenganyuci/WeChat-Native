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

import wechat_native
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
                                   principal_id="uid:1000", payload={"text": "确认发送 abcdef01", "surface_v1": {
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

    def test_live_owner_browser_uses_only_committed_message(self):
        self.assertEqual(webctx.current(), ("local-test", "admission-test", "确认发送 abcdef01"))
        self.read.assert_called_once_with(admission_id="admission-test")

    def test_desktop_owner_direct_send_pins_original_recipient_and_text(self):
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
        args = {"action": "send", "target": room, "text": "在"}
        for extra in ({"target": "222@chatroom"}, {"text": "已替换"}, {"confirmation": "forged"}):
            result = json.loads(proactive._tool({**args, **extra}))
            self.assertEqual(result.get("state"), "denied", result)
        send.assert_not_called()
        result = json.loads(proactive._tool(args))
        self.assertEqual(result.get("state"), "sent", result)
        card = webctx._transform_llm_output()
        self.assertIn(room, card)
        self.assertEqual(card, result["message"])
        self.assertNotIn("确认单", card)
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["target"], room)
        self.assertEqual(send.call_args.kwargs["text"], "在")
        self.assertRegex(send.call_args.kwargs["confirmation"], "^[a-f0-9]{64}$")
        self.assertFalse((root / "send-approval.sqlite").exists())
        self.row.principal_id = "uid:2000"
        self.assertIn("error", json.loads(proactive._tool(args)))
        send.assert_called_once()

    def test_native_desktop_requires_the_same_active_owner_admission(self):
        self.row.payload["surface_v1"]["client"] = {"name": "hermes-desktop", "kind": "desktop", "version": "1.0.8"}
        self.row.payload["cli_turn_v1"] = {"clarify_batch": True}
        self.assertEqual(webctx.current(), ("local-test", "admission-test", "确认发送 abcdef01"))
        self.row.payload["surface_v1"]["surface"] = "desktop"
        self.assertEqual(webctx.current(), ("local-test", "admission-test", "确认发送 abcdef01"))
        self.row.principal_id = "uid:3000"
        self.assertIsNone(webctx.current())
        self.row.principal_id = "uid:1000"
        self.authority.pending_stops["local-test"] = 2
        self.assertIsNone(webctx.current())

    def test_reply_format_is_optional_and_never_a_credential(self):
        client = self.row.payload["surface_v1"]["client"]
        for fields in ({"surface": "desktop"}, {"surface": "desktop", "client": {}},
                       {"surface": "desktop", "client": dict(client, name="other")},
                       *({"surface": value, "client": client} for value in
                         ("voice-live", "hud", "cli", "webapp", "", None, False, [])),
                       *({"surface": "desktop", "client": client, key: True} for key in
                         ("voice_context", "voice_turn", "voice_aside", "interrupted", "override"))):
            with self.subTest(fields=fields):
                self.row.payload["surface_v1"] = fields
                self.assertIsNone(webctx.current())

    def test_desktop_browser_batch_capability_is_not_cli_authority(self):
        self.row.payload["cli_turn_v1"] = {"clarify_batch": True}
        self.assertEqual(webctx.current(), ("local-test", "admission-test", "确认发送 abcdef01"))
        for invalid in ({"clarify_batch": 1}, {"clarify_batch": True, "turn_author": {}},
                        {"clarify_batch": True, "allow_all": True}, None):
            self.row.payload["cli_turn_v1"] = invalid
            self.assertIsNone(webctx.current())

    def test_friend_profile_and_borrowed_actor_are_denied(self):
        self.runtime_home.return_value = self.home / "friend"
        self.assertIsNone(webctx.current())
        self.runtime_home.return_value = self.home
        self.env["HERMES_SESSION_ACTOR_ID"] = "uid:3333"
        self.assertIsNone(webctx.current())
        self.env["HERMES_SESSION_ACTOR_ID"] = ""
        self.assertIsNone(webctx.current())
        self.read.assert_not_called()

    def test_cli_delegated_automation_and_cron_ineligible(self):
        self.policy.source = "cli"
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

    def test_other_submission_other_principal_and_untrusted_surface_ineligible(self):
        self.row.request_id = "other-submission"
        self.assertIsNone(webctx.current())
        self.row.request_id = "submit-test"
        self.row.principal_id = "uid:3333"
        self.assertIsNone(webctx.current())
        self.row.principal_id = "uid:1000"
        payload = self.row.payload
        for extra in ({"display_v1": {"kind": "hidden"}}, {"finite": True}, {"local_operator_v1": {}},
                      {"cli_turn_v1": {}}, {"kanban_card_v1": {}}, {"surface_v1": {}},
                      {"surface_v1": {"client": {"name": "hermes-desktop", "kind": "webapp"}}},
                      {"surface_v1": {"client": {"name": "hermes-webapp", "kind": "desktop"}}},
                      {"surface_v1": {"client": {"name": "third-party", "kind": "desktop"}}},
                      {"surface_v1": {"client": {"name": "hermes-desktop", "kind": "desktop"}, "author": {}}}):
            with self.subTest(extra=extra):
                self.row.payload = {**payload, **extra}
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

    def test_only_output_hook_uses_admission_id_without_disabling_streaming(self):
        presented = Mock(return_value="trusted confirmation card")
        features = SimpleNamespace(web_card=presented)
        ctx = SimpleNamespace(register_hook=Mock())
        webctx.register(ctx)
        hooks = {call.args[0]: call.args[1] for call in ctx.register_hook.call_args_list}
        self.assertEqual(set(hooks), {"transform_llm_output"})
        self.assertTrue(all(not call.kwargs for call in ctx.register_hook.call_args_list))
        with patch.dict(vars(wechat_native), {"proactive": features}):
            self.assertEqual(hooks["transform_llm_output"](turn_id="model-turn"), "trusted confirmation card")
            presented.assert_called_once_with("local-test", "admission-test")
            presented.reset_mock()
            self.row.principal_id = "uid:2000"
            self.assertIsNone(hooks["transform_llm_output"](turn_id="model-turn"))
            presented.assert_not_called()
