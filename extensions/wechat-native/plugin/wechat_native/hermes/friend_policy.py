"""A friend gets only the explicitly pinned, audited Hermes toolsets."""
from ..core.access import AccessError


FORBIDDEN = frozenset("""
    terminal file code_execution computer_use cronjob connections delegation browser
""".split())
# The values are the callable names, not additional configuration aliases.
# Recheck these after Hermes has merged scoped registry and MCP aliases.
ALLOWED = {
    "web": {"web_search", "web_extract"},
    "vision": {"vision_analyze"},
    "image_gen": {"image_generate"},
    "memory": {"memory"},
    "session_search": {"session_search"},
    "todo": {"todo_list"},
    "clarify": {"clarify"},
}
GROUP_TOOL = "wechat_group_resources"


def _names(items):
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        raise AccessError("请在智能体设置中明确勾选安全工具，不能回退到默认工具集")
    return set(items)


def friend_selection(cfg, servers=()):
    """Return the native pin and the servers it permits. Never expand presets.

    The desktop profile picker saves platform_toolsets.cli. Its 'none/all'
    action can remove the key. Only explicit safe pins count for WeChat.
    """
    platforms = cfg.get("platform_toolsets") or {}
    if not isinstance(platforms, dict):
        raise AccessError("请核对智能体工具设置")
    servers = set(servers)
    # A saved preference is never a grant. Missing, composite and unrelated
    # pins cannot enable anything via the host's platform defaults.
    cli = _names(platforms.get("cli", []))
    native = _names(platforms.get("wechat_native", []))
    selected = cli & ALLOWED.keys()
    # Old profiles have a placeholder [] in wechat_native. A nonempty
    # per-channel pin may narrow, but cannot grant beyond the CLI pin.
    if native:
        selected &= native
    candidates = set(cfg.get("mcp_servers", {})) | servers
    for pin in (cli, native):
        if "no_mcp" in pin:
            servers.clear()
        elif pin & candidates:
            servers &= pin
    agent = cfg.get("agent", {})
    if not isinstance(agent, dict):
        raise AccessError("请核对好友智能体的设置")
    disabled = _names(agent.get("disabled_toolsets", []))
    return sorted(selected - disabled), sorted(servers - disabled)


GROUP_ACTIONS = ("web", "image_gen", "vision")


def group_actions(cfg):
    """The desktop Actions picker stores CLI pins. Never execute the native aliases."""
    pins = cfg.get("platform_toolsets") or {}
    disabled = _names(cfg.get("agent", {}).get("disabled_toolsets", []))
    if GROUP_TOOL in disabled:
        return set()
    if not cfg.get("wechat_group_actions_version"):
        # Before 0.18.1 the selector had no effect on group chats.
        selected = set(GROUP_ACTIONS)
    else:
        selected = _names(pins.get("cli", [])) & set(GROUP_ACTIONS)
    return selected - disabled


def seed_group_actions(cfg):
    if cfg.get("wechat_group_actions_version"):
        return
    pins = cfg.setdefault("platform_toolsets", {})
    selected = _names(pins.get("cli", []))
    pins["cli"] = sorted(selected | group_actions(cfg))
    cfg["wechat_group_actions_version"] = 1


def group_selection(cfg, candidates):
    """A public room never invokes a native server alias, even after approval.

    The resource tool is the only bridge. The empty native tool pins on a
    new profile do not cancel individually approved resource services.
    """
    platforms = cfg.get("platform_toolsets") or {}
    if not isinstance(platforms, dict):
        raise AccessError("请核对群智能体工具设置")
    agent = cfg.get("agent", {})
    if not isinstance(agent, dict):
        raise AccessError("请核对群智能体设置")
    disabled = _names(agent.get("disabled_toolsets", []))
    if (GROUP_TOOL in disabled or "no_mcp" in platforms.get("cli", [])
            or "no_mcp" in platforms.get("wechat_native", [])):
        return [], []
    approved = sorted(row["name"] for row in candidates if row["approved"] and row["name"] not in disabled)
    return ([GROUP_TOOL] if approved else []), approved


def group_runtime_pin(home, cfg, tools):
    """Recheck the scoped resolver, including implicit plugins and toolset aliases."""
    from ..compat.native import hermes_home_key, registry, _get_platform_tools, resolve_toolset

    if registry.current_scope_key() != hermes_home_key(home):
        raise AccessError("群智能体运行环境不匹配")
    if not tools:
        return []
    pin = [GROUP_TOOL, "no_mcp"]
    override = {**cfg, "platform_toolsets": {**(cfg.get("platform_toolsets") or {}), "wechat_native": pin}}
    if (GROUP_TOOL not in _get_platform_tools(override, "wechat_native")
            or set(resolve_toolset(GROUP_TOOL)) != {GROUP_TOOL}
            or registry.get_toolset_for_tool(GROUP_TOOL) != GROUP_TOOL):
        raise AccessError("群资源工具尚未就绪或包含未获批准的工具")
    return pin


def runtime_pin(home, cfg, tools, servers):
    """Check the exact expansion used by Gateway.run_turn inside the friend scope."""
    from ..compat.native import hermes_home_key, registry, _get_platform_tools, resolve_toolset

    scope = hermes_home_key(home)
    if registry.current_scope_key() != scope:
        raise AccessError("好友智能体运行环境不匹配")
    # Only explicitly approved servers may be merged. A saved [] is special
    # to Hermes (zero tools), so never replace it by a nonempty sentinel.
    if servers:
        from .friend_mcp import check_registry
        live = []
        for name in servers:
            try:
                resolved = resolve_toolset(name)
                check_registry(scope, name, cfg["mcp_servers"][name], resolved)
                if resolved:
                    live.append(name)
            except (AccessError, LookupError, ValueError, RuntimeError, OSError):
                continue
        servers = live
    pin = tools + servers
    if tools and not servers:
        pin.append("no_mcp")
    override = {**cfg, "platform_toolsets": {**(cfg.get("platform_toolsets") or {}), "wechat_native": pin}}
    effective = _get_platform_tools(override, "wechat_native")
    if effective - set(tools) - set(servers):
        raise AccessError("Hermes 启用了额外工具，本次拒绝提供工具")
    for name in effective & ALLOWED.keys():
        if set(resolve_toolset(name)) - ALLOWED[name]:
            raise AccessError("安全工具中包含未经允许的扩展")
    return pin
