"""Exercise the authenticated dashboard's pairing contract without a phone."""
from contextlib import closing
import ipaddress
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
import httpx

from nas_modes import nas_file_modes
from test_access import BINDING, Phone, Profiles
from wechat_native.dashboard import plugin_api
from _wn_dashboard import pairing_manager
from _wn_dashboard.access import Access
from _wn_dashboard.pump import Pump


ADDRESS = str(ipaddress.IPv4Address(0x0A020304))
ENDPOINT = f"https://{ADDRESS}:38445"
NEXT_ADDRESS = str(ipaddress.IPv4Address(0x0A020305))
NEXT_ENDPOINT = f"https://{NEXT_ADDRESS}:38445"
# Syntactically valid, deliberately synthetic. The mock never opens a socket.
CODE = "WN1.38445." + ("A" * 43) + "." + ("Q" * 42) + "A"
PRIVATE = {"ca.pem": "dummy CA", "client.pem": "dummy certificate", "client.key": "dummy private value"}


class PairingAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "wechat-native-private"
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "HERMES_HOME": str(self.home), "WN_OWNER_HOME": str(self.home),
            "WN_DEVICE": str(self.root / "device"), "WN_STATE": str(self.root / "state"),
        }))
        self.enterContext(patch.object(pairing_manager, "owner_home", return_value=self.home))
        os.environ.pop("WN_ENDPOINT", None)
        os.environ.pop("WN_ENABLED", None)
        self.phone = Phone()
        self.phone.status = Mock(return_value={**BINDING, "binding": dict(BINDING), "hook": "ready", "service": "ready"})
        self.profiles = Profiles()
        self.active = False
        self.enroll_binding = dict(BINDING)
        self.enroll_files = PRIVATE.copy()
        self.enroll_cursor = 15
        self.apply = self.enterContext(patch.object(pairing_manager.config, "apply", side_effect=self._change_config))
        self.reload = self.enterContext(patch.object(pairing_manager.config, "reload_gateway", return_value=True))
        self.enroll = self.enterContext(patch.object(pairing_manager.client, "enroll", side_effect=self._enroll))
        self.pause = self.enterContext(patch.object(pairing_manager.client, "pause"))
        self.resume = self.enterContext(patch.object(pairing_manager.client, "resume", return_value=44))
        self.revoke = self.enterContext(patch.object(pairing_manager.client, "revoke"))
        self.enterContext(patch.object(pairing_manager.client, "renew", return_value=False))
        self.enterContext(patch("_wn_dashboard.phone.Phone", return_value=self.phone))
        self.enterContext(patch.object(plugin_api, "enabled", side_effect=lambda: self.active))
        app = FastAPI()
        app.include_router(plugin_api.router, prefix="/api/plugins/wechat_native")
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    def _change_config(self, home, enabled):
        self.assertEqual(home, self.home)
        self.active = enabled
        (self.home / "config.yaml").write_text(json.dumps({
            "plugins": {"enabled": ["wechat_native"] if enabled else []},
            "platforms": {"wechat_native": {"enabled": enabled}},
            "gateway": {"multiplex_profiles": True},
        }))

    def _enroll(self, address, one_time_code, stage):
        self.assertIn(address, (ADDRESS, NEXT_ADDRESS))
        self.assertEqual(one_time_code, CODE)
        stage = Path(stage)
        self.assertTrue(stage.is_relative_to(self.home))
        for name, data in {**self.enroll_files, "binding.json": json.dumps(self.enroll_binding)}.items():
            path = stage / name
            path.write_text(data)
            path.chmod(0o600)
        return f"https://{address}:38445", dict(self.enroll_binding), self.enroll_cursor

    def _url(self, path, query="profile=default"):
        return f"/api/plugins/wechat_native/{path}?{query}"

    async def _get(self, path="pairing", query="profile=default"):
        return await self.client.get(self._url(path, query))

    async def _post(self, action, data, query="profile=default"):
        return await self.client.post(self._url(f"pairing/{action}", query), json=data)

    def _summary(self, response, *, paired, enabled, managed=None, endpoint=ENDPOINT, binding=BINDING):
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        body = response.json()
        self.assertEqual(body["paired"], paired)
        self.assertEqual(body["enabled"], enabled)
        if managed is not None:
            self.assertEqual(body["managed"], managed)
        self.assertIsInstance(body["restart_required"], bool)
        self.assertEqual(body["endpoint"], endpoint if paired else "")
        self.assertEqual(body["account_id"], binding["account_id"] if paired else "")
        self.assertNotIn("token", body)
        self.assertNotIn("binding", body)
        self.assertNotIn(CODE, response.text)
        for value in PRIVATE.values():
            self.assertNotIn(value, response.text)

    async def _connect(self):
        response = await self._post("connect", {"address": ADDRESS, "token": CODE})
        self._summary(response, paired=True, enabled=True, managed=True)
        self.device, = self.root.glob("pair-*/device")
        self.state = self.device.with_name("state")

    async def _replace(self):
        self.enroll_files["client.key"] = "new dummy private value"
        return await self._post("connect", {"address": NEXT_ADDRESS, "token": CODE})

    def _grants(self):
        with closing(sqlite3.connect(self.state / "grants.sqlite")) as db:
            return db.execute("SELECT wxid,profile FROM wx_grant ORDER BY owner DESC").fetchall()

    def _binding_and_unknown(self):
        ledger = Access(self.state / "grants.sqlite", self.phone, self.profiles)
        ledger.owner("admin")
        ledger.bind("friend", "alice")
        pump = Pump(self.state / "events.sqlite", self.phone, lambda event: None, lambda event, grant: None)
        try:
            with pump.db:
                pump.db.execute("UPDATE wn_cursor SET pos=90 WHERE scope=?", (pump.scope,))
                pump.db.execute("INSERT INTO wn_inbox VALUES(?,20,'synthetic','message',NULL,NULL,42,'queued')",
                                (pump.scope,))
                pump.db.execute("INSERT INTO wn_outbox(scope,seq,part,idem,state,action) "
                                "VALUES(?,20,0,'synthetic_key','unknown','synthetic_action')", (pump.scope,))
        finally:
            pump.close()

    async def test_first_use_available_while_business_is_off(self):
        self._summary(await self._get(), paired=False, enabled=False)
        self.assertEqual((await self._get("state")).status_code, 404)
        self.enroll.assert_not_called()
        self.apply.assert_not_called()
        await self._connect()
        self._summary(await self._get(), paired=True, enabled=True, managed=True)
        self.enroll.assert_called_once()
        self.assertTrue(self.active)
        self.reload.assert_called()
        for name, contents in PRIVATE.items():
            path = self.device / name
            self.assertEqual(path.read_text(), contents)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((self.device / "binding.json").read_text()), BINDING)
        for path in self.home.rglob("*"):
            if path.is_file() and path.stat().st_size < (512 * 1024):
                self.assertNotIn(CODE.encode(), path.read_bytes(), str(path.relative_to(self.home)))

    async def test_nas_private_lock_state_and_gateway_marker_survive_switch(self):
        # The isolated suite can run as PID 1. Model a supervised Gateway.
        with nas_file_modes(), patch.object(pairing_manager, "_process_start", return_value="12345"):
            await self._connect()
            rec = pairing_manager.current()
            pairing_manager.online(rec)
            for path in (self.root / "manager.lock", self.root / "managed.json", pairing_manager._marker(rec)):
                self.assertEqual(path.stat().st_mode & 0o7777, 0o600)
            self.assertFalse((await self._get()).json()["restart_required"])
            for enabled in (False, True):
                self._summary(await self._post("switch", {"enabled": enabled}), paired=True, enabled=enabled)
                self.assertEqual(pairing_manager.current()["enabled"], enabled)

    async def test_previous_failed_attempt_left_empty_owner_executable_lock(self):
        self.root.mkdir(mode=0o700)
        lock = self.root / "manager.lock"
        lock.touch()
        lock.chmod(0o700)
        inode = lock.stat().st_ino
        await self._connect()
        self.assertEqual(lock.stat().st_ino, inode)
        self.assertEqual(lock.stat().st_mode & 0o7777, 0o600)

    async def test_unsafe_locks_are_never_repaired_or_used(self):
        self.root.mkdir(mode=0o700)
        lock = self.root / "manager.lock"
        target = self.home / "other"
        target.touch()
        target.chmod(0o700)
        for case in (0o640, 0o777, 0o4700, "nonempty", "symlink", "hardlink"):
            with self.subTest(case=case):
                if case == "symlink":
                    lock.symlink_to(target)
                elif case == "hardlink":
                    os.link(target, lock)
                else:
                    lock.write_bytes(b"occupied" if case == "nonempty" else b"")
                    lock.chmod(0o700 if case == "nonempty" else case)
                before = lock.lstat().st_mode
                response = await self._post("connect", {"address": ADDRESS, "token": CODE})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()["detail"], "unsafe_storage")
                self.assertEqual(lock.lstat().st_mode, before)
                self.assertEqual(target.stat().st_mode & 0o7777, 0o700)
                lock.unlink()
        self.enroll.assert_not_called()

    async def test_status_does_not_repair_changed_credentials(self):
        await self._connect()
        key = self.device / "client.key"
        key.chmod(0o700)
        self.assertEqual((await self._get()).json()["detail"], "unsafe_storage")
        self.assertEqual(key.stat().st_mode & 0o7777, 0o700)

    async def test_only_an_unambiguous_default_profile_can_pair(self):
        for profile in ("friend", "default&profile=friend", "default&profile=default"):
            query = "profile=" + profile
            with self.subTest(profile=profile):
                self.assertEqual((await self._get(query=query)).status_code, 403)
                self.assertEqual((await self._post("connect", {
                    "address": ADDRESS, "token": CODE,
                }, query)).status_code, 403)
                self.assertEqual((await self._post("switch", {"enabled": True}, query)).status_code, 403)
                self.assertEqual((await self._post("disconnect", {}, query)).status_code, 403)
        for action in (self.enroll, self.pause, self.resume, self.revoke, self.apply):
            action.assert_not_called()

    async def test_validation_and_phone_rejection_never_echo_the_code(self):
        for body in ({"address": ADDRESS, "token": [CODE]}, {"address": [], "token": CODE},
                     {"address": ADDRESS, "token": CODE, "extra": CODE}, {"token": CODE}):
            response = await self._post("connect", body)
            self.assertIn(response.status_code, (400, 422))
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertNotIn(CODE, response.text)
        self.enroll.assert_not_called()
        invalid = "{" + json.dumps(CODE) + ":"
        result = await self.client.post(self._url("pairing/connect"), content=invalid,
                                        headers={"content-type": "application/json"})
        self.assertIn(result.status_code, (400, 422))
        self.assertNotIn(CODE, result.text)
        result = await self.client.post(self._url("pairing/connect"), content=CODE,
                                        headers={"content-type": "text/plain"})
        self.assertEqual(result.status_code, 415)
        self.assertNotIn(CODE, result.text)
        self.enroll.assert_not_called()
        self.enroll.side_effect = pairing_manager.client.PairingError("invalid_token")
        response = await self._post("connect", {"address": ADDRESS, "token": CODE})
        # An HTTP 401 would make Hermes treat this as an expired WebUI login.
        self.assertIn(response.status_code, (400, 409))
        self.assertEqual(response.json().get("detail"), "invalid_token")
        self.assertNotIn(CODE, response.text)
        self._summary(await self._get(), paired=False, enabled=False)
        self.assertFalse(list(self.root.glob("pair-*/device/client.key")))
        self.assertFalse(self.active)

    async def test_pause_preserves_owner_and_conflict_cannot_start_business(self):
        await self._connect()
        ledger = Access(self.state / "grants.sqlite", self.phone, self.profiles)
        ledger.owner("admin")
        self.assertEqual(self.phone.puts, [["admin"]])
        old_key = (self.device / "client.key").read_bytes()
        self._summary(await self._post("switch", {"enabled": False}), paired=True, enabled=False, managed=True)
        self.pause.assert_called_once()
        self.revoke.assert_not_called()
        self.assertFalse(self.active)
        self.assertEqual((await self._get("state")).status_code, 404)
        self._summary(await self._get(), paired=True, enabled=False, managed=True)
        with closing(sqlite3.connect(ledger.path)) as db:
            self.assertEqual(db.execute("SELECT wxid,profile FROM wx_grant WHERE owner=1").fetchall(), [("admin", "default")])
        self.assertEqual((self.device / "client.key").read_bytes(), old_key)
        self.resume.side_effect = pairing_manager.client.PairingError("other_active")
        response = await self._post("switch", {"enabled": True})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json().get("detail"), "other_active")
        self.assertFalse(self.active)
        self._summary(await self._get(), paired=True, enabled=False, managed=True)
        self.resume.side_effect = None
        self._summary(await self._post("switch", {"enabled": True}), paired=True, enabled=True, managed=True)
        self.assertTrue(self.active)
        with closing(sqlite3.connect(ledger.path)) as db:
            self.assertEqual(db.execute("SELECT wxid,profile FROM wx_grant WHERE owner=1").fetchall(), [("admin", "default")])

    async def test_unbind_revokes_phone_and_leaves_channel_off(self):
        await self._connect()
        self._summary(await self._post("disconnect", {}), paired=False, enabled=False)
        self.revoke.assert_called_once()
        self.assertFalse(self.active)
        self.assertFalse((self.device / "client.key").exists())
        self._summary(await self._get(), paired=False, enabled=False)
        self.assertEqual((await self._get("state")).status_code, 404)
        self.assertEqual(self.enroll.call_count, 1)

    async def test_same_phone_new_address_preserves_all_ledger_state(self):
        await self._connect()
        self._binding_and_unknown()
        before = pairing_manager.current()
        # Old pointers had an implicit state folder. Reading them is still valid.
        old_form = {field: before[field] for field in pairing_manager._OLD_KEYS}
        pairing_manager._write(self.root / "managed.json", old_form)
        self.enroll_cursor = 110
        self._summary(await self._replace(), paired=True, enabled=True, endpoint=NEXT_ENDPOINT)
        after = pairing_manager.current()
        self.assertNotEqual(before["device"], after["device"])
        self.assertEqual(after["state"], before["state"])
        self.assertEqual(after["state_folder"], before["folder"])
        self.assertEqual(after["cursor"], before["cursor"])
        self.assertFalse((self.device / "client.key").exists())
        self.assertEqual((after["device"] / "client.key").read_text(), "new dummy private value")
        self.assertEqual(self._grants(), [("admin", "default"), ("friend", "alice")])
        with closing(sqlite3.connect(after["state"] / "events.sqlite")) as db:
            self.assertEqual(db.execute("SELECT pos FROM wn_cursor").fetchall(), [(90,)])
            self.assertEqual(db.execute("SELECT idem,state,action FROM wn_outbox").fetchall(),
                             [("synthetic_key", "unknown", "synthetic_action")])
        self.pause.assert_not_called()
        self.revoke.assert_not_called()

    async def test_paused_same_phone_retained_lease_uses_new_address_and_handoff_cursor(self):
        await self._connect()
        self._binding_and_unknown()
        self._summary(await self._post("switch", {"enabled": False}), paired=True, enabled=False)
        self.enroll_cursor = 110
        self._summary(await self._replace(), paired=True, enabled=True, endpoint=NEXT_ENDPOINT)
        after = pairing_manager.current()
        self.assertEqual(after["state"], self.state)
        self.assertEqual(after["cursor"], 110)
        self.revoke.assert_called_once_with(NEXT_ENDPOINT, self.device)
        self.assertEqual(self._grants(), [("admin", "default"), ("friend", "alice")])

    async def test_different_binding_on_same_phone_isolates_old_ledger(self):
        await self._connect()
        self._binding_and_unknown()
        old = pairing_manager.current()
        self.enroll_binding["binding_epoch"] += 1
        self._summary(await self._replace(), paired=True, enabled=True,
                      endpoint=NEXT_ENDPOINT, binding=self.enroll_binding)
        after = pairing_manager.current()
        self.assertEqual(after["binding"], self.enroll_binding)
        self.assertEqual(after["state_folder"], after["folder"])
        self.assertNotEqual(after["state"], old["state"])
        self.assertFalse(list(after["state"].iterdir()))
        self.assertEqual(self._grants(), [("admin", "default"), ("friend", "alice")])
        self.assertFalse((self.device / "client.key").exists())
        self.pause.assert_not_called()
        self.revoke.assert_not_called()

    async def test_different_ca_with_same_binding_isolates_old_ledger(self):
        await self._connect()
        self._binding_and_unknown()
        self.enroll_files["ca.pem"] = "a different dummy CA"
        self.revoke.side_effect = pairing_manager.client.PairingError("unreachable")
        self._summary(await self._replace(), paired=True, enabled=True, endpoint=NEXT_ENDPOINT)
        after = pairing_manager.current()
        self.assertNotEqual(after["state"], self.state)
        self.assertFalse(list(after["state"].iterdir()))
        self.assertEqual(self._grants(), [("admin", "default"), ("friend", "alice")])
        self.assertFalse((self.device / "client.key").exists())
        self.pause.assert_not_called()
        self.revoke.assert_called_once_with(ENDPOINT, self.device)

    async def test_unreachable_pause_preserves_active_config_and_can_retry(self):
        await self._connect()
        before = pairing_manager.current()
        self.apply.reset_mock()
        self.reload.reset_mock()
        self.pause.side_effect = pairing_manager.client.PairingError("unreachable")
        failed = await self._post("switch", {"enabled": False})
        self.assertEqual(failed.status_code, 409)
        self.assertEqual(failed.json(), {"detail": "unreachable"})
        self.assertEqual(pairing_manager.current(), before)
        self.assertTrue(self.active)
        self.apply.assert_not_called()
        self.reload.assert_not_called()
        self.pause.side_effect = None
        self._summary(await self._post("switch", {"enabled": False}), paired=True, enabled=False)

    async def test_config_failure_keeps_new_credentials_and_existing_ledger_at_new_address(self):
        await self._connect()
        self._binding_and_unknown()
        self.apply.side_effect = pairing_manager.config.PairingConfigError("fixture failure")
        failure = await self._replace()
        self.assertEqual(failure.status_code, 503)
        self.assertNotIn("fixture failure", failure.text)
        self._summary(await self._get(), paired=True, enabled=False, endpoint=NEXT_ENDPOINT)
        after = pairing_manager.current()
        self.pause.assert_called_once_with(NEXT_ENDPOINT, after["device"])
        self.assertEqual(after["state"], self.state)
        self.assertFalse((self.device / "client.key").exists())
        self.assertTrue((after["device"] / "client.key").is_file())
        self.assertEqual((await self._get("state")).status_code, 503)
        self.apply.side_effect = self._change_config
        self._summary(await self._post("switch", {"enabled": True}), paired=True, enabled=True,
                      endpoint=NEXT_ENDPOINT)
        self.resume.assert_called_once_with(NEXT_ENDPOINT, after["device"])
        self.assertEqual(self._grants(), [("admin", "default"), ("friend", "alice")])

    async def test_interruption_after_publication_can_resume_already_active_new_certificate(self):
        class Interrupted(BaseException):
            pass

        await self._connect()
        self._binding_and_unknown()
        original_save = pairing_manager._save

        def after_publish(*args, **kwargs):
            original_save(*args, **kwargs)
            raise Interrupted

        with patch.object(pairing_manager, "_save", side_effect=after_publish):
            with self.assertRaises(Interrupted):
                pairing_manager.connect(NEXT_ADDRESS, CODE)
        after = pairing_manager.current()
        self._summary(await self._get(), paired=True, enabled=False, endpoint=NEXT_ENDPOINT)
        self.assertEqual(after["state"], self.state)
        self.assertTrue((after["device"] / "client.key").is_file())
        self.pause.assert_not_called()
        self.revoke.assert_not_called()
        self.resume.side_effect = pairing_manager.client.PairingError("not_paused")
        self._summary(await self._post("switch", {"enabled": True}), paired=True, enabled=True,
                      endpoint=NEXT_ENDPOINT)
        self.assertEqual(pairing_manager.current()["cursor"], after["cursor"])
        self.assertEqual(self._grants(), [("admin", "default"), ("friend", "alice")])

    async def test_owner_home_error_does_not_fall_back_to_legacy(self):
        with patch.object(pairing_manager, "owner_home", side_effect=RuntimeError("private detail")) as owner:
            self.assertIsNone(pairing_manager.current())
            owner.assert_not_called()
        await self._connect()
        with patch.object(pairing_manager, "owner_home", side_effect=RuntimeError("private detail")):
            with self.assertRaisesRegex(pairing_manager.Problem, "^unsafe_storage$"):
                pairing_manager.current()
            result = await self._get()
        self.assertEqual(result.status_code, 503)
        self.assertNotIn("private detail", result.text)
