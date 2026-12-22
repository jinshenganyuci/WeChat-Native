"""Owner authorization and favorite wire-contract edges."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock, patch

from wechat_native import favorites
from wechat_native.compat import native
from wechat_native.core.phone import PhoneError, signed_favorite
from wechat_native.core.pump import REPLY_WINDOW
from wechat_native.hermes import cron_tools, dispatch, owner_room, proactive


SECRET = bytes(range(32))
BINDING = {"ledger_id": "l", "installation_id": "i", "account_id": "a", "binding_epoch": 1}


def event(seq=3, sender="owner", text="/收藏 搜索 P3", kind="text", room=False, age=0, quote=None):
    data = {"direction": "incoming", "sender_id": sender, "kind": kind,
            "text": text, "message_id": str(20 + seq), "native_mentions": ["bot"] if room else [],
            "mentions_self": room, "mentions_verified": room, "mentions_all": False,
            "conversation": {"id": "99@chatroom" if room else sender, "type": "room" if room else "contact"}}
    if quote is not None:
        data["quoted"] = {"message_id": quote, "available": True, "kind": "text",
                          "text": "/收藏 文字 untrusted"}
    return {"event_id": f"{seq:048x}", "seq": seq, "binding": BINDING.copy(), "type": "message", "data": data,
            "occurred_at": (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()}


class FavoritesTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(dispatch, "_secret", return_value=SECRET))
        self.enterContext(patch.object(dispatch, "owner_id", return_value="owner"))
        self.service = Mock()
        self.phone = self.service.phone
        self.phone.binding = BINDING.copy()
        self.service.route.side_effect = lambda e: (
            ("owner." if e["data"]["sender_id"] == "owner" else "friend.") + e["event_id"])
        self.service.access.destination.side_effect = self._destination
        self.phone.favorites_query.return_value = {"binding": BINDING, "items": [
            {"id": "24", "kind": "note", "title": "P3", "text": "样本文字", "synced": True},
        ]}
        self.phone.favorites_add.return_value = {"binding": BINDING, "state": "synced", "id": "25"}

    def _destination(self, origin, _):
        return ("default", True) if origin["data"]["sender_id"] == "owner" else ("friend", False)

    def command(self, origin):
        return favorites.command(self.service, origin, self.service.route(origin), live=lambda: True)

    def test_signatures_match_phone_fixtures(self):
        def signature(body, key=""):
            return signed_favorite(body, BINDING, "owner", SECRET, key=key, timestamp=1800000000)["signature"]

        self.assertEqual(signature(dict(origin_event_id="a" * 48, kind="note", text="进度\n第二行"), "fk1"),
                         "6e58607acbb5518085b30e9078eeee1dc0d32ea19d5dadd29d63c67c94bf179f")
        self.assertEqual(signature(dict(kind="text", q="进度", limit=10, cursor="p2")),
                         "8c325585f6ef21b9ee6fd1aec9f01028f794f720b4ff7ef59c7fd159bb27edbc")

    def signed(self, body, key=""):
        self.assertEqual(body, signed_favorite(body, BINDING, "owner", SECRET, key=key, timestamp=body["timestamp"]))
        return {k: v for k, v in body.items() if k not in ("owner_id", "timestamp", "signature")}

    def test_direct_query_and_scope(self):
        fake = event(room=True)
        fake["data"]["mentions_verified"] = False
        for origin in (event(sender="friend"), event(room=True, sender="friend"), fake, event(age=REPLY_WINDOW + 1),
                       {**event(), "binding": {**BINDING, "binding_epoch": 2}}):
            with self.subTest(origin=origin):
                self.assertEqual(self.command(origin), "")
        self.phone.favorites_query.assert_not_called()
        for origin in (event(), event(room=True), event(age=3601)):
            self.assertIn("样本文字", self.command(origin))
            self.phone.require_capability.assert_called_with("favorites_owner", "read")
            self.assertEqual(self.signed(self.phone.favorites_query.call_args.args[0]),
                             {"origin_event_id": origin["event_id"], "q": "P3", "limit": 10})
        quoted = event(room=True, text="@机器人\u2005/收藏 搜索 P3")
        self.assertIn("样本文字", self.command(quoted))
        self.assertEqual(self.phone.favorites_query.call_args.args[0]["q"], "P3")

    def test_legacy_dm_compatibility_never_downgrades_a_denied_request(self):
        self.phone.require_capability.side_effect = PhoneError(422, "unsupported_capability")
        self.assertIn("样本文字", self.command(event()))
        self.assertNotIn("signature", self.phone.favorites_query.call_args.args[0])
        self.assertIn("更新手机", self.command(event(room=True)))
        self.phone.favorites_query.assert_called_once()
        self.phone.require_capability.side_effect = None
        self.phone.favorites_query.side_effect = PhoneError(403)
        self.assertIn("手机拒绝", self.command(event()))
        self.assertEqual(self.phone.favorites_query.call_count, 2)
        self.signed(self.phone.favorites_query.call_args.args[0])
        self.phone.require_capability.side_effect = PhoneError(503, "not_ready")
        self.assertIn("尚未就绪", self.command(event(text="/收藏 文字 内容")))
        self.phone.favorites_add.assert_not_called()

    def test_search_walks_empty_pages_and_cannot_loop(self):
        origin = event()
        page = dict(self.phone.favorites_query.return_value)
        self.phone.favorites_query.side_effect = [{"items": [], "next_cursor": "p2"}, page]
        self.assertIn("样本文字", self.command(origin))
        calls = self.phone.favorites_query.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1].args[0]["cursor"], "p2")
        self.phone.favorites_query.reset_mock()
        self.phone.favorites_query.side_effect = [{"items": [], "next_cursor": "p2"}] * 2
        self.assertIn("暂不可用", self.command(origin))
        self.assertEqual(self.phone.favorites_query.call_count, 2)

    def test_bound_unknown_receipt_checks_same_key_without_second_creation(self):
        origin = event(text="/收藏 文字 P3")
        self.phone.favorites_add.side_effect = [{"state": "unknown"}, {"state": "local", "id": "25"}]
        self.assertIn("已添加到手机微信收藏", self.command(origin))
        self.assertEqual(self.phone.favorites_add.call_count, 2)
        first, check = self.phone.favorites_add.call_args_list
        self.assertEqual(first, check)

    def test_no_content_leaves_when_grant_revoked_during_query(self):
        origin = event()

        def query(_):
            self.service.route.side_effect = None
            self.service.route.return_value = None
            return {"binding": BINDING, "items": [{"id": "24", "kind": "note", "text": "secret", "synced": True}]}

        self.phone.favorites_query.side_effect = query
        self.assertEqual(self.command(origin), "")

    def test_link_and_stable_write_key(self):
        origin = event(text="/收藏 链接 https://example.invalid/query?a=你好")
        response = self.command(origin)
        self.assertIn("已确认同步", response)
        body, key = self.phone.favorites_add.call_args.args
        self.assertEqual(self.signed(body, key), {"origin_event_id": origin["event_id"], "kind": "link",
                                "url": "https://example.invalid/query?a=你好"})
        self.assertRegex(key, r"^[a-f0-9]{64}$")
        self.phone.favorites_add.side_effect = PhoneError(0, "transport")
        self.phone.favorites_add.reset_mock()
        self.assertIn("暂未确认", self.command(origin))
        self.phone.favorites_add.assert_called_once()
        self.assertEqual(self.phone.favorites_add.call_args.args[1], key)
        for url in ("javascript:alert(1)", "https://u:p@example.invalid", "https://example.invalid:99999"):
            with self.subTest(url=url):
                self.assertIn("HTTP", self.command(event(text="/收藏 链接 " + url)))
        self.phone.favorites_add.assert_called_once()

    def test_collect_quoted_and_previous_require_signed_source(self):
        quoted = event(kind="quote", text="/收藏", quote="21")
        quoted["data"]["quoted"] = {"message_id": "21", "available": True, "kind": "image"}
        other = event(seq=2, sender="friend")
        older = event(seq=1, kind="image", text="")
        self.phone.page.return_value = {"items": [older, other]}
        self.assertIn("已确认同步", self.command(quoted))
        body, key = self.phone.favorites_add.call_args.args
        self.assertEqual(self.signed(body, key), {"origin_event_id": quoted["event_id"], "kind": "message",
                                "source_event_id": older["event_id"]})
        self.assertIn("已确认同步", self.command(event(text="/收藏 上一条")))
        body, _ = self.phone.favorites_add.call_args.args
        self.assertEqual(body["source_event_id"], older["event_id"])
        self.phone.favorites_add.reset_mock()
        self.phone.page.return_value = {"items": [older, event(seq=2, age=REPLY_WINDOW + 1)]}
        self.assertIn("没有找到", self.command(event(text="/收藏 上一条")))
        self.assertIn("没有找到", self.command(event(kind="quote", text="/收藏", quote="22")))
        self.phone.favorites_add.assert_not_called()

    def test_original_in_room_can_precede_many_other_events(self):
        source = event(seq=1, room=True, age=86400)
        quoted = event(seq=203, room=True, kind="quote", text="/收藏", quote="21")
        self.phone.page.side_effect = [{"items": [event(seq=201, sender="friend", room=True)]},
                                       {"items": [source, event(seq=2)]}]
        self.assertIn("已确认同步", self.command(quoted))
        self.assertEqual(self.phone.page.call_count, 2)
        self.assertEqual(self.phone.favorites_add.call_args.args[0]["source_event_id"], source["event_id"])

    def test_expired_cursor_prefix_does_not_hide_an_available_message(self):
        source = event(seq=2)
        self.phone.page.side_effect = [PhoneError(410), {"items": [source]}]
        self.assertIn("已确认同步", self.command(event(text="/收藏 上一条")))
        self.phone.page.assert_called_with(1, 1)
        self.assertEqual(self.phone.favorites_add.call_args.args[0]["source_event_id"], source["event_id"])

    def live_turn(self, origin):
        identity = origin["event_id"]
        chat = origin["data"]["conversation"]
        room = chat["type"] == "room"
        ticket = SimpleNamespace(event=origin, token=self.service.route(origin), owner=True, profile="default",
                                 thread="conversation", chat=chat["id"])
        adapter = SimpleNamespace(halt=threading.Event(), service=self.service, _tickets={identity: ticket})
        home = Path("/tmp/wn-check")
        self.service.profiles.path.return_value = home
        env = {"PLATFORM": "wechat_native", "USER_ID": "owner", "ACTOR_ID": "owner", "CHAT_ID": chat["id"],
               "CHAT_TYPE": "group" if room else "dm", "THREAD_ID": ticket.thread, "MESSAGE_ID": identity,
               "PROFILE": "default"}
        self.enterContext(patch.dict(vars(native), {
            "bound_session_env": lambda k: env.get(k.removeprefix("HERMES_SESSION_"), ""),
            "is_delegated_child_context": lambda: False, "fork_origin": lambda: "",
            "current_execution": lambda: None, "get_hermes_home": lambda: home,
        }))
        self.addCleanup(favorites.end_turn, favorites.begin_turn(adapter, ticket, origin["data"]["text"]))
        self.addCleanup(owner_room.current.reset, owner_room.begin(adapter, ticket))
        return adapter

    def test_followups_and_generated_payloads_use_context_not_current_words(self):
        for room in (False, True):
            with self.subTest(room=room):
                origin = event(room=room, text="继续吧")
                adapter = self.live_turn(origin)
                result = json.loads(favorites._tool(dict(action="search", q="已有内容", cursor="p2")))
                self.assertEqual(set(result), {"items"})
                self.assertEqual(result["items"][0]["text"], "样本文字")
                self.assertFalse(hasattr(adapter._tickets[origin["event_id"]], "favorite_read"))
                first = dict(action="add_note", text="由前几轮生成的总结")
                second = dict(action="add_link", url="https://example.invalid/日报", title="Hermes 总结")
                for args in (first, second, first):
                    self.assertEqual(json.loads(favorites._tool(args))["state"], "synced")
                calls = self.phone.favorites_add.call_args_list[-3:]
                self.assertEqual(calls[0].args[1], calls[2].args[1])
                self.assertNotEqual(calls[0].args[1], calls[1].args[1])
                self.phone.require_capability.assert_called_with("favorites_owner", "send")
                for call in calls:
                    self.signed(*call.args)
                adapter._tickets.clear()
                self.assertIn("error", json.loads(favorites._tool(dict(action="list"))))

    def test_unauthorized_callers_and_unverified_fields_are_rejected(self):
        self.live_turn(event())
        for key in ("owner", "origin_event_id", "timestamp", "signature", "actor"):
            self.assertIn("error", json.loads(favorites._tool({"action": "list", key: "spoof"})))
        for key in ("fork_origin", "is_delegated_child_context"):
            with patch.dict(vars(native), {key: lambda: True}):
                self.assertIn("error", json.loads(favorites._tool(dict(action="list"))))
        self.phone.favorites_query.assert_not_called()
        self.phone.favorites_add.assert_not_called()

    def test_gui_scheduled_and_dedicated_clients_share_guard_and_receipts(self):
        for source in ("webui", "cron", "mcp"):
            with self.subTest(source=source):
                live = Mock(return_value=True)
                actor = proactive.Actor(source, "owner", "session", "run", BINDING, live)
                with (patch.object(cron_tools, "in_execution", return_value=source == "cron"),
                      patch.object(cron_tools, "context", return_value=(self.service, actor)) as scheduled,
                      patch.object(proactive, "_context", return_value=(self.service, actor)) as viewer):
                    result = json.loads(favorites._tool(dict(action="list")))
                    self.assertIn("items", result)
                    self.assertEqual(scheduled.called, source == "cron")
                    self.assertEqual(viewer.called, source != "cron")
                    payload = self.signed(self.phone.favorites_query.call_args.args[0])
                    self.assertNotIn("origin_event_id", payload)
                    source_event_id = "b" * 48
                    args = dict(action="add_message", source_event_id=source_event_id)
                    self.assertEqual(json.loads(favorites._tool(args))["state"], "synced")
                    self.assertEqual(self.signed(*self.phone.favorites_add.call_args.args)["source_event_id"], source_event_id)
                    live.return_value = False
                    count = self.phone.favorites_add.call_count
                    self.assertIn("error", json.loads(favorites._tool(args)))
                    self.assertEqual(self.phone.favorites_add.call_count, count)

    def test_retry_key_survives_a_new_viewer_turn_but_renews_for_recurring_jobs(self):
        def invoke(source, turn, request_id):
            actor = proactive.Actor(source, "owner", "session", turn, BINDING, lambda: True)
            result = favorites._run(self.service, actor, dict(action="add_note", text="记录", request_id=request_id))
            self.assertEqual(result["state"], "synced")
            return self.phone.favorites_add.call_args.args[1]

        first = invoke("webui", "first", "retry")
        self.assertEqual(invoke("webui", "next", "retry"), first)
        self.assertNotEqual(invoke("webui", "first", "new"), first)
        self.assertNotEqual(invoke("cron", "daily-1", "note"), invoke("cron", "daily-2", "note"))
