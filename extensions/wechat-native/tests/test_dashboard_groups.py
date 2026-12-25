"""Group administration requires an admitted owner and a matching active phone."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi import FastAPI

from wechat_native.dashboard import plugin_api
from _wn_dashboard.hermes import group_settings


class RoomAdminAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from _wn_dashboard import compat
        self.enterContext(patch.object(plugin_api, "configured", return_value=True))
        self.enterContext(patch.object(plugin_api, "enabled", return_value=True))
        self.enterContext(patch.object(plugin_api.manager, "owner_home"))
        self.session = self.enterContext(patch.object(plugin_api.mcp_auth, "standalone_context", return_value=True))
        native = self.enterContext(patch.object(compat, "native", create=True))
        self.admitted = native.admitted_for_sensitive_route
        self.admitted.return_value = True
        self.owner = self.enterContext(patch.object(plugin_api, "owner_id", return_value="admin"))
        self.access = Mock(scope="a" * 64)
        self.phone = Mock()
        self.read = Mock(return_value={"admin": "admin", "rooms": []})
        self.service = self.enterContext(patch.object(plugin_api, "Service", return_value=SimpleNamespace(
            access=self.access, phone=self.phone, state=self.read)))
        self.write = self.enterContext(patch.object(group_settings, "configure"))
        app = FastAPI()
        app.include_router(plugin_api.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.room = "123@chatroom"
        self.editor = dict(room_scope=self.access.scope, room=self.room, profile="group-public")
        self.config = dict(server="tg_channels", fingerprint="", url="https://10.0.0.3/mcp",
                           token="fake-private-token", ca="", ca_pem="", protocol="legacy", download_origins=[], remove=False)
        self.access.room_permissions.return_value = dict(
            tools=[], ready=True, message="", private="secret", mcp=[dict(
                name="tg_channels", host="10.0.0.3", fingerprint="b" * 64,
                eligible=True, approved=False, protocol="legacy", url="secret", headers={"secret": "private"},
                has_ca=True, download_origins=["http://10.0.0.2:8080"], token=self.config["token"])])

    async def post(self, action, data, **kwargs):
        return await self.client.post('/rooms/' + action + '?profile=default', json=data, **kwargs)

    async def test_scope_origins_and_session_checked_before_any_service_access(self):
        body = {**self.editor, **self.config}
        for query in ('', '?profile=secret', '?profile=default&profile=default', '?profile=default&other=admin'):
            reply = await self.client.post('/rooms/configure' + query, json=body)
            self.assertEqual(reply.status_code, 403)
            self.assertNotIn('private', reply.text)
        for headers in ({'Sec-Fetch-Site': 'cross-site'}, {'Origin': 'https://other.invalid'}):
            self.assertEqual((await self.post('configure', body, headers=headers)).status_code, 403)
        for guard in (self.session, self.admitted):
            guard.return_value = False
            for action in ('search', 'bind', 'revoke', 'model', 'permissions', 'configure', 'mcp', 'link'):
                response = await self.post(action, body)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.headers['cache-control'], 'no-store')
                self.assertNotIn('private', response.text)
            guard.return_value = True
        self.service.assert_not_called()
        self.write.assert_not_called()

    async def test_directory_lists_only_rooms_and_keeps_stable_ids(self):
        state = (await self.client.get('/state?profile=default')).json()
        self.assertEqual(state['room_scope'], self.access.scope)
        self.phone.contacts.return_value = {'items': [
            {'target': {'type': 'room', 'id': name}, 'nickname': '星\n河', 'private': 'hidden'}
            for name in ('123@chatroom', '124@chatroom', 'bad', 'hidden/id@chatroom')
        ] + [{'target': {'type': 'contact', 'id': 'friend'}, 'is_friend': True}], 'next_cursor': 'more'}
        payload = dict(room_scope=state['room_scope'], q=' 星河 ', cursor='next')
        reply = await self.post('search', payload)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json(), {'items': [{'room': '123@chatroom', 'nickname': '星河'},
                                                   {'room': '124@chatroom', 'nickname': '星河'}],
                                        'next_cursor': 'more'})
        self.phone.contacts.assert_called_once_with(q='星河', cursor='next', limit=100)
        self.owner.side_effect = ['admin', 'changed']
        self.assertEqual((await self.post('search', payload)).status_code, 409)
        self.phone.replace_people.assert_not_called()

    async def test_binding_profile_and_operation_scope(self):
        self.access.bind_room.return_value = 'group-public'
        self.access.room_model.return_value = 'cheap'
        for agent in ('', 'group-public'):
            reply = await self.post('bind', dict(self.editor, profile=agent, model='cheap'))
            self.assertEqual(reply.json(), {'profile': 'group-public'})
            self.access.bind_room.assert_called_with(self.room, agent, 'cheap', expected_profile='')
        self.assertEqual((await self.post('model', dict(self.editor, model='cheap'))).json(), {'model': 'cheap'})
        self.access.room_model.assert_called_once_with(self.room, 'cheap', expected_profile='group-public')
        self.assertTrue((await self.post('revoke', self.editor)).json()['revoked'])
        self.access.revoke_room.assert_called_once_with(self.room, expected_profile='group-public')
        self.assertEqual((await self.post('revoke', dict(self.editor, room_scope='stale'))).status_code, 409)
        for bad in (dict(room='friend'), dict(room='123@chatroom/other'), dict(profile='default'),
                    dict(profile=''), dict(profile='../group'), dict(target='friend')):
            self.assertEqual((await self.post('revoke', {**self.editor, **bad})).status_code, 400)
        self.access.revoke_room.assert_called_once()
        self.phone.contacts.assert_not_called()

    async def test_session_badge_rechecks_room_and_speaker_after_directory_lookup(self):
        identity = ('stranger', 'room-session')
        self.access.is_group.return_value = True
        self.access.room_session_identity.side_effect = [identity, None]
        self.phone.contacts.return_value = {'items': [
            {'target': {'type': 'room', 'id': self.room}, 'nickname': '星河'}
        ]}
        endpoint = '/session-room?profile=default'
        request = dict(agent='group-public', session_id='session')
        from _wn_dashboard.hermes import rooms
        with patch.object(rooms, 'verified_room_session', return_value=(self.room, identity)) as verify:
            self.assertEqual((await self.client.post(endpoint, json=request)).json(), {'name': '星河'})
            verify.assert_called_once_with('group-public', 'session', self.access)
            self.access.room_session_identity.assert_called_once_with('group-public', 'stranger', self.room)
            self.assertEqual((await self.client.post(endpoint, json=request)).json(), {'name': None})

    async def test_link_accepts_only_server_reference_and_never_serializes_secrets(self):
        from _wn_dashboard.hermes import group_exports
        opts = dict(server='tg_channels', fingerprint='b' * 64)
        fields = dict(self.editor, **opts)
        row = self.access.room_permissions.return_value["mcp"][0]
        with patch.object(group_exports, "available", return_value=[dict(row, imported=True)]), \
                patch.object(group_settings, "link") as link:
            for private in ("token", "url", "ca_pem", "headers"):
                reply = await self.post("link", dict(fields, **{private: "secret"}))
                self.assertEqual(reply.status_code, 400)
                self.assertNotIn("secret", reply.text)
            link.assert_not_called()
            reply = await self.post("link", fields)
            link.assert_called_once_with(self.access, self.room, 'group-public', **opts)
            self.assertTrue(reply.json()["available"][0]["imported"])
            for private in ("secret", "token", "headers", "private"):
                self.assertNotIn(private, reply.text)
            link.side_effect = RuntimeError("secret")
            stale = await self.post("link", fields)
            self.assertEqual(stale.status_code, 409)
            self.assertNotIn("secret", stale.text)

    async def test_separate_configuration_and_pin_no_raw_secrets_returned(self):
        response = await self.post('configure', {**self.editor, **self.config})
        self.assertEqual(response.status_code, 200)
        self.write.assert_called_once_with(self.access, self.room, 'group-public', **self.config)
        self.access.room_permissions.assert_called_once_with(self.room, 'group-public', approval=None)
        row = response.json()['mcp'][0]
        self.assertFalse(row['approved'])
        self.assertEqual(row['protocol'], 'legacy')
        self.assertTrue(row['has_ca'])
        self.assertEqual(row['download_origins'], ['http://10.0.0.2:8080'])
        self.assertNotIn('private', response.text)
        self.assertNotIn('secret', response.text)
        self.assertNotIn('headers', response.text)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        fields = dict(self.editor, server=row['name'], fingerprint=row['fingerprint'], approved=True)
        self.assertEqual((await self.post('mcp', fields)).status_code, 200)
        self.access.room_permissions.assert_called_with(self.room, 'group-public',
                                                        approval=('tg_channels', 'b' * 64, True))
        for bad in (dict(fingerprint='stale'), dict(approved=1), dict(server='*')):
            self.assertEqual((await self.post('mcp', {**fields, **bad})).status_code, 400)
        self.access.permissions.assert_not_called()

    async def test_invalid_secret_requests_never_echo_payload_or_open_other_files(self):
        body = {**self.editor, **self.config}
        for change in (dict(token=['private']), dict(server=1), dict(extra='private'),
                       dict(token='private' * 3000), dict(remove=1), dict(ca_pem='private' * 10000),
                       dict(ca='private', ca_pem='private')):
            response = await self.post('configure', {**body, **change})
            self.assertEqual(response.status_code, 400)
            self.assertNotIn('private', response.text)
        self.write.assert_not_called()
        for failure in (plugin_api.AccessError('private'), RuntimeError('private')):
            self.write.side_effect = failure
            response = await self.post('configure', body)
            self.assertIn(response.status_code, (409, 503))
            self.assertNotIn('private', response.text)
        self.access.room_permissions.assert_not_called()

    async def test_large_certificate_chain_uses_bounded_owner_request_without_echoing_pem(self):
        fields = dict(self.config, ca_pem='fixture-ca\n' * 4096)
        response = await self.post('configure', {**self.editor, **fields})
        self.assertEqual(response.status_code, 200)
        self.write.assert_called_once_with(self.access, self.room, 'group-public', **fields)
        self.assertNotIn('fixture-ca', response.text)
        self.assertNotIn('fake-private-token', response.text)
