"""Hermes-native profiles. A missing or unsafe friend never falls back to the owner."""
import os
from pathlib import Path
import re
import stat
import uuid
from urllib.parse import urlsplit

from .access import AccessError
from .friend_mcp import MCPApprovals
from .friend_policy import friend_selection, runtime_pin


_SPEED = ("service_tier", "fast_auto_seconds", "reasoning_effort", "daybreak")
_SAFE_AGENT_FIELDS = {*_SPEED, "disabled_toolsets", "image_input_mode"}
# A provider can also contain a credential command, headers, arbitrary extra
# request parameters, or inline secrets. Inherit only model routing and tuning.
_MODEL_FIELDS = frozenset("""
    default model provider name provider_key default_model base_url api url api_mode transport
    context_length max_tokens max_output_tokens streaming enabled key_env api_key_env api_key
    request_timeout_seconds stale_timeout_seconds rate_limit_delay
    models models_discovered discover_models catalog_provider
""".split())
_FRIEND_SECTIONS = frozenset("""
    model providers custom_providers agent toolsets platform_toolsets plugins mcp_servers
    skills memory security display onboarding known_plugin_toolsets known_builtin_toolsets _config_version
    _default_plugins_installed _left_core_installed tts stt voice
""".split())
_DEFAULT_PLUGINS = frozenset({"google", "hermes-mobile-app-connector"})
_NON_SECRET_ENV = frozenset("""
    BROWSERBASE_PROXIES BROWSERBASE_ADVANCED_STEALTH BROWSER_SESSION_TIMEOUT BROWSER_INACTIVITY_TIMEOUT
    WEB_TOOLS_DEBUG VISION_TOOLS_DEBUG MOA_TOOLS_DEBUG IMAGE_TOOLS_DEBUG
""".split())
_KEY_NAME = re.compile(r"[A-Z][A-Z0-9_]*_API_KEY")
_MODEL_KEY_REF = re.compile(r"\$\{([A-Z][A-Z0-9_]*_API_KEY)\}")
_BLOCKED_KEY_PREFIXES = ("MCP_", "API_SERVER_", "WN_", "HERMES_SECRET_", "HERMES_GATEWAY_")
_MODEL_URL_FIELDS = ("api", "url", "base_url")
_MODEL_URL_NAMES = re.compile(r"[A-Z][A-Z0-9_]*_BASE_URL")
_MODEL_ALIASES = {
    "apiKey": "api_key", "baseUrl": "base_url", "apiMode": "api_mode", "keyEnv": "key_env",
    "apiKeyEnv": "key_env", "defaultModel": "default_model", "contextLength": "context_length",
    "rateLimitDelay": "rate_limit_delay",
}
_SOUL = "你是这个微信好友的专属对话助手。只使用本次独立对话中的信息，不具备其他用户的记忆、工具或权限。"


def _model_blocks(cfg):
    model = cfg.get("model")
    if isinstance(model, dict):
        yield model
    elif model is not None and not isinstance(model, str):
        raise AccessError("请核对好友智能体的模型配置")
    providers, legacy = cfg.get("providers", {}), cfg.get("custom_providers", [])
    if not isinstance(providers, dict) or not isinstance(legacy, list):
        raise AccessError("请核对好友智能体的模型服务")
    for entry in (*providers.values(), *legacy):
        if not isinstance(entry, dict):
            raise AccessError("请核对好友智能体的模型服务")
        yield entry


def _valid_endpoint(address):
    if (not isinstance(address, str) or any(c in address for c in "\\$")
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in address)):
        return False
    try:
        parts = urlsplit(address)
        return (parts.scheme in ("http", "https") and bool(parts.hostname)
                and parts.username is None and not parts.query and not parts.fragment
                and parts.port != 0)
    except ValueError:
        return False


def _valid_model_route(address):
    if not isinstance(address, str):
        return False
    if address.startswith("${") and address.endswith("}"):
        name = address[2:-1]
        return bool(_MODEL_URL_NAMES.fullmatch(name) and not name.startswith(_BLOCKED_KEY_PREFIXES))
    return _valid_endpoint(address)


