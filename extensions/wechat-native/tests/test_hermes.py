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

    async def test_quote_inbound_defaults_to_native_quote_reply(self):
        ticket, source = self.owner_ticket("请解释", group=True)
        ticket.event["data"].update(kind="quote", quoted={"message_id": "9", "kind": "text",
                                                              "text": "机器人答复", "available": True})
        event = SimpleNamespace(source=source, message_id="e1")
        marker = self.final.set((ticket, event))
        try:
            result = await self.adapter.send(ticket.chat, "继续说明", reply_to="e1", metadata={"notify": True})
            self.assertTrue(result.success)
            self.adapter.service.pump.stage_parts.assert_called_once_with(
                ticket.event, ticket.token, [{"type": "quote", "text": "继续说明"}])
        finally:
            self.final.reset(marker)

    async def test_room_reply_quotes_by_default_and_respects_explicit_opt_out(self):
        ticket, source = self.owner_ticket("看一下", group=True)
        event = SimpleNamespace(source=source, message_id="e1")
        marker = self.final.set((ticket, event))
        try:
            for meta, kind, options in (({}, "quote", {}), ({"quote": False}, "text", {"quote": False}),
                                        ({"reply_to": "e1", "quote": False}, "quote", {})):
                result = await self.adapter.send(ticket.chat, "收到", reply_to="e1", metadata=meta)
                self.assertTrue(result.success)
                self.adapter.service.pump.stage_parts.assert_called_once_with(
                    ticket.event, ticket.token, [{"type": kind, "text": "收到"}], **options)
                self.adapter.service.pump.stage_parts.reset_mock()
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
        ticket = replace(self.ticket, event=event, owner=True, profile="default")
        source = SimpleNamespace(**{**vars(self.source), "profile": "default", "chat_id": ticket.chat,
                                    "chat_type": "group" if group else "dm"})
        self.adapter._tickets["e1"] = ticket
        self.adapter.service.route.return_value = ticket.token
        self.adapter.service.profiles.path.return_value = Path("/tmp/wn-check/default")
        return ticket, source

    def group_event(self):
        from wechat_native.hermes.adapter import Delivery

        event = Synthetic().message("alice", "请说明", room=True, mention=True)
        event["data"]["room_grant"] = True
        ticket = Delivery(event, "room-token", "group-1", False, "room-" + "a" * 24)
        source = SimpleNamespace(**{**vars(self.source), "profile": ticket.profile, "chat_id": ticket.chat,
                                    "chat_type": "group", "thread_id": ticket.thread})
        self.adapter._tickets["e1"] = ticket
        return ticket, SimpleNamespace(source=source, message_id="e1")

    async def test_group_model_output_cannot_attach_host_paths_and_quotes_current_room(self):
        from wechat_native.hermes.adapter import BasePlatformAdapter

        ticket, event = self.group_event()
        response = "结果\nMEDIA:/etc/secret\nhttps://example.invalid/report.txt"
        with (patch.object(BasePlatformAdapter, "_extract_response_content", AsyncMock()) as base_extract,
              patch.object(BasePlatformAdapter, "_deliver_attachments", AsyncMock()) as base_deliver):
            result = await self.adapter._extract_response_content(
                response, event, "session", is_ephemeral_response=False)
            self.assertEqual(result.text_content, response.replace("MEDIA:", "MEDIA："))
            self.assertFalse(result.images or result.media_files or result.local_files)
            marker = self.final.set((ticket, event))
            try:
                rejected = await self.adapter.send("other@chatroom", "no", reply_to="e1")
                self.assertFalse(rejected.success)
                rejected = await self.adapter.send_video(ticket.chat, "/etc/secret", reply_to="e1")
                self.assertFalse(rejected.success)
                self.adapter.service.pump.stage_parts.assert_not_called()
                sent = await self.adapter.send(ticket.chat, result.text_content, reply_to="e1",
                                               metadata={"quote": False})
                self.assertTrue(sent.success)
                self.adapter.service.pump.stage_parts.assert_called_once_with(
                    ticket.event, ticket.token, [{"type": "quote", "text": result.text_content}])
            finally:
                self.final.reset(marker)
            event.source.profile = "default"
            for active in (True, False):
                if not active:
                    self.adapter._tickets.clear()
                result = await self.adapter._extract_response_content(
                    response, event, "session", is_ephemeral_response=False)
                self.assertFalse(result.text_content)
                await self.adapter._deliver_attachments(
                    event, result, None, anything_sent=False, record_delivery=Mock())
        base_extract.assert_not_awaited()
        base_deliver.assert_not_awaited()

    async def test_empty_group_reply_can_deliver_broker_batch_without_retrying_cancelled_or_attempted(self):
        from wechat_native.hermes.adapter import group_resources

        ticket, event = self.group_event()
        self.adapter._pending_messages = {}
        self.adapter._event_session_key = Mock(return_value="session")
        self.adapter._stage_attachments = AsyncMock(return_value=True)
        with patch.object(group_resources, "has_parts", return_value=True) as parts:
            await self.adapter.on_processing_complete(event, SimpleNamespace(value="failure"))
            await self.adapter.on_processing_complete(event, SimpleNamespace(value="cancelled"))
            self.adapter._stage_attachments.assert_not_awaited()
            self.adapter._pending_messages["session"] = object()
            await self.adapter.on_processing_complete(event, SimpleNamespace(value="success"))
            self.adapter._stage_attachments.assert_not_awaited()
            self.adapter._pending_messages.clear()
            await self.adapter.on_processing_complete(event, SimpleNamespace(value="success"))
            self.adapter._stage_attachments.assert_awaited_once()
            args = self.adapter._stage_attachments.await_args
            self.assertEqual(args.args[:2], (event, ticket))
            self.assertEqual(args.args[2].text_content, "请查收附件。")
            self.assertEqual(args.kwargs, {"quote": True})
            parts.assert_called_with(ticket)
            event._wn_group_extract_started = True
            await self.adapter.on_processing_complete(event, SimpleNamespace(value="success"))
            self.adapter._stage_attachments.assert_awaited_once()

    def test_admin_keeps_native_tools_and_mcp_independent_of_message_text(self):
        native = {"memory", "web", "cronjob", "office", "tts", "stt", "synth-alias"}
        extended = {"wechat_send", "wechat_friend_requests"}
        tools = {"wechat_native": native, "cli": {"terminal", "cloud"}}
        with (patch("gateway.run._load_gateway_config", return_value={"fixture": "native"}) as cfg,
              patch("tools.toolsets._get_platform_tools", side_effect=lambda _, key: tools[key]) as selected,
              patch("tools.toolsets.enabled_mcp_server_names", return_value={"office", "cloud", "other"}),
              patch("tools.toolsets.resolve_toolset",
                    side_effect=lambda name: ["text_to_speech"] if name == "synth-alias" else [])):
            keep = {"memory", "web", "cronjob", "office", "terminal", "cloud"}
            for words in ("你好", "定时任务有哪些", "查一下微信收藏", "帮我给小李发微信"):
                with self.subTest(words=words):
                    _, source = self.owner_ticket(words)
                    self.assertEqual(self.adapter.toolsets_for_source(source), sorted(keep | extended))
            cfg.assert_called_with(Path("/tmp/wn-check/default/config.yaml"))
            selected.assert_any_call({"fixture": "native"}, "wechat_native")
            selected.assert_any_call({"fixture": "native"}, "cli")

            _, source = self.owner_ticket("查微信收藏", group=True)
            tools["wechat_native"] = native | extended | {"wechat_favorites"}
            self.assertEqual(self.adapter.toolsets_for_source(source), sorted(keep | {"wechat_send"}))

            _, source = self.owner_ticket("查微信收藏")
            cfg.return_value = {"platform_toolsets": {"wechat_native": ["no_mcp"]}}
            tools["wechat_native"] = set()
            self.assertEqual(self.adapter.toolsets_for_source(source), sorted(extended | {"terminal", "no_mcp"}))
            tools["cli"] = set()
            self.assertEqual(self.adapter.toolsets_for_source(source), sorted(extended | {"no_mcp"}))
            cfg.return_value = {"platform_toolsets": {"wechat_native": []}}
            self.assertEqual(self.adapter.toolsets_for_source(source), [])
            cfg.return_value = {"platform_toolsets": {"wechat_native": ["no_mcp"]}}
            selected.side_effect = RuntimeError("discovery error")
            self.assertEqual(set(self.adapter.toolsets_for_source(source)), extended | {"no_mcp"})
            self.adapter.service.route.return_value = None
            self.assertEqual(self.adapter.toolsets_for_source(source), [])

    def test_friend_does_not_inherit_owner_profile_or_fallback_on_errors(self):
        self.adapter.service.route.return_value = self.ticket.token
        resolve = self.adapter.service.profiles.friend_toolsets
        with patch("gateway.run._load_gateway_config") as cfg:
            resolve.return_value = ["approved"]
            self.assertEqual(self.adapter.toolsets_for_source(self.source), ["approved"])
            resolve.assert_called_once_with("friend")
            resolve.side_effect = AccessError("revoked")
            self.assertEqual(self.adapter.toolsets_for_source(self.source), [])
            cfg.assert_not_called()

    async def test_receipt_keeps_final_explanation_and_media_without_parsing_contact_names(self):
        from gateway.platforms.base import BasePlatformAdapter, _ExtractedResponse
        from wechat_native.proactive import ReplyReceipt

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

            self.assertEqual(event._wn_delivered_files, frozenset())
            card.return_value = ReplyReceipt("微信发送回执\nMEDIA:/visible.txt", frozenset({("clip.gif", "a"*64)}))
            result = await self.adapter._extract_response_content("附上说明", event, "s",
                                                                   is_ephemeral_response=False)
            self.assertEqual(result.text_content, "这里是 GIF\n" + card.return_value.text)
            self.assertEqual(result.media_files, media)
            self.assertIs(event._wn_attachments, result)
            self.assertEqual(event._wn_delivered_files, card.return_value.files)
            extract.assert_awaited_with("附上说明", event, "s", is_ephemeral_response=False)
            result = await self.adapter._extract_response_content("已有回执", event, "s",
                                                                   is_ephemeral_response=False)
            self.assertEqual(result.text_content.count("微信发送回执"), 1)


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1" and
                     os.getenv("HERMES_HOME") == "/tmp/wn-check", "requires disposable Hermes test home")
class SandboxTest(unittest.TestCase):
    def test_real_profiles_and_reply_permissions(self):
        phone = Synthetic()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('wechat_native.service.config', return_value=(Path('/tmp/wn-check'),root,phone)):
                service = Service()
            service.friends_enabled = True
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
