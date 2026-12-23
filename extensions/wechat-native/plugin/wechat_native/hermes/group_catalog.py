"""Local operation contracts for the public-group resource broker.

Neither tools/list nor model-supplied metadata can extend these operations.
Download descriptors stay with the broker, outside model context.
"""
from __future__ import annotations

from datetime import date
import re
import sys
import unicodedata
from urllib.parse import parse_qs, urlsplit


class GroupCatalogError(ValueError):
    """A fixed, safe error that never echoes secrets, upstream errors or paths."""


_DRIVES = {'shiyun_quark': 'pan.quark.cn', 'shiyun_uc': 'drive.uc.cn'}
_UUID = re.compile(r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}')
_ID = re.compile(r'[A-Za-z0-9_-]{1,160}')
_LINK = re.compile(r'https://t\.me/(?:c/\d+|[A-Za-z0-9_]+)/\d+(?:\?single)?')
_SHARE = re.compile(
    r'(?<![a-z0-9/.:@_-])(?:https?://)?(pan\.quark\.cn|drive\.uc\.cn)/s/([a-z0-9_-]{4,128})'
    r'/?(?![a-z0-9_/-])(?:\?([^\s，。；\'"<>]+))?', re.I | re.ASCII)
_CODE = re.compile(r'(?:提取码|访问码|密码|passcode|password)\s*[：:=]?\s*([a-zA-Z0-9]{1,32})(?![a-zA-Z0-9])', re.I)
_POST = re.compile(r'https?://(?:(?:www|mobile|m)\.)?(?:x|twitter)\.com/'
                   r'(?:(?:[a-z0-9_]{1,15}|i/web)/status(?:es)?|statuses|i/videos(?:/tweet)?)/'
                   r'[0-9]{1,20}(?:/video/[1-4])?/?(?:[?#].*)?', re.I | re.ASCII)
_SEARCH = 'channels(1~10 个频道名、编号或 @用户名的数组), q?, from?, to?, limit?, cursor?'
_TOOLS = {
    'tg_channels': {
        'list_channels': 'q?', 'search_messages': _SEARCH, 'search_files': _SEARCH,
        'get_message': 'message_ref', 'download_file': 'file_ref, wait_seconds?',
        'download_status': 'download_id, wait_seconds?',
    },
    'video2gif': {'twitter_to_gif': 'url, preset?(sticker/balanced/hd), start?, duration?, speed?, direction?, loop?'},
}
for _drive in _DRIVES:
    _prefix = _drive.removeprefix('shiyun_')
    _TOOLS[_drive] = {
        _prefix + '_browse': 'share, passcode?, folder_id?, query?, recursive?, limit?, cursor?',
        _prefix + '_download': 'share, passcode?, file_id, parent_id?',
    }


def _enabled(entry, tool):
    if not isinstance(entry, dict) or entry.get('enabled', True) is not True or entry.get('disabled', False) is not False:
        return False
    rules = entry.get('tools', {})
    if not isinstance(rules, dict) or set(rules) - {'include', 'exclude'}:
        return False
    for names in rules.values():
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            return False
    return ('include' not in rules or tool in rules['include']) and tool not in rules.get('exclude', ())


def description(servers):
    """Only describe effective operations. No remote instructions or connection details."""
    lines = []
    for name, catalog in _TOOLS.items():
        if name not in servers:
            continue
        offered = {tool: fields for tool, fields in catalog.items() if _enabled(servers[name], tool)}
        tools = [f'{tool}({fields})' for tool, fields in offered.items()]
        if not tools:
            continue
        lines.append(name + ' — ' + '，'.join(tools))
        if name in _DRIVES:
            lines.append('share 使用 ' + _DRIVES[name] + '/s/ 分享链接。')
            if any(op.endswith('_download') for op in offered):
                lines.append('按名称查找后把文件 id 传给 file_id，保留 parent_id。')
        elif name == 'tg_channels':
            if 'search_files' in offered or 'search_messages' in offered:
                lines.append('按批查找。例如 {"channels":["@example"],"q":".apk"}。')
            if 'download_file' in offered:
                lines.append('用 file.file_ref 下载。')
            if 'download_status' in offered:
                lines.append('downloading 时用 download_id 续查。')
        else:
            lines.append('公开 X/Twitter 视频转动图。例如 {"url":"https://x.com/example/status/100","preset":"sticker"}。')
    return '\n'.join(lines)


