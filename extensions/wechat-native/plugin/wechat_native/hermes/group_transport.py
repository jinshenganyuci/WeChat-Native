"""Small stateless client for administrator-approved group resources.

The only endpoints with credentials are the fixed MCP URL and Telegram's
same-origin file API. Never consult environment proxies, netrc, default MCP
connections, model-supplied headers or the host filesystem for attachments.
"""
from __future__ import annotations

from contextlib import contextmanager
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
from urllib.parse import urljoin, urlsplit, unquote

from ..core.access import AccessError


class ResourceError(Exception):
    """Only fixed explanations may be returned to a public group."""


class TooLarge(ResourceError):
    def __init__(self):
        super().__init__('文件超出本次微信附件的大小上限。')


_LAN = tuple(map(ipaddress.ip_network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7')))
_JSON_LIMIT = 4 << 20
_ALIST = ('alist', 'alist_guest')
_TOOLS = {
    'tg_channels': {'list_channels', 'search_messages', 'get_message', 'search_files', 'download_file',
                    'download_status'},
    'shiyun_quark': {'quark_browse', 'quark_download'},
    'shiyun_uc': {'uc_browse', 'uc_download'},
    'video2gif': {'twitter_to_gif'},
    **{key: {'fs_list', 'fs_search', 'fs_get', 'fs_download_url'} for key in _ALIST},
}
_MCP_VERSIONS = ('2025-06-18', '2025-03-26', '2025-11-25', '2024-11-05')
_INVALID = '资源服务响应格式不正确。'
_UNSAFE = '只支持已批准服务的资源地址或安全的公网 HTTPS 下载地址。'
_IO_ERRORS = (OSError, ValueError, TypeError, RecursionError, OverflowError, http.client.HTTPException)


def _check(ok, message=_INVALID):
    if not ok:
        raise ResourceError(message)


def _live(allowed):
    try:
        active = allowed is None or allowed()
    except AccessError:
        active = False
    _check(active, '群授权、资源权限或当前回合已失效。')


def _url(value):
    _check(isinstance(value, str) and re.fullmatch(r'[!-~]{1,16384}', value)
           and not any(c in value for c in ('#', '\\', '"', '<', '>')), _UNSAFE)
    try:
        u = urlsplit(value)
        _check(u.scheme in ('http', 'https') and u.hostname and u.port != 0
               and re.fullmatch(r'(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?', u.netloc)
               and not u.path.startswith('//'), _UNSAFE)
    except ValueError:
        raise ResourceError(_UNSAFE) from None
    return u


def _origin(u):
    return u.scheme, u.hostname, u.port or (443 if u.scheme == 'https' else 80)


def _lan(u):
    try:
        addr = ipaddress.ip_address(u.hostname)
    except ValueError:
        raise ResourceError(_UNSAFE) from None
    _check(any(addr in net for net in _LAN), _UNSAFE)
    return addr


def _base(entry):
    u = _url(entry.get('url'))
    _lan(u)
    _check(not u.query and u.path.rstrip('/') in ('', '/api/fs', '/mcp'), _UNSAFE)
    return u


def _public(u, *, resolve_fake=None):
    # Check every DNS answer, including mixed responses. Pass only a validated
    # numeric address to connect(), preserving the original Host and TLS SNI.
    _check(u.scheme == 'https' and u.port in (None, 443), _UNSAFE)
    try:
        ips = [ipaddress.ip_address(u.hostname)]
    except ValueError:
        _check(re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*', u.hostname)
               and not u.hostname.endswith(('.local', '.localhost', '.internal', '.arpa')), _UNSAFE)
        try:
            answers = socket.getaddrinfo(u.hostname, 443, type=socket.SOCK_STREAM)
            ips = [ipaddress.ip_address(answer[4][0]) for answer in answers]
            # Only a validated hostname can opt into the group's DNS fallback.
            # Never exempt literals, mixed replies or an actual LAN address.
            if (resolve_fake and ips and all(i in ipaddress.ip_network("198.18.0.0/15") for i in ips)):
                ips = resolve_fake(u.hostname)
        except (ValueError, OSError):
            raise ResourceError('无法解析公开下载地址。') from None
    _check(ips and all(i.is_global and not i.is_multicast and not i.is_reserved and
                       (i.version == 4 or not (i.ipv4_mapped or i.sixtofour or i.teredo or i.is_site_local))
                       for i in ips), _UNSAFE)
    return next((i for i in ips if i.version == 4), ips[0])


def _authorization(entry):
    headers = entry.get('headers', {})
    if not headers:
        return {}
    _check(set(headers) == {'Authorization'} and isinstance(headers['Authorization'], str)
           and re.fullmatch(r'Bearer [!-~]{1,4096}', headers['Authorization']), '请检查群资源服务凭据。')
    return {'Authorization': headers['Authorization']}


def _no_echo(entry, text):
    bearer = _authorization(entry).get('Authorization')
    _check(not bearer or bearer[7:] not in text, '资源服务返回了不适合公开的数据。')


def _target(entry, server, value, *, redirect=False):
    _check(server in _TOOLS and entry.get('_server', server) == server, _UNSAFE)
    base, u = _base(entry), _url(value)
    _no_echo(entry, unquote(value))
    same = _origin(base) == _origin(u)
    if server == 'tg_channels':
        _check(same and not redirect and not u.query and re.fullmatch(
            r'/mcp/files/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', u.path, re.I), _UNSAFE)
        return u, _lan(u), False
    if server == 'video2gif':
        _check(not u.query and re.fullmatch(r'/gifs/[0-9a-f]{32}\.gif', u.path), _UNSAFE)
    elif server not in _ALIST:
        _check(not u.query and re.fullmatch(r'/s/[a-zA-Z0-9_-]{43}', u.path), _UNSAFE)
    local = same or any(_origin(_url(origin)) == _origin(u) for origin in entry.get('download_origins', ()))
    if local:
        _check(not redirect, _UNSAFE)
        if server in _ALIST:
            path = unquote(u.path)
            _check(u.path.startswith(('/d/', '/p/')) and not re.search(r'[%\\\x00-\x1f\x7f]', path)
                   and not set(path[1:].split('/')) & {'', '.', '..'}
                   and (not u.query or re.fullmatch(r'sign=[a-zA-Z0-9_~%+=.:-]*', u.query)), _UNSAFE)
        return u, _lan(u), False
    return u, _public(u), True


def link(entry, server, url):
    """Expose only a verified public HTTPS link. Never announce NAS addresses."""
    try:
        return url if _target(entry, server, url)[2] else None
    except ResourceError:
        return None


@contextmanager
def _request(entry, u, ip, *, public=False, body=None, headers=None, timeout=30):
    host, port = _origin(u)[1:]
    # auto_open=False forbids an implicit second resolution/reconnect.
    conn = http.client.HTTPConnection(host, port)
    conn.auto_open = False
    conn.set_debuglevel(0)
    try:
        if u.scheme == 'https':
            from .friend_mcp import mcp_ssl_context
            context = ssl.create_default_context() if public else mcp_ssl_context(entry)
            _check(context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED, _UNSAFE)
        sock = conn.sock = socket.socket(socket.AF_INET if ip.version == 4 else socket.AF_INET6, socket.SOCK_STREAM)
        sock.settimeout(min(float(entry.get('connect_timeout', 12)), 60))
        sock.connect((str(ip), port))
        if u.scheme == 'https':
            conn.sock = context.wrap_socket(sock, server_hostname=host)
        conn.sock.settimeout(timeout)
        path = u.path + ('?' + u.query if u.query else '')
        # Explicit Host prevents the plain HTTPConnection helper from confusing
        # an approved HTTPS service on port 80 with an HTTP default port.
        conn.request('POST' if body is not None else 'GET', path or '/', body=body,
                     headers={'Host': u.netloc, 'Accept-Encoding': 'identity', 'Connection': 'close',
                              **(headers or {})})
        with conn.getresponse() as response:
            yield response
    except TimeoutError:
        raise ResourceError('资源服务请求超时，请稍后重试。') from None
    except (ssl.SSLError, AccessError):
        raise ResourceError('资源服务证书校验失败，请检查群档案中的 CA 配置。') from None
    except _IO_ERRORS:
        raise ResourceError('资源连接中断或文件传输失败。') from None
    finally:
        conn.close()


def _length(response):
    headers = response.headers
    lengths = headers.get_all('Content-Length', [])
    encoding = headers.get_all('Transfer-Encoding', [])
    _check(len(lengths) <= 1 and (not encoding or (not lengths and [s.lower() for s in encoding] == ['chunked']))
           and [s.lower() for s in headers.get_all('Content-Encoding', [])] in ([], ['identity']))
    if lengths:
        _check(re.fullmatch('[0-9]{1,20}', lengths[0]))
        return int(lengths[0])
    return None


def _ok(response):
    if response.status in (401, 403):
        raise ResourceError('资源服务拒绝了此请求，请检查服务授权或分享有效期。')
    if response.status in (404, 410):
        raise ResourceError('资源不存在或下载地址已过期。')
    _check(response.status == 200, '资源服务暂时不可用，请稍后重试。')


def _pairs(items):
    value = dict(items)
    _check(len(value) == len(items))
    return value


def _read(response, *, request_id=None, timeout=60):
    _ok(response)
    size = _length(response)
    _check(size is None or size <= _JSON_LIMIT)
    kind = response.headers.get_content_type()
    deadline = time.monotonic() + timeout
    if kind == 'application/json':
        body = bytearray()
        while len(body) <= _JSON_LIMIT:
            _check(time.monotonic() < deadline, '资源服务请求超时，请稍后重试。')
            piece = response.read1(min(65536, _JSON_LIMIT + 1 - len(body)))
            if not piece:
                break
            body.extend(piece)
        _check(0 < len(body) <= _JSON_LIMIT and (size is None or size == len(body)))
        return json.loads(body.decode('utf-8'), object_pairs_hook=_pairs)
    _check(request_id is not None and kind == 'text/event-stream')
    # Streamable HTTP permits notifications before the actual RPC reply and
    # need not close its event stream once that reply has been delivered.
    remaining, data = _JSON_LIMIT, []
    while remaining and time.monotonic() < deadline:
        line = response.readline(remaining + 1)
        _check(line and len(line) <= remaining)
        remaining -= len(line)
        line = line.rstrip(b'\r\n')
        if line.startswith(b'data:'):
            data.append(line[5:].lstrip(b' '))
        elif not line and data:
            raw = b'\n'.join(data).strip()
            data.clear()
            if not raw:
                continue  # An empty data event may prime the resumable stream.
            event = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs)
            _check(isinstance(event, dict))
            if event.get('id') == request_id:
                return event
    raise ResourceError(_INVALID)


def _post(entry, u, headers, payload, *, request_id=None, notification=False):
    timeout = min(float(entry.get('timeout', 120)), 600)
    raw = json.dumps(payload, allow_nan=False).encode() if payload is not None else None
    with _request(entry, u, _lan(u), body=raw, headers=headers, timeout=timeout) as reply:
        if notification:
            _check(reply.status in (200, 202, 204))
            return None, None
        content = _read(reply, request_id=request_id, timeout=timeout)
        _check(isinstance(content, dict))
        if request_id is not None:
            _check(content.get('jsonrpc') == '2.0' and type(content.get('id')) is int
                   and content['id'] == request_id)
            _check('error' not in content, '资源服务未能执行此操作，请检查资源是否可用。')
            content = content.get('result')
            _check(isinstance(content, dict))
        return content, reply.headers.get('Mcp-Session-Id')


def call(entry, tool, arguments, *, allowed=None):
    """One Streamable HTTP MCP exchange, including legacy protocol negotiation."""
    u = _base(entry)
    server, tools = entry.get('_server'), entry.get('tools', {})
    _check(u.path.rstrip('/') == '/mcp' and isinstance(arguments, dict) and isinstance(tool, str)
           and tool in _TOOLS.get(server, entry.get('_public_tools', ()))
           and ('include' not in tools or tool in tools['include']) and tool not in tools.get('exclude', ()),
           '该群未批准此资源操作。')
    _check(server not in _ALIST or not entry.get('headers'), 'AList 仅允许无凭据的访客查询。')
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
               **_authorization(entry)}
    if server == 'tg_channels' and entry.get('_no_store') is True:
        headers['Cache-Control'] = 'no-store'
    if entry.get('protocol') == 'legacy':
        headers['MCP-Protocol-Version'] = _MCP_VERSIONS[0]
    _live(allowed)
    init, session = _post(entry, u, headers, {
        'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
        'params': {'protocolVersion': _MCP_VERSIONS[0], 'capabilities': {},
                   'clientInfo': {'name': 'wechat-native-group', 'version': '1.0'}},
    }, request_id=1)
    version = init.get('protocolVersion')
    _check(version in _MCP_VERSIONS, '资源服务的 MCP 版本暂不支持。')
    headers['MCP-Protocol-Version'] = version
    if session is not None:
        _check(re.fullmatch('[!-~]{1,256}', session))
        headers['Mcp-Session-Id'] = session
    _live(allowed)
    _post(entry, u, headers, {'jsonrpc': '2.0', 'method': 'notifications/initialized'}, notification=True)
    _live(allowed)
    reply, _ = _post(entry, u, headers, {
        'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': tool, 'arguments': arguments},
    }, request_id=2)
    _live(allowed)
    _check(not reply.get('isError'), '资源操作未成功，请检查分享、提取码或文件是否仍然有效。')
    payload = reply.get('structuredContent')
    if payload is None:
        blocks = reply.get('content')
        _check(isinstance(blocks, list) and len(blocks) == 1 and isinstance(blocks[0], dict)
               and blocks[0].get('type') == 'text' and isinstance(blocks[0].get('text'), str))
        payload = blocks[0]['text']
        try:
            payload = json.loads(payload, object_pairs_hook=_pairs)
        except json.JSONDecodeError:
            pass
    _no_echo(entry, json.dumps(payload, ensure_ascii=False))
    return payload


