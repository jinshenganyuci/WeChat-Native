"""Synthetic, offline copies of the four public-group resource wire formats."""
import unittest

from wechat_native.hermes import group_catalog as catalog


ENTRY = {'url': 'https://192.0.2.2:18876/mcp'}
UUID1 = 'bbbc1234-cdef-40aa-89aa-000000000001'
UUID2 = 'bbbc1234-cdef-40aa-89aa-000000000002'
UUID3 = 'bbbc1234-cdef-40aa-89aa-000000000003'
TG = 'tg_channels'
UC = 'shiyun_uc'
QUARK = 'shiyun_quark'
GIF = 'video2gif'


class ResourceCatalogTests(unittest.TestCase):
    def test_server_selection_and_tool_pin_are_both_required(self):
        agents = {
            TG: dict(ENTRY, tools={'include': ['search_messages', 'search_files'], 'exclude': ['search_files']}),
            QUARK: dict(ENTRY, tools={'include': []}),
            UC: dict(ENTRY, headers={'Authorization': 'Bearer example-only'}),
            'yundian_nas': ENTRY,
        }
        prompt = catalog.description(agents)
        self.assertIn('uc_browse(', prompt)
        self.assertIn('search_messages(', prompt)
        for blocked in ('quark', 'example-only', '192.0.2.2', 'search_files(', 'download_file(', 'yundian_nas'):
            self.assertNotIn(blocked, prompt)
        for server, tool in ((TG, 'search_files'), (TG, 'cancel_download'), (QUARK, 'quark_browse'),
                             (UC, 'uc_job'), (UC, 'personal_drive'), (UC, 'quark_browse'),
                             ('yundian_nas', 'search_files')):
            with self.subTest(server=server, tool=tool), self.assertRaises(catalog.GroupCatalogError):
                catalog.validate(server, agents[server], tool, {'channels': ['@example']})

    def test_uc_and_quark_search_selection_and_temporary_stream_only(self):
        for server, prefix, domain in ((UC, 'uc', 'drive.uc.cn'), (QUARK, 'quark', 'pan.quark.cn')):
            with self.subTest(service=server):
                share = f'https://{domain}/s/aX42'
                tool = prefix + '_browse'
                raw = {'share': '给你分享了文件 ' + share + '\n提取码：A7b2', 'query': '.apk', 'recursive': True}
                args = catalog.validate(server, ENTRY, tool, raw)
                self.assertEqual(args, dict(share=share, passcode='A7b2', query='.apk', recursive=True))
                page = {'title': '小组资料', 'items': [
                    dict(name='更新', is_dir=True, id='a', parent_id='0', size=0, path='更新'),
                    dict(name='新版.apk', is_dir=False, id='b', parent_id='a', size=24, path='更新/新版.apk',
                         file_path='/etc/secret')], 'next_cursor': 'next_item', 'partial': True,
                        'download_url': 'file:///etc/secret', 'token': 'secret'}
                view, attachment = catalog.result(server, ENTRY, tool, args, page)
                self.assertIsNone(attachment)
                self.assertNotIn('secret', str(view))
                refs = catalog.references(server, tool, args, view)
                self.assertEqual(refs, dict(cursor={'next_item'}, file_id={'b'}, folder_id={'a'}, parent_id={'a', '0'}))
                self.assertEqual(catalog.sizes(server, tool, args, view), {'b': 24})
                tool = prefix + '_download'
                args = catalog.validate(server, ENTRY, tool, dict(share=share + '?pwd=A7b2', file_id='b', parent_id='a'))
                self.assertEqual(args, dict(share=share, passcode='A7b2', file_id='b', parent_id='a', mode='stream'))
                stream = 'https://example.org/s/' + 'u' * 43
                info = dict(download_url=stream, mode='stream', expires_at=1900000000, name='新版.apk', size=24)
                view, attachment = catalog.result(server, ENTRY, tool, args, info)
                self.assertEqual(attachment, dict(url=stream, filename='新版.apk', size=24, authenticated=False))
                self.assertNotIn(stream, str(view))
                for extra in ({'mode': 'save'}, {'mode': 'cache'}, {'subdir': 'archive'}, {'keep': True},
                              {'file_id': '../../private'}, {'parent_id': 0}, {'passcode': ['abcd']},
                              {'share': share + ' ' + share + 'b'}, {'share': 'https://example.org/s/abcde'},
                              {'share': f'https://example.org/{domain}/s/xY12'}):
                    with self.assertRaises(catalog.GroupCatalogError):
                        catalog.validate(server, ENTRY, tool, {**args, **extra})
                for forged in (dict(size=True), dict(size=0), dict(name='../../private'), dict(mode='cache'),
                               dict(download_url='file:///tmp/example'), dict(download_url=stream + '?path=/'),
                               dict(download_url='https://example.org/s/../../private')):
                    with self.assertRaises(catalog.GroupCatalogError):
                        catalog.result(server, ENTRY, tool, args, {**info, **forged})

    def test_tg_search_matches_channel_protocol_and_tracks_only_origin_refs(self):
        view, download = catalog.result(TG, ENTRY, 'list_channels', {}, dict(items=[dict(id='-123', title='项目')]))
        self.assertEqual(view['items'][0]['id'], '-123')
        self.assertIsNone(download)
        for tool in ('search_messages', 'search_files'):
            args = {'channels': ['@example', '-1234'], 'q': '安卓', 'from': '2026-02-10', 'limit': 30}
            hit = dict(channel='开发频道', link='https://t.me/example/123', message_ref=UUID1,
                       file=dict(file_ref=UUID2, name='包.apk', size=302, kind='document', local_path='private'))
            page = dict(items=[hit], cursor=UUID3, partial=False, download_id=UUID2)
            view, asset = catalog.result(TG, ENTRY, tool, args, page)
            self.assertIsNone(asset)
            self.assertNotIn('private', str(view))
            self.assertEqual(view['items'][0]['link'], hit['link'])
            self.assertEqual(catalog.references(TG, tool, args, view),
                             dict(message_ref={UUID1}, file_ref={UUID2}, cursor={UUID3}))
            self.assertEqual(catalog.sizes(TG, tool, args, view), {UUID2: 302})
            for extra in ({'channels': []}, {'channels': ['@example'] * 11}, {'channels': '@example'},
                          {'limit': True}, {'limit': 31}, {'from': '2026-02-30'}, {'cursor': '../private'}):
                with self.assertRaises(catalog.GroupCatalogError):
                    catalog.validate(TG, ENTRY, tool, {**args, **extra})
        view, _ = catalog.result(TG, ENTRY, 'get_message', {'message_ref': UUID1},
                                 {'text': '完整说明\n第二行', 'link': 'file:///etc/private', 'secret': 'private'})
        self.assertEqual(view, {'text': '完整说明\n第二行'})

    def test_tg_status_can_only_pick_up_the_matching_job_from_the_approved_origin(self):
        waiting = {'status': 'downloading', 'download_id': UUID1, 'downloaded_bytes': 8, 'size': 42}
        request = {'file_ref': UUID2, 'wait_seconds': 20}
        view, asset = catalog.result(TG, ENTRY, 'download_file', request, waiting)
        self.assertIsNone(asset)
        self.assertEqual(catalog.references(TG, 'download_file', request, view), {'download_id': {UUID1}})
        for extra in ({'folder': 'shared'}, {'wait_seconds': 21}, {'wait_seconds': False}, {'file_ref': 'other'}):
            with self.assertRaises(catalog.GroupCatalogError):
                catalog.validate(TG, ENTRY, 'download_file', {**request, **extra})
        args = {'download_id': UUID1}
        done = dict(waiting, status='completed', downloaded_bytes=42, path='downloads/新版.apk',
                    download_url='https://example.org/other')
        view, asset = catalog.result(TG, ENTRY, 'download_status', args, done)
        self.assertEqual((view, asset), catalog.result(
            TG, dict(ENTRY, url=ENTRY['url'] + '/'), 'download_status', args, done))
        self.assertNotIn('path', view)
        self.assertNotIn('download_url', view)
        self.assertEqual(asset, dict(url=ENTRY['url'] + '/files/' + UUID1, filename='新版.apk',
                                     authenticated=True, size=42))
        for extra in ({'status': 'done'}, {'download_id': UUID2}, {'path': 'downloads/../etc/shadow'},
                      {'path': '/tmp/name.apk'}, {'path': 'downloads/.\\secret'}, {'size': True}):
            with self.assertRaises(catalog.GroupCatalogError):
                catalog.result(TG, ENTRY, 'download_status', args, {**done, **extra})

    def test_gif_uses_public_x_links_and_only_takes_the_service_artifact(self):
        request = {'url': 'https://x.com/example/status/123/video/1', 'preset': 'sticker', 'speed': .5,
                   'start': 1.2, 'direction': 'pingpong', 'duration': 4.5, 'loop': False}
        gif = 'http://192.0.2.3:18796/gifs/' + 'a' * 32 + '.gif'
        result = dict(size_bytes=100, frames=30, width=320, download_url=gif, file_path='/secret')
        view, asset = catalog.result(GIF, ENTRY, 'twitter_to_gif', request, result)
        self.assertEqual(asset, dict(url=gif, filename='video.gif', authenticated=False, size=100))
        self.assertNotIn('secret', str(view))
        self.assertNotIn('192.0.2.3', str(view))
        for patch in ({'url': 'https://user@x.com/x/status/1'}, {'url': 'file:///private'},
                      {'url': 'http://localhost/path.gif'}, {'url': 'https://x.com.invalid/x/status/1'},
                      {'start': float('nan')}, {'duration': -5}, {'speed': True}, {'path': 'output.gif'}):
            with self.assertRaises(catalog.GroupCatalogError):
                catalog.validate(GIF, ENTRY, 'twitter_to_gif', {**request, **patch})
        for patch in ({'download_url': 'https://example.org/secret.gif'}, {'download_url': None},
                      {'download_url': gif + '?source=/private'}, {'download_url': gif.replace('/gifs/', '/gifs/../')}):
            with self.assertRaises(catalog.GroupCatalogError):
                catalog.result(GIF, ENTRY, 'twitter_to_gif', request, {**result, **patch})
