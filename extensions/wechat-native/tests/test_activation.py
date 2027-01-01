"""Exercise discovery without credentials, services or a process-wide configuration."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import wechat_native
from wechat_native import activation


class ActivationTests(unittest.TestCase):
    def test_disabled_plugin_stays_inert_even_with_leftover_settings(self):
        for switch in (None, '0', 'yes', 'True'):
            settings = dict(WN_ENDPOINT='https://phone.invalid', WN_CRON_HOME='owner', WN_STATE='/unused')
            if switch is not None:
                settings['WN_ENABLED'] = switch
            with patch.dict(os.environ, settings, clear=True), patch.object(activation, 'pairing') as pairing:
                ctx = Mock()
                wechat_native.register(ctx)
                self.assertFalse(activation.configured())
                pairing.assert_not_called()
                self.assertEqual(ctx.mock_calls, [])

    def test_missing_or_disabled_native_switches_skip_pairing(self):
        platform = {"wechat_native": {"enabled": True}}
        plugins = {"enabled": ["wechat_native"]}
        for settings in ({}, {"plugins": plugins}, {"platforms": platform},
                         {"platforms": platform, "plugins": {"enabled": "wechat_native"}},
                         {"platforms": platform, "plugins": {**plugins, "disabled": {}}},
                         {"platforms": {"wechat_native": {"enabled": False}}, "plugins": plugins},
                         {"platforms": platform, "plugins": {**plugins, "disabled": ["wechat_native"]}}):
            with (patch.dict(os.environ, WN_ENABLED="1"),
                  patch('hermes_cli.config.read_user_config_raw', return_value=settings),
                  patch.object(activation, 'pairing') as pairing):
                ctx = Mock()
                wechat_native.register(ctx)
                pairing.assert_not_called()
                self.assertEqual(ctx.mock_calls, [])

    def test_enabled_but_unpaired_is_inert(self):
        with patch.object(activation, 'enabled', return_value=True), \
                patch.object(activation, 'pairing', side_effect=FileNotFoundError()):
            ctx = Mock()
            wechat_native.register(ctx)
            self.assertEqual(ctx.mock_calls, [])

    def test_invalid_credentials_do_not_trigger_network_or_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            device = root / 'device'
            state = root / 'state'
            for path in (device, state):
                path.mkdir(mode=0o700)
            with (patch.dict(os.environ, WN_ENABLED='1', WN_OWNER_HOME=folder, HERMES_HOME=folder,
                             WN_DEVICE=str(device), WN_STATE=str(state), WN_ENDPOINT='https://phone.invalid'),
                  patch.object(activation, 'enabled', return_value=True),
                  patch('http.client.HTTPSConnection') as client):
                self.assertFalse(activation.configured())
                (device / 'binding.json').write_text('{}')
                for name in ('ca.pem', 'client.pem', 'client.key'):
                    (device / name).write_text('invalid')
                    (device / name).chmod(0o600)
                self.assertFalse(activation.configured())
                self.assertEqual(list(state.iterdir()), [])
                client.assert_not_called()

    def test_only_configured_registers(self):
        ctx = Mock()
        cfg = {"plugins": {"enabled": ["wechat_native"]}, "platforms": {"wechat_native": {"enabled": True}}}
        with (patch.dict(os.environ, WN_ENABLED='1'), patch.object(activation, 'pairing'),
              patch('hermes_cli.config.read_user_config_raw', return_value=cfg)):
            wechat_native.register(ctx)
        ctx.register_platform.assert_called_once()
        self.assertEqual(ctx.register_platform.call_args.kwargs['name'], 'wechat_native')
        tools = {call.kwargs['name']: call.kwargs['toolset'] for call in ctx.register_tool.call_args_list}
        self.assertEqual(set(tools), {'wechat_friend_requests', 'wechat_favorites', 'wechat_send', 'mcp__wechat_native__send',
                                     'mcp__wechat_native__search', 'mcp__wechat_native__members',
                                     'mcp__wechat_native__schedule', 'mcp__wechat_native__favorites'})
        self.assertEqual(set(tools.values()), {'wechat_send', 'wechat_friend_requests'})
        self.assertEqual({call.args[0] for call in ctx.register_hook.call_args_list},
                         {'on_tool_start', 'post_tool_call',
                          'on_human_input_request', 'on_human_input_resolved'})
