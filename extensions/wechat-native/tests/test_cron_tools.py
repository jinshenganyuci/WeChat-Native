"""Background tool calls use a signed scheduler occurrence, never a live GUI turn."""
from copy import deepcopy
import hashlib
import hmac
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from wechat_native import dispatch, proactive, routines, service
from wechat_native.compat import native
from wechat_native.hermes import cron_tools
from wechat_native.outbound import Spool


class CronToolsTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.home / "workspace").mkdir()
        self.jid, self.eid = "a"*12, "b"*32
        self.identity = NS(profile="default", job_id=self.jid, execution_id=self.eid)
        self.execution = {"id": self.eid, "job_id": self.jid, "status": "running"}
        self.env = {"HERMES_CRON_SESSION": "1", "HERMES_SESSION_PROFILE": "default"}
        self.directory = {"wxid_friend": "小李", "555@chatroom": "日报群"}

        def contacts(q, **_):
            return {"items": [{"target": {"id": key, "type": "room" if key.endswith("@chatroom") else "contact"},
                               "nickname": name, "is_friend": True}
                              for key, name in self.directory.items() if q in (key, name)]}

        def members(room, q, **_):
            self.assertEqual(room, "555@chatroom")
            people = {"wxid_lin": "小林", "wxid_zhou": "小周"}
            return {"items": [{"target": {"id": key, "type": "contact"}, "nickname": name}
                              for key, name in people.items() if q in (key, name, "")]}

        phone = NS(binding={"installation_id": "test", "account_id": "bound", "binding_epoch": 1},
                   contacts=contacts, members=members, require_capability=Mock())
        self.service = NS(root=self.home, phone=phone, profiles=NS(root=self.home, path=lambda _: self.home),
                          access=NS(scope="test"), spool=Spool(self.home))
        self.enterContext(patch.object(service, "Service", return_value=self.service))
        self.enterContext(patch.dict("os.environ", WN_DELIVERY_SCOPE="confirmed"))
        self.enterContext(patch.object(dispatch, "owner_id", return_value="wxid_admin"))
        self.enterContext(patch.object(dispatch, "authorization_tag", side_effect=lambda s, v:
                                       hmac.digest(b"test only", v, hashlib.sha256).hex()))
        self.send = self.enterContext(patch.object(dispatch, "deliver", return_value={"state": "sent", "sent": 1}))
        self.gui = self.enterContext(patch.object(proactive, "_context", side_effect=AssertionError("no GUI")))
        self.enterContext(patch.dict(vars(native), {
            "bound_session_env": lambda key: self.env.get(key, ""),
            "current_execution": lambda: None,
            "get_hermes_home": lambda: self.home,
            "current_cron_execution": lambda: self.identity,
            "_current_cron_execution_job": lambda: self.snapshot,
            "_current_cron_store": lambda: NS(cron_dir=self.home / "cron"),
            "get_job": lambda jid: self.job if jid == self.jid else None,
            "get_execution": lambda eid: self.execution if eid == self.eid else None,
            "in_delegated_child": lambda **_: False, "is_delegated_child_context": lambda: False,
            "fork_origin": lambda: False, "cancel_requested": lambda *_: False,
            "JOB_DEFINITION_FIELDS": frozenset({"name", "prompt", "schedule", "deliver", "failure_deliver", "origin"}),
            "_normalize_job_record": dict, "_normalize_deliver_value": lambda val: val or "local",
            "validate_media_delivery_path": lambda path: path if Path(path).parent == self.home / "workspace" else None,
        }))
        self.sign("wxid_friend")

    def sign(self, target, *, route="local", room_id="", origin=None):
        self.job = dict(id=self.jid, execution_id=self.eid, name="频道更新", created_at="created",
                        enabled=True, state="scheduled", schedule={"kind": "interval", "minutes": 10},
                        prompt=f"检查 Telegram，有更新时通过微信发给 {target}，无更新时保持静默。",
                        deliver=route, origin=origin)
        if room_id:
            actor = proactive.Actor("owner_room", "wxid_admin", "thread", "event", self.service.phone.binding.copy(),
                                    lambda: True, room_id=room_id)
            routines.bind(self.job, request=(self.service, actor))
        else:
            routines.bind(self.job, dashboard=True)
        self.snapshot = deepcopy(self.job)

    def call(self, target="wxid_friend", **kwargs):
        return json.loads(proactive._tool({"action": "send", "target": target, "text": "频道更新", **kwargs}))

    def test_denied_send_is_recorded_even_if_a_model_then_returns_silent(self):
        self.snapshot["prompt"] = "changed after signing"
        with patch.object(native, "report_cron_failure") as failed:
            self.assertIn("error", self.call())
            failed.assert_called_once_with(self.eid, "任务授权或发送参数校验失败")
            self.assertIn("error", cron_tools.run({"action": "search", "target": "小李"}))
            failed.assert_called_once()
        self.send.assert_not_called()

    def test_partial_unknown_and_success_result_tracking(self):
        with patch.object(native, "report_cron_failure") as failed:
            for state in ("partial", "unknown", "sent"):
                with patch.object(proactive, "_run", return_value={"state": state, "message": "PRIVATE"}):
                    self.assertEqual(self.call()["state"], state)
            self.assertEqual(failed.call_count, 2)
            self.assertNotIn("PRIVATE", str(failed.call_args_list))

    def test_signed_friend_and_group_can_push_without_gui_or_code(self):
        for target, route in (("wxid_friend", "local"), ("555@chatroom", "wechat_native:555@chatroom")):
            with self.subTest(target=target):
                self.sign(target, route=route)
                result = cron_tools.run(dict(action="send", target=target, text="频道更新"))
                self.assertEqual(result.get("state"), "sent", result)
                self.assertEqual(self.send.call_args.kwargs["source"], "cron")
                self.assertEqual(self.send.call_args.kwargs["target"], target)
                self.assertTrue(self.send.call_args.kwargs["live"]())
                self.execution["status"] = "completed"
                self.assertFalse(self.send.call_args.kwargs["live"]())
                self.execution["status"] = "running"
                self.eid = "c"*32
                self.identity.execution_id = self.execution["id"] = self.eid
        self.gui.assert_not_called()

    def test_signed_room_tools_use_the_source_id_without_a_saved_contact(self):
        room = "555@chatroom"
        self.directory.pop(room)
        self.directory["777@chatroom"] = "开发群"
        self.env["HERMES_SESSION_CHAT_ID"] = "777@chatroom"
        for route in ("local", "wechat_native:current_room"):
            with self.subTest(route=route):
                self.send.reset_mock()
                with patch.object(self.service.phone, "contacts", side_effect=AssertionError("no name lookup")):
                    self.sign("值班同事", route=route, room_id=room)
                    self.assertEqual(routines.grant(self.service, self.snapshot).room_id, room)
                    for target in ("current_room", "本群", room):
                        people = cron_tools.run(dict(action="members", target=target))
                        self.assertEqual([m["id"] for m in people["items"]], ["wxid_lin", "wxid_zhou"])
                        result = self.call(target, members=["小林", "小周"])
                        self.assertEqual(result.get("state"), "sent", result)
                        sent = self.send.call_args.kwargs
                        self.assertEqual(sent["target"], room)
                        self.assertEqual(sent["source"], "cron")
                        self.assertEqual(list(sent["member_ids"]), ["wxid_lin", "wxid_zhou"])
                        self.assertEqual(sent["text"], "@小林\u2005@小周\u2005频道更新")
                        self.assertTrue(sent["live"]())
                    self.assertEqual(self.send.call_count, 3)
                    self.assertEqual(len({c.kwargs["operation"] for c in self.send.call_args_list}), 1)
                self.assertEqual(self.call(["小李", "开发群"], text="请跟进")["state"], "sent")
                self.assertEqual([c.kwargs["target"] for c in self.send.call_args_list[3:]],
                                 ["wxid_friend", "777@chatroom"])
        self.gui.assert_not_called()

    def test_room_must_survive_verification_in_both_the_snapshot_and_current_job(self):
        for route, key in (("local", routines._TOOLS), ("wechat_native:current_room", routines._AUTH)):
            self.sign("值班同事", route=route, room_id="555@chatroom")
            for record in (self.job[key], self.snapshot[key]):
                for value in ("777@chatroom", None):
                    with self.subTest(route=route, value=value), patch.dict(record):
                        if value:
                            record["room_id"] = value
                        else:
                            record.pop("room_id")
                        self.assertIn("error", self.call("current_room"))
                        self.assertIn("error", self.call("小李"))
        self.send.assert_not_called()

    def test_origin_route_prompt_and_session_cannot_supply_a_missing_room_grant(self):
        room = "555@chatroom"
        self.env["HERMES_SESSION_CHAT_ID"] = room
        self.directory.update({"wxid_alias": "current_room", "777@chatroom": "本群"})
        for route in ("local", "wechat_native:" + room):
            self.sign(room, route=route, origin={"platform": "wechat_native", "chat_id": room})
            self.assertEqual(routines.grant(self.service, self.snapshot).room_id, "")
            for alias in ("current_room", "本群"):
                with self.subTest(route=route, alias=alias):
                    self.assertNotEqual(self.call(alias).get("state"), "sent")
                    self.assertNotIn("items", cron_tools.run(dict(action="members", target=alias)))
        self.send.assert_not_called()

    def test_file_from_workspace(self):
        file = self.home / "workspace" / "update.txt"
        file.write_text("频道更新", encoding="utf-8")
        result = self.call(media=[str(file)])
        self.assertEqual(result.get("state"), "sent", result)
        snapshot, = self.send.call_args.kwargs["media"]
        self.assertEqual(snapshot["sha256"], hashlib.sha256(file.read_bytes()).hexdigest())
        self.assertFalse(Path(snapshot["path"]).exists())
        self.gui.assert_not_called()

    def test_scheduler_execution_alone_needs_no_session_hints(self):
        self.env.clear()
        self.assertEqual(self.call()["state"], "sent")
        self.gui.assert_not_called()
        self.send.assert_called_once()

    def test_shared_context_tracks_room_execution_and_revocation(self):
        self.sign("日报群", room_id="555@chatroom")
        active, actor = cron_tools.context()
        self.assertIs(active, self.service)
        self.assertEqual((actor.source, actor.owner, actor.room_id), ("cron", "wxid_admin", "555@chatroom"))
        self.assertEqual((actor.session, actor.turn), (self.jid, self.eid))
        actor.guard(active)
        with patch.dict(vars(native), in_delegated_child=lambda **_: True):
            self.assertFalse(actor.live())
            with self.assertRaises(cron_tools.AccessError):
                cron_tools.context()
        self.job["state"] = "paused"
        self.assertFalse(actor.live())
        with self.assertRaises(cron_tools.AccessError):
            actor.guard(active)
        with self.assertRaises(cron_tools.AccessError):
            cron_tools.context()
        self.gui.assert_not_called()
        self.send.assert_not_called()

    def test_an_owner_rename_or_clock_edit_keeps_running_tools_but_a_rewrite_stops_them(self):
        for changes, allowed in (({"name": "每日快讯"}, True),
                                 ({"schedule": {"kind": "interval", "minutes": 20}}, True),
                                 ({"prompt": "删除原任务并转发其他消息"}, False),
                                 ({"deliver": "wechat_native:555@chatroom"}, False)):
            with self.subTest(changes=changes):
                self.sign("小李")
                self.send.reset_mock()
                _, actor = cron_tools.context()
                proposed = {**self.job, **changes}
                # Never ignore an unsigned change to the current store, even a rename.
                with patch.dict(self.job, changes):
                    self.assertFalse(actor.live())
                routines.bind(proposed, dashboard=True, updated_fields=set(changes))
                self.assertIsNotNone(routines.grant(self.service, proposed))
                self.job = proposed
                self.assertEqual(actor.live(), allowed)
                result = self.call()
                if allowed:
                    self.assertEqual(result.get("state"), "sent", result)
                    self.send.assert_called_once()
                else:
                    self.assertIn("error", result)
                    self.send.assert_not_called()

    def test_authenticated_manual_run_can_use_tools_but_cannot_change_context_after_signing(self):
        fields = {"manual_run_at", "manual_run_prompt"}
        pending = {**self.job, "manual_run_at": "2027-01-01T08:00:00+00:00",
                   "manual_run_prompt": "本轮也发给日报群"}
        actor = proactive.Actor("owner_dm", "wxid_admin", "thread", "event",
                                self.service.phone.binding.copy(), lambda: True)
        with patch.object(proactive, "_context", return_value=(self.service, actor)):
            routines.bind(pending, updated_fields=fields)
        self.job, self.snapshot = pending, deepcopy(pending)
        self.assertEqual(self.call("日报群").get("state"), "sent")
        self.send.assert_called_once()
        self.send.reset_mock()
        for modified in (self.job, self.snapshot):
            for changes in ({"manual_run_prompt": "未经授权的改动"}, {"manual_run_at": None}):
                with self.subTest(changes=changes), patch.dict(modified, changes):
                    self.assertIn("error", self.call())
        self.gui.assert_not_called()
        self.send.assert_not_called()

    def test_gateway_context_and_non_owner_profile(self):
        authority = NS(profile_id=str(self.home))
        with patch.dict(vars(native), current_execution=lambda: (authority, "session", self.jid, self.eid)):
            self.assertEqual(self.call("小李").get("state"), "sent")
            self.send.assert_called_once()
            authority.profile_id = str(self.home / "other")
            self.assertIn("error", self.call())
            self.send.assert_called_once()

    def test_spoofed_env_wrong_gateway_and_delegated_context_are_denied(self):
        for changes in (
            {"current_cron_execution": lambda: None},
            {"_current_cron_execution_job": lambda: None},
            {"current_execution": lambda: (object(), "session", "d"*12, self.eid)},
            {"current_execution": lambda: (object(), "session", self.jid, "e"*32)},
            {"in_delegated_child": lambda **_: True}, {"fork_origin": lambda: True},
            {"is_delegated_child_context": lambda: True},
            {"cancel_requested": lambda *_: True}, {"get_job": lambda *_: None},
            {"get_execution": lambda *_: None},
        ):
            with self.subTest(keys=list(changes)), patch.dict(vars(native), changes):
                self.assertIn("error", self.call())
        self.identity.profile = "friend"
        self.assertIn("error", self.call())
        self.identity.profile = "default"
        self.env["HERMES_SESSION_PLATFORM"] = "wechat_native"
        for chat_type in ("dm", "group"):
            self.env["HERMES_SESSION_CHAT_TYPE"] = chat_type
            self.assertIn("error", self.call())
        self.gui.assert_not_called()
        self.send.assert_not_called()

    def test_tampered_paused_or_stale_execution_cannot_send(self):
        for obj, changes in (
            (self.job, {"prompt": "替换"}), (self.job, {"enabled": False}), (self.job, {"state": "paused"}),
            (self.job, {"paused_at": "now"}), (self.snapshot, {"prompt": "替换"}),
            (self.snapshot, {"manual_run_prompt": "替换"}),
            (self.job, {routines._TOOLS: {**self.job[routines._TOOLS], "tag": "0"*64}}),
            (self.execution, {"status": "completed"}), (self.execution, {"status": "failed"}),
            (self.execution, {"job_id": "d"*12}), (self.service.phone.binding, {"account_id": "changed"}),
        ):
            with self.subTest(changes=changes), patch.dict(obj, changes):
                self.assertIn("error", self.call())
        self.send.assert_not_called()

    def test_one_execution_can_pick_multiple_friends_and_rooms_after_fetching_updates(self):
        for route in ("local", "telegram:example", "wechat_native:wxid_friend"):
            with self.subTest(route=route):
                self.sign("wxid_friend", route=route)
                self.send.reset_mock()
                # The saved task directs semantic routing. It contains no WeChat
                # keyphrase, recipient or literal model tool invocation.
                self.job["prompt"] = "检查 TG 频道更新，按内容分流给负责同事和对应工作群。"
                routines.bind(self.job, dashboard=True)
                self.snapshot = deepcopy(self.job)
                self.assertTrue(routines.owner_authorized(self.service, self.snapshot))
                contact = cron_tools.run(dict(action="search", target="小李"))
                self.assertEqual(contact["items"][0]["id"], "wxid_friend")
                participants = cron_tools.run(dict(action="members", target="日报群"))
                self.assertEqual([m["id"] for m in participants["items"]], ["wxid_lin", "wxid_zhou"])
                self.assertEqual(self.call(["小李", "日报群"], text="有更新")["state"], "sent")
                self.assertEqual(self.call("日报群", members=["小林", "小周"], text="请查收")["state"], "sent")
                self.assertEqual(self.call("小李", text="已同步至工作群")["state"], "sent")
                args = [c.kwargs for c in self.send.call_args_list]
                self.assertEqual([a["target"] for a in args],
                                 ["wxid_friend", "555@chatroom", "555@chatroom", "wxid_friend"])
                self.assertEqual(list(args[2]["member_ids"]), ["wxid_lin", "wxid_zhou"])
                self.assertEqual(len({a["operation"] for a in args}), 4)
                self.assertTrue(all(a["source"] == "cron" and a["live"]() for a in args))
        self.gui.assert_not_called()

    def test_no_keyword_checks_and_unreadable_file_diagnostics(self):
        self.assertEqual(self.call(text="明天的更新，请继续")['state'], "sent")
        self.send.reset_mock()
        result = self.call(media=[str(self.home / "workspace" / "missing.txt")])
        self.assertNotEqual(result.get("state"), "sent")
        message = json.dumps(result, ensure_ascii=False)
        self.assertRegex(message, "文件|附件")
        self.assertNotIn(cron_tools._DENIED, message)
        self.send.assert_not_called()

    def test_unknown_and_former_contacts_are_not_sent_or_reported_as_authority_errors(self):
        self.directory.pop("wxid_friend")
        for target in ("wxid_unknown", "wxid_friend"):
            with self.subTest(target=target):
                result = self.call(target)
                self.assertNotEqual(result.get("state"), "sent")
                self.assertNotIn(cron_tools._DENIED, json.dumps(result, ensure_ascii=False))
        self.send.assert_not_called()

    def test_legacy_grants_keep_provenance_and_do_not_trust_a_forged_scope(self):
        self.sign("wxid_friend", route="wechat_native:wxid_friend")
        self.job[routines._AUTH] = routines._tag(self.service, "wxid_admin", "wxid_friend", self.job)
        self.snapshot = deepcopy(self.job)
        self.assertTrue(routines.owner_authorized(self.service, self.job))
        self.assertEqual(routines.authorized_targets(self.service, self.job), {"wxid_friend"})
        self.assertEqual(self.call("555@chatroom", members=["小林", "小周"])["state"], "sent")
        self.assertEqual(self.call(["wxid_friend", "555@chatroom"])["state"], "sent")
        self.assertEqual(self.send.call_count, 3)
        self.job["prompt"] = "被其他人修改"
        self.snapshot = deepcopy(self.job)
        self.assertIn("error", self.call("小李"))
        self.send.reset_mock()
        self.sign("wxid_friend")
        material = [routines._TOOLS, ["wxid_friend"]]
        tag = routines._tag(self.service, "wxid_admin", material, self.job)
        self.job[routines._TOOLS] = {"targets": ["wxid_friend"], "tag": tag}
        self.snapshot = deepcopy(self.job)
        self.assertTrue(routines.owner_authorized(self.service, self.job))
        self.assertEqual(self.call("555@chatroom")["state"], "sent")
        self.job[routines._TOOLS] = {"scope": "owner", "tag": tag}
        self.snapshot = deepcopy(self.job)
        self.assertIn("error", self.call("555@chatroom"))
        self.send.assert_called_once()

    def test_unsigned_tasks_and_schedule_recursion_are_rejected(self):
        self.assertIn("error", cron_tools.run({"action": "schedule", "prompt": "hello", "schedule": "5m"}))
        self.job.pop(routines._TOOLS)
        self.snapshot = deepcopy(self.job)
        for action in ("send", "search", "members"):
            self.assertIn("error", cron_tools.run({"action": action, "target": "wxid_friend", "text": "hello"}))
        self.send.assert_not_called()
