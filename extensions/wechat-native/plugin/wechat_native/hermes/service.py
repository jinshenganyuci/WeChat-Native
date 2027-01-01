"""The phone side of the platform. All agent turns belong to the Hermes gateway."""
import logging
import os
import re
import threading
import time
from . import pairing_manager as manager
from ..core.access import Access, AccessError
from .activation import enabled, pairing
from .favorites import is_command as is_favorite_command
from .phone import PhoneError
from .outbound import Spool
from .profiles import Profiles
from .progress_store import ProgressStore
from ..core.pump import Pump

logger = logging.getLogger("wechat_native")
_COMMAND_REFERENCES = re.compile(r"^(?:@(?:image|file|url):[^\n]+\n?)+", flags=re.IGNORECASE)
_VOICE_COMMAND = re.compile(r"^/voice(?:@[^\s]*)?(?=\s|$)", flags=re.IGNORECASE)
_VOICE_REPLY = "WeChat Native 只用文字回复。你仍可以发送语音，微信会尝试转成文字。"


def config():
    if not enabled():
        raise AccessError("WeChat Native 未启用")
    try:
        return pairing()
    except (KeyError, OSError, ValueError, RuntimeError, PhoneError):
        raise AccessError("请检查 default 主智能体和设备配对配置") from None


class Service:
    def __init__(self):
        home, self.root, self.phone = config()
        self.profiles = Profiles(home, binding=self.phone.binding, state=self.root)
        self.spool = Spool(self.root)
        self.progress = ProgressStore(self.root, self.phone.binding)
        self.typing_supported = False
        self.access = Access(self.root / "grants.sqlite", self.phone, self.profiles)
        self.friends_enabled = os.environ.get("WN_LIVE_SCOPE") == "authorized"
        self.pump = None

    def route(self, event):
        # A room grant is an independent admission, not a personal exception.
        # Access verifies this phone marker against the live room binding.
        data = event.get("data")
        group = isinstance(data, dict) and data.get("room_grant") is True
        return self.access.route(event, owner_only=not self.friends_enabled and not group)

    def admit(self, event):
        group = event.get("data", {}).get("room_grant") is True
        return self.access.admit(event, owner_only=not self.friends_enabled and not group)

    def receive(self, event, token, dispatch):
        if not token or self.route(event) != token:
            return None
        data = event["data"]
        if data.get("room_grant") is True:
            # Including the owner. No operator slash, favorite or provisioning
            # command may execute in a public group's context.
            return dispatch(event, token)
        if (data["kind"] == "text"
                and _VOICE_COMMAND.match(_COMMAND_REFERENCES.sub("", data["text"].lstrip()).lstrip())):
            return _VOICE_REPLY
        if is_favorite_command(event):
            # Dispatch through the async adapter. A phone query must never
            # hold the Pump's lock or delay another conversation.
            return dispatch(event, token)
        command = self.access.command(event, token)
        if command is not None:
            return command or None
        return dispatch(event, token)

    def state(self):
        state = self.access.state()
        try:
            info = self.phone.status()
            online = info.get("hook") == "ready" and info.get("service") == "ready"
        except PhoneError:
            online = False
        return {**state, "online": online, "friends_enabled": self.friends_enabled, "owner_dm_only": False}

    def run(self, stop, dispatch):
        from .dispatch import reconcile_pending

        rec = getattr(self.phone, 'enrollment', None)

        def reconcile():
            refresh_at = 0
            while not stop.is_set():
                if rec and not self.phone._active():
                    stop.set()
                    return
                if rec and time.monotonic() >= refresh_at:
                    try:
                        self.phone.refresh_certificate()
                        refresh_at = time.monotonic() + 12 * 3600
                    except Exception:
                        refresh_at = time.monotonic() + 600
                        logger.warning('certificate_refresh_pending')
                try:
                    self.access.sync()
                except AccessError:
                    logger.warning("permission_sync_pending")
                try:
                    self.access.repair_profiles()
                except AccessError:
                    logger.warning("profile_repair_pending")
                try:
                    reconcile_pending(self)
                except Exception as exc:
                    logger.warning("delivery_reconcile_pending (%s)", type(exc).__name__)
                try:
                    # Capability discovery never sends a typing indication. Old
                    # phones continue to serve text/quote notices without it.
                    self.phone.require_capability("typing", "send", timeout=2)
                    supported = True
                except Exception:
                    supported = False
                self.typing_supported = supported
                try:
                    self.progress.available(supported)
                except Exception:
                    pass
                stop.wait(30)

        if rec:
            try:
                self.access.restore_people()
            except AccessError:
                logger.warning('permission_sync_pending')
        monitor = threading.Thread(target=reconcile, daemon=True, name="wn-grants")
        monitor.start()
        from . import applications
        notifications = threading.Thread(target=applications.monitor, args=(self, stop),
                                         daemon=True, name="wn-friend-requests")
        notifications.start()
        try:
            self.spool.sweep()
            pump = Pump(self.root / "events.sqlite", self.phone, self.route,
                        lambda event, token: self.receive(event, token, dispatch),
                        cleanup_media=self.spool.discard)
            pump.admit, pump.preflight = self.admit, self.access.preflight
            pump.reply_pair = getattr(dispatch, "reply_pair", None)
            self.pump = pump
            try:
                if rec:
                    pump.on_ready = lambda: manager.online(rec)
                from .. import ACTIVE_REVISION
                from ..updates.control import mark_running
                mark_running(ACTIVE_REVISION)
                try:
                    pump.run(stop)
                finally:
                    mark_running(ACTIVE_REVISION, stopped=True)
            finally:
                self.pump = None
                pump.close()
        except Exception as exc:
            logger.error("consumer stopped (%s)", type(exc).__name__)
        finally:
            stop.set()
            if rec:
                manager.offline(rec)
