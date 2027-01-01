"""Isolation, native ticket settlement and fallback at the tool boundary."""
import asyncio
import os
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_hermes import Synthetic


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1", "requires isolated Hermes")
class SteeringTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from agent import interrupt_control
        from wechat_native.hermes import steering
        from wechat_native.adapter import Delivery
        self.host = interrupt_control
        if not hasattr(interrupt_control, "WeChatSteer"):
            # Standalone cron/project gates mount only a subset of the
            # generated runtime. Still test the actual pinned host edits.
            import runpy
            from pathlib import Path
            generator = runpy.run_path(str(Path(__file__).resolve().parents[1] / "compat/cron.py"))
            source = Path(interrupt_control.__file__).resolve().parents[1]
            rel = "agent/interrupt_control.py"
            namespace = vars(interrupt_control).copy()
            exec(compile(generator["_generate"](source, [rel])[rel], rel, "exec"), namespace)
            self.host = NS(**namespace)
            self.enterContext(patch.object(interrupt_control, "WeChatSteer", self.host.WeChatSteer, create=True))
        self.agent = self.host.InterruptControlMixin()
        self.phone = Synthetic()
        self.initial = self.phone.message("alice", "start")
        self.service = Mock(phone=self.phone)
        self.service.route.side_effect = lambda event: "lease." + event["event_id"]
        self.service.access.destination.return_value = ("friend", False)
        token = self.service.route(self.initial)
        ticket = Delivery(self.initial, token, "friend", False, "thread")
        source = NS(platform=NS(value="wechat_native"), message_id=self.initial["event_id"],
                    user_id="alice", chat_id="alice", chat_type="dm", thread_id="thread", profile="friend")
        self.adapter = NS(service=self.service, _tickets={source.message_id: ticket},
                          _fetches=asyncio.Semaphore(1), gateway_runner=Mock())
        self.window = steering.Window(self.adapter, self.initial, token, self.service, threading.Event())
        self.window.bind(self.agent, source, "fixture")
        await self.window.ready.wait()

    async def offer(self, event, prepared=None):
        return (await self.window.offer(event, self.service.route(event), prepared))[0]

    async def test_no_command_other_user_room_or_new_grant_can_steer(self):
        for event in (self.phone.message("alice", "/reset"), self.phone.message("alice", "/new"),
                      self.phone.message("bob", "another user"), self.phone.message("alice", "room", True, True)):
            self.assertIsNone(await self.offer(event))
        msg = self.phone.message("alice", "different grant")
        self.assertIsNone((await self.window.offer(msg, "new.proof", None))[0])
        self.service.access.destination.return_value = ("default", True)
        self.assertIsNone(await self.offer(msg))
        self.assertIsNone(self.agent._drain_pending_steer())

    async def test_steer_only_complete_inline_file_without_local_path(self):
        msg = self.phone.message("alice", "file")
        msg["data"]["kind"] = "file"
        fields = dict(text="report contents", media_urls=["/secret/cache/path.md"],
                      media_text_inlined=[False], media_filenames=["report.md"])
        self.assertIsNone(await self.offer(msg, fields))
        self.assertIsNone(self.agent._drain_pending_steer())
        fields["media_text_inlined"] = [True]
        self.assertIsNotNone(await self.offer(msg, fields))
        text = self.agent._drain_pending_steer()
        self.assertIn("report.md", text)
        self.assertIn("report contents", text)
        self.assertNotIn("/secret/", text)
        self.window.close()

    async def test_pair_grant_must_remain_current_during_steer(self):
        event = self.phone.message("alice", "caption")
        other = self.phone.message("alice", "file")
        other["data"]["kind"] = "file"
        result, _ = await self.window.offer(event, self.service.route(event), {"text": "private"},
                                            (other, "lease.revoked"))
        self.assertIsNone(result)
        self.assertIsNone(self.agent._drain_pending_steer())

    async def test_buffered_and_returned_steers_are_available_for_followup_exactly_once(self):
        a = await self.offer(self.phone.message("alice", "one"))
        text = self.agent._drain_pending_steer()
        row = {"role": "user", "content": text}
        self.host.stage_steer_row(self.agent, text, row)
        self.assertEqual(self.host.take_back_undispatched_steers(self.agent, [row]), 1)
        b = await self.offer(self.phone.message("alice", "one"))
        self.window.close()
        self.assertEqual(self.window.submissions, {a: False, b: False})
        self.assertIsNone(self.agent._drain_pending_steer())

    async def test_dispatched_steer_never_replays_even_if_response_was_lost(self):
        a = await self.offer(self.phone.message("alice", "one"))
        text = self.agent._drain_pending_steer()
        self.host.stage_steer_row(self.agent, text, {"role": "user", "content": text})
        self.host.note_model_dispatch(self.agent)
        b = await self.offer(self.phone.message("alice", "one"))
        self.window.close()
        self.assertEqual(self.window.submissions, {a: True, b: False})
        self.assertIsNone(self.agent._drain_pending_steer())

    async def test_withdraws_revoked_lease_before_model_request_without_dropping_unrelated_steer(self):
        receipt = await self.offer(self.phone.message("alice", "private"))
        self.agent.steer("ordinary steer")
        self.service.route.side_effect = lambda _: None
        self.assertEqual(self.agent._drain_pending_steer(), "ordinary steer")
        self.window.close()
        self.assertFalse(self.window.submissions[receipt])

    async def test_text_model_uses_session_vision_with_no_cache_path_in_supplement(self):
        runner = self.adapter.gateway_runner
        runner._decide_image_input_mode.return_value = "text"
        runner._resolve_session_agent_runtime.return_value = ("fixture", {})
        runner._enrich_message_with_vision = AsyncMock(return_value="visible data /private/cache.png")
        receipt = await self.offer(self.phone.message("alice", "test"),
                                   {"text": "[微信图片]", "media_urls": ["/private/cache.png"]})
        self.assertIsNotNone(receipt)
        self.assertEqual(self.agent._drain_pending_steer(), "visible data [微信图片]")
        runner._enrich_message_with_vision.assert_awaited_once()
        self.window.close()

    async def test_fifo_when_tool_finishes_during_image_transfer_before_reset(self):
        from wechat_native.hermes.steering import Dialog
        dialog = Dialog()
        dialog.active = self.window
        dialog.waiting[2] = self.window
        dialog.waiting[3] = dialog.waiting[4] = None
        self.assertTrue(dialog.can_offer(3))
        self.assertFalse(dialog.can_offer(4))
        dialog.active = None
        self.assertFalse(dialog.can_offer(3))
        self.assertTrue(dialog.can_offer(2))
        del dialog.waiting[2]
        self.assertTrue(dialog.can_offer(3))
        self.assertFalse(dialog.can_offer(4))
