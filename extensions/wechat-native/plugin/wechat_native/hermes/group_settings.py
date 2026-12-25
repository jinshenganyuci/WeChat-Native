"""Edit one bound group's resource endpoint. Saving never grants access."""
from contextlib import contextmanager, suppress
import hashlib
import os
import re
import stat

from ..compat import native
from ..core.access import AccessError
from .group_exports import SOURCE, available
from .friend_mcp import _GROUP, _GUEST, _key, validate_group_candidate

_CA_LIMIT = 64 * 1024
_CA_BLOCK = re.compile(rb"-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----")


def _ca_data(pem):
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding

    try:
        if len(pem) > _CA_LIMIT:
            raise ValueError
        remaining = pem.encode("ascii").strip(b" \r\n\t")
        certs = []
        while remaining:
            block = _CA_BLOCK.match(remaining)
            if not block:
                raise ValueError
            cert = x509.load_pem_x509_certificate(block[0])
            if not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
                raise ValueError
            with suppress(x509.ExtensionNotFound):
                if not cert.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign:
                    raise ValueError
            certs.append(cert.public_bytes(Encoding.PEM))
            remaining = remaining[block.end():].lstrip(b" \r\n\t")
        raw = b"".join(certs)
        if not 0 < len(raw) <= _CA_LIMIT:
            raise ValueError
        return raw
    except (ValueError, x509.ExtensionNotFound, x509.DuplicateExtension):
        raise AccessError("请上传不超过 64 KiB 且只包含公开 CA 证书的 PEM 文件") from None


@contextmanager
def _ca_folder(home, *, create=False):
    folder = home / "mcp-ca"
    if create:
        folder.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (info.st_uid != os.geteuid() or info.st_mode & 0o022
                or folder.resolve(strict=True) != folder):
            raise AccessError("群档案的 CA 目录权限不安全")
        yield folder, fd
    finally:
        os.close(fd)


def _read_ca_file(directory, name, limit):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or info.st_mode & 0o022 or not 0 < info.st_size <= limit):
            raise AccessError("群档案的 CA 文件权限不安全")
        raw = file.read(limit + 1)
        if len(raw) != info.st_size or info.st_ctime_ns != os.fstat(file.fileno()).st_ctime_ns:
            raise AccessError("群档案的 CA 文件已变化")
        return raw, info


def _only_create(directory, name, data):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            return os.fstat(file.fileno())
    except BaseException:
        with suppress(OSError):
            os.unlink(name, dir_fd=directory)
        raise


def _owned(info):
    return f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}\n".encode()


def _install_ca(home, server, raw):
    name = f"wn-group-{server}-{hashlib.sha256(raw).hexdigest()}.pem"
    with _ca_folder(home, create=True) as (folder, directory):
        try:
            info = _only_create(directory, name, raw)
        except FileExistsError:
            if _read_ca_file(directory, name, _CA_LIMIT)[0] != raw:
                raise AccessError("同名群 CA 文件内容已变化")
            return str(folder / name), False
        try:
            # Do not claim a pre-existing certificate just because its name
            # or content is identical. Only this exclusive writer can mark it.
            marker = "." + name + ".owned"
            _only_create(directory, marker, _owned(info))
            try:
                os.fsync(directory)
            except OSError:
                os.unlink(marker, dir_fd=directory)
                raise
        except BaseException:
            with suppress(OSError):
                os.unlink(name, dir_fd=directory)
            raise
        return str(folder / name), True


def _release_ca(home, server, path):
    if not isinstance(path, str) or not path.startswith(str(home / "mcp-ca") + "/"):
        return
    name = path.rsplit("/", 1)[-1]
    expected = re.fullmatch(r"wn-group-" + re.escape(server) + r"-([0-9a-f]{64})\.pem", name)
    if not expected or path != str(home / "mcp-ca" / name):
        return
    try:
        cfg = native.read_user_config_raw(home / "config.yaml")
        if any(entry.get("ssl_verify") == path for entry in cfg.get("wechat_group_mcp", {}).values()):
            return
        with _ca_folder(home) as (_, directory):
            marker = "." + name + ".owned"
            mark, owner = _read_ca_file(directory, marker, 128)
            raw, info = _read_ca_file(directory, name, _CA_LIMIT)
            if (owner.st_mode & 0o077 or mark != _owned(info)
                    or hashlib.sha256(raw).hexdigest() != expected[1]):
                return
            os.unlink(name, dir_fd=directory)
            os.unlink(marker, dir_fd=directory)
            os.fsync(directory)
    except Exception:
        # A leftover public CA is harmless. Never delete when ownership,
        # file integrity or remaining config references cannot be checked.
        pass


