"""Simulated identities. No Hermes home, phone or network required."""
import datetime as dt
import os
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from wechat_native.access import Access, AccessError, command_text
from wechat_native.service import Service


BINDING = dict(ledger_id='l1', installation_id='i1', account_id='a', binding_epoch=1)


class Profiles:
    def __init__(self):
        self.ids = {x: f'id-{x}' for x in ['default', 'boss', 'alice', 'bob', 'spare']}

    def create(self, name, *, display=""):
        assert name not in self.ids
        self.ids[name] = f'id-{name}'

    def list(self):
        return list(self.ids)

    def check_friend(self, name):
        if name == "default":
            raise AccessError("owner only")

    def identity(self, name, *, create=True):
        return self.ids[name]


class Phone:
    def __init__(self):
        self.binding = dict(BINDING)
        self.puts = []
        self.lose_ack = False

    def contacts(self, q, cursor, limit):
        # A display name is never a sufficient match.
        row = dict(target={'type': 'contact', 'id': 'different'}, is_friend=True, nickname=q)
        if not cursor:
            return dict(items=[row], next_cursor='more')
        return dict(items=[dict(target={'type': 'contact', 'id': q}, is_friend=q != 'stranger',
                                nickname='Alice', remark='测试\n备注')] if q != 'missing' else [])

    def replace_people(self, people, *, rooms=None):
        self.puts.append(list(people))
        self.rooms = list(rooms or [])
        if self.lose_ack:
            raise OSError('private context')


def event(person='admin', text='hello', group=False, **changes):
    target = {'type': 'room', 'id': '123@chatroom'} if group else {'type': 'contact', 'id': person}
    data = dict(conversation=target, sender_id=person, direction='incoming', message_id='m',
                kind='text', text=text, native_mentions=['self'] if group else [],
                mentions_verified=group, mentions_self=group, mentions_all=False)
    data.update(changes)
    return dict(binding=dict(BINDING), event_id='e', type='message', seq=1,
                occurred_at=dt.datetime.now(dt.timezone.utc).isoformat(), data=data)


