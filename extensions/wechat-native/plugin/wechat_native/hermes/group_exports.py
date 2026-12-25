"""Read-only, server-side references to public resource transports in default.

No host MCP client is adopted. A name is only a lookup key: grants pin the
complete allowed operation set, transport, credential generation and CA.
"""
import ast
import hashlib
import ipaddress
from pathlib import Path
import re
import ssl
from urllib.parse import urlsplit

from ..compat import native
from ..core.access import AccessError
from .friend_mcp import (_GROUP, _NAME, _TOKEN, _safe_name, _endpoint,
                         _key, _url, _read_file, _bearer, _digest)

SOURCE = {"source": "default"}
PUBLIC = {"search_resources": "query", "list_resources": "", "get_resource": "id"}
_BLOCK = {"privatememory", "companymemory", "yundiannas", "playwrightvps", "tgdelivery",
          "alist", "alistadmin", "wechatnative", "terminal", "browser", "shell"}


def _private(name):
    lower = name.replace("-", "").replace("_", "").lower()
    return lower.startswith(tuple(_BLOCK)) or lower.endswith(("memory", "admin"))


def _active(entry):
    return isinstance(entry, dict) and entry.get("enabled", True) is True and entry.get("disabled", False) is False


def _bridge_guest(root, entry):
    """Read the installed bridge as data. Never run it or open its credential file."""
    path = root / "scripts" / "alist_mcp.py"
    args = entry.get("args")
    if (entry.get("transport", "stdio") != "stdio" or entry.get("url")
            or Path(entry.get("command", "")).name not in ("python", "python3")
            or not isinstance(args, list) or not args or args[-1] != str(path)
            or any(not re.fullmatch(r"-[IBuEsS]+", flag) for flag in args[:-1])):
        raise ValueError
    raw, _ = _read_file(path.parent, path.name, secret=False)
    if len(raw) > 64 * 1024:
        raise ValueError
    tree = ast.parse(raw.decode("utf-8-sig"))
    # A single literal HOST and a direct guest-port connection are required.
    # Do not infer a host from unrelated strings, imports or other MCPs.
    hosts = [s.value.value for s in tree.body if isinstance(s, ast.Assign) and len(s.targets) == 1
             and isinstance(s.targets[0], ast.Name) and s.targets[0].id == "HOST"
             and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str)]
    if (len(hosts) != 1 or sum(isinstance(n, ast.Name) and n.id == "HOST" and
                               isinstance(n.ctx, ast.Store) for n in ast.walk(tree)) != 1
            or not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                       and n.func.attr == "HTTPConnection" and len(n.args) >= 2
                       and isinstance(n.args[0], ast.Name) and n.args[0].id == "HOST"
                       and isinstance(n.args[1], ast.Constant) and n.args[1].value == 5279
                       for n in ast.walk(tree))):
        raise ValueError
    address = ipaddress.ip_address(hosts[0])
    host = f"[{address}]" if address.version == 6 else str(address)
    return {"url": "http://" + host + ":5279"}  # rechecked by _url(lan_only=True)


def _guest(root, servers, env):
    # Never forward any field of an administrative bridge, even its protocol.
    for key in ("alist_guest", "alist", "alist_bridge", "alist_mcp"):
        item = servers.get(key)
        if not _active(item):
            continue
        candidates = [item.get("url")]
        local = item.get("env")
        for field in ("ALIST_URL", "ALIST_BASE_URL", "ALIST_SERVER_URL"):
            if isinstance(local, dict):
                candidates.append(local.get(field))
            candidates.append(env.get(field))
        for raw in candidates:
            try:
                if isinstance(raw, str) and raw in {"$" + "{" + field + "}" for field in
                                                   ("ALIST_URL", "ALIST_BASE_URL", "ALIST_SERVER_URL")}:
                    raw = env.get(raw[2:-1])
                parsed = _url(raw, lan_only=True)
                if key == "alist_guest" and parsed.port != 5279:
                    continue
                if parsed.port not in (5248, 5279):
                    continue
                host = parsed.hostname
                if ":" in host:
                    host = "[" + host + "]"
                return {"url": "http://" + host + ":5279"}
            except AccessError:
                continue
    bridge = servers.get("alist")
    if _active(bridge):
        return _bridge_guest(root, bridge)
    raise ValueError


def ca_context(path, expected=None):
    path = Path(path)
    if path.suffix.lower() not in (".crt", ".pem"):
        raise ValueError
    raw, _ = _read_file(path.parent, path.name, secret=False)
    digest = hashlib.sha256(raw).hexdigest()
    if b"PRIVATE KEY" in raw or expected is not None and digest != expected:
        raise ValueError
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=raw.decode("ascii"))
    return context, digest


def _token(root, server, headers, env):
    if not isinstance(headers, dict):
        raise ValueError
    fields = {k.lower(): v for k, v in headers.items()}
    if len(fields) != len(headers):
        raise ValueError
    text = fields.pop("authorization", "")
    if fields and (server != "tg_channels" or fields != {"cache-control": "no-store"}):
        raise ValueError
    if not isinstance(text, str) or not text.startswith("Bearer "):
        raise ValueError
    value = text[7:]
    if value.startswith("$" + "{") and value.endswith("}"):
        key = value[2:-1]
        allowed = {_key(server)}
        if server in ("shiyun_quark", "shiyun_uc"):
            allowed.add(server.upper() + "_HERMES_TOKEN")
        for stem in {server.upper(), server.removeprefix("shiyun_").upper()}:
            allowed.update({stem + "_TOKEN", stem + "_MCP_TOKEN", "MCP_" + stem + "_TOKEN",
                            stem + "_API_KEY", stem + "_BEARER_TOKEN"})
        if key not in allowed:
            raise ValueError
        _bearer(root, key, env)
        value = env[key]
        if any(k != key and v == value for k, v in env.items()):
            raise ValueError
    elif value in env.values():
        raise ValueError
    if len(value) > 4096 or not re.fullmatch(_TOKEN, value):
        raise ValueError
    return value, bool(fields)


