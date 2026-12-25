"""Administrator decisions over explicit, profile-local HTTP MCP servers.

A candidate is data only. Listing or approving one never imports a profile's
plugins, spawns a command, resolves a hostname, or opens an MCP connection.
"""
from contextlib import closing
from copy import deepcopy
import fcntl
import hashlib
import hmac
import ipaddress
import math
import os
from pathlib import Path
import re
import sqlite3
import ssl
import stat
from urllib.parse import urlsplit

from ..core.access import AccessError, _encode, _private
from .friend_policy import ALLOWED, FORBIDDEN


_NAME = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_FIELDS = {"url", "headers", "enabled", "disabled", "tools", "timeout", "connect_timeout", "protocol",
           "ssl_verify", "strict_redirect_headers"}
_RESERVED = FORBIDDEN | ALLOWED.keys() | {"hermes", "all", "no_mcp", "default", "wechat_native"}
_PRIVATE = {"privatememory", "companymemory", "yundiannas", "playwrightvps", "wechatnative",
            "wechatgroupresources", "wechatsend", "wechatfavorites"}
_GUEST = {"alist", "alist_guest"}
_GUEST_TOOLS = {"fs_list", "fs_search", "fs_get", "fs_download_url"}
_GROUP = _GUEST | {"tg_channels", "shiyun_quark", "shiyun_uc", "video2gif"}
_PROTOCOLS = ("auto", "legacy", "handshake", "stateless", "modern", "2026-07-28")
_LAN = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
_TOKEN = r"[a-zA-Z0-9._~+/-]+=*"


def _key(name):
    return "MCP_" + name.upper().replace("-", "_").strip("_") + "_API_KEY"


def _safe_name(name):
    # Bare MCP names are aliases in Hermes. A collision would merge the
    # server into the corresponding native toolset, even without a pin.
    from ..compat.native import BUILTIN_TOOL_NAMES, BUILTIN_TOOLSET_NAMES, _LEGACY_TOOLSET_MAP

    lower = name.lower()
    return (lower not in _RESERVED and lower not in BUILTIN_TOOL_NAMES
            and lower not in BUILTIN_TOOLSET_NAMES and lower not in _LEGACY_TOOLSET_MAP
            and re.sub("[-_]", "", lower) not in _PRIVATE
            and not lower.startswith(("mcp-", "hermes-"))
            and bool(name.strip("-_")))


def _url(url, *, lan_only):
    # Do not resolve names during review. In particular, private DNS names,
    # alternative numeric IP syntaxes and link-local addresses grant no right
    # to transmit an unencrypted bearer credential.
    if (not isinstance(url, str) or not url.isascii() or any(c in url for c in "$\\?#%")
            or re.search(r"[\s\x00-\x1f\x7f]", url)):
        raise AccessError("请使用不含凭据、查询参数或转义字符的服务地址")
    try:
        parsed = urlsplit(url)
        if (not url.startswith(("http://", "https://")) or not parsed.hostname
                or parsed.username is not None or parsed.port == 0
                or parsed.netloc.endswith(":") or "//" in parsed.path
                or set(parsed.path.split("/")) & {".", ".."}
                or not re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[1-9][0-9]{0,4})?", parsed.netloc)):
            raise ValueError
    except ValueError:
        raise AccessError("请核对 MCP 协议、主机、端口和路径") from None
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        # A friend may also use a TLS-protected public MCP endpoint.
        if (not lan_only and parsed.scheme == "https" and not parsed.hostname.endswith(".localhost")
                and re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", parsed.hostname)):
            return parsed
    else:
        if any(address in subnet for subnet in _LAN) or (
                not lan_only and parsed.scheme == "https" and address.is_global
                and not address.is_multicast and not address.is_reserved):
            return parsed
    raise AccessError("群资源及明文 HTTP 服务须使用可信内网 IP，不能使用回环或链路本地地址")


def _read_file(parent, name, *, secret):
    """Read a single regular file relative to its checked directory descriptor."""
    if not parent.is_absolute() or parent.resolve(strict=True) != parent:
        raise ValueError
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        folder = os.fstat(directory)
        if folder.st_uid not in (0, os.geteuid()) or folder.st_mode & 0o022:
            raise ValueError
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid not in ((os.geteuid(),) if secret else (0, os.geteuid()))
                    or info.st_mode & (0o077 if secret else 0o022) or not 0 < info.st_size <= 2**20):
                raise ValueError
            data = file.read(info.st_size)
            if len(data) != info.st_size or info.st_ctime_ns != os.fstat(fd).st_ctime_ns:
                raise ValueError
            return data, (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size)
    finally:
        os.close(directory)


