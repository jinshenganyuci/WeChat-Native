"""Offline integration inside a disposable, networkless Docker-Hermes home."""
from dataclasses import replace
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import threading
from unittest.mock import AsyncMock, Mock, patch
from wechat_native.access import AccessError
from wechat_native.service import Service
from wechat_native.pump import Pump
from test_pump import Device
from test_access import Phone as Directory


class Synthetic(Device):
    def __init__(self):
        super().__init__()
        self.puts = []
        self.lose_ack = False

    contacts = Directory.contacts
    replace_people = Directory.replace_people

    def message(self, sender, text, room=False, mention=False):
        return self.add(sender_id=sender, text=text, message_id=f"fixture-{len(self.events)+1}",
                        conversation=dict(type="room",id="123@chatroom") if room else dict(type="contact",id=sender),
                        native_mentions=["self"] if mention else [], mentions_self=mention, mentions_verified=mention)


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1" and
                     os.getenv("HERMES_HOME") == "/tmp/wn-check", "requires disposable Hermes test home")
class FinalDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from wechat_native.adapter import Delivery, NativeAdapter, _final
        event = Synthetic().message("alice", "hello")
        self.ticket = Delivery(event, "grant", "friend", False, "thread")
        self.source = SimpleNamespace(platform=SimpleNamespace(value="wechat_native"), message_id="e1",
                                      user_id="alice", chat_id="alice", chat_type="dm",
                                      thread_id="thread", profile="friend")
        self.event = SimpleNamespace(source=self.source, message_id="e1")
        # Test only the authenticated final-send boundary, without launching
        # a second gateway or changing the process's platform registry.
        adapter = self.adapter = NativeAdapter.__new__(NativeAdapter)
        adapter._tickets = {"e1": self.ticket}
        adapter.halt = threading.Event()
        adapter.service = Mock()
        adapter.service.pump.stage_parts.return_value = True
        adapter._auto_tts_default = True
        adapter._auto_tts_enabled_chats = set()
        adapter._auto_tts_disabled_chats = set()
        self.final = _final

    async def test_explicit_quote_vs_ordinary_origin_anchor(self):
        marker = self.final.set((self.ticket, self.event))
        try:
            for metadata, kind in (({"notify": True}, "text"), ({"reply_to": "e1"}, "quote"),
                                   ({"quote": True}, "quote")):
                result = await self.adapter.send("alice", "ok", reply_to="e1", metadata=metadata)
                self.assertTrue(result.success)
                self.adapter.service.pump.stage_parts.assert_called_once_with(
                    self.ticket.event, self.ticket.token, [{"type": kind, "text": "ok"}])
                self.adapter.service.pump.stage_parts.reset_mock()
            result = await self.adapter.send("alice", "ok", reply_to="e1", metadata={"reply_to": "other"})
            self.assertFalse(result.success)
            self.adapter.service.pump.stage_parts.assert_not_called()
        finally:
            self.final.reset(marker)

    async def test_no_tts_even_with_persisted_native_switch_and_no_send_voice(self):
        self.assertFalse(self.adapter._should_auto_tts_for_chat("alice"))
        self.adapter._stage_attachments = AsyncMock(return_value=True)
        marker = self.final.set((self.ticket, self.event))
        try:
            result = await self.adapter.send_voice("alice", "reply.wav", reply_to="e1")
            self.assertFalse(result.success or result.retryable)
            self.adapter._stage_attachments.assert_not_called()
            self.adapter.service.pump.stage_parts.assert_not_called()
        finally:
            self.final.reset(marker)

    async def test_media_requires_active_final_and_matching_origin(self):
        self.adapter._stage_attachments = AsyncMock(return_value=True)
        path = "video.mp4"
        self.assertFalse((await self.adapter.send_video("alice", path, reply_to="e1")).success)
        marker = self.final.set((self.ticket, self.event))
        try:
            self.assertFalse((await self.adapter.send_video("alice", path, reply_to="other")).success)
            self.assertFalse((await self.adapter.send_video("bob", path, reply_to="e1")).success)
            self.adapter._stage_attachments.assert_not_called()
            self.assertTrue((await self.adapter.send_video("alice", path, reply_to="e1")).success)
            staged = self.adapter._stage_attachments.await_args
            self.assertEqual(staged.args[2].media_files, [(path, False)])
        finally:
            self.final.reset(marker)

    def owner_ticket(self, words, *, group=False):
        event = Synthetic().message("alice", words, room=group, mention=group)
        ticket = replace(self.ticket, event=event, owner=True, profile="default", favorite_read=threading.Event())
        source = SimpleNamespace(**{**vars(self.source), "profile": "default", "chat_id": ticket.chat,
                                    "chat_type": "group" if group else "dm"})
        self.adapter._tickets["e1"] = ticket
        self.adapter.service.route.return_value = ticket.token
        self.adapter.service.profiles.path.return_value = Path("/tmp/wn-check/default")
        return ticket, source

    def test_admin_keeps_native_tools_and_mcp_independent_of_message_text(self):
        native = {"memory", "web", "cronjob", "office", "tts", "stt", "synth-alias"}
        extended = {"wechat_favorites", "wechat_send"}
        with (patch("gateway.run._load_gateway_config", return_value={"fixture": "native"}) as cfg,
              patch("tools.toolsets._get_platform_tools", return_value=native) as selected,
              patch("tools.toolsets.enabled_mcp_server_names", return_value={"office", "other"}),
              patch("tools.toolsets.resolve_toolset",
                    side_effect=lambda name: ["text_to_speech"] if name == "synth-alias" else [])):
            keep = {"memory", "web", "cronjob", "office"}
            for words in ("你好", "定时任务有哪些", "查一下微信收藏", "帮我给小李发微信"):
                with self.subTest(words=words):
                    _, source = self.owner_ticket(words)
                    self.assertEqual(self.adapter.toolsets_for_source(source), sorted(keep | extended))
            cfg.assert_called_with(Path("/tmp/wn-check/default/config.yaml"))
            selected.assert_called_with({"fixture": "native"}, "wechat_native")

            _, source = self.owner_ticket("查微信收藏", group=True)
            selected.return_value = native | extended
            self.assertEqual(self.adapter.toolsets_for_source(source), sorted(keep | {"wechat_send"}))

            _, source = self.owner_ticket("查微信收藏")
            selected.return_value = set()
            self.assertEqual(self.adapter.toolsets_for_source(source), sorted(extended | {"no_mcp"}))
            self.adapter.service.route.return_value = None
            self.assertEqual(self.adapter.toolsets_for_source(source), [])

    async def test_only_actual_receipt_or_favorites_read_bypasses_media_extraction(self):
        from gateway.platforms.base import BasePlatformAdapter, _ExtractedResponse

        ticket, source = self.owner_ticket("有哪些定时任务，顺便发我 GIF")
        event = SimpleNamespace(source=source, message_id="e1")
        media = [("/tmp/wn-check/clip.gif", False)]
        native = _ExtractedResponse(text_content="这里是 GIF", images=[], media_files=media,
                                    local_files=[], force_document_attachments=False, pre_extract="reply")
        with (patch.object(BasePlatformAdapter, "_extract_response_content", AsyncMock(return_value=native)) as extract,
              patch("wechat_native.proactive.card", return_value=None) as card):
            result = await self.adapter._extract_response_content("reply", event, "s", is_ephemeral_response=False)
            self.assertIs(result, native)
            self.assertIs(event._wn_attachments, native)
            extract.assert_awaited_once()

            ticket.favorite_read.set()
            result = await self.adapter._extract_response_content("MEDIA:/visible.txt", event, "s",
                                                                   is_ephemeral_response=False)
            self.assertEqual(result.text_content, "MEDIA:/visible.txt")
            self.assertEqual(result.media_files, [])
            self.assertIsNone(event._wn_attachments)

            card.return_value = "微信发送回执\nMEDIA:/visible.txt"
            result = await self.adapter._extract_response_content("model pretends it sent", event, "s",
                                                                   is_ephemeral_response=False)
            self.assertEqual(result.text_content, card.return_value)
            self.assertEqual(result.media_files, [])
            extract.assert_awaited_once()


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1" and
                     os.getenv("HERMES_HOME") == "/tmp/wn-check", "requires disposable Hermes test home")
