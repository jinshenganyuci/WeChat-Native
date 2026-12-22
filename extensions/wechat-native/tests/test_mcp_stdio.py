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
_FIXTURE = r"""
# Isolated child process. Use the installed plugin, a real temporary owner grant,
# the actual SDK, dispatcher and journal. Only phone I/O is simulated.
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
from unittest.mock import patch

from wechat_native.hermes import mcp_auth
from wechat_native.hermes.phone import Phone
from wechat_native.hermes.service import Service

home = Path(os.environ['HERMES_HOME'])
device = home / 'device'
state = home / 'state'
for path in (device, state):
    path.mkdir(mode=0o700)
(home / 'config.yaml').write_text(json.dumps({'plugins': {'enabled': ['wechat_native']},
    'platforms': {'wechat_native': {'enabled': True}}}))
(home / 'example.sh').write_text('fixture')
os.environ.update(WN_ENABLED='1', WN_DEVICE=str(device), WN_STATE=str(state),
                  WN_ENDPOINT='https://phone.invalid', WN_DELIVERY_SCOPE='confirmed')
(device / 'binding.json').write_text(json.dumps(dict(ledger_id='test', installation_id='demo',
                                                  account_id='fixture', binding_epoch=3)))
(device / 'delivery.key').write_text(os.urandom(32).hex())
(device / 'delivery.key').chmod(0o600)
subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                '-nodes', '-subj', '/CN=fixture.invalid', '-days', '1', '-out', 'client.pem',
                '-keyout', 'client.key'], cwd=device, check=True, stderr=subprocess.DEVNULL)
shutil.copyfile(device / 'client.pem', device / 'ca.pem')
service = Service()
with (patch.object(service.access, '_sync'), patch.object(service.access, '_replace'),
      patch.object(service.access, '_contact', return_value=('测试', ''))):
    service.access.owner('wxid_test')
view = mcp_auth.snapshot(service)
issued = mcp_auth.snapshot(service, action='issue', binding_token=view['binding_token'])
os.environ['WN_MCP_OWNER_TOKEN'] = issued['token']

def entry(uid, name):
    room = uid.endswith('@chatroom')
    return dict(target=dict(type='room' if room else 'contact', id=uid), nickname=name, is_friend=not room)

def query(rows, q):
    return {'items': [r for r in rows if not q or q in (r['target']['id'], r['nickname'])]}

def submit(self, key, request):
    assert 'WN_MCP_OWNER_TOKEN' not in os.environ
    assert request['delivery']['channel'] == 'webui' and request['delivery']['owner_id'] == 'wxid_test'
    assert len(request['delivery']['signature']) == 64
    # Neither Python prints nor descriptor writes may enter the MCP wire.
    print('internal service message', flush=True)
    os.write(1, b'not a protocol message either\n')
    action = 'a_' + os.urandom(16).hex()
    with (home / 'calls.jsonl').open('a') as stream:
        print(json.dumps([request['target']['id'],request['content']]), file=stream)
    return dict(binding=self.binding, action_id=action, state='sent')

def upload(self, path, kind, filename, *, sha256, checkpoint, **kwargs):
    assert path.read_bytes() == b'fixture'
    upload_id = os.urandom(16).hex()
    checkpoint('u_' + upload_id)
    return dict(type=kind, media_id='m_' + upload_id, sha256=sha256)

def favorite(self, body, key=''):
    from wechat_native.core.phone import signed_favorite
    assert 'origin_event_id' not in body
    assert body == signed_favorite(body, self.binding, 'wxid_test', bytes.fromhex((device / 'delivery.key').read_text()),
                                   key=key, timestamp=body['timestamp'])
    if key:
        assert body['kind'] == 'note' and body['text'] == '摘要'
        return dict(binding=self.binding, state='synced', id='26')
    assert body['limit'] == 3 and body['q'] == '进度'
    return dict(binding=self.binding, items=[dict(id='25', kind='note', text='进度', synced=True)])

Phone.contacts = lambda self, q='', **kw: query([entry('120@chatroom', '星河'), entry('wxid_l', '小李')], q)
Phone.members = lambda self, room, q='', **kw: query([entry('wxid_a', '小王'), entry('wxid_b', '小吴')], q)
Phone.require_capability = lambda *a, **kw: True
Phone.favorites_query = Phone.favorites_add = favorite
Phone.submit = submit
Phone.upload_media = upload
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
            self.home = Path(home)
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

    async def test_entry_point_requires_a_client_capability_even_with_the_old_flag(self):
        async with self.client("-m", _MODULE, enabled=True) as client:
            tools = {item.name: item.input_schema for item in (await client.list_tools()).tools}
            self.assertEqual(set(tools), {"send", "search", "members", "schedule", "favorites",
                                          "wechat_prepare_send", "wechat_prepare_schedule"})
            self.assertEqual(set(tools["send"]["properties"]), {
                "target", "targets", "text", "media", "member", "members", "request_id"})
            self.assertEqual(set(tools["schedule"]["required"]), {"schedule", "prompt"})
            self.assertTrue(all(schema["additionalProperties"] is False for schema in tools.values()))
            for action, args in (("send", {"target": "fixture", "text": "private fixture"}),
                                 ("favorites", {"action": "list"}),
                                 ("search", {}), ("members", {"target": "fixture"}),
                                 ("schedule", {"schedule": "1h", "prompt": "private fixture"}),
                                 ("wechat_prepare_send", {"target": "fixture", "text": "private fixture"})):
                result = await client.call_tool(action, args)
                self.assertTrue(result.is_error)
                self.assertEqual(self.data(result)["state"], "denied")
                self.assertIn("凭据", self.data(result)["message"])
                self.assertNotIn("private fixture", str(result))

    async def test_stdio_owner_direct_send_directory_mentions_files_retries_and_forgery(self):
        async with self.client("-c", _FIXTURE) as client:
            log = self.home / "calls.jsonl"

            async def ok(action, **args):
                result = await client.call_tool(action, args)
                data = self.data(result)
                self.assertFalse(result.is_error, data)
                return data

            for key in ("confirmation", "confirmed", "session", "actor", "action", "owner", "token", "signature"):
                with self.subTest(key=key):
                    result = await client.call_tool("send", {"target": "星河", key: "private fixture"})
                    self.assertTrue(result.is_error)
                    self.assertEqual(self.data(result)["code"], "invalid_argument")
                    self.assertNotIn("private fixture", str(result))
            for kwargs in ({"target": "星河", "media": [42]}, {"target": "星河", "members": [None]},
                           {"target": {"owner": True}}, {"targets": [1]}, {"text": "no target"}):
                self.assertTrue((await client.call_tool("send", kwargs)).is_error)
            self.assertTrue((await client.call_tool("schedule", {"target": "星河", "schedule": "1h"})).is_error)
            self.assertEqual(len((await ok("search"))["items"]), 2)
            self.assertEqual(len((await ok("members", target="星河"))["items"]), 2)
            found = self.data(await client.call_tool("favorites", {"action": "search", "q": "进度", "limit": 3}))
            self.assertEqual(found["items"][0]["text"], "进度")
            added = self.data(await client.call_tool("favorites", {"action": "add_note", "text": "摘要"}))
            self.assertEqual(added, {"state": "synced", "id": "26"})
            for forged in ({"owner_id": "spoof"}, {"origin_event_id": "a" * 48}, {"limit": True}, {"limit": 21}):
                self.assertTrue((await client.call_tool("favorites", {"action": "list", **forged})).is_error)
            bad_file = await client.call_tool('send', {'target': '星河', 'media': [str(self.home / 'gone.sh')]})
            self.assertTrue(bad_file.is_error)
            self.assertEqual(self.data(bad_file)['state'], 'failed')
            self.assertIn('附件', self.data(bad_file)['message'])
            self.assertFalse(log.exists())
            # A real .sh attachment reaches the phone stub as an ordinary file.
            args = dict(target="星河", media=[str(self.home / "example.sh")], request_id="download")
            for _ in range(2):
                self.assertEqual((await ok("send", **args))["state"], "sent")
            for _ in range(2):
                self.assertEqual((await ok("send", target="星河", text="补充说明"))["state"], "sent")
            self.assertEqual((await ok("send", target=["星河", "小李"], text="通知"))["state"], "sent")
            self.assertEqual((await ok("send", targets=["星河"], members=["小王", "小吴"], text="更新"))["state"], "sent")
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual([row[0] for row in calls], ["120@chatroom"] * 4 + ["wxid_l", "120@chatroom"])
            self.assertEqual([row[1]["type"] for row in calls], ["file", "text", "text", "text", "text", "mention"])
            self.assertEqual(calls[-1][1]["member_ids"], ["wxid_a", "wxid_b"])
            self.assertFalse((self.home / "state" / "send-approval.sqlite").exists())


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
        from wechat_native.hermes import favorites, proactive

        cases = {
            "send": dict(target="日报群", text="有更新", media=["/workspace/fixture.txt"]),
            "search": dict(target="日报"),
            "members": dict(target="日报群", member="测试成员"),
            "favorites": dict(action="search", q="日报", limit=2),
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

        with (patch.object(Client, "call_tool", observe), patch.object(proactive, "_tool") as native,
              patch.object(favorites, "_tool") as favorite):
            native.side_effect = lambda args: json.dumps({"state": "fixture", "payload": args})
            favorite.side_effect = native.side_effect
            for action, args in cases.items():
                with self.subTest(action=action):
                    result = self.call(action, args)
                    expected = args if action == "favorites" else dict(args, action=action)
                    self.assertEqual(result, {"state": "fixture", "payload": expected})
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
                    self.assertEqual("action" in schemas[action]["properties"], action == "favorites")
            self.assertEqual(native.call_count, len(cases) - 1)
            favorite.assert_called_once_with(cases["favorites"])

    async def test_wire_accepts_dynamic_jobs_multi_targets_mentions_and_full_payloads(self):
        from wechat_native.hermes import proactive

        cases = [
            ('search', {}), ('members', {'target': '星河'}),
            ('send', dict(target=['星河', '月海'], member=['小王', '小李'], text='文' * 32001,
                          media=[f'/workspace/{i}.txt' for i in range(11)])),
            ('send', dict(targets=['星河', '月海'], members=['小王', '小李'], request_id='更新')),
            ('schedule', dict(schedule='1h', prompt='查看频道，有更新就按内容选人，群里 @ 相关成员')),
            ('schedule', dict(schedule='0 9 * * *', prompt='汇总', targets=['星河', '小吴'])),
        ]
        with patch.object(proactive, '_tool', return_value='{"state":"fixture"}') as native:
            for action, args in cases:
                self.assertEqual(self.call(action, args), {'state': 'fixture'})
                native.assert_called_with(dict(args, action=action))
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
                self.assertEqual(result["code"], "invalid_argument")
                self.assertNotIn("private fixture", str(result))
            self.assertEqual(self.call("members", {"target": "群", "member": 42})["code"], "invalid_argument")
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
