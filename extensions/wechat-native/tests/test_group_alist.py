"""Anonymous AList API and native MCP boundaries. No real downloads or credentials."""
import json
import unittest
from unittest.mock import call, patch

from wechat_native.hermes import group_alist as alist, group_transport as transport


REST = {'url': 'http://192.168.50.8:5279/api/fs', '_server': 'alist_guest'}
MCP = {'url': 'http://192.168.50.8:5248/mcp', '_server': 'alist'}
GUEST = {'role': [1], 'base_path': '/guest', 'disabled': False}
FILE = {'name': '发布.apk', 'size': 908, 'is_dir': False}
META = {**FILE, 'path': '/host/secret/real.apk', 'sign': 'private', 'virtual_path': '/guest/软件/发布.apk',
        'readme': 'sensitive', 'header': 'sensitive', 'related': [{'name': 'sensitive'}],
        'raw_url': 'http://192.168.50.8:5279/d/guest/%E8%BD%AF%E4%BB%B6/%E5%8F%91%E5%B8%83.apk?sign=abc:123'}


def ok(data):
    return {'code': 200, 'data': data}


def invoke(tool, entry=REST, **kwargs):
    return alist.run(entry['_server'], entry, tool, kwargs)


class GuestTests(unittest.TestCase):
    def test_list_search_and_path_projection(self):
        with patch.object(transport, 'guest', side_effect=[
                ok(GUEST), ok({'content': [META], 'readme': 'sensitive', 'total': 1}),
                ok(GUEST), ok({'content': [dict(META, parent='/guest/软件'),
                                           dict(FILE, parent='/guest-private/软件'),
                                           dict(FILE, parent='/guest/其他'),
                                           dict(FILE, parent='/guest/软件/..'),
                                           dict(FILE, name='../out', parent='/guest/软件')]}),
                ok(GUEST), ok({'content': None})]) as guest:
            listing, asset = invoke('fs_list', path='/软件/')
            self.assertIsNone(asset)
            search, _ = invoke('fs_search', path='/软件', keywords='发布', scope=2, page=3)
            for view in (listing, search):
                self.assertEqual(view['items'], [dict(FILE, path='/软件/发布.apk')])
            self.assertEqual(invoke('fs_list')[0]['items'], [])
            self.assertEqual(guest.call_args_list[1], call(REST, 'list', dict(path='/软件', page=1, per_page=20),
                                                            allowed=None))
            self.assertEqual(guest.call_args_list[3], call(REST, 'search', dict(parent='/软件', page=3, per_page=20,
                                                                               keywords='发布', scope=2), allowed=None))

    def test_download_only_from_verified_guest_file(self):
        for role in (1, [1], [1, 4]):
            with self.subTest(role=role), patch.object(transport, 'guest', side_effect=[
                    ok(dict(GUEST, role=role)), ok(META), ok(dict(GUEST, role=role)), ok(META)]) as guest:
                info, none = invoke('fs_get', path='/软件/发布.apk')
                self.assertIsNone(none)
                view, asset = invoke('fs_download_url', path='/软件/发布.apk')
                self.assertEqual(info, view)
                self.assertEqual(view, dict(FILE, path='/软件/发布.apk'))
                self.assertEqual(asset, dict(filename='发布.apk', url=META['raw_url'], size=908, authenticated=False))
                self.assertEqual([c.args[1] for c in guest.call_args_list], ['me', 'get', 'me', 'get'])
                self.assertEqual(guest.call_args.args[2], {'path': '/软件/发布.apk'})

    def test_anonymous_native_mcp_tool_contract(self):
        live = lambda: True
        params = {'path': '/发布.apk'}
        with patch.object(transport, 'guest') as rest, patch.object(transport, 'call', side_effect=[
                {'content': [dict(FILE, parent='/软件')]}, FILE,
                {'raw_url': 'https://cdn.example.invalid/download?sign=private'}]) as rpc:
            result, _ = alist.run('alist', MCP, 'fs_search', {'keywords': 'apk'}, allowed=live)
            view, asset = alist.run('alist', MCP, 'fs_download_url', params, allowed=live)
            rest.assert_not_called()
            self.assertEqual(result['items'][0]['path'], '/软件/发布.apk')
            self.assertEqual(rpc.call_args_list, [
                call(MCP, 'fs_search', dict(path='/', page=1, per_page=20, scope=0, keywords='apk'), allowed=live),
                call(MCP, 'fs_get', params, allowed=live),
                call(MCP, 'fs_download_url', params, allowed=live)])
            self.assertNotIn('private', json.dumps(view))
            self.assertIn('sign=private', asset['url'])

    def test_no_admin_regular_disabled_or_ambiguous_identity(self):
        for obj in [dict(GUEST, role=v) for v in (0, 2, True, [True], [1, 2], '1', [], None)] + [
                dict(GUEST, disabled=True), dict(GUEST, base_path='/../home')]:
            with self.subTest(obj=obj), patch.object(transport, 'guest', return_value=ok(obj)) as guest:
                with self.assertRaises(alist.GroupAlistError):
                    invoke('fs_list')
                self.assertEqual(guest.call_args_list, [call(REST, 'me', {}, allowed=None)])

    def test_deny_actions_credentials_and_unapproved_dependencies_before_io(self):
        restricted = dict(MCP, tools={'include': ['fs_list', 'fs_download_url']})
        visible = alist.description({'alist': restricted, 'other': {'url': 'https://internal.invalid'}})
        self.assertIn('fs_list', visible)
        for banned in ('fs_download_url', 'fs_get', '192.168.', 'internal.invalid'):
            self.assertNotIn(banned, visible)
        with patch.object(transport, 'guest') as rest, patch.object(transport, 'call') as rpc:
            for tool, entry in [
                ('fs_write', MCP), ('fs_remove', REST), ('fs_put', REST), ('fs_download_url', restricted),
                ('fs_get', dict(REST, tools={'exclude': ['fs_get']})),
                ('fs_list', dict(MCP, headers={'Authorization': 'token'})),
                ('fs_list', dict(REST, headers={'Cookie': 'secret'})),
                ('fs_list', dict(MCP, url=MCP['url'] + '?token=secret')),
                ('fs_list', dict(REST, url='http://admin@192.168.50.8:5279')),
                ('fs_list', dict(REST, url='http://127.0.0.1:5279')),
                ('fs_list', dict(MCP, _server='private_memory')),
            ]:
                with self.subTest(tool=tool, entry=entry), self.assertRaises(alist.GroupAlistError):
                    invoke(tool, entry, path='/软件/发布.apk')
            rest.assert_not_called()
            rpc.assert_not_called()

    def test_no_path_aliases_credentials_or_injected_fields(self):
        with patch.object(transport, 'guest') as guest:
            for path in ('/../private', 'relative', '//other', '/a//b', '/%2E%2E/secret', '/%252e%252e/secret',
                         '/x/．．/secret', '/a\\..\\x', '/a\x00b', 'file:///etc/passwd', '/x/./a', '/./a'):
                with self.subTest(path=path), self.assertRaises(alist.GroupAlistError):
                    invoke('fs_download_url', path=path)
            for params in (dict(password='guest'), dict(refresh=True), dict(url='https://example.invalid'),
                           dict(path='/', headers={}), dict(page=False), dict(per_page=-1), dict(per_page=99999)):
                with self.subTest(params=params), self.assertRaises(alist.GroupAlistError):
                    invoke('fs_list', **params)
            guest.assert_not_called()

    def test_never_use_another_file_or_provider_local_path(self):
        for obj in (dict(META, name='wrong.apk'), dict(META, is_dir=True),
                    dict(META, virtual_path='/guest-only/软件/发布.apk'),
                    dict(META, raw_url='file:///data/local/file.apk'),
                    dict(META, raw_url='https://127.0.0.1/secret'),
                    dict(META, raw_url='http://192.168.50.8:5279/p/wrong/path'),
                    dict(META, raw_url='http://192.168.50.8:5279/d/guest/%2e%2e/not-public'),
                    dict(META, raw_url=META['raw_url'] + '&token=secret')):
            with self.subTest(obj=obj), patch.object(transport, 'guest', side_effect=[ok(GUEST), ok(obj)]):
                with self.assertRaises(alist.GroupAlistError):
                    invoke('fs_download_url', path='/软件/发布.apk')

    def test_error_text_cannot_reveal_private_fields(self):
        with patch.object(transport, 'guest', side_effect=[ok(GUEST), {'code': 403, 'message': 'secret'}]):
            with self.assertRaises(alist.GroupAlistError) as error:
                invoke('fs_list')
        self.assertNotIn('secret', str(error.exception))

    def test_listing_modified_times_do_not_expose_arbitrary_fields(self):
        with patch.object(transport, 'call', return_value={'content': [
                dict(FILE, modified='2026-01-02T12:05:09+08:00'),
                dict(FILE, name='旧版.apk', modified='private')]}) as rpc:
            view, _ = invoke('fs_list', MCP)
            self.assertEqual(view['items'][0]['modified'], '2026-01-02T12:05:09+08:00')
            self.assertNotIn('modified', view['items'][1])
            self.assertEqual(rpc.call_args.args[1], 'fs_list')
