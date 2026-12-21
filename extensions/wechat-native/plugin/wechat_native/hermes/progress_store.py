"""Private settings and leased, display-only activity for a phone binding."""
from contextlib import contextmanager, suppress
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time

from . import pairing_manager as files
from ..core.phone import _valid_binding
from ..core.private_file import prepare_private_file


MODES = frozenset({"off", "simple", "smart", "detailed"})
LIVE_STAGES = frozenset({
    "正在排队", "正在接收附件", "正在处理", "正在思考", "正在生成回复", "正在查询资料",
    "正在浏览网页", "正在处理文件", "正在查看图片", "正在生成图片", "正在处理视频",
    "正在转写语音", "正在执行任务", "等待确认", "正在发回微信",
})
_DEFAULTS = dict(dm_mode="smart", group_mode="simple", delay_seconds=10, interval_seconds=30,
                 show_stage=True, quote_groups=True, typing=True)
_TYPES = {key: type(value) for key, value in _DEFAULTS.items()}
_KEY = re.compile(r"[0-9a-f]{32}")
_LIVE_TTL = 30
_TYPING_TTL = 60
_MAX_ACTIVE = 64
_LIVE_MAX = 32768


def validate_settings(settings: dict) -> dict:
    if (type(settings) is not dict or settings.keys() != _TYPES.keys()
            or any(type(settings[key]) is not kind for key, kind in _TYPES.items())
            or settings["dm_mode"] not in MODES or settings["group_mode"] not in MODES
            or not 3 <= settings["delay_seconds"] <= 120
            or not 10 <= settings["interval_seconds"] <= 300):
        raise ValueError("invalid_progress_settings")
    return dict(settings)


def _timestamp(value):
    return type(value) in (int, float) and 0 <= value <= 1 << 40 and math.isfinite(value)


def _entry(row, now):
    if (type(row) is not dict or row.keys() != {"chat_type", "stage", "started", "expires"}
            or row["chat_type"] not in ("dm", "group") or not _timestamp(row["started"])
            or not _timestamp(row["expires"]) or not now < row["expires"] <= now + _LIVE_TTL
            or row["started"] > row["expires"]):
        return None
    stage = row["stage"]
    clean = stage if isinstance(stage, str) and stage in LIVE_STAGES else "正在处理"
    return {**row, "stage": clean}


class ProgressStore:
    """Share a small local snapshot across the gateway and dashboard processes."""

    def __init__(self, root: Path, binding: dict):
        if not _valid_binding(binding):
            raise ValueError("invalid_binding")
        self.root = Path(root)
        encoded = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode("ascii")
        stem = "progress-" + hashlib.sha256(encoded).hexdigest()
        self._settings = self.root / (stem + "-settings.json")
        self._activity = self.root / (stem + "-live.json")
        self._lock = self.root / (stem + ".lock")

    def read(self) -> dict:
        files._directory(self.root)
        try:
            return validate_settings(files._read_json(self._settings))
        except FileNotFoundError:
            return dict(_DEFAULTS)

    def save(self, settings: dict) -> None:
        settings = validate_settings(settings)
        files._directory(self.root)
        # Preserve unsafe files for diagnosis. Writers replace the checked inode
        # atomically, and a missing file is the first explicit configuration.
        with suppress(FileNotFoundError):
            os.close(files._open(self._settings))
        files._write(self._settings, settings)

    def _raw_activity(self):
        try:
            raw = json.loads(files._read(self._activity, _LIVE_MAX), object_pairs_hook=files._dict)
        except FileNotFoundError:
            return {"active": {}, "typing_until": 0}
        if (type(raw) is not dict or raw.keys() != {"active", "typing_until"}
                or type(raw["active"]) is not dict or len(raw["active"]) > _MAX_ACTIVE):
            raise ValueError("invalid_progress_activity")
        return raw

    @contextmanager
    def _locked(self):
        fd = files._open(self._lock, lock=True)
        try:
            # Simultaneous completions are common in different chats. Give a
            # sibling writer time to finish its rename, but never wait for a
            # wedged dashboard process indefinitely.
            for attempt in range(5):
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if attempt == 4:
                        raise
                    time.sleep(0.005)
            yield
        finally:
            os.close(fd)

    @staticmethod
    def _filter(raw, now):
        active = {}
        for key, row in raw["active"].items():
            if _KEY.fullmatch(key) and (entry := _entry(row, now)):
                active[key] = entry
        until = raw["typing_until"]
        return {"active": active,
                "typing_until": until if _timestamp(until) and now < until <= now + _TYPING_TTL else 0}

    def _write_activity(self, value):
        # Live hints are leased and never replayed. Atomic replacement keeps
        # reads consistent while avoiding a disk sync on every heartbeat.
        fd, name = tempfile.mkstemp(prefix=".progress-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                prepare_private_file(stream.fileno())
                json.dump(value, stream, separators=(",", ":"), allow_nan=False)
            os.replace(name, self._activity)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(name)

    def _update(self, update):
        files._directory(self.root)
        try:
            with self._locked():
                now = time.time()
                raw = self._raw_activity()
                value = self._filter(raw, now)
                update(value, now)
                if value != raw:
                    self._write_activity(value)
        except BlockingIOError:
            # Another process is refreshing or pruning the small snapshot.
            # A missed heartbeat can expire, without delaying a real turn.
            pass

    def touch(self, key: str, chat_type: str, stage: str, started: float) -> None:
        if (not isinstance(key, str) or not _KEY.fullmatch(key)
                or chat_type not in ("dm", "group") or not _timestamp(started)):
            raise ValueError("invalid_progress_entry")
        stage = stage if isinstance(stage, str) and stage in LIVE_STAGES else "正在处理"

        def update(value, now):
            active = value["active"]
            if key not in active and len(active) >= _MAX_ACTIVE:
                return
            active[key] = dict(chat_type=chat_type, stage=stage, started=min(started, now), expires=now + _LIVE_TTL)

        self._update(update)

    def clear(self, key: str) -> None:
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise ValueError("invalid_progress_entry")
        self._update(lambda value, now: value["active"].pop(key, None))

    def available(self, supported: bool) -> None:
        if type(supported) is not bool:
            raise ValueError("invalid_progress_capability")
        self._update(lambda value, now: value.update(typing_until=now + _TYPING_TTL if supported else 0))

    def snapshot(self) -> dict:
        settings = self.read()
        raw = self._raw_activity()
        now = time.time()
        live = self._filter(raw, now)
        if raw != live:
            # Re-read under the writer lock before pruning so a concurrent
            # heartbeat can never be overwritten by an older dashboard read.
            self._update(lambda value, now: None)
        active = [{"chat_type": row["chat_type"], "stage": row["stage"] if settings["show_stage"] else "正在处理",
                   "elapsed_seconds": max(0, int(now - row["started"]))}
                  for row in sorted(live["active"].values(), key=lambda row: row["started"])]
        return {"settings": settings, "active": active, "typing_available": live["typing_until"] > now}
