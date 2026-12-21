"""A friend gets only the explicitly pinned, audited Hermes toolsets."""
from .access import AccessError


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


def runtime_pin(home, cfg, tools, servers):
    """Check the exact expansion used by Gateway.run_turn inside the friend scope."""
    from hermes_constants import hermes_home_key
    from tools.registry import registry
    from tools.toolsets import _get_platform_tools, resolve_toolset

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
