"""The delivery boundary is paired to the live primary profile, not a model-supplied flag."""
from contextlib import contextmanager, closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from wechat_native import dispatch
from wechat_native.access import AccessError
from wechat_native.outbound import Spool
from wechat_native.phone import Phone, PhoneError, _delivery_signature


class DispatchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.device, self.state, self.home = [root / n for n in ("device", "state", "home")]
        for directory in (self.device, self.state, self.home):
            directory.mkdir(mode=0o700)
        self.key = self.device / "delivery.key"
        self.key.write_text(os.urandom(32).hex())
        self.key.chmod(0o600)
        self.binding = dict(ledger_id="ledger", installation_id="install", account_id="account", binding_epoch=3)
        self.sent = []
        self.admin = "wxid_owner"
        self.request = dict(target=self.admin, source="webui", text="测试", operation="op1", live=lambda: True)

        def submit(key, request, **proof):
            self.sent.append((key, request, proof["channel"]))
            return self.receipt(f"act-{len(self.sent)}", "sent")

        self.phone = NS(binding=self.binding, submit_delivery=submit, by_key=Mock(return_value=None),
                        reconcile=Mock(), upload_media=Mock(), require_capability=Mock())
        profiles = NS(root=self.home, path=lambda name: self.home, identity=lambda name, **kw: "default-id")
        grant = dict(wxid=self.admin, profile="default", identity="default-id")

        @contextmanager
        def reader():
            yield None

        access = NS(path=self.state / "grants.sqlite", scope="test", phone=self.phone, _db=reader,
                    _pending=lambda db: False, _row=lambda db: grant)
        self.s = NS(profiles=profiles, phone=self.phone, access=access, root=self.state, spool=Spool(self.state))
        self.bound = {}
        self.active = self.home
        self.delegated = False
        self.enterContext(patch.dict(os.environ, WN_DEVICE=str(self.device), WN_OWNER_HOME=str(self.home),
                                     WN_STATE=str(self.state), WN_DELIVERY_SCOPE="owner_only"))
        self.enterContext(patch.dict(sys.modules, {
            "agent.delegation_context": NS(is_delegated_child_context=lambda: self.delegated),
            "gateway.session_context": NS(bound_session_env=lambda name: self.bound.get(name, "")),
            "hermes_constants": NS(get_hermes_home=lambda: self.active, get_process_hermes_home=lambda: self.home),
        }))

    def receipt(self, action, state):
        return dict(binding=self.binding, action_id=action, state=state)

    def send(self, **kw):
        return dispatch.deliver(self.s, **{**self.request, **kw})

    def test_signed_tool_and_native_delivery_share_durable_occurrence_receipts(self):
        from wechat_native.hermes.cron_tools import delivery_state

        job = {"id": "1" * 12, "execution_id": "2" * 32}
        args = dict(source="cron", confirmation="a" * 64, cron_tool=True, text="x" * 1900,
                    operation=job["id"] + ":" + job["execution_id"])
        self.assertIsNone(delivery_state(self.s, job, self.admin))
        result = self.send(**args)
        self.assertEqual(result["state"], "sent")
        self.assertGreater(result["parts"], 1)
        self.assertEqual(delivery_state(self.s, job, self.admin), "sent")
        self.assertIsNone(delivery_state(self.s, job, "different@chatroom"))
        self.assertIsNone(delivery_state(self.s, dict(job, execution_id="3" * 32), self.admin))
        self.assertEqual(self.send(**args)["state"], "sent")
        self.assertEqual(len(self.sent), result["parts"])
        self.assertEqual(self.send(**dict(args, text="changed"))["state"], "conflict")
        with closing(sqlite3.connect(self.state / "dispatch.sqlite")) as db:
            for last, expected in (("unknown", "unknown"), ("failed", "failed"), ("sent", "sent")):
                with db:
                    db.execute("UPDATE wn_dispatch SET state=? WHERE idem=?", (last, self.sent[-1][0]))
                self.assertEqual(delivery_state(self.s, job, self.admin), expected)
        # An ordinary native dispatch must not create a synthetic tool claim.
        other = dict(job, execution_id="4" * 32)
        self.assertEqual(self.send(**dict(args, operation=job["id"] + ":" + other["execution_id"],
                                          cron_tool=False))["state"], "sent")
        self.assertIsNone(delivery_state(self.s, other, self.admin))

    def test_daemon_interop_and_proof_binds_payload(self):
        # Same public test vector as the daemon; these are not pairing keys.
        body = {"binding": self.binding, "deadline": "2027-01-15T08:00:00+00:00",
                "delivery": dict(channel="cron", owner_id=self.admin, confirmation="b" * 64),
                "target": dict(type="room", id="123@chatroom"), "offline_policy": "queue_until_deadline",
                "content": dict(type="text", text="测试\nhello")}
        key = bytes([161]) * 32
        sig = _delivery_signature(key, "part-1", body)
        self.assertEqual(sig, "5b4f1f39db05bb6863e893ec9f748ebbfdbb910024099f96996a5ff9a5e6d7a9")
        self.assertNotEqual(sig, _delivery_signature(key, "part-2", body))
        p = Phone.__new__(Phone)
        p._binding = self.binding
        p.submit = Mock()
        request = {k: v for k, v in body.items() if k != "delivery"}
        p.submit_delivery("part-1", dict(request, action="send"), channel="cron",
                          owner_id=self.admin, origin_event_id="", confirmation="b" * 64, secret=key)
        self.assertEqual(p.submit.call_args.args[1]["delivery"], dict(body["delivery"], signature=sig))
        body["content"]["text"] += "x"
        self.assertNotEqual(sig, _delivery_signature(key, "part-1", body))

    def test_default_deny_and_confirmation_required(self):
        room, event = "123@chatroom", "a" * 48
        confirmed = dict(target=room, source="owner_dm", event_id=event, confirmation="e" * 48 + ":12345678")
        for kw in ({"target": "friend"}, {"target": room}, confirmed, {"source": "cron"},
                   {"source": "owner_dm"}, {"source": "webui", "event_id": event}):
            self.assertEqual(self.send(**kw)["state"], "denied")
        os.environ["WN_DELIVERY_SCOPE"] = "confirmed"
        for proof in ("", event + ":12345678", "f" * 48, "f" * 48 + ":not-a-code"):
            self.assertEqual(self.send(**{**confirmed, "confirmation": proof})["state"], "denied")
        self.assertEqual(self.send(target="friend")["state"], "denied")
        self.assertFalse(self.sent)
        self.assertEqual(self.send(**confirmed)["state"], "sent")
        self.assertEqual(self.sent[0][1]["target"], {"id": room, "type": "room"})
        self.assertEqual(self.send(source="cron", target=room, confirmation="9" * 64)["state"], "sent")
        self.assertEqual(self.send(source="webui", target="alice", confirmation="c" * 64)["state"], "sent")

    def test_daemon_mention_signature_binds_member_and_text(self):
        body = {"binding": self.binding, "deadline": "2027-01-15T08:00:00+00:00",
                "delivery": dict(channel="webui", owner_id=self.admin, confirmation="b" * 64),
                "target": dict(type="room", id="123@chatroom"), "offline_policy": "reject",
                "content": dict(type="mention", member_id="wxid_sample", text="@演示\u2005测试\nhello")}
        secret = bytes([161]) * 32
        signature = _delivery_signature(secret, "part-1", body)
        self.assertEqual(signature, "28272ffb00536644d0d3585805390d01cdf7251b9dd733fba05322c624bc5bca")
        for field, change in (("member_id", "wxid_wrong"), ("text", "@别人\u2005测试\nhello")):
            changed = {**body, "content": {**body["content"], field: change}}
            self.assertNotEqual(signature, _delivery_signature(secret, "part-1", changed))

    def test_confirmed_mention_is_one_room_action_and_payload_is_locked(self):
        text = "@演示\u2005" + "文" * 4200
        args = dict(target="123@chatroom", member_id="wxid_member", text=text, confirmation="b" * 64)
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            first = self.send(**args)
            self.assertEqual(first, {"state": "sent", "sent": 1, "parts": 1, "action_id": "act-1"})
            self.assertEqual(self.send(**args), first)
            for update in ({"member_id": "wxid_other"}, {"text": text + "改"}, {"member_id": ""}):
                self.assertEqual(self.send(**{**args, **update})["state"], "conflict")
        self.phone.require_capability.assert_called_once_with("room_mention", "send", timeout=2)
        self.phone.upload_media.assert_not_called()
        self.assertEqual(len(self.sent), 1)
        _, request, channel = self.sent[0]
        self.assertEqual(channel, "webui")
        self.assertEqual(request["target"], {"id": "123@chatroom", "type": "room"})
        self.assertEqual(request["content"], {"type": "mention", "member_id": "wxid_member", "text": text})
        self.assertEqual(request["offline_policy"], "reject")
        self.assertNotIn("depends_on_action_id", request)

    def test_mention_does_not_send_from_wrong_source_target_or_payload(self):
        args = dict(target="123@chatroom", member_id="wxid_member", text="@演示\u2005测试", confirmation="b" * 64)
        self.assertEqual(self.send(**args)["state"], "denied")
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            for update in ({"confirmation": ""}, {"source": "cron"}, {"target": "wxid_target"},
                           {"media": [Path("invalid")]}, {"member_id": "all"}, {"member_id": "filehelper"},
                           {"member_id": "wxid_one,wxid_two"}, {"member_id": None},
                           {"text": "@所有人\u2005测试"}, {"text": "@第一个@第二个\u2005正文"},
                           {"text": "@演示 测试"}, {"text": "@演示\u2005 "},
                           {"text": "@演示\u2005额外\u2005分隔"}, {"text": "@演示\u2005" + "文" * 8000}):
                with self.subTest(update=list(update)):
                    self.assertEqual(self.send(**{**args, **update})["state"], "denied")
        self.assertFalse(self.sent)
        self.phone.require_capability.assert_not_called()
        self.phone.upload_media.assert_not_called()

    def test_mention_capability_must_be_fresh_before_post_but_replay_only_probes(self):
        args = dict(target="123@chatroom", member_id="wxid_member", text="@演示\u2005测试", source="owner_dm",
                    event_id="a" * 48, confirmation="e" * 48 + ":12345678", timeout=0.05)
        self.phone.require_capability.side_effect = PhoneError(422, "unsupported_capability")
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            self.assertEqual(self.send(**args)["code"], "unsupported_capability")
            self.assertFalse(self.sent)
            self.phone.require_capability.side_effect = None
            self.phone.submit_delivery = Mock(side_effect=PhoneError(0, "transport"))
            self.assertEqual(self.send(**args)["state"], "unknown")
            self.phone.require_capability.side_effect = PhoneError(503, "not_ready")
            self.assertEqual(self.send(**args)["state"], "unknown")
            self.phone.by_key.return_value = self.receipt("act", "sent")
            self.assertEqual(self.send(**args)["state"], "sent")
        self.assertEqual(self.phone.require_capability.call_count, 2)
        self.phone.submit_delivery.assert_called_once()
        self.assertEqual(self.phone.submit_delivery.call_args.kwargs["channel"], "owner_dm")

    def test_denies_named_profile_group_delegation_and_world_readable_key(self):
        self.active = self.home / "profiles" / "alice"
        with self.assertRaises(AccessError):
            dispatch.authorization_tag(self.s, b"cron")
        self.assertEqual(self.send()["state"], "denied")
        self.active = self.home
        self.bound["HERMES_SESSION_PROFILE"] = "alice"
        self.assertEqual(self.send()["state"], "denied")
        self.bound = {"HERMES_SESSION_PLATFORM": "wechat_native", "HERMES_SESSION_USER_ID": self.admin,
                      "HERMES_SESSION_CHAT_TYPE": "room", "HERMES_SESSION_CHAT_ID": "123@chatroom"}
        self.assertEqual(self.send()["state"], "denied")
        self.bound.clear()
        self.delegated = True
        self.assertEqual(self.send()["state"], "denied")
        self.delegated = False
        self.key.chmod(0o644)
        self.assertEqual(self.send()["state"], "denied")
        self.assertFalse(self.sent)

    def test_replay_and_changed_tail_rejected_across_processes(self):
        text = "标题\n" + "测试🍵文本。" * 680 + "\n代码"
        result = self.send(text=text)
        self.assertEqual(result["state"], "sent")
        self.assertGreater(result["sent"], 1)
        self.assertEqual("".join(req["content"]["text"] for _, req, _ in self.sent), text)
        for n, (_, req, _) in enumerate(self.sent[1:], 1):
            self.assertEqual(req["depends_on_action_id"], f"act-{n}")
        self.assertEqual(self.send(text=text), result)
        self.assertEqual(self.send(text=text + "!")["state"], "conflict")
        self.assertEqual(self.send(target="filehelper", text=text)["state"], "conflict")
        self.assertEqual(len(self.sent), result["sent"])
        with closing(sqlite3.connect(self.state / "dispatch.sqlite")) as db:
            rows = db.execute("select * from wn_dispatch").fetchall()
            self.assertNotIn("标题", repr(rows))
            self.assertNotIn(self.admin, repr(rows))

    def test_lost_post_and_404_are_only_reconciled(self):
        self.phone.submit_delivery = Mock(side_effect=PhoneError(0, "transport"))
        for _ in range(2):
            self.assertEqual(self.send(timeout=.05)["state"], "unknown")
        self.phone.submit_delivery.assert_called_once()
        self.phone.by_key.return_value = self.receipt("act", "unknown")
        self.phone.reconcile.return_value = self.receipt("act", "sent")
        with closing(sqlite3.connect(self.state / "dispatch.sqlite")) as db:
            db.execute("UPDATE wn_dispatch SET due=0")
            db.commit()
        self.assertEqual(dispatch.reconcile_pending(self.s), 1)
        self.assertEqual(self.send()["state"], "sent")
        self.phone.reconcile.assert_called_once_with("act")
        self.phone.submit_delivery.assert_called_once()

    def test_replaced_action_or_binding_cannot_authorize_next_part(self):
        self.phone.submit_delivery = Mock(return_value=self.receipt("act", "queued"))
        self.phone.by_key.return_value = self.receipt("wrong", "sent")
        self.assertEqual(self.send(text="x" * 1900, timeout=.05)["state"], "unknown")
        self.phone.by_key.return_value = dict(self.receipt("act", "sent"), binding={})
        self.assertEqual(self.send(text="x" * 1900, timeout=.05)["state"], "unknown")
        self.phone.submit_delivery.assert_called_once()

    def test_file_snapshot_recheck_and_checkpoint(self):
        file = self.home / "workspace" / "样例 文件.txt"
        file.parent.mkdir()
        file.write_bytes(b"hello")
        file.chmod(0o600)
        part = self.s.spool.snapshot(file, self.home, True)

        def upload(path, kind, filename, **kw):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != kw["sha256"]:
                raise PhoneError(0, "invalid_media")
            if not kw["upload_id"]:
                kw["checkpoint"]("upload")
                raise PhoneError(0, "transport")
            self.assertEqual(kw["upload_id"], "upload")
            return dict(type=kind, sha256=digest, media_id="media")

        self.phone.upload_media = upload
        self.assertEqual(self.send(media=[part], target="filehelper")["state"], "failed")
        self.assertFalse(self.sent)
        self.assertEqual(self.send(media=[part], target="filehelper")["state"], "sent")
        self.assertEqual([req["content"]["type"] for _, req, _ in self.sent], ["text", "file"])
        Path(part["path"]).write_bytes(b"changed")
        self.assertEqual(self.send(operation="different", media=[part], target="filehelper")["state"], "failed")
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(Path(part["path"]).exists())

    def test_approved_original_can_arrive_as_file_only_once(self):
        path = self.home / "旅行.mp4"
        path.write_bytes(b"\x00\x00\x00\x10ftypisom" + bytes(4))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.phone.upload_media.return_value = dict(type="file", sha256=digest, media_id="media")
        args = dict(media=[path], text="", target="friend", confirmation="f" * 64)
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            for _ in range(2):
                self.assertEqual(self.send(**args)["state"], "sent")
        self.phone.upload_media.assert_called_once()
        self.assertEqual(self.phone.upload_media.call_args.args[1], "video")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][1]["content"], self.phone.upload_media.return_value)

    def test_transfer_time_does_not_spend_the_receipt_budget(self):
        path = self.home / "large.bin"
        path.write_bytes(b"payload")
        with patch.object(dispatch.time, "monotonic", return_value=100) as clock:
            def transfer(*args, sha256, cancelled, **kwargs):
                clock.return_value += 45
                self.assertFalse(cancelled())
                return dict(type="file", sha256=sha256, media_id="original")
            self.phone.upload_media.side_effect = transfer
            self.assertEqual(self.send(media=[path], text="")["state"], "sent")
        self.assertEqual(len(self.sent), 1)

    def test_role_revoked_before_post_and_unapproved_path(self):
        for path in (self.key, self.state / "grants.sqlite", self.home / "wechat-native-private/credentials.json"):
            path.parent.mkdir(exist_ok=True)
            if not path.exists():
                path.write_text("private fixture")
            self.assertEqual(self.send(media=[path])["state"], "failed")
        self.phone.upload_media.assert_not_called()
        count = iter([True, True, False])
        self.assertEqual(self.send(live=lambda: next(count))["state"], "denied")
        self.assertFalse(self.sent)
