"""Native Hermes messaging adapter. The paired phone is the sole send authority."""
import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import logging
import threading
from types import SimpleNamespace

from .turn_context import turn_slot
from ..compat.native import Platform
from ..compat.native import BasePlatformAdapter, MessageEvent, SendResult, _ExtractedResponse
from ..compat.native import ProfileRoute

from . import activation, applications, favorites, group_resources, owner_room, proactive, progress_signals, projects, routines, webctx
from .inbound import InboundError, prepare_inbound
from .outbound import has_media, stage_response
from . import restricted, steering
from ..core.progress import ProgressTurn
from .service import Service, AccessError

log = logging.getLogger("wechat_native")
_final = turn_slot("wechat_native_final")
_GROUP_TOOL = "wechat_group_resources"
_GROUP_THREAD = "room-"


@dataclass(frozen=True)
class Delivery:
    event: dict
    token: str
    profile: str
    owner: bool
    thread: str
    pictures: list = field(default_factory=list, init=False, compare=False, repr=False)
    application_receipts: list = field(default_factory=list, init=False, compare=False, repr=False)
    capabilities: str = field(default="", init=False, compare=False, repr=False)
    progress: ProgressTurn | None = field(default=None, compare=False, repr=False)

    @property
    def chat(self):
        return self.event["data"]["conversation"]["id"]

    @property
    def group(self):
        """Set by the paired daemon and verified by Access, never inferred from a profile name."""
        return self.event["data"].get("room_grant") is True

    def matches(self, source):
        data = self.event["data"]
        return (source.platform.value == "wechat_native"
                and source.message_id == self.event["event_id"]
                and source.user_id == data["sender_id"] and source.chat_id == self.chat
                and source.chat_type == ("dm" if data["conversation"]["type"] == "contact" else "group")
                and source.thread_id == self.thread and (source.profile or "default") == self.profile)


