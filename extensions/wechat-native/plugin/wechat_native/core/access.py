"""Per-account contact and room grants shared by the gateway and authenticated UI."""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import time
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path

from .outbox import OUTBOUND_MEDIA_KINDS


class AccessError(Exception):
    """Only fixed explanations are safe to send to the authenticated administrator."""


log = logging.getLogger("wechat_native")


class ProfileUnavailable(AccessError):
    """A valid grant whose runtime isn't ready. Never fall back to default."""


_SPECIAL = frozenset('all filehelper weixin fmessage newsapp notification_messages brandsessionholder '
                     'medianote floatbottle weixinreminder qqmail weibo message_fold'.split())
_QUOTE_KINDS = ('text', 'quote', 'voice', *OUTBOUND_MEDIA_KINDS)
_ROOM = re.compile(r'[A-Za-z0-9_-]{1,128}@chatroom')
_ROOM_COMMANDS = {'/群授权', '/群撤销', '/群授权列表', '/群模型'}
_OWNER_QUOTE_FIELDS = frozenset({
    'message_id', 'conversation', 'direction', 'sender_id', 'kind', 'text',
    'native_mentions', 'mentions_verified', 'mentions_self', 'mentions_all',
    'owner_bot_quote', 'quoted',
})
_TABLES = '''
CREATE TABLE IF NOT EXISTS wx_claim(
    profile TEXT COLLATE NOCASE PRIMARY KEY, identity TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL, wxid TEXT NOT NULL, owner INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS wx_grant(
    scope TEXT NOT NULL, wxid TEXT NOT NULL, owner INTEGER NOT NULL, profile TEXT NOT NULL UNIQUE,
    nickname TEXT NOT NULL, remark TEXT NOT NULL, secret BLOB NOT NULL, since REAL NOT NULL,
    PRIMARY KEY(scope,wxid));
CREATE UNIQUE INDEX IF NOT EXISTS wx_one_owner ON wx_grant(scope) WHERE owner=1;
CREATE TABLE IF NOT EXISTS wx_room(
    scope TEXT NOT NULL, room TEXT NOT NULL, profile TEXT UNIQUE, nickname TEXT NOT NULL,
    secret BLOB, since REAL, PRIMARY KEY(scope,room),
    CHECK ((profile IS NULL AND secret IS NULL) OR
           (profile IS NOT NULL AND secret IS NOT NULL AND since IS NOT NULL)));
CREATE TABLE IF NOT EXISTS wx_build(
    scope TEXT NOT NULL, wxid TEXT NOT NULL, profile TEXT NOT NULL, PRIMARY KEY(scope,wxid));
CREATE TABLE IF NOT EXISTS wx_retire(
    scope TEXT NOT NULL, room TEXT NOT NULL, profile TEXT PRIMARY KEY, identity TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS wx_pending(scope TEXT PRIMARY KEY);
'''


def _person(value):
    return (isinstance(value, str) and re.fullmatch('[a-zA-Z0-9_-]{1,128}', value)
            and value.lower() not in _SPECIAL and not value.lower().startswith('gh_'))


def _label(value):
    if not isinstance(value, str):
        return ''
    return ''.join(c for c in value if not unicodedata.category(c).startswith('C'))[:128].strip()


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _session_component(secret, speaker=None):
    tag = b'session' if speaker is None else b'room-session\0' + speaker.encode('ascii')
    return hmac.digest(secret, tag, 'sha256').hex()


def _private(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.geteuid() or info.st_mode & 0o077):
        os.close(fd)
        raise AccessError('授权账本权限不安全')
    return fd


def supported_message(data):
    if not isinstance(data, dict):
        return False
    kind = data.get('kind')
    if not isinstance(kind, str):
        return False
    if (kind == 'quote') != ('quoted' in data):
        return False
    if kind == 'quote' and (not isinstance(data['quoted'], dict)
                            or not isinstance(data['quoted'].get('kind'), str)):
        return False
    if 'quoted_media' in data and not quoted_media_attested(data):
        return False
    if kind in ('text', 'quote'):
        return isinstance(data.get('text'), str) and bool(data['text'].strip())
    return kind == 'voice' or kind in OUTBOUND_MEDIA_KINDS


def command_text(data):
    """Read a command after the leading native group at-mention, if present."""
    text = data.get('text')
    if not isinstance(text, str):
        return ''
    if (data['conversation']['type'] == 'room' and data.get('mentions_verified') is True
            and data.get('mentions_self') is True):
        head, separator, rest = text.lstrip().partition('\u2005')
        if separator and head.startswith('@'):
            return rest
    return text


def _native_message_id(value):
    return (isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) is not None
            and int(value) < 2**63)


