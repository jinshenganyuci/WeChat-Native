"""Offline checks. No paired devices, endpoints, or real certificates are used."""
import argparse
import contextlib
from email.message import Message
import importlib.util
import io
import json
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('m5_health', Path(__file__).with_name('m5-health.py'))
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)

BINDING = dict(ledger_id='masked-ledger', installation_id='masked-install',
               account_id='masked-account', binding_epoch=123)
DATE = 'Sat, 19 Dec 2026 18:15:00 GMT'
STATUS = dict(binding=BINDING, ledger_id=BINDING['ledger_id'], installation_id=BINDING['installation_id'],
              service='ready', hook='ready', power_lease='registered', adapter_id='wechat-3240-pjz110-u999',
              wechat_build=3240, last_probe_at='2026-12-19T18:14:58Z')
CAPS = dict(binding=BINDING, items=[dict(name=k.split('.')[0], direction=k.split('.')[1], enabled=True)
                                    for k in sorted(health.CAPS)])
ARGS = argparse.Namespace(timeout=8, cap_every=10, repeat_every=30, seconds=120, interval=60)


def sample(*responses, index=0):
    phone = Mock(binding=BINDING)
    phone.read.side_effect = [(v, DATE) if isinstance(v, dict) else v for v in responses]
    return health.sample(phone, index, ARGS)


def line(row, number, total=4):
    return json.dumps(dict(row, sample=number, scheduled=total, clock_drift_ms=-number,
                           elapsed_s=number * 60, at='2026-12-19T18:15:00+00:00')) + '\n'