def _shares_bearer(headers, token, env):
    if not isinstance(headers, dict):
        return False
    for key, value in headers.items():
        if not isinstance(key, str) or key.lower() != "authorization" or not isinstance(value, str):
            continue
        parts = value.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            continue
        other = parts[1]
        if other.startswith("$" + "{") and other.endswith("}"):
            other = env.get(other[2:-1])
        if other == token:
            return True
    return False


def _project(root, approvals, profile, identity, servers, env, server):
    if not _NAME.fullmatch(server) or server == "alist":
        raise ValueError
    entry = _guest(root, servers, env) if server == "alist_guest" else servers.get(server)
    if (not _active(entry) or any(entry.get(k) for k in ("command", "args", "env", "auth", "oauth",
                                                            "auth_provider", "auth_token", "transport_command"))
            or entry.get("transport", "http") not in ("http", "streamable_http", "streamable-http")):
        raise ValueError
    generic = server not in _GROUP
    if generic and (_private(server) or not _safe_name(server)):
        raise ValueError
    endpoint = _url(entry.get("url"), lan_only=True)
    token, no_store = None, False
    if entry.get("headers"):
        token, no_store = _token(root, server, entry["headers"], env)
    if server != "alist_guest":
        for other, cfg in servers.items():
            if other == server or not isinstance(other, str) or not isinstance(cfg, dict):
                continue
            if token and _shares_bearer(cfg.get("headers"), token, env):
                raise ValueError
            if not _private(other):
                continue
            try:
                target = urlsplit(str(cfg.get("url", "")))
                same = (target.hostname, target.port) == (endpoint.hostname, endpoint.port)
            except ValueError:
                same = False
            if same:
                raise ValueError
    data = {key: entry[key] for key in ("url", "protocol", "tools", "timeout", "connect_timeout",
                                         "strict_redirect_headers", "download_origins") if key in entry}
    if token:
        data["headers"] = {"Authorization": "Bearer $" + "{" + _key(server) + "}"}
    ca = entry.get("ssl_verify", True)
    ca_hash = None
    if ca is not True:
        if endpoint.scheme != "https" or not isinstance(ca, str):
            raise ValueError
        _, ca_hash = ca_context(ca)
    _endpoint(root, server, data, {_key(server): token}, group=True, preview=True, exported=generic)
    if no_store:
        data["_no_store"] = True
    if generic:
        # A new resource service must opt in to a finite, audited read API.
        # Never let a remote tools/list description grant arbitrary tools.
        tools = data.get("tools", {})
        operations = sorted(set(tools.get("include", ())) - set(tools.get("exclude", ())))
        if not operations or not set(operations) <= PUBLIC.keys():
            raise ValueError
        data["_public_tools"] = operations
    else:
        operations = []
    if ca_hash:
        data.update(ssl_verify=ca, _ca_sha256=ca_hash, _owner_ca=True)
    directory = (root / "profiles" / profile).stat()
    digest = _digest(["wechat-default-resource-v1", approvals.scope, profile, identity, directory.st_dev,
                      directory.st_ino, server, data,
                      approvals._credential_version(profile, server, token) if token else None])
    if token:
        data["headers"] = {"Authorization": "Bearer " + token}
    data["_server"] = server
    row = dict(name=server, host=endpoint.netloc, fingerprint=digest, eligible=True, approved=False,
               imported=True, protocol=data.get("protocol", "auto"), has_ca=bool(ca_hash), operations=operations,
               insecure_lan=bool(token and endpoint.scheme == "http"),
               download_origins=data.get("download_origins", []))
    return row, data


def catalog(root, approvals, profile, identity, *, only=None):
    try:
        main = native.read_user_config_raw(root / "config.yaml")
        servers = main.get("mcp_servers", {})
        if not isinstance(servers, dict):
            return {}
        env = native.load_env_file(root / ".env")
    except Exception:
        return {}
    result = {}
    for server in only if only is not None else set(servers) | {"alist_guest"}:
        try:
            result[server] = _project(root, approvals, profile, identity, servers, env, server)
        except Exception:
            # An unresolvable endpoint neither disables chat nor leaks raw values.
            continue
    return result


def available(profiles, profile):
    identity = profiles.identity(profile, create=False)
    choices = catalog(profiles.root, profiles.approvals, profile, identity)
    return [choices[key][0] for key in sorted(choices)]


def describe(entries):
    return "\n".join(name + " — " + "，".join(tool + "(" + PUBLIC[tool] + ")" for tool in entry["_public_tools"])
                     for name, entry in entries.items() if entry.get("_public_tools"))


def public_query(entry, tool, args, allowed):
    from .group_transport import call, ResourceError
    if tool not in entry["_public_tools"] or not isinstance(args, dict):
        raise ResourceError("该服务只开放已批准的资源查询。")
    field = PUBLIC[tool]
    if (set(args) != ({field} if field else set()) or field and
            (not isinstance(args[field], str) or not 0 < len(args[field]) <= 256 or
             field == "id" and not re.fullmatch(r"[a-zA-Z0-9_-]+", args[field]))):
        raise ResourceError("请核对查询参数。")
    payload = call(entry, tool, args, allowed=allowed)
    items = payload.get("items", [payload]) if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ResourceError("服务未返回公开的资源列表。")
    return {"items": [{k: item[k][:1024] for k in ("id", "name", "title", "description")
                       if isinstance(item.get(k), str)} for item in items[:50] if isinstance(item, dict)]}