def _safe_files(home):
    # The native editor takes advisory locks beside these files and follows
    # links for some types of shared profiles. Groups may not share either.
    folder = home.lstat()
    if (home.resolve(strict=True) != home or not stat.S_ISDIR(folder.st_mode)
            or folder.st_uid != os.geteuid() or folder.st_mode & 0o022):
        raise AccessError("群智能体目录不安全")
    for name in ("config.yaml", ".env", "config.yaml.lock", ".env.lock"):
        try:
            info = (home / name).lstat()
        except FileNotFoundError:
            if name == "config.yaml":
                raise AccessError("群智能体配置不存在") from None
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or info.st_mode & (0o077 if name == ".env" else 0o022)):
            raise AccessError("请检查群档案配置和凭据的文件权限及链接")


def _environment(path, key, token):
    """Drop only complete assignments, preserving comments and multiline values."""
    native.require_env_writable(key, "set" if token else "remove")
    before = path.read_bytes().decode("utf-8") if path.exists() else ""
    body = before.removeprefix("\ufeff")
    entries = native.parse_dotenv_bindings_text(body)
    if "\x00" in body or any(item.error for item in entries):
        raise AccessError("请检查群档案的 .env 文件格式")
    other = "".join(item.original.string for item in entries if item.key != key)
    if before.startswith("\ufeff"):
        other = "\ufeff" + other
    env = native.load_env_file(path, for_overwrite_check=True)
    env.pop(key, None)
    after = other
    if token:
        if any(("$" + "{" + key) in value for value in env.values()):
            raise AccessError("请检查群档案环境变量")
        if other and not other.endswith(("\n", "\r")):
            after += "\n"
        after += f"{key}={native._quote_env_value(token)}\n"
        env[key] = token
    return before, other, after, env


def _change(home, old, server, url, token, ca, protocol, origins):
    # Keep any narrower tool filter or timeout from an administrator's
    # existing YAML. Never accept arbitrary YAML, headers, tools or commands.
    entry = {k: old[k] for k in ("tools", "timeout", "connect_timeout") if k in old}
    entry["url"] = url
    if server not in _GUEST:
        entry["headers"] = {"Authorization": "Bearer $" + "{" + _key(server) + "}"}
    if ca:
        entry["ssl_verify"] = ca
    if protocol:
        entry["protocol"] = protocol
    if origins:
        entry["download_origins"] = origins.copy()
    validate_group_candidate(home, server, entry, token or None)
    return entry


def _publish(profiles, home, profile, identity, old, entries, server, fingerprint, token, remove):
    cfg_path, env_path = home / "config.yaml", home / ".env"
    new = dict(old, wechat_group_mcp=entries)
    credential = server not in _GUEST and old.get("wechat_group_mcp", {}).get(server) != SOURCE
    if credential:
        before, cleared, after, env = _environment(env_path, _key(server), token)
        if not remove:
            profiles.validate_group_token(server, entries[server], env)

    # Revoke before replacing any file. If interrupted, no approved endpoint
    # can end up with another endpoint's credential, even during a URL change.
    profiles.approvals.record(profile, identity, server, fingerprint, False)
    try:
        if credential and cleared != before:
            native._write_env_lines(env_path, [cleared], preserve_mode=False)
        native.atomic_config_replace(cfg_path, new)
        if credential and after != cleared:
            native._write_env_lines(env_path, [after], preserve_mode=False)
        if (native.read_user_config_raw(cfg_path) != new
                or (credential and native.load_env_file(env_path) != env)):
            raise AccessError("无法核对群资源服务配置")
        rows = profiles._review(profile, group=True)[-1]
        row = next((item for item in rows if item["name"] == server), None)
        if (remove and row is not None) or (not remove and (not row or not row["eligible"] or row["approved"])):
            raise AccessError("群资源服务校验失败，请检查地址、证书和独立凭据")
    except Exception:
        # A failed save never restores a grant. Restore only the previous
        # config and key under the same locks. No plain-text backup is kept.
        _safe_files(home)
        if credential and env_path.exists() and env_path.read_bytes() != cleared.encode():
            native._write_env_lines(env_path, [cleared], preserve_mode=False)
        if native.read_user_config_raw(cfg_path) != old:
            native.atomic_config_replace(cfg_path, old)
        if credential and before != cleared:
            native._write_env_lines(env_path, [before], preserve_mode=False)
        raise


