"""One private, durable pointer for the WebUI-managed phone binding."""
from contextlib import contextmanager, suppress
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile

from ..core import pairing_client as client
from . import pairing_config as config
from .phone import _valid_binding
from ..core.private_file import prepare_private_file


_FOLDER = re.compile(r"pair-[0-9a-f]{32}")
_GENERATION = re.compile(r"[0-9a-f]{32}")
_REQUIRED = ("binding.json", "ca.pem", "client.pem", "client.key")
_FILES = (*_REQUIRED, "delivery.key")
_MANAGED = "managed.json"
_OLD_KEYS = {"folder", "endpoint", "enabled", "cursor", "generation"}
_KEYS = _OLD_KEYS | {"state_folder"}
_EXPIRED = {"forbidden", "expired_cert"}


class Problem(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(condition, code="unsafe_storage"):
    if not condition:
        raise Problem(code)


def _directory(path, *, create=False):
    if create:
        with suppress(FileExistsError):
            path.mkdir(mode=0o700)
    info = path.lstat()
    _require(stat.S_ISDIR(info.st_mode) and not info.st_mode & 0o077 and
             info.st_uid == os.geteuid() and path.resolve(strict=True) == path)
    return path


def owner_home():
    try:
        from ..compat.native import get_default_hermes_root, get_hermes_home, get_process_hermes_home
        home = get_hermes_home()
        _require(isinstance(home, Path) and home == get_default_hermes_root() == get_process_hermes_home() and
                 os.environ.get("WN_OWNER_HOME") == str(home), "forbidden")
    except Problem:
        raise
    except Exception:
        raise Problem("unsafe_storage") from None
    return home


def _root(home, *, create=False):
    # The mounted profile may permit group traversal; its contents remain private.
    info = home.lstat()
    _require(stat.S_ISDIR(info.st_mode) and not info.st_mode & 0o022 and
             info.st_uid == os.geteuid() and home.resolve(strict=True) == home)
    return _directory(home / "wechat-native-private", create=create)


def _open(path, *, lock=False):
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT | os.O_RDWR if lock else os.O_RDONLY)
    fd = os.open(path, flags, 0o600)
    try:
        if lock:
            prepare_private_file(fd)
            return fd
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and
                 info.st_uid == os.geteuid() and info.st_nlink == 1)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read(path, limit=8192):
    with os.fdopen(_open(path), "rb") as stream:
        raw = stream.read(limit + 1)
        _require(0 < len(raw) <= limit)
        return raw


def _dict(pairs):
    mapping = dict(pairs)
    _require(len(mapping) == len(pairs))
    return mapping


def _read_json(path):
    return json.loads(_read(path), object_pairs_hook=_dict)


