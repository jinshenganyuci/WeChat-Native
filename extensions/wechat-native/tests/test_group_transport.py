"""Exercise the actual HTTP codec without creating any network connection."""
import io
import json
import socket
import ssl
import unittest
from unittest.mock import Mock, patch

from wechat_native.hermes import group_transport as transport


NAS = 'http://192.168.44.10:8766'
STREAM = '/s/' + 'a' * 43
DRIVE = {'_server': 'shiyun_uc', 'url': NAS + '/mcp', 'headers': {'Authorization': 'Bearer fixture-local'}}
GUEST = {'_server': 'alist_guest', 'url': NAS + '/api/fs/'}
PUBLIC = 'https://cdn.example.org/file?sign=test'
TG = dict(DRIVE, _server='tg_channels', url='https://10.1.2.3:18876/mcp', protocol='legacy')
FILE = TG['url'] + '/files/81234567-1234-1234-1234-123456789abc'


class Peer:
    """The TCP socket in http.client.HTTPConnection. No sockets opened."""
    def __init__(self, body=b'', *, status=200, headers=()):
        self.data = bytearray()
        packet = [f'HTTP/1.1 {status} Fixture', 'Connection: close', *headers, '', '']
        self.wire = io.BytesIO('\r\n'.join(packet).encode() + body)
        self.peer = self.sni = None

    def connect(self, destination):
        self.peer = destination

    def settimeout(self, _):
        pass

    def sendall(self, data):
        self.data.extend(data)

    def makefile(self, _):
        return self.wire

    def close(self):
        pass


def context():
    def wrap(sock, *, server_hostname):
        sock.sni = server_hostname
        return sock
    return Mock(check_hostname=True, verify_mode=ssl.CERT_REQUIRED, wrap_socket=wrap)


def message(value, *extra_headers):
    return Peer(json.dumps(value).encode(), headers=('Content-Type: application/json', *extra_headers))


def rpc(rid, result, *headers):
    return message({'jsonrpc': '2.0', 'id': rid, 'result': result}, *headers)


def answer(ip):
    family = socket.AF_INET6 if ':' in ip else socket.AF_INET
    return (family, socket.SOCK_STREAM, 0, '', (ip, 443))


