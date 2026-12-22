"""The immutable verifier. Only a signed set of Python sources can be activated."""
from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
import time
import urllib.request
import zlib

REPO = "jinshenganyuci/WeChat-Native"
PREFIX = "extensions/wechat-native/"
PLUGIN = "plugin/wechat_native/"
INDEX = PLUGIN + "updates/manifest.json"
KEY = "4fa1da02a89f6e30ce2367f16feb860e59dd35472d7878f13073fc458577bae6"
DOMAIN = b"WeChat-Native/python-release/v1\0"
MAX_SOURCE = 6 << 20
MAX_PACKAGE = 16 << 20


class UpdateError(Exception):
    pass


def require(condition, text="微信插件包格式或完整性校验失败。"):
    if not condition:
        raise UpdateError(text)


def canonical(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def version(value):
    require(isinstance(value, str) and re.fullmatch(r'(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}', value))
    return tuple(map(int, value.split('.')))


def _pairs(items):
    result = dict(items)
    require(len(items) == len(result))
    return result


def parse(raw):
    try:
        return json.loads(raw, object_pairs_hook=_pairs)
    except (ValueError, RecursionError, TypeError):
        raise UpdateError("插件版本清单无效。") from None


def verify(raw):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.exceptions import InvalidSignature

    doc = parse(raw)
    require(isinstance(doc, dict) and set(doc) == {"version", "contract", "payload", "signature", "schema"})
    signature = doc.pop("signature")
    require(isinstance(signature, str) and re.fullmatch('[0-9a-f]{128}', signature))
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(KEY)).verify(bytes.fromhex(signature), DOMAIN + canonical(doc))
    except (InvalidSignature, ValueError):
        raise UpdateError("微信插件签名无效，已保留当前版本。") from None
    require(type(doc["schema"]) is int and doc["schema"] == 1, "插件包格式已变更，本次需要更新 Docker 镜像。")
    version(doc["version"])
    for field in ("payload", "contract"):
        require(isinstance(doc[field], str) and re.fullmatch('[a-f0-9]{64}', doc[field]))
    return doc


def describe(files):
    """Compute exactly the same UI, host, immutable loader and Python hashes at signing and install."""
    plugin = files[PLUGIN + "plugin.yaml"]
    metadata = parse(files[PLUGIN + "dashboard/manifest.json"])
    name = metadata.pop("version")
    version(name)
    require(metadata.get("name") == "wechat_native" and re.findall(rb"^version: (\S+)$", plugin, re.M) == [name.encode()])
    fixed, sources = {}, {}
    for path, content in files.items():
        if path == INDEX:
            continue
        if path.startswith(PLUGIN):
            rel = path[len(PLUGIN):]
            if rel == 'plugin.yaml':
                content = re.sub(rb'^version: \S+$', b'version: *', content, flags=re.M)
            elif rel == 'dashboard/manifest.json':
                content = canonical(metadata)
            elif rel == 'compatibility.json':
                contract = parse(content)
                require(type(contract.get('epoch')) is int and contract['epoch'] >= 1
                        and contract.get('backward_compatible') is True
                        and isinstance(contract.get('migration'), str) and contract['migration'])
            elif rel.endswith('.py') and rel != '__init__.py' and not rel.startswith(('updates/', 'dashboard/')):
                require(re.fullmatch(r'(?:[a-zA-Z_]\w*/)*[a-zA-Z_]\w*\.py', rel, re.ASCII))
                sources[rel] = content
                continue
        elif not path.startswith(('compat/', 'runtime/', 'ui/')) or '.test.' in path:
            continue
        fixed[path] = digest(content)
    require({'hermes/adapter.py', 'core/phone.py', 'compat/native.py'} <= sources.keys())
    require(0 < sum(map(len, sources.values())) <= MAX_SOURCE and len(sources) <= 512)
    payload = {path: digest(data) for path, data in sources.items()}
    return dict(schema=1, version=name, contract=digest(canonical(fixed)), payload=digest(canonical(payload))), sources


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _get(url, limit, *, accept="application/octet-stream"):
    # All three hosts and paths are compiled into this image. Do not inherit
    # proxy credentials, redirects, cookies, API keys or caller-supplied URLs.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    request = urllib.request.Request(url, headers={"User-Agent": "WeChat-Native-Updater", "Accept": accept,
                                                   "Cache-Control": "no-cache"})
    try:
        deadline = time.monotonic() + 40
        with opener.open(request, timeout=15) as response:
            require(response.status == 200 and response.geturl() == url)
            result = bytearray()
            while chunk := response.read1(65536):
                result += chunk
                require(len(result) <= limit, "插件下载内容超出大小限制。")
                if time.monotonic() > deadline:
                    raise TimeoutError
        return bytes(result)
    except (OSError, ValueError):
        raise UpdateError("无法从官方微信插件仓库下载，请稍后重试。") from None


def latest():
    ref = _get(f"https://api.github.com/repos/{REPO}/commits/main", 128,
               accept="application/vnd.github.sha").strip()
    require(re.fullmatch(rb'[a-f0-9]{40}', ref), '无法取得官方微信插件版本。')
    revision = ref.decode("ascii")
    raw = _get(f"https://raw.githubusercontent.com/{REPO}/{revision}/{PREFIX}{INDEX}", 4096)
    return revision, verify(raw)


def archive(revision):
    require(isinstance(revision, str) and re.fullmatch('[a-f0-9]{40}', revision))
    return _get(f"https://codeload.github.com/{REPO}/tar.gz/{revision}", MAX_PACKAGE)


def unpack(blob, revision):
    # No tar member is ever extracted to disk or executed. Bound gzip expansion
    # *before* parsing extended tar headers, and reject aliases and sparse files.
    require(len(blob) <= MAX_PACKAGE and re.fullmatch('[a-f0-9]{40}', revision))
    root = f"WeChat-Native-{revision}"
    seen, files = set(), {}
    try:
        inflater = zlib.decompressobj(31)
        data = inflater.decompress(blob, 48 << 20)
        require(inflater.eof and not inflater.unconsumed_tail and not inflater.unused_data)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as stream:
            for entry in stream:
                parts = entry.name.split("/")
                require(parts[0] == root and not {"", ".", ".."}.intersection(parts)
                        and "\\" not in entry.name and len(parts) <= 32
                        and entry.name not in seen and len(seen) < 4096)
                seen.add(entry.name)
                if entry.isdir():
                    continue
                require(entry.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not entry.sparse
                        and 0 <= entry.size <= MAX_PACKAGE)
                path = '/'.join(parts[1:])
                if path.startswith(PREFIX):
                    files[path[len(PREFIX):]] = stream.extractfile(entry).read()
        doc = verify(files[INDEX])
        calculated, sources = describe(files)
        require(doc == calculated, "插件包内容与签名清单不符，已取消升级。")
        for path, source in sources.items():
            compile(source, path, "exec", dont_inherit=True)
        return doc, sources
    except (KeyError, AttributeError, SyntaxError, TypeError, ValueError, OSError, RecursionError,
            EOFError, zlib.error, tarfile.TarError):
        raise UpdateError("插件包不完整或不兼容当前 Python 版本。") from None