def _check(ok, message='请核对资源工具参数。'):
    if not ok:
        raise GroupCatalogError(message)


def _text(value, limit, *, blank=False):
    return (isinstance(value, str) and len(value) <= limit and (blank or bool(value.strip()))
            and not re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]', value))


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _fields(args, required, optional=()):
    _check(set(required) <= args.keys() <= set(required).union(optional), '缺少必填参数或包含未开放的字段。')


def _integer(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def _normalize_share(server, args):
    text = args['share']
    _check(_text(text, 8192))
    matches = [m for m in _SHARE.finditer(text) if m[1].lower() == _DRIVES[server]]
    _check(len({m[2] for m in matches}) == 1, '请提供一个对应网盘的完整分享链接。')
    link = matches[0]
    args['share'] = f'https://{_DRIVES[server]}/s/{link[2]}'
    pin = args.pop('passcode', '')
    _check(isinstance(pin, str))
    if not pin:
        query = parse_qs(link[3] or '')
        pin = next((query[k][0] for k in ('pwd', 'passcode', 'password', 'code') if k in query), '')
    if not pin and (found := _CODE.search(text)):
        pin = found[1]
    if pin:
        _check(re.fullmatch(r'[A-Za-z0-9]{1,32}', pin), '请核对分享提取码。')
        args['passcode'] = pin


def _drive_args(server, tool, args):
    if tool.endswith('_browse'):
        _fields(args, ('share',), ('passcode', 'folder_id', 'query', 'recursive', 'limit', 'cursor'))
        _check(_matches(_ID, args.get('folder_id', '0')) and _text(args.get('query', ''), 200, blank=True))
        _check(type(args.get('recursive', False)) is bool and _integer(args.get('limit', 100), 1, 200))
        if 'cursor' in args:
            _check(_matches(_ID, args['cursor']) and len(args['cursor']) <= 80)
    else:
        _fields(args, ('share', 'file_id'), ('passcode', 'parent_id', 'mode'))
        _check(_matches(_ID, args['file_id']) and args['file_id'] != '0')
        _check(_matches(_ID, args.setdefault('parent_id', '0')))
        _check(args.setdefault('mode', 'stream') == 'stream', '群内仅开放临时流式下载。')
    _normalize_share(server, args)


def _tg_args(tool, args):
    if tool == 'list_channels':
        _fields(args, (), ('q',))
        _check(_text(args.get('q', ''), 256, blank=True))
    elif tool in ('search_files', 'search_messages'):
        _fields(args, ('channels',), ('q', 'limit', 'cursor', 'from', 'to'))
        channels = args['channels']
        _check(isinstance(channels, list) and 1 <= len(channels) <= 10 and all(_text(c, 256) for c in channels),
               '请从频道列表中每次选择 1 至 10 个频道。')
        _check(_text(args.get('q', ''), 128, blank=True) and _integer(args.get('limit', 10), 1, 30))
        for key in ('from', 'to'):
            if key in args:
                try:
                    _check(date.fromisoformat(args[key]).isoformat() == args[key])
                except (TypeError, ValueError):
                    raise GroupCatalogError('日期请用 YYYY-MM-DD 格式。') from None
        _check(args.get('from', '') <= args.get('to', '9999-12-31'))
        if 'cursor' in args:
            _check(_matches(_UUID, args['cursor']))
    elif tool == 'get_message':
        _fields(args, ('message_ref',))
        _check(_matches(_UUID, args['message_ref']))
    else:
        key = 'file_ref' if tool == 'download_file' else 'download_id'
        _fields(args, (key,), ('wait_seconds',))
        _check(_matches(_UUID, args[key]) and _integer(args.get('wait_seconds', 8), 0, 20))


def _url(value):
    _check(_text(value, 4096) and not re.search(r'[\s\\]', value), '链接无效。')
    try:
        parsed = urlsplit(value)
        _check(parsed.scheme in ('http', 'https') and parsed.hostname and parsed.username is None and parsed.port != 0)
        return parsed
    except ValueError:
        raise GroupCatalogError('链接无效。') from None


def _gif_args(args):
    _fields(args, ('url',), ('preset', 'start', 'duration', 'speed', 'direction', 'loop'))
    url = args['url']
    parts = _url(url)
    cdn = parts.scheme == 'https' and (
        (parts.netloc == 'video.twimg.com' and parts.path.lower().endswith(('.mp4', '.gif')))
        or (parts.netloc == 'pbs.twimg.com' and parts.path.startswith('/media/') and
            (parts.path.lower().endswith('.gif') or parse_qs(parts.query).get('format') == ['gif'])))
    _check(_POST.fullmatch(url) or re.fullmatch(r'https?://t\.co/[a-zA-Z0-9]{1,32}/?(?:[?#].*)?', url) or cdn,
           '请提供公开的 X/Twitter 视频链接。')
    _check(args.get('preset', 'hd') in ('sticker', 'balanced', 'hd'))
    _check(args.get('direction', 'forward') in ('forward', 'reverse', 'pingpong'))
    _check(type(args.get('loop', True)) is bool)
    for key in ('start', 'duration', 'speed'):
        value = args.get(key, 1)
        if key == 'duration' and value is None:
            continue
        _check(type(value) in (int, float) and 0 <= value <= sys.float_info.max)
        if key == 'duration':
            _check(value > 0)
        if key == 'speed':
            _check(value in (.5, 1, 1.5, 2))


def validate(server, entry, tool, arguments):
    """Build the actual remote arguments from an administrator-approved endpoint."""
    _check(isinstance(server, str) and isinstance(tool, str) and tool in _TOOLS.get(server, {})
           and _enabled(entry, tool) and entry.get('_server', server) == server, '本群未开放此资源操作。')
    _check(isinstance(arguments, dict))
    args = dict(arguments)
    if server in _DRIVES:
        _drive_args(server, tool, args)
    elif server == 'tg_channels':
        _tg_args(tool, args)
    else:
        _gif_args(args)
    return args


_INVALID = '资源服务返回的数据不完整，请重新查询。'


def _project(row, fields):
    """Flatten explicitly documented display fields. Never copy a nested object."""
    _check(isinstance(row, dict), _INVALID)
    result = {}
    for name in fields.split():
        value = row.get(name)
        if type(value) is str and _text(value, 65536, blank=True):
            result[name] = value
        elif type(value) is bool or _integer(value, 0, (1 << 63) - 1):
            result[name] = value
    return result


def _list(payload):
    items = payload.get('items')
    _check(isinstance(items, list) and all(isinstance(item, dict) for item in items), _INVALID)
    return items


def _identifier(row, key, pattern):
    value = row.get(key)
    _check(_matches(pattern, value), _INVALID)
    return value


def _drive_listing(payload):
    view = _project(payload, 'title author folder_id recursive partial')
    if payload.get('next_cursor'):
        view['next_cursor'] = _identifier(payload, 'next_cursor', _ID)
    items = view['items'] = []
    for row in _list(payload):
        item = _project(row, 'name is_dir size modified_at')
        item['id'] = _identifier(row, 'id', _ID)
        item['parent_id'] = _identifier(row, 'parent_id', _ID)
        _check(type(item.get('is_dir')) is bool and _text(item.get('name'), 1024), _INVALID)
        # Only the relative path *inside this public share* is displayable.
        path = row.get('path')
        if (_text(path, 4096) and not re.search(r'[:\\]', path)
                and not set(path.split('/')) & {'', '.', '..'}):
            item['path'] = path
        items.append(item)
    return view


def _tg_post(row):
    view = _project(row, 'channel time text excerpt')
    if _matches(_LINK, row.get('link')):
        view['link'] = row['link']
    if 'message_ref' in row:
        view['message_ref'] = _identifier(row, 'message_ref', _UUID)
    if 'file' in row:
        file = row['file']
        view['file'] = _project(file, 'kind name size')
        view['file']['file_ref'] = _identifier(file, 'file_ref', _UUID)
    return view


def _asset(url, name, size, *, authenticated=False):
    _check(_text(name, 255) and name == name.strip() and name not in ('.', '..')
           and not any(c in '/\\:' or unicodedata.category(c) in ('Cc', 'Cf', 'Cs') for c in name)
           and len(name.encode()) <= 255, '文件名无效，无法作为微信附件发送。')
    _check(_integer(size, 1, (1 << 63) - 1), '文件为空或大小无效。')
    return dict(url=url, filename=name, size=size, authenticated=authenticated)


def _tg_result(entry, tool, args, payload):
    if tool == 'list_channels':
        return {'items': [_project(row, 'id title alias username') for row in _list(payload)]}, None
    if tool == 'get_message':
        _check(_text(payload.get('text'), 65536), _INVALID)
        return _tg_post(payload), None
    if tool in ('search_files', 'search_messages'):
        view = _project(payload, 'partial')
        view['items'] = [_tg_post(row) for row in _list(payload)]
        if payload.get('cursor'):
            view['cursor'] = _identifier(payload, 'cursor', _UUID)
        return view, None
    job = _identifier(payload, 'download_id', _UUID)
    _check(tool == 'download_file' or job == args['download_id'], _INVALID)
    status = payload.get('status')
    _check(status in ('completed', 'downloading', 'failed', 'cancelled'), _INVALID)
    view = _project(payload, 'download_id status downloaded_bytes size')
    if status != 'completed':
        return view, None
    # Ignore download_url and never interpret the service's path as a local file.
    # The upstream saves in downloads/ when folder is omitted (mandatory here).
    saved = payload.get('path')
    _check(_text(saved, 270) and saved.startswith('downloads/'), _INVALID)
    base = _url(entry.get('url'))
    _check(base.path in ('/mcp', '/mcp/') and not base.query and not base.fragment, _INVALID)
    url = base._replace(path='/mcp/files/' + job.lower()).geturl()
    return view, _asset(url, saved.removeprefix('downloads/'), payload.get('size'), authenticated=True)


def result(server, entry, tool, arguments, payload):
    """Return a model-facing projection and, separately, an optional private transfer."""
    args = validate(server, entry, tool, arguments)
    _check(isinstance(payload, dict), _INVALID)
    if server == 'tg_channels':
        return _tg_result(entry, tool, args, payload)
    if tool.endswith('_browse'):
        return _drive_listing(payload), None
    # group_transport enforces the approved origin, resolved address and TLS at use.
    url = payload.get('download_url')
    parsed = _url(url)
    _check(not parsed.query and not parsed.fragment, _INVALID)
    if server == 'video2gif':
        _check(re.fullmatch(r'/gifs/[a-f0-9]{32}\.gif', parsed.path), _INVALID)
        return (_project(payload, 'width height frames size_bytes frame_limit_reached'),
                _asset(url, 'video.gif', payload.get('size_bytes')))
    _check(payload.get('mode') == 'stream' and re.fullmatch(r'/s/[A-Za-z0-9_-]{43}', parsed.path), _INVALID)
    return _project(payload, 'name size expires_at'), _asset(url, payload.get('name'), payload.get('size'))


def references(server, tool, arguments, payload):
    """Index only references issued by this operation for the caller's own session."""
    result = {}

    def save(kind, value, pattern=_UUID):
        if _matches(pattern, value):
            result.setdefault(kind, set()).add(value)

    if server == 'tg_channels':
        if tool in ('search_files', 'search_messages'):
            save('cursor', payload.get('cursor'))
            for row in _list(payload):
                save('message_ref', row.get('message_ref'))
                if isinstance(row.get('file'), dict):
                    save('file_ref', row['file'].get('file_ref'))
        elif tool in ('download_file', 'download_status') and payload.get('status') == 'downloading':
            save('download_id', payload.get('download_id'))
    elif server in _DRIVES and tool.endswith('_browse'):
        save('cursor', payload.get('next_cursor'), _ID)
        for row in _list(payload):
            save('folder_id' if row.get('is_dir') else 'file_id', row.get('id'), _ID)
            save('parent_id', row.get('parent_id'), _ID)
    return result


def sizes(server, tool, arguments, payload):
    known = {}
    if server == 'tg_channels' and tool in ('search_messages', 'search_files'):
        pairs = ((f.get('file_ref'), f.get('size')) for row in _list(payload)
                 if isinstance((f := row.get('file')), dict))
    elif server in _DRIVES and tool.endswith('_browse'):
        pairs = ((row.get('id'), row.get('size')) for row in _list(payload) if row.get('is_dir') is False)
    else:
        return known
    for ident, size in pairs:
        if isinstance(ident, str) and _integer(size, 1, (1 << 63) - 1):
            known[ident] = size
    return known
