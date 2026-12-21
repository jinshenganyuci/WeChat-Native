"""Administrator decisions over explicit, profile-local HTTP MCP servers.

A candidate is data only. Listing or approving one never imports a profile's
plugins, spawns a command, resolves a hostname, or opens an MCP connection.
"""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
from urllib.parse import urlsplit

from .access import AccessError, _encode, _private
from .friend_policy import ALLOWED, FORBIDDEN


_NAME = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_FIELDS = {"url", "headers", "enabled", "disabled", "tools", "timeout", "connect_timeout"}
_RESERVED = FORBIDDEN | ALLOWED.keys() | {"hermes", "all", "no_mcp", "default", "wechat_native"}


def _key(name):
    return "MCP_" + name.upper().replace("-", "_").strip("_") + "_API_KEY"


def _safe_name(name):
    # Bare MCP names are aliases in Hermes. A collision would merge the
    # server into the corresponding native toolset, even without a pin.
    from tools.toolsets import BUILTIN_TOOL_NAMES, BUILTIN_TOOLSET_NAMES, _LEGACY_TOOLSET_MAP

    lower = name.lower()
    return (lower not in _RESERVED and lower not in BUILTIN_TOOL_NAMES
            and lower not in BUILTIN_TOOLSET_NAMES and lower not in _LEGACY_TOOLSET_MAP
            and not lower.startswith(("mcp-", "hermes-"))
            and bool(name.strip("-_")))


def _endpoint(name, entry, env):
    """Only a host is safe to project. A path may itself contain a secret."""
    if set(entry) - _FIELDS or not _safe_name(name):
        return ""
    url = entry.get("url")
    if not isinstance(url, str) or any(c in url for c in "$\\?#") or re.search(r"[\s\x00-\x1f\x7f]", url):
        return ""
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.port == 0
                or not re.fullmatch(r"[a-zA-Z0-9.:\[\]-]+", parsed.netloc)):
            return ""
    except ValueError:
        return ""
    if entry.get("headers", {}) != {}:
        # Hermes' native bearer-token form only. No literal secrets or
        # substitutions from the owner's launch environment.
        ref = _key(name)
        if (entry["headers"] != {"Authorization": "Bearer $" + "{" + ref + "}"}
                or not env.get(ref) or "$" in env[ref] or parsed.scheme != "https"):
            return ""
    tools = entry.get("tools", {})
    if (not isinstance(tools, dict) or set(tools) - {"include", "exclude"}
            or any(not isinstance(names, list) or not all(isinstance(tool, str) and _NAME.fullmatch(tool)
                                                          for tool in names) for names in tools.values())):
        return ""
    for key in ("timeout", "connect_timeout"):
        if key in entry and (type(entry[key]) not in (int, float) or not entry[key] > 0):
            return ""
    return parsed.netloc


def _digest(value):
    return hashlib.sha256(_encode(value)).hexdigest()


class MCPApprovals:
    """Store grants separately from the friend-controlled config and state."""
    def __init__(self, state, binding):
        self.path = Path(state) / "friend-mcp.sqlite3"
        self.scope = _digest(binding)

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

    def inspect(self, home, name, identity, cfg, env):
        entries = cfg.get("mcp_servers", {})
        if not isinstance(entries, dict):
            raise AccessError("请核对 MCP 服务配置")
        granted = self._read(name, identity) if entries else {}
        result, credentials, aliases = [], set(), set()
        directory = home.stat()
        for server, entry in entries.items():
            if (not isinstance(server, str) or not _NAME.fullmatch(server) or not isinstance(entry, dict)
                    or any(type(entry.get(k, False)) is not bool for k in ("enabled", "disabled"))):
                raise AccessError("请检查 MCP 服务名、启用状态和配置格式")
            alias = _key(server)
            if alias in aliases:
                raise AccessError("MCP 服务名重复，请修改容易混淆的名称")
            aliases.add(alias)
            host = _endpoint(server, entry, env)
            credential_version = None
            if host and entry.get("headers"):
                credentials.add(alias)
                # The native WebUI replaces .env on rotation. Pin its file
                # generation rather than exposing a digest of a bearer secret.
                info = (home / ".env").stat()
                credential_version = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size)
            if not entry.get("enabled", True) or entry.get("disabled", False):
                continue
            digest = _digest([self.scope, name, directory.st_dev, directory.st_ino, server, entry,
                              credential_version])
            result.append(dict(name=server, host=host, fingerprint=digest, eligible=bool(host),
                               approved=bool(host) and granted.get(server) == digest))
        return sorted(result, key=lambda row: row["name"]), credentials


def check_registry(scope, name, entry, tools):
    """Reject aliases and adopted/stale connections, including same-named MCPs."""
    from tools.mcp.models import _mcp_registry_scope, _resolve_server_key, get_runtime_store
    from tools.registry import registry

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
        from tools.mcp.handlers import _adopter_identity_digest
        from tools.mcp.transport import _interpolate_env_vars
        resolved = _interpolate_env_vars(entry)
        current = server._config if server is not None else lazy
        if (current.get("tools") != resolved.get("tools")
                or current.get("url") != resolved["url"]
                or current.get("headers", {}) != resolved.get("headers", {})):
            raise AccessError("MCP 连接配置已更改，请重新加载")
        if server is not None:
            digest = _adopter_identity_digest(name, resolved)
            if not digest or getattr(server, "_resolved_identity", None) != digest:
                raise AccessError("MCP 连接身份已更改，请重新加载")
    elif tools:
        raise AccessError("MCP 工具与当前智能体的连接不匹配")
