"""Room authority, speaker boundaries and private owner commands. Synthetic users only."""
import hashlib
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_access import Phone, Profiles, event
from wechat_native.core.access import Access, AccessError
from wechat_native.core.phone import PhoneError
from wechat_native.core.pump import _inbound
from wechat_native.hermes import favorites, proactive


ROOM = '123@chatroom'
OTHER = '456@chatroom'


def question(sender='admin', room=ROOM, **kwargs):
    kwargs.setdefault('room_grant', True)
    return event(sender, group=True, conversation={'type': 'room', 'id': room}, **kwargs)


class RoomPhone(Phone):
    def __init__(self):
        super().__init__()
        self.changes = []

    def contacts(self, q, cursor, limit):
        if q in (ROOM, OTHER):
            if not cursor:
                return dict(items=[dict(target=dict(type='room', id='wrong@chatroom'), nickname=q)],
                            next_cursor='next')
            return dict(items=[dict(target=dict(type='room', id=q), nickname='星河')])
        return super().contacts(q, cursor, limit)

    def members(self, room, limit):
        return dict(items=[dict(target=dict(type='contact', id='speaker'))] if room == 'unsaved@chatroom' else [])

    def require_capability(self, kind, direction):
        assert (kind, direction) == ('room_grants', 'receive')
        return {'enabled': True}

    def replace_people(self, people, *, rooms=None):
        self.changes.append((people, rooms))
        super().replace_people(people, rooms=rooms)


class RoomProfiles(Profiles):
    def __init__(self, root):
        super().__init__()
        self.root, self.models, self.projects = root, {}, {}

    def path(self, name):
        return self.root / name

    def create_group(self, name, model='', *, display=''):
        self.create(name)
        self.models[name] = model or 'inexpensive'

    def retire_group(self, name, identity):
        if self.ids.get(name) != identity:
            raise AccessError("changed")
        del self.ids[name]

    def ensure_group_project(self, name, room, display):
        self.projects[name] = room, display

    def check_group(self, name):
        if name == 'default' or name not in self.ids:
            raise AccessError('invalid')

    def group_model(self, name):
        return self.models.get(name, 'chat')

    def set_group_model(self, name, model):
        self.models[name] = model


