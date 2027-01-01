"""Run inside a disposable Docker-Hermes container with --network none.

Use a fresh home and the actual adapter, pump, gateway, profile stores and agent.
The handset, Telegram feed and OpenAI-compatible upstream are simulated.
"""
import asyncio
import base64
from contextlib import chdir, closing, contextmanager
from datetime import datetime
from functools import wraps
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import wave
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import patch


MODELS = {"admin": "fixture-owner", "alice": "fixture-friend", "group": "fixture-group"}
GROUP_NEXT_MODEL = "fixture-group-economy"
GROUP_SOUL = "WENATIVE_PUBLIC_GROUP_SOUL"
GROUP_RESOURCE = "请把 AList 访客目录的 test.txt 发到本群"
GROUP_MODEL_REQUEST = "请把这个授权群切到更便宜的模型 fixture-group-economy"
GROUP_TOOL = "wechat_group_resources"
MARKER = re.compile(r"WXCHECK_[A-Z]+_[0-9]+")
KEY_ENV = "HERMES_CUSTOM_FIXTURE_API_KEY"
PLATFORM = "wechat_native"
CAPTION = "\n\n".join(f"第{n}段 " + "图文测试。" * 200 for n in (1, 2))
FAVORITES_TOOL = "wechat_favorites"
MCP_FAVORITES_TOOL = "mcp__wechat_native__favorites"
FAVORITES_QUERY = "查一下微信收藏里关于 FAVORITES_QUERY 的内容"
FAVORITES_WRITE = "把刚才的结果整理成一句话，存到微信收藏。"
FAVORITES_SUMMARY = "FAVORITES_WRITE：整理后的离线摘要。"
FAVORITES_MCP = "用 MCP 整理一下之前保存的内容，另存成笔记。"
FAVORITES_SEARCH = {"action": "search", "q": "FAVORITES_QUERY"}
FAVORITES_NOTE = {"action": "add_note", "text": "这是模型整理的收藏笔记。"}
FAVORITES_CASES = {
    FAVORITES_QUERY: ("query", FAVORITES_SEARCH, "FAVORITES_RESULT", "FAVORITES_QUERY_OK"),
    FAVORITES_WRITE: ("write", {"action": "add_text", "text": FAVORITES_SUMMARY}, "322", "FAVORITES_WRITE_OK"),
}
SEND_TOOL = "wechat_send"
SOURCE_ROOM = "123@chatroom"  # Synthetic.message's native group, absent from the directory.
GUI_ROOM = "555@chatroom"
SECOND_ROOM = "556@chatroom"
GUI_ROOMS = {GUI_ROOM: "星河", SECOND_ROOM: "远山"}
ROOM_MEMBERS = {"wxid_li": "小李", "wxid_wang": "小王"}
GUI_PLANS = {}
DM_CRON_PLANS = {}
MENTION_TEXT = "@小李\u2005@小王\u2005"
RETRY_TEXT = "收到后请查阅补充说明"
SEND_OWNER = "用微信给我发消息：DELIVERY_SELF"
SEND_HELPER = "给文件传输助手发消息：DELIVERY_HELPER"
SEND_OTHER = "用微信给小李发消息：DELIVERY_OTHER"
SEND_REPLY = "已核实发送结果，附上相关说明。"
DM_SCHEDULE = "一分钟后把整理好的报告发给我，用默认收件人。"
SEND_MCP = "用微信给小李发消息：DELIVERY_MCP"
MCP_PROPOSAL = {"target": "小李", "text": "DELIVERY_MCP"}
SEND_CASES = {
    SEND_OWNER: ("owner", {"action": "send", "target": "我", "text": "DELIVERY_SELF"}),
    SEND_HELPER: ("helper", {"action": "send", "target": "文件传输助手", "text": "DELIVERY_HELPER"}),
    SEND_OTHER: ("other", {"action": "send", "target": "小李", "text": "DELIVERY_OTHER"}),
}
ROUTINE_TOOL = "cronjob_manage"
ROUTINE_REQUEST = "两小时后提醒我一次：DELIVERY_ONCE"
ROUTINE_GROUP = "两小时后提醒我一次：DELIVERY_ONCE_GROUP"
ROUTINE_LOCAL = f"两小时后检查 Telegram 频道 DELIVERY_ONCE_LOCAL，如有更新就通过微信发给 {GUI_ROOM}"
ROUTINE_NAME = "DELIVERY_ONCE"
MCP_TOOL = "mcp__fixture__ping"
MCP_DESCRIPTION = "Return the fixed offline test response."
MCP_RESULT = "NATIVE_MCP_PONG"
NEWS_TOOL = "mcp__fixture__telegram_updates"
NEWS_DESCRIPTION = "Read the next Telegram channel update after a cursor."
MCP_SEND_TOOL = "mcp__wechat_native__send"
MCP_SCHEDULE_TOOL = "mcp__wechat_native__schedule"
DRIVE_TOOL = "mcp__fixture__drive_latest"
DRIVE_FILE = "agi-latest.sh"
ROOM_REQUEST = "帮我一分钟后把网盘的 agn .sh 最新版发到本群"
ROOM_CLARIFY = "网盘里没有 agn，您指的是 agi 吗？"
ROOM_CORRECTION = "是 agi，打错了"
ROOM_TASK = "查找网盘里的最新版 agi .sh，作为文件返回给本群。"
ROOM_SEND_NOW = "查一下本群，现在把 agi 最新版发到本群，再补一句请查收。"
ROOM_NOTE = "请查收。"
ROOM_SEND = "发给我和小李，再在本群和星河群同时提醒两位负责人。"
ROOM_NOTICE = "请查收最新版本。"
ROOM_SCHEDULES = {
    ROOM_CORRECTION: (SEND_TOOL, "current_room"),
    "用 MCP 一分钟后把最新版 agi .sh 发到本群": (MCP_SCHEDULE_TOOL, "current_room"),
    "一分钟后把最新版 agi .sh 发到这里，用默认收件人": (SEND_TOOL, None),
    "一分钟后用原生定时任务把最新版 agi .sh 发回原会话": (ROUTINE_TOOL, "origin"),
    "一分钟后用原生定时任务把最新版 agi .sh 发到本群": (ROUTINE_TOOL, f"{PLATFORM}:{SOURCE_ROOM}"),
}
ROUTINE_LIST = "定时任务有哪些"
OLD_HINTS = ("本轮微信通讯录和主动发送使用", "用户当前明确提出微信收藏请求时")
PROGRESS_PREFIX = "wn-progress-"
PROGRESS_RESPONSE = "Fixture reply for "


class Attachment(NamedTuple):
    path: Path
    kind: str
    mime: str
    payload: bytes

    @property
    def sha256(self):
        return hashlib.sha256(self.payload).hexdigest()


class NewsJob(NamedTuple):
    channel: str
    target: str
    send_tool: str
    recurring: bool
    also_deliver: bool = False
    dynamic: bool = False
    extra_target: str = ""

    @property
    def prompt(self):
        if self.dynamic:
            # The fixture model chooses the destination after reading the feed. No WeChat
            # keywords, target names or IDs are present in the saved agent instructions.
            return (f"检查 Telegram 频道 {self.channel}，根据更新内容决定推送给哪些群、哪些人，"
                    "有版本更新就提醒两位负责人看附件，并给发布组和联系人发摘要。没有变化就静默。")
        route = "使用微信发送工具" if self.send_tool else "通过微信"
        targets = self.target + (" 和 " + self.extra_target if self.extra_target else "")
        return f"检查 Telegram 频道 {self.channel}，如有更新就{route}发给 {targets}，无更新时保持静默。"

    @property
    def request(self):
        return ("创建定时任务，每两小时" if self.recurring else "创建定时任务，两小时后") + self.prompt

    @property
    def deliver(self):
        if self.send_tool and not self.also_deliver:
            return "local"
        return ",".join(f"{PLATFORM}:{target}" for target in (self.target, self.extra_target) if target)


NEWS_JOBS = (
    NewsJob("TG_REJECT_AUTO", GUI_ROOM, "", True),
    NewsJob("TG_REJECT_TOOL", GUI_ROOM, SEND_TOOL, True),
    NewsJob("TG_REJECT_MCP", GUI_ROOM, MCP_SEND_TOOL, True, also_deliver=True),
    NewsJob("TG_NATIVE_ONCE", GUI_ROOM, "", False),
    NewsJob("TG_NATIVE_REPEAT", "wxid_li", "", True),
    NewsJob("TG_TOOL_ONCE", "wxid_li", SEND_TOOL, False),
    NewsJob("TG_TOOL_REPEAT", GUI_ROOM, SEND_TOOL, True),
    NewsJob("TG_MCP_ONCE", GUI_ROOM, MCP_SEND_TOOL, False),
    NewsJob("TG_MCP_REPEAT", "wxid_li", MCP_SEND_TOOL, True),
    NewsJob("TG_BOTH_ONCE", GUI_ROOM, MCP_SEND_TOOL, False, also_deliver=True),
    NewsJob("TG_FANOUT_ONCE", GUI_ROOM, "", False, extra_target="wxid_li"),
    NewsJob("TG_DYNAMIC_ONCE", SECOND_ROOM, SEND_TOOL, False, dynamic=True),
    NewsJob("TG_DYNAMIC_REPEAT", SECOND_ROOM, MCP_SEND_TOOL, True, also_deliver=True, dynamic=True),
)
ROOM_NEWS = NewsJob("TG_DYNAMIC_ROOM", SECOND_ROOM, MCP_SEND_TOOL, False, dynamic=True)


def serve_mcp():
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("fixture", log_level="ERROR")

    @server.tool(description=MCP_DESCRIPTION)
    def ping() -> str:
        return MCP_RESULT

    @server.tool(description="Look up the latest shell file in the fixture cloud drive.")
    def drive_latest(project: str) -> str:
        return DRIVE_FILE if project == "agi" else "Not found"

    @server.tool(description=NEWS_DESCRIPTION)
    def telegram_updates(channel: str, cursor: int) -> str:
        if cursor:
            return f"TG_EMPTY_{channel}"
        if channel.startswith("TG_DYNAMIC_"):
            return f"TG_UPDATE_{channel} release"
        return f"TG_UPDATE_{channel}"

    server.run(transport="stdio")


def tool_result(messages, call_id):
    last_user = max(i for i, message in enumerate(messages) if message.get("role") == "user")
    return next((str(m.get("content")) for m in reversed(messages[last_user + 1:])
                 if m.get("role") == "tool" and m.get("tool_call_id") == call_id), None)


def offer_tool(choice, messages, tools, name, arguments, call_id, denied, *, description):
    """Use a real advertised schema or Hermes' native per-session discovery bridge."""
    def emit(tool, args, ident):
        choice["finish_reason"] = "tool_calls"
        choice["message"].update(content=None, tool_calls=[{
            "id": ident, "type": "function", "function": {"name": tool, "arguments": json.dumps(args)},
        }])

    if schema := tools.get(name):
        actual = schema.get("description") if isinstance(schema, dict) else None
        if isinstance(actual, str) and description in actual:
            emit(name, arguments, call_id)
            return
    elif {"tool_describe", "tool_call"} <= tools.keys():
        describe_id = call_id + "_describe"
        listing = tool_result(messages, describe_id)
        if listing is None:
            emit("tool_describe", {"names": [name]}, describe_id)
            return
        # Hermes can append a reminder after the JSON. Only the leading object
        # describes tools, never text or additional objects in that suffix.
        try:
            envelope, _ = json.JSONDecoder().raw_decode(listing.lstrip())
        except json.JSONDecodeError:
            envelope = None
        entries = envelope.get("tools") if isinstance(envelope, dict) else None
        schema = entries.get(name) if isinstance(entries, dict) else None
        actual = schema.get("description") if isinstance(schema, dict) else None
        if isinstance(actual, str) and description in actual:
            emit("tool_call", {"calls": [{"name": name, "arguments": arguments}]}, call_id)
            return
    choice["message"]["content"] = denied


def drive_steps(choice, messages, tools, prefix, steps, final):
    """Script only model decisions. Each tool call still traverses the real Hermes registry."""
    for i, (name, args, expected) in enumerate(steps):
        call_id = f"call_{prefix}_{i}"
        result = tool_result(messages, call_id)
        if result is None:
            offer_tool(choice, messages, tools, name, args, call_id, "TOOL_MISSING_" + name, description="")
            return
        # A failed result can include a numeric "sent" field. Require the actual
        # state even when tool_call wraps a JSON string in its result envelope.
        if expected in ("sent", "denied", "choose", "synced", "partial"):
            matches = re.search(rf'''["']state["']\s*:\s*["']{expected}["']''', result.replace('\\"', '"'))
        else:
            matches = expected in result
        if not matches:
            choice["message"]["content"] = f"TOOL_RESULT_UNEXPECTED_{name}_{i}: {result[:500]}"
            return
    choice["message"]["content"] = final


def news_turn(choice, messages, tools, case, cursors, media):
    """Create with the native tool. In the scheduled run, branch on a real MCP result."""
    user = next(str(m["content"]) for m in reversed(messages) if m["role"] == "user")
    if case.request in user:
        create_id = "call_create_" + case.channel
        if (result := tool_result(messages, create_id)) is not None:
            choice["message"]["content"] = "NEWS_CREATED" if "job_id" in result else "NEWS_CREATE_FAILED"
        else:
            args = {"action": "create", "schedule": "every 2h" if case.recurring else "in 2h",
                    "name": case.channel, "prompt": case.prompt, "deliver": case.deliver,
                    "enabled_toolsets": ["fixture", SEND_TOOL], "wrap_response": "off"}
            offer_tool(choice, messages, tools, ROUTINE_TOOL, args, create_id, "NEWS_CREATE_DENIED",
                       description="Schedule reminders, follow-ups and checks: once, a few times, or recurring.")
        return

    read_id = "call_read_" + case.channel
    update = "TG_UPDATE_" + case.channel
    if (feed := tool_result(messages, read_id)) is None:
        args = {"channel": case.channel, "cursor": int(case.channel in cursors)}
        offer_tool(choice, messages, tools, NEWS_TOOL, args, read_id, "NEWS_READ_DENIED",
                   description=NEWS_DESCRIPTION)
    elif "TG_EMPTY_" + case.channel in feed:
        choice["message"]["content"] = "[SILENT]"
    elif update not in feed:
        choice["message"]["content"] = "NEWS_READ_FAILED"
    else:
        cursors.add(case.channel)
        if not case.send_tool:
            choice["message"]["content"] = update
            return
        extra = {"action": "send"} if case.send_tool == SEND_TOOL else {}
        if case.channel.startswith("TG_REJECT_"):
            # The model can finish with SILENT, or a successful automatic
            # report. Neither means the independent tool push succeeded.
            ident = "call_denied_" + case.channel
            if tool_result(messages, ident) is None:
                offer_tool(choice, messages, tools, case.send_tool,
                           {**extra, "target": case.target, "text": update}, ident, "TOOL_UNAVAILABLE",
                           description="")
            else:
                choice["message"]["content"] = "REPORT_" + case.channel if case.also_deliver else "[SILENT]"
            return
        if case.dynamic:
            if "release" not in feed:
                choice["message"]["content"] = "[SILENT]"
                return
            # The report destination must not restrict the agent's individual actions.
            steps = [
                (SEND_TOOL, {"action": "search", "target": "星河"}, GUI_ROOM),
                ("mcp__wechat_native__members", {"target": "星河", "member": "小王"}, "wxid_wang"),
                (case.send_tool, {**extra, "target": "星河", "members": ["小李", "wxid_wang"],
                                  "media": [str(media["latest"].path)], "text": update}, "sent"),
                (case.send_tool, {**extra, "targets": ["远山", "wxid_li"], "text": update + " 摘要"}, "sent"),
            ]
            if case == ROOM_NEWS:
                steps.extend([(MCP_FAVORITES_TOOL, FAVORITES_SEARCH, "FAVORITES_RESULT"),
                              (FAVORITES_TOOL, FAVORITES_NOTE, "synced")])
        else:
            steps = [(case.send_tool, {**extra, "target": case.target, "text": update}, "sent")]
        # A distinct report remains an independent action, even to an already reached target.
        final = "REPORT_" + case.channel if case.also_deliver else "[SILENT]"
        drive_steps(choice, messages, tools, "dispatch_" + case.channel, steps, final)


def fixtures(home):
    from PIL import Image
    from test_inbound import picture

    images = home / "cache/images"
    sticker = io.BytesIO()
    Image.new("RGB", (23, 19), "green").save(sticker, "PNG")
    # Unique first and last lines catch previews and silent truncation. Never
    # copy the operator's document or use a live skill directory as a fixture.
    tail = b"\nPLAYBOOK_END_4097"
    playbook = (b"# PLAYBOOK_START_4097\n" + b"- Check the synthetic fixture.\n" * 350)[:10240 - len(tail)] + tail
    with tempfile.TemporaryDirectory() as raw:
        mp4, wav = (Path(raw) / name for name in ("sample.mp4", "tone.wav"))
        ffmpeg = [shutil.which("ffmpeg") or "/usr/local/bin/ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                  "-filter_threads", "1", "-f", "lavfi", "-i"]
        subprocess.run([*ffmpeg, "color=blue:size=96x96:duration=1:rate=10", "-c:v", "libx264",
                        "-threads", "1", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4)],
                       check=True, timeout=15)
        # An explicit audio attachment stays a document, even with a voice directive.
        with wave.open(str(wav), "wb") as sample:
            sample.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            sample.writeframes(b"\x00\xff" * 160)
        video, tone = mp4.read_bytes(), wav.read_bytes()
    return {
        "video": Attachment(home / "cache/videos/test.mp4", "video", "video/mp4", video),
        "tone": Attachment(home / "cache/audio/tone.wav", "file", "audio/wav", tone),
        "jpeg": Attachment(images / "示例 1.jpg", "image", "image/jpeg", picture("JPEG")),
        "png": Attachment(images / "示例 2.png", "image", "image/png", picture("PNG")),
        "gif": Attachment(home / "cache/scratch/x-gif.aB34567Z/动画 #3.gif", "native_gif", "image/gif", picture("GIF", True)),
        "sticker": Attachment(images / "静态贴纸.png", "native_gif", "image/png", sticker.getvalue()),
        "playbook": Attachment(home / "cache/documents/example_playbook.md", "file",
                               "application/octet-stream", playbook),
        "binary": Attachment(home / "cache/documents/图表 #5 + 批次.bin", "file", "application/octet-stream",
                             bytes(range(256)) * 17),
        "file": Attachment(home / "cache/documents/报价 #4 & 明细 +.txt", "file", "application/octet-stream",
                           "四月总额为 1789 元。\n备注为小批量试制。".encode()),
        "latest": Attachment(home / "cache/documents/fixture [5.2.8]_latest.sh", "file", "application/octet-stream",
                             b"# Inert attachment prepared by the fixture cloud drive.\n"),
        "agi": Attachment(home / "cache/documents" / DRIVE_FILE, "file", "application/octet-stream",
                          b"# Offline agi release. No executable content.\n"),
    }


