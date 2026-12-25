"""Recover the specific default installer race in 0.15.0 managed profiles."""
import json
import os
import stat
import uuid

from ..core.access import AccessError


def _owned(path, directory=False):
    st = path.lstat()
    kind = stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode) and st.st_nlink == 1
    if not kind or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise AccessError("存量档案路径或权限异常，已停止自动修复")


def _official(path, metadata):
    entry = metadata.get(path.name, {}) if isinstance(metadata, dict) else {}
    if not isinstance(entry, dict):
        return False
    catalog = entry.get("catalog", {})
    return (isinstance(catalog, dict) and catalog.get("name") == path.name and catalog.get("tier") == "official"
            and catalog.get("repo") == "https://github.com/NousResearch/hermes-official-plugins"
            and entry.get("pinned") is True
            and catalog.get("sha") and catalog["sha"] == entry.get("revision"))


def repair(home, label, defaults):
    from ..compat.native import (profiles, installer_lock, read_user_config_raw,
                                  user_config_edit, atomic_config_replace)

    _owned(home, True)
    for path in (home / "profile.yaml", home / "config.yaml", home / "plugins"):
        if path.exists() or path.is_symlink():
            _owned(path, path.name == "plugins")
    meta = profiles.read_profile_meta(home)
    # Do not rewrite an arbitrary existing profile, even if an administrator
    # previously bound it to a friend. Only migrate our old generated layout.
    if meta.get("description") not in ("微信群专属助手", "微信好友独立助手"):
        return
    if label and not meta.get("display_name"):
        profiles.write_profile_meta(home, display_name=label)
    config = home / "config.yaml"
    cfg = read_user_config_raw(config)
    plugins = cfg.get("plugins", {})
    root = home / "plugins"
    if (isinstance(plugins, dict) and defaults <= set(plugins.get("disabled", []))
            and not plugins.get("enabled") and (not root.is_dir() or not any(
                p.is_dir() for p in root.iterdir()))):
        return
    # Never race a live download. The host uses this same OS lock for both
    # the default and left-core installers. Retry on the next reconcile.
    try:
        with installer_lock(0.1), user_config_edit(config) as raw:
            settings = raw.get("plugins", {})
            enabled = settings.get("enabled", [])
            disabled = settings.get("disabled", [])
            if (not isinstance(enabled, list) or not isinstance(disabled, list)
                    or set(enabled) - defaults or settings.get("auto_apply")
                    or raw.get("security", {}).get("allow_lazy_installs") is not False):
                return
            moves = []
            metadata = {}
            record = root / ".install-metadata.json"
            if record.exists():
                _owned(record)
                metadata = json.loads(record.read_bytes())
            for path in root.iterdir() if root.is_dir() else ():
                if path.is_symlink():
                    raise AccessError("插件目录中存在链接，未自动修复")
                if not path.is_dir():
                    continue
                _owned(path, True)
                if path.name.startswith(".install-") or (path.name in defaults and _official(path, metadata)):
                    moves.append(path)
                elif path.name in enabled:
                    raise AccessError("无法核实默认插件来源，已停止自动修复")
            revised = dict(settings, enabled=[], disabled=sorted(set(disabled) | defaults))
            if revised != settings:
                atomic_config_replace(config, dict(raw, plugins=revised))
            # Preserve bytes outside all discovery roots. No plugin is imported.
            if moves:
                target = home / ".wechat-native-disabled"
                target.mkdir(mode=0o700, exist_ok=True)
                _owned(target, True)
                for path in moves:
                    path.rename(target / (path.name + "-" + uuid.uuid4().hex))
    except TimeoutError:
        raise AccessError("后台安装尚未结束，稍后将自动重试隔离") from None
