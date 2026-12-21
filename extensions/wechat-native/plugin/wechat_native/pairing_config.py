"""Edit only this channel's activation settings through the Hermes config store."""
from pathlib import Path


_PLUGIN = "wechat_native"


class PairingConfigError(RuntimeError):
    """A safe configuration error for the pairing screen."""


def _section(config: dict, key: str) -> dict:
    value = config.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise PairingConfigError("Hermes 配置格式有误。请先检查智能体设置。")
    return value


def _names(plugins: dict, key: str) -> list:
    value = plugins.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(name, str) for name in value):
        raise PairingConfigError("Hermes 插件列表格式有误。请先检查智能体设置。")
    return value


def _changes(raw: dict, enabled: bool) -> dict:
    plugins = _section(raw, "plugins")
    if enabled and _PLUGIN in _names(plugins, "disabled"):
        raise PairingConfigError("WeChat Native 已被明确禁用。请在 Hermes 插件设置中解除禁用后重试。")
    old = _names(plugins, "enabled")
    new = old + [_PLUGIN] if enabled and _PLUGIN not in old else old
    if not enabled:
        new = [name for name in old if name != _PLUGIN]

    result = {}
    if new != old:
        result["plugins.enabled"] = new
    channel = _section(_section(raw, "platforms"), _PLUGIN)
    if channel.get("enabled") is not enabled and (enabled or "enabled" in channel):
        result[f"platforms.{_PLUGIN}.enabled"] = enabled
    return result


def apply(home: Path, enabled: bool) -> None:
    """Commit the allow-list and platform flags together without disturbing other settings."""
    from hermes_cli.config_backend import ConfigBackendUnavailable, ConfigVersionConflictError
    from hermes_cli.config_store import ConfigLayer, ConfigStore, OnReadError
    from hermes_constants import get_default_hermes_root, get_hermes_home

    # A named profile (or request scope) may not write its host's configuration.
    if home != get_default_hermes_root() or home != get_hermes_home():
        raise PairingConfigError("请在主智能体 default 中管理微信连接。")
    try:
        store = ConfigStore.for_home(home)
        version = store.cas_version()
        raw = store.read(ConfigLayer.RAW, on_error=OnReadError.RAISE, backup=False)
        sets = _changes(raw, enabled)
        if sets:
            store.patch_keys(set_keys=sets, expected_version=version)
    except PairingConfigError:
        raise
    except ConfigVersionConflictError:
        raise PairingConfigError("Hermes 配置已被修改。请刷新后重试。") from None
    except (ConfigBackendUnavailable, Exception):
        # Parser and backend exceptions may echo configuration values.
        raise PairingConfigError("无法保存微信设置。请检查 Hermes 配置是否可读写。") from None


def reload_gateway() -> bool:
    """Use v1.0.x's native control socket without restarting services or conversations."""
    from hermes_cli.plugins_activation import reload_running_gateway
    from hermes_constants import get_default_hermes_root, get_hermes_home

    if get_default_hermes_root() != get_hermes_home():
        return False
    result = reload_running_gateway()
    return (isinstance(result, dict) and result.get("reloaded") is True
            and not result.get("platforms_pending") and result.get("adapters_rewired") is not None)