def _bearer(home, ref, env):
    # Independently verify that the resolved value was an explicit literal in
    # this profile. Never substitute a variable from the process or owner.
    try:
        raw, generation = _read_file(home, ".env", secret=True)
        found = re.findall(r"(?m)^[ \t]*(?:export[ \t]+)?" + re.escape(ref) +
                           r"[ \t]*=[ \t]*(['\"]?)(" + _TOKEN + r")\1[ \t]*(?:#.*)?\r?$",
                           raw.decode("utf-8-sig"))
        if len(found) == 1 and len(found[0][1]) <= 4096 and found[0][1] == env.get(ref):
            return generation
    except (OSError, RuntimeError, ValueError):
        pass
    raise AccessError("请在当前档案的私有 .env 中配置此服务独立的 Bearer 密钥")


def _certificate(home, value, *, digest=None):
    try:
        path = Path(value)
        if (str(path) != value or path.parent != home / "mcp-ca"
                or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.(pem|crt)", path.name)):
            raise ValueError
        raw, generation = _read_file(path.parent, path.name, secret=False)
        actual = hashlib.sha256(raw).hexdigest()
        if b"PRIVATE KEY" in raw or (digest is not None and digest != actual):
            raise ValueError
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=raw.decode("ascii"))
        return context, generation, actual
    except (OSError, RuntimeError, TypeError, ValueError):
        raise AccessError("请使用当前档案 mcp-ca 目录内独立、安全的 PEM 格式 CA 文件绝对路径") from None


def mcp_ssl_context(entry):
    """Revalidate and load the exact reviewed CA bytes without reopening a path."""
    value = entry.get("ssl_verify", True)
    if value is True:
        return ssl.create_default_context()
    if not isinstance(value, str) or not entry.get("_ca_sha256"):
        raise AccessError("MCP 证书未通过审核")
    if entry.get("_owner_ca"):
        from .group_exports import ca_context
        return ca_context(value, entry["_ca_sha256"])[0]
    return _certificate(Path(value).parent.parent, value, digest=entry["_ca_sha256"])[0]


def validate_group_candidate(home, name, entry, token):
    """Use exactly the dispatch policy for WebUI edits, before writing .env."""
    if not isinstance(name, str) or name not in _GROUP:
        raise AccessError("此服务不能作为群资源服务")
    if name in _GUEST and token:
        raise AccessError("不得给 AList guest 配置凭据")
    _endpoint(home, name, entry, {_key(name): token}, group=True, preview=True)


def _endpoint(home, name, entry, env, *, group, preview=False, exported=False):
    if (not isinstance(entry, dict) or set(entry) - _FIELDS - ({"download_origins"} if group else set())
            or any(type(entry.get(k, False)) is not bool for k in ("enabled", "disabled"))
            or (name not in _GROUP if group and not exported else not _safe_name(name))):
        raise AccessError("服务名或配置项不在此档案允许的范围内")
    parsed = _url(entry.get("url"), lan_only=group)
    if group:
        paths = {"/mcp", "/mcp/"}
        if name in _GUEST:
            paths.update({"", "/", "/api/fs", "/api/fs/"})
            if entry.get("headers", {}) != {}:
                raise AccessError("群内 AList 仅允许无认证的 guest 只读服务")
        elif not exported and not entry.get("headers"):
            raise AccessError("该群资源服务需要本档案专用的 Bearer 密钥")
        if parsed.path not in paths:
            raise AccessError("请使用 /mcp 端点，AList guest 也可使用根地址或 /api/fs")
        origins = entry.get("download_origins", [])
        if not isinstance(origins, list) or any(_url(url, lan_only=True).path for url in origins):
            raise AccessError("下载地址白名单只能填写内网协议、IP 和端口，不含路径")
    if entry.get("protocol", "auto") not in (("auto", "legacy") if group else _PROTOCOLS):
        raise AccessError("请核对 MCP 协议模式")
    if entry.get("strict_redirect_headers", True) is not True:
        raise AccessError("不允许向重定向地址转发 MCP 私有请求头")
    ca, ca_hash = None, None
    if entry.get("ssl_verify", True) is not True:
        if parsed.scheme != "https" or not isinstance(entry["ssl_verify"], str):
            raise AccessError("HTTPS 必须验证证书，HTTP 服务不使用 CA 路径")
        _, ca, ca_hash = _certificate(home, entry["ssl_verify"])
    credential = None
    if entry.get("headers", {}) != {}:
        ref = _key(name)
        if entry["headers"] != {"Authorization": "Bearer $" + "{" + ref + "}"}:
            raise AccessError("仅支持引用本档案中同名服务的 MCP 密钥")
        if preview:
            if (not isinstance(env.get(ref), str) or len(env[ref]) > 4096
                    or not re.fullmatch(_TOKEN, env[ref])):
                raise AccessError("请提供有效的 Bearer 密钥")
        else:
            credential = _bearer(home, ref, env)
    tools = entry.get("tools", {})
    if (not isinstance(tools, dict) or set(tools) - {"include", "exclude"}
            or any(not isinstance(names, list) or not all(isinstance(tool, str) and _NAME.fullmatch(tool)
                                                          for tool in names) for names in tools.values())):
        raise AccessError("请核对 MCP 工具筛选列表")
    if group and name in _GUEST and set(tools.get("include", ())) - _GUEST_TOOLS:
        raise AccessError("群资源只能使用 AList guest 只读工具")
    for key in ("timeout", "connect_timeout"):
        if key in entry and (type(entry[key]) not in (int, float) or not entry[key] > 0
                             or (type(entry[key]) is float and not math.isfinite(entry[key]))):
            raise AccessError("请核对 MCP 超时设置")
    return parsed, credential, ca, ca_hash


