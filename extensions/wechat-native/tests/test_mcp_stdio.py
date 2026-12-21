"""Exercise the actual SDK over stdio and Hermes memory transports without a phone."""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import wechat_native


_MODULE = "wechat_native.hermes.mcp_server"
_SEND = "wechat_prepare_send"
_SCHEDULE = "wechat_prepare_schedule"
_FIXTURE = r"""
import os
import runpy
import sys
from types import ModuleType

fake = ModuleType('wechat_native.hermes.proactive')
responses = iter((
    dict(action='send', target='日报群', text='在', media=['/workspace/test.txt'], member='测试成员'),
    dict(action='send', target='文件传输助手'),
    dict(action='schedule', target='日报群', schedule='0 9 * * *', prompt='整理报告'),
))

def prepare_draft(args):
    # Both Python and file-descriptor writes are excluded from the MCP stream.
    print('not an MCP message', flush=True)
    os.write(1, b'not a protocol message either\n')
    assert args == next(responses)
    return dict(state='draft', draft_id='d' * 24, message='待 Hermes 确认。')

fake.prepare_draft = prepare_draft
sys.modules[fake.__name__] = fake
runpy.run_module('wechat_native.hermes.mcp_server', run_name='__main__')
"""


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1", "requires isolated Hermes with the MCP SDK")
class MCPStdioTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def client(self, *args, enabled=False):
        from anyio import fail_after
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self.assertEqual({name for _, name in socket.if_nameindex()}, {"lo"})
        with tempfile.TemporaryDirectory(prefix="wn-mcp-fixture-") as home, fail_after(90):
            # Hermes may adjust its own PYTHONPATH after plugin discovery.
            plugin = Path(wechat_native.__file__).resolve().parents[1]
            params = StdioServerParameters(command=sys.executable, args=["-B", "-P", *args], env={
                "PYTHONPATH": os.pathsep.join([str(plugin), "/opt/hermes"]), "HERMES_HOME": home, "WN_OWNER_HOME": home,
                "WN_MCP_ENABLED": "1" if enabled else "0",
            })
            messages = []

            async def message_handler(message):
                messages.append(message)

            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer, message_handler=message_handler) as session:
                    init = await session.initialize()
                    self.assertEqual(init.server_info.name, "wechat-native")
                    yield session
            self.assertFalse([item for item in messages if isinstance(item, Exception)])

    def data(self, result):
        payload = json.loads(result.content[0].text)
        self.assertEqual(result.structured_content, payload)
        return payload

    async def test_project_entry_point_lists_only_drafts_and_denies_unconfigured_call(self):
        async with self.client("-m", _MODULE) as client:
            tools = {item.name: item.input_schema for item in (await client.list_tools()).tools}
            self.assertEqual(set(tools), {_SEND, _SCHEDULE})
            self.assertEqual(set(tools[_SEND]["properties"]), {"target", "text", "media", "member"})
            self.assertEqual(set(tools[_SCHEDULE]["properties"]), {"target", "schedule", "prompt", "name"})
            self.assertTrue(all(schema["additionalProperties"] is False for schema in tools.values()))

            result = await client.call_tool(_SEND, {"target": "fixture", "text": "private fixture"})
            self.assertFalse(result.is_error)
            self.assertEqual(self.data(result)["state"], "denied")
            self.assertIn("尚未为主智能体启用", self.data(result)["message"])
            self.assertNotIn("private fixture", str(result))

    async def test_stdio_rejects_forged_authority_and_passes_only_expected_values(self):
        async with self.client("-c", _FIXTURE, enabled=True) as client:
            for name in ("send", "search", "members", "schedule", "mcp__wechat_native__send"):
                result = await client.call_tool(name, {"target": "日报群", "text": "private fixture"})
                self.assertTrue(result.is_error)
                self.assertEqual(self.data(result)["state"], "denied")
                self.assertNotIn("private fixture", str(result))
            for key in ("confirmation", "confirmed", "session", "actor", "action"):
                with self.subTest(key=key):
                    result = await client.call_tool(_SEND, {"target": "日报群", key: "validation fixture"})
                    self.assertTrue(result.is_error)
                    self.assertEqual(self.data(result)["state"], "denied")
                    self.assertNotIn("validation fixture", str(result))
            result = await client.call_tool(_SEND, {"target": "日报群", "media": [42]})
            self.assertTrue(result.is_error)
            result = await client.call_tool(_SCHEDULE, {"target": "日报群", "schedule": "0 9 * * *"})
            self.assertTrue(result.is_error)

            for tool, args in (
                (_SEND, dict(target="日报群", text="在", media=["/workspace/test.txt"], member="测试成员")),
                (_SEND, dict(target="文件传输助手", media=None, member=None)),
                (_SCHEDULE, dict(target="日报群", schedule="0 9 * * *", prompt="整理报告")),
            ):
                with self.subTest(tool=tool, args=args):
                    result = await client.call_tool(tool, args)
                    self.assertFalse(result.is_error)
                    self.assertEqual(self.data(result), {"state": "draft", "draft_id": "d" * 24, "message": "待 Hermes 确认。"})


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1", "requires isolated Hermes with the MCP SDK")
class MCPHermesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from wechat_native.hermes import mcp_bridge

        self.assertEqual({name for _, name in socket.if_nameindex()}, {"lo"})
        self.tools = {}

        def register_tool(**entry):
            self.tools[entry["name"]] = entry

        mcp_bridge.register(SimpleNamespace(register_tool=register_tool))

    def call(self, action, args, **kwargs):
        handler = self.tools["mcp__wechat_native__" + action]["handler"]
        return json.loads(handler(args, **kwargs))

    async def test_hermes_schema_and_roundtrip_use_real_mcp_discovery_and_tools_call(self):
        from mcp import Client
        from wechat_native.hermes import proactive

        cases = {
            "send": dict(target="日报群", text="有更新", media=["/workspace/fixture.txt"]),
            "search": dict(target="日报"),
            "members": dict(target="日报群", member="测试成员"),
            "schedule": dict(target="测试好友", schedule="0 9 * * *", prompt="检查更新", name="日报"),
        }
        self.assertEqual(set(self.tools), {"mcp__wechat_native__" + name for name in cases})
        calls = []
        original = Client.call_tool

        async def observe(client, name, arguments):
            schemas = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
            result = await original(client, name, arguments)
            calls.append((schemas, name, result.is_error))
            return result

        with patch.object(Client, "call_tool", observe), patch.object(proactive, "_tool") as native:
            native.side_effect = lambda args: json.dumps({"state": "fixture", "payload": args})
            for action, args in cases.items():
                with self.subTest(action=action):
                    result = self.call(action, args)
                    self.assertEqual(result, {"state": "fixture", "payload": dict(args, action=action)})
                    schemas, called, error = calls.pop()
                    self.assertEqual(called, action)
                    self.assertFalse(error)
                    self.assertEqual(set(schemas), set(cases))
                    entry = self.tools["mcp__wechat_native__" + action]
                    self.assertEqual(entry["toolset"], "wechat_send")
                    # Scheduler grants the shared wechat_send toolset only to signed jobs.
                    self.assertEqual(set(entry["default_platforms"]), {"desktop"})
                    self.assertEqual(schemas[action], entry["schema"]["parameters"])
                    self.assertFalse(schemas[action]["additionalProperties"])
                    self.assertNotIn("action", schemas[action]["properties"])
            self.assertEqual(native.call_count, len(cases))

    async def test_concurrent_gui_and_cron_calls_keep_live_context_separate(self):
        from wechat_native.hermes import proactive

        turn = ContextVar("fixture_turn", default="none")
        rendezvous = Barrier(2, timeout=20)

        def native(args):
            rendezvous.wait()
            return json.dumps({"source": turn.get(), "target": args["target"]})

        async def send(source):
            token = turn.set(source)
            try:
                return await asyncio.to_thread(self.call, "send", {"target": source, "text": "fixture"})
            finally:
                turn.reset(token)

        with patch.object(proactive, "_tool", native):
            results = await asyncio.gather(send("gui"), send("cron"))
        self.assertEqual(results, [{"source": source, "target": source} for source in ("gui", "cron")])

    async def test_untrusted_arguments_never_supply_authority_or_change_action(self):
        from wechat_native.hermes import proactive

        args = {"target": "日报群", "text": "private fixture"}
        with patch.object(proactive, "_tool") as native:
            for key in ("actor", "action", "confirmation", "session", "job_id", "owner", "signature"):
                result = self.call("send", {**args, key: "spoof"})
                self.assertEqual(result["state"], "denied")
                self.assertNotIn("private fixture", str(result))
            self.assertEqual(self.call("members", {"target": "群", "member": None})["state"], "denied")
            native.assert_not_called()
        # A caller without a current GUI admission or signed job cannot gain
        # authority via the handler's out-of-band Hermes kwargs either.
        result = self.call("send", args, actor="owner", session="gui", confirmed=True, job_id="spoof")
        self.assertIn("error", result)
        self.assertNotIn("private fixture", str(result))

    async def test_uncertain_result_is_never_retried_or_echoed(self):
        from wechat_native.hermes import proactive

        with patch.object(proactive, "_tool", return_value="invalid JSON: private fixture") as native:
            result = self.call("send", {"target": "日报群", "text": "private fixture"})
            self.assertEqual(result["state"], "unknown")
            self.assertNotIn("private fixture", str(result))
            native.assert_called_once()