def configure(access, room, profile, *, server, url, token, ca, protocol, download_origins,
              fingerprint, remove=False, ca_pem=""):
    """Called only by the owner-admitted route. Never return raw config or secrets."""
    if (not all(isinstance(v, str) for v in (server, url, token, ca, protocol, fingerprint, ca_pem))
            or type(remove) is not bool or (server not in _GROUP and not remove)
            or not isinstance(download_origins, list) or not all(isinstance(v, str) for v in download_origins)
            or (ca_pem and (ca or not url.startswith("https://")))
            or (remove and (not fingerprint or url or token or ca or ca_pem or protocol or download_origins))):
        raise AccessError("请核对群资源服务名称与设置")
    try:
        with access._db(write=True) as db:
            identity = access.require_room_profile(db, room, profile)
            profiles = access.profiles
            home = profiles.path(profile)
            _safe_files(home)
            with (native.CONFIG_MUTATION_LOCK, native.user_config_edit(home / "config.yaml"),
                  native._env_write_lock(home / ".env")):
                _safe_files(home)
                if access.require_room_profile(db, room, profile) != identity or profiles.path(profile) != home:
                    raise AccessError("群档案已变化，请重新检查")
                rows = profiles._review(profile, group=True)[-1]
                row = next((item for item in rows if item["name"] == server), None)
                cfg = native.read_user_config_raw(home / "config.yaml")
                entries = cfg.get("wechat_group_mcp", {}).copy()
                if ((row is None) != (server not in entries)
                        or fingerprint != (row["fingerprint"] if row else "")):
                    raise AccessError("服务配置已变化，请刷新后再操作")
                old = entries.get(server, {})
                installed = False
                try:
                    if remove:
                        if server not in _GROUP and old != SOURCE:
                            raise AccessError("请核对服务设置")
                        del entries[server]
                    else:
                        if ca_pem:
                            ca, installed = _install_ca(home, server, _ca_data(ca_pem))
                        entries[server] = _change(home, old, server, url, token, ca, protocol, download_origins)
                    _publish(profiles, home, profile, identity, cfg, entries, server, fingerprint, token, remove)
                except BaseException:
                    if installed:
                        _release_ca(home, server, ca)
                    raise
                _release_ca(home, server, old.get("ssl_verify"))
    except AccessError:
        raise
    except Exception:
        raise AccessError("无法保存群资源服务，请刷新后核对配置和审批状态") from None


def link(access, room, profile, server, fingerprint):
    """Only the owner can pin the exact snapshot displayed for this room."""
    with access._db(write=True) as db:
        identity = access.require_room_profile(db, room, profile)
        profiles = access.profiles
        home = profiles.path(profile)
        path = home / "config.yaml"
        _safe_files(home)
        with native.CONFIG_MUTATION_LOCK, native.user_config_edit(path):
            _safe_files(home)
            if access.require_room_profile(db, room, profile) != identity:
                raise AccessError("群授权已变化，请刷新后再操作")
            row = next((r for r in available(profiles, profile) if r["name"] == server), None)
            cfg = native.read_user_config_raw(path)
            entries = cfg.get("wechat_group_mcp", {}).copy()
            if not row or fingerprint != row["fingerprint"] or entries.get(server, SOURCE) != SOURCE:
                raise AccessError("服务配置已变化，请刷新后再操作")
            if server not in entries:
                entries[server] = SOURCE.copy()
                native.atomic_config_replace(path, dict(cfg, wechat_group_mcp=entries))
            try:
                view = profiles.approve_mcp(profile, server, fingerprint, True, group=True)
                if not any(i["name"] == server and i["approved"] for i in view["mcp"]):
                    raise AccessError("服务配置已变化，请刷新后再操作")
            except BaseException:
                profiles.approvals.record(profile, identity, server, fingerprint, False)
                if server not in cfg.get("wechat_group_mcp", {}):
                    native.atomic_config_replace(path, cfg)
                raise
