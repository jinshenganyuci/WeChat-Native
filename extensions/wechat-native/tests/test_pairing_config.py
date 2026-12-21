"""One-click pairing's native config edits and non-forcing Gateway reload."""
from pathlib import Path
import os
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from wechat_native import pairing_config as pairing


class VersionConflict(RuntimeError):
    pass


class BackendUnavailable(SystemExit):
    pass


def module(name, **attrs):
    result = ModuleType(name)
    result.__dict__.update(attrs)
    return result


class PairingSettingsTests(unittest.TestCase):
    def setUp(self):
        self.home = Path("/sample/hermes")
        self.store = Mock()
        self.store.cas_version.return_value = ("fixture-revision",)
        self.for_home = Mock(return_value=self.store)
        self.reload = Mock()
        self.active = Mock(return_value=self.home)
        self.stack = patch.dict(sys.modules, {
            "hermes_cli.config_backend": module(
                "hermes_cli.config_backend", ConfigBackendUnavailable=BackendUnavailable,
                ConfigVersionConflictError=VersionConflict),
            "hermes_cli.config_store": module(
                "hermes_cli.config_store", ConfigStore=Mock(for_home=self.for_home),
                ConfigLayer=module("Layer", RAW="raw"), OnReadError=module("OnError", RAISE="raise")),
            "hermes_cli.plugins_activation": module(
                "hermes_cli.plugins_activation", reload_running_gateway=self.reload),
            "hermes_constants": module("hermes_constants", get_default_hermes_root=lambda: self.home,
                                       get_hermes_home=self.active),
        })
        self.stack.start()
        self.addCleanup(self.stack.stop)

    def test_enable_patches_only_owned_paths_together(self):
        conf = {"plugins": {"enabled": ["sample"], "disabled": ["other"], "unrelated": True},
                "platforms": {"sample": {"enabled": True}, "wechat_native": {"enabled": False, "extra": {}}},
                "gateway": {"multiplex_profiles": False, "other": {}}, "model": {"default": "sample"}}
        self.store.read.return_value = conf
        pairing.apply(self.home, True)
        self.store.read.assert_called_once_with("raw", on_error="raise", backup=False)
        self.store.patch_keys.assert_called_once_with(
            set_keys={"plugins.enabled": ["sample", "wechat_native"],
                      "platforms.wechat_native.enabled": True},
            expected_version=("fixture-revision",))
        self.assertEqual(conf["plugins"]["enabled"], ["sample"])
        self.assertEqual(conf["gateway"], {"multiplex_profiles": False, "other": {}})

    def test_disable_preserves_multiplexer_and_other_plugins(self):
        self.store.read.return_value = {"plugins": {"enabled": ["sample", "wechat_native", "another"]},
                                        "platforms": {"wechat_native": {"enabled": True}},
                                        "gateway": {"multiplex_profiles": True}}
        pairing.apply(self.home, False)
        self.store.patch_keys.assert_called_once_with(
            set_keys={"plugins.enabled": ["sample", "another"], "platforms.wechat_native.enabled": False},
            expected_version=("fixture-revision",))

    def test_already_disconnected_does_not_create_settings(self):
        self.store.read.return_value = {"plugins": {"enabled": ["sample"]}}
        pairing.apply(self.home, False)
        self.store.patch_keys.assert_not_called()

    def test_explicit_disable_and_invalid_container_are_never_replaced(self):
        for raw in ({"plugins": {"disabled": ["wechat_native"]}}, {"platforms": "corrupt"},
                    {"plugins": {"enabled": "sample"}}, {"platforms": {"wechat_native": False}}):
            with self.subTest(raw=raw):
                self.store.read.return_value = raw
                with self.assertRaises(pairing.PairingConfigError):
                    pairing.apply(self.home, True)
        self.store.patch_keys.assert_not_called()

    def test_config_errors_never_return_backend_values(self):
        self.store.read.return_value = {}
        for exc in (VersionConflict("private text"), BackendUnavailable("private text"), OSError("private text")):
            self.store.patch_keys.side_effect = exc
            with self.subTest(error=type(exc)), self.assertRaises(pairing.PairingConfigError) as caught:
                pairing.apply(self.home, True)
            self.assertNotIn("private text", str(caught.exception))
        self.for_home.side_effect = BackendUnavailable("private bootstrap detail")
        with self.assertRaises(pairing.PairingConfigError) as caught:
            pairing.apply(self.home, True)
        self.assertNotIn("private bootstrap detail", str(caught.exception))

    def test_non_default_cannot_edit_or_reload(self):
        self.active.return_value = self.home / "profiles/guest"
        with self.assertRaises(pairing.PairingConfigError):
            pairing.apply(self.home, True)
        self.assertFalse(pairing.reload_gateway())
        self.store.read.assert_not_called()
        self.reload.assert_not_called()

    def test_uses_native_reload_and_never_promises_a_pending_adapter(self):
        for reply in (None, {"reloaded": False}, {"reloaded": True, "adapters_rewired": None},
                      {"reloaded": True, "adapters_rewired": 1, "platforms_pending": True}):
            self.reload.reset_mock(return_value=True)
            self.reload.return_value = reply
            self.assertFalse(pairing.reload_gateway())
            self.reload.assert_called_once_with()
        self.reload.return_value = {"reloaded": True, "adapters_rewired": 0, "platforms_pending": False}
        self.assertTrue(pairing.reload_gateway())


@unittest.skipUnless(os.environ.get("WECHAT_NATIVE_TEST_HERMES") == "1", "requires the offline Hermes image")
class NativeConfigStoreTests(unittest.TestCase):
    def test_round_trip_in_preserved_yaml(self):
        from hermes_cli.config_store import ConfigLayer, ConfigStore, OnReadError

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HERMES_HOME": tmp}):
            # Fixed fixture data only. Do not open the test process's original profile.
            home = Path(tmp)
            path = home / "config.yaml"
            path.write_text("# sample deployment\nplugins:\n  enabled: [other]\n  disabled: [unrelated]\n"
                            "model:\n  default: sample-model\nplatforms:\n  sample:\n    enabled: true\n",
                            encoding="utf-8")
            store = ConfigStore.for_home(home)
            read = lambda: store.read(ConfigLayer.RAW, on_error=OnReadError.RAISE, backup=False)
            baseline = read()
            pairing.apply(home, True)
            enabled = read()
            self.assertEqual(enabled["plugins"], {"enabled": ["other", "wechat_native"], "disabled": ["unrelated"]})
            self.assertIs(enabled["platforms"]["wechat_native"]["enabled"], True)
            self.assertNotIn("gateway", enabled)

            pairing.apply(home, False)
            disabled = read()
            self.assertEqual(disabled["plugins"], baseline["plugins"])
            self.assertIs(disabled["platforms"]["wechat_native"]["enabled"], False)
            self.assertNotIn("gateway", disabled)
            self.assertEqual(disabled["platforms"]["sample"], baseline["platforms"]["sample"])
            self.assertEqual(disabled["model"], baseline["model"])
            self.assertIn("# sample deployment", path.read_text(encoding="utf-8"))
            self.assertFalse((home / ".env").exists())
