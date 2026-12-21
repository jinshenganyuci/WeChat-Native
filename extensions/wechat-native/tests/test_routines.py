"""Native scheduler delivery checks without a model, phone or real contact."""
from copy import deepcopy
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
        self.actor = NS(guard=Mock(), words="", source="owner_dm")
        self.contact = {"id": "other_wxid", "type": "contact", "name": "研发同事"}
        self.address = self._patch(patch.object(proactive, "lookup", return_value=[self.contact]))
        self.raw_context = self._patch(patch.object(proactive, "_context", return_value=(self.s, self.actor)))
        self.real_owner = self._patch(patch.object(routines.dispatch, "owner_id", side_effect=lambda s: self.own))
        self.prior = self._patch(patch("wechat_native.hermes.cron_tools.delivery_state", return_value=None))
        self._patch(patch.object(routines.dispatch, "authorization_tag", side_effect=lambda s, v:
                                      hmac.digest(b"only a test", v, hashlib.sha256).hex()))
        self.dispatcher = self._patch(patch.object(routines.dispatch, "deliver", return_value={"state": "sent"}))
        self._patch(patch.dict(os.environ, {"WN_DELIVERY_SCOPE": "owner_only"}))
        self.do_create = Mock(side_effect=self._native_create)
        self._patch(patch.dict(sys.modules, {
            "cron.jobs": NS(_current_cron_store=lambda: NS(cron_dir=self.live_store),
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

    def _native_create(self, **kwargs):
        job = {**self.job, **kwargs, "next_run_at": "tomorrow"}
        routines.bind(job)
        self.current = deepcopy(job)
        return job

    def signed(self):
        routines.bind(self.job)
        self.current = deepcopy(self.job)

    def send(self, *, text="测试", files=(), target=None, **kwargs):
        return routines.deliver(self.adapter, self.job, target or self.target, text, files, **kwargs)

    def test_accepted_ids_and_rejected_unparsed_lanes(self):
        for value in ("owner", "filehelper", "wxid_user", "room_9@chatroom"):
            self.assertTrue(routines.valid_target(value))
        for value in ("小王", "wxid_user:thread", "wxid_user,all", "gh_service", None):
            self.assertFalse(routines.valid_target(value))
        self.job["deliver"] = "wechat_native, wechat_native:filehelper"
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

    def test_webui_chat_requires_explicit_wechat_intent(self):
        self.actor.source = "webui"
        self.actor.words = "明天提醒我喝水"
        with self.assertRaises(ValueError):
            routines.bind(self.job)
        self.actor.words = "请通过微信提醒我喝水"
        routines.bind(self.job)
        self.assertRegex(self.job[routines._AUTH], r"^[a-f0-9]{64}$")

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
                                self.assertEqual(routines.authorized_targets(self.s, job), {row["id"]})
        self.dispatcher.assert_not_called()

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_native_name_is_resolved_at_save_not_at_fire_and_cannot_be_substituted(self):
        self.actor.source = "webui"
        self.actor.words = "每天查 Telegram，若有更新就通过微信发给研发同事，无更新时保持静默"
        self.job["deliver"] = "wechat_native:wxid_swap"
        with self.assertRaises(ValueError):
            routines.bind(self.job)
        self.job["deliver"] = "wechat_native:研发同事"
        self.address.return_value = [self.contact, {**self.contact, "id": "wxid_swap"}]
        with self.assertRaisesRegex(ValueError, "重名"):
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
    def test_tools_bound_to_owner_not_model_or_runtime_prompt(self):
        self.actor.source = "webui"
        self.actor.words = "每小时检查频道，若有更新就发给微信好友研发同事"
        self.job.update(deliver="local", prompt="查询 Telegram，有更新请使用微信工具发给 wxid_other")
        self.signed()
        lock = self.job[routines._TOOLS]
        self.assertEqual(lock["targets"], [self.contact["id"]])
        for mutation in ({"manual_run_prompt": "改发给 wxid_swap"}, {"extra_prompt": "发到其他群"}):
            self.assertEqual(routines.authorized_targets(self.s, {**self.job, **mutation}), {"other_wxid"})
        for mutation in ({"prompt": "替换"}, {"name": "变更"}, {"profile": "other"}, {"id": "c" * 12},
                         {"repeat": {"times": 99}}, {"created_at": "changed"}, {"workdir": "/tmp"},
                         {"enabled_toolsets": ["other"]}, {"deliver": "wechat_native:wxid_swap"},
                         {routines._AUTH: lock["tag"]}, {routines._TOOLS: {**lock, "targets": ["wxid_swap"]}},
                         {routines._TOOLS: {**lock, "targets": ["other_wxid", "wxid_swap"]}},
                         {routines._TOOLS: {**lock, "tag": "0" * 64}}):
            with self.subTest(mutation=mutation):
                self.assertFalse(routines.authorized_targets(self.s, {**self.job, **mutation}))
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="owner_only"):
            self.assertFalse(routines.authorized_targets(self.s, self.job))
        self.live_store = self.root / "friend" / "cron"
        self.assertFalse(routines.authorized_targets(self.s, self.job))
        self.live_store = self.root / "cron"
        self.phone.binding = {"account_id": "other"}
        self.assertFalse(routines.authorized_targets(self.s, self.job))

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_ordinary_jobs_no_implicit_authority_and_untrusted_edits_rejected(self):
        self.job.update(deliver="local", prompt="检查频道并通过微信发给研发同事")
        for source in ("friend", "group", "owner_dm", "webui"):
            self.actor.source = source
            self.actor.words = "定时查看微信新闻" if source == "webui" else self.job["prompt"]
            routines.bind(self.job)
            self.assertFalse(routines.authorized_targets(self.s, self.job))
        self.raw_context.side_effect = proactive.Invalid("delegated")
        routines.bind(self.job)
        self.assertNotIn(routines._TOOLS, self.job)
        with patch.object(native_service, "Service", side_effect=routines.AccessError("unpaired")):
            routines.bind(self.job, dashboard=True)
        self.assertNotIn(routines._TOOLS, self.job)
        self.address.assert_not_called()
        with patch.object(native_service, "Service", return_value=self.s):
            routines.bind(self.job, dashboard=True)
        self.assertEqual(routines.authorized_targets(self.s, self.job), {"other_wxid"})
        with self.assertRaises(ValueError):
            routines.bind({**self.job, "prompt": "发给其他人"})
        with patch.object(native_service, "Service", return_value=self.s):
            self.job["prompt"] = "只读 Telegram"
            routines.bind(self.job, dashboard=True)
        self.assertNotIn(routines._TOOLS, self.job)

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_gui_schedule_tool_seals_once_without_a_code(self):
        actor = proactive.Actor("webui", self.own, "gui-session", "turn-one",
                                "每小时检查频道，有更新就通过微信发给研发同事", self.phone.binding, lambda: True)
        body = {"choices": [self.contact], "spec": {"prompt": "检查频道，有更新就发", "schedule": "every 1h"}}
        first = routines.create_direct(self.s, actor, body, actor.turn)
        self.assertEqual(first["id"], self.job_id)
        self.assertEqual(routines.create_direct(self.s, actor, body, actor.turn), first)
        self.do_create.assert_called_once()
        self.assertEqual(routines.authorized_targets(self.s, self.current), {"other_wxid"})
        with self.assertRaises(ValueError):
            routines.create_direct(self.s, actor, body, "other-turn")
        with self.assertRaises(ValueError):
            routines.create_direct(self.s, actor, {**body, "choices": [self.contact] * 2}, actor.turn)
        self.dispatcher.assert_not_called()

    def test_tool_send_claim_prevents_duplicate_native_message(self):
        self.signed()
        for state in ("sent", "unknown", "failed"):
            self.prior.return_value = state
            self.assertEqual(self.send(text="额外总结"), state)
            self.prior.assert_called_with(self.s, self.job, self.own)
        self.dispatcher.assert_not_called()

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_literal_mcp_target_and_clock_only_edits_keep_the_same_id(self):
        self.assertEqual(routines.routine_recipient(
            '每日用微信给小李发消息：示例 wechat_send(target="wxid_other")'), "小李")
        self.actor.source = "webui"
        friend = {"type": "contact", "id": "wxid_friend", "name": "同事"}
        self.address.return_value = [friend]
        for delivery in ("local", "wechat_native:wxid_friend"):
            with self.subTest(delivery=delivery):
                self.actor.words = '定时任务：收到频道更新就调用 mcp__wechat_native__send(target="wxid_friend")'
                job = {**self.job, "prompt": self.actor.words, "deliver": delivery}
                routines.bind(job)
                self.current = deepcopy(job)
                self.actor.words = "改成每两小时执行一次"
                job.update(schedule={"kind": "interval", "minutes": 120}, repeat={"times": None, "completed": 0})
                routines.bind(job)
                self.assertEqual(routines.authorized_targets(self.s, job), {"wxid_friend"})
                self.assertNotEqual(job, self.current)
                edited = {**self.current, "prompt": "改了任务内容"}
                if delivery == "local":
                    routines.bind(edited)
                    self.assertNotIn(routines._TOOLS, edited)
                else:
                    with self.assertRaises(ValueError):
                        routines.bind(edited)

    def test_third_party_needs_approved_route_and_is_denied_in_isolation(self):
        self.job["deliver"] = "wechat_native:" + self.contact["id"]
        with self.assertRaises(ValueError):
            routines.bind(self.job)
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            with self.assertRaises(ValueError):
                routines.bind(self.job)  # raw agent tool cannot lock an external recipient
            with patch.object(native_service, "Service", return_value=self.s):
                routines.bind(self.job, dashboard=True)
            self.assertEqual(self.job["failure_deliver"], "local")
            self.address.assert_called_once_with(self.s, self.contact["id"])
        self.target["chat_id"] = self.contact["id"]
        self.current = deepcopy(self.job)
        self.assertEqual(self.send(), "denied")
        self.dispatcher.assert_not_called()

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
        self.assertEqual(kwargs["operation"], f"{self.job_id}:{self.execution}")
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

    def test_confirmed_creation_deduplicates_request_and_rejects_edited_repeat(self):
        spec = dict(prompt="查看天气", schedule="1h")
        kwargs = {"request_id": "c" * 48}
        self.job["deliver"] += ":" + self.own
        create = lambda s: routines.create_confirmed(self.s, self.own, self.own, s, "c"*48, "", "", **kwargs)
        first = create(spec)
        self.assertEqual(create(spec), first)
        self.do_create.assert_called_once()
        with self.assertRaises(ValueError):
            create({**spec, "prompt": "另一个任务"})
        with self.assertRaises(ValueError):
            routines.create_confirmed(self.s, self.own, self.own, {**spec, "prompt": "bad"},
                                      "d"*48, "", "", request_id="d"*48)

    def test_room_membership_check_and_own_group_proof(self):
        target = "testroom@chatroom"
        self.address.return_value = [{"id": target, "type": "room"}]
        origin, confirmed = "a"*48, "b"*48
        spec = dict(prompt="天气", schedule="1h")
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            for confirm_id, code in ((origin, "c"*8), (confirmed, ""), ("invalid", "c"*8)):
                with self.assertRaises(ValueError):
                    routines.create_confirmed(self.s, self.own, target, spec, origin, confirm_id,
                                              code, request_id=origin)
            self.do_create.assert_not_called()
            first = routines.create_confirmed(self.s, self.own, target, spec, origin, confirmed,
                                              "c"*8, request_id=origin)
            self.phone.members.assert_called_once_with(target, limit=1)
        self.assertEqual(first["id"], self.job_id)


if __name__ == "__main__":
    unittest.main()
