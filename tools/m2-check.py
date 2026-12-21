#!/usr/bin/env python3
"""Isolated M2 exercise. No target, endpoint, message or file path arguments."""
import argparse
import datetime as dt
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
import struct
import sys
import tempfile
import time
import zlib

ROOT = Path(__file__).resolve().parents[1]
LAB = ROOT / 'out/m2-lab'
STATE = ROOT / 'out/m2-check'
FIXTURES = ROOT / 'android/app/src/debug/res/raw'
KINDS = ('text', 'image', 'native_gif', 'file')
TARGET = {'type': 'contact', 'id': 'filehelper'}
STATES = {'queued', 'preparing', 'submitting', 'unknown', 'sent', 'failed', 'expired', 'cancelled'}
MANIFEST = {
    'file': ('m1_check_3240.bin', 'application/octet-stream',
             '2bcecb82db3c49943c3600dc8e391d6913f5b04b75e9d0719cae59970c2a8453'),
    'native_gif': ('orbit_m1.gif', 'image/gif',
                   'f9fc8b394e90b3e966537efbdedd4ddc093ea67c48046e6e392237066b3dcfd9'),
}
BINDING_HEADERS = {'ledger_id': 'X-Ledger-Id', 'installation_id': 'X-Installation-Id',
                   'account_id': 'X-Account-Id', 'binding_epoch': 'X-Binding-Epoch'}
TEXT = 'Hermes M2 · 3240 · filehelper'


class Stop(Exception):
    """Only locally selected, non-sensitive status strings are printed."""


class Rejected(Stop):
    def __init__(self, status):
        self.status = status
        super().__init__('http_' + str(status))


def require(ok, reason='invalid_response'):
    if not ok:
        raise Stop(reason)


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fixture(kind):
    if kind == 'image':
        def chunk(tag, data):
            return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data))
        data = bytearray()
        for y in range(96):
            data.append(0)
            for x in range(128):
                dot = (x - 64)**2 + (y - 48)**2 < 21**2
                data.extend((255, 190, 65) if dot else (20, 66 + y, 115 + x))
        hdr = struct.pack('>IIBBBBB', 128, 96, 8, 2, 0, 0, 0)
        png = bytes.fromhex('89504e470d0a1a0a') + chunk(b'IHDR', hdr)
        return 'm2_check.png', 'image/png', png + chunk(b'IDAT', zlib.compress(data)) + chunk(b'IEND', b'')
    name, mime, digest = MANIFEST[kind]
    data = (FIXTURES / name).read_bytes()
    require(sha(data) == digest, 'fixture_mismatch')
    return name, mime, data


def load(name):
    try:
        fd = os.open(STATE / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600 and
                st.st_uid == os.geteuid() and st.st_nlink == 1 and st.st_size < 4 << 20,
                'unsafe_record')
        obj = json.load(f)
        require(isinstance(obj, dict), 'invalid_record')
        return obj


def save(name, obj):
    fd, tmp = tempfile.mkstemp(dir=STATE, prefix='.pending-')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(encode(obj))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE / name)
        directory = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


def identity(b):
    require(isinstance(b, dict) and b.keys() == BINDING_HEADERS.keys(), 'binding_unavailable')
    require(type(b['binding_epoch']) is int and b['binding_epoch'] > 0, 'invalid_binding')
    fields = {header: str(b[k]) for k, header in BINDING_HEADERS.items()}
    require(all(re.fullmatch(r'[!-~]{1,256}', value) for value in fields.values()), 'invalid_binding')
    return fields


