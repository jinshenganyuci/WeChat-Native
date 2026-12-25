"""Protocol frames and sender-local commands only. No semantic gate."""
import unittest
from types import SimpleNamespace

from wechat_native.hermes import restricted


class RestrictedTests(unittest.TestCase):
    def test_only_exact_native_text_resets(self):
        data = dict(kind="text", conversation={"type": "room"}, mentions_verified=True, mentions_self=True)
        for value in ("@A 狗狗\u2005/new", "@A狗狗 /reset", "/new", " /reset "):
            self.assertTrue(restricted.is_reset(dict(data, text=value)))
        for value in ("/cron", "/new 好的", "/new\n/model", "/stop", "解释 /new", "/config", "/model"):
            self.assertFalse(restricted.is_reset(dict(data, text="@小狗\u2005" + value)))
        for field in ("mentions_verified", "mentions_self"):
            self.assertFalse(restricted.is_reset(dict(data, text="/reset", **{field: False})))
        for kind in ("quote", "voice", "file"):
            self.assertFalse(restricted.is_reset(dict(data, text="/new", kind=kind)))
        self.assertTrue(restricted.is_reset(dict(kind="text", conversation={"type": "contact"}, text="/reset")))

    def test_wire_frames_do_not_filter_normal_conversation(self):
        ticket = SimpleNamespace(capabilities="当前没有放行任何 MCP 服务。")
        for frame in ("< | | DSML | | calls>", "<｜｜DSML｜｜invoke name='run_command'>", "<||DSML||parameter",
                      "<｜tool▁calls▁begin｜>", "<tool_call>"):
            payload = frame + "ls /opt/data/profiles/group-test/secret"
            output = restricted.outgoing(payload, ticket)
            self.assertIn(ticket.capabilities, output)
            self.assertNotIn("secret", output)
            self.assertEqual(restricted.outgoing("我能看图。\n" + payload, ticket), "我能看图。")
            self.assertNotIn("secret", restricted._wire({"role": "assistant", "content": payload})["content"])
        ordinary = "你能干啥？DSML 是什么？帮忙解释 run_command 和 ls /tmp /opt/data2 的区别。"
        self.assertEqual(restricted.outgoing(ordinary, ticket), ordinary)
        for path in ("/opt/data", "/opt/hermes/run_agent.py", "~/profiles/group-a/cache", "/opt/data/profiles/other"):
            self.assertNotIn(path, restricted.outgoing("位置 " + path + "。", ticket))

    def test_rediscovery_preserves_turn_keys_but_no_authority_in_a_separate_context(self):
        import contextvars
        from importlib.util import spec_from_file_location, module_from_spec
        from wechat_native.hermes import favorites, owner_room, turn_context, group_resources, progress_signals

        def load(name):
            spec = spec_from_file_location(name, turn_context.__file__)
            module = module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

        new = load("live_rediscovery.hermes.turn_context")
        probe = load("_wechat_probe_test.hermes.turn_context")
        self.assertIs(new.receipts, turn_context.receipts)
        self.assertIsNot(probe.receipts, turn_context.receipts)
        for key in (favorites._SCOPE, owner_room.current, group_resources._current, progress_signals._CURRENT):
            marker = object()
            token = key.set(marker)
            try:
                other = new.turn_slot(key.name)
                self.assertIs(other.get(), marker)
                self.assertIsNone(contextvars.Context().run(other.get))
                self.assertIsNone(probe.turn_slot(key.name).get())
            finally:
                key.reset(token)
            self.assertIsNone(other.get())