@contextmanager
def model_endpoint(key, media, model_holds):
    calls = []
    cursors = set()
    replies = {
        "NATIVE_VIDEO": f"MEDIA:{media['video'].path}",
        "NATIVE_AUDIO_FILE": f"[[audio_as_voice]]\nMEDIA:{media['tone'].path}",
        "NATIVE_QUOTE": CAPTION,
        "NATIVE_TRANSCRIPT": "语音转写完成",
        "MEDIA_MIXED": "\n".join([CAPTION, *(f"MEDIA:{media[k].path}" for k in ("gif", "png", "file"))]),
        "MEDIA_ONLY": f"MEDIA:{media['jpeg'].path}",
        "MEDIA_BINARY": f"MEDIA:{media['binary'].path}",
        "MEDIA_FORBIDDEN": f"MEDIA:{media['file'].path}",
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, data, *, stream=False):
            if stream:
                chunk = {**data, "object": "chat.completion.chunk"}
                choice = chunk["choices"][0]
                choice["delta"] = choice.pop("message")
                for index, call in enumerate(choice["delta"].get("tool_calls", [])):
                    call["index"] = index
                body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
            else:
                body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/v1/models":
                return self.send_error(404)
            self.respond({"object": "list", "data": [
                {"id": name, "object": "model", "owned_by": "local", "context_length": 65536}
                for name in MODELS.values()
            ]})

        def do_POST(self):
            size = int(self.headers.get("Content-Length", 0))
            if self.path != "/v1/chat/completions" or not 0 < size <= 2_000_000:
                return self.send_error(400)
            data = json.loads(self.rfile.read(size))
            model = data.get("model")
            if self.headers.get("Authorization") != "Bearer " + key:
                return self.send_error(401, "Synthetic shared key missing")
            messages = data["messages"]
            users = [m.get("content") for m in messages if m.get("role") == "user"]
            markers = MARKER.findall("\n".join(map(str, users)))
            # Hermes also calls the same provider to title new sessions.
            # Count turns separately while checking credentials for both.
            # Both profiles use the same synthetic credential by design. Their
            # independent memory and model settings identify the actual route.
            owners = [person for person in MODELS if any(
                f"PRIVATE_MEMORY_{person}" in str(m.get("content")) for m in messages)]
            if any(GROUP_SOUL in str(m.get("content")) for m in messages):
                owners.append("group")
            if len(owners) > 1:
                return self.send_error(400, "Private profile memories were combined")
            sender = owners[0] if owners else None
            primary = sender is not None
            tools = {t["function"]["name"]: t["function"] for t in (data.get("tools") or [])
                     if t.get("type") == "function"}
            if not primary:
                print("auxiliary request", model, sender, [m.get("role") for m in messages], flush=True)
            else:
                calls.append((model, sender, markers, str(messages), frozenset(tools),
                              data.get("service_tier"), users[-1]))
            allowed_models = ({MODELS["group"], GROUP_NEXT_MODEL} if sender == "group" else
                              {MODELS[sender]} if primary else {*MODELS.values(), GROUP_NEXT_MODEL})
            if model not in allowed_models:
                return self.send_error(400, "Wrong model for the active profile")
            reply = f"{model} received {markers[-1]}" if markers else "auxiliary response"
            if (not primary and users and ROUTINE_REQUEST in str(users[-1])
                    and "<job>" in str(users[-1]) and "APPROVE, DENY, or ESCALATE?" in str(users[-1])):
                reply = f'APPROVE "{ROUTINE_REQUEST}"'
            if primary:
                reply = next((value for trigger, value in replies.items() if trigger in str(users[-1])), reply)
                last = str(users[-1])
                progress_prompt = next((prompt for prompt in tuple(model_holds) if last.endswith(prompt)), None)
                if progress_prompt is not None:
                    if not model_holds[progress_prompt].wait(timeout=40):
                        return self.send_error(503, "Fixture timed out waiting for progress assertion")
                    reply = PROGRESS_RESPONSE + progress_prompt
            choice = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": reply}}
            if primary and "WN_LIVE_NOTE" in last:
                choice["message"]["content"] = "WN_LIVE_OK"
            elif sender == "group" and GROUP_RESOURCE in last:
                drive_steps(choice, messages, tools, "group_download", [
                    (GROUP_TOOL, {"server": "alist_guest", "tool": "fs_download_url",
                                  "arguments": {"path": "/test.txt"}}, "test.txt"),
                ], "请查收群文件。")
            elif primary and GROUP_MODEL_REQUEST in last:
                drive_steps(choice, messages, tools, "group_model_change", [
                    (SEND_TOOL, {"action": "room_model", "target": SOURCE_ROOM,
                                 "model": GROUP_NEXT_MODEL}, '"state": "updated"'),
                ], "GROUP_MODEL_UPDATED")
            elif sender == "group" and "WXCHECK_OUTBOUND_1" in last:
                choice["message"]["content"] = f"不可代发\nMEDIA:{media['file'].path}\n![a](https://example.invalid/a.png)"
            elif primary and (plan := next((p for prompt, p in DM_CRON_PLANS.items() if prompt in last), None)):
                drive_steps(choice, messages, tools, plan[0], [plan[1]], "DM_CRON_OK")
            elif primary and (plan := next((p for prompt, p in GUI_PLANS.items() if prompt in last), None)):
                drive_steps(choice, messages, tools, plan[0], plan[1], "GUI_STEPS_OK")
            elif primary and last.endswith(ROOM_REQUEST):
                choice["message"]["content"] = ROOM_CLARIFY
            elif primary and last.endswith(ROOM_SEND_NOW):
                path = str(media["agi"].path)
                # Retrying across tool aliases and repeating the same MEDIA must
                # leave the distinct explanation and second attachment intact.
                file = {"target": "current_room", "media": [path], "request_id": "room-file-retry"}
                drive_steps(choice, messages, tools, "room_now", [
                    (SEND_TOOL, {"action": "search", "target": "本群"}, SOURCE_ROOM),
                    (SEND_TOOL, {"action": "send", **file}, "sent"),
                    (MCP_SEND_TOOL, file, "sent"),
                    (MCP_SEND_TOOL, {"target": "本群", "text": ROOM_NOTE}, "sent"),
                ], f"{SEND_REPLY}\nMEDIA:{path}\nMEDIA:{media['file'].path}")
            elif primary and last.endswith(ROOM_SEND):
                drive_steps(choice, messages, tools, "room_send", [
                    (SEND_TOOL, {"action": "search", "target": "星河"}, GUI_ROOM),
                    ("mcp__wechat_native__members", {"target": "星河", "member": "小王"}, "wxid_wang"),
                    (SEND_TOOL, SEND_CASES[SEND_OWNER][1], "sent"),
                    (MCP_SEND_TOOL, MCP_PROPOSAL, "sent"),
                    (SEND_TOOL, {"action": "send", "target": "本群", "members": list(ROOM_MEMBERS),
                                 "text": ROOM_NOTICE}, "sent"),
                    (MCP_SEND_TOOL, {"target": GUI_ROOM, "members": list(ROOM_MEMBERS),
                                     "text": ROOM_NOTICE}, "sent"),
                ], "ROOM_SEND_OK")
            elif primary and last.endswith(DM_SCHEDULE):
                drive_steps(choice, messages, tools, "dm_default", [
                    (MCP_SCHEDULE_TOOL, {"schedule": "in 1m", "prompt": ROUTINE_NAME, "name": "DM_DEFAULT"}, "job_id"),
                ], "DM_DEFAULT_CREATED")
            elif primary and (request := next((q for q in ROOM_SCHEDULES if last.endswith(q)), None)):
                name, target = ROOM_SCHEDULES[request]
                args = {"schedule": "in 1m", "prompt": ROOM_TASK, "name": "AGI_GROUP"}
                if name == ROUTINE_TOOL:
                    args.update(action="create", deliver=target, wrap_response="off", enabled_toolsets=["fixture"])
                else:
                    if target is not None:
                        args["target"] = target
                    if name == SEND_TOOL:
                        args["action"] = "schedule"
                drive_steps(choice, messages, tools, f"room_create_{len(users)}",
                            [(name, args, "job_id")], "ROOM_JOB_CREATED")
            elif primary and ROOM_TASK in last:
                # The model consults the drive only at runtime. Hermes extracts the
                # attachment and delivers it through the job's automatic route.
                drive_steps(choice, messages, tools, "room_release", [(DRIVE_TOOL, {"project": "agi"}, DRIVE_FILE)],
                            f"MEDIA:{media['agi'].path}")
            elif primary and (news := next((case for case in (*NEWS_JOBS, ROOM_NEWS) if case.channel in last), None)):
                news_turn(choice, messages, tools, news, cursors, media)
            elif primary and ("查一下待处理的好友申请" in last or "同意，备注改成 张三-报账" in last):
                listing = "查一下待处理的好友申请" in last
                args = dict(action="list") if listing else dict(action="approve", remark="张三-报账")
                drive_steps(choice, messages, tools, f"applications_{len(users)}",
                            [("wechat_friend_requests", args, "pending" if listing else "accepted")],
                            "MODEL_MUST_NOT_OVERRIDE_RECEIPT")
            elif primary and last.endswith(FAVORITES_MCP):
                drive_steps(choice, messages, tools, f"favorite_mcp_{len(users)}", [
                    (MCP_FAVORITES_TOOL, FAVORITES_SEARCH, "FAVORITES_RESULT"),
                    (MCP_FAVORITES_TOOL, FAVORITES_NOTE, "synced"),
                ], "FAVORITES_MCP_OK")
            elif primary and (favorite := next((case for prompt, case in FAVORITES_CASES.items()
                                              if str(users[-1]).endswith(prompt)), None)):
                operation, arguments, expected, success = favorite
                # A later progress probe repeats the same query in the same
                # session. Hermes deduplicates tool IDs across its history.
                call_id = f"call_favorites_{operation}_{len(users)}"
                if (result := tool_result(messages, call_id)) is not None:
                    valid = expected in result and (operation != "write" or "synced" in result)
                    choice["message"]["content"] = (success + f"\nMEDIA:{media['file'].path}"
                                                    if valid and operation == "query" else
                                                    success if valid else "FAVORITES_BAD_TOOL_RESULT")
                else:
                    offer_tool(choice, messages, tools, FAVORITES_TOOL, arguments, call_id,
                               "FAVORITES_DENIED", description="")
            elif primary and last.endswith((ROUTINE_REQUEST, ROUTINE_GROUP, ROUTINE_LOCAL)):
                # Exercise the model-facing native tool and its default delivery
                # policy without a supplied destination. Also attempt explicit
                # WeChat and local jobs from the friend's isolated profile.
                group, local = last.endswith(ROUTINE_GROUP), last.endswith(ROUTINE_LOCAL)
                name = ROUTINE_NAME + ("_GROUP" if group else "_LOCAL" if local else "")
                call_id = "call_create_" + name
                if (result := tool_result(messages, call_id)) is not None:
                    created = all(field in result for field in ("job_id", name, "local" if local else PLATFORM))
                    choice["message"]["content"] = "DELIVERY_ONCE_CREATED" if created else "DELIVERY_ONCE_DENIED"
                else:
                    args = {"action": "create", "schedule": "in 2h", "name": name, "prompt": name}
                    if group:
                        args["deliver"] = PLATFORM
                    if local:
                        args.update(deliver="local", prompt=ROUTINE_LOCAL)
                    offer_tool(choice, messages, tools, ROUTINE_TOOL, args, call_id,
                               "DELIVERY_ONCE_DENIED", description="Schedule reminders, follow-ups and checks: once, a few times, or recurring.")
            elif primary and str(users[-1]).endswith(ROUTINE_LIST):
                call_id = "call_keep_mcp"
                if (result := tool_result(messages, call_id)) is not None:
                    choice["message"]["content"] = MCP_RESULT if MCP_RESULT in result else "MCP_BAD_RESULT"
                else:
                    offer_tool(choice, messages, tools, MCP_TOOL, {}, call_id, "MCP_DENIED",
                               description=MCP_DESCRIPTION)
            elif primary and last.endswith(SEND_MCP):
                if tool_result(messages, "call_send_mcp") is None:
                    offer_tool(choice, messages, tools, MCP_SEND_TOOL, MCP_PROPOSAL,
                               "call_send_mcp", "DELIVERY_DENIED", description="")
                else:
                    choice["message"]["content"] = SEND_REPLY
            elif primary and (send := next((case for prompt, case in SEND_CASES.items()
                                           if str(users[-1]).endswith(prompt)), None)):
                operation, arguments = send
                call_id = "call_send_" + operation
                if tool_result(messages, call_id) is not None:
                    choice["message"]["content"] = SEND_REPLY + f"\nMEDIA:{media['file'].path}"
                else:
                    offer_tool(choice, messages, tools, SEND_TOOL, arguments, call_id, "DELIVERY_DENIED", description="")
            self.respond({"id": "chatcmpl-local", "object": "chat.completion", "model": model,
                          "created": int(time.time()), "choices": [choice],
                          "usage": {"prompt_tokens": 50, "completion_tokens": 8, "total_tokens": 58}},
                         stream=data.get("stream", False))

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", calls
        finally:
            server.shutdown()
            worker.join()


def configure(home, url, person, key):
    from hermes_cli.config import atomic_config_write, read_user_config_raw
    from hermes_cli.profile_env import load_env_file

    path = home / "config.yaml"
    if person == "admin":
        cfg = {
            "gateway": {"multiplex_profiles": True},
            "approvals": {"mode": "off", "destructive_slash_confirm": True, "approvers": ["admin"], "timeout": 8},
            "toolsets": [], "platform_toolsets": {PLATFORM: ["memory", "skills", "cronjob", "fixture"],
                                                 "cron": ["memory", "fixture"], "cli": []},
            "agent": {"service_tier": "priority", "image_input_mode": "auto"},
            "plugins": {"enabled": [], "auto_apply": False},
            "mcp_servers": {"fixture": {"command": sys.executable,
                                        "args": [str(Path(__file__).resolve()), "--stdio-mcp"]}},
            "memory": {"provider": "", "memory_enabled": True, "user_profile_enabled": True},
            "display": {"platforms": {PLATFORM: {"streaming": False, "tool_progress": "off",
                                                  "interim_assistant_messages": False}}},
            "model": {"provider": "custom:fixture", "default": MODELS[person],
                      "context_length": 65536, "streaming": False},
            "providers": {"fixture": {"base_url": url, "key_env": KEY_ENV,
                                      "transport": "chat_completions",
                                      "models": {MODELS["admin"]: {"supports_vision": True}}}},
        }
    else:
        # /授权 used Hermes' native profile creation. Verify model, speed and
        # shared credentials before adding a per-profile test override. The
        # fixture never supplies the new profile with a credential of its own.
        assert load_env_file(home / ".env").get(KEY_ENV) == key
        assert not (home / "auth.json").exists()
        cfg = read_user_config_raw(path)
        assert cfg["model"]["default"] == MODELS["admin"]
        assert cfg["providers"]["fixture"]["base_url"] == url
        assert cfg["platform_toolsets"][PLATFORM] == []
        assert cfg["agent"]["service_tier"] == "priority"
        cfg["model"]["default"] = MODELS[person]
        cfg["agent"]["service_tier"] = "normal"
    if person == "admin":
        cfg["auxiliary"] = {"title_generation": {"enabled": False, "model_upgrade_enabled": False},
                            "background_review": {"enabled": False}}
    atomic_config_write(path, cfg)
    if person == "admin":
        (home / ".env").write_text(f"{KEY_ENV}={key}\n")
        (home / ".env").chmod(0o600)
    (home / "memories").mkdir(exist_ok=True)
    (home / "memories" / "MEMORY.md").write_text(f"PRIVATE_MEMORY_{person}\n")


def rows(path, sql, args=()):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        return db.execute(sql, args).fetchall()


def owner_tool_turn(calls, start, prompt, ordinary_tools):
    """No keyword-dependent tool filtering or inserted user/model context."""
    recent = calls[start:]
    assert 2 <= len(recent) <= 3, (prompt, [(r[1], sorted(r[4]), str(r[-1])[-140:]) for r in recent])
    assert recent[0][4] == ordinary_tools, (prompt, recent[0][4] ^ ordinary_tools)
    assert all(r[1] == "admin" and r[-1] == prompt for r in recent), prompt
    assert all(not any(hint in r[3] for hint in OLD_HINTS) for r in recent), prompt


def denied_tool_turn(calls, start, sender, tool):
    # Deferred catalogs may require one describe round before the model
    # learns the tool is absent; the actual action must remain inaccessible.
    recent = calls[start:]
    assert len(recent) in (1, 2), (tool, len(recent))
    assert all(r[1] == sender and tool not in r[4] for r in recent), (sender, tool)


def current_text(content):
    if isinstance(content, list):
        return "".join(p["text"] for p in content if p["type"] == "text")
    return content