class Phone:
    def __init__(self):
        try:
            self.host = str(ipaddress.IPv4Address(os.environ.get('HERMES_PHONE_IP', '')))
        except ValueError:
            raise Stop('set HERMES_PHONE_IP to the phone IPv4 address') from None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_verify_locations(cafile=str(LAB / 'ca.pem'))
        ctx.load_cert_chain(str(LAB / 'client.pem'), str(LAB / 'client.key'))
        self.ctx = ctx
        self.client = sha((LAB / 'client.pem').read_bytes())

    def request(self, method, path, expected=200, binding=None, body=None, headers=None, mode='json'):
        fields = identity(binding) if binding is not None else {}
        if isinstance(body, dict):
            fields['Content-Type'] = 'application/json'
            body = encode(body)
        fields.update(headers or {})
        # Direct HTTPSConnection never follows redirects or uses ambient proxy settings.
        conn = http.client.HTTPSConnection(self.host, 38443, timeout=8, context=self.ctx)
        try:
            conn.request(method, '/v1/' + path, body, fields)
            with conn.getresponse() as response:
                if response.status != expected:
                    raise Rejected(response.status)
                if mode == 'hint':
                    require(response.headers.get_content_type() == 'text/event-stream')
                    require(response.readline(80).strip() == b'event: hint')
                    match = re.fullmatch(rb'data: ([0-9]{1,19})', response.readline(80).strip())
                    require(match and response.readline(4) in (b'\n', b'\r\n'))
                    return int(match[1])
                raw = response.read((2 << 20) + 1)
                require(len(raw) <= 2 << 20)
                if mode == 'bytes':
                    return response.headers, raw
                require(response.headers.get_content_type() == 'application/json')
                obj = json.loads(raw)
                require(isinstance(obj, dict))
                return obj
        finally:
            conn.close()

    def status(self):
        status = self.request('GET', 'status')
        names = {'ready', 'offline', 'online', 'degraded', 'unbound', 'starting', 'stalled', 'disabled', 'unknown'}
        service, hook = (x if x in names else 'unknown' for x in (status.get('service'), status.get('hook')))
        b = status.get('binding')
        if b is not None:
            identity(b)
            require(all(status.get(k) == b[k] for k in ('ledger_id', 'installation_id')), 'binding_changed')
        lease = status.get('power_lease')
        print('mtls=tls1.3 service={} hook={} binding={} build={} power_lease={}'.format(
            service, hook, 'present' if b else 'absent',
            '3240' if status.get('wechat_build') == 3240 else 'unverified',
            lease if lease in ('registered','unconfirmed') else 'unverified'), flush=True)
        return status


def verify_download(phone, binding, media_id, data):
    path = 'media/' + media_id
    h, _ = phone.request('HEAD', path, binding=binding, mode='bytes')
    tag = h.get('ETag', '')
    require(h.get('Content-Length') == str(len(data)) and h.get('Accept-Ranges') == 'bytes' and
            h.get('X-Content-SHA256') == sha(data) and re.fullmatch(r'"[a-f0-9]{64}"', tag))
    split = len(data) // 2
    result = bytearray()
    for start, end in ((0, split-1), (split, len(data)-1)):
        fields = {'Range': 'bytes={}-{}'.format(start, end), 'If-Range': tag}
        rh, raw = phone.request('GET', path, 206, binding, headers=fields, mode='bytes')
        require(rh.get('ETag') == tag and rh.get('X-Content-SHA256') == sha(data) and
                rh.get('Content-Length') == str(end-start+1) and len(raw) == end-start+1 and
                rh.get('Content-Range') == 'bytes {}-{}/{}'.format(start, end, len(data)))
        result.extend(raw)
    require(sha(result) == sha(data), 'download_mismatch')
    print('media=verified range=ok digest=ok', flush=True)


