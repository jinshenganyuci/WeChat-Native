"""Profile-local approval checks. No discovery, connections or real credentials."""
from datetime import datetime, timedelta, timezone
import ipaddress
import os
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from wechat_native.compat import native
from wechat_native.core.access import AccessError
from wechat_native.hermes.friend_mcp import MCPApprovals, mcp_ssl_context, validate_group_candidate


LAN = str(ipaddress.IPv4Address(0x0A030204))
UC = 'shiyun_uc'
TG = 'tg_channels'
ALIST = 'alist_guest'


def bearer(server, port, scheme='http'):
    return dict(url=f'{scheme}://{LAN}:{port}/mcp', strict_redirect_headers=True,
                headers={'Authorization': 'Bearer $' + '{MCP_' + server.upper() + '_API_KEY}'})


def certificate(*, ca=True):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key

    key = generate_private_key(SECP256R1())
    issuer = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'fixture CA')])
    now = datetime.now(timezone.utc)
    return (x509.CertificateBuilder().subject_name(issuer).issuer_name(issuer)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.home = root / 'group-fixture'
        self.home.mkdir(mode=0o700)
        self.policy = MCPApprovals(root / 'state', {'account': 'fixture'})
        self.env = {'MCP_SHIYUN_UC_API_KEY': 'fixture-only-uc',
                    'MCP_TG_CHANNELS_API_KEY': 'fixture-only-telegram'}
        self.save_env()
        # Only the host parser and the built-in alias list are substituted.
        # Production profile creation and the real parser are covered in the
        # isolated Hermes integration suite.
        overrides = patch.dict(vars(native), {'load_env_file': lambda path: self.env.copy(),
                                             'BUILTIN_TOOL_NAMES': (), 'BUILTIN_TOOLSET_NAMES': (),
                                             '_LEGACY_TOOLSET_MAP': {}})
        overrides.start()
        self.addCleanup(overrides.stop)

    def save_env(self):
        file = self.home / '.env'
        file.write_text(''.join(f'{k}="{v}"\n' for k, v in self.env.items()))
        file.chmod(0o600)

    def inspect(self, entries, *, group=True, identity='first'):
        key = 'wechat_group_mcp' if group else 'mcp_servers'
        rows, _ = self.policy.inspect(self.home, self.home.name, identity, {key: entries}, self.env, group=group)
        return {row['name']: row for row in rows}

    def record(self, row, approved=True):
        self.policy.record(self.home.name, 'first', row['name'], row['fingerprint'], approved)

    def resolve(self, entries, rows):
        return self.policy.group_entries(self.home, self.home.name, 'first', {'wechat_group_mcp': entries},
                                         list(rows.values()))

    def test_approved_servers_are_scoped_and_rotation_is_per_service(self):
        services = {
            UC: dict(bearer(UC, 8766), download_origins=[f'http://{LAN}:8081']),
            TG: dict(bearer(TG, 18876, 'https'), protocol='legacy'),
            ALIST: {'url': f'http://{LAN}:5279/api/fs'},
            'private_memory': {'url': f'http://{LAN}/mcp'},
        }
        rows = self.inspect(services)
        self.assertFalse(rows['private_memory']['eligible'])
        self.assertTrue(rows[UC]['insecure_lan'])
        self.assertEqual(rows[UC]['download_origins'], [f'http://{LAN}:8081'])
        self.assertEqual(rows[TG]['protocol'], 'legacy')
        self.assertNotIn('fixture-only', repr(rows))
        self.assertNotIn('Authorization', repr(rows))
        self.assertEqual(self.resolve(services, rows), {})
        for name in (UC, TG, ALIST):
            self.assertTrue(rows[name]['eligible'])
            self.record(rows[name])
        current = self.inspect(services)
        self.assertEqual(set(self.resolve(services, current)), {UC, TG, ALIST})
        self.assertEqual(self.resolve(services, current)[UC]['headers'], {'Authorization': 'Bearer fixture-only-uc'})
        self.assertNotIn('headers', self.resolve(services, current)[ALIST])
        self.assertNotIn('fixture-only', repr(services))
        self.assertNotIn(b'fixture-only', self.policy.path.read_bytes())
        self.assertFalse(self.inspect({TG: services[TG]}, group=False)[TG]['approved'])
        self.assertFalse(self.inspect(services, identity='second')[TG]['approved'])
        self.env['MCP_SHIYUN_UC_API_KEY'] = 'rotated-uc'
        self.save_env()
        self.assertEqual(set(self.resolve(services, current)), {TG, ALIST})
        self.assertFalse(self.inspect(services)[UC]['approved'])
        self.assertTrue(self.inspect(services)[TG]['approved'])
        self.record(current[TG], False)
        self.assertEqual(set(self.resolve(services, current)), {ALIST})
        services[ALIST]['download_origins'] = [f'http://{LAN}:5279']
        self.assertEqual(self.resolve(services, current), {})

    def test_ca_is_pinned_verified_and_consumed_without_disabling_tls(self):
        folder = self.home / 'mcp-ca'
        folder.mkdir(mode=0o700)
        ca = folder / 'example.pem'
        ca.write_bytes(certificate())
        ca.chmod(0o600)
        services = {TG: dict(bearer(TG, 18876, 'https'), protocol='legacy', ssl_verify=str(ca))}
        row = self.inspect(services)[TG]
        self.assertTrue(row['has_ca'])
        self.assertNotIn(str(self.home), repr(row))
        self.assertTrue(self.inspect(services, group=False)[TG]['eligible'])
        self.record(row)
        approved = self.resolve(services, self.inspect(services))[TG]
        ctx = mcp_ssl_context(approved)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        ca.write_bytes(certificate())
        self.assertFalse(self.inspect(services)[TG]['approved'])
        with self.assertRaises(AccessError):
            mcp_ssl_context(approved)
        ca.chmod(0o666)
        self.assertFalse(self.inspect(services)[TG]['eligible'])
        ca.chmod(0o600)
        os.link(ca, folder / 'hard.crt')
        self.assertFalse(self.inspect(services)[TG]['eligible'])
        ca.unlink()
        ca.symlink_to(folder / 'hard.crt')
        self.assertFalse(self.inspect(services)[TG]['eligible'])
        ca.unlink()
        ca.write_bytes(b'not a certificate')
        self.assertFalse(self.inspect(services)[TG]['eligible'])
        for bad in [False, None, 0, 'mcp-ca/example.pem', str(folder / '..' / 'mcp-ca' / 'hard.crt'),
                    str(self.home / '.env'), str(folder / 'hard.crt') + '/..', '/etc/passwd']:
            with self.subTest(value=bad):
                entry = dict(services[TG], ssl_verify=bad)
                self.assertFalse(self.inspect({TG: entry})[TG]['eligible'])

    def test_no_loopback_link_local_plaintext_dns_alias_or_credential_injection(self):
        entry = bearer(UC, 8766)
        for group in (True, False):
            self.assertTrue(self.inspect({UC: entry}, group=group)[UC]['eligible'])
            for host in ('localhost', '127.0.0.1', '[::1]', '169.254.169.254', '0177.0.0.1',
                         '2130706433', 'example.invalid', '8.8.8.8', '100.64.1.2', '[::ffff:127.0.0.1]',
                         'user@' + LAN, LAN + ':00001', LAN + '/x/..', LAN + '/x%2fy'):
                with self.subTest(group=group, host=host):
                    fake = dict(entry, url='http://' + host + '/mcp')
                    self.assertFalse(self.inspect({UC: fake}, group=group)[UC]['eligible'])
            for forbidden in ('private_memory', 'company-memory', 'YUNDIAN_NAS', 'playwright_vps', 'wechat_native',
                              'wechat_group_resources', 'wechat_favorites', 'wechat_send'):
                self.assertFalse(self.inspect({forbidden: {'url': entry['url']}}, group=group)[forbidden]['eligible'])
        for change in ({'headers': {'Authorization': 'Bearer literal'}}, {'headers': {}},
                       {'headers': {'Authorization': 'Bearer $' + '{OPENAI_API_KEY}'}},
                       {'strict_redirect_headers': False}, {'protocol': 'command'}, {'command': 'unsafe'},
                       {'download_origins': ['http://localhost']}, {'download_origins': [entry['url']]},
                       {'download_origins': ['http://u:p@' + LAN]}, {'_server': TG}):
            with self.subTest(fields=list(change)):
                row = self.inspect({UC: {**entry, **change}})[UC]
                self.assertFalse(row['eligible'])
                self.assertNotIn('literal', repr(row))
        rows, _ = self.policy.inspect(self.home, self.home.name, 'first', {'mcp_servers': {UC: entry}},
                                      self.env, group=True)
        self.assertEqual(rows, [])
        (self.home / '.env').write_text('MCP_SHIYUN_UC_API_KEY=$' + '{OWNER_TOKEN}\n')
        self.assertFalse(self.inspect({UC: entry})[UC]['eligible'])

    def test_webui_preview_validates_the_same_guest_and_bearer_boundaries(self):
        entry = bearer(UC, 8766)
        validate_group_candidate(self.home, UC, entry, 'new-token')
        for token in ('', None, 'x\r\nX: 1', '$' + '{MCP_SHIYUN_UC_API_KEY}'):
            with self.assertRaises(AccessError):
                validate_group_candidate(self.home, UC, entry, token)
        for name in ('alist', ALIST):
            for path in ('/api/fs', '/mcp', ''):
                guest = {'url': f'http://{LAN}:5279' + path}
                validate_group_candidate(self.home, name, guest, None)
                for change in ({'headers': entry['headers']}, {'tools': {'include': ['fs_remove']}},
                               {'url': f'http://{LAN}/api/auth/login'}):
                    with self.assertRaises(AccessError):
                        validate_group_candidate(self.home, name, {**guest, **change}, None)
                with self.assertRaises(AccessError):
                    validate_group_candidate(self.home, name, guest, 'token')
