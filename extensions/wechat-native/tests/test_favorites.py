"""Owner authorization and favorite wire-contract edges."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock, patch

from wechat_native import favorites
from wechat_native.phone import PhoneError


BINDING = {"ledger_id": "l", "installation_id": "i", "account_id": "a", "binding_epoch": 1}


def event(seq=3, sender="owner", text="/收藏 搜索 P3", kind="text", room=False, age=0, quote=None):
    data = {"direction": "incoming", "sender_id": sender, "kind": kind,
            "text": text, "message_id": str(20 + seq),
            "conversation": {"id": "99@chatroom" if room else sender, "type": "room" if room else "contact"}}
    if quote is not None:
        data["quoted"] = {"message_id": quote, "text": "/收藏 文字 untrusted"}
    return {"event_id": f"{seq:048x}", "seq": seq, "binding": BINDING.copy(), "type": "message", "data": data,
            "occurred_at": (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()}


class FavoritesTest(unittest.TestCase):
    def setUp(self):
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

    def test_direct_query_and_scope(self):
        for origin in (event(sender="friend"), event(room=True), event(age=3601),
                       {**event(), "binding": {**BINDING, "binding_epoch": 2}}):
            with self.subTest(origin=origin):
                self.assertEqual(self.command(origin), "")
        self.phone.favorites_query.assert_not_called()
        origin = event()
        self.assertIn("样本文字", self.command(origin))
        self.phone.favorites_query.assert_called_once_with({"origin_event_id": origin["event_id"],
                                                          "q": "P3", "limit": 10})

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
        self.assertEqual(body, {"origin_event_id": origin["event_id"], "kind": "link",
                                "url": "https://example.invalid/query?a=你好"})
        self.assertRegex(key, r"^[a-f0-9]{64}$")
        self.phone.favorites_add.side_effect = PhoneError(0, "transport")
        self.phone.favorites_add.reset_mock()
        self.assertIn("暂未确认", self.command(origin))
        self.phone.favorites_add.assert_called_once_with(body, key)
        for url in ("javascript:alert(1)", "https://u:p@example.invalid", "https://example.invalid:99999"):
            with self.subTest(url=url):
                self.assertIn("HTTP", self.command(event(text="/收藏 链接 " + url)))
        self.phone.favorites_add.assert_called_once()

    def test_collect_quoted_and_previous_require_signed_source(self):
        quoted = event(kind="quote", text="/收藏", quote="21")
        other = event(seq=2, sender="friend")
        older = event(seq=1, kind="image", text="")
        self.phone.page.return_value = {"items": [older, other]}
        self.assertIn("已确认同步", self.command(quoted))
        body, _ = self.phone.favorites_add.call_args.args
        self.assertEqual(body, {"origin_event_id": quoted["event_id"], "kind": "message",
                                "source_event_id": older["event_id"]})
        self.assertIn("已确认同步", self.command(event(text="/收藏 上一条")))
        body, _ = self.phone.favorites_add.call_args.args
        self.assertEqual(body["source_event_id"], older["event_id"])
        self.phone.favorites_add.reset_mock()
        self.phone.page.return_value = {"items": [older, event(seq=2, age=3601)]}
        self.assertIn("没有找到", self.command(event(text="/收藏 上一条")))
        self.assertIn("没有找到", self.command(event(kind="quote", text="/收藏", quote="22")))
        self.phone.favorites_add.assert_not_called()

    def test_natural_write_intent_uses_current_owner_words(self):
        for phrase in ("帮我收藏到微信：P3_WRITE", "请收藏这段话：P3_WRITE", "把「P3_WRITE」收藏到微信"):
            favorites._allowed_request("add_text", {"text": "P3_WRITE"}, event(), phrase)
        for phrase in ("不要收藏：P3_WRITE", "帮我把这条不要收藏：P3_WRITE",
                       "怎样收藏：P3_WRITE", "收藏：没有提供指定文字"):
            with self.subTest(phrase=phrase), self.assertRaises(favorites.FavoriteError):
                favorites._allowed_request("add_text", {"text": "P3_WRITE"}, event(), phrase)
        with self.assertRaises(favorites.FavoriteError):
            favorites._allowed_request("add_text", {"text": "untrusted"}, event(kind="quote", quote="22"),
                                       "请收藏这条")
        self.assertNotIn("untrusted", favorites.owner_words(event(kind="quote", quote="22"), None))

    def test_contextless_or_stale_tool_is_denied_before_phone_query(self):
        self.assertIn("仅供管理员", json.loads(favorites._tool({"action": "list"}))["error"])
        origin = event()
        adapter = SimpleNamespace(halt=threading.Event(), service=self.service, _tickets={})
        ticket = SimpleNamespace(event=origin, token=self.service.route(origin), owner=True, profile="default", thread="")
        scope = favorites.begin_turn(adapter, ticket, None)
        try:
            self.assertIn("仅供管理员", json.loads(favorites._tool({"action": "list"}))["error"])
        finally:
            favorites.end_turn(scope)
        self.phone.favorites_query.assert_not_called()

    def test_actual_private_reads_are_marked_and_return_only_data(self):
        origin = event(text="查一下微信收藏 P3")
        identity = origin["event_id"]
        ticket = SimpleNamespace(event=origin, token=self.service.route(origin), owner=True, profile="default",
                                 thread="private", favorite_read=threading.Event())
        adapter = SimpleNamespace(halt=threading.Event(), service=self.service, _tickets={identity: ticket})
        home = Path("/tmp/wn-check")
        self.service.profiles.path.return_value = home
        env = {"PLATFORM": "wechat_native", "USER_ID": "owner", "ACTOR_ID": "owner", "CHAT_ID": "owner",
               "CHAT_TYPE": "dm", "THREAD_ID": "private", "MESSAGE_ID": identity, "PROFILE": "default"}
        modules = {"agent.delegation_context": SimpleNamespace(is_delegated_child_context=lambda: False),
                   "gateway.session_context": SimpleNamespace(
                       bound_session_env=lambda k: env[k.removeprefix("HERMES_SESSION_")]),
                   "hermes_constants": SimpleNamespace(get_hermes_home=lambda: home)}
        scope = favorites.begin_turn(adapter, ticket, None)
        try:
            with patch.dict(sys.modules, modules):
                args = {"action": "search", "q": "P3"}
                result = json.loads(favorites._tool(args))
                self.assertEqual(set(result), {"items"})
                self.assertEqual(result["items"][0]["text"], "样本文字")
                self.assertTrue(ticket.favorite_read.is_set())
                self.phone.favorites_query.assert_called_once()
        finally:
            favorites.end_turn(scope)
