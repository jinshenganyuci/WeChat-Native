"""Assertions over test-only data after real WebUI setup and a cold restart."""

import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import yaml

home = Path("build/lab/data")
phase = sys.argv[1]
assert phase in ("before", "after")
(state,) = home.glob("wechat-native-private/pair-*/state")
events = [json.loads(line) for line in Path("tmp/events").read_text().splitlines()]
actions = [json.loads(line) for line in Path("logs/sends").read_text().splitlines()]
log = Path("logs/peer.log").read_text().splitlines()


def rows(db, query):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(query).fetchall()


def config(path):
    return yaml.safe_load(path.read_text())


def profile(prefix, display):
    candidates = [
        d
        for d in (home / "profiles").glob(prefix + "-*")
        if config(d / "profile.yaml").get("display_name") == display
    ]
    (path,) = candidates
    cfg = config(path / "config.yaml")
    assert path.stat().st_mode & 0o777 == 0o700
    assert not any((path / "plugins").glob("*"))
    assert not cfg.get("mcp_servers") and not cfg["plugins"]["enabled"]
    assert cfg["security"]["allow_lazy_installs"] is False
    assert {"google", "hermes-mobile-app-connector", "weixin", "qqbot"} <= set(cfg["plugins"]["disabled"])
    sessions = rows(
        path / "state.db", "SELECT user_id, project_id FROM sessions WHERE source='wechat_native'"
    )
    assert sessions and all(project is None for _, project in sessions)
    return path, cfg, sorted(user for user, _ in sessions)


friend, _, contacts = profile("wx", "测试备注")
assert contacts == ["wx_friend", "wx_friend"], contacts
if phase == "before":
    room, cfg, speakers = profile("group", "隔离报账群")
    assert "SOUL_TEST" in (room / "SOUL.md").read_text()
    assert "vision" in cfg["platform_toolsets"]["cli"] and cfg["voice"]["voice_chat_mode"] == "auto"
    assert not cfg["memory"]["memory_enabled"] and not cfg["memory"]["user_profile_enabled"]
    assert cfg["model"]["default"] == "lab-economy"
    assert speakers == ["alice", "alice", "bob", "owner"], speakers
    assert cfg["wechat_group_mcp"] == {k: {"source": "default"} for k in ("alist_guest", "shiyun_uc", "tg_channels", "shiyun_quark", "video2gif")}
    for key in ("TG_CHANNELS_TOKEN", "VIDEO2GIF_TOKEN", "SHIYUN_QUARK_HERMES_TOKEN", "SHIYUN_UC_HERMES_TOKEN"):
        assert key not in (room / ".env").read_text()
    assert sum("GIF VERIFIED" in l for l in log) == 1
else:
    assert not list((home / "profiles").glob("group-*"))
    assert not list(home.glob(".wechat-retiring-*"))
    assert not rows(state / "grants.sqlite", "SELECT 1 FROM wx_claim WHERE wxid LIKE '%@chatroom'")
    assert not rows(state / "friend-mcp.sqlite3", "SELECT 1 FROM approvals")
assert any("SCOPE LAB_CAP_OFF " in line and not line.endswith(" 0") for line in log)
assert any("SCOPE LAB_CAP_ON " in line for line in log)
assert "UNBOUND_SENTINEL" in (home / "profiles/ordinary/SOUL.md").read_text()
assert not (home / "profiles/ordinary/.wechat-native-id").exists()
assert any("LAB_UNBOUND" in line and "terminal" in line for line in log)
assert any("DEFAULT_UNCHANGED True" in line for line in log)
assert any("[['LAB_NEW']]" in line for line in log)
assert any("[['LAB_FR_NEW']]" in line for line in log)
assert any("LAB_BOB" in line and "LAB_QUOTE" in line for line in log)
(project,) = rows(home / "projects.db", "SELECT id FROM projects WHERE name='WeChat-Native' AND archived=0")
assert project in rows(home / "state.db", "SELECT project_id FROM sessions WHERE source='wechat_native'")
assert not rows(home / "projects.db", "SELECT id FROM projects WHERE name LIKE '微信 · %' AND archived=0")
assert any("LAB_AFTER_SETTINGS" in l and "lab-tiny" in l and "True False False" in l for l in log)
assert any("LAB_QFILE" in l and l.endswith("True") for l in log)
assert any("LAB_QUOTE" in l and l.endswith("True False") for l in log)
assert any("LAB_PENDING" in l and "user [" in l for l in log)
if any("LAB_PUBLIC_SEARCH" in l for l in log):
    for action in ("SEARCH","PAGE","DRAW","VISION"):
        assert any("PUBLIC VERIFIED LAB_PUBLIC_" + action in l for l in log), action
    assert any("VISION DISABLED" in l for l in log)
    assert sum("IMAGE VERIFIED" in l for l in log) == 1
assert any("DISCOVERY ['wechat_group_resources'] LAB_AUDIT_OWNER" in l for l in log)
assert all(not ("LAB_FIRST" in l and "LAB_BOB" in l) for l in log)
assert any("ALIST GET /api/me" in l for l in log)
assert all(not l.endswith("True") for l in log if " ALIST " in l)
assert sum("UPLOAD VERIFIED" in l for l in log) == (2 if phase == "after" else 1)
if phase == "after":
    assert any("[['LAB_REGRANTED']]" in line for line in log)
    assert any("LAB_REBOOT" in line and "LAB_NEW" in line and "LAB_FIRST" not in line for line in log)

for event in events:
    outputs = [a for a in actions if a["reply_to_event_id"] == event["event_id"]]
    data = event["data"]
    tag = data["text"].split("LAB_")[-1]
    if tag in {"UNAUTHORIZED", "INVALID", "UNLISTED", "FORGED"}:
        assert not outputs, tag
        continue
    assert all(a["target"] == data["conversation"] for a in outputs)
    kind = "quote" if data["conversation"]["type"] == "room" else "text"
    if "/new" in tag or "/reset" in tag or "/群撤销" in tag or tag.startswith("CAP_"):
        assert sum(a["content"]["type"] == kind and not a["content"].get("text", "").startswith(("⏳", "💭"))
                   for a in outputs) == 1
        assert not any(value in str(outputs) for value in ("DSML", "run_command", "/opt/data"))
        continue
    assert (
        sum(a["content"].get("text") == "OK LAB_" + tag and a["content"]["type"] == kind for a in outputs)
        == 1
    ), tag
    assert sum(a["content"]["type"] == "image" for a in outputs) == int(tag == "PUBLIC_DRAW"), tag
    assert sum(a["content"]["type"] == "file" for a in outputs) == int(tag.startswith("FILE_")), tag
    assert sum(a["content"]["type"] == "native_gif" for a in outputs) == int(tag == "RESOURCE_GIF"), tag

for _ in range(30):
    if not any(p.is_file() for p in (state / "outgoing").rglob("*")):
        break
    time.sleep(1)
else:
    raise AssertionError("orphaned outgoing files")
assert rows(state / "events.sqlite", "SELECT pos,acked FROM wn_cursor") == [(len(events), len(events))]
assert not rows(state / "events.sqlite", "SELECT seq FROM wn_inbox WHERE state != 'sent' OR raw IS NOT NULL")
print(
    "PASS",
    phase,
    len(events),
    "events, isolated sessions, native names, owner project, grants, quotes and files",
)