def _model_keys(cfg):
    """Validate native model routing. Do not read, copy, or rewrite credentials here."""
    keys = set()
    for raw in _model_blocks(cfg):
        block = {}
        for key, value in raw.items():
            key = _MODEL_ALIASES.get(key, key)
            if key in block and block[key] != value:
                raise AccessError("请核对好友档案中的重复模型设置")
            block[key] = value
        if block.get("key_cmd"):
            raise AccessError("好友智能体不能通过命令获取模型密钥")
        if (any(value and field not in _MODEL_FIELDS for field, value in block.items())
                or any(block.get(field) and not _valid_model_route(block[field]) for field in _MODEL_URL_FIELDS)):
            raise AccessError("请核对好友智能体的模型端点，不能包含凭据或额外命令")
        inline = block.get("api_key")
        if inline:
            ref = _MODEL_KEY_REF.fullmatch(str(inline))
            if not ref:
                raise AccessError("请通过 Hermes 模型设置配置密钥，勿在模型端点中直接填写密钥")
            keys.add(ref[1])
        for ref in (block.get("key_env"), block.get("api_key_env")):
            if ref:
                if not isinstance(ref, str) or not _KEY_NAME.fullmatch(ref):
                    raise AccessError("请使用 Hermes 原生模型密钥变量")
                keys.add(ref)
    if any(key.startswith(_BLOCKED_KEY_PREFIXES) for key in keys):
        raise AccessError("请使用 Hermes 原生模型密钥变量")
    return keys


def _friend_defaults(native, launch):
    """Apply the friend policy to the new profile; leave native model settings intact."""
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    agent = launch.get("agent") or {}
    return {
        **{key: native[key] for key in ("model", "providers", "custom_providers") if key in native},
        "_config_version": DEFAULT_CONFIG["_config_version"],
        "agent": {k: agent[k] for k in _SPEED if isinstance(agent.get(k), (str, int, float))},
        "toolsets": [],
        "platform_toolsets": {"wechat_native": [], "cli": []},
        "plugins": {"enabled": [], "disabled": sorted(_DEFAULT_PLUGINS), "auto_apply": False},
        "mcp_servers": {},
        "memory": {"provider": "", "memory_enabled": True, "user_profile_enabled": True},
        "skills": {"project_discovery": False, "inline_shell": False},
        "security": {"allow_lazy_installs": False},
        "display": {"platforms": {"wechat_native": {"streaming": False, "tool_progress": "off",
                                                  "thinking_progress": False,
                                                  "interim_assistant_messages": False}}},
    }


def _check_config(cfg, *, candidates=None):
    """Validate the raw and managed profile before Hermes can expand aliases."""
    if not isinstance(cfg, dict):
        raise AccessError("请检查好友智能体配置")
    if candidates is None and cfg.get("mcp_servers", {}) != {}:
        raise AccessError("请先逐项审核 MCP 服务")
    servers = [row["name"] for row in candidates or ()]
    tools = friend_selection(cfg, servers)
    plugins = cfg.get("plugins", {})
    if (not isinstance(plugins, dict) or plugins.get("enabled", []) != []
            or not isinstance(plugins.get("disabled", []), list)
            or any(value and key != "disabled" for key, value in plugins.items())):
        raise AccessError("好友智能体须关闭外部插件")
    for field in ("stt", "tts"):
        voice = cfg.get(field, {})
        if (not isinstance(voice, dict) or set(voice) - {"enabled", "provider", "model", "language"}
                or type(voice.get("enabled", False)) is not bool
                or any(not isinstance(v, (str, bool)) or "$" in str(v) for v in voice.values())
                or voice.get("provider") in ("command", "custom")):
            raise AccessError("好友智能体只能使用内置语音服务")
    # Upstream config migration v58 can persist this compatibility pin during
    # any WebUI edit. It does not enable the live voice engine or WeChat TTS.
    if cfg.get("voice", {}) not in ({}, {"voice_chat_mode": "chained"}):
        raise AccessError("好友智能体不能启用高级语音会话设置")
    skills, memory = cfg.get("skills", {}), cfg.get("memory", {})
    if (not isinstance(memory, dict) or memory.get("provider")
            or not isinstance(skills, dict) or any(skills.get(k) for k in
                ("auto_load", "external_dirs", "create_dir", "trusted_project_dirs", "inline_shell",
                 "project_discovery"))):
        raise AccessError("好友智能体不能使用外部记忆或自动加载技能")
    # A new capability introduced by a Hermes upgrade needs an explicit review.
    # Do not let per-channel commands, arbitrary hooks or routing controls through.
    agent, security = cfg.get("agent", {}), cfg.get("security", {})
    if (any(value and k not in _FRIEND_SECTIONS for k, value in cfg.items())
            or not isinstance(agent, dict) or agent.keys() - _SAFE_AGENT_FIELDS
            or agent.get("image_input_mode", "auto") not in ("auto", "native", "text")
            or not isinstance(security, dict) or security.get("allow_lazy_installs")
            or security.get("allow_private_urls") or security.get("redact_secrets", True) is not True):
        raise AccessError("好友智能体不能启用命令、钩子、网关或额外路由")
    _model_keys(cfg)
    return tools


