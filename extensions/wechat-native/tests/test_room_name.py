"""Group labels belong to a visible session in the current grant and pairing."""
import hashlib
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
import httpx

from test_access import Phone, Profiles, event
from wechat_native.dashboard import plugin_api
from _wn_dashboard.access import Access
from _wn_dashboard.phone import PhoneError


class PersistenceError(Exception):
    pass


class RoomNameAPI(unittest.IsolatedAsyncioTestCase):
    room = '123@chatroom'
    session_id = '20260517_120000_a1b2c3'
    url = '/session-room?profile=default'

    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.phone, self.profiles = Phone(), Profiles()
        self.access = Access(Path(temp.name) / 'grants.sqlite', self.phone, self.profiles)
        self.access.owner('admin')
        self.access.bind('friend', 'alice')
        self.grant_directory = self.phone.contacts
        self.phone._active = Mock(return_value=True)
        self.phone.contacts = Mock(return_value={'items': [self.contact()]})
        service = SimpleNamespace(access=self.access, phone=self.phone)
        self.constructor = self.enterContext(patch.object(plugin_api, 'Service', return_value=service))
        self.enterContext(patch.object(plugin_api, 'enabled', return_value=True))
        self.enterContext(patch.object(plugin_api, 'configured', return_value=True))

        self.store = Mock()
        self.open_store = Mock(return_value=self.store)
        sessions = ModuleType('hermes_cli.web_server_sessions')
        sessions._open_session_db_for_profile = self.open_store
        errors = ModuleType('persistence.core.errors')
        errors.PersistenceError = PersistenceError
        self.enterContext(patch.dict(sys.modules, {
            sessions.__name__: sessions, errors.__name__: errors,
        }))
        self.store.sessions.get.return_value = self.row()

        app = FastAPI()
        app.include_router(plugin_api.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')
        self.addAsyncCleanup(self.client.aclose)

    def row(self, person='admin', profile=None):
        token = self.access.route(event(person, group=True))
        thread = hashlib.sha256(token.partition('.')[0].encode()).hexdigest()[:24]
        fields = dict(chat_type='group', user_id=person, thread_id=thread, chat_id=self.room)
        origin = dict(fields, platform='wechat_native')
        if profile is not None:
            origin['profile'] = profile
        return SimpleNamespace(session_id=self.session_id, source='wechat_native', hidden=False,
                               origin=origin, **fields)

    def contact(self, *, kind='room', ident=None, nickname='测试群', remark='备用群名'):
        return {'target': {'type': kind, 'id': ident or self.room}, 'nickname': nickname, 'remark': remark,
                'metadata': 'private'}

    async def request(self, agent='default', **fields):
        return await self.client.post(self.url, json={'session_id': self.session_id, 'agent': agent, **fields})

    async def test_owner_label_is_sanitized_and_exact_match_only(self):
        self.phone.contacts.return_value = {'items': [
            self.contact(kind='contact'), self.contact(ident='9123@chatroom'),
            self.contact(nickname='  测试\n群  '),
        ]}
        res = await self.request()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers['cache-control'], 'no-store')
        self.assertEqual(res.json(), {'name': '测试群'})
        self.open_store.assert_called_once_with('default', read_only=True)
        self.store.sessions.get.assert_called_once_with(self.session_id)
        self.store.close.assert_called_once_with()
        self.phone.contacts.assert_called_once_with(q=self.room, limit=200)
        self.assertEqual(self.phone.puts, [['admin'], ['admin', 'friend']])

    async def test_friend_session_requires_matching_profile_and_current_grant(self):
        friend = self.row('friend', 'alice')
        self.store.sessions.get.return_value = friend
        self.assertEqual((await self.request()).json(), {'name': None})
        self.assertEqual((await self.request('boss')).json(), {'name': None})
        self.phone.contacts.assert_not_called()
        self.assertEqual((await self.request('alice')).json(), {'name': '测试群'})
        self.open_store.assert_called_with('alice', read_only=True)
        self.access.revoke('friend')
        self.assertEqual((await self.request('alice')).json(), {'name': None})
        with patch.object(self.phone, 'contacts', self.grant_directory):
            self.access.bind('friend', 'alice')
        self.assertEqual((await self.request('alice')).json(), {'name': None})
        self.phone.contacts.assert_called_once()

    async def test_sessions_without_a_matching_native_group_origin_are_skipped(self):
        self.store.sessions.get.return_value = None
        self.assertEqual((await self.request()).json(), {'name': None})
        for fields in ({'session_id': 'other'}, {'chat_type': 'dm'}, {'hidden': True},
                       {'source': 'web'}, {'chat_id': 'unsafe/path@chatroom'},
                       {'user_id': 'unknown'}, {'thread_id': 'old'}, {'origin': None}):
            row = self.row()
            vars(row).update(fields)
            self.store.sessions.get.return_value = row
            with self.subTest(fields=fields):
                self.assertEqual((await self.request()).json(), {'name': None})
        for fields in ({'profile': 'alice'}, {'platform': 'web'}, {'chat_type': 'dm'},
                       {'chat_id': '999@chatroom'}, {'user_id': 'unknown'}, {'thread_id': 'old'}):
            row = self.row()
            row.origin.update(fields)
            self.store.sessions.get.return_value = row
            with self.subTest(origin=fields):
                self.assertEqual((await self.request()).json(), {'name': None})
        self.phone.contacts.assert_not_called()

    async def test_lookup_fallbacks_keep_a_generic_label_available(self):
        self.phone.contacts.return_value = {'items': [self.contact(nickname=self.room)]}
        self.assertEqual((await self.request()).json(), {'name': '备用群名'})
        for items in ([self.contact(ident='9123@chatroom')], [self.contact(nickname=' ', remark=self.room)]):
            self.phone.contacts.return_value = {'items': items}
            self.assertEqual((await self.request()).json(), {'name': None})
        self.phone.contacts.side_effect = PhoneError(503, 'private_state')
        self.assertEqual((await self.request()).json(), {'name': None})
        self.store.sessions.get.side_effect = PersistenceError('private_state')
        self.store.close.reset_mock()
        self.assertEqual((await self.request()).json(), {'name': None})
        self.store.close.assert_called_once_with()

    async def test_revocation_or_pairing_change_during_lookup_discards_label(self):
        self.store.sessions.get.return_value = self.row('friend', 'alice')

        def revoked(**_kwargs):
            self.access.revoke('friend')
            return {'items': [self.contact()]}

        self.phone.contacts.side_effect = revoked
        self.assertEqual((await self.request('alice')).json(), {'name': None})
        self.store.sessions.get.return_value = self.row()
        self.phone.contacts.side_effect = None
        self.phone._active.side_effect = [True, False]
        self.assertEqual((await self.request()).json(), {'name': None})

    async def test_invalid_requests_cannot_lookup_arbitrary_ids(self):
        payload = {'session_id': self.session_id, 'agent': 'default'}
        for url in ('/session-room', self.url + '&profile=default', '/session-room?profile=alice',
                    self.url + '&room=anything'):
            self.assertEqual((await self.client.post(url, json=payload)).status_code, 403)
        self.assertEqual((await self.client.post(self.url, json=payload,
                                                 headers={'Sec-Fetch-Site': 'cross-site'})).status_code, 403)
        for fields in ({'room': self.room}, {'session_id': self.room}, {'agent': '../default'},
                       {'session_id': True}, {'session_id': 'x' * 161}):
            self.assertEqual((await self.request(**fields)).status_code, 400)
        self.assertEqual((await self.client.post(self.url, content='{}')).status_code, 415)
        duplicate = '{"session_id":"first","session_id":"second","agent":"default"}'
        self.assertEqual((await self.client.post(self.url, headers={'Content-Type': 'application/json'},
                                                 content=duplicate)).status_code, 400)
        self.constructor.assert_not_called()
        self.open_store.assert_not_called()
        self.phone.contacts.assert_not_called()
