"""Progress is ephemeral and authenticated separately from the final reply."""
import asyncio
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from test_pump import Device
from wechat_native.phone import PhoneError
from wechat_native import progress
from wechat_native.pump import Pump


SETTINGS = dict(dm_mode="smart", group_mode="simple", delay_seconds=10,
                interval_seconds=30, show_stage=True, quote_groups=True, typing=True)
ROOM = dict(conversation={"type": "room", "id": "1@chatroom"}, mentions_self=True,
            mentions_verified=True, native_mentions=["wxid_bot"])
GRANT = "grant-1"


class NoticePolicyTests(unittest.TestCase):
    def test_group_delay_quote_and_one_notice(self):
        notices = progress.Notices()
        self.assertIsNone(notices.take(SETTINGS, "group", "queued", 9.99))
        self.assertEqual(notices.take(SETTINGS, "group", "queued", 10),
                         {"type": "quote", "text": "🕐 正在排队…"})
        self.assertIsNone(notices.take(SETTINGS, "group", "search", 50))
        self.assertIsNone(notices.take(SETTINGS, "group", "sending", 90))

    def test_smart_waits_between_distinct_substantive_stages_and_caps_at_three(self):
        notices = progress.Notices()
        self.assertEqual(notices.take(SETTINGS, "dm", "thinking", 10),
                         {"type": "text", "text": "💭 正在思考…"})
        self.assertIsNone(notices.take(SETTINGS, "dm", "search", 39.99))
        self.assertIsNotNone(notices.take(SETTINGS, "dm", "search", 40))
        self.assertIsNone(notices.take(SETTINGS, "dm", "search", 70))
        self.assertIsNone(notices.take(SETTINGS, "dm", "processing", 70))
        self.assertIsNotNone(notices.take(SETTINGS, "dm", "file", 70))
        self.assertIsNone(notices.take(SETTINGS, "dm", "image", 100))

    def test_dm_approval_visible_once_even_after_thinking_or_smart_cap(self):
        for mode in ("simple", "smart", "detailed"):
            cfg = dict(SETTINGS, dm_mode=mode)
            notices = progress.Notices()
            self.assertIsNotNone(notices.take(cfg, "dm", "thinking", 10))
            if mode == "smart":
                self.assertIsNotNone(notices.take(cfg, "dm", "search", 40))
                self.assertIsNotNone(notices.take(cfg, "dm", "file", 70))
            self.assertEqual(notices.take(cfg, "dm", "approval", notices.last + 1),
                             {"type": "text", "text": "🔐 等待确认…"})
            self.assertIsNone(notices.take(cfg, "dm", "approval", 180))
        for mode, cfg in (("group", SETTINGS), ("dm", dict(SETTINGS, show_stage=False)),
                          ("dm", dict(SETTINGS, dm_mode="off"))):
            notices = progress.Notices()
            notices.take(cfg, mode, "thinking", 10)
            self.assertIsNone(notices.take(cfg, mode, "approval", 11))

    def test_detailed_can_indicate_additional_distinct_stages(self):
        notices = progress.Notices()
        detailed = {**SETTINGS, "group_mode": "detailed", "quote_groups": False}
        for i, stage in enumerate(("queued", "receiving", "thinking", "search", "file")):
            result = notices.take(detailed, "group", stage, 10 + 30 * i)
            self.assertIsNotNone(result, stage)
            self.assertEqual(result["type"], "text")
        self.assertIsNone(notices.take(detailed, "group", "receiving", 300))

    def test_disabled_and_generic_modes_do_not_expose_stage_data(self):
        for stage in ("search", "secret model output"):
            notices = progress.Notices()
            self.assertIsNone(notices.take({**SETTINGS, "dm_mode": "off"}, "dm", stage, 10))
            generic = {**SETTINGS, "dm_mode": "detailed", "show_stage": False}
            self.assertEqual(notices.take(generic, "dm", stage, 10),
                             {"type": "text", "text": "⏳ 正在处理…"})
            self.assertIsNone(notices.take(generic, "dm", "tool", 45))


class ProgressTurnTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.loop = asyncio.get_running_loop()
        self.elapsed = 0
        self.wall = 1700000000
        clock = patch.object(progress, "time", SimpleNamespace(
            time=lambda: self.wall, monotonic=lambda: self.elapsed))
        clock.start()
        self.addCleanup(clock.stop)
        self.device = Device()
        self.device.typing = Mock()
        self.device.require_capability = Mock(return_value={"enabled": True})
        self.route = Mock(return_value=GRANT)
        self.future = Future()
        self.dispatch = Mock(return_value=self.future)
        self.pump = Pump(Path(temp.name) / "events.sqlite", self.device, self.route, self.dispatch)
        self.addCleanup(self.pump.close)
        self.settings = dict(SETTINGS)
        self.store = Mock()
        self.store.read.side_effect = lambda: dict(self.settings)
        self.stop = threading.Event()
        self.service = SimpleNamespace(phone=self.device, pump=self.pump, progress=self.store,
                                       typing_supported=True)

    def open_turn(self, **data):
        event = self.device.add(**data)
        self.pump.step()
        self.dispatch.assert_called_once_with(event, GRANT)
        self.assertTrue(self.pump.live_turn(event, GRANT))
        turn = progress.ProgressTurn(self.service, event, GRANT, self.stop)
        self.addAsyncCleanup(turn.close)
        return turn

    async def test_rejected_group_notice_does_not_consume_the_final_reply(self):
        turn = self.open_turn(**ROOM)
        reached = asyncio.Event()
        original = self.device.submit

        def submit(key, request):
            if key.startswith("wn-progress-"):
                self.device.posts.append((key, request))
                self.loop.call_soon_threadsafe(reached.set)
                raise PhoneError(503, "not_ready")
            return original(key, request)

        self.device.submit = submit
        self.elapsed = 10
        await asyncio.wait_for(reached.wait(), timeout=3)
        key, notice = self.device.posts[0]
        self.assertEqual(notice["target"], ROOM["conversation"])
        self.assertEqual(notice["binding"], self.device.binding)
        self.assertEqual(notice["reply_to_event_id"], turn.event["event_id"])
        self.assertEqual(notice["offline_policy"], "reject")
        self.assertEqual(notice["content"], {"type": "quote", "text": "🕐 正在排队…"})
        self.assertEqual(datetime.fromisoformat(notice["deadline"]).timestamp(), self.wall + 5)
        self.device.require_capability.assert_called_once()
        self.assertEqual(self.device.require_capability.call_args.args, ("quote", "send"))
        self.device.typing.assert_not_called()
        self.assertEqual(self.pump.db.execute("SELECT count(*) FROM wn_outbox").fetchone()[0], 0)

        turn.sending()
        self.assertTrue(self.pump.stage(turn.event, GRANT, "answer"))
        self.future.set_result(None)
        await turn.close()
        self.pump.step()
        self.assertEqual(len(self.device.posts), 2)
        answer_key, answer = self.device.posts[1]
        self.assertNotEqual(answer_key, key)
        self.assertEqual(answer["content"], {"type": "quote", "text": "answer"})
        self.assertEqual(answer["reply_to_event_id"], turn.event["event_id"])
        self.assertFalse(self.device.lookups)
        self.store.clear.assert_called_once_with(turn.key)

    async def test_private_typing_remains_independent_of_text_mode(self):
        self.settings.update(dm_mode="off")
        turn = self.open_turn()
        signaled = asyncio.Event()

        def finish():
            turn.sending()
            signaled.set()

        def typing(_event, active):
            if active:
                self.loop.call_soon_threadsafe(finish)

        self.device.typing.side_effect = typing
        turn.set_stage("thinking")
        await asyncio.wait_for(signaled.wait(), timeout=3)
        await turn.close()
        self.assertEqual(self.device.typing.call_args_list, [call(turn.event, True), call(turn.event, False)])
        self.assertFalse(self.device.posts)

    async def test_disabling_typing_stops_a_running_indication(self):
        turn = self.open_turn()
        started, stopped = asyncio.Event(), asyncio.Event()

        def typing(_event, active):
            self.loop.call_soon_threadsafe((started if active else stopped).set)

        self.device.typing.side_effect = typing
        turn.set_stage("thinking")
        await asyncio.wait_for(started.wait(), timeout=3)
        self.settings.update(typing=False)
        turn.set_stage("search")
        await asyncio.wait_for(stopped.wait(), timeout=3)
        self.assertTrue(self.pump.live_turn(turn.event, GRANT))
        await turn.close()
        self.assertEqual(self.device.typing.call_args_list, [call(turn.event, True), call(turn.event, False)])

    async def test_previous_phone_gets_delayed_text_when_typing_is_unavailable(self):
        turn = self.open_turn()
        self.service.typing_supported = False
        self.elapsed = 10
        reached = asyncio.Event()
        orig = self.device.submit

        def submit(key, request):
            result = orig(key, request)
            self.loop.call_soon_threadsafe(reached.set)
            return result

        self.device.submit = submit
        await asyncio.wait_for(reached.wait(), timeout=3)
        await turn.close()
        self.device.typing.assert_not_called()
        self.device.require_capability.assert_not_called()
        self.assertEqual([action["content"] for _, action in self.device.posts],
                         [{"type": "text", "text": "🕐 正在排队…"}])

    async def test_notice_refuses_changed_settings_revoked_grant_and_expired_origin(self):
        turn = self.open_turn(**ROOM)
        content = progress.Notices().take(SETTINGS, "group", "queued", 10)

        async def submit():
            await asyncio.to_thread(turn._notice, "queued", SETTINGS, content)
            self.assertFalse(self.device.posts)

        # The user disables group progress while the phone checks quote support.
        self.device.require_capability.side_effect = lambda *_a, **_kw: self.settings.update(group_mode="off")
        await submit()
        self.device.require_capability.side_effect = None
        self.settings.update(group_mode="simple")
        self.route.return_value = None
        await submit()
        self.route.return_value = GRANT
        self.assertTrue(self.pump.live_turn(turn.event, GRANT))
        with self.pump.db:
            self.pump.db.execute("UPDATE wn_inbox SET expires=0 WHERE event_id=?", (turn.event["event_id"],))
        await submit()
        await turn.close()

    async def test_quote_refusal_never_falls_back_to_plain_group_text(self):
        turn = self.open_turn(**ROOM)
        reached = asyncio.Event()

        def unsupported(*_args, **_kwargs):
            self.loop.call_soon_threadsafe(reached.set)
            raise PhoneError(422, "unsupported_capability")

        self.device.require_capability.side_effect = unsupported
        self.elapsed = 10
        await asyncio.wait_for(reached.wait(), timeout=3)
        await turn.close()
        self.assertFalse(self.device.posts)
        self.assertTrue(self.pump.stage(turn.event, GRANT, "answer"))

    async def test_off_skips_notices_but_keeps_dashboard_state(self):
        self.settings.update(dm_mode="off")
        turn = self.open_turn()
        self.elapsed = 40
        touched = asyncio.Event()
        self.store.touch.side_effect = lambda *_args: self.loop.call_soon_threadsafe(touched.set)
        await asyncio.wait_for(touched.wait(), timeout=3)
        await turn.close()
        self.assertFalse(self.device.posts)
        self.device.typing.assert_not_called()
        self.store.clear.assert_called_once_with(turn.key)

    async def test_failed_turn_uses_one_safe_terminal_reply(self):
        turn = self.open_turn()
        await turn.failed()
        await turn.failed()
        await turn.close()
        self.future.set_result(None)
        self.pump.step()
        self.assertEqual([req["content"]["text"] for _, req in self.device.posts],
                         ["⚠️ 处理失败，请稍后重试。"])

    async def test_forged_group_mention_does_not_open_a_turn(self):
        self.device.add(**{**ROOM, "mentions_verified": False})
        self.pump.step()
        self.dispatch.assert_not_called()
        self.assertFalse(self.device.posts)
        self.device.typing.assert_not_called()
