"""Layer boundaries plus compatibility contracts on a real, network-isolated Hermes."""
import ast
from dataclasses import make_dataclass
import importlib
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import wechat_native
from wechat_native.compat import native, platform
from wechat_native.core import phone, reminders


ROOT = Path(wechat_native.__file__).resolve().parent
UPSTREAM = {'gateway', 'hermes_cli', 'hermes_constants', 'agent', 'tools', 'cron', 'persistence'}


class NativeBoundaryTests(unittest.TestCase):
    def test_no_framework_imports_in_core_or_private_upstream_imports_in_adapter(self):
        for folder in ('core', 'hermes'):
            paths = list((ROOT / folder).glob('*.py'))
            self.assertGreater(len(paths), 10)
            for path in paths:
                with self.subTest(path=path.name):
                    for imp in ast.walk(ast.parse(path.read_text())):
                        if isinstance(imp, ast.ImportFrom):
                            if imp.level:
                                if folder == 'core':
                                    self.assertEqual(imp.level, 1)
                                continue
                            names = [imp.module]
                        elif isinstance(imp, ast.Import):
                            names = [item.name for item in imp.names]
                        else:
                            continue
                        self.assertTrue(UPSTREAM.isdisjoint(k.partition('.')[0] for k in names), names)

    def test_core_loads_without_gateway_even_in_a_fresh_interpreter(self):
        subprocess.run([sys.executable, '-I', '-B', '-c', '''
from pathlib import Path
import sys, importlib
root = Path(sys.argv[1])
sys.path.insert(0, str(root.parent))
for name in ('gateway','agent','hermes_cli','tools','hermes_constants','cron','persistence'):
    sys.modules[name] = None
for path in (root / 'core').glob('*.py'):
    if path.stem != '__init__':
        importlib.import_module('wechat_native.core.' + path.stem)
assert not any(m.startswith(('wechat_native.hermes', 'wechat_native.compat')) for m in sys.modules)
''', str(ROOT)], check=True, timeout=60)

    def test_no_download_or_managed_send_without_injected_policy(self):
        client = object.__new__(phone.Phone)
        client._check_media_size = None
        client._current_enrollment = None
        with self.assertRaises(phone.PhoneError):
            client.validate_media_size(123)
        client.enrollment = {'generation': 'old'}
        self.assertFalse(client._active())
        client._current_enrollment = lambda: {'enabled': True, 'generation': 'new'}
        self.assertFalse(client._active())
        client._current_enrollment = lambda: {'enabled': True, 'generation': 'old'}
        self.assertTrue(client._active())
        client._current_enrollment = lambda: {'enabled': False, 'generation': 'old'}
        self.assertFalse(client._active())
        check = Mock()
        client._check_media_size = check
        client.validate_media_size(125)
        check.assert_called_once_with(125)

    def test_multiple_wechat_recipients_alongside_other_channels(self):
        self.assertEqual(reminders.targets('telegram,wechat_native:filehelper,wechat_native:123@chatroom'),
                         ('filehelper', '123@chatroom'))
        self.assertEqual(reminders.targets('wechat_native'), ('owner',))
        self.assertEqual(reminders.targets('feishu,all'), ())
        for value in ('wechat_native:space user', 'wechat_native:wxid_id:thread', 'wechat_native:'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                reminders.targets(value)


@unittest.skipUnless(os.getenv('WECHAT_NATIVE_TEST_HERMES') == '1', 'requires isolated Hermes')
class HostContractTests(unittest.TestCase):
    def test_legacy_imports_share_module_identity(self):
        for path in sorted(ROOT.glob('*.py')):
            if path.stem == '__init__':
                continue
            layer = 'hermes' if (ROOT / 'hermes' / path.name).exists() else 'core'
            with self.subTest(module=path.stem):
                impl = importlib.import_module('wechat_native.' + layer + '.' + path.stem)
                old = importlib.import_module('wechat_native.' + path.stem)
                self.assertIs(old, impl)
        from wechat_native import phone as adapter_phone
        self.assertTrue(issubclass(adapter_phone.Phone, phone.Phone))
        self.assertIs(adapter_phone.PhoneError, phone.PhoneError)

    def test_host_exports_resolve_and_context_is_not_cached(self):
        for name in native._ORIGIN:
            with self.subTest(symbol=name):
                if name == "_wn_request_binding" and not hasattr(importlib.import_module("cron.jobs"), "_wn_dashboard"):
                    # A project-only upstream compatibility check does not install the cron adapter.
                    with self.assertRaises(AttributeError):
                        getattr(native, name)
                else:
                    getattr(native, name)
        one, two = object(), object()
        for value in (one, two):
            with patch('gateway.run._gateway_runner_ref', return_value=value):
                self.assertIs(native._gateway_runner_ref(), value)
        with self.assertRaises(AttributeError):
            getattr(native, 'not_a_native_export')

    def test_private_progress_and_projects_follow_the_layered_implementations(self):
        from wechat_native import adapter, projects, progress, progress_signals, progress_store, service
        from hermes_cli import projects_db
        from persistence.authority.runtime import parse_mutation
        self.assertIs(native.projects_db, projects_db)
        self.assertIs(native.parse_mutation, parse_mutation)
        self.assertIs(adapter.NativeAdapter.file_new_session, projects.file_new_session)
        self.assertIs(adapter.progress_signals, progress_signals)
        self.assertIs(adapter.ProgressTurn, progress.ProgressTurn)
        self.assertIs(service.ProgressStore, progress_store.ProgressStore)

    def test_only_presentation_fields_may_be_absent(self):
        from wechat_native.hermes import adapter
        ctx = Mock()
        with patch.object(adapter.activation, 'configured', return_value=True):
            adapter.register(ctx)
        options = ctx.register_platform.call_args.kwargs
        options.update({key: 'fixture' for key in platform._COSMETIC})
        entry = make_dataclass('Compatible', sorted(platform._REQUIRED))
        selected = platform.platform_options(entry, options)
        self.assertEqual(selected.keys(), platform._REQUIRED)
        self.assertIs(selected['trusted_inbound'], False)
        self.assertIs(selected['allow_update_command'], False)
        self.assertIs(selected['allowlist_suppresses_pairing'], True)
        self.assertEqual(selected['cron_deliver_env_var'], 'WN_CRON_HOME')
        for name in platform._REQUIRED:
            with self.subTest(name=name), self.assertRaises(platform.IncompatibleHermes):
                entry = make_dataclass('Incomplete', sorted(platform._REQUIRED - {name}))
                platform.platform_options(entry, options)

    def test_incompatible_host_does_not_register_tools_or_hooks(self):
        from wechat_native.hermes import adapter
        ctx = Mock()
        entry = make_dataclass('MissingValidator', sorted(platform._REQUIRED - {'validate_target_ref_fn'}))
        with (patch('gateway.platform_registry.PlatformEntry', entry),
              patch.object(adapter.activation, 'configured', return_value=True),
              self.assertRaises(platform.IncompatibleHermes)):
            adapter.register(ctx)
        self.assertEqual(ctx.mock_calls, [])

    def test_rejected_registration_does_not_expose_wechat_tools(self):
        from wechat_native.hermes import adapter
        ctx = Mock()
        ctx.register_platform.return_value = None
        with (patch.object(adapter.activation, 'configured', return_value=True),
              self.assertRaises(platform.IncompatibleHermes)):
            adapter.register(ctx)
        ctx.register_tool.assert_not_called()
        ctx.register_hook.assert_not_called()