def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, value):
    fd, name = tempfile.mkstemp(prefix=".save-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            prepare_private_file(stream.fileno())
            json.dump(value, stream, ensure_ascii=True, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync(path.parent)
    finally:
        with suppress(FileNotFoundError):
            Path(name).unlink()


@contextmanager
def _locked():
    try:
        home = owner_home()
        root = _root(home, create=True)
        fd = _open(root / "manager.lock", lock=True)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Problem("busy") from None
            yield home, root
        finally:
            os.close(fd)
    except (OSError, ValueError, RecursionError):
        raise Problem("unsafe_storage") from None


def _record(root, data):
    _require(isinstance(data, dict) and (data.keys() == _KEYS or data.keys() == _OLD_KEYS))
    folder, generation = data["folder"], data["generation"]
    state_folder = data.get("state_folder", folder)
    _require(isinstance(folder, str) and _FOLDER.fullmatch(folder) and
             isinstance(state_folder, str) and _FOLDER.fullmatch(state_folder) and
             isinstance(generation, str) and _GENERATION.fullmatch(generation) and
             type(data["enabled"]) is bool and type(data["cursor"]) is int and
             0 <= data["cursor"] < (1 << 63) and isinstance(data["endpoint"], str))
    try:
        host, port = client._endpoint(data["endpoint"])
        _require(data["endpoint"] == f"https://{host}:{port}")
    except client.PairingError:
        raise Problem("unsafe_storage") from None
    device = _directory(_directory(root / folder) / "device")
    state = _directory(_directory(root / state_folder) / "state")
    # Read only the opaque account-binding document. Never deserialize keys into status.
    for name in _REQUIRED[1:]:
        fd = _open(device / name)
        try:
            _require(0 < os.fstat(fd).st_size <= 65536)
        finally:
            os.close(fd)
    binding = _read_json(device / "binding.json")
    _require(_valid_binding(binding))
    return {**data, "state_folder": state_folder, "device": device, "state": state, "binding": binding}


def _current(root):
    path = root / _MANAGED
    try:
        data = _read_json(path)
    except FileNotFoundError:
        return None
    return _record(root, data)


def current():
    """Return a checked snapshot or None without creating or repairing anything."""
    # Keep legacy and unconfigured installs inert. A missing managed pointer
    # must not trigger any profile initialization during plugin discovery.
    home = os.environ.get('WN_OWNER_HOME')
    if not home:
        return None
    try:
        (Path(home) / 'wechat-native-private' / _MANAGED).lstat()
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        raise Problem("unsafe_storage") from None
    try:
        return _current(_root(owner_home()))
    except Problem:
        raise
    except Exception:
        raise Problem("unsafe_storage") from None


def _marker(rec):
    return rec["state"] / ("online-" + rec["generation"])


def _process_start(pid):
    if type(pid) is not int or not 1 < pid <= 1 << 30:
        return ""
    try:
        # Use the kernel start tick, not merely a PID that can be reused.
        proc = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        return proc.rsplit(")", 1)[1].split()[19]
    except (OSError, ValueError, IndexError):
        return ""


def online(rec):
    """A running Gateway confirms its exact generation. Never acquire the writer lock here."""
    try:
        live = current()
        if not rec or not live or not live["enabled"] or live["generation"] != rec["generation"]:
            return
        pid = os.getpid()
        started = _process_start(pid)
        if started:
            _write(_marker(live), {"pid": pid, "started": started})
    except (Problem, OSError, ValueError, KeyError, RecursionError):
        # A marker is only evidence of activation, not business authorization.
        return


def offline(rec):
    with suppress(Problem, OSError, ValueError, KeyError, TypeError):
        if _read_json(_marker(rec))["pid"] == os.getpid():
            _marker(rec).unlink()


def _live(rec):
    try:
        seen = _read_json(_marker(rec))
        start = _process_start(seen["pid"])
        return bool(start and start == seen["started"])
    except (Problem, OSError, ValueError, TypeError, KeyError, RecursionError):
        return False


def _manual():
    device = os.getenv("WN_DEVICE")
    if not device:
        return None
    path = Path(device)
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    _directory(path)
    if not any(os.path.lexists(path / name) for name in _REQUIRED):
        return None
    # The old Compose layout is not edited or overwritten through the new API.
    try:
        binding = _read_json(path / "binding.json")
    except (OSError, ValueError, RecursionError):
        raise Problem("legacy_pairing") from None
    _require(_valid_binding(binding), "legacy_pairing")
    from .activation import enabled
    endpoint = os.getenv("WN_ENDPOINT", "")
    if not re.fullmatch(r"https://[A-Za-z0-9:.\[\]-]{1,256}(?:/v1/?)?/?", endpoint):
        endpoint = ""
    return _summary(None, manual=binding, endpoint=endpoint, manual_enabled=enabled())


def _summary(rec, *, manual=None, endpoint="", manual_enabled=False, pending=False):
    binding = rec["binding"] if rec else manual
    enabled = rec["enabled"] if rec else manual_enabled
    return {"paired": binding is not None, "managed": rec is not None, "enabled": enabled,
            "endpoint": rec["endpoint"] if rec else endpoint,
            "account_id": binding["account_id"] if binding else "",
            "restart_required": bool(pending or (rec and enabled and not _live(rec)))}


def status():
    try:
        rec = current()
        return _summary(rec) if rec else _manual() or _summary(None)
    except (OSError, ValueError, RecursionError):
        raise Problem("unsafe_storage") from None


def _reload():
    try:
        return config.reload_gateway()
    except (OSError, RuntimeError, ImportError, TypeError):
        return False


def _save(root, rec, *, enabled, cursor=None):
    data = {k: rec[k] for k in _KEYS}
    data.update(enabled=enabled, generation=secrets.token_hex(16))
    if cursor is not None:
        data["cursor"] = max(data["cursor"], cursor)
    _write(root / _MANAGED, data)
    # Removing an obsolete marker does not alter the ledger or current proof.
    with suppress(OSError):
        _marker(rec).unlink()
    return {**rec, **data}


def _phone(operation, rec, *, tolerate_expired=False):
    try:
        return operation(rec["endpoint"], rec["device"])
    except client.PairingError as exc:
        if not (tolerate_expired and exc.code in _EXPIRED):
            raise


def _clear_device(device):
    for name in _FILES:
        with suppress(FileNotFoundError):
            (device / name).unlink()
    _sync(device)


def _retire(old, new, same_phone):
    # Enrollment has already invalidated a prior active lease on the same
    # phone. A paused lease for the same binding may survive; only use the
    # newly proven address to release it. A different phone is best effort.
    if not same_phone or (not old["enabled"] and old["binding"] == new["binding"]):
        prior = {**old, "endpoint": new["endpoint"]} if same_phone else old
        with suppress(client.PairingError, OSError):
            _phone(client.revoke, prior, tolerate_expired=True)
    with suppress(OSError):
        _clear_device(old["device"])


def connect(address, token):
    _require(os.getenv('WN_ENABLED', '1') == '1', 'disabled')
    with _locked() as (home, root):
        old = _current(root)
        _require(old is not None or _manual() is None, "legacy_pairing")
        # Reject malformed input before creating a staging directory or changing a live pair.
        client._parameters(address, token)
        old_ca = _read(old["device"] / "ca.pem", 65536) if old else None
        folder = "pair-" + secrets.token_hex(16)
        bundle = _directory(root / folder, create=True)
        device, state = (_directory(bundle / part, create=True) for part in ("device", "state"))
        try:
            _sync(bundle)
            _sync(root)
            endpoint, binding, cursor = client.enroll(address, token, device)
        except BaseException:
            with suppress(OSError):
                _clear_device(device)
                state.rmdir()
                device.rmdir()
                bundle.rmdir()
            raise
        same_phone = old_ca is not None and _read(device / "ca.pem", 65536) == old_ca
        reuse = same_phone and old["binding"] == binding
        state_folder = old["state_folder"] if reuse else folder
        if reuse:
            # A live link is being repaired; preserve unread events. A link
            # that was already paused may have handed off events to a peer.
            cursor = old["cursor"] if old["enabled"] else max(old["cursor"], cursor)
        rec = _record(root, {"folder": folder, "state_folder": state_folder, "endpoint": endpoint,
                             "enabled": False, "cursor": cursor, "generation": secrets.token_hex(16)})
        _require(rec["binding"] == binding, "invalid_response")
        # Enrollment may have replaced the old credentials remotely. Publish
        # the new ones with business access off before any config/reload I/O.
        # A failure after this point must never erase these credentials.
        rec = _save(root, rec, enabled=False)
        if reuse:
            with suppress(OSError):
                state.rmdir()
        try:
            if old:
                with suppress(OSError):
                    _marker(old).unlink()
                _retire(old, rec, same_phone)
                config.apply(home, False)
                _reload()
            config.apply(home, True)
        except config.PairingConfigError:
            with suppress(client.PairingError, OSError):
                _phone(client.pause, rec)
            raise
        rec = _save(root, rec, enabled=True)
        return _summary(rec, pending=not _reload())


def switch(enabled):
    _require(type(enabled) is bool, "invalid_request")
    _require(not enabled or os.getenv('WN_ENABLED', '1') == '1', 'disabled')
    with _locked() as (home, root):
        rec = _current(root)
        if rec is None:
            raise Problem("legacy_pairing" if _manual() else "not_paired")
        if rec["enabled"] is enabled:
            config.apply(home, enabled)
            return _summary(rec, pending=not _reload())
        if not enabled:
            _phone(client.pause, rec, tolerate_expired=True)
            rec = _save(root, rec, enabled=False)
            config.apply(home, False)
            return _summary(rec, pending=not _reload())
        _phone(client.renew, rec)
        try:
            cursor = _phone(client.resume, rec)
        except client.PairingError as exc:
            if exc.code != "not_paused":
                raise
            # The verified phone sends this only for the certificate that is
            # already active, e.g. after an interruption immediately following
            # enrollment. Its original cursor is committed with the bundle.
            cursor = rec["cursor"]
        try:
            config.apply(home, True)
        except config.PairingConfigError:
            with suppress(client.PairingError, OSError):
                _phone(client.pause, rec)
            raise
        rec = _save(root, rec, enabled=True, cursor=cursor)
        return _summary(rec, pending=not _reload())


def disconnect():
    with _locked() as (home, root):
        rec = _current(root)
        if rec is None:
            _require(_manual() is None, "legacy_pairing")
            return _summary(None)
        _phone(client.revoke, rec, tolerate_expired=True)
        rec = _save(root, rec, enabled=False)
        config.apply(home, False)
        reloaded = _reload()
        (root / _MANAGED).unlink()
        _sync(root)
        _clear_device(rec["device"])
        return _summary(None, pending=not reloaded)
