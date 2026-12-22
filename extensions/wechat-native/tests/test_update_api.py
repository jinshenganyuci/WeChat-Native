"""Use the real dashboard routes without a network, device or installed package."""
import os
import unittest
from unittest.mock import call, patch

import httpx
from fastapi import FastAPI, HTTPException

from wechat_native.dashboard import plugin_api


PREFIX = '/api/plugins/wechat_native'
REVISION = '7e' * 20
CURRENT = {'current': '0.13.0', 'builtin': '0.13.0', 'running': '0.13.0', 'state': 'current'}
INSTALL = {'expected': CURRENT['current'], 'revision': REVISION}
ROLLBACK = {'expected': '0.13.1'}


def path(action, query='profile=default'):
    return f'{PREFIX}/updates/{action}?{query}'


class UpdateDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from _wn_dashboard import compat
        self.home = self.enterContext(patch.object(plugin_api.manager, 'owner_home'))
        self.native = self.enterContext(patch.object(compat, 'native', create=True))
        self.native.admitted_for_sensitive_route.return_value = True
        self.native.in_delegated_child.return_value = False
        self.native.fork_origin.return_value = None
        self.native.current_execution.return_value = None
        self.native.current_cron_execution.return_value = None
        self.native.viewer_turn.get.return_value = None
        self.native.bound_session_env.return_value = ''
        self.enterContext(patch.object(plugin_api, 'enabled', return_value=False))
        self.enterContext(patch.object(plugin_api, 'configured', return_value=False))
        self.service = self.enterContext(patch.object(plugin_api, 'Service'))
        self.update = self.enterContext(patch.object(plugin_api, '_update', return_value=CURRENT))
        app = FastAPI()
        app.include_router(plugin_api.router, prefix=PREFIX)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://test')
        self.addAsyncCleanup(self.client.aclose)

    def verify(self, response, status):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertNotIn('private-fixture', response.text)

    async def test_local_status_check_install_and_rollback_without_pairing(self):
        candidate = dict(CURRENT, state='available', available='0.13.1', revision=REVISION)
        staged = dict(CURRENT, state='pending', current='0.13.1', previous='0.13.0', restart_started=True)
        states = [CURRENT, candidate, staged, dict(CURRENT, state='rolled_back')]
        self.update.side_effect = states
        results = [
            await self.client.get(path('status')),
            await self.client.post(path('check'), json={}),
            await self.client.post(path('install'), json=INSTALL),
            await self.client.post(path('rollback'), json=ROLLBACK),
        ]
        for result, expected in zip(results, states):
            self.verify(result, 200)
            self.assertEqual(result.json(), expected)
        self.assertEqual(self.update.call_args_list, [
            call('status'), call('check'), call('install', **INSTALL), call('rollback', **ROLLBACK),
        ])
        self.service.assert_not_called()

    async def test_all_routes_require_owner_admission_before_read_or_write(self):
        for action, data in [('status', None), ('check', {}), ('install', INSTALL), ('rollback', ROLLBACK)]:
            async def send(query='profile=default', **kwargs):
                if data is None:
                    return await self.client.get(path(action, query), **kwargs)
                return await self.client.post(path(action, query), json=data, **kwargs)

            with self.subTest(action=action):
                for query in ('', 'profile=friend', 'profile=default&profile=default', 'profile=default&agent=other'):
                    self.verify(await send(query), 403)
                for headers in ({'Origin': 'https://other.invalid'}, {'Sec-Fetch-Site': 'cross-site'},
                                {'Sec-Fetch-Site': 'same-site'}):
                    self.verify(await send(headers=headers), 403)
                self.native.admitted_for_sensitive_route.return_value = False
                self.verify(await send(), 403)
                self.native.admitted_for_sensitive_route.return_value = True
        self.update.assert_not_called()

    async def test_agent_turns_and_children_cannot_install_code(self):
        async def denied():
            self.verify(await self.client.post(path('install'), json=INSTALL), 403)

        for identity in (self.native.in_delegated_child, self.native.fork_origin, self.native.current_execution,
                         self.native.current_cron_execution, self.native.viewer_turn.get):
            identity.return_value = object()
            await denied()
            identity.return_value = None
        self.native.in_delegated_child.assert_called_with(include_subprocesses=True)
        for key in ('HERMES_SESSION_PLATFORM', 'HERMES_SESSION_PROFILE', 'HERMES_CRON_SESSION', 'HERMES_KANBAN_TASK'):
            with patch.dict(os.environ, {key: 'other'}):
                await denied()
        self.home.side_effect = plugin_api.manager.Problem('forbidden')
        await denied()
        self.update.assert_not_called()

    async def test_json_only_and_no_get_side_effects(self):
        for action in ('check', 'install', 'rollback'):
            self.assertEqual((await self.client.get(path(action))).status_code, 405)
            self.verify(await self.client.post(path(action), content='{}'), 415)
            self.verify(await self.client.post(path(action), data={'action': 'install'}), 415)
        self.assertEqual((await self.client.post(path('status'), json={})).status_code, 405)
        self.update.assert_not_called()

    async def test_malformed_injected_or_missing_fields_rejected_before_worker(self):
        headers = {'Content-Type': 'application/json; charset=utf-8'}
        for malformed in ('', '[]', 'null', '{', ' ' * 1024 + '{}'):
            self.verify(await self.client.post(path('check'), content=malformed, headers=headers), 400)
        duplicate = '{"expected":"0.13.1","expected":"0.13.1"}'
        self.verify(await self.client.post(path('rollback'), content=duplicate, headers=headers), 400)
        for action, data in [('check', {'url': 'private-fixture'}), ('install', {}), ('rollback', {}),
                             ('install', {'expected': '0.13.0'}), ('install', {'revision': REVISION}),
                             ('install', dict(INSTALL, revision=False)), ('install', dict(INSTALL, expected=1)),
                             ('install', dict(INSTALL, url='private-fixture')),
                             ('rollback', dict(ROLLBACK, revision=REVISION)), ('rollback', {'expected': None})]:
            with self.subTest(action=action, data=data):
                self.verify(await self.client.post(path(action), json=data), 400)
        self.update.assert_not_called()

    async def test_only_immutable_revisions_and_numeric_versions_enter_the_worker(self):
        for revision in ('', 'main', REVISION[:12], REVISION.upper(), REVISION + '\n', '../private-fixture'):
            result = await self.client.post(path('install'), json=dict(INSTALL, revision=revision))
            self.verify(result, 400)
        for version in ('', 'latest', '0.13', 'v0.13.0', '../private-fixture', '0.13.0\n'):
            for action, data in [('install', INSTALL), ('rollback', ROLLBACK)]:
                result = await self.client.post(path(action), json=dict(data, expected=version))
                self.verify(result, 400)
        self.update.assert_not_called()

    async def test_stale_change_and_internal_errors_are_never_replayed(self):
        self.update.side_effect = [
            HTTPException(409, '当前版本已变化。', headers={'Cache-Control': 'no-store'}),
            RuntimeError('private-fixture'),
        ]
        stale = await self.client.post(path('install'), json=INSTALL)
        self.verify(stale, 409)
        self.assertEqual(stale.json()['detail'], '当前版本已变化。')
        self.verify(await self.client.post(path('rollback'), json=ROLLBACK), 503)
        self.assertEqual(self.update.call_args_list, [call('install', **INSTALL), call('rollback', **ROLLBACK)])


@unittest.skipUnless(os.getenv('WECHAT_NATIVE_TEST_HERMES') == '1', 'requires isolated Hermes')
class UpdateHostedAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_profile_is_not_a_credential_and_admission_is_per_request(self):
        from hermes_cli.plugin_host_http_auth import with_hosted_admission

        app = FastAPI()
        app.include_router(plugin_api.router, prefix=PREFIX)
        with (patch.object(plugin_api.manager, 'owner_home'),
              patch.object(plugin_api, '_update', return_value=CURRENT) as update):
            for admitted, expected in ((False, 403), (True, 200), (False, 403)):
                transport = httpx.ASGITransport(app=with_hosted_admission(app, admitted))
                async with httpx.AsyncClient(transport=transport, base_url='https://test') as client:
                    result = await client.post(path('rollback'), json=ROLLBACK)
                self.assertEqual(result.status_code, expected, result.text)
            update.assert_called_once_with('rollback', **ROLLBACK)
