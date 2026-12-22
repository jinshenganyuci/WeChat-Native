"""Real Hermes plugin discovery with an ephemeral identity, no sockets or phone."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from unittest.mock import patch


async def check_mcp_owner(home, device):
    """Use an ephemeral managed pairing. No fake imports or phone in the stdio subprocess."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from wechat_native.hermes import mcp_auth, pairing_manager as manager
    from wechat_native.hermes.service import Service

    root = manager._root(home, create=True)
    folder = "pair-" + "d" * 32
    pair = root / folder
    pair.mkdir(mode=0o700)
    (pair / "state").mkdir(mode=0o700)
    shutil.copytree(device, pair / "device")
    (pair / "device" / "delivery.key").write_text(os.urandom(32).hex())
    for path in (pair / "device").iterdir():
        path.chmod(0o600)
    manager._write(root / "managed.json", dict(folder=folder, generation="c" * 32, cursor=0,
                                               endpoint="https://192.168.42.17:43210", enabled=True))
    service = Service()
    with (patch.object(service.access, "_sync"), patch.object(service.access, "_replace"),
          patch.object(service.access, "_contact", return_value=("测试", ""))):
        service.access.owner("wxid_test")
    original = mcp_auth.snapshot(service)
    grant = mcp_auth.snapshot(service, action='issue', binding_token=original['binding_token'])
    server = StdioServerParameters(command=sys.executable, args=["-B", "-P", "-m", "wechat_native.hermes.mcp_server"],
                                   env={"HERMES_HOME": str(home), "WN_OWNER_HOME": str(home),
                                        "WN_MCP_OWNER_TOKEN": grant['token'], "PYTHONPATH": os.environ["PYTHONPATH"]})
    async with asyncio.timeout(90), stdio_client(server) as (read, write), ClientSession(read, write) as cli:
        await cli.initialize()
        assert {t.name for t in (await cli.list_tools()).tools} == {
            'send', 'search', 'members', 'schedule', 'favorites', 'wechat_prepare_send', 'wechat_prepare_schedule'}
        # A display alias needs a live directory to exclude collisions. Only
        # the canonical built-in ID can be previewed offline in this process.
        preview = await cli.call_tool("wechat_prepare_send", {"target": "filehelper", "text": "fixture message"})
        assert preview.structured_content["state"] == "draft", preview.structured_content
        assert [r["id"] for r in preview.structured_content["targets"]] == ["filehelper"]
        assert "fixture message" not in str(preview) and grant['token'] not in str(preview)
        assert not (service.root / "send-approval.sqlite").exists()
        assert not (service.root / "dispatch.sqlite").exists()
        print("PASS real MCP draft with managed owner and no dispatch")
        args = {"prompt": "检查频道，按更新内容选择收件人", "schedule": "0 9 * * *", "request_id": "example"}
        from cron import jobs
        if hasattr(jobs, '_wn_request_binding'):
            for _ in range(2):
                reply = await cli.call_tool("schedule", args)
                assert reply.structured_content["state"] == "scheduled", reply.structured_content
                assert grant['token'] not in str(reply)
            created = jobs.load_jobs()
            assert len(created) == 1 and created[0].get('_wn_tools'), 'Expected one signed dynamic task'
            assert grant['token'] not in str(created)
            print("PASS real MCP signed dynamic Cron and duplicate retry")
        else:
            # The upstream compatibility image can load only the project overlays.
            # No unsigned task may survive a missing Cron adapter.
            reply = await cli.call_tool("schedule", args)
            assert reply.is_error and reply.structured_content['state'] == 'failed', reply.structured_content
            assert '适配器' in reply.structured_content['message'] and not jobs.load_jobs()
            print("PASS real MCP rejected unadapted Cron without persisting an unsigned task")
        mcp_auth.snapshot(service, action='revoke', binding_token=grant['binding_token'])
        reply = await cli.call_tool("send", {"target": "文件传输助手", "text": "fixture message"})
        assert reply.is_error and reply.structured_content["state"] == "denied", reply.structured_content
        assert "fixture message" not in str(reply) and grant['token'] not in str(reply)
        assert not (service.root / "send-approval.sqlite").exists()
        assert not (service.root / "dispatch.sqlite").exists()
    print("PASS real MCP owner stdio and live revocation")


def check(mode):
    builtin = os.environ.get('WN_TEST_IMAGE_MODE') == 'builtin'
    builtin_root = Path('/opt/hermes/plugins/wechat_native')
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        device = home / 'device'
        state = home / 'state'
        for path in (device, state):
            path.mkdir(mode=0o700)
        external = Path(__file__).resolve().parents[1] / 'plugin/wechat_native'
        if builtin:
            assert not external.exists() and not (home / 'plugins').exists()
            assert builtin_root.is_dir()
        else:
            shutil.copytree(external, home / 'plugins/wechat_native')
        if mode != 'no-config':
            cfg = {'plugins': {'enabled': ['wechat_native'], 'auto_apply': False},
                   'platforms': {'wechat_native': {'enabled': mode != 'platform-off'}}}
            (home / 'config.yaml').write_text(json.dumps(cfg))
        os.environ.update(HERMES_HOME=tmp, WN_OWNER_HOME=tmp, WN_DEVICE=str(device), WN_STATE=str(state),
                          WN_ENDPOINT='https://phone.invalid', WN_ENABLED='0' if mode == 'off' else '1')
        if mode != 'unpaired':
            (device / 'binding.json').write_text(json.dumps(dict(ledger_id='sample', installation_id='test',
                                                              account_id='account', binding_epoch=1)))
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                            '-nodes', '-subj', '/CN=fixture.invalid', '-days', '1', '-out', 'client.pem',
                            '-keyout', 'client.key'], cwd=device, check=True, stderr=subprocess.DEVNULL)
            shutil.copyfile(device / 'client.pem', device / 'ca.pem')
        from hermes_cli.plugins import discover_plugins, iter_hook_callbacks
        from gateway.platform_registry import platform_registry
        from tools.registry import registry

        discover_plugins()
        active = mode == 'on'
        entry = platform_registry.get('wechat_native')
        assert bool(entry) == active, mode
        if builtin and active:
            adapter = sys.modules[entry.adapter_factory.__module__]
            assert Path(adapter.__file__).resolve() == builtin_root / 'hermes/adapter.py', adapter.__file__
        assert bool(registry.get_toolset_for_tool('wechat_favorites')) == active, mode
        assert bool(registry.get_toolset_for_tool('wechat_send')) == active, mode
        for action in ('send', 'search', 'members', 'schedule', 'favorites'):
            assert bool(registry.get_toolset_for_tool('mcp__wechat_native__' + action)) == active, mode
        if active:
            assert callable(entry.adapter_factory.file_new_session)
        for name in ('pre_llm_call', 'on_tool_start', 'post_tool_call',
                     'on_human_input_request', 'on_human_input_resolved'):
            callbacks = [c for c in iter_hook_callbacks(name) if 'wechat_native' in c.__module__]
            assert len(callbacks) == int(active and name != 'pre_llm_call'), (mode, name)
        assert not list(state.iterdir()), 'Discovery must not start the worker'
        print('PASS native plugin discovery', mode)
        if active:
            asyncio.run(check_mcp_owner(home, device))


if __name__ == '__main__':
    if not __debug__ or {name for _, name in socket.if_nameindex()} != {'lo'}:
        raise SystemExit('Run in the isolated test container')
    if len(sys.argv) != 2 or sys.argv[1] not in {'no-config', 'unpaired', 'off', 'platform-off', 'on'}:
        raise SystemExit('Specify a known discovery case')
    check(sys.argv[1])
