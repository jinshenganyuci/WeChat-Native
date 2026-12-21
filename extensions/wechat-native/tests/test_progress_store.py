"""Private, binding-scoped progress storage and dashboard API fixture."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
import httpx

from nas_modes import nas_file_modes
from test_access import BINDING
from wechat_native.dashboard import plugin_api
from wechat_native.progress_store import ProgressStore


OLD_KEY = '1' * 32
NEW_KEY = '2' * 32


class ProgressStorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = ProgressStore(self.root, BINDING)

    def test_default_snapshot_is_inert_and_settings_are_private(self):
        initial = self.store.snapshot()
        self.assertFalse(initial['typing_available'])
        self.assertEqual(initial['active'], [])
        self.assertEqual(initial['settings'], dict(dm_mode='smart', group_mode='simple', delay_seconds=10,
                         interval_seconds=30, show_stage=True, quote_groups=True, typing=True))
        self.assertEqual(list(self.root.iterdir()), [])
        settings = {**initial['settings'], 'dm_mode': 'off', 'delay_seconds': 20}
        with nas_file_modes():
            self.store.save(settings)
            self.store.touch(OLD_KEY, 'group', '正在思考', 1)
        peer = ProgressStore(self.root, BINDING)
        self.assertEqual(peer.read(), settings)
        for file in self.root.iterdir():
            self.assertEqual(file.stat().st_mode & 0o7777, 0o600, file.name)

    def test_settings_are_strict_and_unsafe_files_are_preserved(self):
        settings = self.store.read()
        for invalid in (dict(show_stage=1), dict(dm_mode='on'), dict(delay_seconds=2), dict(delay_seconds=3.0),
                        dict(interval_seconds=301), dict(account='should not persist')):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.save({**settings, **invalid})
        self.assertEqual(list(self.root.iterdir()), [])
        target = self.root / 'other.json'
        target.write_text('preserve')
        self.store._settings.symlink_to(target)
        with self.assertRaises(OSError):
            self.store.save(settings)
        self.assertTrue(self.store._settings.is_symlink())
        self.assertEqual(target.read_text(), 'preserve')

    def test_activity_and_settings_only_visible_to_the_exact_binding(self):
        with patch('wechat_native.progress_store.time.time', return_value=100):
            self.store.save({**self.store.read(), 'typing': False})
            self.store.touch(OLD_KEY, 'dm', '正在接收附件', 95)
            self.store.available(True)
            by_another_process = ProgressStore(self.root, BINDING).snapshot()
            next_generation = ProgressStore(self.root, {**BINDING, 'binding_epoch': 2}).snapshot()
        self.assertFalse(by_another_process['settings']['typing'])
        self.assertEqual(by_another_process['active'], [dict(chat_type='dm', stage='正在接收附件', elapsed_seconds=5)])
        self.assertTrue(by_another_process['typing_available'])
        self.assertTrue(next_generation['settings']['typing'])
        self.assertEqual(next_generation['active'], [])
        self.assertFalse(next_generation['typing_available'])

    def test_refresh_clear_and_prune_with_bounded_status_literals(self):
        with patch('wechat_native.progress_store.time.time', return_value=100) as now:
            self.store.touch(OLD_KEY, 'dm', '正在思考', 90)
            self.store.touch(NEW_KEY, 'group', '内部详情和口令不可显示', 97)
            self.store.available(True)
            snapshot = self.store.snapshot()
            self.assertEqual(snapshot['active'], [dict(chat_type='dm', stage='正在思考', elapsed_seconds=10),
                                                  dict(chat_type='group', stage='正在处理', elapsed_seconds=3)])
            self.assertNotIn('口令', self.store._activity.read_text())
            self.assertTrue(snapshot['typing_available'])
            now.return_value = 121
            self.store.touch(OLD_KEY, 'dm', '正在查询资料', 90)
            self.store.clear(NEW_KEY)
            self.assertEqual(self.store.snapshot()['active'], [dict(chat_type='dm', stage='正在查询资料',
                                                                   elapsed_seconds=31)])
            now.return_value = 161
            expired = self.store.snapshot()
            self.assertEqual(expired['active'], [])
            self.assertFalse(expired['typing_available'])
            self.assertEqual(json.loads(self.store._activity.read_text()), {'active': {}, 'typing_until': 0})


class ProgressDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = ProgressStore(self.root, BINDING)
        self.phone = Mock(binding=BINDING)
        self.phone._active.return_value = True
        self.pairing = self.enterContext(patch.object(plugin_api, 'pairing', return_value=(self.root, self.root, self.phone)))
        self.enabled = self.enterContext(patch.object(plugin_api, 'enabled', return_value=True))
        self.configured = self.enterContext(patch.object(plugin_api, 'configured', return_value=True))
        app = FastAPI()
        app.include_router(plugin_api.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')
        self.addAsyncCleanup(self.client.aclose)
        self.url = '/progress?profile=default'

    async def test_active_preview_setting_updates_and_no_phone_network(self):
        self.store.touch(OLD_KEY, 'dm', '正在思考', 1)
        self.store.available(True)
        read = await self.client.get(self.url)
        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(read.headers['cache-control'], 'no-store')
        snapshot = read.json()
        self.assertTrue(snapshot['typing_available'])
        self.assertEqual(snapshot['active'][0]['stage'], '正在思考')
        self.assertEqual(set(snapshot['active'][0]), {'chat_type', 'stage', 'elapsed_seconds'})
        self.assertNotIn(OLD_KEY, read.text)
        settings = {**snapshot['settings'], 'show_stage': False, 'group_mode': 'off'}
        save = await self.client.post(self.url, json=settings)
        self.assertEqual(save.status_code, 200, save.text)
        self.assertEqual(save.headers['cache-control'], 'no-store')
        self.assertEqual(self.store.read(), settings)
        self.assertEqual(save.json()['active'][0]['stage'], '正在处理')
        self.phone.status.assert_not_called()
        self.phone.contacts.assert_not_called()

    async def test_profile_origin_and_payload_filters(self):
        settings = self.store.read()
        for url, headers in [('/progress', {}), ('/progress?profile=friend', {}),
                             (self.url + '&profile=default', {}),
                             (self.url, {'sec-fetch-site': 'same-site'}),
                             (self.url, {'sec-fetch-site': 'cross-site'}),
                             (self.url, {'origin': 'http://other'})]:
            with self.subTest(url=url, headers=headers):
                self.assertEqual((await self.client.get(url, headers=headers)).status_code, 403)
                self.assertEqual((await self.client.post(url, headers=headers, json=settings)).status_code, 403)
        self.pairing.assert_not_called()
        for fields in ({'group_mode': 'stop'}, {'delay_seconds': True}, {'interval_seconds': 9}, {'typing': 0}):
            res = await self.client.post(self.url, json={**settings, **fields})
            self.assertEqual((res.status_code, res.json()), (400, {'detail': 'invalid_request'}))
        res = await self.client.post(self.url, content='true', headers={'content-type': 'text/plain'})
        self.assertEqual(res.status_code, 415)
        res = await self.client.post(self.url, content='{' + json.dumps(settings)[1:-1] + ',"typing":true}',
                                     headers={'content-type': 'application/json'})
        self.assertEqual(res.status_code, 400)
        self.pairing.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_disabled_unpaired_and_stale_bindings_are_rejected(self):
        self.enabled.return_value = False
        self.assertEqual((await self.client.get(self.url)).status_code, 404)
        self.enabled.return_value = True
        self.configured.return_value = False
        self.assertEqual((await self.client.get(self.url)).status_code, 503)
        self.configured.return_value = True
        self.phone._active.return_value = False
        res = await self.client.post(self.url, json=self.store.read())
        self.assertEqual((res.status_code, res.json()), (503, {'detail': 'progress_unavailable'}))
        self.assertEqual(list(self.root.iterdir()), [])
