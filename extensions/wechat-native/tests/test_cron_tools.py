"""Background tool calls use a signed scheduler occurrence, never a live GUI turn."""
from copy import deepcopy
import hashlib
import hmac
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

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

        phone = NS(binding={"installation_id": "test", "account_id": "bound", "binding_epoch": 1},
                   contacts=contacts, members=lambda *a, **kw: {"items": []})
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
            "JOB_DEFINITION_FIELDS": frozenset({"name", "prompt", "schedule", "deliver", "failure_deliver"}),
            "_normalize_job_record": dict, "_normalize_deliver_value": lambda val: val or "local",
            "validate_media_delivery_path": lambda path: path if Path(path).parent == self.home / "workspace" else None,
        }))
        self.sign("wxid_friend")

    def sign(self, target, *, route="local"):
        self.job = dict(id=self.jid, execution_id=self.eid, name="频道更新", created_at="created",
                        enabled=True, state="scheduled", schedule={"kind": "interval", "minutes": 10},
                        prompt=f"检查 Telegram，有更新时通过微信发给 {target}，无更新时保持静默。", deliver=route)
        routines.bind(self.job, dashboard=True)
        self.snapshot = deepcopy(self.job)

    def call(self, target="wxid_friend", **kwargs):
        return json.loads(proactive._tool({"action": "send", "target": target, "text": "频道更新", **kwargs}))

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

    def test_gateway_context_and_no_updates(self):
        authority = NS(profile_id=str(self.home))
        with patch.dict(vars(native), current_execution=lambda: (authority, "session", self.jid, self.eid)):
            self.assertEqual(self.call(text="[SILENT]").get("state"), "silent")
            self.send.assert_not_called()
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

    def test_model_cannot_redirect_to_another_user_or_group_or_former_friend(self):
        for target in ("555@chatroom", "wxid_admin", "filehelper", "wxid_unknown"):
            with self.subTest(target=target):
                self.assertIn("error", self.call(target))
        self.directory.pop("wxid_friend")
        self.assertIn("error", self.call())
        self.send.assert_not_called()
