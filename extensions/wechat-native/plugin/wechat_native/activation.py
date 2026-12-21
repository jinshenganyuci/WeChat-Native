"""Opt-in gate. Discovery never opens a socket, creates data or changes a profile."""
import json
import os
from pathlib import Path
import stat
from . import pairing_manager as manager


def enabled():
    try:
        rec = manager.current()
        if rec is not None:
            if not rec['enabled'] or os.environ.get('WN_ENABLED', '1') != '1':
                return False
        elif os.getenv('WN_ENABLED') != '1':
            return False
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, manager.Problem, manager.client.PairingError):
        return False
    # Hermes normally gates user plugins on plugins.enabled. Check the native
    # platform switch too, before importing the adapter or reading credentials.
    from hermes_cli.config import read_user_config_raw
    from hermes_constants import get_process_hermes_home
    try:
        cfg = read_user_config_raw(get_process_hermes_home() / "config.yaml")
        plugins = cfg.get("plugins", {})
        return (isinstance(plugins.get("enabled"), list)
                and isinstance(plugins.get("disabled", []), list)
                and "wechat_native" in plugins["enabled"]
                and "wechat_native" not in plugins.get("disabled", [])
                and cfg.get("platforms", {}).get("wechat_native", {}).get("enabled") is True)
    except (AttributeError, OSError, ValueError, TypeError):
        return False


def pairing():
    """Validate the mounted credentials and root profile locally, including TLS parsing."""
    from hermes_constants import get_default_hermes_root, get_hermes_home, get_process_hermes_home
    from .phone import Phone

    home = get_hermes_home()
    if (home != get_process_hermes_home() or home != get_default_hermes_root()
            or str(home) != os.environ.get("WN_OWNER_HOME")):
        raise ValueError("invalid owner profile")
    rec = manager.current()
    if rec is not None and not rec['enabled']:
        raise ValueError("disabled")
    device = rec['device'] if rec else Path(os.environ['WN_DEVICE'])
    state = rec['state'] if rec else Path(os.environ['WN_STATE'])
    if device == state or device in state.parents or state in device.parents:
        raise ValueError("separate device and state directories required")
    for path in (device, state):
        info = path.stat()
        if (path.resolve(strict=True) != path or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise ValueError("unsafe pairing directory")
    for name in ("binding.json", "ca.pem", "client.pem", "client.key"):
        info = (device / name).lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 65536
                or info.st_uid != os.geteuid() or info.st_mode & (0o077 if name == "client.key" else 0o022)):
            raise ValueError("unsafe pairing file")
    binding = json.loads((device / "binding.json").read_text(encoding="utf-8"))
    phone = Phone(rec['endpoint'] if rec else os.environ['WN_ENDPOINT'], device, binding)
    phone.enrollment = rec
    return home, state, phone


def configured(*_):
    if not enabled():
        return False
    from .phone import PhoneError
    try:
        pairing()
    except (KeyError, OSError, ValueError, RuntimeError, TypeError, PhoneError, manager.Problem, manager.client.PairingError):
        return False
    return True