def _check_files(home, disabled=()):
    # Never follow a symlink into the owner or accept another profile's
    # hard-linked identity, config, curated memory or session database.
    if (home / ".op.env").is_symlink() or (home / ".op.env").exists():
        raise AccessError("好友智能体不能加载额外密钥来源")
    for item in ("memories", "sessions", "skills", "hooks", "plugins", "cron", "workspace"):
        directory = home / item
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise AccessError("好友智能体目录必须相互独立")
        # A model-provider plugin has its own discovery path independent of
        # plugins.enabled. Never load or import a candidate's code to inspect it.
        if item in ("hooks", "plugins") and directory.is_dir() and any(
                child.is_symlink() or child.suffix == ".py" or item == "hooks"
                or (child.is_dir() and (child.name not in _DEFAULT_PLUGINS or child.name not in disabled))
                for child in directory.iterdir()):
            raise AccessError("好友智能体不能安装钩子或插件")
        if item == "plugins" and directory.is_dir() and any(c.is_dir() for c in directory.iterdir()):
            # A disabled default directory must not hide another manifest
            # (Hermes keys flat trees by manifest name, not directory name).
            from hermes_cli.plugin_identity import installed_trees
            unreadable = []
            trees = installed_trees(directory, unreadable)
            if (unreadable or set(trees) != {c for c in directory.iterdir() if c.is_dir()}
                    or any(tree.name not in identity for tree, identity in trees.items())):
                raise AccessError("好友智能体的插件清单异常")
    for item in ("config.yaml", "SOUL.md", ".env", "auth.json", ".wechat-native-id",
                 "memories/MEMORY.md", "memories/USER.md", "state.db", "state.db-wal",
                 "state.db-shm", "state.db-journal", "sessions/sessions.json"):
        try:
            info = (home / item).lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o400
                or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or info.st_mode & (0o077 if item in (".env", "auth.json") else 0o022)):
            raise AccessError("好友智能体配置、记忆或会话文件不安全")


def _check_env(cfg, env, mcp_keys, *, known=None):
    """Check what a native profile may load without changing its shared credentials."""
    if not env:
        return
    if known is None:
        from hermes_cli.config_defaults import OPTIONAL_ENV_VARS

        known = OPTIONAL_ENV_VARS
    model = cfg.get("model")
    model = model if isinstance(model, dict) else {}
    allowed = _model_keys(cfg) | mcp_keys
    for key, value in env.items():
        if key in allowed:
            continue
        # Native sharing already strips messaging credentials. Hermes' provider
        # and built-in service keys are consumed internally. The friend tool
        # policy still controls which capabilities can be called.
        if key == "OPENAI_API_KEY":
            continue
        if key == "OPENAI_BASE_URL":
            pinned = model.get("base_url") if model.get("provider") in ("openai", "openai-api") else None
            if not value or (_valid_endpoint(value) and (
                    not pinned or pinned == "${OPENAI_BASE_URL}" or pinned.rstrip("/") == value.rstrip("/"))):
                continue
            raise AccessError("请核对好友档案中的 OpenAI API 地址")
        entry = known.get(key, {})
        category = entry.get("category")
        if (not key.startswith(_BLOCKED_KEY_PREFIXES)
                and category in {"provider", "tool"} and entry.get("password") is True):
            continue
        if category == "provider" and key.endswith("_BASE_URL") and (not value or _valid_endpoint(value)):
            continue
        if key in _NON_SECRET_ENV and re.fullmatch(r"(?i:true|false|[0-9]{1,8}|)", value):
            continue
        raise AccessError("好友档案只可保留 Hermes 模型、内置服务和独立 MCP 的凭据，不能启用额外环境设置")


