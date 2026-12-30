"""Room profile isolation against the real Hermes loader and scoped tool resolver."""
import ipaddress
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from wechat_native.core.access import AccessError
from wechat_native.hermes.friend_policy import GROUP_TOOL
from wechat_native.hermes.profiles import Profiles, _check_config, _group_model_id


def room_config():
    return {"toolsets": [], "platform_toolsets": {"cli": [], "wechat_native": []},
            "mcp_servers": {}, "wechat_group_mcp": {},
            "auxiliary": {"background_review": {"enabled": False}},
            "vision": {"replay_recent_images": 0},
            "memory": {"memory_enabled": False, "user_profile_enabled": False}}


class GroupPolicyTests(unittest.TestCase):
    def test_config_rejects_foreign_memory_and_auto_plugins_but_never_grants_direct_toolsets(self):
        ok = room_config()
        self.assertEqual(_check_config(ok, group=True), ([], []))
        for item in ("memory", "session_search", "file", "terminal", "web", "vision", "code_execution",
                     "computer_use", "cronjob", "connections", "delegation", "browser", "wechat_send",
                     "wechat_favorites", "private_memory", "company_memory", "yundian_nas", "playwright_vps",
                     "shiyun_quark", "mcp-shiyun_quark", "hermes-cli"):
            for key in ("cli", "wechat_native", "other"):
                pins = {**ok["platform_toolsets"], key: [item]}
                with self.subTest(tool=item, platform=key):
                    self.assertEqual(_check_config(dict(ok, platform_toolsets=pins), group=True), ([], []))
        preferences = dict(ok, platform_toolsets={}, voice={"voice_chat_mode": "auto"},
                           display={"personality": "concise"}, onboarding={"done": True},
                           _left_core_installed=["qqbot"], future_setting=True,
                           vision={"replay_recent_images": 0, "other": True},
                           mcp_servers={"shiyun_uc": {"url": "https://fixture.invalid"}})
        self.assertEqual(_check_config(preferences, candidates=[], group=True), ([], []))
        for unsafe in (
            {"memory": {}},
            {"memory": {"memory_enabled": False}},
            {"memory": dict(ok["memory"], provider="private")},
            {"memory": dict(ok["memory"], memory_enabled=True)},
            {"memory": dict(ok["memory"], user_profile_enabled=True)},
            {"model": {"default": "$" + "{OPENAI_API_KEY}"}},
            {"mcp_servers": {"bad": {"command": "shell"}}},
            {"auxiliary": {}},
            {"auxiliary": {"background_review": {"enabled": True}}},
            {"vision": {}},
            {"vision": {"replay_recent_images": False}},
            {"vision": {"replay_recent_images": 3}},
            {"plugins": {"enabled": ["private_memory"]}},
            {"skills": {"auto_load": ["host"]}},
            {"skills": {"inline_shell": True}},
            {"agent": {"custom_prompt": "owner-only"}},
        ):
            with self.subTest(change=unsafe), self.assertRaises(AccessError):
                _check_config({**ok, **unsafe}, candidates=[], group=True)

    def test_model_change_is_always_an_id_and_never_an_env_variable_or_endpoint(self):
        for candidate in ("fixture-mini", "qwen/qwen3:free", "gemma-3@v1", "m" * 256):
            self.assertEqual(_group_model_id(candidate), candidate)
        for candidate in ("", None, ["model"], "m" * 257, "https://fixture.invalid",
                          "x/../../etc", "x\nbase_url: http://other", "$" + "{MODEL}", "/tmp/x", "x|sh"):
            with self.subTest(model=candidate), self.assertRaises(AccessError):
                _group_model_id(candidate)

    def test_explicit_grants_do_not_enable_native_hermes_servers(self):
        status = [{"name": name, "approved": approved} for name, approved in
                  (("tg_channels", True), ("alist_guest", False), ("shiyun_uc", True))]
        cfg = room_config()
        self.assertEqual(_check_config(cfg, group=True, candidates=status),
                         ([GROUP_TOOL], ["shiyun_uc", "tg_channels"]))
        cfg["agent"] = {"disabled_toolsets": ["tg_channels"]}
        self.assertEqual(_check_config(cfg, group=True, candidates=status), ([GROUP_TOOL], ["shiyun_uc"]))
        cfg["agent"] = {"disabled_toolsets": [GROUP_TOOL]}
        self.assertEqual(_check_config(cfg, group=True, candidates=status), ([], []))


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1", "requires isolated Hermes")
class GroupProfilesTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HERMES_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        import hermes_constants
        from hermes_cli import profiles
        from hermes_cli.config import atomic_config_write

        pin = hermes_constants.get_process_hermes_home()
        hermes_constants.pin_process_hermes_home(self.root)
        self.addCleanup(hermes_constants.pin_process_hermes_home, pin)
        root = patch.object(profiles, "_get_default_hermes_home", return_value=self.root)
        root.start()
        self.addCleanup(root.stop)
        self.profiles = Profiles(self.root, binding={"account_id": "fixture-owner"})
        self.name = "group-public"
        self.host = str(ipaddress.IPv4Address(0x0A030204))
        self.url = f"http://{self.host}:8766/mcp"
        self.uc = {"url": self.url, "headers": {"Authorization": "Bearer $" + "{MCP_SHIYUN_UC_API_KEY}"}}
        self.root_cfg = {"model": {"provider": "openai-api", "default": "fixture-main"},
                         "plugins": {"enabled": ["private"]}, "toolsets": ["terminal"],
                         "mcp_servers": {"shiyun_uc": self.uc, "private_memory": {"command": "private"}},
                         "memory": {"provider": "private"}}
        atomic_config_write(self.root / "config.yaml", self.root_cfg)
        (self.root / "SOUL.md").write_text("owner private instructions")
        env_path = self.root / ".env"
        env_path.write_text("OPENAI_API_KEY=fixture-model\nFAL_KEY=fixture-tool\n"
                            "MCP_SHIYUN_UC_API_KEY=fixture-uc\nMCP_PRIVATE_MEMORY_API_KEY=fixture-private\n"
                            "TELEGRAM_BOT_TOKEN=fixture-channel\n")
        env_path.chmod(0o600)

    def test_warm_prompt_removes_unselected_actions_and_instructions(self):
        from wechat_native.hermes import restricted
        from hermes_cli.config import read_user_config_raw, atomic_config_replace

        name = self.name
        self.profiles.create_group(name)
        agent = SimpleNamespace(_build_api_kwargs=lambda msgs: msgs)
        ticket = SimpleNamespace(profile=name, group=True)
        path = self.profiles.path(name) / "config.yaml"
        raw = read_user_config_raw(path)
        for tools in (["vision","image_gen","web"], ["web"], ["vision"], ["image_gen"], []):
            raw["platform_toolsets"]["cli"] = tools
            atomic_config_replace(path, raw)
            restricted.bind(agent, self.profiles, ticket, [GROUP_TOOL])
            prompt = agent._build_api_kwargs([{"role":"system","content":"stale"}])[0]["content"]
            self.assertNotIn("stale", prompt)
            for action, op in (("vision","vision_analyze"), ("image_gen","image_generate"), ("web","web_search")):
                self.assertEqual(op in prompt, action in tools)
                self.assertEqual(op in ticket.capabilities, action in tools)

    def test_existing_room_gets_defaults_once_and_settings_never_reenable_tools(self):
        from hermes_cli.config import read_user_config_raw, atomic_config_replace
        name = self.name
        identity = self.profiles.create_group(name)
        home = self.profiles.path(name)
        path = home / "config.yaml"
        raw = read_user_config_raw(path)
        raw.pop("wechat_group_actions_version")
        raw["platform_toolsets"]["cli"] = []
        atomic_config_replace(path, raw)
        with self.assertRaises(AccessError):
            self.profiles.seed_room_actions(name, "not-the-id")
        self.assertEqual(read_user_config_raw(path), raw)
        self.profiles.seed_room_actions(name, identity)
        raw = read_user_config_raw(path)
        self.assertEqual(set(raw["platform_toolsets"]["cli"]), {"web","vision","image_gen"})
        for selection in (["web","terminal","memory","session_search"], ["vision"], ["image_gen"], []):
            raw["platform_toolsets"]["cli"] = selection
            atomic_config_replace(path, raw)
            self.profiles.seed_room_actions(name, identity)
            self.assertEqual(self.profiles.group_actions(name), set(selection) & {"web","vision","image_gen"})
            self.assertEqual(read_user_config_raw(path), raw)
        raw["platform_toolsets"]["cli"] = ["web","image_gen","vision"]
        raw["agent"]["disabled_toolsets"] = ["image_gen"]
        atomic_config_replace(path, raw)
        self.assertEqual(self.profiles.group_actions(name), {"web","vision"})
        with patch("wechat_native.hermes.group_actions._provider", side_effect=ValueError):
            self.assertEqual(self.profiles.group_actions(name), {"web"})

    def test_publish_failure_leaves_no_visible_or_partial_profile(self):
        def interrupted(stage, home, error):
            self.assertFalse(home.exists())
            self.assertTrue(stage.name.startswith("."))
            self.assertEqual(stage.stat().st_mode & 0o777, 0o700)
            self.assertTrue((stage / ".wechat-native-id").is_file())
            self.assertIn("报账群", (stage / "profile.yaml").read_text())
            self.assertFalse(list((stage / "plugins").iterdir()) if (stage / "plugins").exists() else [])
            raise OSError("interrupted before publish")

        with patch("hermes_cli.profiles_initialization.publish_staging", side_effect=interrupted):
            with self.assertRaises(OSError):
                self.profiles.create_group(self.name, display="报账群")
        self.assertEqual(list((self.root / "profiles").iterdir()), [])
        self.profiles.create_group(self.name)

    def test_repair_is_bound_to_identity_and_preserves_custom_labels_and_unknown_code(self):
        from hermes_cli.profiles import read_profile_meta

        ident = self.profiles.create_group(self.name, display="自定义中文")
        home = self.profiles.path(self.name)
        path = home / "plugins" / ".install-aborted"
        path.mkdir(parents=True)
        with self.assertRaises(AccessError):
            self.profiles.repair(self.name, "other", "不同名称")
        self.assertTrue(path.is_dir())
        self.profiles.repair(self.name, ident, "不同名称")
        self.assertFalse(path.exists())
        self.assertEqual(read_profile_meta(home)["display_name"], "自定义中文")
        (home / "plugins" / "unknown").mkdir()
        self.profiles.repair(self.name, ident, "仍然保留")
        status = self.profiles.permissions(self.name, group=True)
        self.assertFalse(status["ready"])
        self.assertIn("群智能体", status["message"])
        self.assertNotIn("好友", status["message"])

    def test_new_group_and_friend_are_never_seeded_with_mcp_or_private_tools(self):
        from hermes_cli.config import read_user_config_raw
        from hermes_cli.profile_env import load_env_file
        from tools.memory_tool import get_builtin_memory_store_flags

        from hermes_cli.profiles import read_profile_meta
        self.profiles.create("wx-public", display="小林")
        identity = self.profiles.create_group(self.name, model="fixture-mini", display="报账群")
        self.assertEqual(read_profile_meta(self.profiles.path(self.name))["display_name"], "报账群")
        self.assertEqual(read_profile_meta(self.profiles.path("wx-public"))["display_name"], "小林")
        self.assertEqual(self.profiles.identity(self.name, create=False), identity)
        for profile in ("wx-public", self.name):
            home = self.profiles.path(profile)
            cfg = read_user_config_raw(home / "config.yaml")
            self.assertEqual(cfg.get("mcp_servers", {}), {})
            self.assertEqual(cfg.get("wechat_group_mcp", {}), {})
            self.assertEqual(cfg["platform_toolsets"], {"cli": [] if profile == "wx-public" else ["image_gen", "vision", "web"], "wechat_native": []})
            self.assertNotIn("owner private", (home / "SOUL.md").read_text())
            self.assertEqual((home / ".env").stat().st_mode & 0o777, 0o600)
            expected = {"OPENAI_API_KEY": "fixture-model"}
            if profile == "wx-public":
                expected["FAL_KEY"] = "fixture-tool"
            self.assertEqual(load_env_file(home / ".env"), expected)
            self.assertEqual(get_builtin_memory_store_flags(cfg), (profile == "wx-public",) * 2)
        self.assertFalse(cfg["auxiliary"]["background_review"]["enabled"])
        self.assertEqual(cfg["vision"], {"replay_recent_images": 0})
        self.assertEqual(self.profiles.group_model(self.name), "fixture-mini")
        with self.assertRaises(AccessError):
            self.profiles.check_group("wx-public")
        with self.assertRaises(AccessError):
            self.profiles.check_group("default")

    def test_host_keeps_live_images_but_never_replays_group_history(self):
        from agent.image_replay import replay_for_agent, resolve_replay_recent_images
        from agent.runtime_scope import bind_profile_scope
        from hermes_cli.config import load_config_readonly

        self.profiles.create_group(self.name)
        with bind_profile_scope(self.profiles.path(self.name), hydrate_secrets=False):
            self.assertEqual(resolve_replay_recent_images(load_config_readonly()), 0)
            agent = SimpleNamespace(provider="fixture", model="vision-native", _current_turn_timestamp=1)
            image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,fixture"}}
            history = [{"role": "user", "content": "[screenshot]"},
                       {"role": "user", "content": [image]}]
            with patch("agent.image_replay.replay_recent_images") as replay:
                replay_for_agent(agent, history)
                replay.assert_not_called()
            self.assertEqual(history[1]["content"], [image])

    def test_group_model_update_preserves_native_profile_and_custom_soul(self):
        from hermes_cli.config import read_user_config_raw

        self.profiles.create_group(self.name)
        home = self.profiles.path(self.name)
        path = home / "config.yaml"
        old = read_user_config_raw(path)
        (home / "SOUL.md").write_text("本群的自定义人设")
        self.profiles.set_group_model(self.name, "model-fixture/mini")
        self.assertEqual(self.profiles.group_model(self.name), "model-fixture/mini")
        self.assertEqual(read_user_config_raw(path),
                         {**old, "model": {**old["model"], "default": "model-fixture/mini"}})
        self.assertEqual((home / "SOUL.md").read_text(), "本群的自定义人设")
        self.assertEqual(read_user_config_raw(self.root / "config.yaml"), self.root_cfg)
        with self.assertRaises(AccessError):
            self.profiles.set_group_model(self.name, "bad\ncommand")
        (home / "SOUL.md").unlink()
        (home / "SOUL.md").symlink_to(self.root / "SOUL.md")
        with self.assertRaises(AccessError):
            self.profiles.check_group(self.name)

    def test_only_approved_resources_resolve_and_no_alias_can_widen_them(self):
        from agent.runtime_scope import bind_profile_scope
        from hermes_cli.config import atomic_config_replace, read_user_config_raw
        from hermes_constants import hermes_home_key
        from tools.registry import registry
        from tools.toolsets import _get_platform_tools, _select_tool_names

        self.profiles.create_group(self.name)
        home = self.profiles.path(self.name)
        cfg = read_user_config_raw(home / "config.yaml")
        cfg["wechat_group_mcp"] = {"shiyun_uc": self.uc, "alist_guest": {"url": f"http://{self.host}:5279"},
                                    "yundian_nas": {"url": self.url}}
        atomic_config_replace(home / "config.yaml", cfg)
        with (home / ".env").open("a") as file:
            file.write("MCP_SHIYUN_UC_API_KEY=fixture-uc\n")
        status = self.profiles.permissions(self.name, group=True)
        self.assertTrue(status["ready"], status)
        self.assertNotIn("fixture-uc", repr(status))
        self.assertEqual(self.profiles.group_mcp(self.name), {})
        entries = {item["name"]: item for item in status["mcp"]}
        self.assertFalse(entries["yundian_nas"]["eligible"])
        scope = hermes_home_key(home)
        with bind_profile_scope(home, hydrate_secrets=False):
            self.assertEqual(self.profiles.group_actions(self.name), {"web", "vision", "image_gen"})
            with self.assertRaises(AccessError):  # no registry broker yet
                self.profiles.group_toolsets(self.name)
            self.profiles.approve_mcp(self.name, "shiyun_uc", entries["shiyun_uc"]["fingerprint"], True, group=True)
            self.assertEqual(set(self.profiles.group_mcp(self.name)), {"shiyun_uc"})
            self.assertIsNone(registry.get_toolset_for_tool(GROUP_TOOL))
            registry.register(name=GROUP_TOOL, toolset=GROUP_TOOL, scope=scope, handler=lambda **kw: {},
                              schema={"name": GROUP_TOOL, "description": "fixture", "parameters": {"type": "object"}})
            self.addCleanup(registry.deregister, GROUP_TOOL, scope=scope)
            pin = self.profiles.group_toolsets(self.name)
            self.assertEqual(pin, [GROUP_TOOL, "no_mcp"])
            cfg["platform_toolsets"]["wechat_native"] = pin
            enabled = _get_platform_tools(cfg, "wechat_native")
            self.assertEqual(_select_tool_names(sorted(enabled), None, True), {GROUP_TOOL})
            with patch("tools.toolsets.resolve_toolset", return_value=["terminal"]):
                with self.assertRaises(AccessError):
                    self.profiles.group_toolsets(self.name)
        with self.assertRaises(AccessError):
            self.profiles.group_toolsets(self.name)
        self.profiles.approve_mcp(self.name, "shiyun_uc", entries["shiyun_uc"]["fingerprint"], False, group=True)
        self.assertEqual(self.profiles.group_mcp(self.name), {})

    def test_repeated_key_allowed_only_for_same_endpoint_and_service(self):
        env = {"MCP_SHIYUN_UC_API_KEY": "fixture-uc"}
        self.profiles.validate_group_token("shiyun_uc", self.uc, env)
        for change, value in (({"url": self.url + "/"}, "fixture-uc"), ({}, "fixture-model"),
                              ({}, "fixture-private"), ({}, "fixture-channel")):
            with self.assertRaises(AccessError):
                self.profiles.validate_group_token("shiyun_uc", {**self.uc, **change},
                                                   {"MCP_SHIYUN_UC_API_KEY": value})

    def test_native_tg_service_token_name_is_accepted_at_the_same_origin_only(self):
        from hermes_cli.config import atomic_config_replace

        with (self.root / ".env").open("a") as file:
            file.write("TG_CHANNELS_TOKEN=fixture-tg\n")
        tg = {"url": f"https://{self.host}:18876/mcp",
              "headers": {"Authorization": "Bearer ${TG_CHANNELS_TOKEN}"}}
        raw = {"tg_channels": tg}
        atomic_config_replace(self.root / "config.yaml", {"mcp_servers": raw})
        group = dict(tg, headers={"Authorization": "Bearer ${MCP_TG_CHANNELS_API_KEY}"})
        env = {"MCP_TG_CHANNELS_API_KEY": "fixture-tg"}
        self.profiles.validate_group_token("tg_channels", group, env)
        with self.assertRaises(AccessError):
            self.profiles.validate_group_token("tg_channels", dict(group, url=self.url), env)
        with self.assertRaises(AccessError):
            self.profiles.validate_group_token("shiyun_uc", self.uc, {"MCP_SHIYUN_UC_API_KEY": "fixture-tg"})
