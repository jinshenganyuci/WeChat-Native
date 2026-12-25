"""Profile policy tests plus a real, disposable Docker-Hermes integration."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from wechat_native.access import AccessError
from wechat_native.profiles import Profiles, _check_auth, _check_config, _check_files, _check_env, _friend_defaults


def safe_profile():
    return {"toolsets": [], "platform_toolsets": {"cli": [], "wechat_native": []},
            "plugins": {"enabled": []}}


def owner_config():
    return {
        "model": {"provider": "fixture-inference", "default": "fixture-model"},
        "providers": {
            "fixture-inference": {"base_url": "https://fixture.invalid/v1", "key_env": "HERMES_CUSTOM_FIXTURE_INFERENCE_API_KEY",
                       "transport": "chat_completions",
                       "discover_models": False, "models": {"fixture-model": {}, "fixture-model-next": {}}},
            "unused": {"base_url": "https://unused.invalid", "api_key": "discard"},
        },
        "agent": {"service_tier": "priority", "fast_auto_seconds": 35, "reasoning_effort": "medium",
                  "custom_prompt": "discard"},
        "gateway": {"multiplex_profiles": True},
        "platforms": {"wechat_native": {"enabled": True}},
        "plugins": {"enabled": ["wechat_native"]},
        "toolsets": ["hermes-cli"],
        "platform_toolsets": {"wechat_native": ["terminal", "file"]},
        "mcp_servers": {"example": {"command": "discard"}},
        "memory": {"provider": "external"},
        "skills": {"external_dirs": ["/discard"]},
        "quick_commands": {"test": {"type": "exec"}},
    }


class FriendPolicyTests(unittest.TestCase):
    def test_missing_or_unsafe_tool_pins_never_enable_defaults(self):
        _check_config(safe_profile())
        self.assertEqual(_check_config({"platform_toolsets": {"cli": []}}), ([], []))
        for pins in ({}, {"wechat_native": []}, {"cli": ["terminal"], "wechat_native": []}):
            self.assertEqual(_check_config(dict(safe_profile(), platform_toolsets=pins)), ([], []))
        for setting in ({"cli": [], "wechat_native": "[]"}, {"cli": None}, {"cli": "memory"}):
            with self.subTest(platforms=setting), self.assertRaises(AccessError):
                _check_config(dict(safe_profile(), platform_toolsets=setting))

    def test_webui_native_safety_pins_and_suppression(self):
        safe = ["web", "vision", "image_gen", "memory", "session_search", "todo", "clarify"]
        for native in ({}, {"wechat_native": []}):
            config = {"platform_toolsets": {"cli": [*safe, "tts", "stt"], **native}, "stt": {"enabled": True}}
            self.assertEqual(_check_config(config), (sorted(safe), []))
        config["platform_toolsets"]["wechat_native"] = ["todo", "memory"]
        config["agent"] = {"disabled_toolsets": ["memory", "terminal"]}
        self.assertEqual(_check_config(config), (["todo"], []))
        for name in ("terminal", "file", "code_execution", "computer_use", "cronjob", "connections",
                     "delegation", "browser", "hermes", "hermes-cli", "terminal_tools", "coding", "all",
                     "debugging", "*", "memory,terminal", "web ", "mcp-shell", "unknown"):
            for section in ("cli", "wechat_native", "other"):
                with self.subTest(tool=name, section=section):
                    pins = {"cli": ["web"], section: ["todo", name]}
                    expected = {"cli": ["todo"], "wechat_native": [], "other": ["web"]}
                    self.assertEqual(_check_config({"platform_toolsets": pins}), (expected[section], []))

    def test_native_env_shares_service_credentials_but_cannot_enable_other_capabilities(self):
        cfg = {"model": {"provider": "openai-api", "base_url": "https://example.invalid/v1"}}
        known = {"FAL_KEY": {"category": "tool", "password": True},
                 "TELEGRAM_BOT_TOKEN": {"category": "messaging", "password": True}}
        env = {"OPENAI_API_KEY": "test-only", "OPENAI_BASE_URL": "https://example.invalid/v1",
               "WEB_TOOLS_DEBUG": "false", "BROWSER_SESSION_TIMEOUT": "90", "FAL_KEY": "test-service-key"}
        _check_env(cfg, env, set(), known=known)
        for key in ("API_SERVER_KEY", "TELEGRAM_BOT_TOKEN", "MCP_EXAMPLE_API_KEY", "OPENAI_BASE_URL",
                    "BROWSER_SESSION_TIMEOUT", "PATH", "LD_PRELOAD", "HERMES_GATEWAY_PLATFORM_FORCE"):
            with self.subTest(key=key), self.assertRaises(AccessError):
                _check_env(cfg, {**env, key: "unrelated"}, set(), known=known)

    def test_native_credentials_store_stays_private_and_is_not_rewritten(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            path = home / "auth.json"
            owner_store = {"providers": {"example": {"refresh_token": "fixture-only"}},
                           "credential_pool": {"openai-api": [{"source": "env:OPENAI_API_KEY"}]}}
            path.write_text(json.dumps(owner_store))
            path.chmod(0o600)
            _check_auth(home)
            self.assertEqual(json.loads(path.read_text()), owner_store)
            path.chmod(0o644)
            with self.assertRaises(AccessError):
                _check_auth(home)
            path.unlink()
            path.symlink_to(home / "elsewhere")
            with self.assertRaises(AccessError):
                _check_auth(home)

    def test_hermes_voice_migration_pin_is_accepted_without_enabling_live_voice(self):
        cfg = safe_profile()
        self.assertEqual(_check_config(dict(cfg, voice={"voice_chat_mode": "chained"})), ([], []))
        for mode in ("auto", "chained", "grok-live"):
            self.assertEqual(_check_config(dict(cfg, voice={"voice_chat_mode": mode})), ([], []))
        with self.assertRaises(AccessError):
            _check_config(dict(cfg, voice={"command": "example"}))

    def test_native_image_input_mode(self):
        for value in ("auto", "native", "text"):
            _check_config(dict(safe_profile(), agent={"image_input_mode": value}))
        with self.assertRaises(AccessError):
            _check_config(dict(safe_profile(), agent={"image_input_mode": "plugin"}))

    def test_dangerous_settings_fail_closed(self):
        for change in (
            {"mcp_servers": {"a": {"command": "example"}}},
            {"plugins": {"enabled": ["wechat_native"]}}, {"memory": {"provider": "remote"}},
            {"gateway": {"multiplex_profiles": True}}, {"platforms": {"other": {"enabled": True}}},
            {"skills": {"inline_shell": True}}, {"skills": {"external_dirs": ["/root"]}},
            {"hooks": {"pre": "example"}}, {"command_allowlist": ["*"]},
            {"quick_commands": {"a": {"type": "exec"}}}, {"model": {"key_cmd": "example"}},
            {"providers": {"test": {"key_cmd": "example"}}}, {"model": {"key_env": "API_SERVER_KEY"}},
            {"custom_providers": [{"key_env": "TELEGRAM_BOT_TOKEN"}]},
            {"context": {"engine": "third-party"}}, {"terminal": {"backend": "local"}},
            {"agent": {"toolsets": ["file"]}}, {"security": {"allow_lazy_installs": True}},
        ):
            with self.subTest(change=change), self.assertRaises(AccessError):
                _check_config({**safe_profile(), **change})

    def test_links_cannot_share_state_with_another_profile(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            admin, friend = root / "admin", root / "friend"
            admin.mkdir()
            friend.mkdir()
            (friend / "memories").mkdir()
            marker = admin / "test"
            marker.write_text("owner")
            _check_files(friend)
            for name in ("config.yaml", ".env", "SOUL.md", "state.db", "memories/MEMORY.md",
                         "memories/USER.md", ".wechat-native-id"):
                path = friend / name
                with self.subTest(path=name):
                    for link in (path.symlink_to, lambda target: os.link(target, path)):
                        link(marker)
                        with self.assertRaises(AccessError):
                            _check_files(friend)
                        path.unlink()
            (friend / "sessions").symlink_to(admin)
            with self.assertRaises(AccessError):
                _check_files(friend)

    def test_preflight_rejects_local_plugin_code_or_extra_secrets(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            for name in (".op.env", "plugins/example/plugin.yaml", "hooks/event.py"):
                candidate = home / name
                candidate.parent.mkdir(parents=True, exist_ok=True)
                candidate.write_text("unused")
                with self.subTest(name=name), self.assertRaises(AccessError):
                    _check_files(home)
                candidate.unlink()
                if name.startswith("plugins/"):
                    candidate.parent.rmdir()


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1", "requires an isolated Hermes runtime")
class HermesFriendTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        # Isolate the native launch profile, including its root auth fallback.
        env = patch.dict(os.environ, HERMES_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        import hermes_constants
        from hermes_cli import profiles

        pin = hermes_constants.get_process_hermes_home()
        hermes_constants.pin_process_hermes_home(self.root)
        self.addCleanup(hermes_constants.pin_process_hermes_home, pin)
        homes = patch.object(profiles, "_get_default_hermes_home", return_value=self.root)
        homes.start()
        self.addCleanup(homes.stop)
        self.profiles = Profiles(self.root)

    def test_friend_template_keeps_native_endpoint_without_general_admin_settings(self):
        from tools.toolsets import _get_platform_tools

        source = owner_config()
        inherited = {"model": source["model"], "providers": {"fixture-inference": source["providers"]["fixture-inference"]}}
        cfg = _friend_defaults(inherited, source)
        self.assertEqual(cfg["model"], inherited["model"])
        self.assertEqual(cfg["providers"], inherited["providers"])
        self.assertEqual(cfg["agent"], dict(service_tier="priority", fast_auto_seconds=35, reasoning_effort="medium"))
        self.assertNotIn("discard", repr(cfg))
        self.assertEqual(cfg["memory"]["provider"], "")
        self.assertNotIn("gateway", cfg)
        self.assertNotIn("platforms", cfg)
        self.assertNotIn("quick_commands", cfg)
        self.assertFalse(_get_platform_tools(cfg, "wechat_native"))
        self.assertFalse(_get_platform_tools(cfg, "cli"))
        _check_config(cfg)
        cfg["model"] = {**cfg["model"], "api_key": "inline-must-not-copy"}
        with self.assertRaises(AccessError):
            _check_config(cfg)

    def test_native_creation_with_shared_account_and_empty_history(self):
        from hermes_cli.auth import get_provider_auth_state
        from hermes_cli.config import atomic_config_write, read_user_config_raw
        from hermes_cli.profile_env import load_env_file
        from tui_gateway.launch_profile_policy import profile_config_scope

        atomic_config_write(self.root / "config.yaml", owner_config())
        key = "HERMES_CUSTOM_FIXTURE_INFERENCE_API_KEY"
        fake_auth = {"access_token": "fixture-account-value"}
        root_auth = self.root / "auth.json"
        root_auth.write_text(json.dumps({"version": 1, "providers": {"example": fake_auth}}))
        root_auth.chmod(0o600)
        auth_bytes = root_auth.read_bytes()
        (self.root / ".env").write_text(f"{key}=fixture-only\nFAL_KEY=fixture-service\nTELEGRAM_BOT_TOKEN=fixture-channel\n")
        (self.root / ".env").chmod(0o600)
        (self.root / "SOUL.md").write_text("owner-private")
        (self.root / "memories").mkdir()
        (self.root / "memories/MEMORY.md").write_text("owner-private")
        (self.root / "state.db").write_text("owner-private")
        (self.root / "plugins").mkdir()
        (self.root / "plugins/owner.py").write_text("owner-private")
        before = os.environ.get(key)
        marker = self.profiles.create("wx-new")
        self.assertEqual(marker, self.profiles.identity("wx-new"))
        self.assertIsNone(self.profiles.check_friend("wx-new"))
        self.assertEqual(os.environ.get(key), before)
        home = self.profiles.path("wx-new")
        self.assertFalse(any((home / "memories").iterdir()))
        self.assertFalse(any((home / "sessions").iterdir()))
        for file in ("state.db", "auth.json", "plugins/owner.py"):
            self.assertFalse((home / file).exists())
        self.assertNotIn("owner-private", (home / "SOUL.md").read_text())
        self.assertEqual(load_env_file(home / ".env"), {key: "fixture-only", "FAL_KEY": "fixture-service"})
        self.assertEqual((home / ".env").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("fixture-only", (home / "config.yaml").read_text())
        config = read_user_config_raw(home / "config.yaml")
        self.assertEqual(config["agent"]["service_tier"], "priority")
        self.assertEqual(config["model"]["default"], "fixture-model")
        with profile_config_scope(home):
            self.assertEqual(get_provider_auth_state("example"), fake_auth)
        self.assertEqual(root_auth.read_bytes(), auth_bytes)

    def test_preflight_never_changes_an_existing_profile(self):
        from hermes_cli import profiles
        from hermes_cli.config import atomic_config_write

        home = profiles.create_profile("wx-existing", no_alias=True, no_skills=True, seed_model=False)
        path = home / "config.yaml"
        atomic_config_write(path, safe_profile())
        before = path.read_bytes()
        self.profiles.check_friend("wx-existing")
        self.assertFalse((home / ".wechat-native-id").exists())
        self.assertEqual(path.read_bytes(), before)
        atomic_config_write(path, dict(safe_profile(), quick_commands={"test": {"type": "exec"}}))
        before = path.read_bytes()
        with self.assertRaises(AccessError):
            self.profiles.check_friend("wx-existing")
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((home / ".wechat-native-id").exists())
        with self.assertRaises(AccessError):
            self.profiles.check_friend("default")
        with self.assertRaises(AccessError):
            self.profiles.check_friend("wx-gone")

    def test_real_webui_pin_and_gateway_tool_expansion(self):
        from agent.runtime_scope import bind_profile_scope
        from hermes_cli.config import read_user_config_raw
        from hermes_cli.profile_provision import ProfileCreateRequest, provision_profile
        from tools.toolsets import _get_platform_tools, _select_tool_names
        from tui_gateway.methods_profiles import _configure_cfg_sections

        # Skip only unrelated network installs. Use the same fresh-profile
        # provisioner, picker, saved YAML and expansion APIs as the WebUI.
        from hermes_cli.config import atomic_config_write

        atomic_config_write(self.root / "config.yaml", {"model": {"provider": "openai-api", "default": "fixture-model"}})
        shared = self.root / ".env"
        shared.write_text("OPENAI_API_KEY=fixture-only\nOPENAI_BASE_URL=https://fixture.invalid/v1\n")
        shared.chmod(0o600)
        with patch("hermes_cli.default_plugins.ensure_defaults", return_value=(0, {})), \
                patch("hermes_cli.profiles.seed_profile_skills", return_value={}):
            name = "wx-manual"
            request = ProfileCreateRequest(name=name, alias=False, no_skills=True, mirror_credentials=True, share_auth=True)
            home = provision_profile(request).path
        self.assertEqual((home / ".env").read_bytes(), shared.read_bytes())
        self.profiles.check_friend(name)
        for enabled, expected in [
            (["memory", "web", "todo"], {"memory", "web_search", "web_extract", "todo_list"}),
            (["vision"], {"vision_analyze"}),
            (["web", "terminal"], {"web_search", "web_extract"}),
            ([], set()),
        ]:
            applied = {}
            # The WebSocket host injects its launch-home resolver through
            # method_ctx.bind_module at startup.
            with patch("tui_gateway.methods_profiles._launch_home", return_value=self.root, create=True):
                _configure_cfg_sections(home, {"enabled_toolsets": enabled}, applied)
            self.assertTrue(applied.get("toolsets"), applied)
            config = read_user_config_raw(home / "config.yaml")
            with self.subTest(enabled=enabled):
                self.profiles.check_friend(name)
                with bind_profile_scope(home, hydrate_secrets=False):
                    pin = self.profiles.friend_toolsets(name)
                    if not expected:
                        self.assertEqual(pin, [])
                        continue
                    self.assertIn("no_mcp", pin)
                    config["platform_toolsets"]["wechat_native"] = pin
                    resolved = _get_platform_tools(config, "wechat_native")
                    self.assertEqual(_select_tool_names(sorted(resolved), None, True), expected)
                    with patch("tools.toolsets.resolve_toolset", return_value=["execute_code"]):
                        with self.assertRaises(AccessError):
                            self.profiles.friend_toolsets(name)
                with self.assertRaises(AccessError):
                    self.profiles.friend_toolsets(name)

    def _candidate(self, servers, name="wx-mcp"):
        from hermes_cli import profiles
        from hermes_cli.config import atomic_config_write

        home = profiles.create_profile(name, no_alias=True, no_skills=True, seed_model=False)
        cfg = {"platform_toolsets": {"cli": ["todo"]}, "mcp_servers": servers}
        atomic_config_write(home / "config.yaml", cfg)
        return home, cfg

    def test_workspace_mcp_approvals_are_explicit_private_and_revocable(self):
        from agent.runtime_scope import bind_profile_scope
        from hermes_cli.config import atomic_config_write
        from tools.toolsets import _get_platform_tools

        name = "wx-mcp"
        home, cfg = self._candidate({"kb": {"url": "https://kb.invalid/private-path"},
                                     "docs": {"url": "https://docs.invalid/mcp"}})
        marker = home / ".wechat-native-id"
        status = self.profiles.permissions(name)
        self.assertTrue(status["ready"])
        self.assertEqual(status["tools"], ["todo"])
        self.assertFalse(marker.exists())
        with self.assertRaises(AccessError):
            self.profiles.identity(name, create=False)
        self.assertFalse(marker.exists())
        self.assertFalse(self.profiles.approvals.path.exists())
        self.assertNotIn("private-path", repr(status))
        for row in status["mcp"]:
            self.assertTrue(row["eligible"])
            self.assertFalse(row["approved"])
            self.assertRegex(row["fingerprint"], r"^[0-9a-f]{64}$")
            self.profiles.check_friend(name)
            current = self.profiles.approve_mcp(name, row["name"], row["fingerprint"], True)
        self.assertTrue(current["ready"])
        self.assertTrue(marker.exists())
        self.assertEqual(self.profiles.approvals.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b"private-path", self.profiles.approvals.path.read_bytes())
        self.assertIsNone(self.profiles.check_friend(name))
        with bind_profile_scope(home, hydrate_secrets=False):
            pin = self.profiles.friend_toolsets(name)
            self.assertEqual(pin, ["todo", "no_mcp"])
            override = {"platform_toolsets": {"wechat_native": pin}, "mcp_servers": cfg["mcp_servers"]}
            self.assertEqual(_get_platform_tools(override, "wechat_native"), {"todo"})
            with patch("tools.mcp.models._resolve_server_key", return_value=("different", "kb")):
                self.assertEqual(self.profiles.friend_toolsets(name), ["todo", "no_mcp"])
        other = Profiles(self.root, binding={"account_id": "other"})
        self.assertFalse(any(r["approved"] for r in other.permissions(name)["mcp"]))
        old = next(row for row in current["mcp"] if row["name"] == "kb")["fingerprint"]
        self.assertFalse(next(r["approved"] for r in self.profiles.approve_mcp(name, "kb", old, False)["mcp"] if r["name"] == "kb"))
        self.assertTrue(self.profiles.approve_mcp(name, "kb", old, True)["ready"])
        cfg["mcp_servers"]["kb"]["tools"] = {"include": ["search"]}
        atomic_config_write(home / "config.yaml", cfg)
        self.assertFalse(next(r["approved"] for r in self.profiles.permissions(name)["mcp"] if r["name"] == "kb"))
        with self.assertRaises(AccessError):
            self.profiles.approve_mcp(name, "kb", old, True)
        self.assertTrue(any(row["approved"] for row in self.profiles.permissions(name)["mcp"]))
        marker.unlink()
        self.profiles.identity(name)
        self.assertFalse(any(row["approved"] for row in self.profiles.permissions(name)["mcp"]))

    def test_mcp_no_commands_credential_leak_or_builtin_shadowing(self):
        from hermes_cli.config import atomic_config_replace

        name = "wx-mcp"
        home, cfg = self._candidate({})
        for server, entry in [
            ("kb", {"command": "private-command"}),
            ("kb", {"url": "https://kb.invalid/mcp", "args": ["private-command"]}),
            ("kb", {"url": "https://user:private-password@host.invalid"}),
            ("kb", {"url": "https://kb.invalid/mcp?access_token=private-token"}),
            ("kb", {"url": "https://kb.invalid", "headers": {"Authorization": "private-token"}}),
            ("kb", {"url": "https://kb.invalid", "headers": {"Authorization": "Bearer $" + "{OPENAI_API_KEY}"}}),
            ("kb", {"url": "https://kb.invalid", "auth": "oauth"}),
            *[(alias, {"url": "https://kb.invalid/mcp"}) for alias in
              ("web", "WEB", "terminal", "file_tools", "browser", "no_mcp", "mcp-kb", "hermes-cli", "all")],
        ]:
            with self.subTest(server=server, keys=entry.keys()):
                cfg["mcp_servers"] = {server: entry}
                atomic_config_replace(home / "config.yaml", cfg)
                status = self.profiles.permissions(name)
                self.assertNotIn("private-", repr(status))
                if entry.get("command") or entry.get("args"):
                    self.assertFalse(status["ready"])
                    self.assertFalse(status["mcp"])
                    continue
                self.assertTrue(status["ready"])
                row, = status["mcp"]
                self.assertFalse(row["eligible"])
                with self.assertRaises(AccessError):
                    self.profiles.approve_mcp(name, server, row["fingerprint"], True)
        self.assertFalse((home / ".wechat-native-id").exists())

    def test_mcp_bearer_requires_dedicated_profile_key(self):
        from hermes_cli.config import atomic_config_replace
        from hermes_cli.mcp_config import _bearer_auth_headers

        name = "wx-mcp"
        home, cfg = self._candidate({"kb": {"url": "https://kb.invalid/mcp",
                                            "headers": _bearer_auth_headers("kb")}})
        self.assertFalse(self.profiles.permissions(name)["mcp"][0]["eligible"])
        env = home / ".env"
        env.write_text("MCP_KB_API_KEY=fixture-only\n")
        env.chmod(0o600)
        row, = self.profiles.permissions(name)["mcp"]
        self.assertTrue(row["eligible"])
        self.assertNotIn("fixture-only", repr(row))
        self.assertTrue(self.profiles.approve_mcp(name, "kb", row["fingerprint"], True)["ready"])
        (self.root / ".env").write_text("MCP_KB_API_KEY=fixture-only\n")
        self.assertFalse(self.profiles.permissions(name)["mcp"][0]["eligible"])
        env.write_text("MCP_KB_API_KEY=next-fixture-only\n")
        changed, = self.profiles.permissions(name)["mcp"]
        self.assertTrue(changed["eligible"])
        self.assertFalse(changed["approved"])
        cfg["mcp_servers"]["kb"]["enabled"] = False
        atomic_config_replace(home / "config.yaml", cfg)
        self.assertTrue(self.profiles.permissions(name)["ready"])

    def test_loopback_mcp_discovery_call_and_revocation(self):
        """Exercise Hermes' actual HTTP client and a disposable SDK server, with no external network."""
        import socket
        import threading
        import time
        import uvicorn
        from mcp.server.mcpserver import MCPServer
        from agent.runtime_scope import bind_profile_scope
        from tools.mcp import transport
        from tools.mcp.manager import discover_mcp_tools, shutdown_all_managers
        from tools.registry import registry
        from tools.toolsets import _select_tool_names

        self.assertEqual({n for _, n in socket.if_nameindex()}, {"lo"})
        local = MCPServer("fixture", log_level="ERROR")
        queries = []

        @local.tool()
        def lookup(code: str) -> str:
            """Return a fixture entry."""
            queries.append(code)
            return "fixture-126"

        @local.tool()
        def hidden() -> str:
            """Excluded by the server tool filter."""
            raise AssertionError("unselected tool invoked")

        server = uvicorn.Server(uvicorn.Config(local.streamable_http_app(stateless_http=True),
                                              log_level="error", access_log=False))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            # Exercise the production LAN policy, then map this one fixture
            # to the real isolated SDK server. Its Host header is loopback
            # only, so rewriting just the TCP destination would not suffice.
            origin = "http://192.168.222.222:8766/mcp"
            endpoint = transport._http_endpoint

            def fixture_endpoint(name, config):
                url, headers = endpoint(name, config)
                self.assertEqual((name, url), ("wxknowledge", origin))
                return f"http://127.0.0.1:{sock.getsockname()[1]}/mcp", headers

            routing = patch.object(transport, "_http_endpoint", fixture_endpoint)
            routing.start()
            self.addCleanup(routing.stop)
            worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            worker.start()
            try:
                deadline = time.monotonic() + 8
                while not server.started and worker.is_alive() and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertTrue(server.started)
                name, mcp = "wx-loop", "wxknowledge"
                home, _ = self._candidate({mcp: {"url": origin, "tools": {"include": ["lookup"]}}}, name)
                row, = self.profiles.permissions(name)["mcp"]
                self.profiles.check_friend(name)
                with bind_profile_scope(home, hydrate_secrets=False):
                    self.assertEqual(self.profiles.friend_toolsets(name), ["todo", "no_mcp"])
                self.assertEqual(queries, [])
                self.assertTrue(self.profiles.approve_mcp(name, mcp, row["fingerprint"], True)["ready"])
                with bind_profile_scope(home, hydrate_secrets=False):
                    discover_mcp_tools([mcp])
                    pin = self.profiles.friend_toolsets(name)
                    tool = "mcp__wxknowledge__lookup"
                    # Hermes exposes resource/prompt operations for the
                    # approved server separately from tools.include.
                    expected = {"todo_list", tool} | {"mcp__wxknowledge__" + op for op in
                        ("get_prompt", "list_prompts", "list_resources", "read_resource")}
                    self.assertEqual(_select_tool_names(pin, None, True), expected)
                    self.assertIn("fixture-126", str(registry.dispatch(tool, {"code": "test"})))
                    self.assertEqual(queries, ["test"])
                    self.profiles.approve_mcp(name, mcp, row["fingerprint"], False)
                    self.assertEqual(self.profiles.friend_toolsets(name), ["todo", "no_mcp"])
                    self.assertEqual(queries, ["test"])
            finally:
                shutdown_all_managers(timeout=5)
                server.should_exit = True
                worker.join(5)

    def test_approved_mcp_reaches_native_scoped_tool_registry(self):
        from agent.runtime_scope import bind_profile_scope
        from hermes_cli.config import atomic_config_replace
        from hermes_constants import hermes_home_key
        from tools.mcp.models import get_runtime_store
        from tools.registry import registry
        from tools.toolsets import _get_platform_tools, _select_tool_names

        name = "wx-mcp"
        server, tool = "wx_test_docs", "mcp__wx_test_docs__search"
        entry = {"url": "https://docs.invalid/mcp"}
        home, cfg = self._candidate({server: entry})
        approved, = self.profiles.permissions(name)["mcp"]
        self.profiles.approve_mcp(name, server, approved["fingerprint"], True)
        scope = hermes_home_key(home)
        with bind_profile_scope(home, hydrate_secrets=False):
            # Use the same overlay as Hermes' lazy registration, with an
            # in-memory synthetic manifest. No client or network connection.
            self.assertIsNone(registry.get_toolset_for_tool(tool))
            registry.register(name=tool, toolset="mcp-" + server, scope=scope, handler=lambda **kw: {},
                              schema={"name": tool, "description": "fixture", "parameters": {"type": "object"}})
            self.addCleanup(registry.deregister, tool, scope=scope)
            registry.register_toolset_alias(server, "mcp-" + server)
            lazy = get_runtime_store().lazy_configs
            with patch.dict(lazy, {(scope, server): entry}):
                pin = self.profiles.friend_toolsets(name)
                override = {"platform_toolsets": {"wechat_native": pin}, "mcp_servers": cfg["mcp_servers"]}
                resolved = _get_platform_tools(override, "wechat_native")
                self.assertEqual(_select_tool_names(sorted(resolved), None, True), {tool, "todo_list"})
                lazy[(scope, server)] = {"url": "https://other.invalid"}
                self.assertEqual(self.profiles.friend_toolsets(name), ["todo", "no_mcp"])
                cfg["mcp_servers"] = {}
                atomic_config_replace(home / "config.yaml", cfg)
                pin = self.profiles.friend_toolsets(name)
                self.assertEqual(pin, ["todo", "no_mcp"])
                self.assertNotIn(tool, _select_tool_names(pin, None, True))