class NativeAdapter(BasePlatformAdapter):
    # The phone does not support editing a partial text or replaying a lost
    # reply without its origin. The mobile ledger owns splits and retries.
    SUPPORTS_MESSAGE_EDITING = False
    SUPPORTS_NATIVE_STREAMING = False
    supports_async_delivery = False
    file_new_session = staticmethod(projects.file_new_session)
    direct_schedule_consent = staticmethod(routines.direct_schedule_consent)
    manual_native_routine = staticmethod(routines.manual_signer)
    isolate_native_routine = staticmethod(routines.isolate_execution)

    def __init__(self, config):
        super().__init__(config=config, platform=Platform("wechat_native"))
        self.worker = self.halt = self.service = None
        self._tickets = {}
        self._routing = asyncio.Lock()
        self._flattened = set()
        self._fetches = asyncio.Semaphore(3)
        self._conversations = {}

    @staticmethod
    def bind_native_routine(job, *, dashboard=False, updated_fields=None):
        return routines.bind(job, dashboard=dashboard, updated_fields=updated_fields)

    def deliver_native_routine(self, job, target, text, media_files, *, for_failure=False,
                               force_document=False):
        return routines.deliver(self, job, target, text, media_files, for_failure=for_failure,
                                force_document=force_document)

    async def connect(self, *, is_reconnect=False):
        if self.worker and self.worker.is_alive():
            return not self.halt.is_set()
        try:
            service = await asyncio.to_thread(Service)
        except Exception as exc:
            log.error("initialization failed (%s)", type(exc).__name__)
            return False
        self.service = service
        self.halt = stop = threading.Event()
        loop = asyncio.get_running_loop()

        def schedule(event, token, companion=None):
            if stop.is_set():
                raise RuntimeError("disconnecting")
            return asyncio.run_coroutine_threadsafe(self._dispatch(event, token, service, stop, companion), loop)

        schedule.reply_pair = schedule

        # A private /群撤销 runs on the pump worker, not the dashboard.
        # Notify this gateway directly even without a control socket. The
        # profile lock, not the notification, proves it has been released.
        def request_rescan():
            if not stop.is_set() and self.service is service:
                async def rescan():
                    try:
                        await self.gateway_runner.reconcile_served_profiles(reason="wechat_native")
                    except Exception as exc:
                        log.warning("group_rescan_pending reason=%s", type(exc).__name__)
                loop.call_soon_threadsafe(lambda: asyncio.create_task(rescan()))

        service.profiles.request_rescan = request_rescan
        self.worker = threading.Thread(target=service.run, args=(stop, schedule), daemon=True, name="wn-events")
        self.worker.start()
        self._mark_connected()
        return True

    async def disconnect(self):
        if self.worker:
            self.halt.set()
            await asyncio.to_thread(self.worker.join, 3)
        self._tickets.clear()
        self._mark_disconnected()

    async def _source(self, ticket):
        """A primary bot with native per-person routes. Never use the launch
        profile as a fallback for a missing or not yet hosted friend."""
        from ..compat.native import authority_for_home

        runner = self.gateway_runner
        data = ticket.event["data"]
        sender = data["sender_id"]
        profile = ticket.profile
        if ((profile == "default") != ticket.owner or ticket.group and (
                ticket.owner or data["conversation"]["type"] != "room" or not ticket.thread.startswith(_GROUP_THREAD))):
            raise AccessError("智能体归属校验失败")
        async with self._routing:
            multiplexed = bool(runner.config.multiplex_profiles)
            if not multiplexed and not ticket.owner:
                raise AccessError("Hermes 多智能体路由未启用")
            home = self.service.profiles.path(profile)
            if multiplexed:
                if authority_for_home(runner, home) is None:
                    await runner.reconcile_served_profiles(reason="wechat_native")
            else:
                from ..compat.native import get_default_hermes_root, get_process_hermes_home

                # Standalone ingress uses the launch authority and leaves
                # source.profile unset. Only the verified owner may use it.
                if home != get_default_hermes_root() or home != get_process_hermes_home():
                    raise AccessError("智能体归属校验失败")
            if authority_for_home(runner, home) is None:
                raise AccessError("智能体尚未就绪")
            if not ticket.owner and profile not in getattr(self, "_flattened", ()):
                try:
                    store = authority_for_home(runner, home).persistence
                    await asyncio.to_thread(projects.flatten_legacy, store, ticket.chat if ticket.group else None)
                    self._flattened.add(profile)
                except Exception as exc:
                    log.warning("project_migration_pending (%s)", type(exc).__name__)
            # Native authority revalidates routes when it receives and
            # restores an event. Keep this exact route through that turn.
            # It is scoped to a room, speaker and grant, independent of DMs.
            route = None
            if ticket.group:
                route = ProfileRoute(name=_group_route_name(ticket), platform=self.platform.value,
                                     user_id=sender, chat_id=ticket.chat, thread_id=ticket.thread,
                                     profile=profile)
                runner.config.profile_routes = [route, *runner.config.profile_routes]
            elif multiplexed:
                # Only replace the route this adapter owns. Native admission
                # checks the route again before executing the turn.
                route_name = "wechat_native:" + hashlib.sha256(sender.encode()).hexdigest()
                routes = [r for r in runner.config.profile_routes if r.name != route_name]
                if profile != "default":
                    routes.append(ProfileRoute(name=route_name, platform=self.platform.value,
                                               user_id=sender, profile=profile))
                runner.config.profile_routes = sorted(routes, key=lambda r: r.specificity, reverse=True)
            try:
                source = self.build_source(chat_id=ticket.chat, user_id=sender,
                    chat_type="dm" if data["conversation"]["type"] == "contact" else "group",
                    message_id=ticket.event["event_id"], thread_id=ticket.thread, role_authorized=True)
                identity = self._canonicalize(source)
                if (not identity or identity.multiplexed != multiplexed or identity.runtime_home != home
                        or identity.runtime_profile != profile or not ticket.matches(source)
                        or (not multiplexed and (identity.authorization_home != home
                                                 or identity.transport_profile != "default"
                                                 or source.profile is not None))):
                    raise AccessError("智能体归属校验失败")
                return source
            except BaseException:
                if route is not None:
                    runner.config.profile_routes = [entry for entry in runner.config.profile_routes if entry is not route]
                raise

    def bind_steering(self, agent, source, session):
        dialog = self._conversations.get((source.user_id, source.chat_id))
        active = dialog.active if dialog else None
        ticket = self._tickets.get(source.message_id)
        if active and ticket and ticket.event is active.event and ticket.matches(source):
            active.bind(agent, source, session)

    async def _dispatch(self, event, token, service, stop, companion=None):
        key = (event["data"]["sender_id"], event["data"]["conversation"]["id"])
        dialog = self._conversations.setdefault(key, steering.Dialog())
        dialog.users += 1
        seq = event["seq"]
        dialog.waiting[seq] = None
        prepared = None
        try:
            while not stop.is_set():
                # Only admission is serialized. Later messages can join the
                # current task while it is inside a long tool batch.
                async with dialog.entry:
                    await dialog.entry.wait_for(lambda: dialog.can_offer(seq))
                    window = dialog.active
                    if window is None:
                        dialog.active = steering.Window(self, event, token, service, stop, companion)
                        del dialog.waiting[seq]
                        dialog.entry.notify_all()
                        break
                    try:
                        receipt, prepared = await window.offer(event, token, prepared, companion)
                    except Exception as exc:
                        log.warning("steer_fallback seq=%s reason=%s", event["seq"], type(exc).__name__)
                        receipt = None
                    # Only accepted input may be followed into this window.
                    # Commands, other media and rotated leases remain barriers.
                    dialog.waiting[seq] = window if receipt else None
                    dialog.entry.notify_all()
                await window.done.wait()
                if receipt and window.submissions[receipt]:
                    return "steered"
            else:
                return
            progress = ProgressTurn(service, event, token, stop)
            try:
                await self._handle_turn(event, token, service, stop, progress, prepared, companion)
                if companion:
                    # The first ticket owns the final answer. The second ticket
                    # was consumed in that turn and must never reply separately.
                    return "steered"
            finally:
                active, dialog.active = dialog.active, None
                active.close()
                await progress.close()
        finally:
            if seq in dialog.waiting:
                async with dialog.entry:
                    del dialog.waiting[seq]
                    dialog.entry.notify_all()
            dialog.users -= 1
            if not dialog.users:
                self._conversations.pop(key, None)

    async def _handle_turn(self, event, token, service, stop, progress, prepared=None, companion=None):
        while not stop.is_set():
            runner = self.gateway_runner
            if (runner and runner.adapters.get(self.platform) is self and self._message_handler
                    and not getattr(runner, "_startup_restore_in_progress", False)):
                break
            await asyncio.sleep(.2)
        if stop.is_set() or self.service is not service:
            return
        key = event["event_id"]
        group_route = None
        try:
            profile, owner = await asyncio.to_thread(service.access.destination, event, token)
            # A new grant gets a new native session even if the same person
            # later reuses the same profile. No credential goes in the event.
            thread = hashlib.sha256(token.partition(".")[0].encode()).hexdigest()[:24]
            if event["data"].get("room_grant") is True:
                if owner or profile == "default":
                    raise AccessError("群授权不能使用管理员身份")
                # The grant component includes the sender. Keep it in the
                # thread even if Hermes is configured to share room sessions.
                thread = _GROUP_THREAD + thread
            ticket = Delivery(event, token, profile, owner, thread, progress=progress)
            progress.set_stage("processing")

            def allowed():
                return (not stop.is_set() and self.service is service and service.route(event) == token
                        and steering.same_turn(service, companion, profile, owner))

            if not ticket.group and applications.is_command(event):
                if favorites.owner_ticket(ticket):
                    reply = await asyncio.to_thread(applications.command, service, ticket, allowed)
                    if service.pump and reply and await asyncio.to_thread(allowed):
                        progress.sending()
                        await asyncio.to_thread(service.pump.stage, event, token, reply)
                return
            if not ticket.group and favorites.is_command(event):
                if favorites.owner_ticket(ticket) or owner_room.eligible(ticket):
                    async with self._fetches:
                        reply = await asyncio.to_thread(favorites.command, service, event, token, live=allowed)
                    if reply and service.pump and await asyncio.to_thread(allowed):
                        progress.sending()
                        await asyncio.to_thread(service.pump.stage, event, token, reply)
                return
            for delay in (1, 3, 8, 0):
                try:
                    source = await self._source(ticket)
                    break
                except AccessError as exc:
                    if not delay or not await asyncio.to_thread(allowed):
                        log.error("profile_start_failed seq=%s reason=%s", event["seq"], exc)
                        return
                    log.warning("profile_start_retry seq=%s reason=%s", event["seq"], exc)
                    await asyncio.sleep(delay)
                    if not await asyncio.to_thread(allowed):
                        return
            if ticket.group:
                group_route = _group_route_name(ticket)
            if not await asyncio.to_thread(allowed):
                return

            if not owner and restricted.is_reset(event["data"]):
                # The dialog lock covers the whole operation. Never enable
                # slash dispatch or run the global /new teardown hooks.
                try:
                    await restricted.reset(runner, service.profiles.path(profile), ticket, source)
                    reply = "已为你开启新会话，接下来的对话不会带上之前的聊天上下文。"
                except Exception as exc:
                    log.error("session_reset_failed seq=%s reason=%s", event["seq"], type(exc).__name__)
                    reply = "未能确认新会话已建立，请稍后再试。"
                if service.pump and await asyncio.to_thread(allowed):
                    progress.sending()
                    await asyncio.to_thread(service.pump.stage, event, token, reply)
                return

            try:
                async with self._fetches:
                    if not await asyncio.to_thread(allowed):
                        return
                    kind = "file" if companion else event["data"]["kind"]
                    if kind not in ("text", "quote"):
                        progress.set_stage("voice" if kind == "voice" else "receiving")
                    if prepared is not None:
                        fields = prepared
                    elif companion:
                        fields = await asyncio.to_thread(steering.prepare_pair, service.phone, event,
                                                         companion, service.profiles.path(profile), allowed)
                    else:
                        fields = await asyncio.to_thread(
                            prepare_inbound, service.phone, event, service.profiles.path(profile), allowed=allowed,
                            resolve_quote=lambda: service.pump.quoted_media(event, token, owner=ticket.owner)
                            if service.pump else None)
            except InboundError as exc:
                if service.pump and await asyncio.to_thread(allowed):
                    progress.sending()
                    await asyncio.to_thread(service.pump.stage, event, token, str(exc))
                return
            if not await asyncio.to_thread(allowed):
                return
            # Hermes' per-chat "all" preference takes precedence over the
            # adapter's auto-TTS probe. Discard only this platform chat's stale
            # setting before it can trigger synthesis on a new phone turn.
            modes = getattr(runner, "_voice_mode", None)
            if isinstance(modes, dict):
                modes.pop(runner._voice_key_for_source(source), None)
            control = not companion and owner and source.chat_type == "dm" and event["data"]["kind"] == "text"
            if ticket.group and "_group_picture" in fields:
                picture = fields.pop("_group_picture")
                if "vision" in await asyncio.to_thread(service.profiles.group_actions, profile):
                    ticket.pictures.append(picture)
                    fields["text"] += "\n[本轮附有微信图片，可调用 vision_analyze]"
                else:
                    fields["text"] += "\n[本群识图未启用或服务未配置，未提供图片内容]"
            if favorites.owner_ticket(ticket):
                applications.isolate_quote(ticket.event, fields)
            msg = MessageEvent(**fields, source=source, user_id=source.user_id,
                               message_id=key, allow_gateway_control=control,
                               timestamp=datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00")))
            self._tickets[key] = ticket
            marker = favorites.begin_turn(self, ticket, fields.get('text'))
            room_marker = owner_room.begin(self, ticket)
            observer = progress_signals.begin(self, ticket, progress.set_stage)
            resources_token = group_resources.begin(self, ticket)
            try:
                session = self._event_session_key(msg)
                # The normal platform entry invokes auth, slash commands, the
                # session authority, agent tools and native chat persistence.
                await self.handle_message(msg)
                task = self._session_tasks.get(session)
                if task is not None:
                    await asyncio.shield(task)
            finally:
                owner_room.current.reset(room_marker)
                progress_signals.end(observer)
                if marker is not None:
                    favorites.end_turn(marker)
                self._tickets.pop(key, None)
                proactive.clear_card(ticket)
                await group_resources.end(resources_token)
                ticket.pictures.clear()
        except Exception as exc:
            log.warning("gateway dispatch failed seq=%s kind=%s (%s)",
                        event["seq"], "file_pair" if companion else event["data"]["kind"], type(exc).__name__)
            raise
        finally:
            if group_route is not None:
                async with self._routing:
                    # Preserve other live rooms, personal routes, and any
                    # configuration update installed during this turn.
                    runner.config.profile_routes = [
                        route for route in runner.config.profile_routes if route.name != group_route
                    ]

    async def on_processing_start(self, event):
        ticket = self._tickets.get(event.message_id)
        if ticket and ticket.progress and ticket.matches(event.source):
            ticket.progress.set_stage("thinking")

    async def on_processing_complete(self, event, outcome):
        ticket = self._tickets.get(event.message_id)
        if ticket and ticket.matches(event.source):
            succeeded = outcome.value == "success"
            if (succeeded and ticket.group and not getattr(event, "_wn_group_extract_started", False)
                    and not getattr(event, "voice_reply_consumed", False) and group_resources.has_parts(ticket)
                    and self._event_session_key(event) not in self._pending_messages):
                # A provider may end its turn after a successful resource
                # call without emitting final text. There is still a reply
                # to deliver. Do not replay an interrupted or completed send.
                reply = _group_response("请查收附件。")
                succeeded = await self._stage_attachments(event, ticket, reply, reply.text_content, quote=True)
            if not ticket.progress:
                return
            if (outcome.value == "failure" or outcome.value == "success" and not succeeded) and not ticket.progress.final:
                await ticket.progress.failed()
            ticket.progress.sending()

    async def reauthorize_native_roles(self, source):
        ticket = self._tickets.get(source.message_id)
        return bool(ticket and ticket.matches(source) and not self.halt.is_set()
                    and await asyncio.to_thread(self.service.route, ticket.event) == ticket.token)

    def claim_admission_turn(self, event, _raw):
        if self.halt is None or self.halt.is_set() or self.service is None:
            return nullcontext()
        return webctx.claim_history(self.service, event)

    def _owner_toolsets(self):
        from ..compat.native import (
            _load_gateway_config, _get_platform_tools, enabled_mcp_server_names, resolve_toolset,
        )

        cfg = _load_gateway_config(self.service.profiles.path("default") / "config.yaml")
        # Hermes resolves its interactive desktop/web profile through "cli".
        # Retain WeChat-specific tools too. Resolve both via Hermes so disabled
        # servers and global tool policies remain effective.
        configured = (cfg.get("platform_toolsets") or {}).get("wechat_native")
        if configured == []:
            return []
        servers = enabled_mcp_server_names(cfg)
        native = _get_platform_tools(cfg, "wechat_native")
        primary = _get_platform_tools(cfg, "cli")
        if isinstance(configured, list) and "no_mcp" in configured:
            primary = primary - servers
        excluded = {"text_to_speech", "text_to_speech_tool", favorites.TOOL, proactive.TOOL, applications.TOOL, _GROUP_TOOL}
        selected = {name for name in native | primary
                    if name not in ("tts", "stt", favorites.TOOL, proactive.TOOL, applications.TOOL, _GROUP_TOOL)
                    and not excluded.intersection(resolve_toolset(name))}
        selected.add(proactive.TOOL)
        if not selected & servers:
            # Gateway resolves this list again. An empty MCP selection must not
            # silently expand to every configured server.
            selected.add("no_mcp")
        return sorted(selected)

    def bind_restricted_agent(self, agent, source, toolsets):
        ticket = self._tickets.get(source.message_id)
        if not ticket or ticket.owner or not ticket.matches(source) or self.service.route(ticket.event) != ticket.token:
            raise AccessError("无法验证独立会话")
        restricted.bind(agent, self.service.profiles, ticket, toolsets)

    def _group_tools(self, ticket):
        """Register only the broker, and only inside this live group's registry."""
        from ..compat.native import hermes_home_key, registry

        profiles = self.service.profiles
        scope = hermes_home_key(profiles.path(ticket.profile))
        if (ticket.owner or ticket.profile == "default" or scope != registry.current_scope_key()
                or scope == hermes_home_key(profiles.path("default"))):
            return []

        def scoped_register(**spec):
            if (spec["name"] != _GROUP_TOOL or spec["toolset"] != _GROUP_TOOL
                    or spec["handler"] is not group_resources._tool or spec.get("override")):
                raise AccessError("群资源工具注册不匹配")
            # A nonempty default-platform list excludes real platforms.
            # Hermes still honors the exact toolset when explicitly selected
            # for this room and turn.
            spec["default_platforms"] = ("wechat_native_group_explicit",)
            registry.register(scope=scope, **spec)

        # Never override an unrelated tool, including a global or per-session
        # alias. The group pin also checks the final expanded toolset.
        if registry.get_entry(_GROUP_TOOL) is None:
            if not profiles.group_mcp(ticket.profile) and not profiles.group_actions(ticket.profile):
                return []
            group_resources.register_tool(SimpleNamespace(register_tool=scoped_register))
        broker = registry.snapshot_registration(_GROUP_TOOL, scope=scope)
        if broker is None or broker.handler is not group_resources._tool or registry.get_entry(_GROUP_TOOL) is not broker:
            return []
        return profiles.group_toolsets(ticket.profile)

    def toolsets_for_source(self, source):
        # Gateway treats an exception as "use defaults". A revoked or
        # unverifiable grant must take the explicit empty-list branch.
        try:
            if self.halt is None or self.halt.is_set() or self.service is None:
                return []
            ticket = self._tickets.get(source.message_id)
            if ticket and ticket.matches(source):
                if self.service.route(ticket.event) == ticket.token:
                    if ticket.group:
                        return self._group_tools(ticket)
                    if not ticket.owner:
                        return self.service.profiles.friend_toolsets(ticket.profile)
                    if favorites.owner_ticket(ticket) or owner_room.eligible(ticket):
                        tools = self._owner_toolsets_or_fallback()
                        if tools and favorites.owner_ticket(ticket) and ticket.event["data"]["kind"] in ("text", "quote"):
                            return sorted(set(tools) | {applications.TOOL})
                        return tools
            elif source.platform.value == "wechat_native":
                evidence = webctx.current(self.service, for_source=source)
                if evidence is not None and len(evidence) == 3:
                    return self._owner_toolsets_or_fallback()
        except Exception as exc:
            log.warning("toolset validation failed (%s)", type(exc).__name__)
        return []

    def _owner_toolsets_or_fallback(self):
        try:
            return self._owner_toolsets()
        except Exception as exc:
            log.warning("owner tool discovery failed (%s)", type(exc).__name__)
            return [proactive.TOOL, "no_mcp"]

    def reply_is_private(self, event):
        # No restart replay by the gateway: only this specific phone event
        # can authorize a reply and its one durable outbox entry.
        return True

    async def send_final_ledgered(self, event, session_key, text_content, metadata, **kwargs):
        ticket = self._tickets.get(event.message_id)
        if not ticket or not ticket.matches(event.source):
            return self._refuse(), self
        if ticket.progress:
            ticket.progress.sending()
        marker = _final.set((ticket, event))
        try:
            return await super().send_final_ledgered(event, session_key, text_content, metadata, **kwargs)
        finally:
            _final.reset(marker)

    @staticmethod
    def _refuse():
        return SendResult(success=False, error="Verified WeChat origin required", retryable=False)

    def _send_retry_is_final(self, result):
        return True

    def _should_auto_tts_for_chat(self, chat_id):
        # Ignore persisted native TTS switches on this platform.
        return False

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        return await self._stage_final(chat_id, content, reply_to, metadata)

    async def send_voice(self, chat_id, audio_path, caption=None, reply_to=None, metadata=None, **kwargs):
        return SendResult(success=False, error="WeChat Native supports text replies only", retryable=False)

    async def send_video(self, chat_id, video_path, caption=None, reply_to=None, metadata=None, **kwargs):
        return await self._stage_final(chat_id, caption or "", reply_to, metadata, (str(video_path), False))

    async def _stage_final(self, chat_id, content, reply_to, metadata, media=None):
        ticket, event = _final.get() or (None, None)
        if (ticket is None or self._tickets.get(reply_to) is not ticket or ticket.chat != chat_id
                or not ticket.matches(event.source) or self.halt.is_set() or not self.service.pump):
            return self._refuse()
        # Gateway supplies reply_to as an origin anchor on every final reply.
        meta = metadata if isinstance(metadata, dict) else {}
        if meta.get("_interim_send"):
            return self._refuse()
        explicit = meta.get("reply_to")
        if explicit is not None and explicit != reply_to:
            return self._refuse()
        data = ticket.event["data"]
        quote = meta.get("quote")
        if explicit is not None:
            quote = True
        elif type(quote) is not bool:
            # Keep None for the pump's default when a response only contains
            # attachments, so any generated explanation follows that default.
            quote = True if data["conversation"]["type"] == "room" or data["kind"] == "quote" else None
        if not ticket.owner and content:
            content = restricted.outgoing(content, ticket)
        extracted = getattr(event, "_wn_attachments", None)
        if ticket.group:
            # Only private results of this ticket's resource broker can carry
            # files. Never open a path or fetch a URL emitted by the model.
            if media or ticket.owner or ticket.profile == "default":
                return self._refuse()
            quote = True
            extracted = _group_response(content) if group_resources.has_parts(ticket) else None
        if media:
            extracted = SimpleNamespace(media_files=[media] + list(getattr(extracted, "media_files", [])),
                                        images=getattr(extracted, "images", []),
                                        local_files=getattr(extracted, "local_files", []),
                                        force_document_attachments=getattr(extracted, "force_document_attachments", False))
        if extracted is not None:
            accepted = await self._stage_attachments(event, ticket, extracted, content, quote=quote)
        else:
            parts = [{"type": "quote" if quote else "text", "text": content}]
            options = {"quote": False} if quote is False else {}
            accepted = await asyncio.to_thread(self.service.pump.stage_parts, ticket.event, ticket.token, parts,
                                               **options)
        if not accepted:
            return self._refuse()
        return SendResult(success=True, message_id=reply_to, raw_response={"queued": True})

    async def _extract_response_content(self, response, event, session_key, *, is_ephemeral_response, **kwargs):
        ticket = self._tickets.get(event.message_id)
        if ticket and not ticket.owner and ticket.matches(event.source) and isinstance(response, str) and response:
            response = restricted.outgoing(response, ticket)
        if _group_event(event, ticket):
            # The base extractor resolves paths and can stage Docker files
            # before outbound validation. Bypass it for every group turn.
            event._wn_attachments = None
            event._wn_group_extract_started = True
            if not ticket or not ticket.group or not ticket.matches(event.source):
                return _group_response("")
            result = _group_response(response)
            if not result.text_content and group_resources.has_parts(ticket):
                result.text_content = "请查收附件。"
            return result
        result = await super()._extract_response_content(
            response, event, session_key, is_ephemeral_response=is_ephemeral_response, **kwargs)
        event._wn_delivered_files = frozenset()
        if ticket and ticket.matches(event.source) and (favorites.owner_ticket(ticket) or owner_room.eligible(ticket)):
            if ticket.application_receipts:
                # Only the verified phone receipt can report a decision. These
                # lines are added after model/attachment parsing, never before it.
                result.text_content = "\n".join(ticket.application_receipts)
            card = proactive.card(ticket)
            if card is not None:
                # Parse the model reply only. A receipt can contain a contact
                # name or a file name and must never become a MEDIA directive.
                event._wn_delivered_files = card.files
                if card.text and card.text not in result.text_content:
                    result.text_content = "\n".join(filter(None, (result.text_content, card.text)))
        # The base adapter delivers text before attachments. Keep the native
        # extraction and text ledger, but commit both in one phone batch.
        event._wn_attachments = result if has_media(result) else None
        return result

    async def _stage_attachments(self, event, ticket, extracted, content, *, quote=None):
        if (not ticket or not ticket.matches(event.source) or self.halt.is_set()
                or self._tickets.get(event.message_id) is not ticket):
            return False
        if ticket.progress:
            ticket.progress.sending()
        with self._media_delivery_scope(event.source):
            return await stage_response(self.service, ticket, event, extracted, content,
                                        quote=quote, group_broker=group_resources)

    async def _deliver_attachments(self, event, extracted, metadata, *, anything_sent, record_delivery):
        ticket = self._tickets.get(event.message_id)
        if _group_event(event, ticket):
            return  # Group resource batches are committed with their caption.
        # A caption's send() already staged the entire batch. Never send a
        # second time, including when the first attempt returned an error.
        if not has_media(extracted):
            return await super()._deliver_attachments(
                event, extracted, metadata, anything_sent=anything_sent, record_delivery=record_delivery)
        if not extracted.text_content:
            opts = {"quote": False} if isinstance(metadata, dict) and metadata.get("quote") is False else {}
            accepted = await self._stage_attachments(event, self._tickets.get(event.message_id), extracted, "", **opts)
            record_delivery(SendResult(success=True, message_id=event.message_id,
                                       raw_response={"queued": True}) if accepted else self._refuse())

    async def get_chat_info(self, chat_id):
        return {"name": "WeChat Native", "type": "group" if chat_id.endswith("@chatroom") else "dm"}


def _group_event(event, ticket):
    thread = getattr(event.source, "thread_id", None)
    return bool(ticket and ticket.group or isinstance(thread, str) and thread.startswith(_GROUP_THREAD))


def _group_route_name(ticket):
    return f"wechat_native:live:{ticket.event['event_id']}"


def _group_response(response):
    """Plain text only. Preserve direct download links as text, with no remote reads."""
    text = response.replace("MEDIA:", "MEDIA：").strip()
    return _ExtractedResponse(text_content=text, images=[], media_files=[], local_files=[],
                              force_document_attachments=False, pre_extract=text)


def register(ctx):
    if not activation.configured():
        return
    from ..compat.platform import register_native
    register_native(ctx, name="wechat_native", label="WeChat Native", dashboard_label="WeChat Native",
        dashboard_description="通过已配对的微信分身收发。授权群的成员可原生 @ 机器人，管理员也可引用机器人消息。",
        adapter_factory=NativeAdapter, check_fn=lambda: True, validate_config=activation.configured,
        is_connected=activation.configured, env_enablement_fn=lambda: {"paired": True} if activation.configured() else None,
        trusted_inbound=False, allowlist_suppresses_pairing=True, allow_update_command=False,
        cron_deliver_env_var="WN_CRON_HOME",
        parse_target_ref_fn=lambda ref: (ref, None), validate_target_ref_fn=routines.valid_target,
        display_tier="minimal", max_message_length=1800, emoji="💬")
    applications.register_tool(ctx)
    favorites.register_tool(ctx)
    proactive.register_tool(ctx)
    from . import mcp_bridge
    mcp_bridge.register(ctx)
    progress_signals.register(ctx)
