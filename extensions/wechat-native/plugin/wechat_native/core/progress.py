"""Ephemeral, origin-bound turn indicators. Nothing here is replayed on startup."""
import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import hashlib
import logging
import time
from uuid import uuid4


log = logging.getLogger("wechat_native")
# Only these constants can become a notice. No identifiers, model tokens,
# tool arguments or results are accepted from the gateway.
_STAGES = {
    "queued": ("🕐", "正在排队"), "processing": ("⏳", "正在处理"),
    "receiving": ("📥", "正在接收附件"), "voice": ("🎙️", "正在转写语音"),
    "thinking": ("💭", "正在思考"), "search": ("🔍", "正在查询资料"),
    "browse": ("🌐", "正在浏览网页"), "file": ("📄", "正在处理文件"),
    "image": ("👀", "正在查看图片"), "generate": ("🎨", "正在生成图片"),
    "video": ("🎬", "正在处理视频"), "tool": ("⚙️", "正在执行任务"),
    "approval": ("🔐", "等待确认"), "sending": ("📤", "正在发回微信"),
}


class Notices:
    """Count attempts, even if the phone loses its response. Never repeat a phase."""
    def __init__(self):
        self.seen = set()
        self.last = 0

    def take(self, settings, chat_type, stage, elapsed):
        mode = settings[chat_type + "_mode"]
        # A private wait needs a human response. A previous thinking notice,
        # flood interval or smart cap must not make the wait invisible.
        urgent = chat_type == "dm" and stage == "approval" and settings["show_stage"]
        if (mode == "off" or stage == "sending" or elapsed < settings["delay_seconds"]
                or not urgent and self.seen and elapsed - self.last < settings["interval_seconds"]):
            return None
        if not settings["show_stage"] or stage not in _STAGES:
            stage = "processing"
        if stage in self.seen or (not urgent and mode == "simple" and self.seen):
            return None
        if not urgent and mode == "smart" and self.seen and (len(self.seen) >= 3 or stage in ("thinking", "processing")):
            return None
        self.seen.add(stage)
        self.last = elapsed
        emoji, label = _STAGES[stage]
        kind = "quote" if chat_type == "group" and settings["quote_groups"] else "text"
        return {"type": kind, "text": f"{emoji} {label}…"}


class ProgressTurn:
    """One monitor per admitted event. Lives across queuing and the real Hermes turn."""
    def __init__(self, service, event, token, stop):
        self.service, self.event, self.token, self.stop = service, event, token, stop
        self.store = service.progress
        self.pump = service.pump
        self.key = uuid4().hex
        self.chat_type = "group" if event["data"]["conversation"]["type"] == "room" else "dm"
        self.started = time.time()
        self.start_tick = time.monotonic()
        self.stage = "queued"
        self.ended = False
        self.final = False
        self.notices = Notices()
        self.wake = asyncio.Event()
        self.stop_typing = asyncio.Event()
        self.loop = asyncio.get_running_loop()
        self.task = self.loop.create_task(self._monitor())

    def set_stage(self, stage):
        # Tool callbacks can run in executor threads.
        if not self.ended and not self.final and stage in _STAGES:
            self.loop.call_soon_threadsafe(self._change, stage)

    def _change(self, stage):
        if not self.ended and not self.final and stage != self.stage:
            self.stage = stage
            self.wake.set()

    def sending(self):
        self.final = True
        self.stage = "sending"
        self.stop_typing.set()
        self.wake.set()

    async def failed(self):
        # Only a verified failed turn without a final response can stage this
        # fallback. Never forward a gateway exception or replace a sent reply.
        with suppress(Exception):
            settings = await asyncio.to_thread(self.store.read)
            if settings[self.chat_type + "_mode"] != "off" and await asyncio.to_thread(self._live):
                self.sending()
                await asyncio.to_thread(self.pump.stage, self.event, self.token, "⚠️ 处理失败，请稍后重试。")

    async def close(self):
        self.ended = True
        self.stop_typing.set()
        self.wake.set()
        await asyncio.shield(self.task)

    def _live(self):
        return (not self.ended and not self.final and not self.stop.is_set()
                and self.service.pump is self.pump and self.pump is not None
                and self.pump.live_turn(self.event, self.token)
                and not self.ended and not self.final and not self.stop.is_set())

    def _notice(self, stage, settings, content):
        phone = self.service.phone
        if content["type"] == "quote":
            if not self._live():
                return
            phone.require_capability("quote", "send", timeout=2)
        if self.store.read() != settings or not self._live() or self.stage != stage:
            return
        event = self.event
        key = hashlib.sha256(f'{self.pump.scope}:{event["event_id"]}:{len(self.notices.seen)}'.encode()).hexdigest()
        # A short, online-only phone action with its own key. A crash cannot
        # resubmit: the pump never restarts an already claimed agent turn.
        phone.submit("wn-progress-" + key, {
            "action": "send", "binding": self.pump.binding, "target": event["data"]["conversation"],
            "reply_to_event_id": event["event_id"], "offline_policy": "reject", "content": content,
            "deadline": datetime.fromtimestamp(time.time() + 5, timezone.utc).isoformat(),
        })

    async def _typing(self):
        phone = self.service.phone
        try:
            if not await asyncio.to_thread(self._live):
                return
            settings = await asyncio.to_thread(self.store.read)
            if not settings["typing"] or self.stop_typing.is_set() or self.stop.is_set():
                return
            await asyncio.to_thread(phone.typing, self.event, True)
            # A native indication has its own lifetime. Never refresh it by
            # synthesizing changes in the user's input field.
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.stop_typing.wait(), timeout=15)
            await asyncio.to_thread(phone.typing, self.event, False)
        except Exception as exc:
            log.debug("typing unavailable (%s)", type(exc).__name__)

    async def _monitor(self):
        typing = None
        last_touch, shown = -10, None
        try:
            while not self.ended and not self.stop.is_set():
                self.wake.clear()
                settings = await asyncio.to_thread(self.store.read)
                if self.ended or self.stop.is_set():
                    break
                elapsed = time.monotonic() - self.start_tick
                stage = self.stage
                if shown != stage or elapsed - last_touch >= 10:
                    await asyncio.to_thread(self.store.touch, self.key, self.chat_type,
                                            _STAGES[stage][1], self.started)
                    last_touch, shown = elapsed, stage
                if (typing is None and self.chat_type == "dm" and settings["typing"]
                        and self.service.typing_supported
                        and stage not in ("queued", "sending") and elapsed < 10 and not self.final):
                    typing = self.loop.create_task(self._typing())
                elif typing is not None and not settings["typing"]:
                    self.stop_typing.set()
                content = self.notices.take(settings, self.chat_type, stage, elapsed)
                if content and not self.final and not self.ended:
                    try:
                        await asyncio.to_thread(self._notice, stage, settings, content)
                    except Exception as exc:
                        log.debug("progress unavailable (%s)", type(exc).__name__)
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), timeout=1)
        except Exception as exc:
            log.warning("progress monitor unavailable (%s)", type(exc).__name__)
        finally:
            self.ended = True
            self.stop_typing.set()
            with suppress(Exception):
                await asyncio.to_thread(self.store.clear, self.key)
            if typing is not None:
                await typing