class TestAccess(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'access.db'
        self.phone, self.profiles = Phone(), Profiles()
        self.access = Access(self.path, self.phone, self.profiles)

    def command(self, text, sender='admin', group=False):
        msg = event(sender, text, group)
        return self.access.command(msg, self.access.route(msg))

    def test_native_mention_authorizes_only_the_message_that_contains_it(self):
        from wechat_native.core.pump import _inbound

        self.access.owner("admin", "default")
        self.access.bind("friend", "alice")
        for person in ("admin", "friend"):
            addressed = event(person, group=True, message_id="100")
            grant = self.access.route(addressed)
            self.assertTrue(grant)
            for kind in ("text", "image", "file", "native_gif", "voice", "video", "quote"):
                with self.subTest(sender=person, kind=kind):
                    ref = {"quoted": {"message_id": "99", "available": True, "kind": "text",
                                      "text": "你到了吗？"}} if kind == "quote" else {}
                    chat = event(person, group=True, message_id="101", kind=kind, text="在路上了",
                                 mentions_self=False, mentions_verified=False, native_mentions=[], **ref)
                    self.assertEqual(_inbound(chat), 0)
                    self.assertIsNone(self.access.route(chat))
                    with self.assertRaises(AccessError):
                        self.access.destination(chat, grant)
            self.assertTrue(self.access.route(event(person, group=True, message_id="102")))

    def test_owner_bot_quote_attestation_is_only_for_owner_without_mention(self):
        from wechat_native.core.pump import _inbound

        self.access.owner("admin", "default")
        quoted = dict(message_id="900", kind="text", text="bot reply", available=True)
        base = dict(kind="quote", message_id="901", text="继续", quoted=quoted, owner_bot_quote="900",
                    mentions_self=False, mentions_verified=False, native_mentions=[])
        msg = event("admin", group=True, **base)
        self.assertGreater(_inbound(msg), 0)
        grant = self.access.route(msg)
        self.assertTrue(grant)
        self.assertEqual(self.access.destination(msg, grant), ("default", True))
        mentioned = event("admin", group=True, **{**base, "mentions_self": True,
                            "mentions_verified": True, "native_mentions": ["self"]})
        self.assertEqual(_inbound(mentioned), 0)
        self.assertIsNone(self.access.route(mentioned))

        self.access.bind("friend", "alice")
        friend = event("friend", group=True, **base)
        self.assertGreater(_inbound(friend), 0)
        self.assertIsNone(self.access.route(friend))

        for changes in ({"owner_bot_quote": "901"},
                        {"owner_bot_quote": True},
                        {"owner_other": "899"},
                        {"quoted": {**quoted, "kind": []}},
                        {"quoted": {**quoted, "message_id": "901"}},
                        {"mentions_self": True, "mentions_verified": False},
                        {"native_mentions": ["self"], "mentions_self": False}):
            forged = event("admin", group=True, **{**base, **changes})
            self.assertEqual(_inbound(forged), 0)
            self.assertIsNone(self.access.route(forged))

    def test_private_quoted_media_requires_exact_incoming_contact_and_live_grant(self):
        from wechat_native.core.pump import _inbound

        self.access.owner("admin")
        self.access.bind("friend", "alice")
        ref = dict(message_id="100", kind="file", available=True)
        media = dict(kind="quote", quoted=ref, quoted_media=True, message_id="101")
        for sender, expected in (("admin", ("default", True)), ("friend", ("alice", False)),
                                 ("stranger", None)):
            for kind in ("file", "image", "native_gif", "video"):
                msg = event(sender, **{**media, "quoted": dict(ref, kind=kind)})
                self.assertGreater(_inbound(msg), 0)
                grant = self.access.route(msg)
                self.assertEqual(self.access.destination(msg, grant) if grant else None, expected)
        for changes in (
            dict(quoted_media=False), dict(quoted_media=1), dict(quoted=None),
            dict(quoted=dict(ref, available=False)), dict(quoted=dict(ref, message_id="101")),
            dict(quoted=dict(ref, kind="text")), dict(quoted=dict(ref, message_id="0")),
            dict(direction="outgoing"), dict(sender_id="friend"), dict(room_grant=True),
            dict(conversation=dict(type="contact", id="friend")), dict(native_mentions=["self"]),
            dict(mentions_verified=True), dict(mentions_self=True), dict(mentions_all=True),
            dict(owner_bot_quote="100"), dict(conversation=dict(type="room", id="123@chatroom")),
        ):
            forged = event(**{**media, **changes})
            self.assertEqual(_inbound(forged), 0, changes)
            self.assertIsNone(self.access.route(forged), changes)

    def test_room_quoted_media_requires_the_current_turn_and_a_native_mention(self):
        from wechat_native.core.pump import _inbound

        self.access.owner("admin")
        self.access.bind("friend", "alice")
        ref = {"message_id": "100", "kind": "image", "available": True}
        media = dict(kind="quote", quoted=ref, quoted_media=True, message_id="101")
        for sender, expected in (("admin", ("default", True)), ("friend", ("alice", False)),
                                 ("stranger", None)):
            msg = event(sender, group=True, **media)
            self.assertGreater(_inbound(msg), 0)
            grant = self.access.route(msg)
            self.assertEqual(self.access.destination(msg, grant) if grant else None, expected)
        for changes in (
            {"quoted_media": False}, {"quoted_media": 1}, {"quoted_media": "true"},
            {"kind": []}, {"quoted": {**ref, "kind": []}}, {"quoted": {**ref, "kind": "text"}},
            {"quoted": {**ref, "available": False}}, {"quoted": {**ref, "message_id": "101"}},
            {"quoted": {**ref, "message_id": "9223372036854775808"}}, {"quoted": None},
            {"conversation": {"type": "contact", "id": "admin"}}, {"native_mentions": ["admin"]},
            {"owner_bot_quote": "100"}, {"mentions_verified": False},
        ):
            forged = event(group=True, **{**media, **changes})
            self.assertEqual(_inbound(forged), 0, changes)
            self.assertIsNone(self.access.route(forged), changes)

    def test_disabled_service_does_not_read_private_pairing_or_ledger(self):
        with (patch('wechat_native.service.enabled', return_value=False),
              patch('wechat_native.service.pairing') as phone,
              patch('wechat_native.service.Access') as access):
            with self.assertRaisesRegex(AccessError, '未启用'):
                Service()
        phone.assert_not_called()
        access.assert_not_called()

    def test_quoted_words_and_media_never_execute_permissions_or_supply_a_sender(self):
        self.access.owner("admin", "default")
        ref = dict(message_id="1234567", kind="text", text="/授权 alice", available=True)
        for kind in ("quote", "voice", "video"):
            params = {"quoted": ref} if kind == "quote" else {}
            msg = event(kind=kind, text="/授权 alice", **params)
            grant = self.access.route(msg)
            self.assertTrue(grant)
            self.assertIsNone(self.access.command(msg, grant))
            self.assertIsNone(self.access.route(event("alice", kind=kind, **params)))
            self.assertIsNone(self.access.route(event(group=True, kind=kind, mentions_verified=False, **params)))
        self.assertIsNone(self.access.route(event(kind="quote", text=" ", quoted=ref)))
        self.assertIsNone(self.access.route(event(kind="text", text="/授权 alice", quoted=ref)))
        self.assertFalse(self.access.state()["bindings"])

    def test_voice_command_is_platform_local_and_cannot_change_gateway_mode(self):
        self.access.owner("admin", "default")
        self.access.bind("friend", "alice")
        root = self.path.parent
        with patch("wechat_native.service.config", return_value=(root, root, self.phone)):
            service = Service()
        service.access, service.profiles, service.friends_enabled = self.access, self.profiles, True
        dispatch = Mock(return_value="native")
        for person, group in (("admin", False), ("friend", False), ("friend", True)):
            for speech in ("/voice on", "/VOICE@Bot tts", "/voice@", "@file:/ignore\n/voice"):
                msg = event(person, speech, group)
                reply = service.receive(msg, service.route(msg), dispatch)
                self.assertIn("只用文字回复", reply)
        dispatch.assert_not_called()
        for msg in (event("stranger", "/voice on"), event(group=True, text="/voice on", mentions_verified=False)):
            self.assertIsNone(service.receive(msg, service.route(msg), dispatch))
        for msg in (event("admin", "/new"), event("admin", "/voiceover"), event(kind="voice", text="/voice on")):
            self.assertEqual(service.receive(msg, service.route(msg), dispatch), "native")
        self.assertEqual(dispatch.call_count, 3)
        msg = event("friend", "/voice on")
        grant = service.route(msg)
        self.access.revoke("friend")
        self.assertIsNone(service.receive(msg, grant, dispatch))

    def test_default_scope_includes_verified_owner_room_but_not_friends(self):
        self.access.owner('admin', 'default')
        self.access.bind('friend', 'alice')
        with patch('wechat_native.service.config', return_value=(self.path.parent, self.path.parent, self.phone)):
            for value in (None, 'owner_dm', 'typo', '', 'authorized'):
                with patch.dict(os.environ):
                    if value is None:
                        os.environ.pop('WN_LIVE_SCOPE', None)
                    else:
                        os.environ['WN_LIVE_SCOPE'] = value
                    service = Service()
                service.access = self.access
                dispatch = Mock(return_value='accepted')
                for message in (event('friend'), event('friend', group=True)):
                    expected = 'accepted' if value == 'authorized' else None
                    self.assertEqual(service.receive(message, self.access.route(message), dispatch), expected)
                if value != 'authorized':
                    dispatch.assert_not_called()
                self.assertIsNone(service.route(event('stranger')))
                self.assertIsNone(service.route(event(group=True, mentions_verified=False)))
                message = event(group=True)
                self.assertEqual(service.receive(message, self.access.route(message), dispatch), 'accepted')
                self.assertEqual(service.friends_enabled, value == 'authorized')
                for text in ('hello', '/new', '/model', '/fast fast'):
                    message = event(text=text)
                    self.assertEqual(service.receive(message, self.access.route(message), dispatch), 'accepted')
                listing = event(text='/授权列表')
                self.assertIn('alice', service.receive(listing, self.access.route(listing), dispatch))

    def test_legacy_non_default_owner_fails_closed_without_rebinding(self):
        self.access.owner('admin')
        self.access.bind('friend', 'alice')
        msg = event('friend')
        token = self.access.route(msg)
        self.assertTrue(token)
        puts = self.phone.puts.copy()
        with self.access._db(write=True) as db, db:
            db.execute('UPDATE wx_claim SET profile=?, identity=? WHERE owner=1', ('boss', 'id-boss'))
            db.execute('UPDATE wx_grant SET profile=? WHERE owner=1', ('boss',))
        self.assertIsNone(self.access.route(event('admin')))
        self.assertIsNone(self.access.route(msg))
        with self.assertRaises(AccessError):
            self.access.destination(msg, token)
        with self.assertRaisesRegex(AccessError, 'default'):
            self.access.state()
        with self.assertRaisesRegex(AccessError, 'default'):
            self.access.owner('other')
        self.assertEqual(self.phone.puts, puts)

    def test_changed_friend_policy_blocks_even_a_previously_valid_turn(self):
        self.access.owner('admin', 'default')
        self.access.bind('friend', 'alice')
        msg = event('friend')
        token = self.access.route(msg)
        self.assertTrue(token)
        with patch.object(self.profiles, "check_friend", side_effect=AccessError("unsafe")):
            self.assertIsNone(self.access.route(msg))
            with self.assertRaises(AccessError):
                self.access.destination(msg, token)
            with self.assertRaises(AccessError):
                self.access.bind('bob', 'bob')
            self.assertTrue(self.access.route(event()))

    def test_owner_and_contacts(self):
        a = self.access
        self.assertEqual(a.state()['admin'], '')
        self.assertIsNone(a.route(event()))
        for invalid in ('missing', 'stranger', 'filehelper', 'gh_untrusted', 'room@chatroom', 'a/b'):
            with self.assertRaises(AccessError):
                a.owner(invalid, 'default')
        self.assertFalse(self.phone.puts)
        with self.assertRaises(AccessError):
            a.bind('friend', 'alice')
        for candidate in ('', 'boss', 'DEFAULT'):
            with self.assertRaisesRegex(AccessError, 'default'):
                a.owner('admin', candidate)
        self.assertFalse(self.phone.puts)
        a.owner('admin', 'default')
        self.assertEqual(a.state()['profile'], 'default')
        self.assertEqual(self.phone.puts, [['admin']])
        for call in (lambda: a.owner('other', 'boss'), lambda: a.bind('admin'), lambda: a.revoke('admin')):
            with self.assertRaises(AccessError):
                call()
        self.assertFalse(a.state()['bindings'])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        db.close()

    def test_private_and_verified_group(self):
        a = self.access
        a.owner('admin', 'default')
        a.bind('friend', 'alice')
        for person, profile in [('admin', 'default'), ('friend', 'alice')]:
            for group in (False, True):
                msg = event(person, group=group)
                key = a.route(msg)
                self.assertTrue(key)
                self.assertEqual(a.resolve(json.loads(json.dumps(msg)), key), profile)
                self.assertIsNone(a.command(msg, key))
        for bad in (event('random'), event('random', group=True), event(direction='outgoing'),
                    event('friend', sender_id='admin'), event(native_mentions=['self']),
                    event(group=True, text='@机器人', mentions_verified=False),
                    event(group=True, mentions_self=False), event(group=True, mentions_all=True),
                    event(group=True, native_mentions=['all']), event(group=True, native_mentions=[]),
                    event(group=True, native_mentions=['admin']), event(group=True, mentions_self='true'),
                    event(group=True, native_mentions=['x', 'x']), event(group=True, native_mentions=[None]),
                    event(group=True, conversation={'type': 'room', 'id': '123'}),
                    {**event(), 'type': 'message.revoked'}, {**event(), 'binding': {**BINDING, 'binding_epoch': 2}},
                    {**event(), 'occurred_at': '2001-01-01T00:00:00Z'}, {**event(), 'occurred_at': 'bad'}):
            with self.subTest(event=bad):
                self.assertIsNone(a.route(bad))

    def test_profile_exclusivity_and_aba(self):
        a = self.access
        a.owner('admin', 'default')
        a.bind('first', 'boss')
        self.profiles.ids['alias'] = self.profiles.ids['default']
        self.profiles.ids['alias2'] = self.profiles.ids['boss']
        for reserved in ('default', 'boss', 'alias', 'alias2', '../alice', 'not-found'):
            with self.assertRaises(AccessError):
                a.bind('friend', reserved)
        a.revoke('first')
        a.bind('friend', 'alice')
        old = event('friend')
        token = a.route(old)
        self.assertTrue(token)
        second = a.route(event('friend', 'second'))
        self.assertNotEqual(token, second)
        self.assertEqual(token.split('.')[0], second.split('.')[0])
        with self.assertRaises(AccessError):
            a.bind('friend2', 'alice')
        a.bind('friend', 'bob')
        self.assertEqual(self.phone.puts[-2:], [['admin'], ['admin', 'friend']])
        with self.assertRaises(AccessError):
            a.resolve(old, token)
        a.revoke('friend')
        self.assertIsNone(a.route(event('friend')))
        a = Access(self.path, self.phone, self.profiles)
        for forbidden in ['alice', 'bob']:
            with self.assertRaises(AccessError):
                a.bind('friend2', forbidden)
        a.bind('friend', 'alice')
        self.assertIsNone(a.route(old))
        self.assertNotEqual(token.split('.')[0], a.route(event('friend')).split('.')[0])
        self.profiles.ids['alice'] = 'rebuilt'
        self.assertIsNone(a.route(event('friend')))
        with self.assertRaises(AccessError):
            a.bind('friend', 'alice')
        a.revoke('friend')
        self.assertNotIn('alice', a.state()['available'])

    def test_command_roles_and_event_substitution(self):
        a = self.access
        a.owner('admin', 'default')
        self.assertIn('wx-', self.command('/授权 friend'))
        name = a.state()['bindings'][0]['profile']
        self.assertEqual(a.resolve((msg := event('friend')), a.route(msg)), name)
        self.assertEqual(self.command('/撤销 friend', 'friend'), '')
        for cmd in ('/授权 bad', '/撤销 friend', '/授权列表'):
            answer = self.command(cmd, group=True)
            self.assertIn('管理员私聊', answer)
            self.assertNotIn('friend', answer)
            self.assertEqual(a.state()['bindings'][0]['profile'], name)
        self.assertEqual(self.command('/授权列表', 'friend', True), '')
        self.assertIsNone(self.command('普通群聊', 'admin', True))
        self.assertIn('管理员私聊', self.command('@微信机器人\u2005/授权列表', group=True))
        self.assertIsNone(self.command('@微信机器人\u2005你好 /授权列表', group=True))
        self.assertIsNone(self.command('@微信机器人\u2005/授权列表'))
        fake = event(group=True, text='@微信机器人\u2005/授权列表', mentions_verified=False)
        self.assertEqual(command_text(fake['data']), fake['data']['text'])
        self.assertIn('测试备注 (friend)', self.command('/授权列表'))
        self.assertIn('每次', self.command('/撤销\nfriend'))
        msg = event(text='/撤销 friend')
        token = a.route(msg)
        msg['data']['text'] = '/授权 friend2'
        for forged in (token, '', None):
            with self.assertRaises(AccessError):
                a.command(msg, forged)
        self.assertIn('alice', self.command('/授权 friend alice'))
        self.assertIn('已撤销', self.command('/撤销 friend'))
        self.assertEqual(self.command('/授权列表'), '暂无已授权好友')

    def test_lost_phone_ack_never_grants(self):
        a = self.access
        self.phone.lose_ack = True
        with self.assertRaises(AccessError) as error:
            a.owner('admin', 'default')
        self.assertNotIn('private context', str(error.exception))
        self.assertIsNone(a.route(event()))
        self.assertTrue(a.state()['sync_pending'])
        self.assertIsNone(a.room_session_identity('default'))
        self.phone.lose_ack = False
        a.owner('admin', 'default')
        owner = a.room_session_identity('default')
        self.assertEqual(owner[0], 'admin')
        self.assertEqual(self.phone.puts, [['admin'], [], ['admin']])
        self.phone.lose_ack = True
        with self.assertRaises(AccessError):
            a.bind('friend', 'alice')
        self.assertIsNone(a.route(event('friend')))
        self.assertTrue(a.route(event(group=True), owner_only=True))
        self.assertEqual(a.room_session_identity('default'), owner)
        self.assertIsNone(a.room_session_identity('alice'))
        self.phone.lose_ack = False
        restarted = Access(self.path, self.phone, self.profiles)
        restarted.sync()
        self.assertEqual(self.phone.puts[-1], ['admin'])
        self.assertFalse(a.state()['sync_pending'])
        self.assertIn('alice', a.state()['available'])

    def test_revocation_committed_before_phone(self):
        a = self.access
        a.owner('admin', 'default')
        a.bind('friend', 'alice')
        msg = event('friend')
        self.assertTrue(a.route(msg))
        self.phone.lose_ack = True
        with self.assertRaises(AccessError):
            a.revoke('friend')
        self.assertIsNone(a.route(msg))
        self.assertFalse(a.state()['bindings'])
        self.assertTrue(a.state()['sync_pending'])
        self.phone.lose_ack = False
        a.sync()
        self.assertEqual(self.phone.puts[-1], ['admin'])

    def test_account_scopes(self):
        a = self.access
        a.owner('admin', 'default')
        a.bind('friend', 'alice')
        self.phone.binding['binding_epoch'] = 2
        self.assertIsNone(a.route(event()))
        b = Access(self.path, self.phone, self.profiles)
        self.assertFalse(b.state()['bindings'])
        self.assertFalse(b.state()['reserved'])
        self.assertEqual(b.state()['admin'], '')
        with self.assertRaises(AccessError):
            b.owner('other', 'default')
        with self.assertRaises(AccessError):
            b.bind('friend', 'alice')
        self.assertIsNone(b.route(event('other')))
        self.assertEqual(b.state()['admin'], '')
        self.assertEqual(self.phone.puts, [['admin'], ['admin', 'friend']])

    def test_concurrent_ui_and_gateway(self):
        self.access.owner('admin', 'default')
        def attempt(person):
            instance = Access(self.path, self.phone, self.profiles)
            try:
                instance.bind(person, 'alice')
                return 1
            except AccessError:
                return 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(attempt, ('a', 'b'))), 1)
        self.assertEqual(len(self.access.state()['bindings']), 1)
        self.assertEqual(len(self.phone.puts[-1]), 2)
