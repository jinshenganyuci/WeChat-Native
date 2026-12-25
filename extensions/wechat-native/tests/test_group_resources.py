"""Exercise broker -> HTTP codec -> private bytes -> exact authenticated reply."""
import asyncio
import json
from pathlib import Path
import socket
import tempfile
import threading
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import Mock, patch

from test_group_transport import Peer, rpc, context, answer
from wechat_native.core.outbox import prepare_parts
from wechat_native.core.spool import Spool
from wechat_native.hermes import group_resources as broker, outbound

FILE = 'fc129fa1-22e4-45bd-b417-1baad8516784'
JOB = 'ed37583f-a89f-4647-985b-324ca69780da'
TG, GIF = 'tg_channels', 'video2gif'


class BrokerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        url = 'http://10.0.1.6:8800'
        self.entries = {server: dict(_server=server, url=url + '/mcp',
                                    headers={'Authorization': 'Bearer only-the-synthetic-endpoint'})
                        for server in (TG, GIF, 'shiyun_quark', 'shiyun_uc')}
        self.entries[TG].update(protocol='legacy', url='https://10.0.1.6:18876/mcp/')
        self.pump = Mock()
        self.pump.live_turn.return_value = self.pump.stage_parts.return_value = True
        self.service = Obj(pump=self.pump, phone=Obj(binding={'epoch': 7}),
                           profiles=Obj(path=lambda _: home, group_mcp=lambda _: self.entries),
                           access=Obj(destination=lambda e, t: ('group-test', False)), spool=Spool(home))
        self.adapter = Obj(service=self.service, halt=threading.Event(), _tickets={})
        self.fields = {}
        self.native = Obj(is_delegated_child_context=lambda: False, fork_origin=lambda: False,
                          get_hermes_home=lambda: home,
                          bound_session_env=lambda key: self.fields.get(key.removeprefix('HERMES_SESSION_'), ''))
        self.peers = []
        self.hook('wechat_native.compat.native', self.native, create=True)
        self.net = Mock(side_effect=lambda *a: self.peers.pop(0))
        net = Obj(socket=self.net, getaddrinfo=lambda *a, **kw: [answer('8.8.8.8')],
                  AF_INET=socket.AF_INET, AF_INET6=socket.AF_INET6, SOCK_STREAM=socket.SOCK_STREAM)
        self.hook('wechat_native.hermes.group_transport.socket', net)
        self.hook('wechat_native.hermes.friend_mcp.mcp_ssl_context', return_value=context())
        self.ticket = self.start('stranger')
        self.addCleanup(self.close)

    def hook(self, *args, **kwargs):
        p = patch(*args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def start(self, speaker, room='456@chatroom', grant='one'):
        event = dict(event_id='event', binding={'epoch': 7},
                     data=dict(sender_id=speaker, room_grant=True, conversation=dict(type='room', id=room)))
        self.fields.update(PLATFORM='wechat_native', USER_ID=speaker, ACTOR_ID=speaker, CHAT_TYPE='group',
                           CHAT_ID=room, THREAD_ID='room-1', PROFILE='group-test', MESSAGE_ID='event')
        self.ticket = self.adapter._tickets['event'] = Obj(event=event, profile='group-test', owner=False,
                                                         token=grant + '.proof', thread='room-1', chat=room)
        self.marker = broker.begin(self.adapter, self.ticket)
        return self.ticket

    def close(self):
        # ContextVar tokens belong to their originating context. Run a normal
        # async turn for end() separately; here simulate exit synchronously.
        turn = broker._current.get()
        broker._current.reset(self.marker)
        turn.close()

    def response(self, payload):
        reply = rpc(2, {'structuredContent': payload})
        self.peers.extend([rpc(1, {'protocolVersion': '2025-06-18'}), Peer(status=202), reply])
        return reply

    def invoke(self, server, tool, **arguments):
        result = broker._tool(dict(server=server, tool=tool, arguments=arguments))
        self.assertNotIn('only-the-synthetic-endpoint', result)
        self.assertNotIn('10.0.1.6', result)
        self.assertNotIn('downloads/', result)
        return json.loads(result)

    def verify_reply(self, kind, expected):
        self.assertTrue(broker.has_parts(self.ticket))
        # Hostile model output cannot contribute an attachment.
        fake = Obj(media_files=[('/etc/hosts', False)], images=[], local_files=[])
        # Simulate a gateway rescan replacing the module between download
        # and delivery. Only the broker retained by the adapter owns the turn.
        args = self.service, self.ticket, Obj(), fake, '本群资料'
        self.assertFalse(asyncio.run(outbound.stage_response(*args)))
        with patch('wechat_native.hermes.group_resources') as reloaded:
            self.assertTrue(asyncio.run(outbound.stage_response(*args, group_broker=broker)))
            reloaded.commit.assert_not_called()
        event, proof, parts = self.pump.stage_parts.call_args.args
        self.assertIs(event, self.ticket.event)
        self.assertEqual((proof, len(parts)), (self.ticket.token, 2))
        self.assertEqual(parts[0], {'type': 'quote', 'text': '本群资料'})
        self.assertEqual(parts[1]['type'], kind)
        self.assertTrue(prepare_parts(parts, self.service.spool.root))
        path = Path(parts[1]['path'])
        self.assertEqual(path.read_bytes(), expected)
        self.assertFalse(broker.commit(self.service, self.ticket, 'retry'))
        self.pump.stage_parts.assert_called_once()
        self.service.spool.discard(path)
        self.assertFalse(list(self.service.spool.root.iterdir()))
        self.assertFalse(self.peers)

    def test_tg_download_job_cannot_be_borrowed_by_another_member_room_or_grant(self):
        self.response({'items': [{'file': {'file_ref': FILE, 'name': 'a.apk', 'size': 3}}]})
        listing = self.invoke(TG, 'search_files', channels=['@example'], q='apk')
        self.assertIn(FILE, str(listing))
        self.response(dict(status='downloading', download_id=JOB))
        self.assertEqual(self.invoke(TG, 'download_file', file_ref=FILE)['download_id'], JOB)
        for args in [('member',), ('stranger', '123@chatroom'), ('stranger', '456@chatroom', 'new')]:
            self.close()
            self.start(*args)
            self.assertIn('error', self.invoke(TG, 'download_status', download_id=JOB))
            self.assertIn('error', self.invoke(TG, 'download_file', file_ref=FILE))
        self.assertEqual(self.net.call_count, 6)
        self.close()
        self.start('stranger')
        self.response(dict(status='completed', download_id=JOB, size=3, path='downloads/a.apk'))
        data = Peer(b'apk', headers=('Content-Length: 3', 'X-File-Name: a.apk',
                                    'Content-Type: application/octet-stream'))
        self.peers.append(data)
        self.assertIn('attachment', self.invoke(TG, 'download_status', download_id=JOB))
        self.assertIn(b'GET /mcp/files/' + JOB.encode(), data.data)
        self.assertIn(b'Authorization: Bearer', data.data)
        self.verify_reply('file', b'apk')

    def test_cloud_shares_only_authorize_the_selected_share(self):
        for index, (prefix, host) in enumerate((('uc','drive.uc.cn'), ('quark','pan.quark.cn'))):
            if index:
                self.close()
                self.start('stranger')
                self.pump.reset_mock()
            server = 'shiyun_' + prefix
            share = 'https://' + host + '/s/fixture'
            self.response({'items': [dict(id='abc', name='p.png', parent_id='0', size=8, is_dir=False)]})
            self.assertIn('items', self.invoke(server, prefix + '_browse', share=share))
            self.assertIn('error', self.invoke(server, prefix + '_download', share=share + '2', file_id='abc'))
            request = self.response(dict(name='p.png', size=8, mode='stream',
                                         download_url='http://10.0.1.6:8800/s/' + 'A'*43))
            image = b'\x89PNG\r\n\x1a\n'
            data = Peer(image, headers=('Content-Length: 8',))
            self.peers.append(data)
            self.assertIn('attachment', self.invoke(server, prefix + '_download', share=share, file_id='abc'))
            self.assertEqual(json.loads(request.data.partition(b'\r\n\r\n')[2])['params']['arguments']['mode'], 'stream')
            self.assertNotIn(b'Authorization', data.data)
            self.verify_reply('image', image)

    def gif(self, size, data=None, public=False):
        url = ('https://cdn.example.org' if public else 'http://10.0.1.6:8800') + '/gifs/' + 'c'*32 + '.gif'
        self.response(dict(size_bytes=size, download_url=url))
        if data:
            self.peers.append(Peer(data, headers=('Content-Length: ' + str(len(data)),)))
        return self.invoke(GIF, 'twitter_to_gif', url='https://x.com/example/status/123')

    def test_animation_and_duplicate_suppression(self):
        self.assertIn('attachment', self.gif(6, b'GIF89a'))
        self.assertIn('attachment', self.gif(6, b'GIF89a'))
        self.verify_reply('native_gif', b'GIF89a')

    def test_oversize_only_public_links_and_short_download_cleanup(self):
        self.assertIn('error', self.gif(1 << 31))
        self.assertIn('download_url', self.gif(1 << 31, public=True))
        self.assertIn('error', self.gif(10, b'GIF89a'))
        self.assertFalse(list(self.service.spool.root.iterdir()))
        self.assertFalse(broker.has_parts(self.ticket))

    def test_no_dispatch_without_live_ticket_and_fresh_approval(self):
        self.assertIn('twitter_to_gif', broker._tool({}))
        self.assertIn('error', broker._tool(dict(server=TG, tool='list_channels', target='456@chatroom')))
        self.assertIn('error', self.invoke(TG, 'terminal'))
        for key in ('PROFILE','ACTOR_ID','CHAT_ID','THREAD_ID','MESSAGE_ID'):
            with patch.dict(self.fields, {key: 'forged'}):
                self.assertIn('error', self.invoke(TG, 'list_channels'))
        self.net.assert_not_called()
        self.assertIn('attachment', self.gif(6, b'GIF89a'))
        self.entries.pop(GIF)
        self.assertFalse(broker.commit(self.service, self.ticket, '不要发'))
        self.pump.stage_parts.assert_not_called()
        broker._current.get().close()
        self.assertEqual(list(self.service.spool.root.iterdir()), [])
        self.assertIn('error', broker._tool({}))
