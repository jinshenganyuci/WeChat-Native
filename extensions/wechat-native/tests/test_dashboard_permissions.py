"""Exercise the plugin router with an isolated SQLite ledger and synthetic profiles."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi import FastAPI

from test_access import Phone
from wechat_native.dashboard import plugin_api
from _wn_dashboard.access import Access, AccessError


class Profiles:
    def __init__(self, root):
        self.root = root
        self.approved = False
        self.writes = []
        for name in self.list():
            self.path(name).mkdir()

    def list(self):
        return ["default", "boss", "friend", "spare"]

    def path(self, name):
        return self.root / name

    def identity(self, name, *, create=True):
        marker = self.path(name) / ".wechat-native-id"
        if create and not marker.exists():
            marker.write_text("id-" + name)
        if not marker.exists():
            raise AccessError("身份缺失")
        return marker.read_text()

    def check_friend(self, name):
        pass

    def permissions(self, name):
        # Extra data must never appear in the HTTP projection.
        server = dict(name="knowledge", host="kb.example", fingerprint="a" * 64, eligible=True,
                      approved=self.approved, url="private-url", headers={"extra": "private-header"})
        return dict(ready=self.approved, tools=["vision"], mcp=[server], message="", command="private-command")

    def approve_mcp(self, name, server, fingerprint, approved):
        if fingerprint != "a" * 64 or server != "knowledge":
            raise AccessError("配置已变化")
        self.writes.append((name, server, approved))
        self.approved = approved
        return self.permissions(name)


class PermissionsAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.profiles, self.phone = Profiles(root), Phone()
        self.access = Access(root / "grants.sqlite", self.phone, self.profiles)
        self.service = SimpleNamespace(access=self.access, phone=self.phone)
        self.constructor = self.enterContext(patch.object(plugin_api, "Service", return_value=self.service))
        self.enabled = self.enterContext(patch.object(plugin_api, "enabled", return_value=True))
        self.configured = self.enterContext(patch.object(plugin_api, "configured", return_value=True))
        app = FastAPI()
        app.include_router(plugin_api.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.change = dict(agent="friend", server="knowledge", fingerprint="a" * 64, approved=True)

    async def test_preapprove_then_revoke_without_phone_access(self):
        self.access.owner("admin", "default")
        result = await self.client.get("/permissions?profile=default&agent=friend")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertNotIn("private-", result.text)
        self.assertFalse(result.json()["ready"])
        self.assertFalse((self.profiles.path("friend") / ".wechat-native-id").exists())
        result = await self.client.post("/permissions/mcp", json=self.change)
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()["mcp"][0]["approved"])
        self.assertNotIn("private-", result.text)
        self.assertEqual(self.phone.puts, [["admin"]])
        self.assertFalse(self.access.state()["bindings"])
        self.access.bind("alice", "friend")
        result = await self.client.post("/permissions/mcp", json=dict(self.change, approved=False))
        self.assertFalse(result.json()["ready"])
        self.assertEqual(self.profiles.writes, [("friend", "knowledge", True), ("friend", "knowledge", False)])
        self.assertEqual(len(self.phone.puts), 2)
        self.access.revoke("alice")
        self.assertEqual((await self.client.get("/permissions?agent=friend")).status_code, 200)

    async def test_scope_owner_and_identity_checks_precede_writes(self):
        self.assertEqual((await self.client.post("/permissions/mcp", json=self.change)).status_code, 409)
        self.access.owner("admin")
        for profile in ("default", "missing"):
            result = await self.client.post("/permissions/mcp", json=dict(self.change, agent=profile))
            self.assertEqual(result.status_code, 409)
        for query in ("profile=friend", "profile=default&profile=friend", "profile=default&profile=default"):
            result = await self.client.post("/permissions/mcp?" + query, json=self.change)
            self.assertEqual(result.status_code, 403)
        self.access.bind("alice", "friend")
        other = Phone()
        other.binding["account_id"] = "different"
        self.service.access = Access(self.access.path, other, self.profiles)
        self.assertEqual((await self.client.get("/permissions?agent=friend")).status_code, 409)
        self.service.access = self.access
        marker = self.profiles.path("friend") / ".wechat-native-id"
        marker.write_text("changed")
        self.assertEqual((await self.client.post("/permissions/mcp", json=self.change)).status_code, 409)
        marker.unlink()
        self.assertEqual((await self.client.get("/permissions?agent=friend")).status_code, 409)
        self.assertFalse(marker.exists())
        (self.profiles.path("default") / ".wechat-native-id").unlink()
        self.assertEqual((await self.client.get("/permissions?agent=spare")).status_code, 409)
        self.assertFalse(self.profiles.writes)

    async def test_disabled_and_unpaired_do_not_open_service_or_read_phone(self):
        self.enabled.return_value = False
        res = await self.client.get("/state")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.headers["cache-control"], "no-store")
        res = await self.client.post("/contacts", json={"q": "friend"})
        self.assertEqual(res.status_code, 404)
        self.configured.assert_not_called()
        self.constructor.assert_not_called()
        self.enabled.return_value = True
        self.configured.return_value = False
        res = await self.client.post("/owner", json={"wxid": "admin"})
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.headers["cache-control"], "no-store")
        self.constructor.assert_not_called()
        self.assertFalse(self.phone.puts)

    async def test_fixed_owner_and_private_contact_search(self):
        contact = {"target": {"type": "contact", "id": "wxid_test"}, "is_friend": True}
        lookup = Mock(return_value={"items": [
            dict(contact, nickname="Friend", remark="Test\nContact", private="hidden"),
            dict(contact, is_friend=False),
            dict(contact, target={"type": "room", "id": "123@chatroom"}),
            dict(contact, target={"type": "contact", "id": "filehelper"}),
        ]})
        with patch.object(self.phone, "contacts", lookup):
            self.assertEqual((await self.client.get("/contacts?q=given")).status_code, 405)
            self.assertEqual((await self.client.post("/contacts?profile=friend", json={"q": "given"})).status_code, 403)
            self.assertEqual((await self.client.post("/contacts", json={"q": "   "})).status_code, 400)
            self.assertEqual((await self.client.post("/contacts", json={"q": "given\nname"})).status_code, 400)
            self.assertEqual((await self.client.post("/contacts", json={"q": "given", "extra": "arg"})).status_code, 422)
            lookup.assert_not_called()
            response = await self.client.post("/contacts?profile=default", json={"q": " given "})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.json(), {"items": [dict(contact, nickname="Friend", remark="TestContact")]})
            lookup.assert_called_once_with("given", limit=100)
        response = await self.client.post("/owner", json={"wxid": "admin", "profile": "boss"})
        self.assertEqual(response.status_code, 422)
        self.assertFalse(self.phone.puts)
        response = await self.client.post("/owner", json={"wxid": "admin"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"profile": "default"})
        self.assertEqual(self.phone.puts, [["admin"]])

    async def test_ambiguous_and_stale_decisions_are_rejected(self):
        self.access.owner("admin", "default")
        result = await self.client.get("/permissions?agent=friend&agent=spare")
        self.assertEqual(result.status_code, 400)
        for bad in ({"approved": "true"}, {"approved": 1}, {"server": "*"}, {"URL": "remote"},
                    {"fingerprint": "short"}, {"agent": "../default"}):
            result = await self.client.post("/permissions/mcp", json={**self.change, **bad})
            self.assertEqual(result.status_code, 422)
        result = await self.client.post("/permissions/mcp", json=dict(self.change, fingerprint="b" * 64))
        self.assertEqual(result.status_code, 409)
        self.assertFalse(self.profiles.writes)


class DeliveryDirectoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_search_keeps_distinct_targets_without_granting_access(self):
        self.enterContext(patch.object(plugin_api, "enabled", return_value=True))
        self.enterContext(patch.object(plugin_api, "configured", return_value=True))
        app = FastAPI()
        app.include_router(plugin_api.router)
        phone = Mock()
        phone.contacts.return_value = {"items": [
            {"target": {"type": "contact", "id": "wxid_one"}, "nickname": "同名", "is_friend": True},
            {"target": {"type": "room", "id": "123@chatroom"}, "nickname": "同名", "secret": "private"},
            {"target": {"type": "contact", "id": "wxid_unknown"}, "nickname": "同名", "is_friend": False},
            {"target": {"type": "room", "id": "wrong"}, "nickname": "同名"},
        ], "next_cursor": "more"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with (patch.object(plugin_api, "Service", return_value=SimpleNamespace(phone=phone)),
                  patch.object(plugin_api.delivery_policy, "external_allowed", return_value=False) as allowed,
                  patch.object(plugin_api, "owner_id", return_value="admin") as owner):
                url = "/delivery/targets"
                for profile in ("friend", "default&profile=friend"):
                    self.assertEqual((await client.post(url+"?profile="+profile, json={"q": "同名"})).status_code, 403)
                phone.contacts.assert_not_called()
                res = await client.post(url+"?profile=default", json={"q": "同名"})
                self.assertEqual(res.status_code, 200)
                self.assertTrue(res.json()["restricted"])
                self.assertEqual([r["target"]["id"] for r in res.json()["items"]], ["wxid_one", "123@chatroom"])
                self.assertEqual(res.json()["next_cursor"], "more")
                self.assertNotIn("private", res.text)
                self.assertEqual(res.headers["cache-control"], "no-store")
                phone.replace_people.assert_not_called()
                allowed.return_value = True
                listed = await client.post(url+"?profile=default", json={"q": "", "cursor": "more"})
                self.assertFalse(listed.json()["restricted"])
                phone.contacts.assert_called_with("", cursor="more", limit=50)
                owner.side_effect = ["admin", "another"]
                self.assertEqual((await client.post(url, json={"q": "同名"})).status_code, 403)


class OwnerMCPDashboardTests(unittest.IsolatedAsyncioTestCase):
    path = '/delivery/mcp?profile=default'
    issue = {'action': 'issue', 'binding_token': 'a' * 64}

    async def asyncSetUp(self):
        from _wn_dashboard import compat
        self.enterContext(patch.object(plugin_api, 'enabled', return_value=True))
        self.enterContext(patch.object(plugin_api, 'configured', return_value=True))
        self.owner_home = self.enterContext(patch.object(plugin_api.manager, 'owner_home'))
        self.native = self.enterContext(patch.object(compat, 'native', create=True))
        self.admitted = self.native.admitted_for_sensitive_route
        self.admitted.return_value = True
        self.native.in_delegated_child.return_value = False
        self.native.fork_origin.return_value = None
        self.native.current_execution.return_value = None
        self.native.current_cron_execution.return_value = None
        self.native.viewer_turn.get.return_value = None
        self.native.bound_session_env.return_value = ''
        self.service = self.enterContext(patch.object(plugin_api, 'Service'))
        self.snapshot = self.enterContext(patch.object(plugin_api.mcp_auth, 'snapshot'))
        app = FastAPI()
        app.include_router(plugin_api.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')
        self.addAsyncCleanup(self.client.aclose)

    async def test_only_explicit_issue_reveals_one_new_key(self):
        self.snapshot.side_effect = [
            {'enabled': False, 'binding_token': 'a' * 64, 'token': 'private'},
            {'enabled': True, 'binding_token': 'b' * 64, 'token': 'e' * 64, 'stored': 'private'},
            {'enabled': True, 'binding_token': 'b' * 64, 'token': 'private'},
            {'enabled': False, 'binding_token': 'c' * 64, 'token': 'private'},
        ]
        before = await self.client.get(self.path)
        issued = await self.client.post(self.path, json=self.issue)
        after = await self.client.get(self.path)
        revoke = {'action': 'revoke', 'binding_token': 'b' * 64}
        revoked = await self.client.post(self.path, json=revoke)
        for reply in (before, issued, after, revoked):
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(reply.headers['cache-control'], 'no-store')
            self.assertNotIn('private', reply.text)
        self.assertEqual(issued.json(), {'enabled': True, 'binding_token': 'b' * 64, 'token': 'e' * 64})
        self.assertEqual(after.json(), {'enabled': True, 'binding_token': 'b' * 64})
        self.assertFalse(revoked.json()['enabled'])
        self.snapshot.assert_called_with(self.service.return_value, **revoke)

    async def test_dashboard_scope_before_service_and_no_delegation(self):
        async def denied(path, **kw):
            r = await self.client.post(path, json=self.issue, **kw)
            self.assertEqual(r.status_code, 403)
            self.assertEqual(r.headers['cache-control'], 'no-store')
        for path in ('/delivery/mcp', '/delivery/mcp?profile=friend', self.path + '&profile=default',
                     self.path + '&agent=worker'):
            await denied(path)
        for headers in ({'Sec-Fetch-Site': 'cross-site'}, {'Sec-Fetch-Site': 'same-site'},
                        {'Origin': 'https://other.invalid'}):
            await denied(self.path, headers=headers)
        self.admitted.return_value = False
        await denied(self.path)
        self.admitted.return_value = True
        self.native.in_delegated_child.return_value = True
        await denied(self.path)
        self.native.in_delegated_child.assert_called_with(include_subprocesses=True)
        self.native.in_delegated_child.return_value = False
        self.native.fork_origin.return_value = 'internal'
        await denied(self.path)
        self.native.fork_origin.return_value = None
        self.native.bound_session_env.return_value = 'wechat_native'
        await denied(self.path)
        self.native.bound_session_env.return_value = ''
        for execution in (self.native.current_execution, self.native.current_cron_execution, self.native.viewer_turn.get):
            execution.return_value = object()
            await denied(self.path)
            execution.return_value = None
        with patch.dict(os.environ, {'HERMES_SESSION_PROFILE': 'friend'}):
            await denied(self.path)
        self.owner_home.side_effect = plugin_api.manager.Problem('forbidden')
        await denied(self.path)
        self.snapshot.assert_not_called()
        self.service.assert_not_called()

    async def test_rejects_injected_fields_and_stale_replay_without_disclosing_payload(self):
        for body in (dict(self.issue, token='private'), dict(self.issue, profile='default'),
                     dict(self.issue, action='private'), dict(self.issue, binding_token='private')):
            result = await self.client.post(self.path, json=body)
            self.assertEqual(result.status_code, 400)
            self.assertNotIn('private', result.text)
        self.snapshot.assert_not_called()
        for detail, status in [('mcp_authorization_changed', 409), ('private', 503)]:
            self.snapshot.side_effect = plugin_api.mcp_auth.PolicyError(detail)
            response = await self.client.post(self.path, json=self.issue)
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertNotIn('private', response.text)


@unittest.skipUnless(os.getenv('WECHAT_NATIVE_TEST_HERMES') == '1', 'requires isolated Hermes')
class HostedCredentialAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_hosted_admission_is_per_request_and_never_granted_by_profile_alone(self):
        from hermes_cli.plugin_host_http_auth import with_hosted_admission

        app = FastAPI()
        app.include_router(plugin_api.router)
        async def issue(admitted):
            channel = with_hosted_admission(app, admitted)
            transport = httpx.ASGITransport(app=channel)
            async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
                return await client.post(OwnerMCPDashboardTests.path, json=OwnerMCPDashboardTests.issue)

        view = {'enabled': True, 'binding_token': 'b' * 64, 'token': 'e' * 64}
        with (patch.object(plugin_api, 'enabled', return_value=True),
              patch.object(plugin_api, 'configured', return_value=True),
              patch.object(plugin_api.manager, 'owner_home'), patch.object(plugin_api, 'Service'),
              patch.object(plugin_api.mcp_auth, 'snapshot', return_value=view) as snapshot):
            self.assertEqual((await issue(False)).status_code, 403)
            self.assertEqual((await issue(True)).json(), view)
            self.assertEqual((await issue(False)).status_code, 403)
            snapshot.assert_called_once()
