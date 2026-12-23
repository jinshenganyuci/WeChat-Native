"""AList public guest reads for a single group turn.

Only administrator-approved anonymous endpoints are considered. REST supports
checking guest identity and non-root guest mounts. Native AList MCP uses its
anonymous guest transport and never receives an admin token or a password.
"""
from __future__ import annotations

from datetime import datetime
import ipaddress
import re
import unicodedata
from urllib.parse import unquote, urlsplit

from . import group_catalog, group_transport


class GroupAlistError(ValueError):
    """Fixed explanations only. Never echo provider exceptions or raw links."""


_SERVERS = ('alist_guest', 'alist')
_TOOLS = {
    'fs_list': 'path?, page?, per_page?',
    'fs_search': 'keywords, path?, scope?(0 全部/1 目录/2 文件), page?, per_page?',
    'fs_get': 'path，查看文件信息',
    'fs_download_url': 'path，取件发到本群或按需返回公开下载链接',
}
_DENIED = '此群未开放该 AList 访客操作。'
_BAD = 'AList 返回的文件信息无法核实。'
_PATH = '请使用访客目录中从 / 开始的原始路径。'


def _check(ok, message=_BAD):
    if not ok:
        raise GroupAlistError(message)


def _enabled(entry, tool):
    # Download must be bound to metadata returned for the same guest path.
    return (tool in _TOOLS and group_catalog._enabled(entry, tool)
            and (tool != 'fs_download_url' or group_catalog._enabled(entry, 'fs_get')))


def description(servers):
    lines = []
    for name in _SERVERS:
        if name not in servers:
            continue
        tools = [f'{t}({fields})' for t, fields in _TOOLS.items() if _enabled(servers[name], t)]
        if tools:
            lines.append(name + '（AList 访客只读）— ' + '，'.join(tools) + '。path 从 / 开始，使用原始文件名。')
    return '\n'.join(lines)


def _component(name):
    _check(isinstance(name, str) and 0 < len(name) <= 1024, _PATH)
    normal = unicodedata.normalize('NFKC', name)
    _check(normal.strip() not in ('', '.', '..') and not re.search(r'[/\\:]|%[0-9a-fA-F]{2}', normal)
           and not any(unicodedata.category(c) in ('Cc', 'Cs', 'Cf') for c in normal), _PATH)
    return name


def _path(value):
    _check(isinstance(value, str) and len(value) <= 4096 and value.startswith('/'), _PATH)
    if value == '/':
        return value
    return '/' + '/'.join(_component(part) for part in value.removesuffix('/')[1:].split('/'))


def _arguments(tool, values):
    _check(isinstance(values, dict), '请核对 AList 查询参数。')
    page = tool in ('fs_search', 'fs_list')
    keys = {'path', 'page', 'per_page'} if page else {'path'}
    if tool == 'fs_search':
        keys.update(('keywords', 'scope'))
    _check(values.keys() <= keys, '仅支持 AList 访客只读参数。')
    params = {'path': _path(values.get('path', '/' if page else None))}
    if page:
        for key, default, maximum in (('page', 1, 2**31 - 1), ('per_page', 20, 500)):
            n = values.get(key, default)
            _check(type(n) is int and 1 <= n <= maximum, '请核对 AList 页码和每页数量。')
            params[key] = n
    if tool == 'fs_search':
        keyword = values.get('keywords')
        scope = values.get('scope', 0)
        _check(isinstance(keyword, str) and keyword.strip() and len(keyword) <= 256
               and all(c.isprintable() for c in keyword) and type(scope) is int and 0 <= scope <= 2,
               '请提供 AList 搜索关键词和有效的搜索范围。')
        params.update(keywords=keyword, scope=scope)
    return params


def _rest(entry, method, args, allowed):
    result = group_transport.guest(entry, method, args, allowed=allowed)
    _check(isinstance(result, dict))
    _check(result.get('code') == 200, 'AList 访客无法读取此资源，请核对访客授权、路径或搜索索引。')
    _check(isinstance(result.get('data'), dict))
    return result['data']


def _guest_root(entry, allowed):
    me = _rest(entry, 'me', {}, allowed)
    # AList v3 exposes a role number or an array of role IDs. Guest is 1.
    role = me.get('role')
    roles = role if isinstance(role, list) else [role]
    _check(all(type(n) is int for n in roles) and 1 in roles and 2 not in roles
           and me.get('disabled', False) is False, '未能确认 AList 访客身份，已停止访问。')
    return _path(me.get('base_path'))


def _relative(root, path):
    if root == '/':
        return path
    _check(path == root or path.startswith(root + '/'))
    return path[len(root):] or '/'