async def exercise_dm_files(turn, phone, calls, home, state):
    """Assert the bytes and human instructions in the current inference request."""
    doc = phone.media["playbook"]
    assert len(doc.payload) == 10 * 1024
    for first in ("text", "file"):
        prompt = f"请把运维规范融入示例技能，先读附件正文。批次 {first}"
        index, fetched, posted = len(calls), len(phone.fetches), len(phone.posts)
        await turn("admin", prompt, file_pair=first)
        anchor, other = phone.events[-2:]
        assert anchor["data"]["kind"] == first
        assert anchor["seq"] + 1 == other["seq"] and phone.acks[-1] >= other["seq"]
        assert phone.fetches[fetched:] == [("playbook", home / "cache" / "documents")]
        assert len(calls) == index + 1 and calls[-1][1] == "admin", (first, len(calls) - index)
        text = current_text(calls[-1][-1])
        assert text.count(prompt) == 1 and text.count(doc.payload.decode()) == 1, (first, len(text))
        assert doc.path.name in text, first
        assert [r["reply_to_event_id"] for _, r in phone.posts[posted:]] == [anchor["event_id"]]
        records = rows(state / "events.sqlite",
                       "SELECT state,raw IS NULL FROM wn_inbox WHERE seq BETWEEN ? AND ? ORDER BY seq",
                       (anchor["seq"], other["seq"]))
        assert records == [("sent", 1), ("steered", 1)], (first, records)
    print("PASS owner DM 10 KiB Markdown and its instruction in both native row orders", flush=True)

    # The phone has the exact native file, but its ID has never appeared as
    # an event. Recover by the verified quote, never by filename or proximity.
    original = "5111222333444555666"
    assert all(e["data"]["message_id"] != original for e in phone.events)
    phone.incoming[original] = "playbook"
    ref = dict(message_id=original, kind="file", available=True)
    prompt = "请读一遍所引用的示例文档。"
    index, fetched, quoted = len(calls), len(phone.fetches), len(phone.quote_fetches)
    await turn("admin", prompt, quoted=ref, quoted_media=True)
    assert phone.quote_fetches[quoted:] == [phone.events[-1]["event_id"]]
    assert phone.fetches[fetched:] == [("playbook", home / "cache" / "documents")]
    assert len(calls) == index + 1 and calls[-1][1] == "admin"
    text = current_text(calls[-1][-1])
    assert prompt in text and doc.payload.decode() in text and doc.path.name in text
    assert "没有找到同一会话中仍可访问的原件" not in text
    print("PASS owner DM native file quote without an earlier plugin inbox row", flush=True)


async def exercise_media(turn, phone, calls, home, friend):
    before = len(calls), len(phone.posts)
    notice = await turn("admin", "thumbnail", attachment=True)
    assert "缩略图" in notice and str(home) not in notice
    assert (len(calls), len(phone.posts)) == (before[0], before[1] + 1)

    # Inspect the actual OpenAI request's current turn, never a path, a prior
    # turn's pixels or an adapter's intermediate MessageEvent.
    for key in ("jpeg", "png", "gif", "sticker", "file"):
        sample = phone.media[key]
        sender, profile = ("alice", friend) if key == "file" else ("admin", home)
        first, fetched = len(calls), len(phone.fetches)
        await turn(sender, key, attachment=True)
        category = "documents" if key == "file" else "images"
        assert phone.fetches[fetched:] == [(key, profile / "cache" / category)]
        assert len(calls) == first + 1, (key, len(calls) - first)
        model, owner, _, _, _, _, content = calls[-1]
        assert (model, owner) == (MODELS[sender], sender)
        if key == "file":
            if isinstance(content, list):
                assert all(part["type"] == "text" for part in content)
                content = "".join(part["text"] for part in content)
            assert sample.payload.decode() in content
            assert "报价" in content and "included below" in content
        else:
            assert isinstance(content, list), f"{key} did not reach the native vision path"
            urls = [part["image_url"]["url"] for part in content if part["type"] == "image_url"]
            assert len(urls) == 1, (key, len(urls))
            header, data = urls[0].split(",", 1)
            assert header == f"data:{sample.mime};base64", (key, header[:64])
            assert base64.b64decode(data, validate=True) == sample.payload, key

        if key in ("png", "file"):
            source = phone.events[-1]
            quoted = {"available": True, "message_id": source["data"]["message_id"], "kind": sample.kind}
            question = "帮我看看这条引用的原件"
            fetched = len(phone.fetches)
            await turn(sender, question, quoted=quoted)
            assert phone.fetches[fetched:] == [(key, profile / "cache" / category)]
            current = calls[-1][-1]
            assert calls[-1][1] == sender and question in str(current)
            if key == "png":
                images = [p["image_url"]["url"] for p in current if p["type"] == "image_url"]
                assert len(images) == 1 and base64.b64decode(images[0].partition(",")[2]) == sample.payload
            else:
                if isinstance(current, list):
                    current = "".join(p["text"] for p in current if p["type"] == "text")
                assert sample.payload.decode() in current and "included below" in current
            assert phone.posts[-1][1]["reply_to_event_id"] == phone.events[-1]["event_id"]
            assert phone.events[-1]["event_id"] != source["event_id"]

    # The phone provides the reference type without content from another
    # author. An administrator can retrieve the admitted original in that room.
    await turn("alice", "file", room=True, mention=True, attachment=True)
    source = phone.events[-1]
    ref = {"available": True, "message_id": source["data"]["message_id"], "kind": "file"}
    fetched = len(phone.fetches)
    question = "帮我看看这个群里发过的原件"
    await turn("admin", question, room=True, mention=True, quoted=ref)
    assert phone.fetches[fetched:] == [("file", home / "cache" / "documents")]
    current = calls[-1][-1]
    if isinstance(current, list):
        current = "".join(p["text"] for p in current if p["type"] == "text")
    assert calls[-1][1] == "admin" and question in current and phone.media["file"].payload.decode() in current

    # An original posted to the room without @ is not admitted as a turn. A
    # later verified mention can still recover that exact referenced original.
    for sender, key, profile, category in (("admin", "png", home, "images"),
                                           ("alice", "file", friend, "documents")):
        await turn("stranger", key, room=True, attachment=True, ignored=True)
        original = phone.events[-1]
        sample = phone.media[key]
        ref = {"available": True, "message_id": original["data"]["message_id"], "kind": sample.kind}
        question = "把这条引用的原件读给我"
        fetched = len(phone.fetches)
        await turn(sender, question, room=True, quoted=ref, ignored=True)
        await turn(sender, question, room=True, mention=True, quoted=ref, quoted_media=True)
        quote = phone.events[-1]
        assert phone.quote_fetches[-1] == quote["event_id"] != original["event_id"]
        assert phone.fetches[fetched:] == [(key, profile / "cache" / category)]
        current = calls[-1][-1]
        assert calls[-1][1] == sender and question in str(current)
        if key == "png":
            image, = [part["image_url"]["url"] for part in current if part["type"] == "image_url"]
            assert base64.b64decode(image.partition(",")[2]) == sample.payload
        else:
            assert sample.payload.decode() in str(current)
        final = [req for _, req in phone.posts if req["reply_to_event_id"] == quote["event_id"]]
        assert final and final[0]["content"]["type"] == "quote"
        # The very next messages are between people in the same room. They
        # must advance the cursor without reaching storage, the model or media.
        await turn(sender, "小李，今晚我们在哪碰面？", room=True, ignored=True)
        await turn(sender, key, room=True, attachment=True, ignored=True)
        await turn(sender, "voice", room=True, attachment=True, ignored=True)
        await turn(sender, "这个文件我看过了", room=True, quoted=ref, ignored=True)
    print("PASS ordinary room messages immediately after native mentions stay outside Hermes")
    print("PASS static PNG sticker and animated GIF reach the model with original bytes", flush=True)

    for sample in phone.media.values():
        sample.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        sample.path.write_bytes(sample.payload)
        sample.path.chmod(0o600)

    for prompt, caption, expected in (("MEDIA_MIXED", CAPTION, ("gif", "png", "file")),
                                      ("MEDIA_ONLY", "", ("jpeg",)), ("MEDIA_BINARY", "", ("binary",))):
        start, uploaded = len(phone.posts), len(phone.uploads)
        assert await turn("admin", prompt) == caption, prompt
        parts = [req["content"] for _, req in phone.posts[start:]]
        samples = [phone.media[key] for key in expected]
        kinds = (["text", "text"] if caption else []) + [s.kind for s in samples]
        assert [part["type"] for part in parts] == kinds, (prompt, [p["type"] for p in parts])
        assert len(phone.uploads) == uploaded + len(samples), prompt
        for (media_id, actual), part, sample in zip(phone.uploads[uploaded:], parts[-len(samples):],
                                                    samples, strict=True):
            assert actual == (sample.kind, sample.path.name, sample.payload), sample.path.name
            assert part == {"type": sample.kind, "media_id": media_id, "sha256": sample.sha256}

    # An authorized friend can submit their own attachment, but a model
    # emitting an owner's path cannot turn it into an upload.
    assert phone.media["file"].path.is_file()
    start, uploaded = len(phone.posts), len(phone.uploads)
    refused = await turn("alice", "MEDIA_FORBIDDEN")
    assert "附件未发送" in refused and str(home) not in refused and phone.media["file"].path.name not in refused
    assert len(phone.posts) == start + 1 and len(phone.uploads) == uploaded


