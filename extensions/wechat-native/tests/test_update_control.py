"""Persistence and recovery tests for the image-owned plugin updater."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wechat_native.updates import control
from wechat_native.updates import loader


class UpdateControlTests(unittest.TestCase):
    def test_unpaired_stage_is_reversible_and_does_not_deadlock_check(self):
        base = {"version": "0.13.0", "contract": "c" * 64, "payload": "p" * 64, "schema": 1}
        rev = "a" * 40
        candidate = {"version": "0.13.1", "contract": "c" * 64, "payload": "q" * 64, "schema": 1}
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            root = home / "wechat-native-private" / "updates"
            root.mkdir(mode=0o700, parents=True)
            (home / "wechat-native-private").chmod(0o700)
            selection = root / "selection.json"
            selection.write_text(json.dumps({
                "base": base, "active": rev, "previous": control._BASE,
                "pending": True, "reverted": False,
            }))
            selection.chmod(0o600)
            def slot(_root, _base, selected):
                return (base if selected == control._BASE else candidate, {})

            with (patch.object(control, "_base", return_value=base),
                  patch.object(control, "_slot", side_effect=slot),
                  patch.object(control, "_running", return_value=""),
                  patch.object(control, "_restart", return_value=False)):
                view = control.operation(home, "status")
                self.assertEqual(view["state"], "staged")
                self.assertIn("下次启用", view["message"])
                rolled = control.operation(home, "rollback", expected="0.13.1")
                self.assertEqual(rolled["state"], "staged")
                self.assertFalse(rolled["restart_started"])
                state = json.loads((root / "selection.json").read_text())
                self.assertEqual(state["active"], control._BASE)
                self.assertTrue(state["pending"])
                # A stopped gateway must still allow a new install or check.
                self.assertNotEqual(control.operation(home, "status")["state"], "pending")

    def test_process_compatibility_failure_does_not_rewrite_selection(self):
        base = {"version": "0.13.0", "contract": "c" * 64, "payload": "p" * 64, "schema": 1}
        rev = "a" * 40
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            root = home / "wechat-native-private" / "updates"
            root.mkdir(mode=0o700, parents=True)
            (home / "wechat-native-private").chmod(0o700)
            selection = root / "selection.json"
            original = {"base": base, "active": rev, "previous": control._BASE,
                        "pending": False, "reverted": False}
            selection.write_text(json.dumps(original))
            selection.chmod(0o600)
            with (patch.object(loader.control, "_base", return_value=base),
                  patch.object(loader.control, "_slot", return_value=(base, {"hermes/x.py": b"pass"})),
                  patch.object(loader, "preflight", side_effect=control.UpdateError("incompatible")),
                  patch.object(loader, "_fallback") as fallback):
                self.assertEqual(loader.select(home), (control._BASE, {}))
                fallback.assert_not_called()
            self.assertEqual(json.loads(selection.read_text()), original)