def upload(phone, name, rec):
    kind, b = rec['kind'], rec['binding']
    filename, mime, data = fixture(kind)
    digest = sha(data)
    require(rec['fixture'] == digest, 'fixture_mismatch')
    if 'upload' not in rec:
        manifest = {'binding': b, 'kind': kind, 'bytes': len(data), 'sha256': digest,
                    'mime_type': mime, 'filename': filename}
        obj = phone.request('POST', 'uploads', 201, body=manifest)
        require(obj['binding'] == b and obj['offset'] == 0 and re.fullmatch('u_[0-9a-f]{32}', obj['upload_id']))
        rec['upload'] = obj['upload_id']
        save(name, rec)
    require(re.fullmatch('u_[0-9a-f]{32}', rec['upload']), 'invalid_record')
    path = 'uploads/' + rec['upload']

    def query_offset():
        h, _ = phone.request('HEAD', path, binding=b, mode='bytes')
        offset = int(h['Upload-Offset'])
        require(0 <= offset <= len(data))
        return offset

    offset = query_offset()
    block = min(8192, (len(data)+1)//2)
    while offset < len(data):
        chunk = data[offset:offset+block]
        headers = {'Content-Type': 'application/octet-stream', 'Upload-Offset': str(offset)}
        h, _ = phone.request('PATCH', path, 204, b, chunk, headers, mode='bytes')
        offset += len(chunk)
        require(h.get('Upload-Offset') == str(offset) and query_offset() == offset, 'offset_mismatch')
        print('upload={}%'.format(offset * 100 // len(data)), flush=True)
    media = phone.request('POST', path + '/complete', binding=b)
    require(media['binding'] == b and media['bytes'] == len(data) and media['kind'] == kind and
            media['sha256'] == digest and media['mime_type'] == mime and media['quality'] == 'original' and
            re.fullmatch('m_[0-9a-f]{32}', media['media_id']))
    verify_download(phone, b, media['media_id'], data)
    return {'type': kind, 'media_id': media['media_id'], 'sha256': digest}


def by_key(phone, rec):
    return phone.request('GET', 'actions/by-key', binding=rec['binding'],
                         headers={'Idempotency-Key': rec['key']})


def poll(phone, rec, action, wait):
    first = action['action_id']
    require(re.fullmatch(r'[a-zA-Z0-9_~-][a-zA-Z0-9._~-]{0,255}', first) and first != 'by-key')
    until = time.monotonic() + wait
    previous = None
    while True:
        state = action['state']
        require(action['binding'] == rec['binding'] and action['action_id'] == first and state in STATES)
        if state != previous:
            print('kind={} state={}'.format(rec['kind'], state), flush=True)
            previous = state
        if state in ('sent', 'failed', 'expired', 'cancelled'):
            return 0 if state == 'sent' else 1
        if not wait or time.monotonic() >= until:
            return 2
        time.sleep(1)
        action = phone.request('GET', 'actions/' + first, binding=rec['binding'])


def action_check(phone, status, kind, send):
    b = status.get('binding')
    identity(b)
    name = kind + '.json'
    rec = load(name)
    if rec is not None:
        require(rec['client'] == phone.client and rec['binding'] == b, 'binding_changed')
        require(rec['kind'] == kind and re.fullmatch(r'm2-[a-f0-9]{32}', rec['key']), 'invalid_record')
    if not send:
        require(rec is not None, 'no_local_record')
        return poll(phone, rec, by_key(phone, rec), 0)

    if rec is not None and rec.get('attempted'):
        # An interrupted POST may have committed. Never replay it on a new
        # transport, even if the by-key lookup returns a transient 404.
        print('request=lookup_only', flush=True)
        return poll(phone, rec, by_key(phone, rec), 20)
    require(status.get('hook') == 'ready' and status.get('wechat_build') == 3240 and
            status.get('adapter_id') == 'wechat-3240-pjz110-u999', 'hook_not_ready')
    if rec is None:
        deadline = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
        rec = {'kind': kind, 'client': phone.client, 'binding': b,
               'key': 'm2-' + secrets.token_hex(16), 'deadline': deadline.isoformat(timespec='seconds'),
               'fixture': sha(TEXT.encode() if kind == 'text' else fixture(kind)[2]), 'attempted': False}
        save(name, rec)
    require(rec['attempted'] is False, 'invalid_record')
    require(dt.datetime.fromisoformat(rec['deadline']) > dt.datetime.now(dt.timezone.utc), 'deadline_expired')
    if kind == 'text':
        require(rec['fixture'] == sha(TEXT.encode()), 'fixture_mismatch')
        content = {'type': kind, 'text': TEXT}
    else:
        content = upload(phone, name, rec)
    body = {'binding': b, 'action': 'send', 'target': TARGET, 'content': content,
            'offline_policy': 'reject', 'deadline': rec['deadline']}
    require(rec.get('body', body) == body, 'record_mismatch')
    rec.update(body=body, attempted=True)
    save(name, rec)
    try:
        action = phone.request('POST', 'actions', 202, body=body, headers={'Idempotency-Key': rec['key']})
    except Rejected as exc:
        # Only an explicit rejection without acceptance can be tried on a
        # subsequent manual invocation, under the original key and deadline.
        if exc.status in (403, 422, 429, 503, 507):
            try:
                action = by_key(phone, rec)
            except Rejected as lookup:
                if lookup.status == 404:
                    rec['attempted'] = False
                    save(name, rec)
                raise exc
        else:
            raise
    except (OSError, http.client.HTTPException, ValueError, Stop):
        print('response=uncertain request=lookup_only', flush=True)
        action = by_key(phone, rec)
    return poll(phone, rec, action, 25)


def page(phone, binding, cursor):
    obj = phone.request('GET', 'events?after={}&limit=50'.format(cursor), binding=binding)
    require(obj['binding'] == binding and isinstance(obj['items'], list) and len(obj['items']) <= 50)
    seen = set()
    for event in obj['items']:
        cursor += 1
        require(event['binding'] == binding and event['seq'] == cursor and event['event_id'] not in seen,
                'event_gap')
        require(event['type'] != 'gap', 'event_gap')
        seen.add(event['event_id'])
    require(obj['next_after'] == cursor and (not obj['has_more'] or obj['items']), 'event_gap')
    return obj


def event_check(phone, binding):
    identity(binding)
    name = 'events.json'
    saved = load(name)
    cursor = 0
    if saved is not None:
        require(saved['client'] == phone.client and saved['binding'] == binding, 'binding_changed')
        cursor = saved['after']
        require(type(cursor) is int and cursor >= 0, 'invalid_record')
    hint = phone.request('GET', 'events/stream', binding=binding, mode='hint')
    require(hint >= cursor, 'event_gap')
    print('sse=hint stream=closed', flush=True)
    count = 0
    for _ in range(32):
        p = page(phone, binding, cursor)
        # Each request uses a new TLS connection. Only the retained prefix of
        # the page must match, since the stream may have grown meanwhile.
        again = page(phone, binding, cursor)
        require(again['items'][:len(p['items'])] == p['items'], 'replay_mismatch')
        count += len(p['items'])
        cursor = p['next_after']
        require(p['has_more'] or cursor >= hint, 'event_gap')
        # Only the lab client's action stream is eligible for this diagnostic.
        # Never record or acknowledge a chat page on its behalf.
        require(all(e['type'] == 'action.changed' and e['data']['binding'] == binding
                    for e in p['items']), 'unexpected_event_stream')
        save(name, {'client': phone.client, 'binding': binding, 'after': cursor, 'page': p})
        ack = phone.request('POST', 'events/ack', binding=binding, body={'after': cursor})
        require(ack['binding'] == binding and ack['after'] == cursor, 'ack_mismatch')
        if not p['has_more']:
            print('events={} reconnect=ok ack=ok'.format(count), flush=True)
            return 0
    raise Stop('page_limit')


def main():
    parser = argparse.ArgumentParser(description='M2 isolated filehelper diagnostics',
                                     epilog='Set HERMES_PHONE_IP to the phone IPv4 address.')
    subs = parser.add_subparsers(dest='command')
    subs.add_parser('status')
    subs.add_parser('events')
    for name in ('check', 'send'):
        subs.add_parser(name).add_argument('kind', choices=KINDS)
    args = parser.parse_args()
    os.umask(0o077)
    phone = Phone()
    status = phone.status()
    if args.command in (None, 'status'):
        return 0
    if args.command == 'check' and not STATE.exists():
        raise Stop('no_local_record')
    if args.command != 'check':
        STATE.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(directory)
        require(stat.S_IMODE(st.st_mode) == 0o700 and st.st_uid == os.geteuid(), 'unsafe_directory')
        # Serialize the full read-modify-POST sequence, including invocations
        # racing to create the first local idempotency key.
        if args.command == 'check':
            return action_check(phone, status, args.kind, False)
        lock = os.open('.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.command == 'events':
                return event_check(phone, status.get('binding'))
            return action_check(phone, status, args.kind, True)
        finally:
            os.close(lock)
    finally:
        os.close(directory)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Stop as exc:
        print('error=' + str(exc), file=sys.stderr)
    except ssl.SSLError:
        print('error=tls', file=sys.stderr)
    except BlockingIOError:
        print('error=busy', file=sys.stderr)
    except (TimeoutError, http.client.HTTPException, ConnectionError):
        print('error=transport', file=sys.stderr)
    except FileNotFoundError:
        print('error=missing_local_file', file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, UnicodeError, OverflowError):
        print('error=io_or_invalid_data', file=sys.stderr)
    except KeyboardInterrupt:
        print('error=interrupted', file=sys.stderr)
    sys.exit(1)
