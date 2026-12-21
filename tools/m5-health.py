#!/usr/bin/env python3
"""Passive Debian soak for the paired OnePlus 13 clone. No ADB, event reads or writes.

Run with --endpoint https://HOST:PORT --device lab/device --output logs/health.jsonl
--seconds 86400 --interval 60. Use --summary logs/health.jsonl during or after a run.
Latency includes a fresh TLS handshake. Outage windows are estimates at sample
resolution, not proof of continuous connectivity or message delivery.
"""
import argparse
import datetime as dt
from contextlib import closing
from email.utils import parsedate_to_datetime
import http.client
import json
import math
import os
from pathlib import Path
import re
import signal
import ssl
import sys
import time
from urllib.parse import urlsplit

HEADERS = {'ledger_id': 'X-Ledger-Id', 'installation_id': 'X-Installation-Id',
           'account_id': 'X-Account-Id', 'binding_epoch': 'X-Binding-Epoch'}
CAPS = {f'{kind}.{direction}' for kind in ('text', 'image', 'native_gif', 'file')
        for direction in ('send', 'receive')} | {'contacts.read', 'room_members.read'}
MAX_SAMPLES = 100_000
MAX_BODY = 65536


def require(condition):
    if not condition:
        raise ValueError('invalid input')


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def valid_binding(obj):
    return (isinstance(obj, dict) and obj.keys() == HEADERS.keys()
            and type(obj['binding_epoch']) is int and 0 < obj['binding_epoch'] < 2**63
            and all(isinstance(obj[k], str) and re.fullmatch(r'[!-~]{1,256}', obj[k])
                    and ',' not in obj[k] for k in HEADERS if k != 'binding_epoch'))


class Changed(Exception):
    """Never continue a run under a different adapter or binding."""


class Rejected(Exception):
    pass


class Phone:
    def __init__(self, endpoint, device):
        require(re.fullmatch(r'[!-~]+', endpoint) and not any(c in endpoint for c in '@?#%\\'))
        url = urlsplit(endpoint)
        require(url.scheme == 'https' and url.hostname and not url.netloc.endswith(':')
                and url.path in ('', '/', '/v1', '/v1/') and url.port != 0)
        self.host, self.port = url.hostname, url.port or 443
        for name in ('binding.json', 'ca.pem', 'client.pem', 'client.key'):
            path = device / name
            require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= MAX_BODY)
        self.binding = json.loads((device / 'binding.json').read_bytes(), object_pairs_hook=unique)
        require(valid_binding(self.binding))
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_3
        self.tls.load_verify_locations(cafile=str(device / 'ca.pem'))
        self.tls.load_cert_chain(str(device / 'client.pem'), str(device / 'client.key'), password=b'')

    def read(self, route, timeout):
        require(route in ('status', 'capabilities'))
        headers = {'Accept': 'application/json', 'Connection': 'close'}
        if route == 'capabilities':
            headers.update({name: str(self.binding[k]) for k, name in HEADERS.items()})
        with closing(http.client.HTTPSConnection(self.host, self.port, context=self.tls, timeout=timeout)) as conn:
            conn.request('GET', '/v1/' + route, headers=headers)
            with conn.getresponse() as res:
                if res.status == 409:
                    raise Changed
                if res.status != 200:
                    raise Rejected(res.status)
                require(res.headers.get_content_type() == 'application/json')
                length = res.length
                require(length is None or 0 <= length <= MAX_BODY)
                raw = res.read(MAX_BODY + 1)
                require(len(raw) <= MAX_BODY and (length is None or length == len(raw)))
                obj = json.loads(raw.decode('utf-8'), object_pairs_hook=unique)
                require(isinstance(obj, dict))
                return obj, res.getheader('Date')


def state(value, allowed):
    return value if value in allowed else 'unknown'


def timing(row, date, last, wall_midpoint):
    # HTTP Date has second precision. Relative probe age uses the phone's own
    # clock; a wall-clock correction on Debian cannot turn into a hook outage.
    if not date:
        return
    try:
        server = parsedate_to_datetime(date)
        require(server.tzinfo is not None)
        row['clock_skew_ms'] = round((server.timestamp() - wall_midpoint) * 1000)
        if isinstance(last, str):
            stamp = dt.datetime.fromisoformat(last.replace('Z', '+00:00'))
            row['probe_age_ms'] = max(0, round((server - stamp).total_seconds() * 1000))
    except (ValueError, TypeError, OverflowError, OSError):
        pass


