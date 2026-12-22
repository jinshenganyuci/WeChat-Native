"""The delivery boundary is paired to the live primary profile, not a model-supplied flag."""
from contextlib import contextmanager, closing
from datetime import datetime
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

    def test_tool_and_native_delivery_have_independent_durable_receipts(self):
        occurrence = "1" * 12 + ":" + "2" * 32
        args = dict(source="cron", confirmation="a" * 64, text="x" * 1900,
                    operation="tool:" + occurrence)
        first = self.send(**args)
        self.assertEqual(first["state"], "sent")
        self.assertGreater(first["parts"], 1)
        summary = dict(args, operation="report:" + occurrence, text="频道更新汇总")
        self.assertEqual(self.send(**summary)["state"], "sent")
        for request in (args, summary):
            replay = self.send(**request)
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["state"], "sent")
        self.assertEqual(len(self.sent), first["parts"] + 1)
        self.assertEqual(self.send(**dict(args, text="changed"))["state"], "conflict")
        self.assertEqual(len(self.sent), first["parts"] + 1)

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
            self.assertEqual(self.send(**args), {**first, "replayed": True})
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
            self.assertEqual(self.send(**{**args, "confirmation": ""})["state"], "denied")
            for update in ({"target": "wxid_target"}, {"member_id": "all"}, {"member_id": "filehelper"},
                           {"member_id": "wxid_one,wxid_two"}, {"member_id": None},
                           {"text": "@所有人\u2005测试"}, {"text": "@第一个@第二个\u2005正文"},
                           {"text": "@演示 测试"}, {"text": "@演示\u2005额外\u2005分隔"},
                           {"member_ids": ["wxid_member"]}, {"member_id": "", "member_ids": ["everyone"]}):
                with self.subTest(update=list(update)):
                    self.assertEqual(self.send(**{**args, **update})["code"], "invalid_mention")
            failed_file = self.send(**args, media=[Path("invalid")])
            self.assertEqual(failed_file["code"], "invalid_media")
            self.assertIn("附件", failed_file["message"])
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
        result = self.send()
        self.assertEqual(result["state"], "denied")
        self.assertIn("投递密钥", result["message"])
        self.key.unlink()
        self.assertIn("未找到", self.send()["message"])
        self.assertFalse(self.sent)

    def test_pending_friend_list_does_not_remove_the_committed_owner(self):
        self.s.access._pending = lambda db: True
        self.assertEqual(dispatch.owner_id(self.s), self.admin)
        self.assertEqual(self.send()["state"], "sent")
        self.s.access._row = lambda db: None
        self.assertEqual(self.send(operation="no-owner")["state"], "denied")
        self.assertEqual(len(self.sent), 1)

    def _owner_room(self):
        from test_pump import Device
        from wechat_native.hermes import owner_room
        from wechat_native.compat import native
        import threading

        room, event_id = "123@chatroom", "b" * 48
        event = Device().add(sender_id=self.admin, text="是 agi，打错了", mentions_self=True,
                             mentions_verified=True, native_mentions=["self"],
                             conversation={"type": "room", "id": room})
        event.update(binding=self.binding.copy(), event_id=event_id)
        ticket = NS(event=event, owner=True, profile="default", token="grant", chat=room, thread="thread")
        adapter = NS(service=self.s, halt=threading.Event(), _tickets={event_id: ticket})
        self.s.route = Mock(return_value=ticket.token)
        self.s.access.destination = Mock(return_value=("default", True))
        self.bound = {"HERMES_SESSION_" + k: v for k, v in {
            "PLATFORM": "wechat_native", "CHAT_TYPE": "group", "CHAT_ID": room, "USER_ID": self.admin,
            "ACTOR_ID": self.admin, "MESSAGE_ID": event_id, "THREAD_ID": ticket.thread}.items()}
        self.enterContext(patch.dict(vars(native), {"fork_origin": lambda: False}))
        self.addCleanup(owner_room.current.reset, owner_room.begin(adapter, ticket))
        return adapter, ticket

    def test_live_mention_is_scoped_to_one_owner_event_and_one_room(self):
        from wechat_native import proactive
        from wechat_native.hermes import favorites, owner_room
        from wechat_native.compat import native

        adapter, ticket = self._owner_room()
        self.assertFalse(favorites.owner_ticket(ticket))
        self.assertIsNone(favorites._SCOPE.get())
        service, actor = proactive._context()
        actor.guard(service)
        self.assertEqual((actor.source, actor.room_id), ("owner_room", ticket.chat))
        for ref in ("current_room", "本群", ticket.chat):
            result = proactive._request(service, actor, {"action": "search", "target": ref})
            self.assertEqual([row["id"] for row in result["items"]], [ticket.chat])

        def denied():
            self.assertFalse(actor.live())
            with self.assertRaises(AccessError):
                actor.guard(service)
            with self.assertRaises(AccessError):
                dispatch.owner_id(service)

        for field in (*self.bound, "HERMES_SESSION_PROFILE", "HERMES_CRON_SESSION"):
            with self.subTest(field=field), patch.dict(self.bound, {field: "other"}):
                denied()
        for field, value in (("mentions_verified", False), ("mentions_self", False),
                             ("mentions_all", True), ("native_mentions", []),
                             ("sender_id", "someone"), ("direction", "outgoing")):
            with self.subTest(field=field), patch.dict(ticket.event["data"], {field: value}):
                denied()
        with patch.dict(ticket.event, occurred_at="2001-01-01T00:00:00+00:00"):
            denied()
        with patch.dict(self.phone.binding, binding_epoch=4):
            denied()
        with patch.dict(vars(native), {"fork_origin": lambda: "fork"}):
            denied()
        with patch.dict(adapter._tickets, {}, clear=True):
            denied()
        self.delegated = True
        denied()
        self.delegated = False
        with patch.object(service, "route", return_value=None):
            denied()
        with patch.object(service.access, "destination", return_value=("other", False)):
            denied()
        marker = owner_room.current.set(None)
        try:
            denied()
        finally:
            owner_room.current.reset(marker)
        adapter.halt.set()
        denied()
        self.assertFalse(self.sent)

    def test_current_room_tool_replies_have_real_receipts_and_no_cross_chat_transport(self):
        from wechat_native import proactive

        _, ticket = self._owner_room()
        service, actor = proactive._context()
        self.phone.submit = Mock(return_value=self.receipt("room-message", "sent"))
        args = dict(action="send", target="current_room", text="更新", request_id="release")
        for ref in ("current_room", "本群", ticket.chat):
            result = proactive._request(service, actor, {**args, "target": ref})
            self.assertEqual(result["state"], "sent")
        self.phone.submit.assert_called_once()
        sent = self.phone.submit.call_args.args[1]
        self.assertEqual(sent["target"], ticket.event["data"]["conversation"])
        self.assertEqual(sent["reply_to_event_id"], ticket.event["event_id"])
        self.assertNotIn("delivery", sent)
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            for kw in (dict(event_id="b" * 48, target="other@chatroom"), dict(event_id="a" * 48),
                       dict(event_id="b" * 48, member_id="wxid_member"), dict(source="webui"),
                       dict(source="cron", confirmation="e" * 64)):
                payload = dict(target=ticket.chat, source="owner_room", operation="forged", live=actor.live)
                payload.update(kw)
                self.assertEqual(self.send(**payload)["state"], "denied")
        self.phone.submit.assert_called_once()
        self.assertFalse(self.sent)

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_authenticated_room_uses_signed_actions_for_all_destinations_and_native_mentions(self):
        _, ticket = self._owner_room()
        self.phone.submit_delivery = Mock(wraps=self.phone.submit_delivery)
        self.phone.submit = Mock(side_effect=AssertionError("must not use the ordinary reply transport"))
        proof = dict(source="owner_room", event_id=ticket.event["event_id"], confirmation="c" * 64)
        for target in (self.admin, "filehelper", "wxid_friend", "new@chatroom", ticket.chat):
            args = {**proof, "target": target, "operation": "room-" + target}
            if target.endswith("@chatroom"):
                args.update(member_ids=["wxid_first", "wxid_second"], text="@甲\u2005@乙\u2005请查收")
            result = self.send(**args)
            self.assertEqual(result["state"], "sent", result)
            self.assertTrue(self.send(**args)["replayed"])
            attempt = self.phone.submit_delivery.call_args
            self.assertEqual(attempt.kwargs["channel"], "owner_room")
            self.assertEqual(attempt.kwargs["origin_event_id"], ticket.event["event_id"])
            self.assertEqual(attempt.kwargs["confirmation"], proof["confirmation"])
            self.assertNotIn("reply_to_event_id", attempt.args[1])
            self.assertEqual(attempt.args[1]["target"]["id"], target)
        self.assertEqual(len(self.sent), 5)
        checks = [call.args for call in self.phone.require_capability.call_args_list]
        self.assertEqual(checks.count(("owner_room_direct", "send")), 5)
        self.assertEqual(checks.count(("room_mention", "send")), 2)

    @patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")
    def test_owner_room_cannot_borrow_a_different_event_or_use_an_old_phone_for_direct_send(self):
        args = dict(source="owner_room", target="wxid_friend", event_id="b"*48, confirmation="e"*64)
        self.assertEqual(self.send(**args)["state"], "denied")
        self._owner_room()
        for change in ({"event_id": "c"*48}, {"confirmation": "b"*48 + ":12345678"},
                       {"confirmation": ""}, {"source": "owner_dm"}):
            self.assertEqual(self.send(**{**args, **change})["state"], "denied")
        self.phone.require_capability.side_effect = PhoneError(422, "unsupported_capability")
        result = self.send(**args)
        self.assertEqual(result["code"], "unsupported_room_direct")
        self.assertIn("升级手机端", result["message"])
        self.assertFalse(self.sent)

    def test_replay_and_changed_tail_rejected_across_processes(self):
        text = "标题\n" + "测试🍵文本。" * 680 + "\n代码"
        result = self.send(text=text)
        self.assertEqual(result["state"], "sent")
        self.assertGreater(result["sent"], 1)
        self.assertEqual("".join(req["content"]["text"] for _, req, _ in self.sent), text)
        for n, (_, req, _) in enumerate(self.sent[1:], 1):
            self.assertEqual(req["depends_on_action_id"], f"act-{n}")
        self.assertEqual(self.send(text=text), {**result, "replayed": True})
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

    def test_long_transfer_gets_a_fresh_phone_deadline_for_each_action(self):
        path = self.home / "large.bin"
        path.write_bytes(b"payload")
        with patch.object(dispatch.time, "time", return_value=1800000000) as clock:
            def transfer(*args, sha256, cancelled, **kwargs):
                clock.return_value += 7200
                self.assertFalse(cancelled())
                return dict(type="file", sha256=sha256, media_id="original")

            submit = self.phone.submit_delivery

            def send_part(key, request, **proof):
                self.assertEqual(datetime.fromisoformat(request["deadline"]).timestamp(), clock.return_value + 600)
                clock.return_value += 45
                return submit(key, request, **proof)

            self.phone.upload_media.side_effect = transfer
            self.phone.submit_delivery = send_part
            self.assertEqual(self.send(media=[path])["sent"], 2)
            self.assertTrue(self.send(media=[path])["replayed"])
        self.assertEqual(len(self.sent), 2)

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

    def test_batch_signature_matches_daemon_and_commits_order(self):
        body = {"binding": self.binding, "deadline": "2027-01-15T08:00:00+00:00",
                "delivery": dict(channel="cron", owner_id=self.admin, confirmation="b" * 64),
                "target": dict(type="room", id="123@chatroom"), "offline_policy": "reject",
                "content": dict(type="mention", member_ids=["wxid_sample", "wxid_other"],
                                text="@演示\u2005@另一人\u2005测试\nhello")}
        secret = bytes([161]) * 32
        sig = _delivery_signature(secret, "mention-1", body)
        self.assertEqual(sig, "5e1fd67b22f3a95db3545935722b7d6c24540a32d2697e30b81340e581b907fa")
        body["delivery"].update(channel="owner_room", origin_event_id="a" * 48)
        sig = _delivery_signature(secret, "mention-1", body)
        self.assertEqual(sig, "8e16494e57fc3b07eb0d61e2b3daaea4b2abb5c504e451f424832e5fd47623f3")
        body["content"]["member_ids"].reverse()
        self.assertNotEqual(sig, _delivery_signature(secret, "mention-1", body))

    def test_cron_native_batch_attachment_and_same_occurrence_followup(self):
        path = self.home / "更新文件.sh"
        path.write_bytes(b"fixture")
        self.phone.upload_media.return_value = dict(type="file", media_id="media",
                                                    sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        args = dict(source="cron", target="123@chatroom", member_ids=["wxid_a", "wxid_b"],
                    text="@甲\u2005@乙\u2005TG 有更新", confirmation="c" * 64, media=[path])
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            first = self.send(**args)
            self.assertEqual((first["state"], first["sent"], first["mention_mode"]), ("sent", 2, "batch"))
            self.assertEqual(self.sent[0][1]["content"], dict(type="mention", text=args["text"],
                                                            member_ids=args["member_ids"]))
            self.assertEqual(self.sent[0][1]["offline_policy"], "reject")
            self.assertEqual(self.sent[1][1]["content"]["type"], "file")
            self.assertEqual(self.sent[1][1]["depends_on_action_id"], "act-1")
            self.assertEqual(self.sent[1][1]["offline_policy"], "queue_until_deadline")
            self.assertEqual(self.send(**args), {**first, "replayed": True})
            self.assertEqual(self.send(**dict(args, member_ids=args["member_ids"][::-1]))["state"], "conflict")
            for target, op in (("123@chatroom", "note"), ("456@chatroom", "another"), ("wxid_friend", "dm")):
                follow = dict(source="cron", target=target, text="请查看文件", confirmation="d" * 64, operation=op)
                self.assertEqual(self.send(**follow)["state"], "sent")
                self.assertTrue(self.send(**follow)["replayed"])
        self.assertEqual(len(self.sent), 5)
        self.assertEqual(len({k for k, _, _ in self.sent}), 5)
        self.assertTrue(all(channel == "cron" for _, _, channel in self.sent))
        self.phone.upload_media.assert_called_once()
        self.assertIn("room_mention_cron", [entry.args[0] for entry in self.phone.require_capability.call_args_list])

    def test_old_phone_preserves_native_mentions_one_per_recipient_and_replays_original_shape(self):
        def old(kind, direction, **kw):
            if kind != "room_mention":
                raise PhoneError(422, "unsupported_capability")

        self.phone.require_capability.side_effect = old
        args = dict(target="123@chatroom", member_ids=["wxid_a", "wxid_b"],
                    text="@甲\u2005@乙\u2005更新", confirmation="b" * 64)
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            first = self.send(**args)
            self.assertEqual(first["mention_mode"], "individual")
            self.assertEqual(first["sent"], 2)
            self.assertEqual([r["content"] for _, r, _ in self.sent], [
                dict(type="mention", member_id="wxid_a", text="@甲\u2005更新"),
                dict(type="mention", member_id="wxid_b", text="@乙\u2005更新")])
            self.assertEqual(self.sent[1][1]["depends_on_action_id"], "act-1")
            cron = self.send(**args, source="cron")
            self.assertEqual(cron["code"], "unsupported_cron_mention")
            self.assertIn("升级", cron["message"])
            empty = self.send(target="123@chatroom", member_id="wxid_a", text="@甲\u2005",
                              operation="only-at", confirmation="b" * 64)
            self.assertEqual(empty["code"], "unsupported_empty_mention")
            self.phone.require_capability.side_effect = AssertionError("replay must not renegotiate")
            self.assertEqual(self.send(**args), {**first, "replayed": True})
        self.assertEqual(len(self.sent), 2)

    def test_mention_only_and_long_native_mentions_are_lossless(self):
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            for idx, (count, body) in enumerate(((1, ""), (2, ""), (1, "🐼消息" * 4000),
                                                 (520, "一个新版本"), (4, "长" * 7997))):
                start = len(self.sent)
                members = [f"wxid_{i:0123d}" for i in range(count)]
                text = "".join(f"@用户{i}\u2005" for i in range(count)) + body
                call = self.send(source="cron", target="123@chatroom", member_ids=members, text=text,
                                 operation=f"test-{idx}", confirmation="a" * 64)
                self.assertEqual(call["state"], "sent", call)
                requests = [req for _, req, _ in self.sent[start:]]
                self.assertTrue(all(len(json.dumps(req, ensure_ascii=False).encode()) < 64000 for req in requests))
                content = [req["content"] for req in requests]
                self.assertTrue(all(len(c["text"]) <= 8000 for c in content))
                self.assertEqual("".join(c["text"] for c in content), text)
                self.assertEqual([uid for c in content if c["type"] == "mention"
                                  for uid in c.get("member_ids", [c.get("member_id")])], members)
                self.assertEqual(call["sent"], len(content))

    def test_same_owner_event_can_issue_independent_operations_only_on_supported_phone(self):
        args = dict(target="123@chatroom", source="owner_dm", event_id="a" * 48, confirmation="b" * 64)
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            self.phone.require_capability.side_effect = PhoneError(422, "unsupported_capability")
            self.assertEqual(self.send(**args)["code"], "unsupported_dm_direct")
            self.assertFalse(self.sent)
            self.phone.require_capability.side_effect = None
            for op in ("a", "b"):
                send = dict(args, text="操作" + op, operation=op)
                self.assertEqual(self.send(**send)["state"], "sent")
                self.assertTrue(self.send(**send)["replayed"])
            self.assertEqual(len(self.sent), 2)
            self.assertEqual(self.send(**dict(args, event_id=""))["state"], "denied")

    def test_real_failure_and_transport_uncertainty_are_distinct_and_durable(self):
        self.phone.submit_delivery = Mock(side_effect=PhoneError(422, "invalid_content"))
        for i in range(2):
            result = self.send()
            self.assertEqual((result["state"], result["code"]), ("failed", "invalid_content"))
            self.assertEqual(bool(result.get("replayed")), i == 1)
        self.phone.submit_delivery.side_effect = PhoneError(0, "transport")
        lost = self.send(operation="lost", timeout=0.01)
        self.assertEqual((lost["state"], lost["code"]), ("unknown", "transport"))
        self.assertIn("勿重复", lost["message"])
        self.phone.submit_delivery.side_effect = None
        self.phone.submit_delivery.return_value = dict(self.receipt("act", "failed"), reason_code="pre_submit_failed")
        failed = self.send(operation="before")
        self.assertEqual((failed["state"], failed["code"]), ("failed", "pre_submit_failed"))
        self.assertEqual(self.phone.submit_delivery.call_count, 3)
        self.assertNotIn("权限", failed["message"])

    def test_partial_batch_keeps_failure_position_and_never_posts_the_tail(self):
        self.phone.submit_delivery = Mock(side_effect=[self.receipt("a", "sent"),
            dict(self.receipt("b", "failed"), reason_code="private-raw-detail")])
        for _ in range(2):
            result = self.send(text="x" * 4100)
            self.assertEqual((result["state"], result["sent"], result["parts"]), ("failed", 1, 3))
            self.assertNotIn("private-raw-detail", str(result))
        self.assertEqual(self.phone.submit_delivery.call_count, 2)

    def test_rejected_before_admission_is_retryable_without_repeating_the_prefix(self):
        for http, code in ((429, "queue_full"), (503, "wechat_not_ready"),
                           (507, "insufficient_storage"), (429, "media_cache_full")):
            self.phone.submit_delivery = Mock(side_effect=[self.receipt("first", "sent"),
                                                          PhoneError(http, code), self.receipt("last", "sent")])
            args = dict(operation=code, text="x" * 1900)
            result = self.send(**args)
            self.assertEqual((result["state"], result["code"], result["sent"]), ("failed", code, 1))
            self.assertTrue(result["retryable"])
            if code == "media_cache_full":
                self.assertIn("缓存", result["message"])
                self.assertNotIn("存储空间不足", result["message"])
            self.assertEqual(self.send(**dict(args, text="改正文"))["state"], "conflict")
            self.assertEqual(self.send(**args)["sent"], 2)
            self.assertTrue(self.send(**args)["replayed"])
            calls = self.phone.submit_delivery.call_args_list
            self.assertEqual(len(calls), 3)
            self.assertNotEqual(calls[0].args[0], calls[1].args[0])
            self.assertEqual(calls[1].args[0], calls[2].args[0])
            self.assertEqual(calls[2].args[1]["depends_on_action_id"], "first")

    def test_uncertain_server_error_does_not_grant_a_new_attempt(self):
        for status, code in ((503, "service_not_ready"), (409, "binding_mismatch")):
            self.phone.submit_delivery = Mock(side_effect=PhoneError(status, code))
            for _ in range(2):
                self.assertEqual(self.send(operation=code, timeout=.01)["state"], "unknown")
            self.phone.submit_delivery.assert_called_once()

    def test_unsubmitted_file_can_restage_an_expired_phone_handle(self):
        path = self.home / "report.txt"
        path.write_bytes(b"report")
        attempts = []

        def upload(path, kind, filename, **kw):
            attempts.append(kw["upload_id"])
            if len(attempts) == 1:
                kw["checkpoint"]("old")
                raise PhoneError(0, "transport")
            if len(attempts) == 2:
                raise PhoneError(410, "not_found")
            kw["checkpoint"]("new")
            return dict(type=kind, sha256=kw["sha256"], media_id="media")

        self.phone.upload_media.side_effect = upload
        self.assertEqual(self.send(media=[path], text="")["code"], "transport")
        self.assertFalse(self.sent)
        self.assertEqual(self.send(media=[path], text="")["state"], "sent")
        self.assertEqual(attempts, [None, "old", None])
        self.assertEqual(len(self.sent), 1)

    def test_phone_directory_failures_have_specific_receipts(self):
        for code, detail in (("room_member_changed", "群成员"), ("not_a_friend", "好友"),
                             ("directory_unavailable", "核实")):
            self.phone.submit_delivery = Mock(return_value=dict(self.receipt("a", "cancelled"), reason_code=code))
            result = self.send(operation=code)
            self.assertEqual(result["code"], code)
            self.assertIn(detail, result["message"])
            self.assertEqual(self.send(operation=code)["state"], "failed")
            self.phone.submit_delivery.assert_called_once()

    def test_unresolved_first_post_does_not_upload_tail_again_until_reconciled(self):
        path = self.home / "report.txt"
        path.write_bytes(b"report")
        self.phone.upload_media.return_value = dict(type="file", sha256=hashlib.sha256(b"report").hexdigest(),
                                                    media_id="media")
        self.phone.submit_delivery = Mock(side_effect=PhoneError(0, "transport"))
        for _ in range(2):
            result = self.send(media=[path], timeout=0.02)
            self.assertEqual(result["state"], "unknown")
        self.phone.submit_delivery.assert_called_once()
        self.phone.upload_media.assert_called_once()
        self.phone.by_key.return_value = self.receipt("first", "sent")
        self.phone.submit_delivery.side_effect = None
        self.phone.submit_delivery.return_value = self.receipt("tail", "sent")
        result = self.send(media=[path], timeout=0.02)
        self.assertEqual((result["state"], result["sent"]), ("sent", 2))
        self.assertNotIn("replayed", result)
        self.assertEqual(self.phone.submit_delivery.call_count, 2)
        self.assertEqual(self.phone.submit_delivery.call_args.args[1]["depends_on_action_id"], "first")

    def test_multiple_files_and_followup_wait_for_each_receipt(self):
        files = [self.home / f"attachment-{n}.txt" for n in range(12)]
        for path in files:
            path.write_bytes(path.name.encode())

        def upload(path, kind, filename, **kw):
            return dict(type=kind, sha256=kw["sha256"], media_id=filename)

        self.phone.upload_media.side_effect = upload
        with patch.object(dispatch.time, "monotonic", return_value=1) as clock:
            submit = self.phone.submit_delivery

            def acknowledge(*args, **kwargs):
                clock.return_value += 4
                return submit(*args, **kwargs)

            self.phone.submit_delivery = acknowledge
            result = self.send(media=files, text="")
            self.assertEqual((result["state"], result["sent"]), ("sent", len(files)))
            self.assertEqual([req["content"]["media_id"] for _, req, _ in self.sent], [f.name for f in files])
            self.assertEqual(self.send(operation="followup", text="刚才的文件请查收")["state"], "sent")
            self.assertEqual(self.sent[-1][1]["content"]["text"], "刚才的文件请查收")
        self.assertEqual(len(self.sent), 13)