def _digest(value):
    return hashlib.sha256(_encode(value)).hexdigest()


class MCPApprovals:
    """Store grants separately from the friend-controlled config and state."""
    def __init__(self, state, binding):
        self.path = Path(state) / "friend-mcp.sqlite3"
        self.scope = _digest(binding)

    def _credential_version(self, name, server, token):
        # Several independently approved group servers share one .env file.
        # Rotate only the edited server's approval, without projecting a hash
        # that can be used to check guesses for a weak bearer offline.
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(_private(self.path.with_name("group-mcp.key")), "r+b") as file:
            fcntl.flock(file.fileno(), fcntl.LOCK_EX)
            key = file.read(33)
            if not key:
                key = os.urandom(32)
                file.write(key)
                file.flush()
                os.fsync(file.fileno())
            if len(key) != 32:
                raise AccessError("请核对群 MCP 审批密钥")
            return hmac.digest(key, _encode([self.scope, name, server, token]), "sha256").hex()

    def _read(self, name, identity):
        if not identity:
            return {}
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return {}
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise AccessError("MCP 授权账本权限不安全")
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            return dict(db.execute("SELECT server, digest FROM approvals WHERE scope=? AND name=? AND identity=?",
                                   (self.scope, name, identity)))

    def forget(self, name, identity):
        if self._read(name, identity):
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.execute("DELETE FROM approvals WHERE scope=? AND name=? AND identity=?",
                           (self.scope, name, identity))

    def record(self, name, identity, server, digest, approved):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(_private(self.path))
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS approvals (
                scope TEXT NOT NULL, name TEXT NOT NULL, identity TEXT NOT NULL,
                server TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(scope, name, identity, server))""")
            key = self.scope, name, identity, server
            if approved:
                db.execute("INSERT OR REPLACE INTO approvals VALUES (?,?,?,?,?)", (*key, digest))
            else:
                db.execute("DELETE FROM approvals WHERE scope=? AND name=? AND identity=? AND server=?", key)

    def inspect(self, home, name, identity, cfg, env, *, group=False, _resolved=None):
        """Project only non-secret information. Group approvals have a separate purpose."""
        entries = cfg.get("wechat_group_mcp" if group else "mcp_servers", {})
        if not isinstance(entries, dict):
            raise AccessError("请核对 MCP 服务配置")
        granted = self._read(name, identity) if entries else {}
        result, credentials, aliases = [], set(), set()
        # An API key reserved for a configured but pending service is inert.
        # It must never become a model credential or a WeChat tool grant.
        native = cfg.get("mcp_servers", {})
        if isinstance(native, dict):
            credentials.update(_key(n) for n in native if isinstance(n, str) and _NAME.fullmatch(n)
                               and _key(n) in env)
        exports = {}
        if group:
            from .group_exports import SOURCE, catalog
            sources = [k for k, entry in entries.items() if entry == SOURCE]
            if sources:
                exports = catalog(home.parent.parent, self, name, identity, only=sources)
        directory = home.stat()
        for server, entry in entries.items():
            if (not isinstance(server, str) or not _NAME.fullmatch(server) or not isinstance(entry, dict)
                    or any(type(entry.get(k, False)) is not bool for k in ("enabled", "disabled"))):
                raise AccessError("请检查 MCP 服务名、启用状态和配置格式")
            alias = _key(server)
            if alias in aliases:
                raise AccessError("MCP 服务名重复，请修改容易混淆的名称")
            aliases.add(alias)
            if group and server in _GROUP - _GUEST and alias in env:
                credentials.add(alias)
            if group and entry == SOURCE:
                if server not in exports:
                    result.append(dict(name=server, host="", fingerprint=_digest([name, identity, server]),
                                       eligible=False, approved=False, imported=True,
                                       reason="主智能体服务已停用或配置已变化，请检查后重新放行。"))
                else:
                    row, resolved = exports[server]
                    row["approved"] = granted.get(server) == row["fingerprint"]
                    result.append(row)
                    if row["approved"] and _resolved is not None:
                        _resolved[server] = resolved
                continue
            reason = ""
            try:
                endpoint, credential, ca, ca_hash = _endpoint(home, server, entry, env, group=group)
                if credential is not None:
                    credentials.add(alias)
            except AccessError as exc:
                endpoint = credential = ca = ca_hash = None
                reason = str(exc)
            disabled = not entry.get("enabled", True) or entry.get("disabled", False)
            if disabled and not group:
                continue
            # Keep existing friend approvals tied to the .env file generation.
            if group and credential:
                credential = self._credential_version(name, server, env[alias])
            fingerprint = [self.scope, name, directory.st_dev, directory.st_ino, server,
                           entry if endpoint else None, credential]
            if group:
                fingerprint.append("wechat-group-resources-v1")
            if ca:
                fingerprint.extend([ca, ca_hash])
            digest = _digest(fingerprint)
            eligible = bool(endpoint) and not disabled
            approved = eligible and granted.get(server) == digest
            row = dict(name=server, host=endpoint.netloc if endpoint else "", fingerprint=digest,
                       eligible=eligible, approved=approved)
            if disabled:
                row["reason"] = "此群资源服务已停用"
            elif reason:
                row["reason"] = reason
            elif credential and endpoint.scheme == "http":
                row["insecure_lan"] = True
            if group and endpoint:
                row.update(protocol=entry.get("protocol", "auto"), has_ca=bool(ca),
                           download_origins=list(entry.get("download_origins", ())))
            result.append(row)
            if group and approved and _resolved is not None:
                # Only the constrained HTTP client consumes these entries.
                # Never register them with the host's generic MCP registry.
                resolved = dict(deepcopy(entry), _server=server)
                if credential:
                    resolved["headers"] = {"Authorization": "Bearer " + env[alias]}
                if ca_hash:
                    resolved["_ca_sha256"] = ca_hash
                _resolved[server] = resolved
        return sorted(result, key=lambda row: row["name"]), credentials

    def group_entries(self, home, name, identity, cfg, rows):
        """Require both the reviewed generation and its still-current approval."""
        from ..compat.native import load_env_file

        if not any(row["approved"] for row in rows):
            return {}
        selected = {}
        fresh, _ = self.inspect(home, name, identity, cfg, load_env_file(home / ".env"),
                                group=True, _resolved=selected)
        return {row["name"]: selected[row["name"]] for row in fresh if row["approved"] and row in rows}


def check_registry(scope, name, entry, tools):
    """Reject aliases and adopted/stale connections, including same-named MCPs."""
    from ..compat.native import _mcp_registry_scope, _resolve_server_key, get_runtime_store, registry

    if _mcp_registry_scope() != scope or any(
            registry.get_toolset_for_tool(tool) != "mcp-" + name for tool in tools):
        raise AccessError("MCP 工具来自其他智能体或插件")
    store = get_runtime_store()
    key = (scope, name)
    with store.lock:
        if _resolve_server_key(name, scope, current=False) != key:
            raise AccessError("好友智能体不能共用其他智能体的 MCP 连接")
        server = store.servers.get(key)
        lazy = store.lazy_configs.get(key)
    if server is not None or lazy is not None:
        from ..compat.native import _adopter_identity_digest, _interpolate_env_vars
        resolved = _interpolate_env_vars(entry)
        current = server._config if server is not None else lazy
        if (current.get("tools") != resolved.get("tools")
                or current.get("url") != resolved["url"]
                or current.get("protocol", "auto") != resolved.get("protocol", "auto")
                or current.get("ssl_verify", True) != resolved.get("ssl_verify", True)
                or current.get("strict_redirect_headers", True) != resolved.get("strict_redirect_headers", True)
                or current.get("headers", {}) != resolved.get("headers", {})):
            raise AccessError("MCP 连接配置已更改，请重新加载")
        if server is not None:
            digest = _adopter_identity_digest(name, resolved)
            if not digest or getattr(server, "_resolved_identity", None) != digest:
                raise AccessError("MCP 连接身份已更改，请重新加载")
    elif tools:
        raise AccessError("MCP 工具与当前智能体的连接不匹配")