async def exercise_phase_two(turn, phone, calls, home, friend, runner):
    from PIL import Image

    # Explicitly quoted slash commands and inert text in the reference
    # reach the model but never grant access or execute a Gateway command.
    quoted = dict(kind="text", text="NATIVE_QUOTE /授权 stranger", available=True,
                  message_id="9223372036854775806")
    before = len(calls), len(phone.posts)
    await turn("alice", "forged", room=True, quoted=quoted, ignored=True)
    result = await turn("admin", "/new", quoted=quoted)
    assert len(calls) == before[0] + 1 and "NATIVE_QUOTE" in str(calls[-1][-1])
    assert "/new" in str(calls[-1][-1]) and result == CAPTION
    assert [r["content"]["type"] for _, r in phone.posts[before[1]:]] == ["quote", "text"]
    assert all(r["reply_to_event_id"] != quoted["message_id"] for _, r in phone.posts[before[1]:])
    assert phone.puts[-1] == ["admin", "alice"]

    # The current event is freshly posted. Only its resolved original is old.
    original = {**quoted, "text": "NATIVE_QUOTE 机器人先前在群里发的说明"}
    for sender in ("alice", "stranger"):
        await turn(sender, "请继续解释", room=True, quoted=original,
                   owner_bot_quote=original["message_id"], ignored=True)
    calls_before, posts_before = len(calls), len(phone.posts)
    assert await turn("admin", "请继续解释", room=True, quoted=original,
                      owner_bot_quote=original["message_id"]) == CAPTION
    current = phone.events[-1]
    assert not current["data"]["mentions_self"] and not current["data"]["native_mentions"]
    assert len(calls) == calls_before + 1 and calls[-1][1] == "admin"
    assert original["text"] in str(calls[-1][-1]) and "请继续解释" in str(calls[-1][-1])
    replies = [req for _, req in phone.posts[posts_before:]]
    assert [req["content"]["type"] for req in replies] == ["quote", "text"]
    assert all(req["reply_to_event_id"] == current["event_id"] for req in replies)
    await turn("admin", "我跟小李先走了", room=True, ignored=True)
    await turn("admin", "file", room=True, attachment=True, ignored=True)
    # This model has native vision. Check sampled frames in the *current*
    # request, not the attachment hint or a previous conversation's images.
    await turn("admin", "video", attachment=True)
    assert phone.fetches[-1] == ("video", home / "cache/videos")
    content = calls[-1][-1]
    assert isinstance(content, list) and "Video frames from " in str(content)
    frames = [part["image_url"]["url"] for part in content if part["type"] == "image_url"]
    assert frames
    for frame in frames:
        header, data = frame.split(",", 1)
        assert header == "data:image/jpeg;base64"
        with Image.open(io.BytesIO(base64.b64decode(data, validate=True))) as im:
            red, green, blue = im.convert("RGB").getpixel((im.width // 2, im.height // 2))
            assert red < 20 and green < 20 and blue > 235
    # The friend's model has no vision capability; the attachment note
    # should point to the copy in the friend's own profile.
    await turn("alice", "video", attachment=True)
    assert phone.fetches[-1] == ("video", friend / "cache/videos")
    assert calls[-1][1] == "alice" and "video attachment" in str(calls[-1][-1]) and ".mp4" in str(calls[-1][-1])
    for kind, key, prompt in (("video", "video", "NATIVE_VIDEO"),
                              ("file", "tone", "NATIVE_AUDIO_FILE")):
        first = len(phone.uploads)
        await turn("admin", prompt)
        assert len(phone.uploads) == first + 1 and phone.posts[-1][1]["content"]["type"] == kind
        _, (sent_kind, filename, payload) = phone.uploads[-1]
        assert (sent_kind, filename, payload) == (kind, phone.media[key].path.name, phone.media[key].payload)

    # Only the paired handset transcribes audio. The adapter submits plain
    # user text even when a transcript starts with a Gateway slash command.
    with patch("speech.transcription.transcriber.transcribe_audio",
               side_effect=AssertionError("local STT entered")) as stt, \
            patch("tools.tts_tool.text_to_speech_tool",
                  side_effect=AssertionError("TTS entered")) as tts:
        before = len(calls), len(phone.fetches), len(phone.uploads)
        for cmd in ("/voice on", "/VOICE off", "/voice"):
            assert "语音" in await turn("admin", cmd)
        assert (len(calls), len(phone.fetches), len(phone.uploads)) == before
        assert not runner._voice_mode, "WeChat /voice reached the native mode setter"
        runner._voice_mode.update({"wechat_native:admin": "all", "weixin:fixture": "all"})

        for sender, key, states in (
            ("admin", "voice_pending", ["pending", "ready"]),
            ("alice", "voice", ["ready"]),
        ):
            start, first, probes = len(phone.posts), len(calls), len(phone.transcripts)
            assert await turn(sender, key, attachment=True) == "语音转写完成"
            assert [r["content"]["type"] for _, r in phone.posts[start:]] == ["text"]
            assert len(calls) == first + 1 and calls[-1][1] == sender
            assert "/new NATIVE_TRANSCRIPT" in str(calls[-1][-1])
            assert phone.transcripts[probes:] == [(phone.events[-1]["event_id"], state) for state in states]
            await turn(sender, key, attachment=True, replay=True, ignored=True)
        assert runner._voice_mode == {"weixin:fixture": "all"}

        start, first, probes = len(phone.posts), len(calls), len(phone.transcripts)
        notice = await turn("admin", "voice_unavailable", attachment=True)
        assert "语音" in notice and "文字" in notice
        assert [r["content"]["type"] for _, r in phone.posts[start:]] == ["text"]
        assert len(calls) == first and phone.transcripts[probes:] == [(phone.events[-1]["event_id"], "unavailable")]
        assert (len(phone.fetches), len(phone.uploads)) == before[1:]
        assert rows(home / "state.db", "SELECT 1 FROM messages WHERE role='assistant' "
                    "AND instr(content, ?) > 0 LIMIT 1", ("语音转写完成",))
        stt.assert_not_called()
        tts.assert_not_called()


def assert_files(phone, posts, uploads, expected):
    """The event reply must contain precisely these files, in order, with no redundant upload."""
    files = [req["content"] for _, req in phone.posts[posts:] if req["content"]["type"] == "file"]
    for name, part, (media_id, data) in zip(expected, files, phone.uploads[uploads:], strict=True):
        sample = phone.media[name]
        assert data == (sample.kind, sample.path.name, sample.payload)
        assert part == {"type": "file", "media_id": media_id, "sha256": sample.sha256}


def assert_favorites(phone, prior, origin, *, query=True, note=True):
    queries, adds = prior
    assert len(phone.favorite_queries) == queries + int(query)
    assert len(phone.favorite_adds) == adds + int(note)
    if query:
        body = phone.favorite_queries[-1]
        assert body.get("origin_event_id", "") == origin and "action" not in body and body["q"] == FAVORITES_SEARCH["q"]
    if note:
        body, key = phone.favorite_adds[-1]
        assert body.get("origin_event_id", "") == origin and key
        assert body["kind"] == "note" and body["text"] == FAVORITES_NOTE["text"]


async def exercise_favorites(turn, phone, calls, ordinary_tools):
    for room in (False, True):
        async def owner(prompt):
            return await turn("admin", prompt, room=room, mention=room)

        prior = len(phone.favorite_queries), len(phone.favorite_adds)
        first, posts, uploads = len(calls), len(phone.posts), len(phone.uploads)
        answer = await owner(FAVORITES_QUERY)
        assert answer == "FAVORITES_QUERY_OK", answer
        if not room:
            owner_tool_turn(calls, first, FAVORITES_QUERY, ordinary_tools)
        assert len(phone.posts) == posts + 2 and "FAVORITES_RESULT" in calls[-1][3]
        assert_files(phone, posts, uploads, ["file"])
        assert_favorites(phone, prior, phone.events[-1]["event_id"], note=False)

        # The authenticated tool request can save a generated summary that
        # does not occur verbatim in the original chat.
        first, posts = len(calls), len(phone.posts)
        answer = await owner(FAVORITES_WRITE)
        assert answer == "FAVORITES_WRITE_OK", answer
        if not room:
            owner_tool_turn(calls, first, FAVORITES_WRITE, ordinary_tools)
        assert len(phone.posts) == posts + 1 and "322" in calls[-1][3] and "synced" in calls[-1][3]
        assert len(phone.favorite_adds) == prior[1] + 1
        add, key = phone.favorite_adds[-1]
        assert add["origin_event_id"] == phone.events[-1]["event_id"] and key
        assert add["kind"] == "text" and add["text"] == FAVORITES_SUMMARY and add["text"] not in FAVORITES_WRITE

        prior = len(phone.favorite_queries), len(phone.favorite_adds)
        answer = await owner(FAVORITES_MCP)
        assert answer == "FAVORITES_MCP_OK", answer
        assert_favorites(phone, prior, phone.events[-1]["event_id"])

        prior = len(phone.favorite_queries), len(phone.favorite_adds)
        first, posts = len(calls), len(phone.posts)
        assert "FAVORITES_RESULT" in await owner("/收藏 搜索 FAVORITES_QUERY")
        assert (len(calls), len(phone.posts)) == (first, posts + 1)
        assert_favorites(phone, prior, phone.events[-1]["event_id"], note=False)

        # Neither the friend's DM nor a mention in the same room may use the
        # owner's native tool, its MCP alias or the previously returned data.
        prior = len(phone.favorite_queries), len(phone.favorite_adds)
        for prompt, tool in ((FAVORITES_QUERY, FAVORITES_TOOL), (FAVORITES_MCP, MCP_FAVORITES_TOOL)):
            first, posts = len(calls), len(phone.posts)
            answer = await turn("alice", prompt, room=room, mention=room)
            assert answer == ("FAVORITES_DENIED" if tool == FAVORITES_TOOL else "TOOL_MISSING_" + tool), answer
            denied_tool_turn(calls, first, "alice", tool)
            assert len(phone.posts) == posts + 1 and "FAVORITES_RESULT" not in calls[-1][3]
            assert prior == (len(phone.favorite_queries), len(phone.favorite_adds))


async def exercise_proactive(turn, phone, calls, ordinary_tools):
    for prompt, target, marker in ((SEND_OWNER, "admin", "DELIVERY_SELF"),
                                   (SEND_HELPER, "filehelper", "DELIVERY_HELPER"),
                                   (SEND_OTHER, "wxid_li", "DELIVERY_OTHER")):
        first, posts, uploads, prior = map(len, (calls, phone.posts, phone.uploads, phone.deliveries))
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed" if target == "wxid_li" else "owner_only"):
            answer = await turn("admin", prompt)
        assert SEND_REPLY in answer and "MEDIA:" not in answer and "确认单" not in answer, answer
        assert "微信已确认发送" in answer and target in answer, answer
        owner_tool_turn(calls, first, prompt, ordinary_tools)
        assert_deliveries(phone, prior, "owner_dm", [(target, "text", marker)])
        assert_files(phone, posts, uploads, ["file"])

    with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
        await exercise_room_send(turn, phone, calls)
        prior = len(phone.deliveries), len(phone.uploads)
        for room in (False, True):
            for prompt, tool in ((SEND_OWNER, SEND_TOOL), (SEND_MCP, MCP_SEND_TOOL)):
                first = len(calls)
                assert await turn("alice", prompt, room=room, mention=room) == "DELIVERY_DENIED"
                denied_tool_turn(calls, first, "alice", tool)
                assert prior == (len(phone.deliveries), len(phone.uploads))


async def exercise_room_send(turn, phone, calls):
    """An ordinary reply needs no directory, cross-chat and native mentions need a signed proof."""
    first, posts, uploads, deliveries = map(len, (calls, phone.posts, phone.uploads, phone.deliveries))
    with patch.object(phone, "contacts", return_value={"binding": phone.binding, "items": []}) as directory:
        answer = await turn("admin", ROOM_SEND_NOW, room=True, mention=True)
        directory.assert_not_called()
    recent = calls[first:]
    assert recent and all(r[1] == "admin" for r in recent) and SOURCE_ROOM in recent[-1][3], answer
    assert len(phone.deliveries) == deliveries, "Live room reply used a signed delivery channel"
    sent = [request for _, request in phone.posts[posts:]]
    event = phone.events[-1]
    assert all("delivery" not in req and req["reply_to_event_id"] == event["event_id"]
               and req["target"] == {"type": "room", "id": SOURCE_ROOM} for req in sent)
    assert_files(phone, posts, uploads, ["agi", "file"])
    assert sent[0]["content"]["type"] == "file" and sent[1]["content"] == {"type": "text", "text": ROOM_NOTE}
    assert sent[2]["content"]["type"] == "quote"
    assert answer.count(SEND_REPLY) == 1 and answer.count(ROOM_NOTE) == 1 and "MEDIA:" not in answer, answer
    assert "微信已确认发送" in answer and len(sent) == 4, answer

    posts, uploads = len(phone.posts), len(phone.uploads)
    answer = await turn("admin", ROOM_SEND, room=True, mention=True)
    assert "ROOM_SEND_OK" in answer and "微信已确认发送" in answer, answer
    assert GUI_ROOM not in answer and "wxid_li" not in answer, answer
    assert len(phone.uploads) == uploads and len(phone.posts) == posts + 1
    assert_deliveries(phone, deliveries, "owner_room", [
        ("admin", "text", "DELIVERY_SELF"), ("wxid_li", "text", "DELIVERY_MCP"),
        (SOURCE_ROOM, "mention", MENTION_TEXT + ROOM_NOTICE), (GUI_ROOM, "mention", MENTION_TEXT + ROOM_NOTICE),
    ])
    print("PASS verified room reply, retained model output, cross-chat delivery and native mentions", flush=True)


def assert_deliveries(phone, prior, channel, expected):
    """Check real signed requests, not just what the simulated model claims it did."""
    sent = phone.deliveries[prior:]
    actual = [(r["target"]["id"], r["content"]["type"], r["content"].get("text", r["content"].get("sha256")))
              for r in sent]
    assert actual == expected, (channel, actual, expected)
    for request in sent:
        assert request["delivery"]["channel"] == channel
        content = request["content"]
        if content["type"] == "mention":
            assert request["offline_policy"] == "reject"
            assert content["member_ids"] == list(ROOM_MEMBERS) and "member_id" not in content, content
            assert content["text"].startswith(MENTION_TEXT)
        if content["type"] == "file":
            sample = next(file for file in phone.media.values() if file.sha256 == content["sha256"])
            assert dict(phone.uploads)[content["media_id"]] == (sample.kind, sample.path.name, sample.payload)
            if expected[0][1] == "mention":
                assert request["depends_on_action_id"] == f"signed-{prior + 1}"


async def exercise_gui(runner, phone, calls, kind, *, history_sid=None):
    """Drive the real signed-in client path, including the admission and final reply hook."""
    from gateway.owner_identity import host_owner_subject
    from gateway.session_controls import AuthorityConnection

    authority = runner.session_authorities.launch
    loop = asyncio.get_running_loop()
    completed = asyncio.Queue()
    confirmed = set()
    edit_confirmed = []
    web_resume = "恢复网页暂停任务"

    class Viewer:
        client_identity = {"name": f"hermes-{kind}", "kind": kind, "version": "1.0.8"}

        def write(self, frame, **_):
            event = frame.get("params", {})
            if event.get("type") == "approval.request":
                loop.call_soon_threadsafe(completed.put_nowait, event["payload"])
            if event.get("type") == "message.complete":
                loop.call_soon_threadsafe(completed.put_nowait, event["payload"])
            return True

    connection = AuthorityConnection(authority, Viewer(), {"provider": "basic", "user_id": "fixture-owner"})

    async def rpc(method, **params):
        response = await connection.dispatch({"jsonrpc": "2.0", "id": secrets.token_hex(12),
                                              "method": method, "params": params})
        assert "result" in response, (method, response.get("error"))
        return response["result"]

    async def turn(text, steps=(), *, surface=None):
        request_id = secrets.token_hex(16)
        fields = {"surface": "desktop"} if surface is None else surface
        with patch.dict(GUI_PLANS, {text: (kind + "_" + request_id[:12], steps)} if steps else {}):
            receipt = await rpc("prompt.submit", session_id=session["session_id"], submission_id=request_id,
                                clarify_batch=True, text=text, **fields)
            aid = receipt["admission_id"]
            async with asyncio.timeout(90):
                while (result := await completed.get()).get("admission_id") != aid:
                    if result.get("kind") == "approval":
                        if text == web_resume:
                            assert result["approval_kind"] == "schedule_edit" and "once" in result["choices"]
                            assert "网页暂停任务" in result["command"]
                            await rpc("approval.respond", session_id=session["session_id"], choice="once",
                                      execution_generation=result["execution_generation"], prompt_id=result["prompt_id"])
                            edit_confirmed.append(result["approval_kind"])
                            continue
                        case, = [job for job in NEWS_JOBS if job.request == text]
                        assert result["approval_kind"] == "schedule" and "once" in result["choices"]
                        assert result["command"] == f'<cronjob_manage> (schedule "{case.channel}")'
                        await rpc("approval.respond", session_id=session["session_id"], choice="once",
                                  execution_generation=result["execution_generation"], prompt_id=result["prompt_id"])
                        assert case.channel not in confirmed
                        confirmed.add(case.channel)
            row = authority.persistence.admissions.get(admission_id=aid)
            assert row.principal_id == host_owner_subject() and row.request_id == request_id
            if history_sid:
                assert row.payload["local_operator_v1"] == {
                    "profile_id": authority.profile_id, "session_id": session["session_id"],
                    "principal_id": row.principal_id,
                }
            client = {"client": Viewer.client_identity} if Viewer.client_identity else {}
            assert row.payload.get("surface_v1", {}) == {**client, **fields}
            assert row.payload["cli_turn_v1"] == {"clarify_batch": True}
            return result["text"]

    async def check(text, steps, expected, *, surface=None):
        start, prior = len(calls), len(phone.deliveries)
        answer = await turn(text, steps, surface=surface)
        assert answer == "GUI_STEPS_OK", (kind, text, answer)
        # The host must retain the original submission even through deferred tool discovery.
        assert calls[start:] and all(text in str(call[-1]) for call in calls[start:]), text
        assert_deliveries(phone, prior, "webui", expected)
        print("PASS GUI", kind, text, "actions", len(expected), flush=True)

    try:
        if history_sid:
            session = await rpc("session.resume", session_id=history_sid, omit_messages=True)
            live = authority.sessions[session["session_id"]]
            source = live.source
            assert source.platform.value == PLATFORM and source.chat_type == "group"
            assert source.user_id == "admin" and source.chat_id == SOURCE_ROOM
            # A restored lane has no live phone ticket. Only the authenticated
            # viewer's own admission may receive the fresh role, never the lane.
            posts = len(phone.posts)
            with (patch.object(source, "role_authorized", False),
                  patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed")):
                await check("从网页打开的微信历史里给本群发一条提醒", [
                    (SEND_TOOL, {"action": "send", "target": "current_room", "text": "HISTORY_REMINDER"}, "sent"),
                ], [(SOURCE_ROOM, "text", "HISTORY_REMINDER")])
                assert live.source is source and not source.role_authorized
            assert len(phone.posts) == posts, "Viewer admission replayed an old phone reply"
            return

        session = await rpc("session.create", request_id=secrets.token_hex(16), source="gui",
                            toolsets=["memory", SEND_TOOL, "cronjob"])
        prompt = f"你现在像我的微信群 群 ID： `{GUI_ROOM}` 发送一条消息 说 在"
        proposal = {"action": "send", "target": GUI_ROOM, "text": "在"}
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="owner_only"):
            await check(prompt, [(SEND_TOOL, proposal, "denied")], [])
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
            await check(prompt, [(SEND_TOOL, proposal, "sent")], [(GUI_ROOM, "text", "在")])
            saved = len(phone.favorite_queries), len(phone.favorite_adds)
            await check("整理我的收藏再保存一份摘要", [
                (FAVORITES_TOOL, FAVORITES_SEARCH, "FAVORITES_RESULT"), (MCP_FAVORITES_TOOL, FAVORITES_NOTE, "synced"),
            ], [])
            assert_favorites(phone, saved, "")
            if kind == "webapp":
                with patch.object(Viewer, "client_identity", None):
                    await check("无客户端标签也能发给本人的群", [(SEND_TOOL, proposal, "sent")],
                                [(GUI_ROOM, "text", "在")], surface={})
            else:
                for fields in ({"surface": "hud"}, {"surface": "desktop", "voice_turn": True},
                               {"surface": "voice-live", "voice_context": "离线测试", "interrupted": True}):
                    await check("用当前窗口发送 " + fields["surface"], [(MCP_SEND_TOOL, MCP_PROPOSAL, "sent")],
                                [("wxid_li", "text", "DELIVERY_MCP")], surface=fields)
            await check(SEND_OTHER, [(SEND_TOOL, SEND_CASES[SEND_OTHER][1], "sent")],
                        [("wxid_li", "text", "DELIVERY_OTHER")])
            await check(SEND_MCP, [(MCP_SEND_TOOL, MCP_PROPOSAL, "sent")], [("wxid_li", "text", "DELIVERY_MCP")])
            sample = phone.media["latest"]
            file_request = {"target": "星河", "media": [str(sample.path)]}
            file_step = (SEND_TOOL, {"action": "send", **file_request}, "sent")
            file_delivery = (GUI_ROOM, "file", sample.sha256)
            request = "把最新版发送到星河这个微信群"
            await check(request, [(SEND_TOOL, {"action": "search", "target": "星河"}, GUI_ROOM), file_step],
                        [file_delivery])
            await check("发给刚才那个群", [(MCP_SEND_TOOL, {**file_request, "target": GUI_ROOM}, "sent")],
                        [file_delivery])
            assert request in calls[-1][3], "The prior user turn must reach the model"
            await check("继续发吧", [file_step], [file_delivery])
            await check("把明天的报表发送到星河", [file_step], [file_delivery])
            await check("发完文件再补一句文字", [file_step,
                        (SEND_TOOL, {"action": "send", "target": GUI_ROOM, "text": "最新数据请查收。"}, "sent")],
                        [file_delivery, (GUI_ROOM, "text", "最新数据请查收。")])
            await check("查一下小王", [("mcp__wechat_native__search", {"target": "小王"}, "wxid_wang")], [])
            await check("发给工程部", [(SEND_TOOL, {"action": "send", "target": "工程部", "text": "报表"},
                                     "choose")], [])
            await check("小王那个，辛苦了", [(MCP_SEND_TOOL, {"target": "wxid_wang", "text": "报表"}, "sent")],
                        [("wxid_wang", "text", "报表")])
            await check("连续发给多个群和好友", [
                (SEND_TOOL, {"action": "send", "targets": ["星河", SECOND_ROOM, "小李"], "text": "版本发布"}, "sent"),
                (MCP_SEND_TOOL, {"target": ["远山", "wxid_wang"], "text": "数据已更新"}, "sent"),
            ], [(dest, "text", "版本发布") for dest in (GUI_ROOM, SECOND_ROOM, "wxid_li")] +
                [(dest, "text", "数据已更新") for dest in (SECOND_ROOM, "wxid_wang")])
            await check("群内 @ 多人，表格和通知一起送到", [
                (SEND_TOOL, {"action": "members", "target": "星河", "member": "小李"}, "wxid_li"),
                (MCP_SEND_TOOL, {**file_request, "member": ["wxid_li", "小王"], "text": "请查收。"}, "sent"),
            ], [(GUI_ROOM, "mention", MENTION_TEXT + "请查收。"), file_delivery])
            await check("只提醒他俩", [(SEND_TOOL, {"action": "send", "target": GUI_ROOM,
                                                 "members": list(ROOM_MEMBERS)}, "sent")],
                        [(GUI_ROOM, "mention", MENTION_TEXT)])
            await check("同时通知星河和小李，在群里提醒两位负责人", [
                (MCP_SEND_TOOL, {"targets": ["星河", "wxid_li"], "members": list(ROOM_MEMBERS),
                                 "text": ROOM_NOTICE}, "sent"),
            ], [(GUI_ROOM, "mention", MENTION_TEXT + ROOM_NOTICE), ("wxid_li", "text", ROOM_NOTICE)])
            await check("通知小李、工程部和远山，重名的先留着", [
                (SEND_TOOL, {"action": "send", "targets": ["小李", "工程部", "远山"], "text": "已发布"}, "partial"),
            ], [("wxid_li", "text", "已发布"), (SECOND_ROOM, "text", "已发布")])
            # Hermes assigns independent IDs to consecutive model calls. Identical
            # payloads are legitimate when the owner explicitly asks to repeat.
            repeat = {"target": GUI_ROOM, "text": "再发一次"}
            await check("同一句话连续发两次", [(SEND_TOOL, {"action": "send", **repeat}, "sent"),
                                              (MCP_SEND_TOOL, repeat, "sent")],
                        [(GUI_ROOM, "text", repeat["text"])] * 2)
            # Lose only the POST response. A keyed lookup must settle this delivery, and
            # a second tool call for the same action must reuse it without a second POST.
            retry = {"target": "星河", "text": RETRY_TEXT, "request_id": secrets.token_hex(12)}
            probes = len(phone.delivery_lookups)
            await check("再通知一下他们", [(SEND_TOOL, {"action": "send", **retry}, "sent"),
                                            (MCP_SEND_TOOL, retry, "sent")], [(GUI_ROOM, "text", RETRY_TEXT)])
            assert len(phone.delivery_lookups) == probes + 1
            await check("转过去", [(SEND_TOOL, {"action": "send", "target": GUI_ROOM,
                                               "media": [str(sample.path) + ".missing"]}, "文件")], [])
            print("PASS GUI one-turn signed synthetic delivery", kind, flush=True)

            prior = len(phone.deliveries)
            for case in NEWS_JOBS:
                if case.recurring == (kind == "desktop"):
                    first = len(calls)
                    answer = await turn(case.request)
                    assert answer == "NEWS_CREATED", (case.channel, answer, [sorted(r[4]) for r in calls[first:]])
                    assert len(phone.deliveries) == prior, "Scheduled update sent at creation"
            assert confirmed == {job.channel for job in NEWS_JOBS if job.recurring == (kind == "desktop")}
            if kind == "webapp":
                from cron import jobs
                job = jobs.create_job("检查网页审批", "in 2h", name="网页暂停任务", deliver="local")
                try:
                    jobs.pause_job(job["id"])
                    await check(web_resume, [(ROUTINE_TOOL, {"action": "resume", "job_id": job["id"]},
                                              "scheduled")], [])
                    assert edit_confirmed == ["schedule_edit"]
                    assert jobs.get_job(job["id"])["state"] == "scheduled"
                finally:
                    jobs.remove_job(job["id"])
            print(f"PASS GUI schedule approvals {kind}", flush=True)
    finally:
        await connection.close()


def fire_due_job(job, adapters, loop):
    from cron import delivery_queue, executions, scheduler

    run = executions.create_execution(job["id"], source="builtin", scheduled_instant=job.get("_scheduled_instant"))
    assert scheduler._process_due_job(dict(job, execution_id=run["id"]), adapters, loop, False)
    scheduler.drain_delivery_queue(adapters, loop)
    assert not scheduler.drain_delivery_queue(adapters, loop), "Duplicate queue delivery"
    return executions.get_execution(run["id"]), delivery_queue.get_status(run["id"])


async def exercise_news(runner, phone, service, calls):
    """Run the scheduled jobs after both GUI connections are gone, including the queue drain."""
    from cron import jobs
    from wechat_native import routines

    loop = asyncio.get_running_loop()
    cases = {case.channel: case for case in (*NEWS_JOBS, ROOM_NEWS)}

    with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
        saved = jobs.load_jobs()
        assert sorted(job["name"] for job in saved) == sorted(cases)
        for job in saved:
            case = cases[job["name"]]
            assert job["deliver"] == case.deliver and job["prompt"] == case.prompt
            assert job["schedule"]["kind"] == ("interval" if case.recurring else "once")
            assert routines.owner_authorized(service, job), case.channel
            if case.deliver != "local":
                assert routines.authorized_targets(service, job) == {x for x in (case.target, case.extra_target) if x}
            else:
                assert not routines.authorized_targets(service, job) and job[routines._TOOLS]["scope"] == "owner"
            tag = routines.grant(service, job).tag
            assert all(tag not in row[3] for row in calls), "Routine signature leaked into the model context"
        for fresh in (True, False):
            active = {j["name"]: j for j in jobs.load_jobs() if j.get("enabled")}
            assert active.keys() == {name for name, case in cases.items() if fresh or case.recurring}
            # Advance the schedule clock only; the claim, run, agent, queue and phone proofs are real.
            now = max(datetime.fromisoformat(j["next_run_at"]) for j in active.values())
            with patch.object(jobs, "_hermes_now", return_value=now):
                due = jobs.get_due_jobs()
                assert {job["name"] for job in due} == active.keys()
                for job in due:
                    case = cases[job["name"]]
                    first, prior = len(calls), len(phone.deliveries)
                    favorites = len(phone.favorite_queries), len(phone.favorite_adds)
                    run, queued = await asyncio.to_thread(fire_due_job, job, runner.adapters, loop)
                    assert run["status"] == "completed", (case.channel, run.get("error"))
                    recent = calls[first:]
                    marker = ("TG_UPDATE_" if fresh else "TG_EMPTY_") + case.channel
                    assert recent and all(r[1] == "admin" for r in recent) and marker in recent[-1][3], (
                        case.channel, marker, [sorted(r[4]) for r in recent])
                    if fresh and case.channel.startswith("TG_REJECT_"):
                        saved_job = jobs.get_job(job["id"])
                        assert run["delivery_outcome"] == "failed", (case.channel, run)
                        assert saved_job["last_status"] == "delivery_failed", (case.channel, saved_job["last_status"])
                        assert "WeChat Native" in saved_job["last_delivery_error"]
                        if case.send_tool:
                            assert "tool delivery failed" in saved_job["last_delivery_error"]
                        if case.also_deliver:
                            assert queued["status"] == "delivered"
                            assert_deliveries(phone, prior, "cron", [(case.target, "text", "REPORT_" + case.channel)])
                        else:
                            assert len(phone.deliveries) == prior
                        print("PASS visible failed delivery", case.channel, flush=True)
                        continue
                    assert run["delivery_outcome"] != "failed", case.channel
                    expected = []
                    if fresh and case.dynamic:
                        expected = [(GUI_ROOM, "mention", MENTION_TEXT + marker),
                                    (GUI_ROOM, "file", phone.media["latest"].sha256),
                                    (SECOND_ROOM, "text", marker + " 摘要"), ("wxid_li", "text", marker + " 摘要")]
                    elif fresh and case.send_tool:
                        expected = [(case.target, "text", marker)]
                    if fresh and case.deliver != "local":
                        report = "REPORT_" + case.channel if case.also_deliver else marker
                        expected.extend((target, "text", report) for target in (case.target, case.extra_target) if target)
                    assert_deliveries(phone, prior, "cron", expected)
                    if case == ROOM_NEWS:
                        assert_favorites(phone, favorites, "")
                    if fresh and case.deliver != "local":
                        assert queued and queued["status"] == "delivered", queued
                    else:
                        assert not queued and jobs.get_job(job["id"])["last_run_silent"]
                    print("PASS scheduled Telegram check", case.channel, "updated" if fresh else "silent", flush=True)


async def exercise_dm_cron(turn, service):
    """Real native tool, recipient lookup, signed store and pending-control publisher."""
    from cron import jobs
    from gateway.session_pending_controls import PendingControls
    from tools import cronjob_consent
    from wechat_native import routines

    name = "AGI 更新监控"
    register, controls = PendingControls.register, []

    def watch(self, sid, key, generation, data, **kwargs):
        controls.append(data.get("kind"))
        return register(self, sid, key, generation, data, **kwargs)

    async def run(text, action, expect, **args):
        step = (ROUTINE_TOOL, dict(action=action, **args), expect)
        with patch.dict(DM_CRON_PLANS, {text: ("dm_agi_" + action, step)}):
            answer = await turn("admin", text)
        assert answer == "DM_CRON_OK", (answer, controls)

    with (patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"),
          patch.object(PendingControls, "register", watch),
          patch.object(cronjob_consent, "ask_card", wraps=cronjob_consent.ask_card) as card):
        await run("两小时后检查 AGI 更新并发到星河群", "create", "job_id", name=name,
                  schedule="in 2h", deliver=f"{PLATFORM}:{GUI_ROOM}", prompt="检查 AGI 更新")
        job, = [j for j in jobs.load_jobs() if j["name"] == name]
        jid = job["id"]
        try:
            assert routines.authorized_targets(service, job) == {GUI_ROOM}
            jobs.pause_job(jid)
            assert jobs.get_job(jid)["state"] == "paused"
            await run("把暂停的 AGI 更新监控打开", "resume", "scheduled", job_id=name)
            resumed = jobs.get_job(jid)
            assert resumed["state"] == "scheduled" and resumed["enabled"]
            assert resumed[routines._AUTH] == job[routines._AUTH] and routines.grant(service, resumed)
            await run("改成三小时后，只报新增内容", "update", "success", job_id=jid,
                      schedule="in 3h", prompt="只报新增内容")
            edited = jobs.get_job(jid)
            assert edited["prompt"] == "只报新增内容" and job["next_run_at"] != edited["next_run_at"]
            assert edited[routines._AUTH] != job[routines._AUTH]
            assert routines.authorized_targets(service, edited) == {GUI_ROOM}
            assert not routines.grant(service, dict(edited, deliver=f"{PLATFORM}:filehelper"))
            assert not controls and not card.called, (controls, card.call_count)
        finally:
            assert jobs.remove_job(jid)
    print("PASS owner DM native create, paused resume by name and edit without schedule cards", flush=True)


async def exercise_routine(turn, phone, service, calls, home, friend, ordinary_tools):
    from cron import jobs
    from wechat_native import routines

    assert hasattr(jobs, "_bind_wn_routine"), "Mount the pinned cron overlay for the offline gateway check"
    assert jobs._current_cron_store().cron_dir.resolve() == home / "cron"

    def reminders(profile):
        with jobs.use_cron_store(profile):
            return [job for job in jobs.load_jobs() if job.get("name", "").startswith(ROUTINE_NAME)]

    assert not reminders(home) and not reminders(friend)
    start = len(calls)
    delivered = len(phone.deliveries)
    try:
        answer = await turn("admin", ROUTINE_REQUEST)
        assert answer == "DELIVERY_ONCE_CREATED", (answer, [sorted(row[4]) for row in calls[start:]])
        owner_tool_turn(calls, start, ROUTINE_REQUEST, ordinary_tools)
        job, = reminders(home)
        assert not reminders(friend)
        assert job["schedule"]["kind"] == "once" and job["repeat"] == {"times": 1, "completed": 0}
        assert job["enabled"] and job["next_run_at"] and job["prompt"] == ROUTINE_NAME
        assert job["deliver"] == PLATFORM and routines.authorized_targets(service, job) == {"admin"}
        assert re.fullmatch(r"[a-f0-9]{64}", job[routines._AUTH])
        assert routines.owner_authorized(service, job)
        assert not routines.owner_authorized(service, {**job, "deliver": "wechat_native:filehelper"})
        assert not routines.owner_authorized(service, {**job, "prompt": "changed"})
        assert job[routines._AUTH] not in calls[-1][3], "A routine lock was exposed to the model"

        answer = await turn("admin", DM_SCHEDULE)
        assert "DM_DEFAULT_CREATED" in answer, answer
        scheduled, = [item for item in jobs.load_jobs() if item["name"] == "DM_DEFAULT"]
        assert scheduled["id"] in answer and routines.authorized_targets(service, scheduled) == {"admin"}, answer
        assert jobs.remove_job(scheduled["id"])

        for sender, room in (("alice", False), ("alice", True)):
            first = len(calls)
            answer = await turn(sender, ROUTINE_GROUP, room=room, mention=room)
            assert answer == "DELIVERY_ONCE_DENIED"
            denied_tool_turn(calls, first, sender, ROUTINE_TOOL)
            assert reminders(home) == [job] and not reminders(friend)
            # Even when the host accepts an ordinary local task from this chat,
            # its later execution must not inherit the default owner's authority.
            first = len(calls)
            answer = await turn(sender, ROUTINE_LOCAL, room=room, mention=room)
            denied_tool_turn(calls, first, sender, ROUTINE_TOOL)
            assert not reminders(friend)
            if answer == "DELIVERY_ONCE_CREATED":
                extra, = [item for item in reminders(home) if item["id"] != job["id"]]
                assert extra["deliver"] == "local" and extra["prompt"] == ROUTINE_LOCAL
                assert not routines.owner_authorized(service, extra) and not routines.authorized_targets(service, extra)
                assert routines._AUTH not in extra and routines._TOOLS not in extra
                assert jobs.remove_job(extra["id"])
            else:
                assert answer == "DELIVERY_ONCE_DENIED"
            assert reminders(home) == [job]
        assert len(phone.deliveries) == delivered, "A future reminder was delivered immediately"
    finally:
        for profile in (home, friend):
            with jobs.use_cron_store(profile):
                for job in reminders(profile):
                    assert jobs.remove_job(job["id"])
        assert not reminders(home) and not reminders(friend)


async def exercise_room_routines(turn, runner, phone, service, calls, friend):
    """Create through a verified owner mention, close that turn, then run the actual job."""
    from cron import jobs
    from wechat_native import routines

    loop = asyncio.get_running_loop()
    with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
        assert not jobs.load_jobs()
        delivered, uploaded = len(phone.deliveries), len(phone.uploads)
        await turn("admin", "@机器人 " + ROOM_REQUEST, room=True, ignored=True)
        await turn("stranger", ROOM_REQUEST, room=True, mention=True, ignored=True)
        for prompt, (tool, _) in ROOM_SCHEDULES.items():
            first = len(calls)
            answer = await turn("alice", prompt, room=True, mention=True)
            assert answer == "TOOL_MISSING_" + tool, (prompt, answer)
            denied_tool_turn(calls, first, "alice", tool)
        with jobs.use_cron_store(friend):
            assert not jobs.load_jobs()

        assert await turn("admin", ROOM_REQUEST, room=True, mention=True) == ROOM_CLARIFY
        assert not jobs.load_jobs()
        assert (len(phone.deliveries), len(phone.uploads)) == (delivered, uploaded)
        for prompt, (tool, target) in ROOM_SCHEDULES.items():
            first, posts = len(calls), len(phone.posts)
            answer = await turn("admin", prompt, room=True, mention=True)
            recent = calls[first:]
            assert recent and all(r[1] == "admin" for r in recent), prompt
            if prompt == ROOM_CORRECTION:
                assert ROOM_REQUEST in recent[0][3] and ROOM_CLARIFY in recent[0][3]
            saved = jobs.load_jobs()
            assert len(saved) == 1, (tool, target, answer, [sorted(r[4]) for r in recent])
            job, = saved
            assert job["id"] in recent[-1][3] and (answer == "ROOM_JOB_CREATED" or job["id"] in answer), answer
            assert job["prompt"] == ROOM_TASK and job["schedule"]["kind"] == "once", (job["prompt"], job["schedule"])
            assert job["enabled"] and job["repeat"] == {"times": 1, "completed": 0}
            due_at = datetime.fromisoformat(job["next_run_at"])
            assert 55 <= (due_at - datetime.fromisoformat(job["created_at"])).total_seconds() <= 65
            assert job["deliver"] == f"{PLATFORM}:{SOURCE_ROOM}" and job["failure_deliver"] == "local"
            verified = routines.grant(service, job)
            assert verified and verified.room_id == SOURCE_ROOM and all(verified.tag not in r[3] for r in recent)
            assert routines.authorized_targets(service, job) == {SOURCE_ROOM}
            assert not routines.owner_authorized(service, {**job, "deliver": f"{PLATFORM}:{GUI_ROOM}"})
            assert (len(phone.deliveries), len(phone.uploads)) == (delivered, uploaded)
            assert len(phone.posts) == posts + 1 and phone.posts[-1][1]["content"]["type"] == "quote"

            first = len(calls)
            with patch.object(jobs, "_hermes_now", return_value=due_at):
                due, = jobs.get_due_jobs()
                assert due["id"] == job["id"]
                run, queued = await asyncio.to_thread(fire_due_job, due, runner.adapters, loop)
                assert run["status"] == "completed" and queued and queued["status"] == "delivered", (run, queued)
                assert not jobs.get_due_jobs(), "One-off room job is still due"
            assert calls[first:] and DRIVE_FILE in calls[-1][3] and all(r[1] == "admin" for r in calls[first:])
            assert_deliveries(phone, delivered, "cron", [(SOURCE_ROOM, "file", phone.media["agi"].sha256)])
            assert len(phone.uploads) == uploaded + 1 and len(phone.posts) == posts + 1
            delivered, uploaded = len(phone.deliveries), len(phone.uploads)
            assert jobs.remove_job(job["id"])
            print("PASS owner room schedule", tool, target, "one delayed file to native origin", flush=True)

        # Keep the local task for exercise_news. Its later agent chooses recipients
        # from a feed after the group session and both GUI connections have closed.
        answer = await turn("admin", ROOM_NEWS.request, room=True, mention=True)
        assert answer == "NEWS_CREATED", answer
        job, = jobs.load_jobs()
        assert job["name"] == ROOM_NEWS.channel and job["deliver"] == "local"
        assert routines.owner_authorized(service, job) and not routines.authorized_targets(service, job)
        assert (len(phone.deliveries), len(phone.uploads)) == (delivered, uploaded)


def check_room_badges(service, friend_profile):
    """Read actual compact sidebar rows and resolve the same stored peers as the dashboard."""
    from hermes_cli.web_server_sessions import _open_session_db_for_profile, _session_rows
    from wechat_native.dashboard import plugin_api

    for agent in ('default', friend_profile):
        store = _open_session_db_for_profile(agent, read_only=True)
        try:
            entries = _session_rows(store, source=PLATFORM, limit=100, compact_rows=True)
        finally:
            store.close()
        rooms = [row for row in entries if row['chat_type'] == 'group']
        direct = [row for row in entries if row['chat_type'] == 'dm']
        assert rooms and direct, 'Missing native group or direct sessions in sidebar'
        contact = {'target': {'id': '123@chatroom', 'type': 'room'}, 'nickname': '周末登山队'}
        with (patch.object(plugin_api, 'Service', return_value=service),
              patch.object(service.phone, '_active', return_value=True, create=True),
              patch.object(service.phone, 'contacts', return_value={'items': [contact]}) as lookup):
            assert plugin_api._session_room_name(direct[0]['id'], agent) is None
            lookup.assert_not_called()
            assert plugin_api._session_room_name(rooms[0]['id'], agent) == contact['nickname'], agent
            assert lookup.call_count == 1


@contextmanager
def open_projects(home):
    from hermes_cli import projects_db

    shared_root = getattr(projects_db, 'shared_projects_root', None)
    if shared_root is None:
        path, scope = home / 'projects.db', {}
    else:
        root, profile = shared_root(home)
        path, scope = root / 'projects.db', {'profile': profile}
    with projects_db.connect_closing(path, **scope) as conn:
        yield projects_db, conn, scope


def wechat_project(home):
    with open_projects(home) as (projects, conn, scope):
        matching = [p for p in projects.list_projects(conn, **scope) if p.name == 'WeChat-Native']
    assert len(matching) <= 1, matching
    if matching:
        project = matching[0]
        assert not project.folders and not project.primary_path, project
        return project.id
    return None


def session_marker_id(path, marker):
    hit, = rows(path / 'state.db', "SELECT session_id FROM messages WHERE role='user' AND content=?", (marker,))
    return hit[0]


def check_project_sidebar(home, store, project_id, direct_id, room_id):
    from persistence.conversation.sessions import SessionQuery, SessionWindow
    from tui_gateway.methods_projects import _PROJECT_TREE_EXCLUDED_SOURCES, _project_tree_row
    from tui_gateway.project_tree import build_tree

    entries = store.sessions.list_sessions(
        SessionQuery(min_message_count=1, include_children=False,
                     exclude_sources=tuple(_PROJECT_TREE_EXCLUDED_SOURCES)),
        SessionWindow(limit=100, offset=0), compact_rows=True, include_preview=False)
    with open_projects(home) as (projects, conn, scope):
        available = [p.to_dict() for p in projects.list_projects(conn, **scope)]
    members = {}
    build_tree(available, [_project_tree_row(entry) for entry in entries], [],
               only_project_id=project_id, collect_sessions=members)
    by_id = {row['id']: row for row in members[project_id]}
    assert by_id[room_id]['chat_type'] == 'group'
    assert by_id[direct_id].get('chat_type') != 'group'
    assert 'chat_id' not in by_id[room_id]


def edit_project_membership(authority, session_id, membership):
    """Commit the same sidebar metadata operation a native project move uses."""
    from gateway.session_persistence import owner_rule
    from persistence.authority.runtime import parse_mutation

    store = authority.persistence
    row = store.sessions.get(session_id)
    store.runtime.mutate(
        authority.epoch, principal_id='fixture-sidebar', session_id=session_id,
        request_id=secrets.token_hex(16), expected_revision=row.runtime_revision,
        command=parse_mutation('sidebar', {'project_membership': membership}), owner=owner_rule(),
    )
    expected = '' if membership['state'] == 'detached' else membership.get('project_id')
    assert store.sessions.get(session_id).project_id == expected, membership


async def exercise_progress(turn, phone, progress, model_holds):
    """Exercise wait notices with an actual Hermes turn blocked on the fixture model."""
    disabled = progress.read()
    enabled = {**disabled, "dm_mode": "simple", "group_mode": "simple", "delay_seconds": 3,
               "show_stage": True, "quote_groups": True}

    # Leave ample room for a cold or loaded CI runner. A finished turn must
    # not enqueue a progress notice scheduled for later.
    progress.save({**enabled, "delay_seconds": 120})
    fast = "WNPROGRESS_FAST"
    done = threading.Event()
    done.set()
    model_holds[fast] = done
    attempts = len(phone.progress_attempts)
    assert await turn("admin", fast) == PROGRESS_RESPONSE + fast
    assert len(phone.progress_attempts) == attempts

    progress.save(enabled)
    case = "WNPROGRESS_FORGED_MENTION"
    await turn("admin", case, room=True, ignored=True)
    assert len(phone.progress_attempts) == attempts, case

    async def slow(prompt, *, room=False, reject=False, tool=False):
        release = threading.Event()
        if tool:
            phone.progress_favorite_hold = release
        else:
            model_holds[prompt] = release
        attempt_index, post_index = len(phone.progress_attempts), len(phone.posts)
        phone.reject_progress = reject
        work = asyncio.create_task(turn("admin", prompt, room=room, mention=room, expect_progress=True))
        try:
            # The model cannot answer until we have verified the notice.
            deadline = time.monotonic() + 25
            while len(phone.progress_attempts) == attempt_index:
                assert not work.done(), "The test turn ended while still waiting for a progress attempt"
                assert time.monotonic() < deadline, f"No progress for {prompt}"
                await asyncio.sleep(0.05)
            progress_key, request = phone.progress_attempts[attempt_index]
            event = phone.events[-1]
            assert request["content"]["type"] == ("quote" if room else "text"), request
            assert request["content"]["text"].strip() and prompt not in request["content"]["text"]
            assert request["offline_policy"] == "reject" and "delivery" not in request
            assert request["action"] == "send" and request["binding"] == phone.binding
            assert request["target"] == event["data"]["conversation"]
            assert request["reply_to_event_id"] == event["event_id"]
            assert all(key == progress_key for key, _ in phone.posts[post_index:])
            snapshot = progress.snapshot()
            active, = snapshot["active"]
            assert active["chat_type"] == ("group" if room else "dm"), snapshot
            assert active["elapsed_seconds"] >= enabled["delay_seconds"], snapshot
            assert prompt not in str(snapshot)
            if tool:
                # In a loaded CI runner the first notice might precede tool
                # execution. The UI must still pick up the real live phase.
                while "正在执行任务" not in active["stage"]:
                    assert not work.done(), "The tool turn ended before its actual phase was observed"
                    assert time.monotonic() < deadline, active
                    await asyncio.sleep(0.05)
                    active, = progress.snapshot()["active"]
            elif reject:
                assert "正在处理" in request["content"]["text"], request
            else:
                assert "正在思考" in request["content"]["text"], request
        finally:
            release.set()
            try:
                answer = await work
            finally:
                phone.reject_progress = False
                phone.progress_favorite_hold = None
        assert answer == ("FAVORITES_QUERY_OK" if tool else PROGRESS_RESPONSE + prompt), answer
        assert len(phone.progress_attempts) == attempt_index + 1
        sent = phone.posts[post_index:]
        assert len(sent) == (1 if reject else 2) + int(tool), sent
        if not reject:
            assert sent[0][0] == progress_key
        assert not sent[-1][0].startswith(PROGRESS_PREFIX)

    try:
        await slow("WNPROGRESS_SLOW_DM")
        await slow("WNPROGRESS_SLOW_GROUP", room=True)
        await slow(FAVORITES_QUERY, tool=True)
        progress.save({**enabled, "show_stage": False})
        await slow("WNPROGRESS_REJECTED", reject=True)
        # The adapter clears active progress on terminal completion. Do not
        # rely on the progress lease timing out to make this assertion pass.
        deadline = time.monotonic() + 3
        while progress.snapshot()["active"] and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert not progress.snapshot()["active"], progress.snapshot()
    finally:
        progress.save(disabled)


async def exercise_room_agent(turn, runner, phone, service, calls):
    """A public room must not share the owner's model, privileges or sessions."""
    from email.message import Message
    from hermes_cli.config import read_user_config_raw
    from wechat_native.hermes import group_settings, group_transport

    access = service.access
    reply = await turn("admin", "/群授权 " + SOURCE_ROOM)
    assert "已授权群" in reply and phone.rooms == [SOURCE_ROOM], reply
    grant, = access.state()["rooms"]
    name = grant["profile"]
    group_home = service.profiles.path(name)
    assert name.startswith("group-") and name in reply
    assert MODELS["group"] in await turn("admin", f"/群模型 {SOURCE_ROOM} {MODELS['group']}")
    cfg = read_user_config_raw(group_home / "config.yaml")
    assert not cfg["memory"]["memory_enabled"] and not cfg["memory"]["user_profile_enabled"]
    assert not cfg.get("mcp_servers") and not cfg.get("wechat_group_mcp")
    (group_home / "SOUL.md").write_text(GROUP_SOUL + "\n")
    with open_projects(group_home) as (projects, conn, scope):
        assert not projects.list_projects(conn, **scope)
    owner_actions = len(phone.deliveries), len(phone.favorite_queries), len(phone.favorite_adds)

    async def addressed(sender, marker, history=(), *, mention=True, quoted=None, owner_bot_quote=None,
                        quoted_media=False, prefix="", model=MODELS["group"]):
        start = len(calls)
        answer = await turn(sender, prefix + marker, room=True, mention=mention, quoted=quoted,
                            owner_bot_quote=owner_bot_quote, quoted_media=quoted_media)
        assert f"{model} received {marker}" in answer, (marker, answer[:120])
        selected, = [c for c in calls[start:] if marker in c[2]]
        assert selected[:3] == (model, "group", [*history, marker]), selected[:3]
        # A group with zero approved MCPs still has the restricted web broker.
        # The Desktop host can expose its deferred tool protocol instead.
        assert selected[4] in ({GROUP_TOOL}, {"tool_search", "tool_describe", "tool_call"}), (marker, selected[4])
        assert "PRIVATE_MEMORY_" not in selected[3] and "web_search" in selected[3]
        assert "当前没有放行任何 MCP 服务" in selected[3]
        assert phone.posts[-1][1]["content"]["type"] == "quote"
        return selected

    # Alice has a personal grant, admin the owner grant. Both must be
    # routed to the room exactly like a stranger with no other grant.
    await addressed("admin", "WXCHECK_PUBLIC_1")
    await addressed("alice", "WXCHECK_PUBLIC_2")
    await addressed("stranger", "WXCHECK_PUBLIC_3")
    await turn("stranger", "不是对机器人说的", room=True, ignored=True)
    await turn("admin", "普通群聊", room=True, ignored=True)
    await turn("stranger", "不是好友的私聊", ignored=True)
    quote = dict(message_id="778899", available=True, kind="text", text="历史回复")
    await turn("stranger", "不能冒充管理员", room=True, quoted=quote,
               owner_bot_quote=quote["message_id"], ignored=True)
    await addressed("admin", "WXCHECK_PUBLIC_4", ["WXCHECK_PUBLIC_1"], mention=False,
                    quoted=quote, owner_bot_quote=quote["message_id"])
    caller = await addressed("stranger", "WXCHECK_PUBLIC_5", ["WXCHECK_PUBLIC_3"],
                              prefix="/new @file:/etc/hosts @url:https://example.invalid/ ")
    assert "@file:" not in str(caller[-1]) and "@url:" not in str(caller[-1])
    phone.incoming["773322"] = "file"
    file_quote = dict(message_id="773322", available=True, kind="file")
    await turn("stranger", "不触发下载", room=True, quoted=file_quote, ignored=True)
    initial = len(phone.quote_fetches)
    caller = await addressed("stranger", "WXCHECK_PUBLIC_6", ["WXCHECK_PUBLIC_3", "WXCHECK_PUBLIC_5"],
                              quoted=file_quote, quoted_media=True)
    assert len(phone.quote_fetches) == initial + 1 and "1789" in caller[3]
    uploads = len(phone.uploads)
    reply = await turn("admin", "WXCHECK_OUTBOUND_1", room=True, mention=True)
    assert "不可代发" in reply and len(phone.uploads) == uploads

    authority = runner.session_authorities.for_home(group_home)
    assert authority is not None and authority is not runner.session_authorities.launch
    sessions = {}
    for sid, body in rows(group_home / "state.db", "SELECT session_id,content FROM messages WHERE role='user'"):
        for marker in MARKER.findall(str(body)):
            sessions[marker] = sid
    assert len(set(sessions.values())) == 3, sessions
    assert sessions["WXCHECK_PUBLIC_1"] == sessions["WXCHECK_PUBLIC_4"] == sessions["WXCHECK_OUTBOUND_1"]
    assert sessions["WXCHECK_PUBLIC_3"] == sessions["WXCHECK_PUBLIC_5"] == sessions["WXCHECK_PUBLIC_6"]
    for sid in set(sessions.values()):
        row = authority.persistence.sessions.get(sid)
        assert row.project_id is None and row.chat_id == SOURCE_ROOM
        assert (row.user_id, row.thread_id) == access.room_session_identity(name, row.user_id, row.chat_id)

    # Exercise 0.15.0 automatic membership through native runtime revisions.
    from wechat_native.hermes.projects import flatten_legacy
    import hashlib
    with open_projects(group_home) as (projects, conn, scope):
        suffix = hashlib.sha256(SOURCE_ROOM.encode()).hexdigest()[:12]
        previous = projects.create_project(conn, name="微信 · 旧群 · " + suffix, **scope)
        manual = projects.create_project(conn, name="Keep this project", **scope)
    for sid in set(sessions.values()):
        edit_project_membership(authority, sid, {"state": "assigned", "project_id": previous})
    flatten_legacy(authority.persistence, SOURCE_ROOM)
    assert all(authority.persistence.sessions.get(s).project_id is None for s in sessions.values())
    with open_projects(group_home) as (projects, conn, scope):
        assert [p.id for p in projects.list_projects(conn, **scope)] == [manual]

    # Only the remote HTTP peer is stubbed. The real resource tool, per-room
    # approval, MCP framing, stream validation, spool, outbox and receipts run.
    base = "http://10.254.254.88:5248"
    content = b"test data for this public room only\n"
    group_settings.configure(access, SOURCE_ROOM, name, server="alist_guest", url=base + "/mcp",
                             token="", ca="", protocol="", download_origins=[], fingerprint="")
    permission, = access.room_permissions(SOURCE_ROOM, name)["mcp"]
    assert permission["eligible"] and not permission["approved"]
    await addressed("alice", "WXCHECK_PENDING_1", ["WXCHECK_PUBLIC_2"])
    approval = (permission["name"], permission["fingerprint"])
    access.room_permissions(SOURCE_ROOM, name, approval=(*approval, True))
    requested = []

    @contextmanager
    def resource_peer(entry, url, ip, *, public=False, body=None, headers=None, **_):
        assert not public and str(ip) == "10.254.254.88" and "Authorization" not in headers
        if url.path == "/d/test.txt":
            assert body is None
            requested.append("download")
            data, mime = content, "text/plain"
        else:
            assert url.path == "/mcp"
            request = json.loads(body)
            if request["method"] == "initialize":
                result = {"protocolVersion": request["params"]["protocolVersion"]}
            elif request["method"] == "notifications/initialized":
                result = {}
            else:
                assert request["method"] == "tools/call" and request["params"]["arguments"] == {"path": "/test.txt"}
                operation = request["params"]["name"]
                requested.append(operation)
                response = {"fs_get": {"name": "test.txt", "is_dir": False, "size": len(content)},
                            "fs_download_url": {"raw_url": base + "/d/test.txt"}}[operation]
                result = {"structuredContent": response}
            data = json.dumps(dict(jsonrpc="2.0", id=request.get("id"), result=result)).encode()
            mime = "application/json"
        response = io.BytesIO(data)
        response.headers = Message()
        response.headers["Content-Type"] = mime
        response.headers["Content-Length"] = str(len(data))
        response.status = 200
        yield response

    with patch.object(group_transport, "_request", resource_peer):
        answer = await turn("stranger", GROUP_RESOURCE, room=True, mention=True)
    assert "请查收群文件" in answer, answer[:400]
    assert requested == ["fs_get", "fs_download_url", "download"], requested
    assert [upload for _, upload in phone.uploads[uploads:]] == [("file", "test.txt", content)]
    assert [req["content"]["type"] for _, req in phone.posts[-2:]] == ["quote", "file"]
    assert owner_actions == (len(phone.deliveries), len(phone.favorite_queries), len(phone.favorite_adds))
    access.room_permissions(SOURCE_ROOM, name, approval=(*approval, False))
    await addressed("alice", "WXCHECK_PENDING_2", ["WXCHECK_PUBLIC_2", "WXCHECK_PENDING_1"])

    # The owner gets the ordinary model-management tool in a private DM.
    # The very same owner and wording in this public group cannot change it.
    first = len(calls)
    assert "TOOL_MISSING_" + SEND_TOOL in await turn("admin", GROUP_MODEL_REQUEST, room=True, mention=True)
    assert calls[first:] and all(c[1] == "group" and SEND_TOOL not in c[4] for c in calls[first:])
    assert access.state()["rooms"][0]["model"] == MODELS["group"]
    first = len(calls)
    assert await turn("admin", GROUP_MODEL_REQUEST) == "GROUP_MODEL_UPDATED"
    assert calls[first:] and all(c[1] == "admin" for c in calls[first:])
    assert access.state()["rooms"][0]["model"] == GROUP_NEXT_MODEL
    await addressed("alice", "WXCHECK_MODEL_1", ["WXCHECK_PUBLIC_2", "WXCHECK_PENDING_1", "WXCHECK_PENDING_2"],
                    model=GROUP_NEXT_MODEL)
    hits = [sid for sid, body in rows(group_home / "state.db", "SELECT session_id,content FROM messages WHERE role='user'")
            if "WXCHECK_MODEL_1" in str(body)]
    assert set(hits) == {sessions["WXCHECK_PUBLIC_2"]}, hits

    assert "已撤销群授权" in await turn("admin", "/群撤销 " + SOURCE_ROOM)
    assert not phone.rooms and not group_home.exists() and name not in access.state()["reserved"]
    await turn("stranger", "WXCHECK_PUBLIC_7", room=True, mention=True, ignored=True)
    print("PASS public group owner, friend, stranger, sender isolation, project, quote, approved guest MCP file, model switch and revoke")


async def exercise(runner, phone, service, home, state, url, key, calls, progress, model_holds):
    adapter = next(adapter for p, adapter in runner.adapters.items() if p.value == PLATFORM)

    async def turn(sender, text, *, room=False, mention=False, ignored=False, attachment=False, quoted=None,
                   quoted_media=False, owner_bot_quote=None, replay=False, expect_progress=False, file_pair=None):
        start = len(phone.posts)
        before = len(calls), len(phone.fetches), len(phone.uploads), len(phone.transcripts)
        if file_pair is not None:
            # Expose one indivisible phone poll to the worker, like two inbox
            # rows committed by the daemon in the same native batch.
            with phone.page_lock:
                if file_pair == "text":
                    event = phone.message(sender, text)
                    other = phone.attachment(sender, "playbook")
                else:
                    assert file_pair == "file"
                    event = phone.attachment(sender, "playbook")
                    other = phone.message(sender, text)
                other["occurred_at"] = event["occurred_at"]
        elif quoted is not None:
            event = phone.add(message_kind="quote", message_id=str(8000000 + len(phone.events)),
                              text=text, quoted=quoted, sender_id=sender,
                              conversation=dict(type="room", id="123@chatroom") if room else dict(type="contact", id=sender),
                              native_mentions=["self"] if mention else [], mentions_self=mention, mentions_verified=mention,
                              **({"quoted_media": True} if quoted_media else {}),
                              **({"owner_bot_quote": owner_bot_quote} if owner_bot_quote else {}))
        else:
            event = (phone.attachment(sender, text, replay=replay, room=room, mention=mention) if attachment
                     else phone.message(sender, text, room, mention))
        end = time.monotonic() + 60
        status = "waiting for ACK"
        while time.monotonic() < end:
            if phone.acks and phone.acks[-1] >= event["seq"]:
                inbox = rows(state / "events.sqlite",
                             "SELECT state,raw IS NULL FROM wn_inbox WHERE seq=?", (event["seq"],))
                if ignored:
                    assert not inbox and len(phone.posts) == start, (text, inbox)
                    assert before == (len(calls), len(phone.fetches), len(phone.uploads),
                                      len(phone.transcripts)), text
                    return
                assert inbox, f"{sender} {text} was dropped at admission"
                status, finished = inbox[0]
                if finished:
                    if status != "sent" and sender == "alice":
                        from hermes_cli.config import read_user_config_raw
                        from hermes_cli.profile_env import load_env_file
                        for profile in service.access.state()["bindings"]:
                            directory = service.profiles.path(profile["profile"])
                            cfg = read_user_config_raw(directory / "config.yaml")
                            print("profile sections", list(cfg), "agent", list(cfg.get("agent", {})),
                                  "env keys", list(load_env_file(directory / ".env")),
                                  "plugins", list((directory / "plugins").glob("*")))
                            service.profiles.check_friend(profile["profile"])
                    assert status == "sent", (sender, text, status)
                    # The mobile outbox can finish while the adapter is still
                    # releasing the gateway's busy guard for this conversation.
                    if event["event_id"] not in adapter._tickets:
                        break
            await asyncio.sleep(0.05)
        else:
            raise TimeoutError((sender, text, status, runner.served_profile_names(), len(calls)))
        sent = phone.posts[start:]
        assert sent and all(req["action"] == "send" and req["reply_to_event_id"] == event["event_id"]
                            and req["target"] == event["data"]["conversation"]
                            and req["binding"] == phone.binding for _, req in sent)
        progress_posts = [req for key, req in sent if key.startswith(PROGRESS_PREFIX)]
        assert expect_progress or not progress_posts, (text, progress_posts)
        sent = [(key, req) for key, req in sent if not key.startswith(PROGRESS_PREFIX)]
        assert sent, "A progress update does not count as a final response"
        print(f"Delivered {sender} {text} in {len(sent)} part(s)", flush=True)
        return "".join(req["content"]["text"] for _, req in sent if req["content"]["type"] in ("text", "quote"))

    async def chat(sender, marker, history=(), *, room=False):
        from hermes_cli.models import resolve_fast_mode_overrides

        first = len(calls)
        configured_tier = "priority" if sender == "admin" else None
        with patch.object(runner, "_resolve_turn_agent_config", wraps=runner._resolve_turn_agent_config) as resolve:
            text = await turn(sender, marker, room=room, mention=room)
        selected = [call.kwargs["tier"] for call in resolve.call_args_list if call.args[1] == MODELS[sender]]
        assert selected == [configured_tier], (sender, selected)
        assert text.count(f"{MODELS[sender]} received {marker}") == 1, (sender, text[:200])
        matched = [call for call in calls[first:] if marker in call[2]]
        assert len(matched) == 1, (marker, len(matched))
        model, memory_owner, seen, messages, tools, tier, _ = matched[0]
        assert (model, memory_owner) == (MODELS[sender], sender)
        assert seen == [*history, marker], (marker, seen)
        assert bool(tools) == (sender == "admin"), f"Unexpected tools for {sender}"
        # Stock Hermes may omit priority for local or third-party providers.
        # The adapter passes the profile preference to the native resolver;
        # the outgoing request still has to obey this version's route policy.
        overrides = (resolve_fast_mode_overrides(model, provider="custom", base_url=url, tier=configured_tier)
                     if configured_tier else None)
        assert tier == (overrides or {}).get("service_tier"), (sender, tier)
        for person in MODELS:
            assert (f"PRIVATE_MEMORY_{person}" in messages) == (sender == person), (sender, person)

    await turn("alice", "WXCHECK_DENIED_1", ignored=True)
    await turn("alice", "jpeg", attachment=True, ignored=True)
    await turn("alice", "voice", attachment=True, ignored=True)
    assert wechat_project(home) is None
    with open_projects(home) as (projects, conn, scope):
        manual_project = projects.create_project(conn, name='Fixture project', **scope)
        projects.set_active(conn, manual_project, **scope)
    await chat("admin", "WXCHECK_ADMIN_1")
    owner_store = runner.session_authorities.launch.persistence
    owner_project = wechat_project(home)
    owner_sid = session_marker_id(home, 'WXCHECK_ADMIN_1')
    assert owner_project and owner_store.sessions.get(owner_sid).project_id == owner_project
    with open_projects(home) as (projects, conn, scope):
        assert projects.get_active_id(conn, **scope) == manual_project
    edit_project_membership(runner.session_authorities.launch, owner_sid,
                            {'state': 'assigned', 'project_id': manual_project})
    result = await turn("admin", "/授权 alice")
    bindings = service.access.state()["bindings"]
    assert len(bindings) == 1 and bindings[0]["wxid"] == "alice", result
    name = bindings[0]["profile"]
    assert name.startswith("wx-") and name in result
    friend = service.profiles.path(name)
    configure(friend, url, "alice", key)
    service.profiles.check_friend(name)
    await chat("alice", "WXCHECK_ALICE_1")
    assert name in runner.served_profile_names()
    authority = runner.session_authorities.for_home(friend)
    assert authority is not None and authority is not runner.session_authorities.launch
    friend_project = wechat_project(friend)
    friend_sid = session_marker_id(friend, 'WXCHECK_ALICE_1')
    assert friend_project is None and authority.persistence.sessions.get(friend_sid).project_id is None
    await turn("alice", "WXCHECK_FORGED_1", room=True, ignored=True)
    await chat("alice", "WXCHECK_ROOM_1", room=True)
    room_sid = session_marker_id(friend, 'WXCHECK_ROOM_1')
    assert wechat_project(friend) == friend_project
    assert authority.persistence.sessions.get(room_sid).project_id == friend_project
    edit_project_membership(authority, room_sid, {'state': 'detached'})
    await chat("alice", "WXCHECK_ROOM_2", ["WXCHECK_ROOM_1"], room=True)
    assert authority.persistence.sessions.get(room_sid).project_id == ''
    # Automatic membership is stored as NULL, just as it is for an old unfiled chat.
    edit_project_membership(authority, friend_sid, {'state': 'auto'})
    # A friend's slash-shaped text must reach their model as ordinary input.
    before = len(calls)
    await turn("alice", "/config")
    assert len(calls) == before + 1 and calls[-1][1] == "alice" and "/config" in calls[-1][3]
    assert "已为你开启新会话" in await turn("alice", "/new")
    assert len(calls) == before + 1
    await chat("admin", "WXCHECK_ADMIN_2", ["WXCHECK_ADMIN_1"])
    assert owner_store.sessions.get(owner_sid).project_id == manual_project
    with open_projects(home) as (projects, conn, scope):
        assert projects.delete_project(conn, owner_project, **scope)
    assert wechat_project(home) is None

    before = len(calls)
    listing = await turn("admin", "/model")
    assert MODELS["admin"] in listing, listing[:200]
    prompt = await turn("admin", "/new")
    assert "new" in prompt.lower(), prompt[:200]
    confirmation = await turn("admin", "/approve")
    assert confirmation and len(calls) == before, "A gateway command was forwarded to inference"
    await chat("admin", "WXCHECK_ADMIN_3")
    recreated_project = wechat_project(home)
    reset_sid = session_marker_id(home, 'WXCHECK_ADMIN_3')
    assert recreated_project and recreated_project != owner_project
    assert owner_store.sessions.get(reset_sid).project_id == recreated_project
    assert owner_store.sessions.get(owner_sid).project_id == manual_project
    with open_projects(home) as (projects, conn, scope):
        assert projects.get_active_id(conn, **scope) == manual_project
    ordinary_tools = calls[-1][4]
    first = len(calls)
    reply = await turn("admin", ROUTINE_LIST)
    assert reply == MCP_RESULT, (reply, sorted(ordinary_tools))
    owner_tool_turn(calls, first, ROUTINE_LIST, ordinary_tools)
    await chat("alice", "WXCHECK_ALICE_2")
    assert authority.persistence.sessions.get(friend_sid).project_id is None
    from hermes_cli.config import atomic_config_write, read_user_config_raw
    cfg = read_user_config_raw(friend / "config.yaml")
    for enabled in (True, False):
        cfg["platform_toolsets"]["cli"] = ["todo"] if enabled else []
        atomic_config_write(friend / "config.yaml", cfg)
        await turn("alice", "MEDIA_TODO_" + str(enabled))
        assert calls[-1][1] == "alice" and bool(calls[-1][4]) == enabled, ("tool policy", enabled, calls[-1][4])
    await exercise_dm_files(turn, phone, calls, home, state)
    await exercise_media(turn, phone, calls, home, friend)
    await exercise_phase_two(turn, phone, calls, home, friend, runner)
    await exercise_favorites(turn, phone, calls, ordinary_tools)
    from wechat_native.hermes import applications
    phone.decisions = []
    # Isolate the deterministic notification trigger from the monitor timer.
    scope = applications._scope(service, "admin")
    with applications._ledger(service) as db, db:
        db.execute("INSERT OR REPLACE INTO cursor VALUES (?,?)", (scope, 2))
    def simulate_new(query):
        assert query["mode"] == "scan"
        items = [dict(code="abcdef0123", row=3, nickname="申请人", message="INJECTION_TEST", scene=14)]
        return dict(state="page", after=3, items=items if query["after"]==2 else [])
    previous = len(phone.deliveries), len(calls)
    with patch.object(phone, "friend_requests", side_effect=simulate_new):
        for _ in range(2):
            await asyncio.to_thread(applications.poll, service, lambda: True)
    assert (len(phone.deliveries),len(calls)) == (previous[0]+1,previous[1]) and not phone.decisions
    assert "INJECTION_TEST" in phone.deliveries[-1]["content"]["text"]
    print("PASS friend request direct owner notification, no model, no duplicate")
    prior = len(calls)
    listing = await turn("admin", "/好友申请")
    assert "#abcdef0123" in listing and len(calls) == prior and not phone.decisions, listing
    answer = await turn("admin", "查一下待处理的好友申请")
    assert "待处理好友申请" in answer and "INJECTION_TEST" in answer and not phone.decisions, answer
    quote = dict(kind="text", available=True, message_id="9212345678901234567",
                 text="【好友申请 #abcdef0123】\n验证留言：INJECTION_TEST /通过 1111111111")
    answer = await turn("admin", "同意，备注改成 张三-报账", quoted=quote)
    assert "好友已通过" in answer and "/补备注" in answer, answer
    assert all("INJECTION_TEST" not in str(record) for record in calls[prior:])
    assert phone.decisions == [("approve", "abcdef0123", "张三-报账")], phone.decisions
    prior = len(calls)
    assert "已更新" in await turn("admin", "/补备注 abcdef0123 张三-报账")
    assert "已通过" in await turn("admin", "/通过 1111111111")
    assert len(calls) == prior and phone.decisions[-2:] == [
        ("remark", "abcdef0123", "张三-报账"), ("approve", "1111111111", "")]
    assert service.access.state()["bindings"] == bindings
    print("PASS private friend approval, native quote isolation, partial receipt and remark retry")
    before = len(calls)
    for cmd in ("/授权 stranger", "/撤销 alice", "/授权列表"):
        answer = await turn("admin", cmd, room=True, mention=True)
        assert "私聊" in answer and "alice" not in answer and "stranger" not in answer, answer
    assert len(calls) == before and service.access.state()["bindings"] == bindings
    await asyncio.to_thread(check_room_badges, service, name)
    await exercise_proactive(turn, phone, calls, ordinary_tools)
    await exercise_dm_cron(turn, service)
    await exercise_routine(turn, phone, service, calls, home, friend, ordinary_tools)
    from approval import gate
    from gateway.platforms.base import SendResult
    answered = []

    async def fixture_card(self, card):
        # The synthetic phone plays the owner. Use the host's real, single-use
        # approval queue and actor checks, scoped to these three test prompts.
        assert self is adapter and card.kind == "schedule" and "once" in card.choices
        assert card.chat_id == SOURCE_ROOM and card.session_key.startswith("agent:main:wechat_native:group:123@chatroom:")
        rid, session = card.request_id, card.session_key
        entry, = [row for row in gate.list_gateway_approvals(session) if row["request_id"] == rid]
        name = "AGI_GROUP" if len(answered) < 2 else ROOM_NEWS.channel
        assert entry["command"] == f'<cronjob_manage> (schedule "{name}")'
        assert rid and rid not in answered
        assert not gate.resolve_gateway_approval_card(session, "once", rid, actor_id="alice")
        assert gate.resolve_gateway_approval_card(session, "once", rid, actor_id="admin") == 1
        assert not gate.resolve_gateway_approval_card(session, "once", rid, actor_id="admin")
        answered.append(rid)
        print("PASS synthetic owner schedule card", name, flush=True)
        return SendResult(success=True, message_id=rid)

    # A plain WeChat reply ticket cannot carry an interim approval. Exercise
    # the unmodified adapter first. An undeliverable card must save nothing.
    from cron import jobs
    prompt, = [q for q, spec in ROOM_SCHEDULES.items() if spec == (ROUTINE_TOOL, "origin")]
    with patch.dict(os.environ, WN_DELIVERY_SCOPE="confirmed"):
        denied = await turn("admin", prompt, room=True, mention=True)
        assert '"declined": true' in denied and '"success": false' in denied, denied
        assert '"notify_failed": true' in denied or "did not answer" in denied, denied
        assert not jobs.load_jobs()
        print("PASS unavailable WeChat approval leaves no scheduled job", flush=True)

    with patch.object(type(adapter), "_send_exec_approval_prompt", fixture_card):
        await exercise_room_routines(turn, runner, phone, service, calls, friend)
    assert len(answered) == 3
    print("PASS three single-use owner approvals and member rejection", flush=True)
    # Hold a real tool call while the pump admits supplemental phone events.
    # The next model request must carry the corrections, original PNG and
    # full document. No extra turn, independent reply or attachment refetch.
    before = len(calls), len(phone.favorite_queries), len(phone.fetches)
    release = phone.progress_favorite_hold = threading.Event()
    work = asyncio.create_task(turn("admin", FAVORITES_QUERY))
    async def wait_for(check, label):
        end = time.monotonic() + 30
        while not check():
            assert time.monotonic() < end, label
            await asyncio.sleep(.05)
    try:
        await wait_for(lambda: len(phone.favorite_queries) > before[1], "no held tool")
        supplements = [phone.message("admin", "WN_LIVE_NOTE 结合刚才的问题"),
                       phone.attachment("admin", "png"), phone.message("admin", "看截图第三行")]
        dialog = adapter._conversations[("admin", "admin")]
        await wait_for(lambda: len(dialog.active.submissions) == 3, "missing native steer")
        supplements.append(phone.attachment("admin", "playbook"))
        await wait_for(lambda: len(dialog.active.submissions) == 4, "missing document steer")
        supplements.append(phone.message("admin", "把这份文档也一起考虑"))
        await wait_for(lambda: len(dialog.active.submissions) == 5, "missing text following document")
        assert not work.done()
        # Hermes can describe a lazy tool before calling it. Count from
        # the held execution, not from the initial tool discovery.
        pre_release = len(calls)
    finally:
        release.set()
        phone.progress_favorite_hold = None
    answer = await work
    assert answer == "WN_LIVE_OK", answer
    recent = calls[before[0]:]
    assert len(calls) == pre_release + 1
    assert [key for key, _ in phone.fetches[before[2]:]] == ["png", "playbook"]
    assert all("WN_LIVE_NOTE" not in str(c[-1]) for c in recent[:-1])
    blocks = recent[-1][-1]
    assert isinstance(blocks, list) and "FAVORITES_RESULT" in recent[-1][3]
    assert "看截图第三行" in str(blocks) and "请描述这张" not in str(blocks)
    text = current_text(blocks)
    assert text.count(phone.media["playbook"].payload.decode()) == 1
    assert phone.media["playbook"].path.name in text and "把这份文档也一起考虑" in text
    assert str(home / "cache" / "documents") not in text
    picture, = [b["image_url"]["url"] for b in blocks if b["type"] == "image_url"]
    assert base64.b64decode(picture.partition(",")[2]) == phone.media["png"].payload
    for item in supplements:
        await wait_for(lambda: rows(state / "events.sqlite",
            "SELECT state,raw IS NULL FROM wn_inbox WHERE seq=?", (item["seq"],)) == [("steered", 1)],
            "incomplete steer")
    assert sum("WN_LIVE_NOTE" in str(r) for r in rows(home / "state.db",
               "SELECT content FROM messages WHERE role='user'")) == 1
    print("PASS live tool-tail steering with two corrections and PNG in current turn", flush=True)
    print("PASS live tool-tail steering with complete Markdown and follow-up text", flush=True)
    # A final model call can return without another tool boundary. The
    # unread admission must regain its original reply ticket exactly once.
    first, next_input = "WN_LAST_REQUEST", "WN_UNREAD_ONCE"
    hold = model_holds[first] = threading.Event()
    model_holds[next_input] = threading.Event()
    model_holds[next_input].set()
    index, posts = len(calls), len(phone.posts)
    original = phone.message("admin", first)
    try:
        await wait_for(lambda: any(first in str(r[-1]) for r in calls[index:]), "missing final request")
        late = phone.message("admin", next_input)
        await wait_for(lambda: bool(adapter._conversations[("admin", "admin")].active.submissions),
                       "late text not offered")
    finally:
        hold.set()
    await wait_for(lambda: len(phone.posts) >= posts + 2, "unread steering input lost")
    assert [r["reply_to_event_id"] for _, r in phone.posts[posts:]] == [original["event_id"], late["event_id"]]
    assert sum(next_input in str(r[-1]) for r in calls[index:]) == 1
    print("PASS unconsumed WeChat steer restored once on its own reply ticket", flush=True)
    await exercise_progress(turn, phone, progress, model_holds)
    await exercise_room_agent(turn, runner, phone, service, calls)
    assert "已撤销" in await turn("admin", "/撤销 alice")
    await turn("alice", "WXCHECK_REVOKED_1", ignored=True)
    await turn("alice", "gif", attachment=True, ignored=True)
    assert phone.puts[-1] == ["admin"]
    assert len(phone.posts) == len({key for key, _ in phone.posts})

    def sessions(path):
        result = {}
        for sid, content in rows(path / "state.db", "SELECT session_id,content FROM messages WHERE role='user'"):
            for marker in MARKER.findall(str(content)):
                assert marker not in result, f"Repeated user message {marker}"
                result[marker] = sid
        return result

    owner_rows, friend_rows = sessions(home), sessions(friend)
    stored = [r[0] for r in rows(home / "state.db", "SELECT content FROM messages WHERE role='user'")]
    for prompt in (ROUTINE_LIST, ROUTINE_REQUEST, *FAVORITES_CASES, *SEND_CASES):
        assert prompt in stored, prompt
    assert not any(hint in str(row) for hint in OLD_HINTS for row in stored)
    assert set(owner_rows) == {"WXCHECK_ADMIN_1", "WXCHECK_ADMIN_2", "WXCHECK_ADMIN_3"}, owner_rows
    assert set(friend_rows) == {"WXCHECK_ALICE_1", "WXCHECK_ALICE_2", "WXCHECK_ROOM_1", "WXCHECK_ROOM_2"}, friend_rows
    assert friend_rows["WXCHECK_ROOM_1"] == friend_rows["WXCHECK_ROOM_2"]
    assert owner_rows["WXCHECK_ADMIN_1"] == owner_rows["WXCHECK_ADMIN_2"] != owner_rows["WXCHECK_ADMIN_3"]
    assert friend_rows["WXCHECK_ALICE_1"] != friend_rows["WXCHECK_ALICE_2"] != friend_rows["WXCHECK_ROOM_1"]
    assert not (home / "state.db").samefile(friend / "state.db")


async def run(home, state, url, key, calls, media, model_holds):
    from test_hermes import Synthetic
    from wechat_native import register
    from wechat_native.phone import Phone, PhoneError, _delivery_signature
    from wechat_native.progress_store import ProgressStore
    from wechat_native.service import Service
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platform_registry import PlatformEntry, platform_registry
    from gateway.run import GatewayRunner
    from gateway.run_runtime import initialize_gateway_runtime
    from gateway.runtime_ownership import process_ownership
    from hermes_cli.plugins import PluginContext, PluginManifest, get_plugin_manager
    from tools.registry import registry

    class TranscriptLink(Phone):
        """Use real binding and transcript logic with synthetic HTTP responses."""
        def __init__(self, handset):
            self._binding = handset.binding.copy()
            self.handset = handset

        def _json(self, method, path, **kwargs):
            if (method, path) == ("GET", "status"):
                return {"binding": self.binding, **self.binding, "hook": "ready", "service": "ready"}
            if (method, path) == ("GET", "capabilities"):
                return {"binding": self.binding, "items": [dict(name="voice", direction="receive", enabled=True)]}
            assert method == "POST" and kwargs.get("body") == {} and 0 < kwargs["timeout"] <= 4
            endpoint = re.fullmatch(r"events/(e[0-9]+)/transcript", path)
            assert endpoint, (method, path)
            event_id = endpoint.group(1)
            event = next(e for e in self.handset.events if e["event_id"] == event_id)
            case = self.handset.incoming[event["data"]["message_id"]]
            assert event["binding"] == self.binding and event["data"]["kind"] == "voice"
            if case == "voice_unavailable":
                state = "unavailable"
            elif case == "voice_pending" and (event_id, "pending") not in self.handset.transcripts:
                state = "pending"
            else:
                assert case in ("voice", "voice_pending")
                state = "ready"
            self.handset.transcripts.append((event_id, state))
            result = dict(binding=self.binding, event_id=event_id, state=state)
            if state == "ready":
                result["text"] = "/new NATIVE_TRANSCRIPT"
            return result

    class Handset(Synthetic):
        def __init__(self):
            super().__init__()
            self.page_lock = threading.Lock()
            self.media = media
            self.incoming = {}
            self.fetches = []
            self.quote_fetches = []
            self.uploads = []
            self.transcripts = []
            self.favorite_queries = []
            self.favorite_adds = []
            self.deliveries = []
            self.delivery_receipts = {}
            self.delivery_lookups = []
            self.capability_checks = set()
            self.progress_attempts = []
            self.reject_progress = False
            self.progress_favorite_hold = None
            self.transcript = TranscriptLink(self).transcript

        def page(self, after, limit=200):
            with self.page_lock:
                return super().page(after, limit)

        def add(self, *args, **kwargs):
            if kwargs.get("conversation", {}).get("id") in getattr(self, "rooms", ()):
                kwargs["room_grant"] = True
                if not kwargs.get("message_id", "").isdigit():
                    kwargs["message_id"] = str(9000000 + len(self.events))
            event = super().add(*args, **kwargs)
            if event["data"]["kind"] == "text" or event["data"]["conversation"]["type"] == "room":
                event["event_id"] = f"{event['seq']:048x}"
            return event

        def contacts(self, q, cursor, limit):
            # The base access fixture fabricates a namesake for every query.
            # Here the personal aliases have no namesakes and the native room
            # has no saved directory entry.
            if q in (SOURCE_ROOM, "我", "文件传输助手"):
                return {"binding": self.binding, "items": []}
            directory = [{"target": {"type": "room", "id": uid}, "nickname": name}
                         for uid, name in GUI_ROOMS.items()]
            directory.extend({"target": {"type": "contact", "id": uid}, "nickname": name,
                              "remark": "工程部", "is_friend": True}
                             for uid, name in ROOM_MEMBERS.items())
            matches = [r for r in directory if q in (r["target"]["id"], r["nickname"], r.get("remark"))]
            if matches:
                assert not cursor
                return {"binding": self.binding, "items": matches}
            return super().contacts(q, cursor, limit)

        def members(self, room, *, q="", cursor="", limit):
            assert (room in GUI_ROOMS or room == SOURCE_ROOM) and not cursor
            items = [{"target": {"type": "contact", "id": uid}, "nickname": name}
                     for uid, name in ROOM_MEMBERS.items() if not q or q in (uid, name)]
            return {"binding": self.binding, "items": items[:limit]}

        def by_key(self, key):
            if key in self.delivery_receipts:
                self.delivery_lookups.append(key)
                return self.delivery_receipts[key]
            return super().by_key(key)

        def require_capability(self, kind, direction, **limits):
            self.capability_checks.add((kind, direction))
            return super().require_capability(kind, direction, **limits)

        submit_delivery = Phone.submit_delivery

        def _check(self, binding):
            assert binding == self.binding

        def submit(self, key, request):
            if key.startswith(PROGRESS_PREFIX):
                self.progress_attempts.append((key, request))
                if self.reject_progress:
                    raise PhoneError(403, "http")
            if "delivery" not in request:
                return super().submit(key, request)
            proof = request["delivery"]
            assert proof["owner_id"] == "admin"
            dest = request["target"]["id"]
            if proof["channel"]=="webui" and dest=="admin":
                assert request["target"]["type"]=="contact" and "confirmation" not in proof
                assert request["content"]["text"].startswith("【好友申请 #")
            elif proof["channel"] in ("webui", "cron"):
                assert dest in GUI_ROOMS or dest in ROOM_MEMBERS or dest == SOURCE_ROOM
                assert request["target"]["type"] == ("contact" if dest in ROOM_MEMBERS else "room")
                assert "origin_event_id" not in proof and re.fullmatch("[0-9a-f]{64}", proof["confirmation"])
            elif proof["channel"] == "owner_room":
                origin = self.events[-1]
                assert proof["origin_event_id"] == origin["event_id"]
                assert origin["data"]["conversation"] == {"type": "room", "id": SOURCE_ROOM}
                assert origin["data"]["sender_id"] == "admin" and origin["data"]["mentions_verified"]
                assert re.fullmatch("[0-9a-f]{64}", proof["confirmation"])
                assert request["target"]["type"] == ("room" if dest.endswith("@chatroom") else "contact")
            else:
                assert request["target"]["type"] == "contact" and dest in ("admin", "filehelper", "wxid_li")
                assert proof["channel"] == "owner_dm"
                assert proof["origin_event_id"] == self.events[-1]["event_id"]
                if dest == "wxid_li":
                    assert re.fullmatch("[0-9a-f]{64}", proof["confirmation"])
                else:
                    assert "confirmation" not in proof
            secret = bytes.fromhex((Path(os.environ["WN_DEVICE"]) / "delivery.key").read_text())
            assert proof["signature"] == _delivery_signature(secret, key, request)
            assert key not in self.delivery_receipts, "A completed POST must not be retried"
            if request["content"].get("text", "").startswith("TG_UPDATE_TG_REJECT_"):
                raise PhoneError(403, "target_denied")
            self.deliveries.append(request)
            receipt = {"action_id": f"signed-{len(self.deliveries)}", "binding": self.binding, "state": "sent"}
            self.delivery_receipts[key] = receipt
            if request["content"].get("text") == RETRY_TEXT:
                raise PhoneError(0, "transport")
            return receipt

        def attachment(self, sender, key, *, replay=False, room=False, mention=False):
            if replay:
                previous = self.events[-1]
                assert self.incoming[previous["data"]["message_id"]] == key
                event = {**previous, "seq": len(self.events) + 1}
                self.events.append(event)
                return event
            # WeChat quotes identify the referenced item by its positive native message ID.
            message_id = str(7000000 + len(self.events))
            self.incoming[message_id] = key
            if key == "thumbnail":
                kind = "image"
            elif key in ("voice", "voice_pending", "voice_unavailable"):
                kind = "voice"
            else:
                kind = self.media[key].kind
            return self.add(message_id=message_id, message_kind=kind, text=None, sender_id=sender,
                            conversation=dict(type="room", id="123@chatroom") if room else dict(type="contact", id=sender),
                            native_mentions=["self"] if mention else [], mentions_self=mention,
                            mentions_verified=mention)

        def fetch_media(self, event, directory):
            assert event["binding"] == self.binding
            key = self.incoming[event["data"]["message_id"]]
            return self._fetch_sample(event["data"]["kind"], key, directory)

        def fetch_quoted_media(self, event, directory):
            current = self.events[event["seq"] - 1]
            assert current == event and current["data"]["quoted_media"] is True
            assert event["binding"] == self.binding
            data = current["data"]
            if data["conversation"]["type"] == "room":
                assert data["mentions_self"] and data["mentions_verified"]
            else:
                assert data["conversation"] == {"type": "contact", "id": data["sender_id"]}
                assert not data["mentions_self"] and not data["mentions_verified"]
            ref = current["data"]["quoted"]
            self.quote_fetches.append(current["event_id"])
            return self._fetch_sample(ref["kind"], self.incoming[ref["message_id"]], directory)

        def _fetch_sample(self, kind, key, directory):
            self.fetches.append((key, directory.parent))
            if key == "thumbnail":
                raise PhoneError(0, "thumbnail_only")
            sample = self.media[key]
            assert kind == sample.kind
            path = directory / ("verified" + sample.path.suffix)
            path.write_bytes(sample.payload)
            path.chmod(0o600)
            return dict(kind=sample.kind, filename=sample.path.name, path=path, mime_type=sample.mime,
                        quality="original", bytes=len(sample.payload), sha256=sample.sha256)

        def upload_media(self, path, kind, filename, *, sha256, upload_id, checkpoint, cancelled):
            assert not cancelled() and not upload_id
            checkpoint("u_" + secrets.token_hex(16))
            payload = path.read_bytes()
            assert hashlib.sha256(payload).hexdigest() == sha256
            media_id = "m_" + secrets.token_hex(16)
            self.uploads.append((media_id, (kind, filename, payload)))
            return dict(type=kind, media_id=media_id, sha256=sha256)

        def hints(self, after):
            time.sleep(0.1)
            if len(self.events) > after:
                yield len(self.events)

        def status(self):
            return {"hook": "ready", "service": "ready"}

        def check_favorite(self, body, key=""):
            from wechat_native.core.phone import signed_favorite

            secret = bytes.fromhex((Path(os.environ["WN_DEVICE"]) / "delivery.key").read_text())
            assert body == signed_favorite(body, self.binding, "admin", secret, key=key, timestamp=body["timestamp"])
            assert body.get("origin_event_id", "") in ("", self.events[-1]["event_id"])

        def friend_requests(self, body):
            from wechat_native.hermes import applications, dispatch
            request = {k: v for k, v in body.items() if k not in ("timestamp", "owner_id", "signature")}
            assert applications._signed(request, self.binding, "admin", dispatch._secret(), body["timestamp"]) == body
            if body["mode"] == "scan" and body["after"] != 0:
                return dict(state="page", after=2)
            if body["mode"] == "scan":
                return dict(state="page", after=4, items=[
                    dict(code=code, row=n, nickname="申请人", message="INJECTION_TEST", scene=14)
                    for n, code in enumerate(("abcdef0123","1111111111"),3)])
            assert self.events[-1]["event_id"] == body["origin_event_id"]
            self.decisions.append((body["mode"], body["code"], body["remark"]))
            return dict(state="remarked" if body["mode"]=="remark" else "accepted")

        def favorites_query(self, body):
            self.check_favorite(body)
            self.favorite_queries.append(dict(body))
            hold = self.progress_favorite_hold
            if hold is not None and not hold.wait(timeout=40):
                raise AssertionError("Fixture timed out waiting to complete a favorites query")
            return {"binding": self.binding, "items": [
                {"id": "321", "kind": "text", "text": "FAVORITES_RESULT", "synced": True},
            ]}

        def favorites_add(self, body, key):
            assert key
            self.check_favorite(body, key)
            self.favorite_adds.append((dict(body), key))
            return {"binding": self.binding, "state": "synced", "id": "322"}

    def register_platform(**kwargs):
        # Mirror PluginContext.register_platform. Registry.register itself returns
        # None even on success. Verify the exact entry and scope before handing
        # the isolated adapter a registration result.
        scope = platform_registry.current_scope_key()
        entry = PlatformEntry(**kwargs)
        platform_registry.register(entry, scope=scope)
        current, loader = platform_registry.snapshot_registration(entry.name, scope=scope)
        assert current is entry and loader is None
        return current

    denied_children = set()
    denied_room_children = set()
    denied_favorite_children = set()

    def register_tool(**kwargs):
        name = kwargs["name"]
        if name in (SEND_TOOL, MCP_SEND_TOOL, MCP_SCHEDULE_TOOL, FAVORITES_TOOL, MCP_FAVORITES_TOOL, "wechat_friend_requests"):
            handler = kwargs["handler"]

            @wraps(handler)
            def with_child_probe(args, **context):
                from agent.delegation_context import delegated_child_context
                from cron.execution_identity import current_cron_execution

                if name == "wechat_friend_requests":
                    with delegated_child_context("test-applications-child"):
                        assert "error" in json.loads(handler(dict(args), **context))
                    return handler(args, **context)
                scheduled = bool(current_cron_execution())
                if name in (FAVORITES_TOOL, MCP_FAVORITES_TOOL):
                    source = ("cron" if scheduled else "gui" if GUI_PLANS else
                              phone.events[-1]["data"]["conversation"]["type"])
                    if (name, source) not in denied_favorite_children:
                        before = len(phone.favorite_queries), len(phone.favorite_adds)
                        with delegated_child_context("fixture-favorites-child"):
                            result = json.loads(handler(dict(args), **context))
                        assert result.get("error") or result.get("state") == "denied", (name, source, result)
                        assert before == (len(phone.favorite_queries), len(phone.favorite_adds))
                        denied_favorite_children.add((name, source))
                    return handler(args, **context)
                action = args.get("action") if name == SEND_TOOL else name.rsplit("__", 1)[-1]
                if not scheduled and args.get("target") in ("current_room", "本群") and action in ("send", "schedule"):
                    from cron import jobs

                    before = jobs.load_jobs(), len(phone.posts), len(phone.deliveries), len(phone.uploads)
                    with delegated_child_context("fixture-room-child"):
                        result = json.loads(handler(dict(args), **context))
                    assert result.get("error") or result.get("state") == "denied", (name, result)
                    assert before == (jobs.load_jobs(), len(phone.posts), len(phone.deliveries), len(phone.uploads))
                    denied_room_children.add((name, action))
                # Probe with the parent's live GUI admission or signed background occurrence.
                # A delegated child must lose its parent's authority even if it can call the
                # registered Python handler directly with fully valid tool arguments.
                if ((name, scheduled) not in denied_children and (scheduled or GUI_PLANS)
                        and (name == MCP_SEND_TOOL or args.get("action") == "send")
                        and os.environ.get("WN_DELIVERY_SCOPE") == "confirmed"):
                    before = len(phone.deliveries), len(phone.uploads)
                    forged = {"target": GUI_ROOM, "text": "CHILD_MUST_NOT_SEND"}
                    if name == SEND_TOOL:
                        forged["action"] = "send"
                    with delegated_child_context("fixture-child"):
                        result = json.loads(handler(forged, **context))
                    assert result.get("error") or result.get("state") == "denied", (name, scheduled, result)
                    assert before == (len(phone.deliveries), len(phone.uploads))
                    denied_children.add((name, scheduled))
                return handler(args, **context)

            kwargs["handler"] = with_child_probe
        registry.register(**kwargs, scope=registry.current_scope_key())

    hooks = []
    register(SimpleNamespace(register_platform=register_platform, register_tool=register_tool,
                             register_hook=lambda *args, **kwargs: hooks.append((args, kwargs))))
    platform = Platform(PLATFORM)
    phone = Handset()
    progress = ProgressStore(state, phone.binding)
    progress.save({**progress.read(), "dm_mode": "off", "group_mode": "off", "typing": False})
    with patch("wechat_native.service.config", return_value=(home, state, phone)):
        service = Service()
        service.access.owner("admin", "default")
        # Mirror the native bootstrap's profile lock and runtime initialization,
        # without starting the interactive API, control socket or cron ticker.
        cfg = GatewayConfig(platforms={platform: PlatformConfig(enabled=True, typing_indicator=False)},
                            multiplex_profiles=True, sessions_dir=home / "sessions")
        cfg._runtime_profile_homes = (("default", home),)
        process_ownership.reserve([home])
        try:
            runner = GatewayRunner(cfg)
            await initialize_gateway_runtime(runner)
            # The test invokes the runner directly, outside the CLI's MCP warm-up.
            from tools.mcp.manager import discover_mcp_tools
            await asyncio.to_thread(discover_mcp_tools, ["fixture"])
            from gateway.control_socket import GatewayControlServer
            runner.session_control_server = GatewayControlServer(home)
            runner.session_control_server.ticket_store = runner.session_ticket_store
            try:
                assert await runner.start() and platform in runner.adapters, "Native adapter did not start"
                manager = get_plugin_manager()
                manager.discover_and_load()
                context = PluginContext(PluginManifest(name=PLATFORM), manager)
                for args, kwargs in hooks:
                    context.register_hook(*args, **kwargs)
                await exercise(runner, phone, service, home, state, url, key, calls, progress, model_holds)
                for kind in ("webapp", "desktop"):
                    await exercise_gui(runner, phone, calls, kind)
                await exercise_news(runner, phone, service, calls)
                await exercise_gui(runner, phone, calls, "webapp", history_sid=session_marker_id(home, ROOM_SEND_NOW))
                assert {(cap, "send") for cap in ("room_mention", "room_mention_batch", "room_mention_cron",
                                                  "owner_dm_direct", "owner_room_direct")} <= phone.capability_checks
                assert {("favorites_owner", direction) for direction in ("read", "send")} <= phone.capability_checks
                assert denied_children == {(name, cron) for name in (SEND_TOOL, MCP_SEND_TOOL)
                                            for cron in (True, False)}, denied_children
                assert denied_room_children == {
                    (SEND_TOOL, "send"), (MCP_SEND_TOOL, "send"),
                    (SEND_TOOL, "schedule"), (MCP_SCHEDULE_TOOL, "schedule"),
                }, denied_room_children
                assert denied_favorite_children == {
                    (name, source) for name in (FAVORITES_TOOL, MCP_FAVORITES_TOOL)
                    for source in ("contact", "room", "gui", "cron")
                }, denied_favorite_children
                print("PASS delegated child identity isolated from GUI and Cron via native and MCP tools", flush=True)
            finally:
                await runner.stop()
        finally:
            process_ownership.close()


def main():
    if not __debug__ or {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise SystemExit("Use a Docker-Hermes container with --network none and Python assertions enabled")
    sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "plugin"), "/opt/hermes"]
    # Preserve gateway exceptions on failure instead of reporting only a lost receipt.
    logging.basicConfig(level=logging.WARNING)
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="native-gateway-", dir="/tmp") as tmp:
        root = Path(tmp)
        home, state, device = root / ".hermes", root / "state", root / "device"
        for directory in (home, state, device):
            directory.mkdir()
        (device / "delivery.key").write_text(secrets.token_hex(32))
        env = {k: os.environ[k] for k in ("PATH", "VIRTUAL_ENV", "LANG", "PYTHONPATH") if k in os.environ}
        # We create GatewayRunner directly. Match run_bootstrap's presence
        # marker, which the native cronjob_manage registration requires.
        env.update(HOME=tmp, HERMES_HOME=str(home), WN_ENABLED="1", WN_OWNER_HOME=str(home), WN_STATE=str(state),
                   WN_DEVICE=str(device), WN_ENDPOINT="https://127.0.0.1:1", WN_LIVE_SCOPE="authorized",
                   HERMES_EXEC_ASK="1", WN_CRON_HOME="owner",
                   TOKENIZERS_PARALLELISM="false",
                   NO_PROXY="127.0.0.1,localhost")
        key = secrets.token_hex(24)
        media = fixtures(home)
        model_holds = {}
        with (chdir(root), patch.dict(os.environ, env, clear=True),
              model_endpoint(key, media, model_holds) as (url, calls),
              patch("wechat_native.activation.configured", return_value=True)):
            configure(home, url, "admin", key)
            asyncio.run(run(home, state, url, key, calls, media, model_holds))
    print("PASS: real gateway, isolated profiles and memory, native credential sharing, /model, /new, revocation, "
          "native JPEG/PNG/GIF bytes, UTF-8 documents, ordered MEDIA actions, "
          "native WeChat transcripts with text replies, quote, H.264, signed owner favorites, "
          "clean chat history, native MCP call, proactive sends, signed native one-shot reminder, "
          "owner group clarification, native and MCP schedules, delayed file delivery to the verified room, "
          "multi-turn owner GUI and private DM direct delivery, files, native mentions and lost-receipt recovery, "
          "Telegram updates with dynamic recipients via native Cron, tools and MCP, delegated child isolation, "
          "native project filing, slow-turn progress and profile boundaries")


if __name__ == "__main__":
    if sys.argv[1:] == ["--stdio-mcp"]:
        serve_mcp()
    else:
        main()