class GroupTransportTests(unittest.TestCase):
    def setUp(self):
        self.peers = []
        self.network = self.start_patch('socket.socket', side_effect=self._connect)
        self.dns = self.start_patch('socket.getaddrinfo', return_value=[answer('8.8.8.8')])
        self.ca = self.start_patch('wechat_native.hermes.friend_mcp.mcp_ssl_context', return_value=context())
        self.web = self.start_patch('ssl.create_default_context', return_value=context())

    def start_patch(self, name, **options):
        mock = patch(name, **options)
        self.addCleanup(mock.stop)
        return mock.start()

    def _connect(self, *args):
        self.assertTrue(self.peers, 'unexpected request')
        return self.peers.pop(0)

    def test_legacy_streamable_mcp_with_sse_notifications_and_embedded_json(self):
        init = rpc(1, {'protocolVersion': '2025-03-26'}, 'Mcp-Session-Id: isolated')
        notification = Peer(status=202)
        payload = {'items': [{'name': 'catalog'}]}
        result = {'content': [{'type': 'text', 'text': json.dumps(payload)}]}
        data = json.dumps({'jsonrpc': '2.0', 'id': 2, 'result': result}).encode()
        tool = Peer(b': ping\n\nid: 1\ndata:\n\ndata: {"method":"notifications/progress"}\n\n'
                    b'event: message\ndata: ' + data + b'\n\n', headers=('Content-Type: text/event-stream',))
        self.peers.extend((init, notification, tool))
        self.assertEqual(transport.call(TG, 'list_channels', {}), payload)
        self.assertEqual(3, self.ca.call_count)
        self.assertNotIn(b'Mcp-Session-Id', init.data)
        self.assertIn(b'MCP-Protocol-Version: 2025-06-18', init.data)
        for req in (init, notification, tool):
            self.assertEqual(('10.1.2.3', 18876), req.peer)
            self.assertEqual('10.1.2.3', req.sni)
            self.assertIn(b'Authorization: Bearer fixture-local', req.data)
            self.assertTrue(req.data.startswith(b'POST /mcp HTTP/1.1'))
        for req in (notification, tool):
            self.assertIn(b'Mcp-Session-Id: isolated', req.data)
            self.assertIn(b'MCP-Protocol-Version: 2025-03-26', req.data)
        self.assertEqual('notifications/initialized', json.loads(notification.data.split(b'\r\n\r\n')[1])['method'])
        self.assertEqual({'name': 'list_channels', 'arguments': {}}, json.loads(tool.data.split(b'\r\n\r\n')[1])['params'])
        self.dns.assert_not_called()

    def test_stateless_mcp_and_private_response_data(self):
        for payload in ({'name': 'safe'}, {'echo': 'fixture-local'}):
            self.peers.extend((rpc(1, {'protocolVersion': '2025-06-18'}), Peer(status=204),
                               rpc(2, {'structuredContent': payload})))
            if 'echo' not in payload:
                self.assertEqual(payload, transport.call(DRIVE, 'uc_browse', {}))
            else:
                with self.assertRaises(transport.ResourceError) as err:
                    transport.call(DRIVE, 'uc_browse', {})
                self.assertNotIn('fixture-local', str(err.exception))
        self.ca.assert_not_called()

    def test_limited_to_reviewed_tools_no_redirects_and_no_credentialed_guest(self):
        for entry, tool in ((DRIVE, 'uc_delete'), (DRIVE, 'quark_download'),
                            (dict(DRIVE, tools={'include': []}), 'uc_download'),
                            (dict(DRIVE, tools={'exclude': ['uc_browse']}), 'uc_browse'),
                            (dict(TG, url='https://127.0.0.1/mcp'), 'list_channels')):
            with self.assertRaises(transport.ResourceError):
                transport.call(entry, tool, {})
        for entry, method in ((GUEST, 'upload'), (GUEST, '../get'), (dict(GUEST, headers=DRIVE['headers']), 'list')):
            with self.assertRaises(transport.ResourceError):
                transport.guest(entry, method, {})
        self.network.assert_not_called()
        self.peers.append(Peer(status=302, headers=('Location: ' + PUBLIC,)))
        with self.assertRaises(transport.ResourceError):
            transport.call(DRIVE, 'uc_browse', {})
        self.assertEqual(self.network.call_count, 1)
        self.dns.assert_not_called()

    def test_alist_rest_only_guest_and_fixed_anonymous_paths(self):
        for name in ('me', 'list', 'search', 'get'):
            result = {'code': 200, 'data': {'role': 1}}
            req = message(result)
            self.peers.append(req)
            self.assertEqual(result, transport.guest(GUEST, name, {}))
            path = 'GET /api/me' if name == 'me' else 'POST /api/fs/' + name
            self.assertTrue(req.data.startswith((path + ' HTTP/1.1').encode()))
            self.assertNotIn(b'Authorization', req.data)
            self.assertNotIn(b'Cookie', req.data)

    def test_guest_cdn_redirect_pins_one_public_ip_without_credentials(self):
        first = Peer(status=302, headers=('Location: ' + PUBLIC, 'Set-Cookie: session=private'))
        second = Peer(b'abc', headers=('Content-Length: 3',))
        self.peers.extend((first, second))
        buf = io.BytesIO()
        self.assertEqual(3, transport.download(GUEST, 'alist_guest', NAS + '/d/file?sign=x%3D', buf, 3))
        self.assertEqual(buf.getvalue(), b'abc')
        self.dns.assert_called_once_with('cdn.example.org', 443, type=socket.SOCK_STREAM)
        self.assertEqual(second.peer, ('8.8.8.8', 443))
        self.assertEqual(second.sni, 'cdn.example.org')
        self.assertIn(b'Host: cdn.example.org', second.data)
        self.assertNotIn(b'Cookie', second.data)
        self.assertNotIn(b'Authorization', second.data)
        self.web.assert_called_once_with()
        self.ca.assert_not_called()

    def test_dns_rebinding_privileged_addresses_and_redirect_to_private_blocked(self):
        for bad in ('127.0.0.1', '192.168.1.1', '169.254.169.254', '0.0.0.0', '::1', 'fd00::1',
                    'fe80::1', 'fec0::1', '::ffff:192.168.1.1', '64:ff9b::a00:1', '239.0.0.1'):
            self.dns.return_value = [answer('8.8.8.8'), answer(bad)]
            with self.subTest(ip=bad), self.assertRaises(transport.ResourceError):
                transport.download(GUEST, 'alist_guest', PUBLIC, io.BytesIO(), 20)
            self.assertIsNone(transport.link(GUEST, 'alist_guest', PUBLIC))
        self.network.assert_not_called()
        self.dns.return_value = [answer('8.8.8.8')]
        self.assertEqual(PUBLIC, transport.link(GUEST, 'alist_guest', PUBLIC))
        self.peers.append(Peer(status=302, headers=('Location: ' + NAS + '/d/other',)))
        with self.assertRaises(transport.ResourceError):
            transport.download(GUEST, 'alist_guest', PUBLIC, io.BytesIO(), 20)
        self.assertEqual(self.network.call_count, 1)

    def test_private_file_paths_and_origin_switch_are_rejected(self):
        bad = ['file:///etc/passwd', '/tmp/file', NAS + '/api/me', NAS + '/d/../api/me',
               NAS + '/d/%2E%2E/a', NAS + '/d/%252e%252e/a', NAS + '/d/x?read=1',
               'http://192.168.44.11:8766/d/a', 'https://user:pass@cdn.example.org/a',
               'https://cdn.example.org:8888/a', 'https://cdn.example.org/a#file']
        for value in bad:
            with self.subTest(value=value), self.assertRaises(transport.ResourceError):
                transport.download(GUEST, 'alist_guest', value, io.BytesIO(), 30)
        self.assertIsNone(transport.link(GUEST, 'alist_guest', NAS + '/d/one'))
        with self.assertRaises(transport.ResourceError):
            transport.download(TG, 'tg_channels', PUBLIC, io.BytesIO(), 30)
        self.network.assert_not_called()

    def test_mcp_auth_never_attaches_to_drive_stream_or_gif(self):
        gif = dict(DRIVE, _server='video2gif')
        quark = dict(DRIVE, _server='shiyun_quark', download_origins=['http://192.168.44.11:7777'])
        for entry, url in ((DRIVE, NAS + STREAM), (gif, NAS + '/gifs/' + 'a'*32 + '.gif'),
                           (quark, 'http://192.168.44.11:7777' + STREAM)):
            req = Peer(b'abc')
            self.peers.append(req)
            self.assertEqual(3, transport.download(entry, entry['_server'], url, io.BytesIO(), 3))
            self.assertNotIn(b'Authorization', req.data)
            self.assertNotIn(b'fixture-local', req.data)
            self.assertIsNone(transport.link(entry, entry['_server'], url))

    def test_tg_exact_binding_file_name_and_content_length(self):
        for ok, extra in [(True, ('Content-Type: application/octet-stream', 'X-File-Name: test.apk')),
                          (False, ('Content-Type: application/octet-stream', 'X-File-Name: %2Froot')),
                          (False, ('Content-Type: application/json', 'X-File-Name: test.apk')),
                          (False, ('Content-Type: application/octet-stream', 'X-File-Name: different.apk'))]:
            req = Peer(b'abc', headers=('Content-Length: 3', *extra))
            self.peers.append(req)
            if ok:
                self.assertEqual(3, transport.download(TG, 'tg_channels', FILE, io.BytesIO(), 8, filename='test.apk'))
                self.assertIn(b'Authorization: Bearer fixture-local', req.data)
            else:
                with self.assertRaises(transport.ResourceError):
                    transport.download(TG, 'tg_channels', FILE, io.BytesIO(), 8, filename='test.apk')
        self.assertIsNone(transport.link(TG, 'tg_channels', FILE))

    def test_size_checked_with_and_without_length_and_on_truncation(self):
        chunks = b'4\r\nABCD\r\n0\r\n\r\n'
        for req, exc in ((Peer(b'ABC', headers=('Content-Length: 4',)), transport.TooLarge),
                         (Peer(b'ABCD'), transport.TooLarge),
                         (Peer(chunks, headers=('Transfer-Encoding: chunked',)), transport.TooLarge),
                         (Peer(b'A', headers=('Content-Length: 3',)), transport.ResourceError),
                         (Peer(b'ABC', headers=('Content-Encoding: gzip',)), transport.ResourceError),
                         (Peer(b'ABC', headers=('Content-Length: 3', 'Content-Length: 3')), transport.ResourceError)):
            self.peers.append(req)
            output = io.BytesIO()
            with self.assertRaises(exc):
                transport.download(DRIVE, 'shiyun_uc', NAS + STREAM, output, 3)
            self.assertLessEqual(len(output.getvalue()), 3)

    def test_revocation_rechecked_before_each_rpc_phase_and_file_read(self):
        self.peers.extend((rpc(1, {'protocolVersion': '2025-06-18'}), Peer(status=202)))
        with self.assertRaises(transport.ResourceError):
            transport.call(DRIVE, 'uc_browse', {}, allowed=Mock(side_effect=[True, True, False]))
        self.assertEqual(self.network.call_count, 2)
        self.peers.append(Peer(b'ABC'))
        writer = io.BytesIO()
        with self.assertRaises(transport.ResourceError):
            transport.download(DRIVE, 'shiyun_uc', NAS + STREAM, writer, 10,
                               allowed=Mock(side_effect=[True, True, False]))
        self.assertEqual(b'', writer.getvalue())
