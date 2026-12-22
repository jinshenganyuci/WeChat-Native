"""Per-account friendship grants shared by the gateway and the authenticated UI."""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import hmac
import json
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


_SPECIAL = frozenset('all filehelper weixin fmessage newsapp notification_messages brandsessionholder '
                     'medianote floatbottle weixinreminder qqmail weibo message_fold'.split())
_QUOTE_KINDS = ('text', 'quote', 'voice', *OUTBOUND_MEDIA_KINDS)
_TABLES = '''
CREATE TABLE IF NOT EXISTS wx_claim(
    profile TEXT COLLATE NOCASE PRIMARY KEY, identity TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL, wxid TEXT NOT NULL, owner INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS wx_grant(
    scope TEXT NOT NULL, wxid TEXT NOT NULL, owner INTEGER NOT NULL, profile TEXT NOT NULL UNIQUE,
    nickname TEXT NOT NULL, remark TEXT NOT NULL, secret BLOB NOT NULL, since REAL NOT NULL,
    PRIMARY KEY(scope,wxid));
CREATE UNIQUE INDEX IF NOT EXISTS wx_one_owner ON wx_grant(scope) WHERE owner=1;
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


def _session_component(secret):
    return hmac.digest(secret, b'session', 'sha256').hex()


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
    if (('owner_followup' in data and (kind == 'quote' or 'owner_bot_quote' in data))
            or ('quoted_media' in data and not quoted_media_attested(data))):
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


def owner_followup(data):
    """A paired daemon attests to the preceding same-owner, same-room native @.

    This only validates the envelope. Access._check also requires the current
    administrator grant and signs the whole event, including the anchor ID.
    """
    chat = data.get("conversation")
    anchor = data.get("owner_followup")
    current = data.get("message_id")
    return (data.get("kind") != "quote" and "owner_bot_quote" not in data and "quoted_media" not in data
            and isinstance(chat, dict) and chat.get("type") == "room"
            and isinstance(chat.get("id"), str)
            and bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,128}@chatroom", chat["id"]))
            and data.get("mentions_self") is False and data.get("mentions_verified") is False
            and data.get("mentions_all") is False and data.get("native_mentions") == []
            and anchor != current and _native_message_id(anchor) and _native_message_id(current))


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
    return (data.get("quoted_media") is True and data.get("kind") == "quote"
            and "owner_followup" not in data and "owner_bot_quote" not in data
            and isinstance(chat, dict) and chat.get("type") == "room"
            and isinstance(chat.get("id"), str)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,128}@chatroom", chat["id"]) is not None
            and data.get("mentions_self") is True and data.get("mentions_verified") is True
            and data.get("mentions_all") is False and _person(sender)
            and isinstance(mentions, list) and 1 <= len(mentions) <= 512
            and all(_person(x) for x in mentions) and len(set(mentions)) == len(mentions)
            and mentions != [sender] and isinstance(ref, dict) and ref.get("available") is True
            and isinstance(ref.get("kind"), str) and ref["kind"] in OUTBOUND_MEDIA_KINDS
            and _native_message_id(ref.get("message_id")) and _native_message_id(data.get("message_id"))
            and ref["message_id"] != data["message_id"])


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
    if (data.get("kind") != "quote" or "owner_followup" in data or "quoted_media" in data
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
    data = event.get('data')
    if (not supported_message(data) or data.get('direction') != 'incoming'
            or not isinstance(data.get('message_id'), str) or not data['message_id']):
        return None
    sender, chat = data.get('sender_id'), data.get('conversation')
    if not _person(sender) or not isinstance(chat, dict) or data.get('mentions_all') is not False:
        return None
    ids = data.get('native_mentions')
    if 'owner_followup' in data:
        return sender if owner_followup(data) else None
    if 'owner_bot_quote' in data:
        return sender if owner_bot_quote(data) else None
    if chat == {'type': 'contact', 'id': sender}:
        return sender if ids == [] and data.get('mentions_self') is False else None
    # Only the paired phone knows the actual login wxid. AccountID is opaque.
    if (chat.get('type') == 'room' and re.fullmatch('[a-zA-Z0-9_-]{1,128}@chatroom', chat.get('id', ''))
            and data.get('mentions_verified') is True and data.get('mentions_self') is True
            and isinstance(ids, list) and 1 <= len(ids) <= 512 and all(_person(x) for x in ids)
            and len(set(ids)) == len(ids) and ids != [sender]):
        return sender
    return None


class Access:
    """SQLite holds effective grants. Names *and* identities stay reserved after revoke."""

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

    def _pending(self, db):
        return db.execute('SELECT 1 FROM wx_pending WHERE scope=?', (self.scope,)).fetchone() is not None

    def _replace(self, people):
        try:
            self.phone.replace_people(people)
        except Exception:
            raise AccessError('本地未放行，手机白名单待同步') from None

    def _sync(self, db):
        if self._pending(db):
            self._replace(self._people(db))
            with db:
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
            self._sync(db)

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

    def _candidate(self, db, wxid, profile, owner):
        names = self.profiles.list()
        if not profile and not owner:
            profile = 'wx-' + secrets.token_hex(8)
            if profile in names:
                raise AccessError('新智能体名称冲突，请重试')
            self.profiles.create(profile)
        elif profile not in names or profile in {'.', '..'} or '/' in profile or '\\' in profile:
            raise AccessError('请选择现有智能体')
        if not owner:
            self.profiles.check_friend(profile)
        identity = self._identity(profile)
        if not owner and (profile.lower() == 'default' or identity == self._identity('default')):
            raise AccessError('默认智能体仅供管理员使用')
        expected = (profile, identity, self.scope, wxid, int(owner))
        rows = db.execute('SELECT * FROM wx_claim WHERE profile=? OR identity=?', expected[:2]).fetchall()
        if rows and (len(rows) != 1 or tuple(rows[0]) != expected):
            raise AccessError('该智能体已保留给其他人，或原智能体身份已变化')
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
            claim = self._candidate(db, wxid, profile, owner)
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
            self._replace(sorted(self._people(db) + [wxid]))
            if self._identity(profile) != identity:
                raise AccessError('智能体已变化，手机白名单待同步')
            with db:
                db.execute('INSERT OR IGNORE INTO wx_claim VALUES (?,?,?,?,?)', claim)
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

    def state(self):
        with self._db() as db:
            admin = self._admin(db)
            bindings = [dict(x) for x in db.execute('''SELECT wxid,nickname,remark,profile FROM wx_grant
                WHERE scope=? AND owner=0 ORDER BY wxid''', (self.scope,))]
            names = self.profiles.list()
            claims = db.execute('SELECT scope,wxid,profile,owner FROM wx_claim').fetchall()
            used = {x['profile'].lower() for x in claims} | {'default'}
            return dict(admin=admin['wxid'] if admin else '', profile=admin['profile'] if admin else '',
                        bindings=bindings, profiles=names, sync_pending=self._pending(db),
                        available=[n for n in names if n.lower() not in used],
                        reserved={x['profile']: x['wxid'] for x in claims
                                  if x['scope'] == self.scope and not x['owner']})

    def room_session_identity(self, profile):
        """Expected sender and thread for a visible room in this grant's profile."""
        with self._db() as db:
            admin = self._admin(db)
            # A pending phone list update does not invalidate the committed
            # owner grant. The initial owner is committed only after the PUT.
            if not admin or (profile != 'default' and self._pending(db)):
                return None
            row = admin
            if profile != 'default':
                candidate = db.execute('SELECT wxid FROM wx_grant WHERE scope=? AND profile=? AND owner=0',
                                       (self.scope, profile)).fetchone()
                row = self._row(db, candidate['wxid']) if candidate else None
                if (not row or self.profiles.identity(profile, create=False) != row['identity']):
                    return None
                self.profiles.check_friend(profile)
            if not _person(row['wxid']):
                return None
            thread = hashlib.sha256(_session_component(row['secret']).encode()).hexdigest()[:24]
            return row['wxid'], thread

    def _check(self, event, token=None):
        try:
            sender = _sender(event, self.binding)
            if not sender:
                return None
            stamp = dt.datetime.fromisoformat(event['occurred_at'].replace('Z', '+00:00'))
            with self._db() as db:
                admin = self._admin(db)
                if not admin:
                    return None
                row = self._row(db, sender)
                if not row or not stamp.tzinfo or stamp.timestamp() < row['since']:
                    return None
                if not row['owner']:
                    if 'owner_followup' in event['data'] or 'owner_bot_quote' in event['data']:
                        return None
                    if self.profiles.identity(row['profile'], create=False) != row['identity']:
                        return None
                    self.profiles.check_friend(row['profile'])
                # The session component is stable for this grant, while the
                # event component prevents using its proof for another message.
                session = _session_component(row['secret'])
                proof = session + '.' + hmac.digest(row['secret'], _encode(event), 'sha256').hex()
                if token is not None and not hmac.compare_digest(token, proof):
                    return None
                return row, proof
        except (AccessError, TypeError, KeyError, ValueError, OSError, AttributeError, OverflowError):
            return None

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
        if not words or words[0] not in ('/授权', '/撤销', '/授权列表'):
            return None
        if not row['owner']:
            return ''
        if data['conversation']['type'] != 'contact':
            return '请在管理员私聊中管理好友授权，避免在群里公开名单。'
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
            return '每次发送一条命令\n/授权 wxid [智能体]\n/撤销 wxid\n/授权列表'
        except AccessError as exc:
            return str(exc)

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
            if claims and (len(claims) != 1 or claims[0]['owner'] or claims[0]['scope'] != self.scope
                           or claims[0]['identity'] != identity or claims[0]['profile'] != profile):
                raise AccessError('该智能体已被占用，或原智能体身份已变化')
            if approval is not None:
                return self.profiles.approve_mcp(profile, *approval)
            return self.profiles.permissions(profile)
