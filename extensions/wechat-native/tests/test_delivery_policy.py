"""The dashboard and dispatch share current, owner-bound delivery policy."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from wechat_native.dashboard import plugin_api
from _wn_dashboard.hermes import dispatch
from _wn_dashboard.core.access import AccessError


class DeliveryPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        device = root / "device"
        device.mkdir(mode=0o700)
        self.binding = dict(ledger_id="ledger-test", installation_id="install-test",
                            account_id="account-test", binding_epoch=1)
        self.binding_path = device / "binding.json"
        self.binding_path.write_text(json.dumps(self.binding))
        self.binding_path.chmod(0o644)  # supported legacy, private parent
        self.policy_path = root / "delivery-policy.json"
        self.owner = "wxid_owner"
        self.session = "grant1"
        self.active = True
        self.phone = SimpleNamespace(binding=self.binding, enrollment=None, _active=lambda: self.active)
        self.service = SimpleNamespace(root=root, phone=self.phone, access=SimpleNamespace(
            room_session_identity=lambda agent: (self.owner, self.session) if agent == "default" else None))
        self.enterContext(patch.dict(os.environ, WN_DEVICE=str(device)))
        os.environ.pop("WN_DELIVERY_SCOPE", None)
        self.enterContext(patch.object(dispatch, "owner_id", side_effect=lambda service: self.owner))
        self.enterContext(patch.object(plugin_api, "Service", return_value=self.service))
        self.enterContext(patch.object(plugin_api, "enabled", return_value=True))
        self.enterContext(patch.object(plugin_api, "configured", return_value=True))
        app = FastAPI()
        app.include_router(plugin_api.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.route = "/delivery/policy?profile=default"

    def allowed(self, target="test@chatroom", owner=None):
        return dispatch.sandbox_allows(self.owner if owner is None else owner, target, service=self.service)

    async def get(self):
        response = await self.client.get(self.route)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn("account-test", response.text)
        self.assertNotIn(self.owner, response.text)
        return response.json()

    async def post(self, snapshot, enabled, **kw):
        return await self.client.post(self.route, json={"binding_token": snapshot["binding_token"],
                                                       "enabled": enabled}, **kw)

    async def test_default_owner_delivery_and_explicit_revoke_without_replaying_an_old_tab(self):
        first = await self.get()
        self.assertTrue(first["editable"])
        self.assertTrue(first["enabled"])
        self.assertFalse(self.policy_path.exists())
        self.assertTrue(self.allowed(self.owner))
        self.assertTrue(self.allowed("filehelper"))
        self.assertTrue(self.allowed())
        result = await self.post(first, True)
        self.assertEqual(result.status_code, 200)
        second = result.json()
        self.assertTrue(second["enabled"])
        self.assertNotEqual(second["binding_token"], first["binding_token"])
        self.assertEqual(self.policy_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.allowed())
        self.assertTrue(self.allowed("wxid_friend"))
        self.assertFalse(self.allowed("gh_public"))
        self.assertFalse(self.allowed("test@chatroom", owner="wxid_other"))
        self.assertEqual((await self.post(first, False)).status_code, 409)
        self.assertEqual((await self.post(second, False)).status_code, 200)
        self.assertFalse(self.allowed())
        self.assertEqual((await self.post(first, True)).status_code, 409)

    async def test_environment_is_fixed_and_unrecognized_values_do_not_widen_policy(self):
        original = await self.get()
        self.assertEqual((await self.post(original, True)).status_code, 200)
        for mode, allowed in (("confirmed", True), ("owner_only", False), ("wide", False), ("", False)):
            with self.subTest(mode=mode), patch.dict(os.environ, WN_DELIVERY_SCOPE=mode):
                self.assertEqual(await self.get(), {"enabled": allowed, "editable": False, "binding_token": ""})
                self.assertEqual(self.allowed(), allowed)
                self.assertEqual((await self.post(original, True)).json()["detail"], "delivery_policy_fixed")
        self.assertTrue(self.allowed())

    async def test_distinguish_disabled_policy_configuration_errors_and_replaced_binding(self):
        await self.post(await self.get(), False)
        with self.assertRaisesRegex(AccessError, "主动外发已关闭"):
            dispatch.require_target(self.owner, "test@chatroom", service=self.service)
        with patch.dict(os.environ, WN_DELIVERY_SCOPE="typo"):
            with self.assertRaisesRegex(AccessError, "配置无效"):
                dispatch.require_target(self.owner, "test@chatroom", service=self.service)
        self.session = "another-binding"
        with self.assertRaisesRegex(AccessError, "之前的配对"):
            dispatch.require_target(self.owner, "test@chatroom", service=self.service)
        self.policy_path.write_text("{")
        with self.assertRaisesRegex(AccessError, "设置文件"):
            dispatch.require_target(self.owner, "test@chatroom", service=self.service)
        dispatch.require_target(self.owner, "filehelper", service=self.service)

    async def test_old_tab_and_active_check_for_full_binding_and_current_owner_grant(self):
        result = await self.post(await self.get(), True)
        original = result.json()
        self.active = False
        self.assertFalse(self.allowed())
        self.assertEqual((await self.post(original, True)).status_code, 409)
        self.active = True
        for field, changed in (("ledger_id", "new-ledger"), ("installation_id", "new-install"),
                               ("account_id", "new-account"), ("binding_epoch", 2)):
            with self.subTest(field=field):
                replacement = {**self.binding, field: changed}
                self.binding_path.write_text(json.dumps(replacement))
                # A running old service cannot keep using the old authorization.
                self.assertFalse(self.allowed())
                self.phone.binding = replacement
                self.assertFalse((await self.get())["enabled"])
                self.assertEqual((await self.post(original, True)).status_code, 409)
                self.phone.binding = self.binding
                self.binding_path.write_text(json.dumps(self.binding))
        self.session = "grant2"
        self.assertFalse(self.allowed())
        self.assertEqual((await self.post(original, True)).status_code, 409)
        self.owner = "wxid_new"
        self.assertFalse(self.allowed())
        self.assertEqual((await self.post(original, True)).status_code, 409)

    async def test_wrong_profile_cross_site_or_unsafe_file_cannot_set_permission(self):
        first = await self.get()
        for query in ("", "?profile=friend", "?profile=default&profile=default", "?profile=default&unused=1"):
            res = await self.client.post("/delivery/policy" + query,
                                         json={"binding_token": first["binding_token"], "enabled": True})
            self.assertEqual(res.status_code, 403)
        for headers in ({"sec-fetch-site": "cross-site"}, {"origin": "https://different.example"}):
            self.assertEqual((await self.post(first, True, headers=headers)).status_code, 403)
        malformed = await self.client.post(self.route, content='{"binding_token":"a","binding_token":"b","enabled":true}',
                                           headers={"content-type": "application/json"})
        self.assertEqual(malformed.status_code, 400)
        self.assertFalse(self.policy_path.exists())
        self.policy_path.symlink_to(self.binding_path)
        self.assertFalse(self.allowed())
        self.assertEqual((await self.post(first, True)).status_code, 503)
        self.assertTrue(self.policy_path.is_symlink())
