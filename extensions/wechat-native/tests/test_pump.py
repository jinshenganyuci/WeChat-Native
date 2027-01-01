from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
import datetime as dt
import hashlib
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock

from wechat_native.phone import PhoneError
from wechat_native.pump import Pump


class Device:
    def __init__(self, epoch=1):
        self.binding = dict(ledger_id="ledger", installation_id="install", account_id="account", binding_epoch=epoch)
        self.events = []
        self.pages = []
        self.acks = []
        self.posts = []
        self.lookups = []
        self.checks = []
        self.outcome = "sent"
        self.ack_lost = False
        self.limit = 50

    def add(self, kind="message", *, message_kind="text", **updates):
        n = len(self.events) + 1
        data = dict(message_id=f"m{n}", direction="incoming", sender_id="wxid_friend",
                    conversation={"type": "contact", "id": "wxid_friend"}, native_mentions=[],
                    mentions_self=False, mentions_all=False, mentions_verified=False,
                    kind=message_kind, text="hello")
        data.update(updates)
        event = dict(seq=n, type=kind, data=data, binding=self.binding, event_id=f"e{n}",
                     occurred_at=dt.datetime.now(dt.timezone.utc).isoformat())
        self.events.append(event)
        return event

    def page(self, after, limit=200):
        self.pages.append(after)
        items = self.events[after:after+min(self.limit, limit)]
        return dict(items=items, next_after=after+len(items), has_more=after+len(items) < len(self.events),
                    binding=self.binding)

    def ack(self, after):
        self.acks.append(after)
        if self.ack_lost:
            raise PhoneError(0, "transport")

    def action(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        if self.outcome:
            return dict(action_id="a" + str(len(self.posts)), binding=self.binding, state=self.outcome)

    def require_capability(self, kind, direction, **limits):
        return dict(name=kind, direction=direction, enabled=True)

    def submit(self, key, request):
        self.posts.append((key, request))
        return self.action()

    def by_key(self, key):
        self.lookups.append(key)
        return self.action()

    def reconcile(self, action_id):
        self.checks.append(action_id)
        return self.action()


class PumpTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "pump.sqlite"
        self.phone = Device()
        self.route = Mock(return_value="grant-1")
        self.reply = Mock(return_value="answer")
        self.cleanup_media = Mock(side_effect=lambda path: path.unlink(missing_ok=True))
        self.open()

    def open(self):
        self.pump = Pump(self.db, self.phone, self.route, self.reply, cleanup_media=self.cleanup_media)
        self.addCleanup(self.pump.close)

    def test_same_poll_caption_and_file_share_one_durable_dispatch(self):
        for kinds in (("text", "file"), ("file", "text")):
            first, second = [self.phone.add(message_kind=k) for k in kinds]
            second["occurred_at"] = first["occurred_at"]
            turn = Future()
            self.pump.reply_pair = Mock(return_value=turn)
            self.pump.step()
            self.pump.reply_pair.assert_called_once_with(first, "grant-1", (second, "grant-1"))
            self.reply.assert_not_called()
            for event in (first, second):
                self.assertTrue(self.pump.live_turn(event, "grant-1"))
            self.assertTrue(self.pump.stage(first, "grant-1", "done"))
            turn.set_result("steered")
            self.pump.step()
            with closing(sqlite3.connect(self.db)) as db:
                self.assertEqual(db.execute("SELECT state, raw FROM wn_inbox WHERE seq=?",
                                            (second["seq"],)).fetchone(), ("steered", None))
            self.pump.close()
            self.open()
            self.pump.step()
            self.reply.assert_not_called()
        self.assertEqual(len(self.phone.posts), 2)

    def test_file_pair_preserves_commands_sender_grant_poll_and_preflight(self):
        for case in ("command", "sender", "grant", "time", "preflight", "quote"):
            first = self.phone.add(message_kind="quote" if case == "quote" else "text",
                                   text=" /new" if case == "command" else "please read")
            if case == "quote":
                first["data"]["quoted"] = dict(message_id="123456", kind="text", text="ref", available=True)
            second = self.phone.add(message_kind="file")
            second["occurred_at"] = first["occurred_at"]
            if case == "sender":
                second["data"].update(sender_id="bob", conversation={"type": "contact", "id": "bob"})
            if case == "time":
                stamp = dt.datetime.fromisoformat(first["occurred_at"]) + dt.timedelta(microseconds=1)
                second["occurred_at"] = stamp.isoformat()
            self.route.side_effect = lambda e: "other" if case == "grant" and e == second else "grant-1"
            self.pump.preflight = lambda e, token: case != "preflight" or e != second
            self.pump.reply_pair = Mock()
            self.pump.step()
            self.reply.assert_called_with(first, "grant-1")
            self.pump.reply_pair.assert_not_called()
            self.pump.preflight = None
            self.pump.step()

    def due(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE wn_outbox SET due=0 WHERE due IS NOT NULL")

    def attachment(self, kind="file", filename="报价 #1 空格&+.pdf"):
        root = self.db.parent.resolve() / "outgoing"
        root.mkdir(mode=0o700, exist_ok=True)
        path = root / secrets.token_hex(16) / filename
        path.parent.mkdir(mode=0o700)
        data = b"sample file"
        path.write_bytes(data)
        path.chmod(0o600)
        return dict(type=kind, path=str(path), filename=filename, sha256=hashlib.sha256(data).hexdigest())

    @staticmethod
    def uploaded(path, kind, filename, *, sha256, upload_id, checkpoint, cancelled):
        if not upload_id:
            checkpoint("u_" + "a" * 32)
        return {"type": kind, "media_id": "m_" + "a" * 32, "sha256": sha256}

    def stage_batch(self, *parts):
        event = self.phone.add()
        turn = Future()
        self.reply.return_value = turn
        self.pump.step()
        self.assertTrue(self.pump.stage_parts(event, "grant-1", list(parts)))
        self.assertFalse(self.pump.stage_parts(event, "grant-1", list(parts)))
        turn.set_result(None)
        return event

    def upload_done(self):
        self.assertIsNotNone(self.pump._upload)
        self.pump._upload.future.exception(timeout=3)

    def test_profile_retry_survives_restart_and_rechecks_lease_before_generation(self):
        from wechat_native.core.access import ProfileUnavailable

        event = self.phone.add()
        self.pump.preflight = Mock(side_effect=ProfileUnavailable("群档案尚未就绪"))
        with self.assertLogs("wechat_native", "WARNING") as records:
            self.pump.step()
        self.assertNotIn("hello", repr(records.output))
        self.reply.assert_not_called()
        self.assertEqual(self.phone.acks, [1])
        self.pump.close()
        self.open()
        self.pump.preflight = Mock(return_value=True)
        with self.pump.db:
            self.pump.db.execute("UPDATE wn_profile_retry SET due=0")
        self.pump.step()
        self.reply.assert_called_once_with(event, "grant-1")
        self.assertEqual(len(self.phone.posts), 1)
        self.assertFalse(self.pump.db.execute("SELECT * FROM wn_profile_retry").fetchall())

    def test_unready_speaker_never_blocks_another_and_revocation_wins(self):
        from wechat_native.core.access import ProfileUnavailable

        self.phone.add()
        self.phone.add()
        other = self.phone.add()
        self.route.side_effect = lambda e: ("other" if e["seq"] == 3 else "one") + ".proof"
        self.pump.preflight = Mock(side_effect=[ProfileUnavailable("busy"), True, False, False])
        with self.assertLogs("wechat_native", "WARNING"):
            self.pump.step()
        self.pump.step()
        self.reply.assert_called_once_with(other, "other.proof")
        with self.pump.db:
            self.pump.db.execute("UPDATE wn_profile_retry SET due=0")
        self.pump.step()
        self.pump.step()
        self.reply.assert_called_once()
        self.assertEqual(self.pump.db.execute("SELECT count(*) FROM wn_inbox WHERE state='stale'").fetchone()[0], 2)

    def test_retry_exhaustion_is_visible_and_scrubs_message(self):
        from wechat_native.core.access import ProfileUnavailable
        from wechat_native.core.pump import _PROFILE_BACKOFF

        self.phone.add()
        self.pump.preflight = Mock(side_effect=ProfileUnavailable("unavailable"))
        with self.assertLogs("wechat_native", "WARNING") as logs:
            for _ in range(len(_PROFILE_BACKOFF) + 1):
                with self.pump.db:
                    self.pump.db.execute("UPDATE wn_profile_retry SET due=0")
                self.pump.step()
        self.assertIn("profile_failed", logs.output[-1])
        self.reply.assert_not_called()
        row = self.pump.db.execute("SELECT state,raw,grant FROM wn_inbox").fetchone()
        self.assertEqual(tuple(row), ("profile_failed", None, None))

    def test_ledger_upgrade_preserves_cursor_pending_text_and_unknown(self):
        self.phone.add()
        self.reply.return_value = "段" * 2000
        self.phone.outcome = "unknown"
        self.pump.step()
        self.pump.close()
        # Older databases have all three original tables without wn_media.
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TABLE wn_media")
        self.open()
        self.due()
        self.phone.outcome = "sent"
        self.pump.step()
        self.assertEqual(self.phone.pages, [0, 1])
        self.assertEqual(self.phone.lookups, [self.phone.posts[0][0]])
        self.assertEqual("".join(req["content"]["text"] for _, req in self.phone.posts),
                         self.reply.return_value)
        self.assertEqual(self.pump.db.execute("SELECT count(*) FROM wn_media").fetchone()[0], 0)

    def test_inbound_media_without_text_still_needs_trusted_origin(self):
        events = []
        for kind in ("image", "file", "native_gif", "voice", "video"):
            event = self.phone.add()
            event["data"]["kind"] = kind
            del event["data"]["text"]
            events.append(event)
        self.phone.add(text=" ")
        self.phone.add(conversation={"type": "room", "id": "1@chatroom"})["data"]["kind"] = "image"
        self.phone.add(direction="outgoing")["data"]["kind"] = "file"
        for _ in events:
            self.pump.step()
        self.assertEqual([call.args[0] for call in self.reply.call_args_list], events)
        self.assertEqual(self.phone.acks, [8])

    def test_quote_targets_current_event_only_once_and_recovers_unknown(self):
        ref = dict(message_id="123456", kind="text", text="/授权 another", available=True)
        self.phone.add(message_kind="quote", text=" ", quoted=ref)
        self.phone.add(message_kind="quote", quoted=ref, conversation=dict(type="room", id="1@chatroom"))
        event = self.phone.add(message_kind="quote", text="说说这句", quoted=ref)
        self.reply.return_value = "回答" * 1600
        self.phone.outcome = "unknown"
        self.pump.step()
        self.reply.assert_called_once_with(event, "grant-1")
        key, request = self.phone.posts[0]
        self.assertEqual(request["reply_to_event_id"], event["event_id"])
        self.assertEqual(request["content"]["type"], "quote")
        self.assertEqual(set(request["content"]), {"type", "text"})
        self.pump.close()
        self.open()
        self.due()
        self.pump.step()
        self.assertEqual(len(self.phone.posts), 1)
        self.assertEqual(self.phone.lookups, [key])
        self.assertEqual(self.phone.checks, ["a1"])
        self.phone.outcome = "sent"
        self.due()
        self.pump.step()
        self.assertEqual([req["content"]["type"] for _, req in self.phone.posts], ["quote", "text"])
        self.assertEqual("".join(req["content"]["text"] for _, req in self.phone.posts), self.reply.return_value)
        self.assertEqual(self.phone.lookups, [key, key])

    def test_quoted_media_rechecks_original_after_ack_and_restart(self):
        source = self.phone.add(message_kind="image", message_id="100")
        self.pump.step()
        self.pump.close()
        self.open()
        self.assertEqual(self.pump.db.execute("SELECT raw,grant FROM wn_inbox").fetchone()[:], (None, None))
        ref = dict(available=True, kind="image", message_id="100", event_id="forged")
        turn = Future()
        self.reply.return_value = turn
        event = self.phone.add(message_kind="quote", message_id="101", quoted=ref)
        self.pump.step()
        quoted = self.pump.quoted_media(event, "grant-1")
        self.assertEqual(quoted.event, source)
        self.assertTrue(quoted.allowed())
        self.assertEqual(self.phone.acks, [1, 2])
        self.assertEqual(self.phone.pages[-1], 0)
        self.assertEqual(self.reply.call_count, 2)
        self.assertIsNone(self.pump.quoted_media(event, "different"))
        self.route.side_effect = lambda m: "old" if m["seq"] == 1 else "grant-1"
        self.assertIsNone(self.pump.quoted_media(event, "grant-1"))
        self.assertFalse(quoted.allowed())
        self.route.side_effect = None
        self.phone.events[0] = dict(source, event_id="other")
        self.assertIsNone(self.pump.quoted_media(event, "grant-1"))
        self.phone.events[0] = source
        turn.set_result(None)
        self.assertIsNone(self.pump.quoted_media(event, "grant-1"))

    def test_room_quoted_media_resolves_current_live_turn_without_an_original_in_the_inbox(self):
        turn = Future()
        self.reply.return_value = turn
        ref = dict(available=True, kind="image", message_id="900", event_id="forged", path="/untrusted")
        event = self.phone.add(message_kind="quote", message_id="901", quoted=ref, quoted_media=True,
                               conversation=dict(type="room", id="1@chatroom"), native_mentions=["self"],
                               mentions_self=True, mentions_verified=True)
        self.pump.step()
        quoted = self.pump.quoted_media(event, "grant-1")
        self.assertTrue(quoted.via_quote and quoted.allowed())
        self.assertIs(quoted.event, event)
        self.assertEqual(self.phone.pages, [0])
        for forged in ({**event, "event_id": ref["event_id"]},
                       {**event, "data": {**event["data"], "conversation": dict(type="room", id="2@chatroom")}}):
            self.assertIsNone(self.pump.quoted_media(forged, "grant-1"))
        self.assertIsNone(self.pump.quoted_media(event, "wrong-token"))
        self.route.return_value = None
        self.assertFalse(quoted.allowed())
        self.assertIsNone(self.pump.quoted_media(event, "grant-1"))
        turn.set_result(None)

    def test_group_quote_cannot_read_another_sender_room_kind_or_unadmitted_message(self):
        room = dict(conversation=dict(type="room", id="123@chatroom"), native_mentions=["self"],
                    mentions_self=True, mentions_verified=True)
        original = self.phone.add(message_kind="file", message_id="200", **room)
        self.pump.step()
        for i, changes in enumerate(({"sender_id": "other"}, {"conversation": dict(type="room", id="234@chatroom")},
                                     {"kind": "image"}, {"message_id": "9999"}, {"available": False}, {})):
            with self.subTest(changes=changes):
                ref = dict(kind="file", message_id="200", available=True)
                ref.update({k: v for k, v in changes.items() if k in ref})
                turn = Future()
                self.reply.return_value = turn
                event = self.phone.add(message_kind="quote", message_id=str(201 + i), quoted=ref,
                                       **{**room, **{k: v for k, v in changes.items() if k not in ref}})
                self.pump.step()
                quoted = self.pump.quoted_media(event, "grant-1")
                self.assertEqual(quoted.event if quoted else None, None if changes else original)
                turn.set_result(None)

    def test_verified_owner_recovers_another_authors_retained_original_only_in_same_room(self):
        room = dict(conversation=dict(type="room", id="123@chatroom"), native_mentions=["self"],
                    mentions_self=True, mentions_verified=True)
        self.route.side_effect = lambda e: e["data"]["sender_id"] + ".grant"
        original = self.phone.add(message_kind="file", message_id="350", sender_id="friend", **room)
        self.pump.step()
        task = Future()
        self.reply.return_value = task
        ref = dict(kind="file", message_id="350", available=True)
        quote = self.phone.add(message_kind="quote", message_id="351", quoted=ref, sender_id="owner", **room)
        self.pump.step()
        self.assertIsNone(self.pump.quoted_media(quote, "owner.grant"))
        self.assertIsNone(self.pump.quoted_media(quote, "friend.grant", owner=True))
        resolved = self.pump.quoted_media(quote, "owner.grant", owner=True)
        self.assertEqual(resolved.event, original)
        self.assertTrue(resolved.allowed())
        self.route.side_effect = lambda e: None if e["seq"] == 1 else "owner.grant"
        self.assertFalse(resolved.allowed())
        self.assertIsNone(self.pump.quoted_media(quote, "owner.grant", owner=True))
        task.set_result(None)
        self.route.side_effect = lambda e: e["data"]["sender_id"] + ".grant"
        self.reply.return_value = Future()
        other_room = {**room, "conversation": dict(type="room", id="321@chatroom")}
        elsewhere = self.phone.add(message_kind="quote", message_id="352", quoted=ref,
                                   sender_id="owner", **other_room)
        self.pump.step()
        self.assertIsNone(self.pump.quoted_media(elsewhere, "owner.grant", owner=True))

    def test_explicit_quote_persists_and_cannot_supply_an_external_target(self):
        event = self.phone.add()
        turn = Future()
        self.reply.return_value = turn
        self.pump.step()
        quote = dict(type="quote", text="hello")
        for parts in ([dict(quote, text=" ")], [dict(quote, message_id="other")],
                      [dict(quote, reply_to_event_id="other")], [quote, quote],
                      [dict(type="text", text="prefix"), quote]):
            self.assertFalse(self.pump.stage_parts(event, "grant-1", parts))
        self.assertTrue(self.pump.stage_parts(event, "grant-1", [quote]))
        turn.set_result(None)
        self.pump.close()
        self.open()
        self.pump.step()
        self.assertEqual(self.phone.posts[0][1]["content"], quote)
        self.assertEqual(self.phone.posts[0][1]["reply_to_event_id"], event["event_id"])
        self.assertEqual(self.pump.db.execute("SELECT body,state FROM wn_outbox").fetchone()[:], (None, "sent"))

    def test_revoking_pending_quote_scrubs_body_and_origin(self):
        self.stage_batch({"type": "quote", "text": "private"})
        self.route.return_value = None
        self.pump.step()
        self.assertFalse(self.phone.posts)
        self.assertEqual(self.pump.db.execute("SELECT body,state FROM wn_outbox").fetchone()[:],
                         (None, "cancelled"))
        self.assertEqual(self.pump.db.execute("SELECT raw,grant FROM wn_inbox").fetchone()[:], (None, None))

    def test_unavailable_quote_keeps_plain_text_and_attachment_on_original_anchor(self):
        self.phone.require_capability = Mock(side_effect=[
            PhoneError(503, "not_ready"), PhoneError(422, "unsupported_capability")])
        self.phone.upload_media = Mock(side_effect=self.uploaded)
        event = self.stage_batch(dict(type="quote", text="private"), dict(type="text", text="next"),
                                 self.attachment())
        with self.assertRaises(PhoneError):
            self.pump.step()
        self.phone.require_capability.assert_called_once_with("quote", "send")
        self.assertFalse(self.phone.posts or self.phone.lookups)
        self.pump.step()
        self.pump.step()
        self.pump.step()
        self.upload_done()
        self.pump.step()
        self.assertEqual([row[:] for row in self.pump.db.execute("SELECT state,body FROM wn_outbox ORDER BY part")],
                         [("sent", None)] * 3)
        self.assertEqual([r["content"]["type"] for _, r in self.phone.posts], ["text", "text", "file"])
        self.assertEqual([r["content"].get("text") for _, r in self.phone.posts], ["private", "next", None])
        self.assertEqual({r["reply_to_event_id"] for _, r in self.phone.posts}, {event["event_id"]})
        self.assertFalse(self.phone.lookups)

    def test_room_mention_and_owner_quote_are_independent_and_ordinary_chat_only_advances_ack(self):
        room = dict(conversation=dict(type="room", id="1@chatroom"), sender_id="admin")
        self.reply.return_value = "字" * 1801
        mentioned = self.phone.add(**room, message_id="100", native_mentions=["self"],
                                   mentions_self=True, mentions_verified=True)
        self.pump.step()
        self.phone.add(**room, message_id="101", text="小李，下班一起走吗？")
        self.phone.add(**room, message_id="102", message_kind="file")
        ref = dict(available=True, kind="text", message_id="90", text="之前的说明")
        self.phone.add(**room, message_id="103", message_kind="quote", quoted=ref)
        self.pump.step()
        self.assertEqual(self.phone.acks, [1, 4])
        self.reply.assert_called_once_with(mentioned, "grant-1")
        self.assertEqual([r[0] for r in self.pump.db.execute("SELECT seq FROM wn_inbox")], [1])
        self.pump.close()
        self.open()
        quoted = self.phone.add(**room, message_id="104", message_kind="quote", quoted=ref,
                                owner_bot_quote=ref["message_id"])
        self.phone.add(**room, message_id="105", text="发给朋友的普通消息")
        self.pump.step()
        self.pump.step()
        self.assertEqual(self.phone.acks, [1, 4, 6])
        self.assertEqual([r[0] for r in self.pump.db.execute("SELECT seq FROM wn_inbox ORDER BY seq")], [1, 5])
        self.assertEqual([call.args[0] for call in self.reply.call_args_list], [mentioned, quoted])
        requests = [r for _, r in self.phone.posts]
        self.assertEqual([r["content"]["type"] for r in requests], ["quote", "text"] * 2)
        self.assertEqual([r["reply_to_event_id"] for r in requests],
                         [mentioned["event_id"]] * 2 + [quoted["event_id"]] * 2)

    def test_room_reply_only_quotes_first_text_after_attachment_and_can_opt_out(self):
        self.phone.upload_media = Mock(side_effect=self.uploaded)
        for choice, expected in ((None, "quote"), (False, "text")):
            event = self.phone.add(conversation=dict(type="room", id="1@chatroom"), native_mentions=["self"],
                                   mentions_self=True, mentions_verified=True)
            turn = Future()
            self.reply.return_value = turn
            self.pump.step()
            self.assertTrue(self.pump.stage_parts(event, "grant-1", [self.attachment(),
                dict(type="text", text="文件说明"), dict(type="text", text="第二行")], quote=choice))
            turn.set_result(None)
            start = len(self.phone.posts)
            self.pump.step()
            self.upload_done()
            for _ in range(3):
                self.pump.step()
            requests = [r for _, r in self.phone.posts[start:]]
            self.assertEqual([r["content"]["type"] for r in requests], ["file", expected, "text"])
            self.assertEqual({r["reply_to_event_id"] for r in requests}, {event["event_id"]})

    def test_revocation_during_quote_preflight_also_blocks_fallback(self):
        def revoke(*args):
            self.route.return_value = None
            raise PhoneError(422, "unsupported_capability")
        self.phone.require_capability = revoke
        self.stage_batch(dict(type="quote", text="private"))
        self.pump.step()
        self.assertFalse(self.phone.posts)

    def test_long_running_reply_outlives_one_hour_without_enlarging_send_deadline(self):
        now = dt.datetime.now(dt.timezone.utc)
        self.phone.add()["occurred_at"] = (now - dt.timedelta(days=8)).isoformat()
        active = self.phone.add()
        active["occurred_at"] = (now - dt.timedelta(hours=2)).isoformat()
        self.pump.step()
        self.reply.assert_called_once_with(active, "grant-1")
        self.assertEqual(len(self.phone.posts), 1)
        self.assertLessEqual(dt.datetime.fromisoformat(self.phone.posts[0][1]["deadline"]),
                             dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10))

    def test_quoted_caption_before_file_and_video(self):
        self.phone.upload_media = Mock(side_effect=self.uploaded)
        event = self.stage_batch(dict(type="quote", text="说明"), self.attachment("file", "a.wav"),
                                 self.attachment("video", "b.mp4"))
        self.pump.step()
        for _ in range(2):
            self.pump.step()
            self.upload_done()
            self.pump.step()
        self.assertEqual([r["content"]["type"] for _, r in self.phone.posts], ["quote", "file", "video"])
        self.assertEqual({r["reply_to_event_id"] for _, r in self.phone.posts}, {event["event_id"]})
        self.assertEqual(len({k for k, _ in self.phone.posts}), 3)
        self.assertEqual(self.pump.db.execute("SELECT count(*) FROM wn_media").fetchone()[0], 0)

    def test_legacy_voice_is_never_uploaded_or_reposted_and_unknown_only_reconciles(self):
        self.phone.upload_media = Mock(side_effect=self.uploaded)
        staged = self.attachment("file", "old-audio.silk")
        self.stage_batch(staged, dict(type="text", text="do not send"))
        with self.pump.db:
            self.pump.db.execute("UPDATE wn_media SET kind='voice'")
        self.pump.step()
        self.phone.upload_media.assert_not_called()
        self.assertFalse(self.phone.posts or self.phone.lookups)
        self.assertEqual([row[0] for row in self.pump.db.execute("SELECT state FROM wn_outbox ORDER BY part")],
                         ["rejected", "cancelled"])

        # Represent a voice action already posted by the previous plugin.
        # Existing unknown actions have a receipt key and no replayable body.
        self.phone.add(text="old unknown")
        self.reply.return_value = "legacy"
        self.phone.outcome = "unknown"
        self.pump.step()
        key, _ = self.phone.posts.pop()
        self.phone.posts.append((key, {"content": {"type": "voice"}}))
        self.pump.close()
        self.open()
        self.due()
        self.pump.step()
        self.assertEqual(self.phone.lookups, [key])
        self.assertEqual(self.phone.checks, ["a1"])
        self.assertEqual(len(self.phone.posts), 1)
        self.phone.upload_media.assert_not_called()

    def test_bad_or_partial_batch_never_emits_prefix(self):
        event = self.phone.add()
        self.reply.return_value = Future()
        self.pump.step()
        part = self.attachment()
        prefix = {"type": "text", "text": "first"}
        for bad in (dict(part, sha256=""), dict(part, type="other"), dict(part, type="voice"),
                    dict(part, filename="../other"), dict(part, path=str(self.db))):
            self.assertFalse(self.pump.stage_parts(event, "grant-1", [prefix, bad]))
        self.pump.db.execute("""CREATE TRIGGER reject_attachment BEFORE INSERT ON wn_media
                                BEGIN SELECT RAISE(ABORT, 'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.pump.stage_parts(event, "grant-1", [prefix, part])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM wn_outbox").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT state FROM wn_inbox").fetchone(), ("reply_unknown",))
        self.pump.db.execute("DROP TRIGGER reject_attachment")
        self.assertTrue(self.pump.stage_parts(event, "grant-1", [prefix, part]))
        self.assertFalse(self.phone.posts)

    def test_mixed_parts_preserve_order_and_clean_files_without_losing_receipts(self):
        self.phone.upload_media = Mock(side_effect=self.uploaded)
        attachments = [self.attachment("image", "图片.png"), self.attachment("native_gif", "动图.gif"),
                       self.attachment()]
        prefix = {"type": "text", "text": "段" * 1900}
        suffix = {"type": "text", "text": "end"}
        self.stage_batch(prefix, *attachments, suffix)
        self.pump.step()
        self.pump.step()
        self.assertEqual("".join(req["content"]["text"] for _, req in self.phone.posts), prefix["text"])
        for part in attachments:
            self.pump.step()
            self.upload_done()
            self.pump.step()
            self.assertEqual(self.phone.upload_media.call_args.args,
                             (Path(part["path"]), part["type"], part["filename"]))
            self.assertEqual(self.phone.posts[-1][1]["content"],
                             dict(type=part["type"], media_id="m_" + "a" * 32, sha256=part["sha256"]))
            self.assertFalse(Path(part["path"]).exists())
        self.pump.step()
        self.assertEqual(self.phone.posts[-1][1]["content"], suffix)
        self.assertEqual(len({key for key, _ in self.phone.posts}), 6)
        self.assertEqual(self.pump.db.execute("SELECT count(*) FROM wn_media").fetchone()[0], 0)
        self.assertEqual(self.pump.db.execute("SELECT state FROM wn_inbox").fetchone()[0], "sent")

    def test_fallback_has_one_action_and_unknown_only_looks_up_that_key(self):
        item = self.attachment("video", "portrait.mp4")
        self.phone.upload_media = Mock(return_value=dict(type="file", media_id="m_" + "a"*32, sha256=item["sha256"]))
        self.phone.outcome = "unknown"
        self.stage_batch(item)
        self.pump.step()
        self.upload_done()
        self.pump.step()
        key, request = self.phone.posts[0]
        self.assertEqual(request["content"], self.phone.upload_media.return_value)
        self.pump.close()
        self.open()
        self.due()
        self.phone.outcome = "sent"
        self.pump.step()
        self.phone.upload_media.assert_called_once()
        self.assertEqual(self.phone.lookups, [key])
        self.assertEqual(len(self.phone.posts), 1)

    def test_resume_only_upload_after_restart_never_repost_after_ambiguous_action(self):
        attempts = []
        def transfer(*args, **kw):
            attempts.append(kw["upload_id"])
            content = self.uploaded(*args, **kw)
            if len(attempts) == 1:
                raise PhoneError(0, "transport")
            return content
        self.phone.upload_media = transfer
        self.stage_batch(self.attachment(), {"type": "text", "text": "end"})
        self.pump.step()
        self.upload_done()
        self.pump.step()
        self.assertFalse(self.phone.posts)
        self.assertEqual(tuple(self.pump.db.execute(
            "SELECT upload_id,attempts FROM wn_media").fetchone()), ("u_" + "a" * 32, 1))
        self.pump.close()
        self.open()
        with self.pump.db:
            self.pump.db.execute("UPDATE wn_media SET retry_at=0")
        self.pump.step()
        self.upload_done()
        self.phone.outcome = PhoneError(0, "transport")
        with self.assertRaises(PhoneError):
            self.pump.step()
        self.pump.close()
        self.open()
        for outcome in [None, "unknown", "sent"]:
            self.due()
            self.phone.outcome = outcome
            self.pump.step()
        self.assertEqual(attempts, [None, "u_" + "a" * 32])
        self.assertEqual([req["content"]["type"] for _, req in self.phone.posts], ["file", "text"])
        self.assertEqual(self.phone.checks, ["a1"])
        self.assertEqual(self.phone.lookups, [self.phone.posts[0][0]] * 3)
        self.reply.assert_called_once()

    def test_slow_upload_preserves_writer_without_blocking_other_chat_ack_or_probe(self):
        started, release = threading.Event(), threading.Event()
        def transfer(*args, **kw):
            content = self.uploaded(*args, **kw)
            started.set()
            if not release.wait(4):
                raise TimeoutError()
            return content
        self.phone.upload_media = transfer
        self.stage_batch(self.attachment())
        self.pump.step()
        try:
            self.assertTrue(started.wait(2))
            contender = Pump(self.db, self.phone, self.route, self.reply)
            with closing(contender), self.assertRaises(BlockingIOError):
                contender.step()
            self.reply.return_value = "fast"
            self.phone.add(sender_id="other", conversation={"type": "contact", "id": "other"})
            self.phone.outcome = "unknown"
            self.pump.step()
            self.assertEqual(self.phone.acks, [1, 2])
            self.assertEqual(self.phone.posts[0][1]["content"]["text"], "fast")
            self.due()
            self.phone.outcome = "sent"
            self.pump.step()
            self.assertEqual(self.phone.lookups, [self.phone.posts[0][0]])
            self.route.return_value = None
            self.pump.step()
            self.assertTrue(self.pump._upload.cancel.is_set())
        finally:
            release.set()
        self.upload_done()
        self.pump.step()
        self.assertEqual(len(self.phone.posts), 1)
        self.cleanup_media.assert_called_once()

    def test_expiry_while_waiting_on_unknown_cleans_file_and_keeps_probing(self):
        self.stage_batch({"type": "text", "text": "first"}, self.attachment())
        self.phone.outcome = "unknown"
        self.pump.step()
        with self.pump.db:
            self.pump.db.execute("UPDATE wn_inbox SET expires=strftime('%s','now')-1")
        self.pump.step()
        self.cleanup_media.assert_called_once()
        self.phone.outcome = "sent"
        self.due()
        self.pump.step()
        self.assertEqual(self.phone.lookups, [self.phone.posts[0][0]])
        self.assertEqual(len(self.phone.posts), 1)
        self.assertEqual(self.pump.db.execute("SELECT state FROM wn_inbox").fetchone()[0], "stale")

    def test_shutdown_during_transfer_uses_saved_checkpoint_and_only_original_binding(self):
        ready, stopped = threading.Event(), threading.Event()
        def suspended(*args, **kw):
            self.uploaded(*args, **kw)
            ready.set()
            for _ in range(300):
                if kw["cancelled"]():
                    stopped.set()
                    raise PhoneError(0, "cancelled")
                stopped.wait(0.01)
            raise TimeoutError()
        original = self.phone
        original.upload_media = suspended
        self.stage_batch(self.attachment())
        self.pump.step()
        self.assertTrue(ready.wait(3))
        self.pump.close()
        self.assertTrue(stopped.is_set())
        self.assertFalse(original.posts)
        self.phone = Device(epoch=2)
        self.phone.upload_media = Mock(side_effect=self.uploaded)
        self.open()
        self.pump.step()
        self.phone.upload_media.assert_not_called()
        self.cleanup_media.assert_not_called()
        self.pump.close()
        self.phone = original
        original.upload_media = Mock(side_effect=self.uploaded)
        self.open()
        self.pump.step()
        self.upload_done()
        self.pump.step()
        self.assertEqual(original.upload_media.call_args.kwargs["upload_id"], "u_" + "a" * 32)
        self.assertEqual(len(original.posts), 1)
        self.reply.assert_called_once()

    def test_cleanup_retry_after_restart_cannot_trigger_upload_or_post(self):
        self.phone.upload_media = Mock(side_effect=self.uploaded)
        part = self.attachment()
        self.stage_batch(part)
        self.cleanup_media.side_effect = OSError()
        self.pump.step()
        self.upload_done()
        self.pump.step()
        self.assertTrue(Path(part["path"]).exists())
        self.pump.close()
        self.cleanup_media.side_effect = lambda path: path.unlink()
        self.open()
        with self.pump.db:
            self.pump.db.execute("UPDATE wn_media SET retry_at=0")
        self.pump.step()
        self.assertFalse(Path(part["path"]).exists())
        self.assertEqual(len(self.phone.posts), 1)
        self.phone.upload_media.assert_called_once()

    def test_bad_digest_or_rebound_account_prevents_post_and_cancels_suffix(self):
        def transfer(*args, **kw):
            return dict(self.uploaded(*args, **kw), sha256="0" * 64)
        self.phone.upload_media = transfer
        self.stage_batch(self.attachment(), {"type": "text", "text": "tail"})
        self.pump.step()
        self.upload_done()
        self.pump.step()
        self.assertEqual([r[0] for r in self.pump.db.execute("SELECT state FROM wn_outbox ORDER BY part")],
                         ["failed", "cancelled"])
        self.phone.upload_media = self.uploaded
        self.stage_batch(self.attachment())
        self.pump.step()
        self.upload_done()
        self.phone.binding = Device(epoch=2).binding
        with self.assertRaises(PhoneError):
            self.pump.step()
        self.assertFalse(self.phone.posts)

    def test_pending_turn_does_not_block_other_chats_commands_or_receipts(self):
        first = self.phone.add()
        second = self.phone.add(sender_id="other", conversation={"type": "contact", "id": "other"})
        slow, fast = Future(), Future()
        self.reply.side_effect = [slow, fast, "command"]
        self.pump.step()
        self.pump.step()
        self.assertEqual(self.reply.call_count, 2)
        self.assertFalse(self.phone.posts)
        self.assertTrue(self.pump.stage(second, "grant-1", "second"))
        fast.set_exception(RuntimeError("failed after staging"))
        self.phone.outcome = "unknown"
        self.pump.step()
        self.assertEqual(self.phone.posts[0][1]["reply_to_event_id"], second["event_id"])
        self.phone.add(text="/command")
        self.due()
        self.phone.outcome = "sent"
        self.pump.step()
        self.assertEqual(self.phone.lookups, [self.phone.posts[0][0]])
        self.assertEqual(self.phone.acks, [2, 3])
        self.assertTrue(self.pump.stage(first, "grant-1", "first"))
        slow.set_result(None)
        self.pump.step()
        self.pump.step()
        self.assertEqual([(r["reply_to_event_id"], r["content"]["text"]) for _, r in self.phone.posts],
                         [("e2", "second"), ("e3", "command"), ("e1", "first")])
        self.assertEqual(self.reply.call_count, 3)

    def test_stage_requires_exact_live_turn_and_grant(self):
        first, second = self.phone.add(), self.phone.add()
        pending = Future()
        self.reply.return_value = pending
        self.pump.step()
        for wrong in (second, dict(first, event_id="e2"), dict(first, binding=Device(epoch=2).binding),
                      dict(first, data=dict(first["data"], message_id="m2"))):
            self.assertFalse(self.pump.stage(wrong, "grant-1", "forged"))
        self.assertFalse(self.pump.stage(first, "grant-2", "forged"))
        self.assertFalse(self.pump.stage(first, "grant-1", "   "))
        self.route.return_value = "grant-2"
        self.assertFalse(self.pump.stage(first, "grant-1", "revoked"))
        pending.set_result(None)
        self.pump.step()
        self.assertEqual(self.pump.db.execute("SELECT count(*) FROM wn_outbox").fetchone()[0], 0)
        self.assertFalse(self.phone.posts)

    def test_progress_checks_exact_live_turn_without_claiming_final_reply(self):
        first, second = self.phone.add(), self.phone.add()
        pending = Future()
        self.reply.return_value = pending
        self.assertFalse(self.pump.live_turn(first, "grant-1"))
        self.pump.step()
        for wrong in (second, dict(first, event_id="e2"), dict(first, binding=Device(epoch=2).binding),
                      dict(first, data=dict(first["data"], text="changed"))):
            self.assertFalse(self.pump.live_turn(wrong, "grant-1"))
        self.assertFalse(self.pump.live_turn(first, "different-grant"))
        self.route.return_value = "different-grant"
        self.assertFalse(self.pump.live_turn(first, "grant-1"))
        self.route.return_value = "grant-1"
        self.assertTrue(self.pump.live_turn(first, "grant-1"))
        self.assertTrue(self.pump.live_turn(first, "grant-1"))
        self.assertEqual(self.pump.db.execute("SELECT count(*) FROM wn_outbox").fetchone()[0], 0)
        self.assertFalse(self.phone.posts)

        self.assertTrue(self.pump.stage(first, "grant-1", "final reply"))
        self.assertFalse(self.pump.live_turn(first, "grant-1"))
        self.assertFalse(self.pump.stage(first, "grant-1", "duplicate final"))
        self.reply.return_value = None
        pending.set_result(None)
        self.pump.step()
        self.assertEqual([(req["reply_to_event_id"], req["content"]["text"]) for _, req in self.phone.posts],
                         [(first["event_id"], "final reply")])

    def test_progress_stops_when_turn_expires_completes_rebinds_or_stops(self):
        events = [self.phone.add() for _ in range(3)]
        expired, complete, alive = Future(), Future(), Future()
        self.reply.side_effect = [expired, complete, alive]
        stop = threading.Event()
        for event in events:
            self.pump.step(stop)
            self.assertTrue(self.pump.live_turn(event, "grant-1"))
        with self.pump.db:
            self.pump.db.execute("UPDATE wn_inbox SET expires=0 WHERE seq=?", (events[0]["seq"],))
        complete.set_result(None)
        self.assertFalse(self.pump.live_turn(events[0], "grant-1"))
        self.assertFalse(self.pump.live_turn(events[1], "grant-1"))
        self.assertTrue(self.pump.live_turn(events[2], "grant-1"))
        original = self.phone.binding
        self.phone.binding = Device(epoch=2).binding
        self.assertFalse(self.pump.live_turn(events[2], "grant-1"))
        self.phone.binding = original
        self.assertTrue(self.pump.live_turn(events[2], "grant-1"))
        stop.set()
        self.assertFalse(self.pump.live_turn(events[2], "grant-1"))

    def test_stage_is_atomic_and_one_shot_across_restart(self):
        event = self.phone.add()
        self.reply.return_value = Future()
        self.pump.step()
        text = "多段回复" * 1000
        self.pump.db.execute("""CREATE TRIGGER reject_part BEFORE INSERT ON wn_outbox
            WHEN NEW.part=1 BEGIN SELECT RAISE(ABORT, 'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.pump.stage(event, "grant-1", text)
        self.pump.db.execute("DROP TRIGGER reject_part")
        with closing(sqlite3.connect(self.db)) as reader:
            self.assertEqual(reader.execute("SELECT state FROM wn_inbox").fetchone()[0], "reply_unknown")
            self.assertEqual(reader.execute("SELECT count(*) FROM wn_outbox").fetchone()[0], 0)
            with ThreadPoolExecutor(max_workers=2) as workers:
                stages = [workers.submit(self.pump.stage, event, "grant-1", text) for _ in range(2)]
                self.assertCountEqual([job.result(2) for job in stages], [True, False])
            self.assertEqual(reader.execute("SELECT state FROM wn_inbox").fetchone()[0], "sending")
            parts = reader.execute("SELECT body FROM wn_outbox ORDER BY part").fetchall()
            self.assertGreater(len(parts), 1)
            self.assertEqual("".join(body for body, in parts), text)
        self.assertFalse(self.phone.posts)
        self.pump.close()
        self.open()
        for _ in range(len(parts) + 1):
            self.pump.step()
        self.reply.assert_called_once()
        self.assertEqual("".join(req["content"]["text"] for _, req in self.phone.posts), text)
        self.assertEqual(len(set(key for key, _ in self.phone.posts)), len(parts))

    def test_unstaged_futures_finish_without_reexecution(self):
        empty, failed, cancelled, expired = Future(), Future(), Future(), Future()
        self.reply.side_effect = [empty, failed, cancelled, expired]
        events = [self.phone.add() for _ in range(4)]
        for _ in events:
            self.pump.step()
        empty.set_result(None)
        failed.set_exception(RuntimeError("no result"))
        cancelled.cancel()
        with self.pump.db:
            self.pump.db.execute("UPDATE wn_inbox SET expires=0 WHERE seq=4")
        for event in events:
            self.assertFalse(self.pump.stage(event, "grant-1", "too late"))
        expired.set_result(None)
        self.pump.step()
        self.pump.close()
        self.open()
        self.pump.step()
        self.assertEqual([tuple(row) for row in self.pump.db.execute(
            "SELECT state,raw,grant FROM wn_inbox ORDER BY seq")],
            [(s, None, None) for s in ("ignored", "reply_unknown", "reply_unknown", "stale")])
        self.assertEqual(self.reply.call_count, 4)
        self.assertFalse(self.phone.posts)

    def test_competing_worker_and_late_stage_after_stop(self):
        event = self.phone.add()
        old, stop = self.pump, threading.Event()
        pending = Future()
        pending.set_running_or_notify_cancel()  # simulate work that outlives cancellation
        self.reply.return_value = pending
        old.step(stop)
        self.open()
        with self.assertRaises(BlockingIOError):
            self.pump.step()
        self.assertFalse(self.pump.stage(event, "grant-1", "foreign"))
        stop.set()
        self.assertFalse(old.stage(event, "grant-1", "stopping"))
        old.close()
        self.pump.step()
        self.assertFalse(old.stage(event, "grant-1", "closed"))
        self.assertFalse(self.pump.stage(event, "grant-1", "orphan"))
        pending.set_result(None)
        self.pump.step()
        self.reply.assert_called_once()
        self.assertEqual(tuple(self.pump.db.execute(
            "SELECT state,raw,grant FROM wn_inbox").fetchone()), ("reply_unknown", None, None))
        self.assertFalse(self.phone.posts)

    def test_async_stage_wakes_consumer_without_sse(self):
        event = self.phone.add()
        dispatched, stop = threading.Event(), threading.Event()
        pending = Future()
        self.phone.hints = Mock(side_effect=AssertionError("unexpected SSE"))
        submit = self.phone.submit

        def start(*args):
            dispatched.set()
            return pending

        def posted(*args):
            result = submit(*args)
            stop.set()
            return result

        self.phone.submit = posted
        self.reply.side_effect = start
        worker = threading.Thread(target=self.pump.run, args=(stop,), daemon=True)
        worker.start()
        try:
            self.assertTrue(dispatched.wait(2))
            self.assertTrue(self.pump.stage(event, "grant-1", "queued"))
            self.assertTrue(stop.wait(2))
        finally:
            stop.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.phone.hints.assert_not_called()
        self.assertEqual(len(self.phone.posts), 1)

    def test_stop_during_page_commits_before_ack_and_resumes(self):
        event = self.phone.add()
        stop = threading.Event()
        page = self.phone.page

        def stopping_page(after):
            result = page(after)
            stop.set()
            return result

        self.phone.page = stopping_page
        self.pump.run(stop)
        self.assertEqual(self.phone.acks, [1])
        self.reply.assert_not_called()
        self.assertEqual(self.phone.posts, [])
        self.pump.close()
        self.open()
        self.phone.page = page
        self.pump.step()
        self.reply.assert_called_once_with(event, "grant-1")
        self.assertEqual(len(self.phone.posts), 1)

    def test_stop_during_reply_keeps_outbox_without_repeating_command(self):
        self.phone.add()
        stop = threading.Event()

        def stopping_reply(*args):
            stop.set()
            return "saved reply"

        self.reply.side_effect = stopping_reply
        self.pump.run(stop)
        self.assertEqual(self.phone.posts, [])
        self.pump.close()
        self.open()
        self.pump.step()
        self.pump.step()
        self.reply.assert_called_once()
        self.assertEqual(len(self.phone.posts), 1)
        self.assertEqual(self.phone.posts[0][1]["content"]["text"], "saved reply")

    def test_durable_ack_recovery_before_generation(self):
        self.phone.add()
        self.phone.ack_lost = True
        with self.assertRaises(PhoneError):
            self.pump.step()
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.pump.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(self.pump.db.execute("PRAGMA synchronous").fetchone()[0], 2)
        self.reply.assert_not_called()
        self.pump.close()
        self.open()
        self.phone.ack_lost = False
        self.pump.step()
        self.assertEqual(self.phone.acks, [1, 1])
        self.assertEqual(self.phone.pages, [0, 1])
        self.reply.assert_called_once()
        self.assertEqual(len(self.phone.posts), 1)

    def test_handoff_skips_peer_ack_but_not_unread_messages_and_marks_ready_once(self):
        self.phone.add()  # history before enrollment
        self.phone.add()  # another instance accepted this event
        unread = self.phone.add()
        self.phone.enrollment = {"cursor": 2}
        self.phone.ack_lost = True
        ready = self.pump.on_ready = Mock()
        with self.assertRaises(PhoneError):
            self.pump.step()
        ready.assert_not_called()
        self.phone.ack_lost = False
        self.pump.step()
        self.pump.step()
        ready.assert_called_once_with()
        self.reply.assert_called_once_with(unread, "grant-1")
        self.assertEqual(self.phone.pages, [2, 3, 3])
        self.assertEqual(self.phone.acks, [3, 3])
        self.pump.close()
        self.phone.enrollment = {"cursor": 1}
        self.open()
        self.pump.step()
        self.assertEqual(self.phone.pages[-1], 3)
        self.assertEqual(len(self.phone.posts), 1)

    def test_cursor_includes_non_messages_and_deduplicates(self):
        self.phone.limit = 2
        self.phone.add("action.changed")
        event = self.phone.add()
        self.phone.add(message_id=event["data"]["message_id"])
        self.phone.add("message.revoked")
        self.phone.add()["event_id"] = event["event_id"]
        self.assertTrue(self.pump.step())
        self.assertTrue(self.pump.step())
        self.assertFalse(self.pump.step())
        self.assertEqual(self.phone.acks, [2, 4, 5])
        self.reply.assert_called_once_with(event, "grant-1")
        self.assertEqual(self.phone.posts[0][1]["target"], event["data"]["conversation"])
        self.assertEqual(self.phone.posts[0][1]["reply_to_event_id"], event["event_id"])

    def test_unknown_and_missing_after_post_never_resubmit(self):
        self.phone.add()
        self.phone.outcome = PhoneError(0, "transport")
        with self.assertRaises(PhoneError):
            self.pump.step()
        key = self.phone.posts[0][0]
        self.pump.close()
        self.open()
        for outcome in [None, "submitting", "unknown", "sent"]:
            self.due()
            self.phone.outcome = outcome
            self.pump.step()
        self.pump.step()
        self.assertEqual(self.phone.checks, ["a1"])
        self.assertEqual(self.phone.lookups, [key] * 4)
        self.assertEqual(len(self.phone.posts), 1)
        self.reply.assert_called_once()
        self.assertEqual(tuple(self.pump.db.execute(
            "SELECT state,grant,raw FROM wn_inbox").fetchone()), ("sent", None, None))

    def test_crash_in_submit_uses_same_key_only_for_lookup(self):
        self.phone.add()
        self.phone.outcome = SystemExit()
        with self.assertRaises(SystemExit):
            self.pump.step()
        self.pump.close()
        self.open()
        self.phone.outcome = "sent"
        self.pump.step()
        self.assertEqual(len(self.phone.posts), 1)
        self.assertEqual(self.phone.lookups, [self.phone.posts[0][0]])

    def test_gap_blocks_new_work_but_does_not_stop_a_late_receipt(self):
        self.phone.add()
        self.phone.outcome = "unknown"
        self.pump.step()
        self.due()
        self.phone.page = Mock(side_effect=PhoneError(410, "http"))
        self.phone.outcome = "sent"
        with self.assertRaises(PhoneError):
            self.pump.step()
        self.assertEqual(self.phone.lookups, [self.phone.posts[0][0]])
        self.assertEqual(self.phone.acks, [1])
        self.assertEqual(len(self.phone.posts), 1)

    def test_bad_binding_in_response_is_uncertain_not_a_definitive_rejection(self):
        self.phone.add()
        self.phone.outcome = PhoneError(409, "binding_mismatch")
        with self.assertRaises(PhoneError):
            self.pump.step()
        self.phone.outcome = "sent"
        self.pump.step()
        self.assertEqual(self.phone.lookups, [self.phone.posts[0][0]])
        self.assertEqual(len(self.phone.posts), 1)

    def test_confirmed_queue_rejection_resumes_original_reply_after_restart(self):
        self.phone.add()
        self.phone.outcome = PhoneError(429, "queue_full")
        self.pump.step()
        self.pump.close()
        self.open()
        self.phone.outcome = "sent"
        self.pump.step()
        self.assertEqual(len(self.phone.posts), 1)
        self.due()
        self.pump.step()
        self.assertEqual(len(self.phone.posts), 2)
        first, second = self.phone.posts
        self.assertEqual(first[0], second[0])
        for field in ("binding", "reply_to_event_id", "target", "content"):
            self.assertEqual(first[1][field], second[1][field])
        self.assertFalse(self.phone.lookups)
        self.reply.assert_called_once()

    def test_revoked_event_grant_cancels_confirmed_queue_retries(self):
        self.phone.add()
        self.phone.outcome = PhoneError(429, "queue_full")
        self.pump.step()
        self.route.return_value = "new-grant"
        self.phone.outcome = "sent"
        self.due()
        self.pump.step()
        self.assertEqual(len(self.phone.posts), 1)
        self.assertFalse(self.phone.lookups)
        self.assertEqual(self.pump.db.execute("SELECT state FROM wn_inbox").fetchone()[0], "stale")
        self.reply.assert_called_once()

    def test_unsubmitted_attachment_restages_an_expired_phone_handle(self):
        attempts = []

        def transfer(*args, **kw):
            attempts.append(kw["upload_id"])
            if len(attempts) == 1:
                self.uploaded(*args, **kw)
                raise PhoneError(0, "transport")
            if len(attempts) == 2:
                raise PhoneError(410, "not_found")
            return self.uploaded(*args, **kw)

        self.phone.upload_media = transfer
        self.stage_batch(self.attachment())
        self.pump.step()
        self.upload_done()
        self.pump.step()
        with self.pump.db:
            self.pump.db.execute("UPDATE wn_media SET retry_at=0")
        self.pump.step()
        self.upload_done()
        self.pump.step()
        self.assertFalse(self.phone.posts)
        self.pump.step()
        self.upload_done()
        self.pump.step()
        self.assertEqual(attempts, [None, "u_" + "a" * 32, None])
        self.assertEqual(len(self.phone.posts), 1)
        self.assertEqual(self.phone.posts[0][1]["content"]["type"], "file")
        self.reply.assert_called_once()

    def test_crash_in_agent_command_does_not_reinvoke(self):
        self.phone.add()
        self.reply.side_effect = SystemExit()
        with self.assertRaises(SystemExit):
            self.pump.step()
        self.pump.close()
        self.open()
        self.pump.step()
        self.reply.assert_called_once()
        self.assertFalse(self.phone.posts)

    def test_no_send_for_untrusted_envelopes(self):
        room = {"type": "room", "id": "1@chatroom"}
        self.phone.add(direction="outgoing")
        self.phone.add(sender_id="someone_else")
        self.phone.add(conversation=room, text="@me fake")
        self.phone.add(conversation=room, mentions_all=True, mentions_verified=True,
                       mentions_self=True, native_mentions=["me"])
        self.phone.add(conversation=room, mentions_verified=True, mentions_self=True, native_mentions=[])
        self.phone.add()["occurred_at"] = "2001-01-01T00:00:00Z"
        self.pump.step()
        self.route.assert_not_called()
        self.assertFalse(self.phone.posts)
        self.phone.add(conversation=room, mentions_verified=True, mentions_self=True, native_mentions=["me"])
        self.pump.step()
        self.assertEqual(self.phone.posts[0][1]["target"], room)

    def test_revocation_or_rebinding_blocks_saved_chunks(self):
        self.phone.add()
        self.reply.return_value = "段落" * 1600
        self.assertTrue(self.pump.step())
        self.route.return_value = "new-grant"
        self.assertFalse(self.pump.step())
        self.assertEqual(len(self.phone.posts), 1)
        self.assertEqual(self.pump.db.execute("SELECT state FROM wn_inbox").fetchone()[0], "stale")

    def test_chunks_require_sent_and_resume_after_reopen(self):
        self.phone.add()
        self.reply.return_value = "hello " * 490 + "⛅"
        self.phone.outcome = "unknown"
        self.pump.step()
        self.due()
        self.pump.step()
        self.assertEqual(len(self.phone.posts), 1)
        self.pump.close()
        self.open()
        self.phone.outcome = "sent"
        self.due()
        self.pump.step()
        self.assertEqual(len(self.phone.posts), 2)
        self.assertEqual(len({key for key, req in self.phone.posts}), 2)
        self.assertEqual("".join(req["content"]["text"] for key, req in self.phone.posts),
                         self.reply.return_value)
        self.reply.assert_called_once()

    def test_failures_stop_later_chunks(self):
        self.phone.add()
        self.reply.return_value = "答" * 3000
        self.phone.outcome = "failed"
        self.pump.step()
        self.pump.step()
        self.assertEqual(len(self.phone.posts), 1)

    def test_binding_separates_cursor_and_pending_sends(self):
        self.phone.add()
        self.phone.outcome = "unknown"
        self.pump.step()
        first = self.phone.posts[0][0]
        self.due()
        self.phone = Device(epoch=2)
        self.phone.add()
        self.open()
        self.pump.step()
        self.assertNotEqual(self.phone.posts[0][0], first)
        self.assertEqual(self.phone.pages, [0])
        self.assertFalse(self.phone.lookups)

    def test_gap_and_mixed_binding_fail_closed(self):
        event = self.phone.add()
        event["seq"] = 2
        with self.assertRaises(PhoneError):
            self.pump.step()
        event["seq"] = 1
        event["binding"] = Device(epoch=2).binding
        with self.assertRaises(PhoneError):
            self.pump.step()
        self.assertFalse(self.phone.acks)
        self.route.assert_not_called()

    def test_sse_is_a_hint_and_runs_across_thread(self):
        stop = threading.Event()

        def hints(after):
            self.phone.add()
            yield 999

        def respond(*args):
            stop.set()
            return ""

        self.phone.hints = hints
        self.reply.side_effect = respond
        worker = threading.Thread(target=self.pump.run, args=(stop,), daemon=True)
        worker.start()
        worker.join(2)
        stop.set()
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.phone.pages, [0, 0])
        self.assertEqual(self.phone.acks, [1])
        self.assertFalse(self.phone.posts)

    def test_ignore_without_grant(self):
        self.phone.add()
        self.route.return_value = None
        self.pump.step()
        self.assertEqual(self.phone.acks, [1])
        self.reply.assert_not_called()
        self.assertFalse(self.phone.posts)