def quoted_media_attested(data):
    """Validate the envelope of the phone's current-event media assertion."""
    if not isinstance(data, dict):
        return False
    chat = data.get("conversation")
    ref = data.get("quoted")
    sender = data.get("sender_id")
    mentions = data.get("native_mentions")
    if (data.get("quoted_media") is not True or data.get("kind") != "quote"
            or data.get("direction") != "incoming" or "owner_bot_quote" in data
            or not _person(sender) or data.get("mentions_all") is not False
            or not isinstance(chat, dict) or not isinstance(ref, dict)
            or ref.get("available") is not True or not isinstance(ref.get("kind"), str)
            or ref["kind"] not in OUTBOUND_MEDIA_KINDS
            or not _native_message_id(ref.get("message_id")) or not _native_message_id(data.get("message_id"))
            or ref["message_id"] == data["message_id"]):
        return False
    # The current quote event is the only lookup credential. The phone
    # verifies the actual original, its conversation and sender locally.
    if chat == {"type": "contact", "id": sender}:
        return ("room_grant" not in data and mentions == []
                and data.get("mentions_self") is False and data.get("mentions_verified") is False)
    return (chat.get("type") == "room" and isinstance(chat.get("id"), str)
            and _ROOM.fullmatch(chat["id"]) is not None
            and data.get("mentions_self") is True and data.get("mentions_verified") is True
            and isinstance(mentions, list) and 1 <= len(mentions) <= 512
            and all(_person(x) for x in mentions) and len(set(mentions)) == len(mentions)
            and mentions != [sender])


def owner_bot_quote(data):
    """Validate the phone's proof that an owner quoted a bot message.

    owner_bot_quote is an opaque-phone assertion whose value is deliberately
    tied to the quoted message ID.  The plugin never infers this privilege from
    the quote preview or from text.  The phone emits it only for the owner's
    unmentioned quote of a message previously sent by this bot.  A quoted bot
    message with a native @ follows the ordinary room-mention path instead.
    """
    chat = data.get("conversation")
    ref = data.get("quoted")
    marker = data.get("owner_bot_quote")
    current = data.get("message_id")
    # The no-mention exception accepts only the native quote envelope. No
    # other authority marker may be combined with this proof.
    if (data.get("kind") != "quote" or data.keys() - {"room_grant"} != _OWNER_QUOTE_FIELDS
            or ("room_grant" in data and data["room_grant"] is not True)
            or not isinstance(chat, dict)
            or chat.get("type") != "room"
            or not isinstance(chat.get("id"), str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}@chatroom", chat["id"])
            or not isinstance(ref, dict) or ref.get("available") is not True
            or not isinstance(ref.get("kind"), str) or ref["kind"] not in _QUOTE_KINDS
            or not isinstance(marker, str)
            or marker != ref.get("message_id")
            or not _native_message_id(marker) or not _native_message_id(current) or marker == current
            or data.get("mentions_all") is not False):
        return False
    return (data.get("mentions_self") is False
            and data.get("mentions_verified") is False
            and data.get("native_mentions") == [])


def _sender(event, binding):
    if (event.get('type') != 'message' or _encode(event.get('binding')) != binding
            or not isinstance(event.get('event_id'), str) or not event['event_id']):
        return None
    return inbound_sender(event.get('data'))


def inbound_sender(data):
    """Admission for the queue and the live grant check uses only this message."""
    if (not supported_message(data) or data.get('direction') != 'incoming'
            or not isinstance(data.get('message_id'), str) or not data['message_id']):
        return None
    sender, chat = data.get('sender_id'), data.get('conversation')
    if not _person(sender) or not isinstance(chat, dict) or data.get('mentions_all') is not False:
        return None
    if 'room_grant' in data and (data['room_grant'] is not True or chat.get('type') != 'room'):
        return None
    ids = data.get('native_mentions')
    if 'owner_bot_quote' in data:
        return sender if owner_bot_quote(data) else None
    if chat == {'type': 'contact', 'id': sender}:
        return sender if (ids == [] and data.get('mentions_self') is False
                          and data.get('mentions_verified') is False) else None
    # Only the paired phone knows the actual login wxid. AccountID is opaque.
    if (chat.get('type') == 'room' and isinstance(chat.get('id'), str)
            and _ROOM.fullmatch(chat['id'])
            and data.get('mentions_verified') is True and data.get('mentions_self') is True
            and isinstance(ids, list) and 1 <= len(ids) <= 512 and all(_person(x) for x in ids)
            and len(set(ids)) == len(ids) and ids != [sender]):
        return sender
    return None


