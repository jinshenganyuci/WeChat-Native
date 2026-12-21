"""Dedicated owner stdio capability. No SDK, real phone or host data required."""
from contextvars import ContextVar
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from wechat_native import compat
from wechat_native.hermes import favorites, mcp_auth, mcp_server


class OwnerClientTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        device = root / 'device'
        device.mkdir(mode=0o700)
        self.grant = ('wxid_test', 'grant-v1')
        binding = dict(ledger_id='test', installation_id='fixture', account_id='demo', binding_epoch=1)
        self.phone = SimpleNamespace(binding=binding, enrollment=None, _active=lambda: True)
        self.service = SimpleNamespace(root=root, phone=self.phone,
                                       access=SimpleNamespace(room_session_identity=lambda profile: self.grant))
        self.binding = device / 'binding.json'
        self.binding.write_text(json.dumps(binding))
        self.binding.chmod(0o600)
        self.key = device / 'delivery.key'
        self.key.write_text(os.urandom(32).hex())
        self.key.chmod(0o600)
        self.record = root / 'mcp-owner.json'
        self.session = {}
        self.host = SimpleNamespace(in_delegated_child=lambda **kw: False, fork_origin=lambda: '',
                                    current_execution=lambda: None, current_cron_execution=lambda: None,
                                    viewer_turn=ContextVar('owner_client_turn', default=None),
                                    bound_session_env=lambda name: self.session.get(name, ''))
        for mocked in (patch.dict(os.environ, WN_DEVICE=str(device), WN_MCP_ENABLED='1', clear=True),
                       patch.object(compat, 'native', self.host, create=True),
                       patch.object(mcp_auth.dispatch, 'owner_id', return_value=self.grant[0]),
                       patch.object(mcp_auth.activation, 'enabled', return_value=True)):
            mocked.start()
            self.addCleanup(mocked.stop)

    def issue(self):
        original = mcp_auth.snapshot(self.service)
        return mcp_auth.snapshot(self.service, action='issue', binding_token=original['binding_token'])

    def rejected(self, token):
        with self.assertRaises(mcp_auth.Unauthorized):
            mcp_auth.authenticate(self.service, token)

    def test_issue_rotate_revoke_stale_ui_and_inflight_recheck(self):
        initial = mcp_auth.snapshot(self.service)
        self.assertFalse(initial['enabled'])
        self.assertFalse(self.record.exists())
        self.rejected(initial['binding_token'])
        first = self.issue()
        self.assertTrue(first['enabled'])
        token = first['token']
        owner, live = mcp_auth.authenticate(self.service, token)
        self.assertEqual(owner, self.grant[0])
        self.assertTrue(live())
        self.assertEqual(0o600, self.record.stat().st_mode & 0o777)
        row = self.record.read_text()
        self.assertNotIn(token, row)
        self.assertNotIn(self.key.read_text(), row)
        status = mcp_auth.snapshot(self.service)
        self.assertEqual(status, {k: v for k, v in first.items() if k != 'token'})
        for wrong in (None, token[:-1], token + '0', os.urandom(32).hex(), self.key.read_text(),
                      first['binding_token'], json.loads(row)['verifier']):
            self.rejected(wrong)
        next_issue = self.issue()
        self.assertFalse(live())
        self.rejected(token)
        for action in ('revoke', 'issue'):
            with self.assertRaises(mcp_auth.PolicyError):
                mcp_auth.snapshot(self.service, action=action, binding_token=first['binding_token'])
        _, current = mcp_auth.authenticate(self.service, next_issue['token'])
        self.assertTrue(current())
        revoked = mcp_auth.snapshot(self.service, action='revoke', binding_token=next_issue['binding_token'])
        self.assertFalse(revoked['enabled'])
        self.assertNotIn('token', revoked)
        self.assertFalse(current())
        self.rejected(next_issue['token'])

    def test_grant_binding_generation_key_and_activation_changes(self):
        def change_and_check(change):
            grant = self.issue()
            _, live = mcp_auth.authenticate(self.service, grant['token'])
            self.assertTrue(live())
            change()
            self.assertFalse(live())
            self.rejected(grant['token'])
            self.assertFalse(mcp_auth.snapshot(self.service)['enabled'])
            with self.assertRaises(mcp_auth.PolicyError):
                mcp_auth.snapshot(self.service, action='issue', binding_token=grant['binding_token'])

        def rebind():
            self.phone.binding['binding_epoch'] += 1
            self.binding.write_text(json.dumps(self.phone.binding))

        change_and_check(lambda: setattr(self, 'grant', ('wxid_test', 'grant-v2')))
        change_and_check(rebind)
        change_and_check(lambda: self.key.write_text(os.urandom(32).hex()))
        self.phone.enrollment = dict(binding=self.phone.binding.copy(), generation='1' * 32)
        change_and_check(lambda: self.phone.enrollment.update(generation='2' * 32))
        _, live = mcp_auth.authenticate(self.service, self.issue()['token'])
        with patch.object(mcp_auth.activation, 'enabled', return_value=False):
            self.assertFalse(live())
        self.phone._active = lambda: False
        self.assertFalse(live())
        with self.assertRaises(mcp_auth.PolicyError):
            mcp_auth.snapshot(self.service)

    def test_inherited_token_is_never_a_chat_child_fork_or_cron_authority(self):
        token = self.issue()['token']
        _, live = mcp_auth.authenticate(self.service, token)

        def denied():
            self.rejected(token)
            self.assertFalse(live())

        self.assertTrue(live())
        for key, value in (('HERMES_SESSION_PROFILE', 'other'), ('HERMES_SESSION_PLATFORM', 'wechat_native'),
                           ('HERMES_SESSION_CHAT_TYPE', 'group'), ('HERMES_SESSION_USER_ID', 'friend'),
                           ('HERMES_SESSION_ACTOR_ID', 'helper'), ('HERMES_SESSION_CHAT_ID', '120@chatroom'),
                           ('HERMES_CRON_SESSION', '1')):
            with self.subTest(key=key):
                with patch.dict(self.session, {key: value}):
                    denied()
                with patch.dict(os.environ, {key: value}):
                    denied()
        with patch.dict(os.environ, HERMES_KANBAN_TASK='job'):
            denied()
        for name in ('in_delegated_child', 'fork_origin', 'current_execution', 'current_cron_execution'):
            with self.subTest(context=name), patch.object(self.host, name, return_value=True):
                denied()
        for var in (favorites._SCOPE, self.host.viewer_turn):
            reset = var.set(object())
            try:
                denied()
            finally:
                var.reset(reset)
        self.assertTrue(live())

    def test_unsafe_or_corrupt_verifier_fails_closed(self):
        _, live = mcp_auth.authenticate(self.service, self.issue()['token'])
        self.record.chmod(0o644)
        self.assertFalse(live())
        self.record.chmod(0o600)
        self.assertTrue(live())
        target = self.record.with_suffix('.bak')
        self.record.rename(target)
        self.record.symlink_to(target)
        self.assertFalse(live())
        self.record.unlink()
        self.record.write_text('{}')
        self.record.chmod(0o600)
        with self.assertRaises(mcp_auth.PolicyError):
            mcp_auth.snapshot(self.service)
        self.assertFalse(live())

    def test_retry_scope_uses_rpc_identity_or_explicit_key_never_text(self):
        from wechat_native.hermes import proactive, service

        token = self.issue()['token']

        def invoke(connection, rpc_id, **extra):
            payload = dict(target='星河', text='发布', **extra)
            result = mcp_server._stdio_call(token, connection, rpc_id, mcp_server._TOOLS['send'], payload)
            self.assertNotIn(token, str(result))
            return result['turn']

        def capture(svc, actor, args):
            actor.guard(svc)
            return dict(turn=actor.turn, args=args)

        with patch.object(service, 'Service', return_value=self.service), patch.object(proactive, '_run', capture):
            first = invoke('a', 1)
            self.assertEqual(first, invoke('a', 1))
            self.assertNotEqual(first, invoke('a', 2))
            self.assertNotEqual(first, invoke('b', 1))
            retry = invoke('a', 7, request_id='report')
            self.assertEqual(retry, invoke('b', 8, request_id='report'))
            self.assertNotEqual(retry, invoke('a', 7, request_id='new report'))