def guest(entry, method, arguments, *, allowed=None):
    """AList's fixed anonymous REST subset. No session, cookies or redirects."""
    u = _base(entry)
    _check(entry.get('_server', 'alist_guest') in _ALIST and u.path.rstrip('/') in ('', '/api/fs')
           and method in ('me', 'list', 'search', 'get') and not entry.get('headers')
           and isinstance(arguments, dict), '只允许 AList 访客只读接口。')
    _live(allowed)
    path = '/api/me' if method == 'me' else '/api/fs/' + method
    result, _ = _post(entry, u._replace(path=path), {'Content-Type': 'application/json', 'Accept': 'application/json'},
                      None if method == 'me' else arguments)
    _live(allowed)
    return result


def download(entry, server, url, writer, limit, *, allowed=None, filename=None):
    """Stream into a caller-owned private temporary file, never a path from the model."""
    _check(type(limit) is int and limit > 0)
    _live(allowed)
    deadline = time.monotonic() + 600
    for hop in range(4):
        u, ip, public = _target(entry, server, url, redirect=bool(hop))
        headers = {'Accept': 'application/octet-stream' if server == 'tg_channels' else '*/*'}
        if server == 'tg_channels':
            headers.update(_authorization(entry))
        _live(allowed)
        with _request(entry, u, ip, public=public, headers=headers, timeout=60) as response:
            if response.status in (301, 302, 303, 307, 308):
                locations = response.headers.get_all('Location', [])
                _check(server in _ALIST and len(locations) == 1 and locations[0] and hop < 3, _UNSAFE)
                url = urljoin(url, locations[0])
                continue
            if response.status == 413:
                raise TooLarge()
            _ok(response)
            size = _length(response)
            if size is not None and size > limit:
                raise TooLarge()
            if server == 'tg_channels':
                names = response.headers.get_all('X-File-Name', [])
                _check(size and response.headers.get_content_type() == 'application/octet-stream'
                       and len(names) == 1 and 0 < len(names[0]) <= 2048)
                name = unquote(names[0], errors='strict')
                _check(re.fullmatch(r'[^/\\\x00-\x1f\x7f]+', name) and name not in ('.', '..')
                       and (filename is None or filename == name))
            written, check_at = 0, 0
            while True:
                now = time.monotonic()
                _check(now < deadline, '文件下载超时。')
                if now >= check_at:
                    _live(allowed)
                    check_at = now + 1
                block = response.read1(min(limit + 1 - written, 256 << 10))
                if not block:
                    break
                written += len(block)
                if written > limit:
                    raise TooLarge()
                _check(writer.write(block) == len(block), '暂存文件写入失败。')
            _check(written and (size is None or written == size), '下载文件为空或传输不完整。')
            _live(allowed)
            return written
    raise ResourceError(_UNSAFE)