def check_status(phone, row, response, date, midpoint):
    row['service'] = state(response.get('service'), ('ready', 'degraded', 'starting', 'offline'))
    row['hook'] = state(response.get('hook'), ('ready', 'stalled', 'offline', 'starting'))
    row['power_lease'] = state(response.get('power_lease'), ('registered', 'unconfirmed'))
    timing(row, date, response.get('last_probe_at'), midpoint)
    if any(response.get(k) != phone.binding[k] for k in ('ledger_id', 'installation_id')):
        raise Changed
    binding = response.get('binding')
    if binding is None:
        row['binding'] = 'unverified'
        return
    if not valid_binding(binding) or binding != phone.binding:
        raise Changed
    row['binding'] = 'stable'
    row['adapter_ok'] = (response.get('wechat_build') == 3240 and
                         response.get('adapter_id') == 'wechat-3240-pjz110-u999')
    if not row['adapter_ok']:
        raise Changed
    row['ready'] = row['service'] == row['hook'] == 'ready'
    row['ok'] = row['ready'] and row['power_lease'] == 'registered'


def check_capabilities(phone, row, response):
    if not valid_binding(response.get('binding')) or response['binding'] != phone.binding:
        raise Changed
    items = response.get('items')
    require(isinstance(items, list) and len(items) <= 128)
    present = {}
    for item in items:
        require(isinstance(item, dict) and isinstance(item.get('name'), str)
                and isinstance(item.get('direction'), str) and type(item.get('enabled')) is bool)
        key = item['name'] + '.' + item['direction']
        require(key not in present)
        present[key] = item['enabled']
    # Never persist arbitrary strings from a server, even capability names.
    row['missing'] = sorted(k for k in CAPS if not present.get(k))
    row['ok'] = not row['missing']


def probe(phone, route, timeout):
    row = {'ok': False}
    started, wall = time.monotonic(), time.time()
    try:
        data, date = phone.read(route, timeout)
        if route == 'status':
            check_status(phone, row, data, date, (wall + time.time()) / 2)
        else:
            check_capabilities(phone, row, data)
    except Changed:
        row.update(binding='changed', error='identity_changed')
    except Rejected as exc:
        row.update(error='http', http_status=exc.args[0])
    except TimeoutError:
        row['error'] = 'timeout'
    except ssl.SSLError:
        row['error'] = 'tls'
    except (OSError, http.client.HTTPException):
        row['error'] = 'transport'
    except (ValueError, TypeError, RecursionError, OverflowError):
        row['error'] = 'invalid_response'
    row['ms'] = round((time.monotonic() - started) * 1000, 2)
    return row


def expired(*_):
    raise TimeoutError


def sample(phone, slot, args):
    # A single wall-time budget across at most three new connections also
    # bounds DNS, TLS, and a slow trickle of response bytes on Debian.
    result = {}
    until = time.monotonic() + args.timeout
    for key, every in [('status', 1), ('capabilities', args.cap_every), ('repeat', args.repeat_every)]:
        if not every or slot % every:
            continue
        route = 'capabilities' if key == 'capabilities' else 'status'
        if route == 'capabilities' and result['status'].get('binding') != 'stable':
            continue
        remaining = until - time.monotonic()
        if remaining <= 0:
            result[key] = {'ok': False, 'error': 'budget_elapsed'}
            continue
        try:
            signal.setitimer(signal.ITIMER_REAL, remaining)
            reading = probe(phone, route, remaining)
        except TimeoutError:
            reading = {'ok': False, 'error': 'timeout'}
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
        result[key] = reading
        if reading.get('binding') == 'changed':
            result['stopped'] = True
            break
    result['ok'] = all(reading['ok'] for key, reading in result.items() if key != 'stopped')
    return result


def observe(phone, args, out):
    start, wall = time.monotonic(), time.time()
    slot, end = 0, math.ceil(args.seconds / args.interval)
    while slot <= end:
        due = min(slot * args.interval, args.seconds)
        time.sleep(max(0, start + due - time.monotonic()))
        elapsed = time.monotonic() - start
        stamp = dt.datetime.now(dt.timezone.utc)
        row = {'sample': slot, 'scheduled': end + 1, 'interval_s': args.interval,
               'seconds': args.seconds, 'elapsed_s': round(elapsed, 3),
               'at': stamp.isoformat(timespec='milliseconds'),
               'clock_drift_ms': round((stamp.timestamp() - wall - elapsed) * 1000)}
        row.update(sample(phone, slot, args))
        print(json.dumps(row, separators=(',', ':')), file=out, flush=True)
        if row.get('stopped') or slot == end:
            return
        # Skip missed slots instead of replaying a burst when a host resumes.
        slot = min(end, max(slot + 1, math.ceil((time.monotonic() - start) / args.interval)))


def p95(values):
    return sorted(values)[math.ceil(len(values) * 0.95) - 1] if values else None