class Access:
    """SQLite holds effective grants. Retiring names stay reserved until the exact profile is gone."""

    def __init__(self, db_path: Path, phone, profiles):
        self.path = Path(db_path)
        self.phone, self.profiles = phone, profiles
        self.binding = _encode(phone.binding)
        self.scope = hashlib.sha256(self.binding).hexdigest()
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.close(_private(self.path))
        except OSError:
            raise AccessError('无法打开授权账本') from None
        with self._db(write=True) as db:
            if db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                raise AccessError('授权账本无法开启 WAL')
            db.executescript(_TABLES)

    @contextmanager
    def _db(self, write=False):
        # Hold the writer lock across the network exchange, never a SQL transaction.
        # Local delivery checks continue to see the last *committed* effective list.
        fd = None
        try:
            if self.binding != _encode(self.phone.binding):
                raise AccessError('手机账号绑定已变化')
            if write:
                fd = _private(str(self.path) + '.lock')
                fcntl.flock(fd, fcntl.LOCK_EX)
            with closing(sqlite3.connect(self.path, timeout=8, isolation_level='IMMEDIATE')) as db:
                db.row_factory = sqlite3.Row
                db.execute('PRAGMA synchronous=FULL')
                if not write:
                    db.execute('PRAGMA query_only=ON')
                    db.execute('BEGIN')
                yield db
        except AccessError:
            raise
        except Exception:
            raise AccessError('授权操作未完成，请检查手机连接和智能体状态') from None
        finally:
            if fd is not None:
                os.close(fd)

    def _row(self, db, person=None):
        return db.execute('''SELECT g.*, c.identity FROM wx_grant g JOIN wx_claim c ON
            g.profile=c.profile AND g.scope=c.scope AND g.wxid=c.wxid AND g.owner=c.owner
            WHERE g.scope=? AND ''' + ('g.owner=1' if person is None else 'g.wxid=?'),
                          (self.scope,) if person is None else (self.scope, person)).fetchone()

    def _admin(self, db):
        row = self._row(db)
        if not row and db.execute('SELECT 1 FROM wx_grant WHERE scope=? AND owner=1', (self.scope,)).fetchone():
            raise AccessError('管理员绑定不完整，请核对设备绑定和授权账本')
        if row and (row['profile'] != 'default'
                    or self.profiles.identity('default', create=False) != row['identity']):
            # Never silently accept or migrate a legacy binding. A rebound
            # profile might have different people, history and write access.
            raise AccessError('管理员必须锁定到主智能体 default，请核对设备绑定和授权账本')
        return row

    def _people(self, db):
        return [row[0] for row in db.execute('SELECT wxid FROM wx_grant WHERE scope=? ORDER BY wxid',
                                              (self.scope,))]

    def _rooms(self, db):
        return [row[0] for row in db.execute('''SELECT room FROM wx_room
            WHERE scope=? AND profile IS NOT NULL ORDER BY room''', (self.scope,))]

    def _pending(self, db):
        return db.execute('SELECT 1 FROM wx_pending WHERE scope=?', (self.scope,)).fetchone() is not None

    def _replace(self, people, rooms):
        try:
            self.phone.replace_people(people, rooms=rooms)
        except Exception:
            raise AccessError('本地未放行，手机授权名单待同步') from None

    def _sync(self, db):
        if self._pending(db):
            self._replace(self._people(db), self._rooms(db))
            with db:
                # A retired room can't become a personal route until the
                # phone confirms removal. Drop any earlier inbox work too.
                db.execute('UPDATE wx_room SET since=? WHERE scope=? AND since IS NULL',
                           (time.time(), self.scope))
                db.execute('DELETE FROM wx_pending WHERE scope=?', (self.scope,))

    def restore_people(self):
        # An alternate Hermes may have installed its own approved sender list.
        with self._db(write=True) as db:
            self._admin(db)
            with db:
                db.execute('INSERT OR IGNORE INTO wx_pending VALUES (?)', (self.scope,))
            self._sync(db)

    def sync(self):
        """Recover interrupted PUTs by publishing only confirmed, still-active grants."""
        with self._db(write=True) as db:
            try:
                self._sync(db)
            finally:
                self._retire(db)

    def _remove(self, db, wxid):
        with db:
            db.execute('DELETE FROM wx_grant WHERE scope=? AND wxid=? AND owner=0', (self.scope, wxid))
            db.execute('INSERT OR IGNORE INTO wx_pending VALUES (?)', (self.scope,))
        self._sync(db)

    def _contact(self, wxid):
        cursor = ''
        for _ in range(10):
            page = self.phone.contacts(q=wxid, cursor=cursor, limit=200)
            for row in page['items']:
                if row.get('target') == {'type': 'contact', 'id': wxid} and row.get('is_friend') is True:
                    return _label(row.get('nickname')), _label(row.get('remark'))
            cursor = page.get('next_cursor')
            if not cursor:
                break
        raise AccessError('请使用通讯录里真实好友的完整 wxid')

    def _identity(self, profile):
        identity = self.profiles.identity(profile)
        if not isinstance(identity, str) or not identity:
            raise AccessError('无法核实智能体身份')
        return identity

    def repair_profiles(self):
        # Only the ledger's exact account/profile/UUID may be migrated.
        with self._db(write=True) as db:
            if not self._admin(db):
                return
            for row in db.execute('''SELECT c.*, COALESCE(NULLIF(f.remark,''),f.nickname,r.nickname,'') label
                FROM wx_claim c LEFT JOIN wx_grant f ON f.profile=c.profile AND f.scope=c.scope
                LEFT JOIN wx_room r ON r.profile=c.profile AND r.scope=c.scope
                WHERE c.scope=? AND c.owner=0 AND (f.profile IS NOT NULL OR r.profile IS NOT NULL
                    OR EXISTS (SELECT 1 FROM wx_build b WHERE b.profile=c.profile AND b.scope=c.scope)
                    OR (c.wxid LIKE '%@chatroom' AND NOT EXISTS (SELECT 1 FROM wx_room prev
                        WHERE prev.scope=c.scope AND prev.room=c.wxid)))''', (self.scope,)):
                try:
                    self.profiles.repair(row['profile'], row['identity'], row['label'])
                    if _ROOM.fullmatch(row['wxid']) and hasattr(self.profiles, 'seed_room_actions'):
                        self.profiles.seed_room_actions(row['profile'], row['identity'])
                except (AccessError, OSError, ValueError, TypeError, AttributeError) as exc:
                    log.warning("profile_repair_pending profile=%s reason=%s", row['profile'],
                                str(exc) if isinstance(exc, AccessError) else type(exc).__name__)

    def _resume(self, db, wxid, group):
        pending = db.execute('''SELECT c.profile,c.identity FROM wx_claim c JOIN wx_build b
            ON c.profile=b.profile AND b.wxid=c.wxid AND b.scope=c.scope
            WHERE c.scope=? AND c.wxid=? AND c.owner=0''', (self.scope, wxid)).fetchone()
        # A failed 0.15.0 creation can leave a reservation but no room row.
        # A revoked room always has a tombstone, never auto-select it.
        if not pending and group and self._room(db, wxid) is None:
            rows = db.execute('''SELECT profile,identity FROM wx_claim
                WHERE scope=? AND wxid=? AND owner=0''', (self.scope, wxid)).fetchall()
            if len(rows) == 1:
                pending = rows[0]
        if pending and pending['profile'] in self.profiles.list():
            if self.profiles.identity(pending['profile'], create=False) != pending['identity']:
                raise AccessError('上次建档的身份已变化，请选择正确的独立档案')
            return pending['profile']
        return ''

    def _candidate(self, db, wxid, profile, owner, *, group=False, model='', display=''):
        if not profile and not owner:
            profile = self._resume(db, wxid, group)
            if profile and hasattr(self.profiles, 'repair'):
                self.profiles.repair(profile, self.profiles.identity(profile, create=False), display)
                if model:
                    self.profiles.set_group_model(profile, model)
        names = self.profiles.list()
        if not profile and not owner:
            profile = ('group-' if group else 'wx-') + secrets.token_hex(8)
            if profile in names:
                raise AccessError('新智能体名称冲突，请重试')
            if group:
                self.profiles.create_group(profile, model=model, display=display)
            else:
                self.profiles.create(profile, display=display)
            # A retry after phone failure resumes only this recipient's UUID.
            identity = self.profiles.identity(profile, create=False)
            with db:
                db.execute('INSERT INTO wx_claim VALUES (?,?,?,?,0)', (profile, identity, self.scope, wxid))
                db.execute('INSERT OR REPLACE INTO wx_build VALUES (?,?,?)', (self.scope, wxid, profile))
        elif profile not in names or profile in {'.', '..'} or '/' in profile or '\\' in profile:
            raise AccessError('请选择现有智能体')
        if group:
            self.profiles.check_group(profile)
        elif not owner:
            self.profiles.check_friend(profile)
        identity = self._identity(profile)
        if not owner and (profile.lower() == 'default' or identity == self._identity('default')):
            raise AccessError('默认智能体仅供管理员使用')
        expected = (profile, identity, self.scope, wxid, int(owner))
        rows = db.execute('SELECT * FROM wx_claim WHERE profile=? OR identity=?', expected[:2]).fetchall()
        if db.execute("SELECT 1 FROM wx_retire WHERE profile=? OR identity=?", expected[:2]).fetchone():
            raise AccessError('旧群档案正在删除，请创建新的独立档案')
        if rows and (len(rows) != 1 or tuple(rows[0]) != expected):
            raise AccessError('该智能体已保留给其他人或群，或原智能体身份已变化')
        return expected

    def _grant(self, wxid, profile, owner):
        if owner and profile != 'default':
            raise AccessError('管理员必须使用主智能体 default')
        if not _person(wxid) or not isinstance(profile, str):
            raise AccessError('请核对 wxid 和智能体名称')
        with self._db(write=True) as db:
            admin = self._admin(db)
            if owner and admin:
                raise AccessError('管理员已初始化')
            if not owner:
                if not admin:
                    raise AccessError('请先核实管理员智能体')
                if admin['wxid'] == wxid:
                    raise AccessError('不能改绑管理员')
            self._sync(db)
            old = self._row(db, wxid)
            if not old and len(self._people(db)) >= 500:
                raise AccessError('手机授权人数已达上限')
            nickname, remark = self._contact(wxid)
            claim = self._candidate(db, wxid, profile or (old['profile'] if old else ''), owner,
                                    display=remark or nickname)
            profile, identity = claim[:2]
            if old and old['profile'] != profile:
                # Invalidate old tokens, reply events and unpermitted sends before re-granting.
                self._remove(db, wxid)
            elif old:
                with db:
                    db.execute('UPDATE wx_grant SET nickname=?,remark=? WHERE scope=? AND wxid=?',
                               (nickname, remark, self.scope, wxid))
                return profile
            with db:
                db.execute('INSERT INTO wx_pending VALUES (?)', (self.scope,))
            self._replace(sorted(self._people(db) + [wxid]), self._rooms(db))
            if self._identity(profile) != identity:
                raise AccessError('智能体已变化，手机白名单待同步')
            with db:
                db.execute('INSERT OR IGNORE INTO wx_claim VALUES (?,?,?,?,?)', claim)
                db.execute('DELETE FROM wx_build WHERE scope=? AND wxid=?', (self.scope, wxid))
                db.execute('INSERT INTO wx_grant VALUES (?,?,?,?,?,?,?,?)',
                           (self.scope, wxid, owner, profile, nickname, remark, secrets.token_bytes(32), time.time()))
                db.execute('DELETE FROM wx_pending WHERE scope=?', (self.scope,))
            return profile

    def owner(self, wxid, profile='default'):
        return self._grant(wxid, profile, True)

    def bind(self, wxid, profile=''):
        return self._grant(wxid, profile, False)

    def revoke(self, wxid):
        if not _person(wxid):
            raise AccessError('请核对 wxid')
        with self._db(write=True) as db:
            row = self._row(db, wxid)
            if not row or row['owner']:
                raise AccessError('只能撤销已授权的好友')
            self._remove(db, wxid)
            return row['profile']

    def _room(self, db, room):
        # Keep the room row even for a missing/mismatched identity. A broken
        # room binding must never fall through to its speaker's personal one.
        return db.execute('''SELECT g.*, c.identity, 0 AS owner FROM wx_room g
            LEFT JOIN wx_claim c ON c.scope=g.scope AND c.wxid=g.room
                AND c.profile=g.profile AND c.owner=0
            WHERE g.scope=? AND g.room=?''', (self.scope, room)).fetchone()

    def _room_change(self, db, room, expected):
        if not isinstance(room, str) or not _ROOM.fullmatch(room):
            raise AccessError('请使用完整的微信群 ID（如 123@chatroom）')
        if not self._admin(db):
            raise AccessError('请先核实管理员智能体')
        row = self._room(db, room)
        current = row['profile'] if row and row['profile'] else ''
        if expected is not None and expected != current:
            raise AccessError('群授权已变化，请刷新后再操作')
        return row if current else None

    def require_room_profile(self, db, room, profile):
        """Verify a live room registration inside the caller's grants lock."""
        if not isinstance(profile, str) or not profile:
            raise AccessError('请选择群专属智能体')
        row = self._room_change(db, room, profile)
        if (not row or not row['identity'] or row['profile'].lower() == 'default'
                or self.profiles.identity(row['profile'], create=False) != row['identity']):
            raise AccessError('未找到对应的群智能体，或档案身份已变化')
        return row['identity']

    def is_group(self, profile):
        with self._db() as db:
            return db.execute('SELECT 1 FROM wx_room WHERE scope=? AND profile=?',
                              (self.scope, profile)).fetchone() is not None

    def _room_name(self, room):
        from .phone import PhoneError
        try:
            self.phone.require_capability('room_grants', 'receive')
        except PhoneError as exc:
            if exc.code == 'unsupported_capability':
                raise AccessError('手机暂不支持群授权，请更新分身 Hook 和守护进程') from None
            raise AccessError('手机或微信分身未就绪，请检查连接') from None
        seen, cursor = set(), ''
        while cursor not in seen:
            seen.add(cursor)
            page = self.phone.contacts(q=room, cursor=cursor, limit=200)
            for entry in page['items']:
                if entry.get('target') == {'type': 'room', 'id': room}:
                    return _label(entry.get('remark')) or _label(entry.get('nickname'))
            cursor = page.get('next_cursor')
            if not cursor:
                break
        # A live group need not be saved in WeChat contacts. The phone also
        # verifies its own membership when answering an exact roster query.
        try:
            if self.phone.members(room, limit=1)['items']:
                return ''
        except PhoneError:
            pass
        raise AccessError('请核对完整群 ID，并确认微信分身仍在该群')

    def _pause_room(self, db, room, *, retire=None):
        # NULL since is a fail-closed barrier across a crash or a lost ACK.
        with db:
            if retire and retire['identity'] and retire['profile'].lower() != 'default':
                db.execute('INSERT INTO wx_retire VALUES (?,?,?,?)',
                           (self.scope, room, retire['profile'], retire['identity']))
            db.execute('''INSERT OR REPLACE INTO wx_room(scope,room,nickname)
                VALUES (?,?,'')''', (self.scope, room))
            db.execute('INSERT OR IGNORE INTO wx_pending VALUES (?)', (self.scope,))

    def bind_room(self, room, profile='', model='', *, expected_profile=None):
        if (not isinstance(profile, str) or (profile and not re.fullmatch('[a-z0-9][a-z0-9_-]{0,63}', profile))
                or profile == 'default' or not isinstance(model, str)):
            raise AccessError('请核对群专属智能体及模型名称')
        with self._db(write=True) as db:
            old = self._room_change(db, room, expected_profile)
            self._sync(db)
            if not old and len(self._rooms(db)) >= 500:
                raise AccessError('手机授权群数已达上限')
            label = self._room_name(room)
            selected = profile or (old['profile'] if old else '')
            claim = self._candidate(db, room, selected, False, group=True, model=model, display=label)
            profile, identity = claim[:2]
            # Reserve before persisting any group-specific state. A failed
            # provisioning or PUT cannot expose that profile to another room.
            with db:
                db.execute('INSERT OR IGNORE INTO wx_claim VALUES (?,?,?,?,?)', claim)
            if hasattr(self.profiles, 'seed_room_actions'):
                self.profiles.seed_room_actions(profile, identity)
            if selected and model:
                self.profiles.set_group_model(profile, model)
            if old and old['profile'] == profile:
                with db:
                    db.execute('UPDATE wx_room SET nickname=? WHERE scope=? AND room=?',
                               (label, self.scope, room))
                return profile
            self._pause_room(db, room)
            people, rooms = self._people(db), self._rooms(db)
            if old:
                # Reassignment requires a fresh native high-water mark and
                # cancellation of old unpermitted work before re-enrollment.
                self._replace(people, rooms)
            self._replace(people, sorted(rooms + [room]))
            if self.profiles.identity(profile, create=False) != identity:
                raise AccessError('群智能体身份已变化，手机授权名单待同步')
            with db:
                db.execute('DELETE FROM wx_build WHERE scope=? AND wxid=?', (self.scope, room))
                db.execute('''UPDATE wx_room SET profile=?,nickname=?,secret=?,since=?
                    WHERE scope=? AND room=?''',
                           (profile, label, secrets.token_bytes(32), time.time(), self.scope, room))
                db.execute('DELETE FROM wx_pending WHERE scope=?', (self.scope,))
            return profile

    def _retire(self, db):
        for row in db.execute("SELECT * FROM wx_retire WHERE scope=?", (self.scope,)).fetchall():
            profile, identity, room = row["profile"], row["identity"], row["room"]
            args = profile, identity, self.scope, room
            claim = "profile=? AND identity=? AND scope=? AND wxid=? AND owner=0"
            if (not _ROOM.fullmatch(room) or profile.lower() == "default" or
                    not db.execute("SELECT 1 FROM wx_claim WHERE " + claim, args).fetchone() or
                    any(db.execute("SELECT 1 FROM " + table + " WHERE profile=?", (profile,)).fetchone()
                        for table in ("wx_room", "wx_grant"))):
                log.error("blocked inconsistent group removal")
                continue
            try:
                self.profiles.retire_group(profile, identity)
            except Exception as exc:
                log.warning("group_cleanup_pending profile=%s reason=%s", profile, type(exc).__name__)
                continue
            with db:
                db.execute("DELETE FROM wx_build WHERE profile=? AND scope=? AND wxid=?", (profile, self.scope, room))
                db.execute("DELETE FROM wx_claim WHERE " + claim, args)
                db.execute("DELETE FROM wx_retire WHERE profile=? AND identity=?", args[:2])

    def revoke_room(self, room, *, expected_profile=None):
        with self._db(write=True) as db:
            row = self._room_change(db, room, expected_profile)
            if not row:
                raise AccessError('该群尚未授权')
            self._pause_room(db, room, retire=row)
            try:
                self._sync(db)
            finally:
                self._retire(db)
            if not row['identity'] or db.execute('SELECT 1 FROM wx_retire WHERE profile=?', (row['profile'],)).fetchone():
                raise AccessError('已撤销群授权，档案清理待重试，请核对档案身份')
            return row['profile']

    def room_model(self, room, model, *, expected_profile=None, guard=None):
        if not isinstance(model, str) or not model.strip():
            raise AccessError('请输入模型名称')
        with self._db(write=True) as db:
            row = self._room_change(db, room, expected_profile)
            if not row:
                raise AccessError('该群尚未授权')
            profile = row['profile']
            self.require_room_profile(db, room, profile)
            if guard is not None:
                guard()
            self.profiles.set_group_model(profile, model)
            return self.profiles.group_model(profile)

    def room_profiles(self):
        """Only currently bound rooms. No personal grants or unbound profiles."""
        with self._db() as db:
            if not self._admin(db):
                raise AccessError('请先核实管理员智能体')
            return self._room_list(db)

    def _room_list(self, db):
        result = []
        for room in self._rooms(db):
            row, model = self._room(db, room), ''
            try:
                if row['identity'] and self.profiles.identity(row['profile'], create=False) == row['identity']:
                    model = self.profiles.group_model(row['profile'])
            except (AccessError, OSError, ValueError, KeyError):
                # A broken profile must remain visible for revocation.
                pass
            result.append(dict(room=room, profile=row['profile'], nickname=row['nickname'], model=model))
        return result

    def state(self):
        with self._db() as db:
            admin = self._admin(db)
            bindings = [dict(x) for x in db.execute('''SELECT wxid,nickname,remark,profile FROM wx_grant
                WHERE scope=? AND owner=0 ORDER BY wxid''', (self.scope,))]
            names = self.profiles.list()
            claims = db.execute('SELECT scope,wxid,profile,owner FROM wx_claim').fetchall()
            used = {x['profile'].lower() for x in claims} | {'default'}
            return dict(admin=admin['wxid'] if admin else '', profile=admin['profile'] if admin else '',
                        bindings=bindings, rooms=self._room_list(db), profiles=names, sync_pending=self._pending(db),
                        available=[n for n in names if n.lower() not in used],
                        reserved={x['profile']: x['wxid'] for x in claims
                                  if x['scope'] == self.scope and not x['owner']})

    def room_session_identity(self, profile, sender=None, room=None):
        """Expected sender and thread for a visible room in this grant's profile."""
        with self._db() as db:
            admin = self._admin(db)
            # A pending phone list update does not invalidate the committed
            # owner grant. The initial owner is committed only after the PUT.
            if not admin:
                return None
            if room is not None:
                if not _person(sender) or not isinstance(room, str) or not _ROOM.fullmatch(room):
                    return None
                group = self._room(db, room)
                if group and group['since'] is None:
                    return None
                if group and group['profile']:
                    if (group['profile'] != profile or profile == 'default' or not group['identity']
                            or self.profiles.identity(profile, create=False) != group['identity']):
                        return None
                    self.profiles.check_group(profile)
                    component = _session_component(group['secret'], sender)
                    return sender, 'room-' + hashlib.sha256(component.encode()).hexdigest()[:24]
            row = admin
            if profile != 'default':
                if self._pending(db):
                    return None
                candidate = db.execute('SELECT wxid FROM wx_grant WHERE scope=? AND profile=? AND owner=0',
                                       (self.scope, profile)).fetchone()
                row = self._row(db, candidate['wxid']) if candidate else None
                if (not row or self.profiles.identity(profile, create=False) != row['identity']):
                    return None
                self.profiles.check_friend(profile)
            if not _person(row['wxid']) or (sender is not None and sender != row['wxid']):
                return None
            thread = hashlib.sha256(_session_component(row['secret']).encode()).hexdigest()[:24]
            return row['wxid'], thread

    def _check(self, event, token=None, *, admission=False, report=False):
        try:
            sender = _sender(event, self.binding)
            if not sender:
                return None
            stamp = dt.datetime.fromisoformat(event['occurred_at'].replace('Z', '+00:00'))
            with self._db() as db:
                admin = self._admin(db)
                if not admin or not stamp.tzinfo:
                    return None
                data = event['data']
                chat = data['conversation']
                group = self._room(db, chat['id']) if chat['type'] == 'room' else None
                if group and (group['since'] is None or stamp.timestamp() < group['since']):
                    return None
                # Both ends must agree before a speaker can enter either
                # scope. No implicit personal fallback for a broken group.
                assigned = bool(group and group['profile'])
                if assigned != (data.get('room_grant') is True):
                    return None
                if 'owner_bot_quote' in data and sender != admin['wxid']:
                    return None
                row = group if assigned else self._row(db, sender)
                if not row or stamp.timestamp() < row['since']:
                    return None
                # A group has one restricted profile but separate speaker
                # threads. Reassignment rotates all of them with the grant.
                session = _session_component(row['secret'], sender if assigned else None)
                proof = session + '.' + hmac.digest(row['secret'], _encode(event), 'sha256').hex()
                if token is not None and not hmac.compare_digest(token, proof):
                    return None
                if not row['owner']:
                    if not row['identity'] or row['profile'].lower() == 'default':
                        if report or admission:
                            raise ProfileUnavailable("授权与独立档案身份不一致，请核对绑定")
                        return None
                    try:
                        if self.profiles.identity(row['profile'], create=False) != row['identity']:
                            raise AccessError("档案身份已变化，请重新核对授权")
                        if not admission:
                            if assigned:
                                self.profiles.check_group(row['profile'])
                            else:
                                self.profiles.check_friend(row['profile'])
                    except AccessError as exc:
                        if report or admission:
                            raise ProfileUnavailable(str(exc)) from None
                        return None
                return row, proof
        except ProfileUnavailable:
            raise
        except AccessError as exc:
            if report or admission:
                raise ProfileUnavailable(str(exc)) from None
            return None
        except (TypeError, KeyError, ValueError, OSError, AttributeError, OverflowError):
            return None

    def admit(self, event, *, owner_only=False):
        """Queue a signed current lease. Execution still requires full review."""
        try:
            result = self._check(event, admission=True)
        except ProfileUnavailable as exc:
            log.error("profile_identity_rejected seq=%s reason=%s", event.get("seq"), exc)
            return None
        if result and (not owner_only or result[0]['owner']):
            return result[1]
        return None

    def preflight(self, event, token):
        return self._check(event, token, report=True) is not None

    def route(self, event: dict, *, owner_only=False) -> str | None:
        result = self._check(event)
        if result and owner_only and not result[0]["owner"]:
            return None
        return result[1] if result else None

    def _verified(self, event, token):
        result = self._check(event, token) if isinstance(token, str) and token else None
        if not result:
            raise AccessError('此消息的授权已失效')
        return result[0]

    def resolve(self, event: dict, token: str) -> str:
        return self._verified(event, token)['profile']

    def destination(self, event, token):
        row = self._verified(event, token)
        return row['profile'], bool(row['owner'])

    def command(self, event: dict, token: str) -> str | None:
        row = self._verified(event, token)
        data = event['data']
        if data['kind'] != 'text':
            return None
        text = command_text(data).strip()
        words = text.split()
        if not words or words[0] not in {'/授权', '/撤销', '/授权列表'} | _ROOM_COMMANDS:
            return None
        if not row['owner']:
            return ''
        if data['conversation']['type'] != 'contact':
            return '请在管理员私聊中管理好友和群授权，避免在群里公开名单。'
        try:
            if len(text.splitlines()) == 1:
                if words[0] == '/授权' and len(words) in (2, 3):
                    name = self.bind(*words[1:])
                    return f'已授权 {words[1]} → {name}'
                if words[0] == '/撤销' and len(words) == 2:
                    self.revoke(words[1])
                    return f'已撤销 {words[1]}'
                if words == ['/授权列表']:
                    friends = self.state()['bindings']
                    return '\n'.join(f"{x['remark'] or x['nickname'] or '好友'} ({x['wxid']}) → {x['profile']}"
                                     for x in friends) or '暂无已授权好友'
                if words[0] == '/群授权' and len(words) in (2, 3):
                    name = self.bind_room(*words[1:])
                    return f'已授权群 {words[1]} → {name}'
                if words[0] == '/群撤销' and len(words) == 2:
                    self.revoke_room(words[1])
                    return f'已撤销群授权 {words[1]}，已删除该群专属档案与历史会话。'
                if words[0] == '/群模型' and len(words) == 3:
                    model = self.room_model(words[1], words[2])
                    return f'{words[1]} 的模型已调整为 {model}'
                if words == ['/群授权列表']:
                    return '\n'.join(f"{x['nickname'] or '群聊'} ({x['room']}) → {x['profile']}"
                                     f" · {x['model'] or '模型未就绪'}"
                                     for x in self.room_profiles()) or '暂无已授权群'
            if words[0] in _ROOM_COMMANDS:
                return '每次发送一条命令\n/群授权 群ID [智能体]\n/群撤销 群ID\n/群授权列表\n/群模型 群ID 模型名'
            return '每次发送一条命令\n/授权 wxid [智能体]\n/撤销 wxid\n/授权列表'
        except AccessError as exc:
            return str(exc)

    def room_permissions(self, room, agent, *, approval=None):
        with self._db(write=approval is not None) as db:
            self.require_room_profile(db, room, agent)
            if approval is not None:
                return self.profiles.approve_mcp(agent, *approval, group=True)
            return self.profiles.permissions(agent, group=True)

    def permissions(self, profile, *, approval=None):
        """Manage an existing friend profile without creating a grant or contacting the phone.

        Pre-approval is allowed for an unused profile. A reserved name or identity must still
        belong to this phone account, even after the person has been revoked. Serialize decisions
        with bind/revoke so a profile cannot change hands between the check and the write.
        """
        with self._db(write=approval is not None) as db:
            admin = self._admin(db)
            if not admin:
                raise AccessError('请先核实管理员智能体')
            if (not isinstance(profile, str) or not re.fullmatch('[a-z0-9][a-z0-9_-]{0,63}', profile)
                    or profile in ('default', admin['profile']) or profile not in self.profiles.list()):
                raise AccessError('请选择好友专属智能体')
            # Reading a candidate must not enroll it or silently replace a lost identity marker.
            marker = self.profiles.path(profile) / '.wechat-native-id'
            identity = self.profiles.identity(profile, create=False) if marker.exists() else None
            claims = db.execute('SELECT * FROM wx_claim WHERE profile=? OR identity=?',
                                (profile, identity)).fetchall()
            if claims and (len(claims) != 1 or claims[0]['owner'] or not _person(claims[0]['wxid'])
                           or claims[0]['scope'] != self.scope
                           or claims[0]['identity'] != identity or claims[0]['profile'] != profile):
                raise AccessError('该智能体已被占用，或原智能体身份已变化')
            if approval is not None:
                return self.profiles.approve_mcp(profile, *approval)
            return self.profiles.permissions(profile)
