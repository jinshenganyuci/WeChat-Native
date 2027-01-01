"""Ticketed, non-interrupting supplements for one authenticated WeChat turn."""
import asyncio
from contextvars import copy_context
import logging

from ..compat import native
from ..core.access import command_text
from . import favorites, restricted
from .inbound import prepare_inbound

log = logging.getLogger("wechat_native")


def same_turn(service, companion, profile, owner):
    if companion is None:
        return True
    event, token = companion
    return (service.route(event) == token
            and service.access.destination(event, token) == (profile, owner))


def prepare_pair(phone, anchor, companion, home, allowed):
    following, _ = companion
    text, file = (anchor, following) if anchor["data"]["kind"] == "text" else (following, anchor)
    fields = prepare_inbound(phone, file, home, allowed=allowed)
    fields["text"] = text["data"]["text"] + "\n\n" + fields["text"]
    return fields


class Dialog:
    def __init__(self):
        self.entry = asyncio.Condition()
        self.waiting = {}
        self.active = None
        self.users = 0

    def can_offer(self, seq):
        # When a turn ends during an image download, unread submissions
        # regain their original places ahead of a later /new or fresh text.
        for earlier, window in self.waiting.items():
            if earlier == seq:
                return True
            if window is None or window is not self.active:
                return False
        return False


class Window:
    def __init__(self, adapter, event, token, service, stop, companion=None):
        self.companion = companion
        self.adapter, self.event, self.token = adapter, event, token
        self.service, self.stop = service, stop
        self.loop = asyncio.get_running_loop()
        self.ready, self.done = asyncio.Event(), asyncio.Event()
        self.agent = None
        self.submissions = {}

    def bind(self, agent, source, session):
        # SessionExecution may run in the agent executor. Preserve Hermes'
        # routed profile context for vision, never the submitting task's.
        self.loop.call_soon_threadsafe(self._open, agent, source, session, copy_context())

    def _open(self, agent, source, session, context):
        if self.ready.is_set():
            return
        self.agent, self.source, self.session, self.context = agent, source, session, context
        self.ready.set()

    def close(self):
        self.done.set()
        self.ready.set()
        for receipt in self.submissions:
            # withdraw_steer returns True only for unread buffered/taken-back
            # input. A dispatched but unconfirmed request must never be replayed.
            self.submissions[receipt] = not self.agent.withdraw_steer(receipt)
            receipt.live, receipt.images = None, ()

    async def _images(self, fields):
        runner = self.adapter.gateway_runner
        paths, text = fields["media_urls"], fields["text"]
        scope = dict(source=self.source, session_key=self.session)
        mode = await asyncio.to_thread(runner._decide_image_input_mode, **scope)
        if mode == "native":
            parts, skipped = await asyncio.to_thread(native.build_native_content_parts, text, paths)
            images = [p for p in parts if p.get("type") == "image_url"]
            if skipped or len(images) != len(paths):
                raise ValueError("Incomplete image input")
            return text, images
        model, settings = await asyncio.to_thread(runner._resolve_session_agent_runtime, **scope)
        with native.scoped_runtime_main({**(settings or {}), "model": model}):
            enriched = await runner._enrich_message_with_vision(text, paths)
        for path in paths:
            enriched = enriched.replace(path, "[微信图片]")
        return enriched, []

    async def offer(self, event, token, prepared, companion=None):
        data = event["data"]
        if (token.partition(".")[0] != self.token.partition(".")[0]
                or data["kind"] not in ("image", "native_gif", "text", "file")
                or (data["kind"] == "text" and (command_text(data).lstrip().startswith("/")
                    or restricted.is_reset(data) or favorites.is_command(event)))):
            return None, prepared
        await self.ready.wait()
        if self.done.is_set() or not self.agent or getattr(self.agent, "api_mode", "") == "codex_app_server":
            return None, prepared

        ticket = self.adapter._tickets.get(self.event["event_id"])
        if not ticket:
            return None, prepared

        def live():
            return (not self.done.is_set() and not self.stop.is_set()
                    and self.adapter.service is self.service
                    and self.service.route(event) == token and self.service.route(self.event) == self.token
                    and same_turn(self.service, companion, ticket.profile, ticket.owner)
                    and same_turn(self.service, self.companion, ticket.profile, ticket.owner))

        if not await asyncio.to_thread(live):
            return None, prepared
        service = self.service
        profile, owner = await asyncio.to_thread(service.access.destination, event, token)
        if (not ticket.matches(self.source) or (profile, owner) != (ticket.profile, ticket.owner)
                or data["sender_id"] != self.source.user_id or data["conversation"]["id"] != ticket.chat):
            return None, prepared
        if prepared is None:
            async with self.adapter._fetches:
                if companion:
                    prepared = await asyncio.to_thread(prepare_pair, service.phone, event, companion,
                                                       service.profiles.path(profile), live)
                else:
                    prepared = await asyncio.to_thread(prepare_inbound, service.phone, event,
                                                       service.profiles.path(profile), allowed=live)
        text, images = prepared["text"], []
        picture = prepared.get("_group_picture")
        if picture and ticket.group:
            if "vision" in await asyncio.to_thread(service.profiles.group_actions, profile):
                text += "\n[本轮新增微信图片，可调用 vision_analyze]"
            else:
                picture = None
                text += "\n[群识图未启用或服务未配置]"
        if companion or data["kind"] == "file":
            # The steer channel transports text and image blocks only. Never
            # send a document to vision, truncate it, or turn a path into text.
            # A binary or non-inline document retains its original DOCUMENT turn.
            if prepared.get("media_urls"):
                if prepared.get("media_text_inlined") != [True]:
                    return None, prepared
                name = native.inert_references(prepared["media_filenames"][0]).replace("MEDIA:", "MEDIA：")
                text = f"「微信文件 {name}」\n{text}"
        elif prepared.get("media_urls"):
            text, images = await self.context.run(asyncio.create_task, self._images(prepared))
        if not await asyncio.to_thread(live) or self.done.is_set():
            return None, prepared
        receipt = native.steer_ticket(images, live)
        if picture:
            ticket.pictures.append(picture)
        if not self.agent.steer(text, ticket=receipt):
            if picture:
                ticket.pictures.pop()
            return None, prepared
        self.submissions[receipt] = False
        log.info("steer_submitted seq=%s kind=%s", event["seq"], data["kind"])
        return receipt, prepared
