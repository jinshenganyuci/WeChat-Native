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
_LEGACY_SPEECH = {"tts", "stt"}
GROUP_TOOL = "wechat_group_resources"


def _names(items):
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        raise AccessError("请在智能体设置中明确勾选安全工具，不能回退到默认工具集")
    return set(items)


def friend_selection(cfg, servers=()):
    """Return the native pin and the servers it permits. Never expand presets.

    The desktop profile picker saves platform_toolsets.cli. Its 'none/all'
    action removes the key (full defaults). A real [] in YAML remains valid,
    including the explicit empty pins on existing M3 profiles.
    """
    platforms = cfg.get("platform_toolsets")
    if not isinstance(platforms, dict) or "cli" not in platforms:
        raise AccessError("请在智能体设置中明确勾选安全工具，不能回退到默认工具集")
    servers = set(servers)
    for value in (cfg.get("toolsets", []), *platforms.values()):
        names = _names(value)
        if names & FORBIDDEN:
            raise AccessError("请先关闭终端、文件、代码、电脑、定时、连接、委派和浏览器工具")
        # Ignore legacy speech pins on this platform without invalidating a
        # profile's existing grant or changing its WebUI/CLI configuration.
        if names - ALLOWED.keys() - _LEGACY_SPEECH - servers - {"no_mcp"}:
            raise AccessError("请仅勾选安全工具，不能启用默认工具集、组合工具或外部工具")
    cli = set(platforms["cli"])
    native = set(platforms.get("wechat_native", []))
    selected = cli & ALLOWED.keys()
    # Old profiles have a placeholder [] in wechat_native. A nonempty
    # per-channel pin may narrow, but cannot grant beyond the CLI pin.
    if native:
        selected &= native
    candidates = servers.copy()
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


def group_selection(cfg, candidates):
    """A public room never invokes a native server alias, even after approval.

    The resource tool is the only bridge. The empty native tool pins on a
    new profile do not cancel individually approved resource services.
    """
    if cfg.get("mcp_servers", {}) != {}:
        raise AccessError("请关闭群档案的通用 MCP，改用群资源服务逐项授权")
    platforms = cfg.get("platform_toolsets")
    if not isinstance(platforms, dict) or "cli" not in platforms:
        raise AccessError("请为群智能体显式设置空工具列表 platform_toolsets.cli: []")
    for value in (cfg.get("toolsets", []), *platforms.values()):
        if _names(value) - {GROUP_TOOL, "no_mcp"}:
            raise AccessError("群智能体仅可使用已批准的群资源工具，请关闭其他工具")
    agent = cfg.get("agent", {})
    if not isinstance(agent, dict):
        raise AccessError("请核对群智能体设置")
    disabled = _names(agent.get("disabled_toolsets", []))
    if (GROUP_TOOL in disabled or "no_mcp" in platforms["cli"]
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
    override = {**cfg, "platform_toolsets": {**cfg["platform_toolsets"], "wechat_native": pin}}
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
    pin = tools + servers
    if tools and not servers:
        pin.append("no_mcp")
    override = {**cfg, "platform_toolsets": {**cfg["platform_toolsets"], "wechat_native": pin}}
    effective = _get_platform_tools(override, "wechat_native")
    if effective - set(tools) - set(servers):
        raise AccessError("Hermes 启用了额外工具，本次拒绝提供工具")
    for name in effective & ALLOWED.keys():
        if set(resolve_toolset(name)) - ALLOWED[name]:
            raise AccessError("安全工具中包含未经允许的扩展")
    if servers:
        from .friend_mcp import check_registry
        for name in servers:
            check_registry(scope, name, cfg["mcp_servers"][name], resolve_toolset(name))
    return pin
