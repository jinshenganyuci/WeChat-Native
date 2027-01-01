"""Native scheduler delivery checks without a model, phone or real contact."""
from copy import deepcopy
from contextvars import ContextVar
import hashlib
import hmac
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from wechat_native import proactive, routines, service as native_service


class NativeRoutinesTests(unittest.TestCase):
    def _patch(self, context):
        value = context.start()
        self.addCleanup(context.stop)
        return value

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.own = "wxid_ada"
        self.phone = NS(binding={"account_id": "clone"}, members=Mock(return_value={"items": []}))
        self.s = NS(root=self.root, phone=self.phone,
                    profiles=NS(root=self.root, path=lambda name: self.root), spool=Mock())
        self.adapter = NS(service=self.s, halt=threading.Event())
        self.job_id, self.execution = "a" * 12, "b" * 32
        self.job = {"id": self.job_id, "execution_id": self.execution, "name": "下午提醒",
                    "schedule": {"kind": "once", "run_at": "2027-01-01T09:00:00+00:00"},
                    "deliver": "wechat_native", "prompt": "发文字", "enabled": True,
                    "repeat": {"times": 1, "completed": 0}, "created_at": "created"}
        self.target = {"platform": "wechat_native", "chat_id": "owner", "thread_id": None}
        self.live_store = self.root / "cron"
        self.current = None
        self.run = {"job_id": self.job_id, "status": "completed"}
        self.queue_state = {"status": "delivering"}
        self.actor = NS(guard=Mock(), source="owner_dm")
        self.contact = {"id": "other_wxid", "type": "contact", "name": "研发同事"}
        self.address = self._patch(patch.object(proactive, "lookup", return_value=[self.contact]))
        self.raw_context = self._patch(patch.object(proactive, "_context", return_value=(self.s, self.actor)))
        self.real_owner = self._patch(patch.object(routines.dispatch, "owner_id", side_effect=lambda s: self.own))
        self.binding = ContextVar("request", default=None)
        self._patch(patch.object(routines.dispatch, "authorization_tag", side_effect=lambda s, v:
                                      hmac.digest(b"only a test", v, hashlib.sha256).hex()))
        self.dispatcher = self._patch(patch.object(routines.dispatch, "deliver", return_value={"state": "sent"}))
        self._patch(patch.dict(os.environ, {"WN_DELIVERY_SCOPE": "owner_only"}))
        self.do_create = Mock(side_effect=self._native_create)
        self._patch(patch.dict(sys.modules, {
            "cron.cancellation": NS(cancel_requested=lambda eid: False),
            "cron.jobs": NS(_wn_request_binding=self.binding, _current_cron_store=lambda: NS(cron_dir=self.live_store),
                            _normalize_job_record=lambda job: {
                                **job, "name": job.get("name", "").strip()
                            }, get_job=lambda _ident: self.current),
            "cron.job_definition": NS(JOB_DEFINITION_FIELDS=frozenset({
                "prompt", "schedule", "schedule_display", "deliver", "failure_deliver", "name", "provider",
                "workdir", "enabled_toolsets", "no_agent", "origin"
            })),
            "cron.executions": NS(get_execution=lambda ident: self.run if ident == self.execution else None),
            "cron.delivery_queue": NS(get_status=lambda _ident: self.queue_state),
            "cron.scheduler_delivery": NS(_normalize_deliver_value=lambda value: value if value else "local"),
            "cron.scheduler": NS(create_job_with_scheduler_registration=self.do_create),
            "cron.prompt_scan": NS(_scan_cron_prompt=lambda prompt: "denied" if prompt == "bad" else ""),
        }))

    def test_only_current_authenticated_owner_dm_can_skip_native_schedule_card(self):
        from wechat_native.compat import native
        from wechat_native.hermes import favorites

        self.signed()
        self.actor.turn = "current"
        adapter = self.adapter
        adapter.platform = "wechat_native"
        adapter.gateway_runner = NS(adapters={adapter.platform: adapter})
        ticket = NS(owner=True, profile="default", matches=Mock(return_value=True),
                    event={"event_id": self.actor.turn, "data": {
                        "direction": "incoming", "sender_id": self.own,
                        "conversation": {"type": "contact", "id": self.own}}})
        scope = Mock(return_value=(adapter, ticket, None))
        event = NS(source=NS(), message_id=self.actor.turn, internal=False)
        viewer = Mock(return_value=None)
        env = dict(viewer_turn=NS(get=viewer), _SESSION_TURN_EVENT=NS(get=lambda: event),
                   bound_turn_origin=Mock(return_value=None), detached_fork_origin=Mock(return_value=None),
                   current_cron_execution=Mock(return_value=None), current_execution=Mock(return_value=None),
                   bound_session_env=Mock(return_value=""), in_delegated_child=Mock(return_value=False))
        with (patch.object(favorites, "_SCOPE", NS(get=scope)), patch.dict(vars(native), env)):
            direct = routines.direct_schedule_consent
            self.assertTrue(direct())
            self.assertTrue(direct(self.job))
            self.assertTrue(direct({"deliver": "local"}))
            for job in (dict(self.job, prompt="forged"), dict(self.job, deliver="wechat_native:filehelper"),
                        {"deliver": "wechat_native"}, {"failure_deliver": "wechat_native:owner"},
                        {"deliver": "local", "profile": "friend"}):
                with self.assertRaises(routines.AccessError):
                    direct(job)
            for obj, key, value in ((event, "message_id", "stale"), (event, "internal", True),
                                    (self.actor, "source", "owner_room"), (self.actor, "source", "webui"),
                                    (self.actor, "turn", "other"), (ticket, "owner", False),
                                    (ticket, "profile", "group-1"), (ticket.matches, "return_value", False),
                                    (adapter.gateway_runner, "adapters", {}), (self, "live_store", self.root)):
                with patch.object(obj, key, value), self.assertRaises(routines.AccessError):
                    direct()
            for key in ("bound_turn_origin", "current_cron_execution", "current_execution",
                        "detached_fork_origin", "in_delegated_child", "bound_session_env"):
                with patch.object(env[key], "return_value", True), self.assertRaises(routines.AccessError):
                    direct()
            viewer.return_value = object()
            self.assertFalse(direct())
            viewer.return_value, scope.return_value = None, None
            self.assertFalse(direct())

    def _native_create(self, **kwargs):
        job = {**self.job, **kwargs, "next_run_at": "tomorrow"}
        self.binding.get()(job)
        self.current = deepcopy(job)
        return job

    def signed(self):
        routines.bind(self.job)
        self.current = deepcopy(self.job)

    def send(self, *, text="测试", files=(), target=None, **kwargs):
        return routines.deliver(self.adapter, self.job, target or self.target, text, files, **kwargs)

    def test_verified_108_111_and_future_optional_fields(self):
        # Literal producer schema, independent of this plugin and the installed host.
        v108 = set("""name prompt skills skill model provider base_url script no_agent monitor_script
            monitor_url context_from schedule deliver origin enabled_toolsets workdir attach_to_session
            reasoning_effort failure_deliver timezone grace_minutes jitter_seconds catch_up wrap_response
            interpreter""".split())
        v111 = v108 | {"enabled_toolsets_defaulted"}
        sys.modules["cron.job_definition"].JOB_DEFINITION_FIELDS = v111 | {"future_permission"}
        for fields in (v108, v111):
            for key in (routines._AUTH, routines._TOOLS):
                job = dict(self.job, deliver="wechat_native" if key == routines._AUTH else "local",
                           enabled_toolsets=["wechat_send"])
                material = ["routine-job-v1", self.phone.binding, self.own, [key, "owner-v2"],
                            job["id"], job["created_at"], {k: job.get(k) for k in fields}, 1]
                proof = hmac.digest(b"only a test", routines._json(material), hashlib.sha256).hex()
                job[key] = proof if key == routines._AUTH else {"scope": "owner", "tag": proof}
                self.assertTrue(routines.grant(self.s, job))
                self.assertTrue(routines.grant(self.s, dict(job, future_permission=None, last_status="ok")))
                for change in (dict(prompt="edited"), dict(deliver="wechat_native:filehelper"),
                               dict(failure_deliver="wechat_native"), dict(enabled_toolsets=[]),
                               dict(enabled_toolsets_defaulted=True), dict(future_permission=False),
                               dict(future_permission=[]), dict(profile="friend"), dict(owner_plugin="other"),
                               dict(script="other.py"), dict(repeat={"times": 2})):
                    self.assertIsNone(routines.grant(self.s, dict(job, **change)), change)
        self.job.update(enabled_toolsets_defaulted=True, future_permission=["a"])
        self.signed()
        self.assertTrue(routines.grant(self.s, self.job))
        self.assertIsNone(routines.grant(self.s, dict(self.job, future_permission=None)))

    def test_accepted_ids_and_rejected_unparsed_lanes(self):
        for value in ("owner", "filehelper", "wxid_user", "room_9@chatroom"):
            self.assertTrue(routines.valid_target(value))
        for value in ("小王", "wxid_user:thread", "wxid_user,all", "gh_service", None):
            self.assertFalse(routines.valid_target(value))
        self.job["deliver"] = "wechat_native, wechat_native:filehelper:extra"
        with self.assertRaises(ValueError):
            routines.bind(self.job)

    def test_admin_live_gate_and_profile(self):
        self.raw_context.side_effect = proactive.Invalid("unverified")
        with self.assertRaises(ValueError):
            routines.bind(self.job)
        self.raw_context.side_effect = None
        self.live_store = self.root / "other" / "cron"
        with self.assertRaises(ValueError):
            routines.bind(self.job)
        self.dispatcher.assert_not_called()

    def test_webui_chat_takes_the_structured_destination_without_reading_turn_text(self):
        self.actor.source = "webui"
        self.assertFalse(hasattr(self.actor, "words"))
        routines.bind(self.job)
        self.assertTrue(routines.owner_authorized(self.s, self.job))
        self.assertRegex(self.job[routines._AUTH], r"^[a-f0-9]{64}$")

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_only_the_live_owner_room_can_supply_the_current_room(self):
        self.actor.source = "owner_room"
        self.actor.room_id = room = "123@chatroom"
        self.job.update(origin={"platform": "wechat_native", "chat_id": "fake@chatroom"},
                        prompt="示例文字含有 another@chatroom")
        self.address.side_effect = AssertionError("source room may be missing from contacts")
        for dest in (None, "origin", "wechat_native:current_room", "wechat_native:本群", "wechat_native:" + room):
            with self.subTest(dest=dest):
                job = {**self.job, "deliver": dest}
                routines.bind(job)
                self.assertEqual(job["deliver"], "wechat_native:" + room)
                self.assertEqual(job["failure_deliver"], "local")
                self.assertEqual(routines.authorized_targets(self.s, job), {room})
                self.assertEqual(routines.grant(self.s, job).room_id, room)
        self.job.update(deliver="origin,telegram:example,wechat_native:current_room,wechat_native:" + room,
                        failure_deliver="wechat_native:owner")
        self.signed()
        self.assertEqual(self.job["deliver"], "wechat_native:" + room + ",telegram:example")
        self.assertEqual(self.send(), "denied")
        self.assertEqual(self.send(target={**self.target, "chat_id": "fake@chatroom"}), "denied")
        self.assertEqual(self.send(target={**self.target, "chat_id": room}), "sent")
        self.assertEqual(self.dispatcher.call_args.kwargs["target"], room)
        operation = self.dispatcher.call_args.kwargs["operation"]
        self.assertEqual(self.send(target={**self.target, "chat_id": room}), "sent")
        self.assertEqual(self.dispatcher.call_args.kwargs["operation"], operation)
        self.assertEqual(self.send(for_failure=True), "sent")
        self.assertEqual(self.dispatcher.call_args.kwargs["target"], self.own)
        self.assertNotEqual(self.dispatcher.call_args.kwargs["operation"], operation)

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_room_provenance_is_signed_even_when_the_report_goes_elsewhere(self):
        self.actor.source = "owner_room"
        self.actor.room_id = room = "123@chatroom"
        for dest, expected in (("local", set()), ("wechat_native", {self.own}),
                               ("wechat_native:研发同事", {self.contact["id"]})):
            with self.subTest(dest=dest):
                job = {**self.job, "deliver": dest}
                routines.bind(job)
                key = routines._AUTH if expected else routines._TOOLS
                record = job[key]
                self.assertEqual(routines.grant(self.s, job).room_id, room)
                self.assertEqual(routines.authorized_targets(self.s, job), expected)
                for forged in ({**record, "room_id": "another@chatroom"}, {**record, "room_id": "owner"},
                               {**record, "extra": 1}, record["tag"], {"scope": "owner", "tag": record["tag"]}):
                    self.assertIsNone(routines.grant(self.s, {**job, key: forged}))
                self.assertIsNone(routines.grant(self.s, {**job, "origin": {"chat_id": room}}))
                self.assertIsNone(routines.grant(self.s, {**job, "deliver": "wechat_native:" + room}))
        self.address.assert_called_once_with(self.s, "研发同事")

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_an_edit_from_a_different_group_does_not_retarget_the_creation_room(self):
        self.address.side_effect = AssertionError("origin not saved as a contact")
        for source, room, delivery in (("owner_room", "123@chatroom", "wechat_native:current_room"),
                                       ("owner_room", "123@chatroom", "local"), ("webui", "", "local")):
            with self.subTest(room=room, delivery=delivery):
                self.actor.source, self.actor.room_id = source, room
                job = {**self.job, "deliver": delivery}
                routines.bind(job)
                self.current = deepcopy(job)
                self.actor.source, self.actor.room_id = "owner_room", "other@chatroom"
                job["schedule"] = {"kind": "interval", "minutes": 120}
                routines.bind(job, updated_fields={"schedule"})
                self.assertEqual(routines.grant(self.s, job).room_id, room)
                self.assertEqual(job["deliver"], self.current["deliver"])

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_explicit_current_room_edit_uses_the_editing_room_only(self):
        self.address.side_effect = AssertionError("neither room is in the contact list")
        old, new = "123@chatroom", "456@chatroom"
        for source, room, delivery in (("owner_room", old, "wechat_native:current_room"),
                                       ("webui", "", "local")):
            self.actor.source, self.actor.room_id = source, room
            original = {**self.job, "deliver": delivery}
            routines.bind(original)
            self.actor.source, self.actor.room_id = "owner_room", new
            for route in ("wechat_native:current_room", "wechat_native:本群", "origin"):
                with self.subTest(source=source, route=route):
                    self.current = deepcopy(original)
                    edited = {**original, "deliver": route}
                    routines.bind(edited, updated_fields={"deliver"})
                    self.assertEqual(edited["deliver"], "wechat_native:" + new)
                    self.assertEqual(routines.grant(self.s, edited).room_id, new)
                    self.current = deepcopy(edited)
                    self.dispatcher.reset_mock()
                    for target, expected in ((old, "denied"), (new, "sent")):
                        result = routines.deliver(self.adapter, edited, {**self.target, "chat_id": target}, "提醒", ())
                        self.assertEqual(result, expected)
                    self.dispatcher.assert_called_once()
                    self.assertEqual(self.dispatcher.call_args.kwargs["target"], new)

    def test_owner_all_includes_wechat_only_after_authentication(self):
        unsigned = {**self.job, "deliver": "all"}
        self.actor.source = "friend"
        routines.bind(unsigned)
        self.assertEqual(unsigned["deliver"], "all")
        self.assertIsNone(routines.grant(self.s, unsigned))
        self.actor.source = "webui"
        self.job["deliver"] = "all"
        self.signed()
        self.assertEqual(self.job["deliver"], "all,wechat_native:owner")
        self.assertEqual(routines.authorized_targets(self.s, self.job), {self.own})
        self.assertEqual(self.send(), "sent")
        self.assertEqual(self.dispatcher.call_args.kwargs["target"], self.own)

    def test_missing_delivery_key_does_not_block_unrelated_tasks(self):
        self.actor.source = "webui"
        with patch.object(routines.dispatch, "authorization_tag", side_effect=routines.AccessError("key unavailable")):
            for route in ("local", "telegram:example"):
                with self.subTest(route=route):
                    job = {**self.job, "deliver": route, "prompt": "整理日报"}
                    routines.bind(job)
                    self.assertEqual(job["deliver"], route)
                    self.assertFalse({routines._AUTH, routines._TOOLS} & job.keys())
            with self.assertRaises(ValueError):
                routines.bind(self.job)
        self.assertIsNone(routines.grant(self.s, self.job))
        self.dispatcher.assert_not_called()

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_new_request_ids_are_independent_per_origin_room(self):
        for room in ("123@chatroom", "456@chatroom"):
            actor = proactive.Actor("owner_room", self.own, "same-thread", "event", self.phone.binding,
                                    lambda: True, room_id=room)
            body = {"choices": [{"id": room}], "request_id": "daily",
                    "spec": {"prompt": "定时检查更新", "schedule": "every 1h"}}
            result = routines.create_direct(self.s, actor, body, actor.turn)
            self.assertEqual(routines.create_direct(self.s, actor, body, actor.turn), result)
            self.assertEqual(self.current["deliver"], "wechat_native:" + room)
        self.assertEqual(self.do_create.call_count, 2)

    def test_room_binding_requires_live_authority_valid_id_and_current_external_policy(self):
        room = "123@chatroom"
        self.job.update(deliver="wechat_native:current_room", origin={"platform": "wechat_native", "chat_id": room})
        self.actor.source, self.actor.room_id = "owner_room", room
        with self.assertRaisesRegex(ValueError, "WN_DELIVERY_SCOPE"):
            routines.bind(self.job)
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            for source, value in (("owner_room", ""), ("owner_room", "wxid_invalid"), ("friend", room),
                                  ("owner_dm", room), ("webui", ""), ("mcp", room)):
                self.actor.source, self.actor.room_id = source, value
                with self.subTest(source=source, value=value), self.assertRaises(ValueError):
                    routines.bind(self.job)
                self.assertNotIn(routines._AUTH, self.job)
            self.actor.source, self.actor.room_id = "owner_room", room
            self.actor.guard.side_effect = [None, routines.AccessError("expired")]
            with self.assertRaises(ValueError):
                routines.bind(self.job)
            self.assertNotIn(routines._AUTH, self.job)
            self.actor.guard.side_effect = None
            self.signed()
        self.assertEqual(self.send(target={**self.target, "chat_id": room}), "delivery_policy_disabled")
        self.address.assert_not_called()
        self.dispatcher.assert_not_called()

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_verified_gui_room_continuation_keeps_the_source_room(self):
        self.actor.source, self.actor.room_id = "webui", "123@chatroom"
        self.job["deliver"] = "origin"
        self.signed()
        self.assertEqual(self.job["deliver"], "wechat_native:123@chatroom")
        self.assertEqual(routines.grant(self.s, self.job).room_id, self.actor.room_id)
        self.address.assert_not_called()

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_gui_or_dashboard_signs_telegram_once_and_periodic_without_confirmation(self):
        self.actor.source = "webui"
        room = {"type": "room", "id": "room_9@chatroom", "name": "周末登山队"}
        friend = {"type": "contact", "id": "wxid_friend", "name": "研发同事 / 小王"}
        for dashboard in (False, True):
            for row, label in ((room, "微信群周末登山队"), (friend, "微信好友研发同事"),
                               (room, room["id"]), (friend, friend["id"])):
                for native in (False, True):
                    for recurring in (False, True):
                        with self.subTest(dashboard=dashboard, label=label, native=native, recurring=recurring):
                            prompt = f"检查 Telegram 频道，有更新时通过微信发给 {label}，无更新时保持静默。"
                            self.actor.words = ("每两小时" if recurring else "两小时后") + prompt
                            self.address.return_value = [row]
                            delivery = "wechat_native:" + row["id"] if native else "local"
                            job = {**self.job, "prompt": prompt, "deliver": delivery}
                            if recurring:
                                job.update(schedule={"kind": "interval", "minutes": 120},
                                           repeat={"times": None, "completed": 0})
                            with patch.object(native_service, "Service", return_value=self.s):
                                routines.bind(job, dashboard=dashboard)
                            self.assertIn(routines._AUTH if native else routines._TOOLS, job)
                            self.assertNotIn(routines._TOOLS if native else routines._AUTH, job)
                            job["repeat"]["completed"] = 1
                            with patch.object(proactive, "_context", side_effect=AssertionError("no GUI in cron")):
                                self.assertTrue(routines.owner_authorized(self.s, job))
                                self.assertEqual(routines.authorized_targets(self.s, job), {row["id"]} if native else set())
        self.dispatcher.assert_not_called()

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_native_name_is_resolved_at_save_not_at_fire_and_cannot_be_substituted(self):
        self.actor.source = "webui"
        self.actor.words = "每天查 Telegram，若有更新就通过微信发给研发同事，无更新时保持静默"
        self.job["deliver"] = "wechat_native:wxid_swap"
        self.address.return_value = []
        with self.assertRaises(ValueError):
            routines.bind(self.job)
        self.job["deliver"] = "wechat_native:研发同事"
        self.address.return_value = [self.contact, {**self.contact, "id": "wxid_swap"}]
        with self.assertRaises(ValueError):
            routines.bind(self.job)
        self.address.return_value = [self.contact]
        self.signed()
        self.assertEqual(self.job["deliver"], "wechat_native:other_wxid")
        self.assertEqual(self.job["failure_deliver"], "local")
        self.target["chat_id"] = "other_wxid"
        self.address.return_value = [{**self.contact, "name": "新备注"}]
        self.assertEqual(self.send(), "sent")
        self.address.assert_called_with(self.s, "other_wxid")
        self.assertEqual(self.dispatcher.call_args.kwargs["target"], "other_wxid")
        self.assertEqual(self.send(for_failure=True), "denied")

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_owner_tool_authority_signs_definition_without_pinning_a_recipient(self):
        self.actor.source = "webui"
        self.job.update(deliver="local", prompt="处理频道里的新条目")
        self.signed()
        grant = self.job[routines._TOOLS]
        self.assertEqual(grant["scope"], "owner")
        self.assertNotIn("targets", grant)
        self.assertTrue(routines.owner_authorized(self.s, self.job))
        self.address.assert_not_called()
        for mutation in ({"manual_run_prompt": "附加指令"}, {"prompt": "替换"}, {"name": "变更"},
                         {"profile": "other"}, {"id": "c" * 12}, {"repeat": {"times": 99}},
                         {"created_at": "changed"}, {"workdir": "/tmp"}, {"enabled_toolsets": ["other"]},
                         {"deliver": "wechat_native:wxid_swap"}, {routines._AUTH: grant["tag"]},
                         {routines._TOOLS: {**grant, "targets": ["wxid_swap"]}},
                         {routines._TOOLS: {"tag": grant["tag"], "targets": ["wxid_swap"]}},
                         {routines._TOOLS: {**grant, "tag": "0" * 64}}):
            with self.subTest(mutation=mutation):
                self.assertIsNone(routines.grant(self.s, {**self.job, **mutation}))
        self.live_store = self.root / "friend" / "cron"
        self.assertIsNone(routines.grant(self.s, self.job))
        self.live_store = self.root / "cron"
        self.phone.binding = {"account_id": "other"}
        self.assertIsNone(routines.grant(self.s, self.job))

    def test_unsigned_friends_groups_and_untrusted_edits_never_grant_tools(self):
        self.job.update(deliver="local", prompt="通过微信发给研发同事")
        for source in ("friend", "group", "cron", "child"):
            self.actor.source = source
            routines.bind(self.job)
            self.assertIsNone(routines.grant(self.s, self.job))
        self.raw_context.side_effect = proactive.Invalid("delegated")
        routines.bind(self.job)
        self.assertNotIn(routines._TOOLS, self.job)
        with patch.object(native_service, "Service", side_effect=routines.AccessError("unpaired")):
            routines.bind(self.job, dashboard=True)
        self.assertNotIn(routines._TOOLS, self.job)
        self.address.assert_not_called()
        with patch.object(native_service, "Service", return_value=self.s):
            routines.bind(self.job, dashboard=True)
        self.assertTrue(routines.owner_authorized(self.s, self.job))
        with self.assertRaises(ValueError):
            routines.bind({**self.job, "prompt": "发给其他人"})
        with patch.object(native_service, "Service", return_value=self.s):
            self.job["prompt"] = "只读 Telegram"
            routines.bind(self.job, dashboard=True)
        self.assertTrue(routines.owner_authorized(self.s, self.job))

    def actor_for(self, source):
        return proactive.Actor(source, self.own, "session", "turn-one", self.phone.binding, lambda: True)

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_direct_room_schedule_and_dynamic_task_do_not_need_a_contact_entry(self):
        room = "123@chatroom"
        actor = proactive.Actor("owner_room", self.own, "session", "turn", self.phone.binding, lambda: True,
                                room_id=room)
        for schedule in ("in 5m", "every 1h"):
            for choices in ([{"id": room}], []):
                with self.subTest(schedule=schedule, choices=choices):
                    body = {"choices": choices, "spec": {"schedule": schedule, "prompt": "定时检查更新"}}
                    saved = routines.create_direct(self.s, actor, body, actor.turn)
                    self.assertEqual(routines.create_direct(self.s, actor, body, actor.turn), saved)
                    self.assertEqual(routines.grant(self.s, self.current).room_id, room)
                    self.assertEqual(self.current["deliver"], "wechat_native:" + room if choices else "local")
        self.assertEqual(self.do_create.call_count, 4)
        self.address.assert_not_called()
        self.dispatcher.assert_not_called()

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_direct_schedule_is_idempotent_per_operation_and_works_without_a_fixed_target(self):
        actor = self.actor_for("webui")
        body = {"choices": [self.contact], "spec": {"prompt": "检查频道，有更新就发", "schedule": "every 1h"}}
        first = routines.create_direct(self.s, actor, body, actor.turn)
        self.assertEqual(first["id"], self.job_id)
        self.assertEqual(routines.create_direct(self.s, actor, body, actor.turn), first)
        self.do_create.assert_called_once()
        self.assertEqual(routines.authorized_targets(self.s, self.current), {"other_wxid"})
        self.assertTrue(routines.owner_authorized(self.s, self.current))
        with self.assertRaises(ValueError):
            routines.create_direct(self.s, actor, body, "other-turn")
        routines.create_direct(self.s, actor, {**body, "choices": []}, actor.turn)
        self.assertEqual(self.do_create.call_count, 2)
        self.assertEqual(self.current["deliver"], "local")
        self.assertTrue(routines.owner_authorized(self.s, self.current))
        self.assertIsNone(self.binding.get())
        self.dispatcher.assert_not_called()

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_stdio_and_owner_dm_save_multiple_addresses_without_gui_or_text_review(self):
        self.raw_context.side_effect = AssertionError("must not depend on GUI context")
        for source in ("mcp", "owner_dm"):
            actor = self.actor_for(source)
            body = {"choices": [self.contact, {"id": "filehelper"}, self.contact],
                    "spec": {"prompt": "按要求整理", "schedule": "5m"}, "request_id": "request"}
            first = routines.create_direct(self.s, actor, body, actor.turn)
            self.assertEqual(first, routines.create_direct(self.s, actor, body, actor.turn))
            self.assertEqual(self.current["deliver"], "wechat_native:other_wxid,wechat_native:filehelper")
            self.assertTrue(routines.owner_authorized(self.s, self.current))
            with self.assertRaises(ValueError):
                routines.create_direct(self.s, actor, {**body, "choices": []}, actor.turn)
        self.assertEqual(self.do_create.call_count, 2)

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_retry_does_not_claim_an_edited_task_still_has_its_original_recipient(self):
        actor = self.actor_for("mcp")
        body = {"choices": [self.contact], "spec": {"prompt": "检查频道", "schedule": "5m"},
                "request_id": "create-1"}
        routines.create_direct(self.s, actor, body, actor.turn)
        self.current["deliver"] = "wechat_native:filehelper"
        routines.bind(self.current)
        self.assertTrue(routines.owner_authorized(self.s, self.current))
        with self.assertRaisesRegex(ValueError, "原任务定义已变更"):
            routines.create_direct(self.s, actor, body, actor.turn)
        self.do_create.assert_called_once()

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_dashboard_ids_cannot_be_redirected_but_chat_can_resolve_a_name(self):
        self.address.return_value = [{**self.contact, "id": "other_wxid_new"}]
        with patch.object(native_service, "Service", return_value=self.s):
            for lane in ("deliver", "failure_deliver"):
                job = {**self.job, lane: "wechat_native:other_wxid"}
                with self.assertRaisesRegex(ValueError, "通讯录"):
                    routines.bind(job, dashboard=True)
                self.assertNotIn(routines._AUTH, job)
        self.actor.source = "webui"
        self.job["deliver"] = "wechat_native:研发同事"
        self.signed()
        self.assertEqual(self.job["deliver"], "wechat_native:other_wxid_new")

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_direct_schedule_does_not_resolve_a_stale_id_into_another_contact(self):
        actor = self.actor_for("mcp")
        self.address.return_value = [{"id": "someone_else", "type": "contact", "name": "other_wxid"}]
        body = {"choices": [self.contact], "spec": {"prompt": "检查频道", "schedule": "5m"}}
        with self.assertRaisesRegex(ValueError, "通讯录"):
            routines.create_direct(self.s, actor, body, actor.turn)
        self.assertIsNone(self.current)
        # Editing the time of a persisted task cannot redirect it, either.
        self.address.return_value = [self.contact]
        self.job["deliver"] = "wechat_native:研发同事"
        self.signed()
        self.job["schedule"] = {"kind": "interval", "minutes": 60}
        self.address.return_value = [{"id": "someone_else", "type": "contact", "name": "other_wxid"}]
        routines.bind(self.job, updated_fields={"schedule"})
        self.assertEqual(self.job["deliver"], "wechat_native:other_wxid")
        self.current = deepcopy(self.job)
        self.assertEqual(self.send(target={**self.target, "chat_id": "other_wxid"}), "target_missing")
        self.dispatcher.assert_not_called()

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_offline_rename_or_reschedule_preserves_verified_recipients_until_delivery(self):
        self.actor.source = "webui"
        self.job.update(deliver="wechat_native:研发同事", failure_deliver="wechat_native:other_wxid")
        self.signed()
        self.target["chat_id"] = self.contact["id"]
        self.address.reset_mock()
        self.address.side_effect = routines.PhoneError(0, "offline")
        for changes in ({"name": "早间提醒"}, {"schedule": {"kind": "interval", "minutes": 60}}):
            with self.subTest(changes=changes):
                edited = {**self.current, **changes}
                with patch.object(native_service, "Service", return_value=self.s):
                    routines.bind(edited, dashboard=True, updated_fields=set(changes))
                self.assertEqual(edited["deliver"], self.job["deliver"])
                self.assertEqual(edited["failure_deliver"], self.job["failure_deliver"])
                self.assertIsNotNone(routines.grant(self.s, edited))
                self.current = edited
        self.address.assert_not_called()
        # A new destination still needs verification, even on the same dashboard.
        with (patch.object(native_service, "Service", return_value=self.s), self.assertRaises(ValueError)):
            routines.bind({**self.current, "deliver": "wechat_native:wxid_changed"},
                          dashboard=True, updated_fields={"deliver"})
        self.job = deepcopy(self.current)
        for failure in (False, True):
            self.address.reset_mock()
            self.assertEqual(self.send(for_failure=failure), "offline")
            self.address.assert_called_once_with(self.s, self.contact["id"])
        self.dispatcher.assert_not_called()

    def test_disabling_outbound_does_not_block_offline_edits_to_saved_recipient(self):
        self.actor.source = "webui"
        self.job["deliver"] = "wechat_native:研发同事"
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            self.signed()
        self.address.reset_mock()
        self.address.side_effect = AssertionError("editing a verified recipient should not contact the phone")
        edited = {**self.current, "name": "改名后的任务"}
        routines.bind(edited, updated_fields={"name"})
        self.assertEqual(edited["deliver"], self.job["deliver"])
        self.assertTrue(routines.owner_authorized(self.s, edited))
        self.address.assert_not_called()
        self.job = self.current = edited
        self.assertEqual(self.send(target={**self.target, "chat_id": self.contact["id"]}),
                         "delivery_policy_disabled")
        self.dispatcher.assert_not_called()

    def test_inflight_delivery_accepts_authenticated_clock_edits_but_not_new_instructions(self):
        self.signed()
        for changes, expected in (({"name": "新名称"}, "sent"),
                                  ({"schedule": {"kind": "interval", "minutes": 30}}, "sent"),
                                  ({"prompt": "改发另一份文件"}, "denied"),
                                  ({"deliver": "wechat_native:filehelper"}, "denied")):
            with self.subTest(changes=changes):
                self.current = deepcopy(self.job)
                edited = {**self.current, **changes}
                self.assertIsNone(routines.grant(self.s, edited))
                routines.bind(edited, updated_fields=set(changes))
                self.assertIsNotNone(routines.grant(self.s, edited))
                self.current = edited
                self.dispatcher.reset_mock()
                self.assertEqual(self.send(), expected)
                if expected == "sent":
                    self.assertTrue(self.dispatcher.call_args.kwargs["live"]())
                else:
                    self.dispatcher.assert_not_called()

    def test_manual_context_for_an_automatic_report_is_authenticated_for_exactly_one_run(self):
        self.signed()
        fields = {"manual_run_at", "manual_run_prompt"}
        request = {**self.job, "manual_run_prompt": "这次把本周数据也加上",
                   "manual_run_at": "2027-01-01T08:00:00+00:00"}
        self.assertIsNone(routines.grant(self.s, request))
        routines.bind(request, updated_fields=fields)
        self.assertIsNotNone(routines.grant(self.s, request))
        for patching in ({"manual_run_prompt": "改成其他内容"},
                         {"manual_run_at": "2027-01-02T08:00:00+00:00"}):
            with self.subTest(patching=patching):
                self.assertIsNone(routines.grant(self.s, {**request, **patching}))
        without_time = deepcopy(request)
        del without_time["manual_run_at"]
        self.assertIsNone(routines.grant(self.s, without_time))
        # Hermes clears the transient fields before draining the report queue.
        # The immutable execution snapshot still carries the verified one-fire request.
        self.current = deepcopy(request)
        for field in fields:
            self.current.pop(field)
        self.job = request
        self.assertEqual(self.send(), "sent")
        self.dispatcher.assert_called_once()

    def test_untrusted_manual_run_cannot_append_instructions_to_a_signed_task(self):
        self.signed()
        fields = {"manual_run_at", "manual_run_prompt"}
        request = {**self.job, "manual_run_prompt": "请额外转发给小李",
                   "manual_run_at": "2027-01-01T08:00:00+00:00"}
        for source in ("friend", "group", "child", "cron"):
            self.actor.source = source
            with self.subTest(source=source), self.assertRaises(ValueError):
                routines.bind(deepcopy(request), updated_fields=fields)
        self.raw_context.side_effect = routines.AccessError("unverified caller")
        with self.assertRaises(ValueError):
            routines.bind(deepcopy(request), updated_fields=fields)
        self.assertEqual(self.current, self.job)
        self.assertIsNotNone(routines.grant(self.s, self.job))
        self.assertIsNone(routines.grant(self.s, request))
        self.dispatcher.assert_not_called()

    def test_direct_manual_run_survives_owner_turn_but_not_claim_replacement(self):
        self.signed()
        claim_at = "2027-01-01T08:00:00+00:00"
        self.job["fire_claim"] = {"by": "test:one", "at": claim_at}
        self.current = deepcopy(self.job)
        routines.manual_signer(self.job)
        self.assertNotIn("_wn_claim", self.current)
        self.assertIn("_wn_claim", self.job)
        self.raw_context.side_effect = routines.AccessError("turn ended")
        with patch.object(native_service, "Service", return_value=self.s):
            for altered in ({"_wn_claim": "0" * 64}, {"fire_claim": {"by": "test:two", "at": claim_at}},
                            {"_wn_claim": None}):
                with self.subTest(altered=altered), self.assertRaises(ValueError):
                    routines.manual_signer({**self.job, **altered}, "附言")
            routines.manual_signer(self.job, "附言")
        self.assertNotIn("_wn_claim", self.job)
        self.assertEqual(self.job["manual_run_at"], claim_at)
        self.assertTrue(routines.grant(self.s, self.job))
        self.assertIsNone(routines.grant(self.s, {**self.job, "manual_run_prompt": "篡改"}))
        self.assertEqual(self.send(), "sent")

    def test_security_scan_and_registration_failure_do_not_leave_an_active_callback(self):
        actor = self.actor_for("webui")
        body = {"choices": [], "spec": {"prompt": "bad", "schedule": "5m"}}
        with self.assertRaisesRegex(ValueError, "Hermes"):
            routines.create_direct(self.s, actor, body, actor.turn)
        self.do_create.assert_not_called()
        body["spec"]["prompt"] = "ok"
        self.do_create.side_effect = ValueError("invalid time")
        with self.assertRaisesRegex(ValueError, "invalid time"):
            routines.create_direct(self.s, actor, body, actor.turn)
        self.assertIsNone(self.binding.get())
        self.do_create.side_effect = self._native_create
        routines.create_direct(self.s, actor, body, actor.turn)
        self.assertTrue(routines.owner_authorized(self.s, self.current))

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_each_native_target_and_explicit_failure_lane_has_its_own_operation(self):
        self.actor.source = "webui"
        self.job.update(deliver="wechat_native:研发同事,telegram:123,wechat_native:filehelper,wechat_native:other_wxid",
                        failure_deliver="wechat_native:filehelper,wechat_native")
        self.signed()
        self.assertEqual(self.job["deliver"], "wechat_native:other_wxid,telegram:123,wechat_native:filehelper")
        self.assertEqual(routines.authorized_targets(self.s, self.job), {"other_wxid", "filehelper"})
        self.assertTrue(routines.owner_authorized(self.s, self.job))
        for target, failure in (("other_wxid", False), ("filehelper", False), ("filehelper", True), ("owner", True)):
            self.assertEqual(self.send(target={**self.target, "chat_id": target}, for_failure=failure), "sent")
        operations = [call.kwargs["operation"] for call in self.dispatcher.call_args_list]
        self.assertEqual(len(set(operations)), 4)
        self.assertEqual(self.send(target={**self.target, "chat_id": "other_wxid"}, for_failure=True), "denied")
        self.job["deliver"] += ",wechat_native:wxid_intruder"
        self.assertIsNone(routines.grant(self.s, self.job))
        self.assertEqual(self.send(target={**self.target, "chat_id": "wxid_intruder"}), "denied")

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_authenticated_clock_or_prompt_edits_reseal_existing_and_legacy_grants(self):
        self.actor.source = "webui"
        for delivery in ("local", "wechat_native:other_wxid"):
            with self.subTest(delivery=delivery):
                job = {**self.job, "prompt": "按之前说的处理", "deliver": delivery}
                if delivery == "local":
                    old = [routines._TOOLS, ["other_wxid"]]
                    job[routines._TOOLS] = {"targets": old[1], "tag": routines._tag(self.s, self.own, old, job)}
                    self.assertTrue(routines.owner_authorized(self.s, job))
                else:
                    job[routines._AUTH] = routines._tag(self.s, self.own, "other_wxid", job)
                    self.assertTrue(routines.owner_authorized(self.s, job))
                    self.assertEqual(routines.authorized_targets(self.s, job), {"other_wxid"})
                for mutation in ({"schedule": {"kind": "interval", "minutes": 120}}, {"prompt": "新内容"}):
                    job.update(mutation)
                    self.assertIsNone(routines.grant(self.s, job))
                    routines.bind(job)
                    self.assertTrue(routines.owner_authorized(self.s, job))

    def test_third_party_requires_authenticated_creator_and_current_external_policy(self):
        self.job["deliver"] = "wechat_native:" + self.contact["id"]
        with self.assertRaises(ValueError):
            routines.bind(self.job)
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            self.actor.source = "group"
            with self.assertRaises(ValueError):
                routines.bind(self.job)
            with patch.object(native_service, "Service", return_value=self.s):
                routines.bind(self.job, dashboard=True)
            self.assertEqual(self.job["failure_deliver"], "local")
        self.target["chat_id"] = self.contact["id"]
        self.current = deepcopy(self.job)
        self.assertEqual(self.send(), "delivery_policy_disabled")
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="obsolete"):
            self.assertEqual(self.send(), "delivery_policy_unavailable")
        self.dispatcher.assert_not_called()
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            self.dispatcher.return_value = {"state": "denied", "code": "delivery_policy_changed"}
            self.assertEqual(self.send(), "delivery_policy_changed")

    def test_phone_lookup_failure_and_owner_drift_do_not_seal(self):
        candidate = self.contact["id"]
        self.job["deliver"] = "wechat_native:" + candidate
        with (patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"),
              patch.object(native_service, "Service", return_value=self.s)):
            self.address.side_effect = routines.PhoneError(0, "offline")
            with self.assertRaisesRegex(ValueError, "无法核实微信收件人"):
                routines.bind(self.job, dashboard=True)
            self.assertNotIn(routines._AUTH, self.job)

            def change_owner(_service, address):
                self.assertEqual(address, candidate)
                self.own = "another_owner"
                return [self.contact]

            self.address.side_effect = change_owner
            with self.assertRaises(ValueError):
                routines.bind(self.job, dashboard=True)
            self.assertNotIn(routines._AUTH, self.job)

    def test_phone_lookup_failure_before_send_is_offline(self):
        candidate = self.contact["id"]
        self.job["deliver"] = "wechat_native:" + candidate
        self.target["chat_id"] = candidate
        with (patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"),
              patch.object(native_service, "Service", return_value=self.s)):
            routines.bind(self.job, dashboard=True)
            self.current = deepcopy(self.job)
            self.address.side_effect = routines.PhoneError(0, "offline")
            self.assertEqual(self.send(), "offline")
        self.dispatcher.assert_not_called()

    def test_one_shot_completed_remains_eligible_until_queue_settled(self):
        self.signed()
        self.current.update(enabled=False, state="completed", repeat={"times": 1, "completed": 1})
        self.assertEqual(self.send(files=[("/tmp/native.png", False)]), "sent")
        kwargs = self.dispatcher.call_args.kwargs
        self.assertEqual(kwargs["target"], self.own)
        self.assertEqual(kwargs["source"], "cron")
        self.assertEqual(kwargs["media"], ["/tmp/native.png"])
        self.assertEqual(kwargs["operation"], f"routine-result-v2:{self.job_id}:{self.execution}:report:{self.own}")
        self.assertTrue(kwargs["live"]())
        self.queue_state = {"status": "sent"}
        self.assertEqual(self.send(), "denied")
        self.assertFalse(kwargs["live"]())

    def test_missing_or_edited_schedule_and_revocation_are_fail_closed(self):
        self.signed()
        mutations = ({"paused_at": "now"}, {"deliver": "wechat_native:filehelper"},
                     {"prompt": "替换已锁定任务"}, {"provider": "somewhere"},
                     {"repeat": {"times": 2}}, {routines._AUTH: "1" * 64})
        original = deepcopy(self.current)
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                self.current = {**original, **mutation}
                self.assertEqual(self.send(), "denied")
        self.current = None
        self.assertEqual(self.send(), "denied")
        self.current = original
        self.halt()
        self.assertEqual(self.send(), "denied")
        self.dispatcher.assert_not_called()

    def halt(self):
        self.adapter.halt.set()

    def test_wrong_target_binding_execution_and_forged_job(self):
        self.signed()
        self.assertEqual(self.send(target={**self.target, "chat_id": "filehelper"}), "denied")
        self.assertEqual(self.send(target={**self.target, "thread_id": "another"}), "denied")
        self.run["job_id"] = "c" * 12
        self.assertEqual(self.send(), "denied")
        self.run["job_id"] = self.job_id
        old = self.phone.binding
        self.phone.binding = {"account_id": "primary"}
        self.assertEqual(self.send(), "denied")
        self.phone.binding = old
        self.job["prompt"] = "替换"
        self.assertEqual(self.send(), "denied")
        self.dispatcher.assert_not_called()

    def test_unknown_propagates_and_operation_is_stable_for_reconciliation(self):
        self.signed()
        self.dispatcher.return_value = {"state": "unknown"}
        self.assertEqual(self.send(), "unknown")
        signature = self.dispatcher.call_args.kwargs["confirmation"]
        self.assertEqual(self.send(), "unknown")
        self.assertEqual(self.dispatcher.call_args.kwargs["confirmation"], signature)
        self.assertEqual(self.dispatcher.call_count, 2)

    def test_legacy_result_keeps_any_previous_receipt_across_an_upgrade(self):
        self.job[routines._AUTH] = routines._tag(self.s, self.own, self.own, self.job)
        self.current = deepcopy(self.job)
        self.assertEqual(self.send(), "sent")
        self.assertEqual(self.dispatcher.call_args.kwargs["operation"], f"{self.job_id}:{self.execution}")

    def test_transport_and_media_errors_survive_but_unverified_receipts_stay_unknown(self):
        self.signed()
        for code in ("invalid_media", "media_too_large", "transport", "unsupported_capability"):
            self.dispatcher.return_value = {"state": "failed", "code": code}
            self.assertEqual(self.send(), code)
            self.dispatcher.return_value = {"state": "unknown", "code": code}
            self.assertEqual(self.send(), "unknown")
        self.dispatcher.return_value = {"state": "failed", "code": "/private/file"}
        self.assertEqual(self.send(), "failed")

    def test_file_error_is_not_reported_as_missing_authority(self):
        self.signed()
        self.s.spool.snapshot.side_effect = FileNotFoundError()
        self.assertEqual(self.send(files=[("/missing.pdf", False)], force_document=True), "invalid_media")
        self.dispatcher.assert_not_called()


if __name__ == "__main__":
    unittest.main()