def summarize(lines):
    """Read flushed lines only. A live writer may have started the next line."""
    result = {'samples': 0, 'scheduled': 0, 'good': 0, 'ready': 0, 'lease_confirmed': 0,
              'binding_stable': 0, 'identity_changed': False, 'outage_count': 0,
              'outages': [], 'max_observed_outage_s': 0, 'skipped': 0,
              'max_abs_clock_skew_ms': None, 'max_abs_clock_drift_ms': 0,
              'max_probe_age_ms': None, 'capability_gaps': [], 'complete': False}
    latency = {name: [] for name in ('status', 'repeat', 'capabilities')}
    attempts = {name: 0 for name in latency}
    failures = attempts.copy()
    gap = None
    missing = set()
    previous = -1

    def record_gap(start, finish, open_gap):
        duration = round(finish - start, 3)
        result['outage_count'] += 1
        result['max_observed_outage_s'] = max(result['max_observed_outage_s'], duration)
        if len(result['outages']) < 100:
            result['outages'].append({'from_s': start, 'until_s': finish, 'open': open_gap})

    for line in lines:
        if not line.endswith('\n'):
            break
        row = json.loads(line, object_pairs_hook=unique)
        slot, count, elapsed = row['sample'], row['scheduled'], row['elapsed_s']
        require(type(slot) is int and type(count) is int and previous < slot < count <= MAX_SAMPLES)
        require(type(elapsed) in (float, int) and math.isfinite(elapsed) and elapsed >= result.get('elapsed_s', 0))
        status = row['status']
        if previous < 0:
            result['scheduled'] = count
            result['started_at'] = dt.datetime.fromisoformat(row['at']).isoformat()
        require(count == result['scheduled'])
        result['last_at'] = dt.datetime.fromisoformat(row['at']).isoformat()
        result['elapsed_s'] = elapsed
        result['skipped'] += slot - previous - 1
        previous = slot
        result['samples'] += 1
        result['good'] += int(row['ok'] is True)
        result['lease_confirmed'] += int(status.get('power_lease') == 'registered')
        result['binding_stable'] += int(status.get('binding') == 'stable')
        result['ready'] += int(status.get('ready') is True)
        result['identity_changed'] |= row.get('stopped') is True
        for metric, value in [('max_abs_clock_skew_ms', status.get('clock_skew_ms')),
                              ('max_abs_clock_drift_ms', row['clock_drift_ms']),
                              ('max_probe_age_ms', status.get('probe_age_ms'))]:
            if value is not None:
                require(type(value) is int)
                result[metric] = max(result[metric] or 0, abs(value))
        for name in latency:
            if name not in row:
                continue
            reading = row[name]
            attempts[name] += 1
            failures[name] += int(not reading['ok'])
            ms = reading.get('ms')
            if type(ms) in (int, float) and math.isfinite(ms) and ms >= 0:
                latency[name].append(ms)
        missing.update(CAPS.intersection(row.get('capabilities', {}).get('missing', [])))
        # Lease and capability drift are degradations, not necessarily outages.
        if not status.get('ready'):
            if gap is None:
                gap = elapsed
        elif gap is not None:
            record_gap(gap, elapsed, False)
            gap = None

    if gap is not None:
        record_gap(gap, result['elapsed_s'], True)
    result['capability_gaps'] = sorted(missing)
    result['probes'] = {name: {'attempts': attempts[name], 'failures': failures[name],
                               'p95_ms': p95(values), 'max_ms': max(values, default=None)}
                        for name, values in latency.items()}
    result['complete'] = bool(result['samples'] and previous + 1 == result['scheduled']
                              and not result['skipped'] and not result['identity_changed'])
    result['passed'] = result['complete'] and result['good'] == result['samples']
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--summary', type=Path, help='read a live or completed JSONL file without networking')
    mode.add_argument('--output', type=Path, help='create a new private JSONL file')
    parser.add_argument('--endpoint')
    parser.add_argument('--device', type=Path)
    parser.add_argument('--seconds', type=int, default=86400)
    parser.add_argument('--interval', type=int, default=60)
    parser.add_argument('--timeout', type=int, default=8, help='total seconds per sample, including additional probes')
    parser.add_argument('--cap-every', type=int, default=10, help='capability check every N samples, starting at zero')
    parser.add_argument('--repeat-every', type=int, default=30, help='second status GET every N samples, 0 disables')
    args = parser.parse_args(argv)
    if args.output:
        if not args.endpoint or not args.device:
            parser.error('--output requires --endpoint and --device')
        if not (1 <= args.seconds <= 7 * 86400 and 1 <= args.interval <= 3600
                and 1 <= args.timeout <= 30 and 1 <= args.cap_every <= MAX_SAMPLES
                and 0 <= args.repeat_every <= MAX_SAMPLES
                and math.ceil(args.seconds / args.interval) < MAX_SAMPLES):
            parser.error('invalid duration, interval, timeout or frequency')
    try:
        if args.output:
            phone = Phone(args.endpoint, args.device)
            previous = signal.signal(signal.SIGALRM, expired)
            try:
                descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, 'w', encoding='utf-8', buffering=1) as stream:
                    observe(phone, args, stream)
            finally:
                signal.signal(signal.SIGALRM, previous)
        with (args.summary or args.output).open(encoding='utf-8') as stream:
            result = summarize(stream)
        print(json.dumps(result, separators=(',', ':')), flush=True)
        return 0 if args.summary or result['passed'] else 2
    except (OSError, KeyError, AttributeError, ValueError, TypeError, RecursionError, OverflowError):
        print('Cannot open pairing/output or parse health data.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