def _info(item, path):
    _check(isinstance(item, dict))
    name = _component(item.get('name'))
    _check(name == path.rpartition('/')[2] and type(item.get('is_dir')) is bool)
    size = item.get('size')
    _check(type(size) is int and -1 <= size < 2**63)
    # Never return provider paths, readme HTML, API headers, thumbnails, related
    # objects, tokens or signed URLs in the model's listing or metadata.
    view = {'path': path, 'name': name, 'size': size, 'is_dir': item['is_dir']}
    modified = item.get('modified')
    if isinstance(modified, str) and len(modified) <= 48:
        try:
            view['modified'] = datetime.fromisoformat(modified).isoformat()
        except ValueError:
            pass
    return view


def _listing(tool, params, result, root):
    _check('content' in result)
    rows = result.get('content')
    _check(rows is None or isinstance(rows, list) and len(rows) <= params['per_page'])
    items = []
    for row in rows or ():
        try:
            _check(isinstance(row, dict))
            parent = params['path']
            if tool == 'fs_search':
                # AList search returns absolute virtual paths. Strip the guest
                # prefix at a component boundary, never with a plain startswith.
                parent = _relative(root, _path(row.get('parent')))
                _relative(params['path'], parent)
            full = parent.rstrip('/') + '/' + _component(row.get('name'))
            if row.get('virtual_path'):
                _check(_relative(root, _path(row['virtual_path'])) == full)
            items.append(_info(row, full))
        except GroupAlistError:
            # A malformed sibling must not expose a path outside the listing
            # or prevent otherwise accessible items from being used.
            continue
    return {'items': items, 'page': params['page'], 'per_page': params['per_page'],
            'has_more': len(rows or ()) == params['per_page'] or result.get('has_more') is True}


def _asset(entry, raw, root, info):
    # The transport additionally checks the live origin, redirects, public DNS
    # answers and byte limit. Local /d and /p routes must name this exact item.
    try:
        parsed = group_transport._url(raw)
        local = {group_transport._origin(urlsplit(v)) for v in (entry['url'], *entry.get('download_origins', []))}
        if group_transport._origin(parsed) in local:
            _check(parsed.path.startswith(('/d/', '/p/')) and not parsed.fragment
                   and (not parsed.query or re.fullmatch(r'sign=[a-zA-Z0-9_~%+=.:-]+', parsed.query)))
            _check(_relative(root, _path(unquote(parsed.path[2:], errors='strict'))) == info['path'])
        else:
            _check(parsed.scheme == 'https' and parsed.port in (None, 443))
            try:
                ip = ipaddress.ip_address(parsed.hostname)
            except ValueError:
                pass  # DNS names are resolved and pinned by the transport at use.
            else:
                _check(ip.is_global and not ip.is_multicast)
        _check(info['size'] > 0, '文件为空或大小未知，无法发送附件。')
        return group_catalog._asset(raw, info['name'], info['size'])
    except (group_catalog.GroupCatalogError, group_transport.ResourceError, UnicodeError):
        raise GroupAlistError('AList 未返回可交付的文件或有效链接。请使用访客 REST 入口重试。') from None


def run(server, entry, tool, arguments, *, allowed=None):
    """Resolve only a file selected by guest path, never a caller's URL or local filename."""
    _check(server in _SERVERS and isinstance(entry, dict) and entry.get('_server', server) == server
           and entry.get('headers', {}) == {} and isinstance(tool, str) and _enabled(entry, tool), _DENIED)
    try:
        base = group_transport._base(entry)
    except group_transport.ResourceError:
        raise GroupAlistError(_DENIED) from None
    params = _arguments(tool, arguments)
    mcp = base.path.rstrip('/') == '/mcp'
    if mcp:
        # Native AList MCP assigns guest to anonymous HTTP requests. It does
        # not expose /api/me. No proxy-injected authentication is supported.
        root = '/'
        method = 'fs_get' if tool == 'fs_download_url' else tool
        result = group_transport.call(entry, method, params, allowed=allowed)
    else:
        root = _guest_root(entry, allowed)
        args = params.copy()
        if tool == 'fs_search':
            args['parent'] = args.pop('path')
        method = 'get' if tool == 'fs_download_url' else tool.removeprefix('fs_')
        result = _rest(entry, method, args, allowed)
    _check(isinstance(result, dict))
    if tool in ('fs_list', 'fs_search'):
        return _listing(tool, params, result, root), None
    path = params['path']
    if result.get('virtual_path'):
        _check(_relative(root, _path(result['virtual_path'])) == path)
    info = _info(result, path)
    if tool == 'fs_get':
        return info, None
    _check(not info['is_dir'], '请从目录中选择一个具体文件。')
    if mcp:
        result = group_transport.call(entry, 'fs_download_url', params, allowed=allowed)
        _check(isinstance(result, dict))
    return info, _asset(entry, result.get('raw_url'), root, info)