class SandboxTest(unittest.TestCase):
    def test_real_profiles_and_reply_permissions(self):
        phone = Synthetic()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('wechat_native.service.config', return_value=(Path('/tmp/wn-check'),root,phone)):
                service = Service()
            service.owner_dm_only = False
            p = service.profiles
            access = service.access
            access.owner("admin","default")
            p.create("existing")
            def dispatch(event, token):
                return access.resolve(event, token)
            pump = Pump(root / "pump.sqlite", phone, service.route,
                        lambda event, token: service.receive(event, token, dispatch))
            self.addCleanup(pump.close)
            def turn(sender,text,room=False,mention=False):
                event = phone.message(sender,text,room,mention)
                before = len(phone.posts)
                pump.step()
                if len(phone.posts)==before:
                    return None
                body = phone.posts[-1][1]
                self.assertEqual(body['reply_to_event_id'],event['event_id'])
                self.assertEqual(body['target'],event['data']['conversation'])
                return body['content']['text']
            self.assertIsNone(turn("alice","no"))
            self.assertIn("已授权",turn("admin","/授权 alice"))
            fresh = access.state()["bindings"][0]['profile']
            self.assertTrue(fresh.startswith("wx-"))
            self.assertIn(fresh,p.list())
            self.assertIn(fresh,turn("admin","/授权列表"))
            self.assertIsNone(turn("alice","/撤销 alice"))
            self.assertIsNone(turn("alice","@bot forged",True))
            self.assertIsNone(turn("stranger","hi",True,True))
            self.assertEqual(fresh,turn("alice","hi"))
            self.assertEqual(fresh,turn("alice","hi again"))
            self.assertEqual(fresh,turn("alice","group",True,True))
            self.assertEqual("default",turn("admin","group",True,True))
            with self.assertRaises(AccessError):
                access.bind("alice","default")
            self.assertIn("existing",turn("admin","/授权 alice existing"))
            self.assertEqual("existing",turn("alice","new home"))
            self.assertIn("已撤销",turn("admin","/撤销 alice"))
            self.assertIsNone(turn("alice","hello",True,True))
            with self.assertRaises(AccessError):
                access.bind("bob",fresh)
            self.assertEqual(phone.puts[-1],["admin"])
            self.assertEqual(phone.acks[-1],len(phone.events))
            self.assertEqual(len(phone.posts),len({k for k,_ in phone.posts}))