class RoomGrants(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profiles, self.phone = RoomProfiles(self.root), RoomPhone()
        self.access = Access(self.root / 'grants.sqlite', self.phone, self.profiles)
        self.access.owner('admin')

    def command(self, text, sender='admin', **kwargs):
        msg = event(sender, text, **kwargs)
        return self.access.command(msg, self.access.route(msg))

    def test_retry_after_lost_phone_ack_reuses_only_the_reserved_profile(self):
        self.phone.lose_ack = True
        with self.assertRaises(AccessError):
            self.access.bind_room(ROOM)
        profile, = self.profiles.models
        self.phone.lose_ack = False
        self.assertEqual(self.access.bind_room(ROOM), profile)
        self.assertEqual(self.access.bind_room(ROOM), profile)
        self.assertEqual(len(self.profiles.models), 1)
        self.access.revoke_room(ROOM)
        self.assertNotEqual(self.access.bind_room(ROOM), profile)

    def test_public_room_shadows_every_personal_grant_and_isolates_each_speaker(self):
        a = self.access
        a.bind('friend', 'alice')
        profile = a.bind_room(ROOM, model='cheap')
        self.assertTrue(profile.startswith('group-'))
        self.assertEqual(self.phone.changes[-1], (['admin', 'friend'], [ROOM]))
        self.assertEqual(a.state()['rooms'], [dict(room=ROOM, profile=profile, nickname='星河', model='cheap')])
        self.assertFalse(self.profiles.projects)
        self.assertTrue(a.is_group(profile))
        self.assertFalse(a.is_group('alice'))
        self.assertFalse(a.is_group('default'))
        self.assertEqual(a.bind_room(ROOM), profile)
        self.assertEqual(len(a.state()['bindings']), 1)
        tokens = set()
        for sender in ('admin', 'friend', 'stranger', 'stranger2'):
            msg = question(sender)
            token = a.route(msg)
            self.assertEqual(a.destination(msg, token), (profile, False))
            self.assertIsNone(a.route(msg, owner_only=True))
            self.assertIsNone(a.route(event(sender, group=True)))
            prefix = token.partition('.')[0]
            thread = 'room-' + hashlib.sha256(prefix.encode()).hexdigest()[:24]
            self.assertEqual(a.room_session_identity(profile, sender, ROOM), (sender, thread))
            self.assertIsNone(a.room_session_identity(profile, sender, OTHER))
            self.assertIsNone(a.room_session_identity('default', sender, ROOM))
            self.assertIsNone(a.room_session_identity('alice', sender, ROOM))
            self.assertNotIn(prefix, tokens)
            tokens.add(prefix)
            second = a.route(question(sender, text='follow-up', message_id='200'))
            self.assertEqual(second.partition('.')[0], prefix)
            self.assertNotEqual(second, token)
            with self.assertRaises(AccessError):
                a.destination(question(sender, text='edited'), token)
        for sender, expected in [('admin', ('default', True)), ('friend', ('alice', False))]:
            for msg in (event(sender), event(sender, group=True, conversation={'type': 'room', 'id': OTHER})):
                self.assertEqual(a.destination(msg, a.route(msg)), expected)
        for msg in (event('stranger'), event('stranger', group=True), question(room=OTHER),
                    question('stranger', room=OTHER), question('friend', room=OTHER)):
            self.assertIsNone(a.route(msg))
        a.revoke('friend')
        self.assertEqual(self.phone.changes[-1], (['admin'], [ROOM]))
        self.assertTrue(a.route(question('friend')))
        self.assertIsNone(a.route(event('friend')))

    def test_strict_same_message_native_trigger_and_group_owner_quote(self):
        a = self.access
        a.bind_room(ROOM, 'spare')
        plain = dict(native_mentions=[], mentions_self=False, mentions_verified=False)
        quoted = dict(message_id='99', kind='text', available=True, text='old bot reply')
        kwargs = dict(message_id='100', kind='quote', owner_bot_quote='99', quoted=quoted, **plain)
        msg = question(**kwargs)
        self.assertGreater(_inbound(msg), 0)
        self.assertEqual(a.destination(msg, a.route(msg)), ('spare', False))
        self.assertIsNone(a.route(question('stranger', **kwargs)))
        self.assertIsNone(a.route(event(group=True, **kwargs)))
        for kind in ('image', 'native_gif', 'file', 'video'):
            msg = question('stranger', kind='quote', message_id='100', quoted_media=True,
                           quoted={**quoted, 'kind': kind})
            self.assertTrue(a.route(msg))
            msg['data'].update(plain)
            self.assertIsNone(a.route(msg))
        for invalid in (question(**plain), question('stranger', **plain), question(mentions_self=False),
                        event(room_grant=True), question(room_grant=False), question(room_grant=1),
                        question(mentions_all=True), question(native_mentions=['all']), question(room_grant='true')):
            self.assertEqual(_inbound(invalid), 0)
            self.assertIsNone(a.route(invalid))

    def test_rebinding_retires_personal_and_public_work_across_restarts(self):
        a = self.access
        original = event(group=True)
        owner_token = a.route(original)
        a.bind_room(ROOM, 'spare')
        a.bind_room(OTHER, 'bob')
        msg, other = question(), question('stranger', OTHER)
        current, unaffected = a.route(msg), a.route(other)
        self.assertTrue(current and unaffected)
        with self.assertRaises(AccessError):
            a.destination(original, owner_token)
        with self.assertRaises(AccessError):
            a.bind_room(ROOM, 'alice', expected_profile='')
        a.bind_room(ROOM, 'alice', expected_profile='spare')
        self.assertEqual(self.phone.changes[-2:], [(['admin'], [OTHER]), (['admin'], [ROOM, OTHER])])
        self.assertIsNone(a.route(msg))
        self.assertEqual(a.route(other), unaffected)
        for edit in (lambda: a.revoke_room(ROOM, expected_profile='spare'),
                     lambda: a.room_model(ROOM, 'changed', expected_profile='spare'),
                     lambda: a.bind('friend', 'spare'), lambda: a.bind_room(OTHER, 'spare'),
                     lambda: a.bind_room(ROOM, 'default'), lambda: a.bind_room(ROOM, 'bob')):
            with self.assertRaises(AccessError):
                edit()
        a.revoke_room(ROOM, expected_profile='alice')
        a = Access(a.path, self.phone, self.profiles)
        self.assertIsNone(a.route(original))
        self.assertIsNone(a.route(msg))
        self.assertIsNone(a.route(question()))
        self.assertIsNone(a.route(event('stranger', group=True)))
        self.assertTrue(a.route(event(group=True), owner_only=True))
        a.bind_room(ROOM, 'spare')
        self.assertNotEqual(a.route(question()).partition('.')[0], current.partition('.')[0])
        self.assertEqual(a.route(other), unaffected)

    def test_no_personal_fallback_on_broken_identity_policy_or_disagreement(self):
        a = self.access
        a.bind_room(ROOM, 'spare')
        msg = question()
        self.assertTrue(a.route(msg))
        with patch.object(self.profiles, 'check_group', side_effect=AccessError('unsafe')):
            self.assertIsNone(a.route(msg))
            self.assertIsNone(a.route(event(group=True)))
        self.profiles.ids['spare'] = 'replaced'
        self.assertIsNone(a.route(msg))
        self.assertIsNone(a.route(event(group=True)))
        self.assertTrue(a.route(event()))
        with self.assertRaises(AccessError):
            a.room_model(ROOM, 'other')
        with self.assertRaisesRegex(AccessError, '清理待重试'):
            a.revoke_room(ROOM)
        self.assertEqual(self.profiles.ids['spare'], 'replaced')
        self.assertEqual(a.state()['rooms'], [])

    def test_lost_ack_and_offline_revocation_fail_closed_only_for_the_affected_room(self):
        a = self.access
        a.bind_room(OTHER, 'bob')
        self.phone.lose_ack = True
        with self.assertRaisesRegex(AccessError, '待同步'):
            a.bind_room(ROOM, 'spare')
        self.assertTrue(a.state()['sync_pending'])
        self.assertIsNone(a.route(question()))
        self.assertIsNone(a.route(event(group=True)))
        self.assertTrue(a.route(event()))
        self.assertTrue(a.route(question('friend', OTHER)))
        self.phone.lose_ack = False
        a = Access(a.path, self.phone, self.profiles)
        a.sync()
        self.assertEqual(self.phone.rooms, [OTHER])
        a.bind_room(ROOM, 'spare')
        self.phone.lose_ack = True
        with self.assertRaises(AccessError):
            a.revoke_room(ROOM)
        self.assertFalse(a.is_group('spare'))
        self.assertIsNone(a.route(question()))
        self.assertIsNone(a.route(event(group=True)))
        self.phone.lose_ack = False
        with patch.object(self.phone, 'require_capability', side_effect=AssertionError):
            a.restore_people()
            self.assertEqual(self.phone.rooms, [OTHER])
            self.assertTrue(a.route(event(group=True)))
            self.assertEqual(a.room_model(OTHER, 'cheap'), 'cheap')
            a.revoke_room(OTHER)
        self.assertEqual(self.phone.changes[-1], (['admin'], []))

    def test_owner_private_commands_require_full_room_and_fresh_capability(self):
        a = self.access
        a.bind('friend', 'alice')
        self.assertEqual(self.command('/群授权列表'), '暂无已授权群')
        self.assertEqual(self.command('/群授权 ' + ROOM, 'friend'), '')
        self.assertIn('管理员私聊', self.command('/群授权 ' + ROOM, group=True))
        for name in ('admin', 'unknown@chatroom', '星河', '../a@chatroom', 'bad\n@chatroom'):
            self.assertNotIn('已授权群 ', self.command('/群授权 ' + name))
        with patch.object(self.phone, 'require_capability', side_effect=PhoneError(422, 'unsupported_capability')):
            self.assertIn('更新', self.command('/群授权 ' + ROOM))
        self.assertFalse(self.profiles.projects)
        self.assertIn('group-', self.command('/群授权 ' + ROOM))
        self.assertIn('cheap', self.command('/群模型 ' + ROOM + ' cheap'))
        self.assertIn('星河', self.command('/群授权列表'))
        self.assertIn('cheap', self.command('/群授权列表'))
        self.assertNotIn('星河', self.command('/授权列表'))
        self.assertNotIn('alice', self.command('/群授权列表'))
        msg = question(text='/群撤销 ' + ROOM)
        self.assertEqual(a.command(msg, a.route(msg)), '')
        self.assertIn('已撤销', self.command('/群撤销 ' + ROOM))
        self.assertIn('spare', self.command('/群授权 unsaved@chatroom spare'))

    def test_room_approval_is_bound_to_active_group_profile_only(self):
        a = self.access
        a.bind_room(ROOM, 'spare')
        self.profiles.approve_mcp = Mock(return_value={'ready': True})
        approval = ('tg_channels', 'f' * 64, True)
        with self.assertRaises(AccessError):
            a.permissions('spare', approval=approval)
        for room, profile in [(ROOM, 'bob'), (OTHER, 'spare'), (ROOM, 'default')]:
            with self.assertRaises(AccessError):
                a.room_permissions(room, profile, approval=approval)
        self.profiles.approve_mcp.assert_not_called()
        a.room_permissions(ROOM, 'spare', approval=approval)
        self.profiles.approve_mcp.assert_called_once_with('spare', *approval, group=True)
        a.revoke_room(ROOM)
        with self.assertRaises(AccessError):
            a.room_permissions(ROOM, 'spare', approval=approval)

    def test_concurrent_contact_and_group_cannot_share_an_identity(self):
        a = self.access

        def claim(group):
            try:
                (a.bind_room if group else a.bind)(ROOM if group else 'friend', 'spare')
                return 1
            except AccessError:
                return 0

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sum(workers.map(claim, [False, True])), 1)
        state = a.state()
        self.assertEqual(len(state['rooms']) + len(state['bindings']), 1)

    def test_model_tool_resolves_registered_rooms_only_from_a_live_private_owner_ticket(self):
        a = self.access
        a.bind_room(ROOM, 'spare')
        a.bind_room(OTHER, 'bob')
        msg = event(text='帮我把星河的群智能体换成更便宜的模型')
        token = a.route(msg)
        thread = a.room_session_identity('default')[1]
        ticket = SimpleNamespace(token=token, owner=True, profile='default', event=msg, thread=thread)
        service = SimpleNamespace(phone=self.phone, access=a, route=a.route, profiles=self.profiles)
        adapter = SimpleNamespace(service=service, halt=threading.Event(), _tickets={msg['event_id']: ticket})
        env = dict(PLATFORM='wechat_native', USER_ID='admin', ACTOR_ID='admin', CHAT_ID='admin',
                   CHAT_TYPE='dm', THREAD_ID=thread, MESSAGE_ID=msg['event_id'], PROFILE='default')
        native = SimpleNamespace(is_delegated_child_context=lambda: False, fork_origin=lambda: False,
                                 get_hermes_home=lambda: self.profiles.path('default'),
                                 bound_session_env=lambda k: env.get(k.removeprefix('HERMES_SESSION_'), ''))
        self.enterContext(patch.dict(sys.modules, {'wechat_native.compat.native': native}))
        self.enterContext(patch.object(proactive.dispatch, 'owner_id', return_value='admin'))
        self.addCleanup(favorites.end_turn, favorites.begin_turn(adapter, ticket))
        _, actor = proactive._context()

        def ask(**params):
            return proactive._run(service, actor, dict(action='room_model', **params))

        self.assertEqual(len(ask()['items']), 2)
        self.assertEqual(ask(target='星河', model='cheap')['state'], 'choose')
        self.assertEqual(ask(model='cheap')['state'], 'failed')
        self.assertEqual(ask(target='default', model='cheap')['state'], 'failed')
        self.assertEqual(ask(target=ROOM, model='cheap')['state'], 'updated')
        self.assertEqual(ask(target='spare')['items'][0]['model'], 'cheap')
        for source in ('owner_room', 'webui', 'mcp', 'cron'):
            other = proactive.Actor(source, 'admin', thread, msg['event_id'], msg['binding'], lambda: True,
                                    room_id=ROOM if source == 'owner_room' else '')
            self.assertEqual(proactive._run(service, other, {'action': 'room_model'})['state'], 'denied')
        with patch.object(native, 'is_delegated_child_context', return_value=True):
            self.assertEqual(ask(target=ROOM, model='other')['state'], 'denied')
        with patch.object(a, 'room_profiles', side_effect=lambda: (adapter.halt.set(), a.state()['rooms'])[1]):
            self.assertEqual(ask(target=ROOM, model='late')['state'], 'denied')
        self.assertEqual(self.profiles.models, {'spare': 'cheap'})
