"""Exercise the actual SDK client and server across stdio without connecting to a phone."""
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest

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