class HealthTests(unittest.TestCase):
    def test_fresh_mtls_get_only(self):
        with TemporaryDirectory() as d, patch.object(health.ssl, 'SSLContext') as context:
            base = Path(d)
            (base / 'binding.json').write_text(json.dumps(BINDING))
            for filename in ('ca.pem', 'client.pem', 'client.key'):
                (base / filename).write_text('fixture')
            phone = health.Phone('https://127.0.0.1:38443/v1/', base)
            context.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
            self.assertEqual(context.return_value.minimum_version, ssl.TLSVersion.TLSv1_3)
            context.return_value.load_verify_locations.assert_called_once_with(cafile=str(base / 'ca.pem'))
            context.return_value.load_cert_chain.assert_called_once_with(
                str(base / 'client.pem'), str(base / 'client.key'), password=b'')
            with patch.object(health.http.client, 'HTTPSConnection') as connect:
                conn = connect.return_value
                response = conn.getresponse.return_value.__enter__.return_value
                response.status, response.headers, response.length = 200, Message(), None
                response.headers['Content-Type'] = 'application/json'
                response.getheader.return_value = DATE
                response.read.side_effect = [json.dumps(item).encode() for item in (STATUS, CAPS, STATUS)]
                self.assertTrue(health.sample(phone, 0, ARGS)['ok'])
                self.assertEqual(connect.call_count, 3)
                self.assertEqual(conn.close.call_count, 3)
                calls = conn.request.call_args_list
                self.assertEqual([c.args for c in calls], [('GET', '/v1/status'),
                                  ('GET', '/v1/capabilities'), ('GET', '/v1/status')])
                self.assertNotIn('X-Account-Id', calls[0].kwargs['headers'])
                self.assertEqual(calls[1].kwargs['headers']['X-Account-Id'], BINDING['account_id'])
                with self.assertRaises(ValueError):
                    phone.read('events', 1)
                self.assertEqual(connect.call_count, 3)

    def test_interval_and_probe_age(self):
        self.assertEqual(set(sample(STATUS, index=1)), {'status', 'ok'})
        row = sample(STATUS, CAPS, index=10)
        self.assertTrue(row['ok'])
        self.assertNotIn('repeat', row)
        self.assertEqual(row['status']['probe_age_ms'], 2000)
        self.assertFalse(row['capabilities']['missing'])
        self.assertNotIn('masked', json.dumps(row))

    def test_binding_or_adapter_change_stops(self):
        for status in (dict(STATUS, binding=dict(BINDING, binding_epoch=124)),
                       dict(STATUS, binding=dict(BINDING, binding_epoch=True)),
                       dict(STATUS, installation_id='other'), dict(STATUS, adapter_id='other')):
            row = sample(status)
            self.assertTrue(row['stopped'])
            self.assertFalse(row['ok'])
            self.assertEqual(set(row), {'ok', 'stopped', 'status'})
        row = sample(STATUS, dict(CAPS, binding=dict(BINDING, account_id='other')))
        self.assertTrue(row['stopped'])
        self.assertNotIn('repeat', row)
        self.assertNotIn('masked', json.dumps(row))

    def test_missing_binding_is_degraded_without_secondary_bound_read(self):
        row = sample(dict(STATUS, binding=None), STATUS)
        self.assertFalse(row['ok'])
        self.assertNotIn('capabilities', row)
        self.assertEqual(row['status']['binding'], 'unverified')
        self.assertTrue(row['repeat']['ok'])

    def test_redaction_and_intermittent_failure(self):
        extra = dict(name='masked', direction='read', enabled=True)
        disabled = dict(CAPS, items=CAPS['items'][1:] + [extra])
        row = sample(STATUS, disabled, OSError('masked'))
        self.assertFalse(row['ok'])
        self.assertEqual(row['repeat']['error'], 'transport')
        self.assertEqual(len(row['capabilities']['missing']), 1)
        bad = sample(dict(STATUS, power_lease='masked', service='masked', hook='masked'), index=1)
        report = health.summarize([line(row, 0, 2), line(bad, 1, 2)])
        self.assertNotIn('masked', json.dumps([row, bad, report]))
        self.assertTrue(report['complete'])
        self.assertFalse(report['passed'])
        self.assertEqual(report['probes']['repeat']['failures'], 1)
        self.assertEqual(report['outage_count'], 1)
        self.assertTrue(report['outages'][0]['open'])

    def test_summary_sampled_outages_and_partial_final_write(self):
        good = sample(STATUS, index=1)
        bad = sample(TimeoutError(), index=1)
        rows = [line(data, i) for i, data in enumerate([good, bad, bad, good])]
        summary = health.summarize(rows)
        self.assertEqual(summary['outages'], [{'from_s': 60, 'until_s': 180, 'open': False}])
        self.assertEqual(summary['max_observed_outage_s'], 120)
        self.assertEqual(summary['max_abs_clock_drift_ms'], 3)
        self.assertEqual(summary['probes']['status']['failures'], 2)
        self.assertEqual(health.p95(list(range(1, 21))), 19)
        self.assertFalse(health.summarize(rows[:3] + ['{"sample":'])['complete'])
        skipped = health.summarize([rows[0], rows[-1]])
        self.assertFalse(skipped['complete'])
        self.assertEqual(skipped['skipped'], 2)

    def test_observe_skips_missed_slots_and_samples_end(self):
        clock = [0]

        def tick(seconds):
            clock[0] += seconds

        def read(*args):
            tick(68)
            return {'ok': True, 'status': {'ready': True, 'ok': True}}

        with patch.object(health, 'sample', side_effect=read), patch.object(
                health.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(health.time, 'sleep', side_effect=tick):
            stream = io.StringIO()
            health.observe(None, ARGS, stream)
            rows = [json.loads(row) for row in stream.getvalue().splitlines()]
        self.assertEqual([r['sample'] for r in rows], [0, 2])
        self.assertEqual(rows[-1]['elapsed_s'], 120)

    def test_summary_never_needs_pairing_and_output_is_exclusive(self):
        with TemporaryDirectory() as d, patch.object(health, 'Phone') as phone, contextlib.redirect_stdout(
                io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            path = Path(d) / 'sample.jsonl'
            path.write_text(line(sample(STATUS, index=1), 0, 1))
            self.assertEqual(health.main(['--summary', str(path)]), 0)
            self.assertTrue(json.loads(output.getvalue())['passed'])
            phone.assert_not_called()
            args = ['--output', str(path), '--endpoint', 'https://example.invalid', '--device', d]
            self.assertEqual(health.main(args), 1)
            phone.return_value.read.assert_not_called()
            with self.assertRaises(SystemExit):
                health.main(args + ['--interval', '0'])
            with self.assertRaises(SystemExit):
                health.main(args + ['--seconds', '999999999'])
