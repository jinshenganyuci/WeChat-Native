"""Exercise the actual digest-pinned gateway tool boundary, including overlay-only jobs."""
import ast
import os
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch


BROKER = "wechat_group_resources"


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1", "requires isolated Hermes")
class GroupToolOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from contextlib import ExitStack
        from gateway import run_turn, session_execution

        cls.stack = ExitStack()
        cls.addClassCleanup(cls.stack.close)

        def methods(host, rel, marker, wanted):
            # Narrow Docker-Hermes compatibility checks intentionally leave the
            # gateway unmodified. Compile only the generated methods there.
            if marker:
                return {name: next(getattr(value, name) for value in vars(host).values() if isinstance(value, type)
                                   and name in vars(value)) for name in wanted}
            builder = run_path(str(Path(__file__).resolve().parents[1] / "compat" / "cron.py"))
            source = Path(host.__file__).resolve().parents[1]
            tree = ast.parse(builder["_generate"](source, [rel])[rel], filename=rel)
            functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in wanted]
            assert len(functions) == len(wanted) and {node.name for node in functions} == wanted
            future = [node for node in tree.body if isinstance(node, ast.ImportFrom) and node.module == "__future__"]
            tree.body = future + functions
            namespace = vars(host).copy()
            exec(compile(tree, rel, "exec"), namespace)
            return namespace

        resolve_name = "_resolve_enabled_toolsets_for_source"
        if hasattr(run_turn, "_wn_group_turn"):
            namespace = methods(run_turn, "gateway/run_turn.py", True, {resolve_name})
            staged = True
        else:
            namespace = methods(run_turn, "gateway/run_turn.py", False, {"_wn_group_turn", resolve_name})
            cls.stack.enter_context(patch.object(run_turn, "_wn_group_turn", namespace["_wn_group_turn"], create=True))
            staged = False
        cls.resolve = staticmethod(namespace[resolve_name])
        skip_name = "_skip_context_files"
        build_name = "_build_fresh_agent"
        namespace = methods(session_execution, "gateway/session_execution.py", staged, {skip_name, build_name})
        cls.skip_context = staticmethod(namespace[skip_name])
        cls.build = staticmethod(namespace[build_name])

    def setUp(self):
        self.adapter = Mock()
        self.adapter.toolsets_for_source.return_value = [BROKER, "no_mcp"]
        self.runner = NS(_delivery_adapter_for=Mock(return_value=self.adapter))
        self.config = {"platform_toolsets": {"wechat_native": ["terminal"]}}
        self.source = NS(platform=NS(value="wechat_native"), chat_type="group",
                         profile="public-room", thread_id="room-" + "ab" * 12)
        for attr, default, target in (
            ("platform_tools", {BROKER, "terminal", "unexpected-mcp"}, "_get_platform_tools"),
            ("toolset", {BROKER}, "resolve_toolset"),
        ):
            patches = patch(f"tools.toolsets.{target}", return_value=default)
            setattr(self, attr, patches.start())
            self.addCleanup(patches.stop)

    def enabled(self, platform_key="wechat_native"):
        return self.resolve(self.runner, self.config, self.source, platform_key)

    def test_approved_room_returns_only_the_broker_even_with_platform_defaults(self):
        self.assertEqual(self.enabled(), [BROKER])
        self.assertEqual(self.platform_tools.call_args.args[0]["platform_toolsets"]["wechat_native"],
                         [BROKER, "no_mcp"])
        self.assertEqual(self.config["platform_toolsets"]["wechat_native"], ["terminal"])
        self.platform_tools.return_value = {"terminal"}
        self.assertEqual(self.enabled(), [])

    def test_no_approval_and_adapter_errors_do_not_fall_back(self):
        for override in (None, [], [BROKER], [BROKER, "no_mcp", "terminal"], ["no_mcp", BROKER]):
            with self.subTest(override=override):
                self.adapter.toolsets_for_source.return_value = override
                self.assertEqual(self.enabled(), [])
        self.adapter.toolsets_for_source.side_effect = RuntimeError("invalid grant")
        self.assertEqual(self.enabled(), [])
        self.runner._delivery_adapter_for.return_value = None
        self.assertEqual(self.enabled(), [])
        self.platform_tools.assert_not_called()

    def test_room_profile_thread_and_broker_expansion(self):
        for profile in ("default", "Default", " ", None):
            with self.subTest(profile=profile):
                self.source.profile = profile
                self.assertEqual(self.enabled(), [])
        self.source.profile = "public-room"
        for thread in ("room-", "room-short", "room-" + "AB" * 12):
            with self.subTest(thread=thread):
                self.source.thread_id = thread
                self.assertEqual(self.enabled(), [])
        self.source.thread_id = "room-" + "ab" * 12
        self.assertEqual(self.enabled("cli"), [])
        self.toolset.return_value = {BROKER, "terminal"}
        self.assertEqual(self.enabled(), [])
        self.toolset.side_effect = RuntimeError("tool registry changed")
        self.assertEqual(self.enabled(), [])

    def test_friend_owner_and_other_platform_use_the_existing_resolver(self):
        self.platform_tools.return_value = {"existing-tool"}
        for platform, kind, thread in (
            ("wechat_native", "dm", "a" * 24),
            ("wechat_native", "group", "b" * 24),
            ("telegram", "group", self.source.thread_id),
        ):
            with self.subTest(platform=platform, kind=kind):
                self.source.platform.value = platform
                self.source.chat_type = kind
                self.source.thread_id = thread
                self.adapter.toolsets_for_source.return_value = ["existing-tool"]
                self.assertEqual(self.enabled(platform), ["existing-tool"])
                self.assertEqual(self.platform_tools.call_args.args[0]["platform_toolsets"][platform],
                                 ["existing-tool"])
        self.toolset.assert_not_called()

    def test_room_keeps_own_soul_without_launch_prefill_or_context_files(self):
        agent = Mock(return_value=NS())
        prefill = [{"role": "user", "content": "launch sentinel"}]
        self.runner._prefill_messages = prefill
        self.runner._refresh_fallback_model = Mock(return_value=None)
        turn = NS(_runner=self.runner, _ctx=NS(source=self.source, AIAgent=agent,
                                                user_config={}, enabled_toolsets=[], disabled_toolsets=[],
                                                session_id="group-sid", session_key="group-key"))
        for attr in ("user_id", "user_id_alt", "user_name", "chat_id", "chat_name"):
            setattr(self.source, attr, "fixture")

        def build(skip):
            with patch("gateway.run._checkpoint_agent_kwargs", return_value={}):
                self.build(turn, {"model": "fixture", "runtime": {}}, "wechat_native", "local context",
                           5, None, {}, skip)
            return agent.call_args.kwargs

        with patch("gateway.session_policy.policy_for_source", return_value=None):
            skip = self.skip_context(turn, "wechat_native")
            self.assertTrue(skip)
            room = build(skip)
            self.assertIsNone(room["prefill_messages"])
            self.assertTrue(room["skip_context_files"])
            self.assertTrue(room["skip_memory"])
            self.assertTrue(room["load_soul_identity"])
            self.source.thread_id = "a" * 24
            other = build(self.skip_context(turn, "wechat_native"))
            self.assertEqual(other["prefill_messages"], prefill)
            self.assertFalse(other["skip_context_files"])
            self.assertFalse(other["skip_memory"])
