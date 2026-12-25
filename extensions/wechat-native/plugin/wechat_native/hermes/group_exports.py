"""Read-only, server-side references to public resource transports in default.

No host MCP client is adopted. A name is only a lookup key: grants pin the
complete allowed operation set, transport, credential generation and CA.
"""
import hashlib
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


def _guest(servers, env):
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
    if not isinstance(headers, dict) or len(headers) != 1:
        raise ValueError
    name, text = next(iter(headers.items()))
    if name.lower() != "authorization" or not text.startswith("Bearer "):
        raise ValueError
    value = text[7:]
    if value.startswith("$" + "{") and value.endswith("}"):
        key = value[2:-1]
        allowed = {_key(server)}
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
    return value


def _project(root, approvals, profile, identity, servers, env, server):
    if not _NAME.fullmatch(server) or server == "alist":
        raise ValueError
    entry = _guest(servers, env) if server == "alist_guest" else servers.get(server)
    if (not _active(entry) or any(entry.get(k) for k in ("command", "args", "env", "auth", "oauth",
                                                            "auth_provider", "auth_token", "transport_command"))
            or entry.get("transport", "http") not in ("http", "streamable_http", "streamable-http")):
        raise ValueError
    generic = server not in _GROUP
    if generic and (_private(server) or not _safe_name(server)):
        raise ValueError
    endpoint = _url(entry.get("url"), lan_only=True)
    if server != "alist_guest":
        for other, cfg in servers.items():
            if not isinstance(other, str) or not isinstance(cfg, dict) or not _private(other):
                continue
            try:
                target = urlsplit(str(cfg.get("url", "")))
                same = (target.hostname, target.port) == (endpoint.hostname, endpoint.port)
            except ValueError:
                same = False
            if (same or
                    entry.get("headers") and entry["headers"] == cfg.get("headers")):
                raise ValueError
    data = {key: entry[key] for key in ("url", "protocol", "tools", "timeout", "connect_timeout",
                                         "strict_redirect_headers", "download_origins") if key in entry}
    token = None
    if entry.get("headers"):
        token = _token(root, server, entry["headers"], env)
        data["headers"] = {"Authorization": "Bearer $" + "{" + _key(server) + "}"}
    ca = entry.get("ssl_verify", True)
    ca_hash = None
    if ca is not True:
        if endpoint.scheme != "https" or not isinstance(ca, str):
            raise ValueError
        _, ca_hash = ca_context(ca)
    _endpoint(root, server, data, {_key(server): token}, group=True, preview=True, exported=generic)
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