def _check_auth(home):
    """Hermes may use a private login store or fall back to the default store."""
    try:
        info = (home / "auth.json").lstat()
    except FileNotFoundError:
        return
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
            or info.st_mode & 0o077 or info.st_size > 2**20):
        raise AccessError("Hermes 账户文件权限或链接不安全")


class Profiles:
    def __init__(self, root: Path, *, binding=None, state=None):
        self.root = Path(root).resolve(strict=True)
        self.approvals = MCPApprovals(state or self.root / "native-state", binding)

    def list(self):
        from hermes_cli import profiles
        return [p.name for p in profiles.list_profiles(lazy_skill_count=True)
                if not p.path.is_symlink() and p.path.is_dir()]

    def path(self, name):
        from hermes_cli import profiles
        if not name or profiles.normalize_profile_name(name) != name or not profiles.profile_exists(name):
            raise AccessError("智能体不存在")
        path = profiles.get_profile_dir(name)
        expected = self.root if name == 'default' else self.root / 'profiles' / name
        if path != expected or path.resolve(strict=True) != expected or not path.is_dir():
            raise AccessError("智能体路径异常")
        return path

    def identity(self, name, *, create=True):
        # A new profile at the same path cannot inherit an earlier grant. No secret
        # is stored here. The UUID is also reserved uniquely in wx_claim.
        path = self.path(name) / ".wechat-native-id"
        try:
            if create:
                try:
                    with path.open("x", encoding="ascii") as file:
                        os.fchmod(file.fileno(), 0o600)
                        file.write(str(uuid.uuid4()))
                        file.flush()
                        os.fsync(file.fileno())
                except FileExistsError:
                    pass
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
                st = os.fstat(file.fileno())
                if (not stat.S_ISREG(st.st_mode) or st.st_size != 36 or st.st_nlink != 1
                        or st.st_uid != os.geteuid() or st.st_mode & 0o077):
                    raise AccessError("无法确认智能体身份")
                return str(uuid.UUID(file.read().decode("ascii")))
        except (OSError, ValueError):
            raise AccessError("无法确认智能体身份") from None

    def check_friend(self, name):
        """Read-only preflight for binding and every dispatch. Never creates an identity.

        Slash and shell command gating belongs at the receiving adapter, before
        Hermes command dispatch, which runs separately from model tool selection.
        """
        self._require_approved(self._review(name)[-1])

    def _review(self, name):
        try:
            from hermes_cli.config import read_user_config_raw
            from hermes_cli.managed_scope import apply_managed_overlay
            from hermes_cli.profile_env import load_env_file

            if name == "default":
                raise AccessError("默认智能体仅供管理员使用")
            home = self.path(name)
            # Validate all paths before opening even the raw YAML.
            _check_files(home, _DEFAULT_PLUGINS)
            _check_auth(self.root)
            _check_auth(home)
            cfg = read_user_config_raw(home / "config.yaml")
            marker = home / ".wechat-native-id"
            identity = self.identity(name, create=False) if marker.exists() else None
            env = load_env_file(home / ".env")
            rows, keys = self.approvals.inspect(home, name, identity, cfg, env)
            _check_config(cfg, candidates=rows)
            _check_files(home, cfg.get("plugins", {}).get("disabled", []))
            effective = apply_managed_overlay(cfg, strict=True)
            if (effective.get("mcp_servers", {}) != cfg.get("mcp_servers", {})
                    or effective.get("plugins", {}) != cfg.get("plugins", {})):
                raise AccessError("受管配置不能覆盖好友智能体的插件或 MCP 服务")
            tools, servers = _check_config(effective, candidates=rows)
            _check_env(effective, env, keys)
            if keys:
                owner = load_env_file(self.root / ".env")
                other = set(owner.values()) | {value for key, value in env.items() if key not in keys}
                if any(env[key] in other for key in keys):
                    raise AccessError("请给好友的 MCP 使用独立令牌，不能复用管理员或模型密钥")
            return home, effective, tools, servers, rows
        except AccessError:
            raise
        except Exception:
            raise AccessError("无法核实好友智能体的安全设置") from None

    @staticmethod
    def _require_approved(rows):
        if any(not row["eligible"] for row in rows):
            raise AccessError("请关闭不兼容的 MCP 服务，仅支持独立的 HTTP(S) 服务和 HTTPS 专用令牌")
        if any(not row["approved"] for row in rows):
            raise AccessError("请逐项批准或关闭未授权的 MCP 服务，配置变更后须重新批准")

    def friend_toolsets(self, name):
        home, cfg, tools, servers, rows = self._review(name)
        self._require_approved(rows)
        return runtime_pin(home, cfg, tools, servers)

    def permissions(self, name):
        tools, rows = [], []
        try:
            _, _, tools, _, rows = self._review(name)
            self._require_approved(rows)
        except AccessError as exc:
            return dict(tools=tools, mcp=rows, ready=False, message=str(exc))
        return dict(tools=tools, mcp=rows, ready=True, message="已通过好友权限检查")

    def approve_mcp(self, name, server, fingerprint, approved):
        """Called under Access's authenticated owner and per-account writer lock."""
        _, _, _, _, rows = self._review(name)
        row = next((item for item in rows if item["name"] == server), None)
        if row is None or row["fingerprint"] != fingerprint or type(approved) is not bool:
            raise AccessError("MCP 服务已变化，请刷新后再操作")
        if approved and not row["eligible"]:
            raise AccessError("此 MCP 服务不符合好友隔离要求")
        identity = self.identity(name, create=approved)
        self.approvals.record(name, identity, server, fingerprint, approved)
        return self.permissions(name)

    def create(self, name):
        from hermes_cli import profiles
        from hermes_cli.config import atomic_config_replace, read_user_config_raw
        from hermes_cli.config_backend import CONFIG_MUTATION_LOCK
        from hermes_cli.config_model_section import _normalize_root_model_keys
        from hermes_cli.profile_model_seed import launch_model_seed
        from hermes_cli.profile_provision import ProfileCreateRequest, provision_profile
        from hermes_constants import get_default_hermes_root, get_hermes_home

        expected = self.root / "profiles" / name
        if (name == "default" or profiles.normalize_profile_name(name) != name
                or profiles.get_profile_dir(name) != expected or expected.resolve() != expected
                or get_hermes_home().resolve() != self.root or get_default_hermes_root().resolve() != self.root):
            raise AccessError("必须在 Hermes 主智能体创建好友档案")
        launch = read_user_config_raw(self.root / "config.yaml")
        # Validate routing before provisioning. The inherited model and
        # credentials themselves come only from the native request below.
        _model_keys(launch_model_seed(_normalize_root_model_keys(launch)))
        _check_auth(self.root)
        result = provision_profile(ProfileCreateRequest(
            name=name, alias=False, no_skills=True, description="微信好友独立助手", soul=_SOUL,
            model="", provider="", mirror_credentials=True, share_auth=True,
        ))
        home = result.path
        if home != self.path(name) or result.mirrored.get("auth") != "shared":
            raise AccessError("Hermes 好友档案未按原生共享账户方式创建")
        with CONFIG_MUTATION_LOCK:
            home.chmod(0o700)
            config_path = home / "config.yaml"
            cfg = _friend_defaults(read_user_config_raw(config_path), launch)
            _check_config(cfg)
            atomic_config_replace(config_path, cfg)
        self.check_friend(name)
        return self.identity(name)
