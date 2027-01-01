"""Regression against the real Hermes files staged by the optional cron overlay."""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import inspect
import json
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

try:
    from cron import job_definition, jobs, scheduler_delivery as delivery
except ModuleNotFoundError as exc:
    if exc.name != "cron":
        raise
    jobs = None


def _scheduler_under_test():
    from cron import scheduler, scheduler_prompt

    if hasattr(scheduler, "_base_cron_enabled_toolsets"):
        # Full builds exercise the actual imported scheduler, including its
        # imported prompt function. Never patch or reload a deployed module.
        return scheduler

    # Docker-Hermes' isolated cron check mounts only the cron subset. Use
    # the real generator and both pristine, digest-checked scheduler modules
    # for the two remaining edits. Compile just their affected functions in
    # private copies of the host namespaces to avoid repeating startup effects.
    builder = run_path(str(Path(__file__).resolve().parents[1] / "compat" / "cron.py"))
    source = Path(scheduler.__file__).resolve().parents[1]
    generated = builder["_generate"](source, builder["_SCHEDULER_EDITS"])
    functions = {}
    for name, host, wanted in (
        ("cron/scheduler.py", scheduler,
         {"_base_cron_enabled_toolsets", "_resolve_cron_enabled_toolsets", "run_one_job", "_wn_run_one_job"}),
        ("cron/scheduler_prompt.py", scheduler_prompt, {"_build_job_prompt"}),
    ):
        tree = ast.parse(generated[name], filename=name)
        tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in wanted]
        if {node.name for node in tree.body} != wanted or len(tree.body) != len(wanted):
            raise AssertionError(f"Missing or ambiguous scheduler functions in {name}")
        namespace = vars(host).copy()
        exec(compile(tree, name, "exec"), namespace)
        functions.update({key: namespace[key] for key in wanted})
    return NS(**functions)


@unittest.skipUnless(jobs is not None and hasattr(jobs, "_wn_dashboard"), "requires staged Hermes cron overlay")
class CronOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scheduler = _scheduler_under_test()

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        scope = jobs.use_cron_store(self.home)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        self.verified = Mock(side_effect=self.seal)
        self.registry = patch.object(delivery, "_registry_entry", return_value=NS(
            adapter_factory=NS(bind_native_routine=self.verified)))
        self.registry.start()
        self.addCleanup(self.registry.stop)

    def seal(self, job, *, dashboard=False, updated_fields=None):
        self.assertEqual(getattr(jobs._jobs_lock_state, "depth", 0), 0)
        job["_wn_delivery"] = "test-marker"

    def create(self, **fields):
        return jobs.create_job(**{"prompt": "test routine", "schedule": "5m", **fields})

    def test_gui_and_dashboard_persist_and_refresh_conditional_pushes(self):
        from cron import execution_identity
        from hermes_cli import web_server_cron as web
        from wechat_native import proactive, routines, service

        owner = NS(profiles=NS(root=self.home), phone=NS(
            binding={"account_id": "test"}, members=Mock(return_value={"items": []})))
        contact = {"id": "wxid_friend", "name": "同事", "type": "contact"}
        room = {"id": "room_9@chatroom", "name": "更新群", "type": "room"}
        actor = NS(source="webui", guard=Mock())
        env = {"HERMES_SESSION_PLATFORM": "local", "HERMES_SESSION_CHAT_TYPE": "dm",
               "HERMES_SESSION_PROFILE": "default"}

        def bind(candidate, *, dashboard, updated_fields=None):
            self.assertEqual(getattr(jobs._jobs_lock_state, "depth", 0), 0)
            routines.bind(candidate, dashboard=dashboard, updated_fields=updated_fields)

        self.verified.side_effect = bind
        with (patch.object(web, "_cron_profile_home", side_effect=lambda name: (name, self.home)),
              patch.object(service, "Service", return_value=owner),
              patch.object(proactive, "lookup") as lookup,
              patch.object(routines.dispatch, "owner_id", return_value="wxid_admin"),
              patch.object(routines.dispatch, "require_target"),
              patch.object(routines.dispatch, "authorization_tag", side_effect=lambda _, data:
                           hmac.digest(b"test only", data, hashlib.sha256).hex()),
              patch.object(routines.dispatch, "deliver") as send):
            call = web._call_cron_for_profile
            for when, destination, row in (("in 5m", "local", contact), ("every 5m", "origin", room),
                                           ("every 5m", "inbox", room),
                                           ("every 5m", "telegram:example", contact),
                                           ("in 5m", "wechat_native:" + room["id"], room)):
                with self.subTest(destination=destination):
                    prompt = f"检查 Telegram 频道，有更新时通过微信发给 {row['id']}，无更新时保持静默。"
                    lookup.return_value = [row]
                    actor.words = "定时任务 " + prompt
                    with (patch("gateway.session_context.bound_session_env", side_effect=lambda key: env.get(key, "")),
                          patch.object(proactive, "_context", return_value=(owner, actor))):
                        job = self.create(deliver=destination, prompt=prompt, schedule=when)
                    self.assertFalse(self.verified.call_args.kwargs["dashboard"])
                    grant = "_wn_delivery" if destination.startswith("wechat_native") else "_wn_tools"
                    self.assertIn(grant, job)
                    self.assertNotIn(grant, call("default", "get_job", job["id"]))
                    result = call("default", "update_job", job["id"], {"name": "updated " + destination})
                    self.assertTrue(self.verified.call_args.kwargs["dashboard"])
                    self.assertNotIn(grant, result)
                    updated = jobs.get_job(job["id"])
                    self.assertNotEqual(job[grant], updated[grant])
                    self.assertEqual(updated["schedule"]["kind"], "once" if when.startswith("in ") else "interval")
                    token = execution_identity.enter_cron_execution(updated, "a" * 32, {"source": "builtin"})
                    try:
                        snap = execution_identity._current_cron_execution_job()
                        updated["schedule"]["kind"] = "changed"
                        if grant == "_wn_tools":
                            updated[grant]["scope"] = "changed"
                        with patch.object(proactive, "_context", side_effect=AssertionError("no GUI during fire")):
                            self.assertTrue(routines.owner_authorized(owner, snap))
                            self.assertEqual(routines.authorized_targets(owner, snap),
                                             {row["id"]} if grant == "_wn_delivery" else set())
                            self.assertIsNone(routines.grant(owner, updated))
                            self.assertIn("wechat_send", self.scheduler._resolve_cron_enabled_toolsets(snap, {}))
                            model_prompt = self.scheduler._build_job_prompt(snap)
                        self.assertIn("wechat_send", model_prompt)
                        self.assertIn("mcp__wechat_native__send", model_prompt)
                        self.assertIn("multiple distinct actions", model_prompt)
                        self.assertNotIn("only for its specified recipients", model_prompt)
                        self.assertNotIn("or try to deliver the output yourself", model_prompt)
                        self.assertIn("[SILENT]", model_prompt)
                        self.assertIn("[CRON_FAILURE]", model_prompt)
                        self.assertIn("RECURSION:", model_prompt)
                        self.assertNotIn(snap[grant] if grant == "_wn_delivery" else snap[grant]["tag"], model_prompt)
                        if grant == "_wn_delivery":
                            self.assertIn("Do not send it twice", model_prompt)
                    finally:
                        execution_identity.exit_cron_execution(token)
            # Editing the last native job back to a tool-only push (and vice
            # versa) must not leave both grants or retain the old signature.
            for route, expected, removed in (("local", "_wn_tools", "_wn_delivery"),
                                              (destination, "_wn_delivery", "_wn_tools")):
                public = call("default", "update_job", job["id"], {"deliver": route})
                self.assertFalse({expected, removed} & public.keys())
                stored = jobs.get_job(job["id"])
                self.assertIn(expected, stored)
                self.assertNotIn(removed, stored)
                self.assertTrue(routines.owner_authorized(owner, stored))
                self.assertEqual(routines.authorized_targets(owner, stored),
                                 {room["id"]} if expected == "_wn_delivery" else set())
            send.assert_not_called()

    def test_forged_grants_and_untrusted_platforms_are_not_authorized(self):
        from hermes_cli import web_server_cron as web

        for platform, kind, profile, cron in (("wechat_native", "dm", "other", ""),
                                               ("wechat_native", "group", "other", ""),
                                               ("wechat_native", "group", "default", "true"),
                                               ("local", "dm", "other", ""),
                                               ("local", "dm", "default", "true"),
                                               ("local", "group", "", "")):
            values = {"HERMES_SESSION_PLATFORM": platform, "HERMES_SESSION_CHAT_TYPE": kind,
                      "HERMES_SESSION_PROFILE": profile, "HERMES_CRON_SESSION": cron}
            with patch("gateway.session_context.bound_session_env", side_effect=lambda key: values.get(key, "")):
                job = self.create(deliver="local", prompt="将更新发给微信好友")
                self.assertNotIn("_wn_tools", job)
        with patch.object(web, "_cron_profile_home", return_value=("friend", self.home)):
            web._call_cron_for_profile("friend", "update_job", job["id"], {"prompt": "微信发给同事"})
        for key in ("_wn_tools", "_wn_delivery", "_wn_manual", "_wn_claim"):
            with self.assertRaisesRegex(ValueError, "cannot be updated"):
                jobs.update_job(job["id"], {key: "a" * 64})
        self.verified.assert_not_called()

    def test_local_without_plugin_and_unrelated_cron_settings(self):
        from hermes_cli import web_server_cron as web

        def tools(job, *, dashboard, updated_fields=None):
            self.assertTrue(dashboard)
            self.assertEqual(getattr(jobs._jobs_lock_state, "depth", 0), 0)
            job["_wn_tools"] = {"tag": "a" * 64, "targets": ["wxid_example"]}

        self.verified.side_effect = tools
        with patch.object(web, "_cron_profile_home", return_value=("default", self.home)):
            call = web._call_cron_for_profile
            draft_id = str(uuid4())
            kwargs = dict(prompt="检查 Telegram，有更新时通过微信发给 wxid_example",
                          deliver="local", schedule="every 10m", paused=True)
            created = call("default", "create_paused_draft", draft_id, **kwargs)
            self.assertNotIn("_wn_tools", created)
            self.assertEqual(call("default", "create_paused_draft", draft_id, **kwargs)["id"], created["id"])
            self.verified.assert_called_once()
            self.verified.reset_mock()
        previous = jobs.get_job(created["id"])
        self.assertIn("_wn_tools", previous)

        with (patch.object(web, "_cron_profile_home", return_value=("default", self.home)),
              patch.object(delivery, "_registry_entry", return_value=None)):
            self.assertIn("or try to deliver the output yourself", self.scheduler._build_job_prompt(previous))
            self.assertEqual(self.scheduler._resolve_cron_enabled_toolsets(
                {**previous, "enabled_toolsets": ["web", "no_mcp"]}, {}), ["web"])
            call("default", "update_job", previous["id"], {"prompt": "local report"})
            self.assertNotIn("_wn_tools", jobs.get_job(previous["id"]))
            result = call("default", "create_job", prompt="normal task", schedule="5m", paused=True)
            self.assertNotIn("_wn_tools", result)
            self.assertEqual(call("default", "update_job", result["id"], {"prompt": "test"})["prompt"], "test")
            self.assertIn("or try to deliver the output yourself", self.scheduler._build_job_prompt(result))
            with self.assertRaisesRegex(ValueError, "connected administrator profile"):
                call("default", "update_job", result["id"], {"deliver": "wechat_native"})
            self.assertEqual(jobs.get_job(result["id"])["deliver"], "local")
        self.verified.assert_not_called()

    def test_tool_visibility_respects_empty_and_disabled_policies_and_mcp_scope(self):
        resolve = self.scheduler._resolve_cron_enabled_toolsets
        grant = {"_wn_tools": {"targets": ["wxid_friend"], "tag": "a" * 64}}
        explicit = {"enabled_toolsets": ["web", "mcp-telegram"]}
        cfg = {"mcp_servers": {"telegram": {}, "other": {}}}
        with patch("tools.toolsets.enabled_mcp_server_names", return_value={"telegram", "other"}):
            self.assertEqual(resolve(explicit, cfg), ["web", "mcp-telegram"])
            self.assertEqual(resolve({**explicit, **grant}, cfg), ["web", "mcp-telegram", "wechat_send"])
            self.assertEqual(resolve({**grant, "enabled_toolsets": []}, cfg), [])
            self.assertEqual(resolve({**grant, "enabled_toolsets": ["web", "no_mcp"]}, cfg),
                             ["web", "wechat_send"])
            self.assertEqual(resolve({**grant, **explicit}, {**cfg, "agent": {"disabled_toolsets": ["wechat_send"]}}),
                             ["web", "mcp-telegram"])
        with patch("tools.toolsets._get_platform_tools", return_value=set()):
            self.assertEqual(resolve(grant, {}), ["wechat_send"])
            self.assertEqual(resolve({}, {}), [])
        # Prompt construction must follow the same explicit opt-outs as tool discovery.
        with patch("cron.scheduler.load_config_readonly", return_value={}):
            prompt = self.scheduler._build_job_prompt({**grant, "id": "a" * 12, "prompt": "test",
                                                       "enabled_toolsets": []})
            self.assertNotIn("wechat_send", prompt)
        with patch("cron.scheduler.load_config_readonly", return_value={"agent": {"disabled_toolsets": ["wechat_send"]}}):
            prompt = self.scheduler._build_job_prompt({**grant, "id": "b" * 12, "prompt": "test"})
            self.assertNotIn("wechat_send", prompt)

    def test_legacy_string_origin_and_other_channel_updates_do_not_bind(self):
        legacy = self.create(origin="legacy metadata", deliver="origin")
        self.assertEqual(jobs.update_job(legacy["id"], {"prompt": "new legacy text"})["origin"],
                         "legacy metadata")
        unrelated = self.create(deliver=["all", "feishu"], failure_deliver="weixin")
        self.assertEqual(jobs.update_job(unrelated["id"], {"prompt": "changed others"})["deliver"],
                         ["all", "feishu"])
        self.verified.assert_not_called()

    def test_model_scheduler_rejects_children_isolated_profiles_and_background_workers(self):
        from tools import cronjob_tools as tools
        from cron import execution_identity
        from gateway import session_context, session_cron

        env = {"HERMES_SESSION_PLATFORM": "wechat_native", "HERMES_SESSION_CHAT_TYPE": "dm"}
        with (patch.object(session_context, "bound_session_env", side_effect=lambda key: env.get(key, "")),
              patch.object(tools, "cronjob", return_value="native") as call):
            for profile in ("wx-1", "group-1"):
                with patch.dict(env, HERMES_SESSION_PROFILE=profile):
                    self.assertFalse(json.loads(tools._cronjob_handler({"action": "list"}))["success"])
            for obj, method in ((jobs, "_wn_nested_manual"), (execution_identity, "current_cron_execution"),
                                (session_cron, "current_execution")):
                with patch.object(obj, method, return_value=True):
                    self.assertFalse(json.loads(tools._cronjob_handler({"action": "create"}))["success"])
            with patch.dict(env, HERMES_SESSION_PLATFORM="", HERMES_CRON_SESSION="1"):
                self.assertFalse(json.loads(tools._cronjob_handler({"action": "resume"}))["success"])
            token = jobs._wn_fire.set({})
            try:
                self.assertFalse(json.loads(tools._cronjob_handler({"action": "update"}))["success"])
            finally:
                jobs._wn_fire.reset(token)
            call.assert_not_called()
            with patch.dict(env, HERMES_SESSION_PLATFORM="local"):
                self.assertEqual(tools._cronjob_handler({"action": "resume"}), "native")
                self.assertTrue(call.call_args.kwargs["approve"])

    def test_schedule_edit_retains_input_and_concurrency_checks_and_web_card(self):
        from tools import cronjob_consent as consent

        job = self.create(deliver="wechat_native:wxid_example")
        updates = {"prompt": "changed"}
        after = consent.merged_edit(job, updates)
        env = {"HERMES_SESSION_PLATFORM": "local", "HERMES_SESSION_CHAT_TYPE": "dm"}
        with (patch("gateway.session_context.bound_session_env", side_effect=lambda k: env.get(k, "")),
              patch.object(jobs, "_wn_binder", return_value=Mock(return_value=True)) as binder,
              patch.object(consent, "ask_card", return_value=None) as ask):
            consent.approve_job_edit(job, after, updates)
            self.assertEqual(ask.call_args.kwargs["kind"], "schedule_edit")
            env.update(HERMES_SESSION_PLATFORM="wechat_native", HERMES_SESSION_CHAT_TYPE="group")
            consent.approve_job_edit(job, after, updates)
            self.assertEqual(ask.call_count, 2)
            binder.assert_not_called()
            env.update(HERMES_SESSION_CHAT_TYPE="dm")
            _, inputs = consent.approve_job_edit(job, after, updates)
            self.assertIsNotNone(inputs)
            self.assertEqual(ask.call_count, 2)
            with (jobs._jobs_lock(), patch.object(consent, "changed_since_card", return_value="changed script")):
                self.assertEqual(consent.save_edit(job, updates, asked=True, shown_inputs=inputs),
                                 (None, "changed script"))
            with jobs._jobs_lock():
                saved, error = consent.save_edit(dict(job, _wn_delivery="old"), updates, asked=True)
                self.assertIsNone(saved)
                self.assertIn("授权", error)
            self.assertEqual(jobs.get_job(job["id"])["prompt"], job["prompt"])

    def test_real_manage_interface_releases_consent_lock_before_phone_lookup(self):
        from tools.cronjob_tools import cronjob

        job = self.create(deliver="wechat_native:wxid_example")
        self.verified.reset_mock()
        result = json.loads(cronjob("update", job_id=job["id"], prompt="edited via cronjob_manage"))
        self.assertTrue(result.get("success"), result)
        self.verified.assert_called_once()
        self.assertEqual(jobs.get_job(job["id"])["prompt"], "edited via cronjob_manage")

        def racing_edit(candidate, **kw):
            self.seal(candidate, **kw)
            jobs.update_job(job["id"], {"last_delivery_error": "concurrent"})

        self.verified.side_effect = racing_edit
        conflict = json.loads(cronjob("update", job_id=job["id"], prompt="stale"))
        self.assertFalse(conflict["success"])
        self.assertIn("changed while verifying", str(conflict))
        self.assertEqual(jobs.get_job(job["id"])["prompt"], "edited via cronjob_manage")
        self.assertEqual(jobs.get_job(job["id"])["last_delivery_error"], "concurrent")

    def test_phone_verification_is_outside_the_global_write_lock(self):
        job = self.create(deliver="wechat_native:wxid_example")
        unrelated = self.create(deliver="local")

        def other_writer():
            with jobs.use_cron_store(self.home):
                return jobs.update_job(unrelated["id"], {"prompt": "unrelated write succeeded"})

        def verify(candidate, *, dashboard, updated_fields=None):
            self.seal(candidate, dashboard=dashboard)
            self.assertEqual(pool.submit(other_writer).result(timeout=3)["prompt"], "unrelated write succeeded")

        with ThreadPoolExecutor(max_workers=1) as pool:
            self.verified.side_effect = verify
            saved = jobs.update_job(job["id"], {"prompt": "updated text"})
        self.assertEqual(saved["prompt"], "updated text")
        self.assertEqual(saved["_wn_delivery"], "test-marker")
        self.assertEqual(jobs.get_job(unrelated["id"])["prompt"], "unrelated write succeeded")

    def test_stale_proposal_does_not_overwrite_a_concurrent_update_or_deletion(self):
        job = self.create(deliver="wechat_native:wxid_example")

        def verify(candidate, *, dashboard, updated_fields=None):
            self.seal(candidate, dashboard=dashboard)
            # Simulate an intervening writer while the phone blocks. This runtime
            # change itself must not re-confirm the destination.
            jobs.update_job(job["id"], {"last_delivery_error": "new receipt"})

        self.verified.side_effect = verify
        with self.assertRaisesRegex(ValueError, "changed while verifying"):
            jobs.update_job(job["id"], {"prompt": "stale edited text"})
        saved = jobs.get_job(job["id"])
        self.assertEqual(saved["prompt"], job["prompt"])
        self.assertEqual(saved["last_delivery_error"], "new receipt")

        def verify_after_delete(candidate, *, dashboard, updated_fields=None):
            self.seal(candidate, dashboard=dashboard)
            self.assertTrue(jobs.remove_job(job["id"]))

        self.verified.side_effect = verify_after_delete
        with self.assertRaisesRegex(ValueError, "removed while verifying"):
            jobs.update_job(job["id"], {"prompt": "removed edited text"})
        self.assertIsNone(jobs.get_job(job["id"]))

    def test_runtime_writes_preserve_authorization_without_verification(self):
        job = self.create(deliver="wechat_native")
        self.verified.reset_mock()
        paused = jobs.pause_job(job["id"])
        self.assertEqual(paused["_wn_delivery"], "test-marker")
        self.assertEqual(jobs.resume_job(job["id"])["_wn_delivery"], "test-marker")
        self.assertNotIn("_wn_delivery", jobs.update_job(job["id"], {"deliver": "local"}))
        self.verified.assert_not_called()

    def test_owned_wechat_turn_uses_bound_session_context(self):
        values = {"HERMES_SESSION_PLATFORM": "wechat_native", "HERMES_SESSION_CHAT_TYPE": "dm"}
        with patch("gateway.session_context.bound_session_env", side_effect=lambda key: values.get(key, "")):
            self.assertEqual(self.create()["deliver"], "wechat_native")
            self.assertEqual(self.create(deliver="local")["deliver"], "local")
        self.assertEqual(self.verified.call_count, 2)

    def test_group_turn_persists_signed_room_and_preserves_it_across_dashboard_edits(self):
        from hermes_cli import web_server_cron as web
        from wechat_native import proactive, routines, service

        owner = NS(profiles=NS(root=self.home), phone=NS(binding={"account_id": "test"}))
        self.verified.side_effect = routines.bind
        room = "123@chatroom"
        actor = NS(source="owner_room", room_id=room, guard=Mock())
        env = {"HERMES_SESSION_PLATFORM": "wechat_native", "HERMES_SESSION_CHAT_TYPE": "group",
               "HERMES_SESSION_PROFILE": "default", "HERMES_SESSION_CHAT_ID": "untrusted@chatroom"}
        origin = {"platform": "wechat_native", "chat_id": "untrusted@chatroom", "thread_id": "untrusted"}
        with (patch.object(web, "_cron_profile_home", return_value=("default", self.home)),
              patch.object(service, "Service", return_value=owner),
              patch.object(proactive, "lookup", side_effect=AssertionError("room not saved as a contact")),
              patch.object(routines.dispatch, "owner_id", return_value="wxid_admin"),
              patch.object(routines.dispatch, "require_target"),
              patch.object(routines.dispatch, "authorization_tag", side_effect=lambda _, data:
                           hmac.digest(b"test only", data, hashlib.sha256).hex())):
            with (patch("gateway.session_context.bound_session_env", side_effect=lambda key: env.get(key, "")),
                  patch.object(proactive, "_context", return_value=(owner, actor))):
                for dest in (None, "origin", "wechat_native:current_room", "wechat_native:" + room, "local"):
                    with self.subTest(destination=dest):
                        job = self.create(deliver=dest, schedule="every 10m", origin=origin if dest else None)
                        saved = jobs.get_job(job["id"])
                        key = "_wn_tools" if dest == "local" else "_wn_delivery"
                        self.assertEqual(saved["deliver"], "local" if dest == "local" else "wechat_native:" + room)
                        self.assertEqual(routines.grant(owner, saved).room_id, room)
                        self.assertTrue(jobs._wn_has_grant(saved))
                        self.assertIn("wechat_send", self.scheduler._resolve_cron_enabled_toolsets(saved, {}))
                        self.assertNotIn(saved[key]["tag"], self.scheduler._build_job_prompt(saved))
                        snap = delivery._snapshot_delivery_job(saved)
                        saved[key]["room_id"] = "changed@chatroom"
                        self.assertIsNone(routines.grant(owner, saved))
                        self.assertEqual(routines.grant(owner, snap).room_id, room)
            with patch.object(proactive, "_context", side_effect=proactive.Invalid("no verified turn")):
                for saved in jobs.load_jobs():
                    with self.assertRaises(ValueError):
                        jobs.update_job(saved["id"], {"deliver": "local", "prompt": "changed"})
                    self.assertEqual(jobs.get_job(saved["id"])["deliver"], saved["deliver"])
            for destination in ("wechat_native:" + room, "local"):
                public = web._call_cron_for_profile("default", "update_job", job["id"], {"deliver": destination})
                self.assertFalse({"_wn_delivery", "_wn_tools"} & public.keys())
                self.assertEqual(routines.grant(owner, jobs.get_job(job["id"])).room_id, room)
            actor.room_id = "999@chatroom"
            with (patch("gateway.session_context.bound_session_env", side_effect=lambda key: env.get(key, "")),
                  patch.object(proactive, "_context", return_value=(owner, actor))):
                same = jobs.update_job(job["id"], {"name": "rename in the second room"})
                self.assertEqual(routines.grant(owner, same).room_id, room)
                changed = jobs.update_job(job["id"], {"deliver": "wechat_native:current_room"})
                self.assertEqual(changed["deliver"], "wechat_native:" + actor.room_id)
                self.assertEqual(routines.grant(owner, changed).room_id, actor.room_id)

    def test_manual_context_is_bound_before_async_handoff_and_consumed_once(self):
        from hermes_cli import web_server_cron as web
        from wechat_native import proactive, routines, service

        owner = NS(profiles=NS(root=self.home), phone=NS(binding={"account_id": "test"}))
        actor = NS(source="webui", guard=Mock())
        adapter = NS(bind_native_routine=routines.bind, manual_native_routine=routines.manual_signer,
                     isolate_native_routine=routines.isolate_execution)
        with (patch.object(web, "_cron_profile_home", return_value=("default", self.home)),
              patch.object(delivery, "_registry_entry", return_value=NS(adapter_factory=adapter)),
              patch.object(service, "Service", return_value=owner),
              patch.object(routines.dispatch, "owner_id", return_value="wxid_admin"),
              patch.object(routines.dispatch, "authorization_tag", side_effect=lambda _, data:
                           hmac.digest(b"test only", data, hashlib.sha256).hex()),
              patch.object(proactive, "_context", return_value=(owner, actor)) as context):
            job = self.create(deliver="wechat_native:owner", schedule="every 2h")
            jid = job["id"]
            # trigger_job and claim_job_for_fire are separate native manual-run paths.
            for direct in (False, True):
                with self.subTest(direct=direct):
                    prompt = "附本周报表" if direct else "带上本周数据"
                    if direct:
                        snapshot = jobs.claim_job_for_fire(jid, manual=True, return_job=True)
                        self.assertIn("_wn_claim", snapshot)
                        self.assertNotIn("_wn_claim", jobs.get_job(jid))
                        snapshot["execution_id"] = "e" * 32
                        context.side_effect = AssertionError("turn already ended")
                        jobs._wn_direct_prompt(snapshot, prompt)
                        self.assertNotIn("_wn_claim", snapshot)
                        context.side_effect = None
                    else:
                        snapshot = jobs.trigger_job(jid, extra_prompt=prompt)
                    stored = jobs.get_job(jid)
                    self.assertEqual(stored["manual_run_prompt"], prompt)
                    self.assertNotIn("_wn_manual", web._call_cron_for_profile("default", "get_job", jid))
                    self.assertTrue(routines.grant(owner, delivery._snapshot_delivery_job(stored)))
                    self.assertIsNone(routines.grant(owner, {**stored, "manual_run_prompt": "changed"}))
                    jobs.mark_job_run(jid, True)
                    final = jobs.get_job(jid)
                    self.assertFalse({"_wn_manual", "manual_run_at", "manual_run_prompt"} & final.keys())
                    self.assertEqual(routines.grant(owner, final), routines.grant(owner, snapshot))
            context.side_effect = proactive.Invalid("unverified")
            with self.assertRaises(ValueError):
                jobs.trigger_job(jid, extra_prompt="untrusted")
            self.assertEqual(jobs.get_job(jid), final)
            with patch.object(jobs, "_wn_nested_manual", return_value=True):
                for extra in (None, "untrusted"):
                    with self.assertRaisesRegex(ValueError, "不能手动触发"):
                        jobs.trigger_job(jid, extra_prompt=extra)
                self.assertFalse(jobs.claim_job_for_fire(jid, manual=True, return_job=True))
                self.assertEqual(jobs.get_job(jid), final)
            snapshot = jobs.claim_job_for_fire(jid, manual=True, return_job=True)
            self.assertNotIn("_wn_claim", snapshot)
            run_one_job = self.scheduler.run_one_job
            launch = Mock(side_effect=AssertionError("unverified prompt reached worker"))
            crash = Mock(side_effect=AssertionError("rejected prompt triggered a failure notification"))
            with patch.dict(run_one_job.__globals__, {"_launch_external_cron_worker": launch,
                                                       "_deliver_crash_failure": crash}):
                self.assertFalse(run_one_job(snapshot, extra_prompt="untrusted"))
            launch.assert_not_called()
            crash.assert_not_called()
            self.assertEqual(jobs.get_job(jid), final)
            from wechat_native.compat import native
            with patch.dict(vars(native), {"in_delegated_child": lambda **_: True}):
                snapshot = jobs.claim_job_for_fire(jid, manual=True, return_job=True)
                process = Mock(side_effect=AssertionError("a delegated child started the job"))
                with patch.dict(run_one_job.__globals__, {"_wn_run_one_job": process}):
                    self.assertFalse(run_one_job(snapshot))
                process.assert_not_called()
            self.assertEqual(jobs.get_job(jid), final)

    def test_cron_fire_masks_inherited_chat_tickets_and_restores_them(self):
        from wechat_native.hermes import favorites, owner_room, routines

        room_token = owner_room.current.set(object())
        self.addCleanup(owner_room.current.reset, room_token)
        dm_token = favorites._SCOPE.set(object())
        self.addCleanup(favorites._SCOPE.reset, dm_token)
        inherited = (owner_room.current.get(), favorites._SCOPE.get())
        snapshot = {"_wn_tools": {"scope": "owner"}, "id": "a" * 12}
        isolate = NS(isolate_native_routine=routines.isolate_execution)
        run_one_job = self.scheduler.run_one_job

        def fire(job, **_):
            self.assertIs(job, snapshot)
            self.assertIsNone(owner_room.current.get())
            self.assertIsNone(favorites._SCOPE.get())
            return True

        with (patch.object(delivery, "_registry_entry", return_value=NS(adapter_factory=isolate)),
              patch.dict(run_one_job.__globals__, {"_wn_run_one_job": Mock(side_effect=fire)})):
            self.assertTrue(run_one_job(snapshot))
        self.assertEqual(inherited, (owner_room.current.get(), favorites._SCOPE.get()))

    def test_explicit_all_includes_owner_after_binding_but_unsigned_broadcast_does_not(self):
        from hermes_cli import web_server_cron as web
        from wechat_native import routines, service

        owner = NS(profiles=NS(root=self.home), phone=NS(binding={"account_id": "test"}))
        self.verified.side_effect = routines.bind
        with (patch.object(web, "_cron_profile_home", return_value=("default", self.home)),
              patch.object(service, "Service", return_value=owner),
              patch.object(routines.dispatch, "owner_id", return_value="wxid_admin"),
              patch.object(routines.dispatch, "authorization_tag", side_effect=lambda _, data:
                           hmac.digest(b"test only", data, hashlib.sha256).hex())):
            saved = web._call_cron_for_profile("default", "create_job", prompt="report", schedule="every 1h",
                                               deliver="all", failure_deliver="all")
            self.assertEqual(saved["deliver"], "all,wechat_native:owner")
            self.assertEqual(saved["failure_deliver"], "all,wechat_native:owner")
            self.assertEqual(routines.authorized_targets(owner, jobs.get_job(saved["id"])), {"wxid_admin"})
            updated = web._call_cron_for_profile("default", "update_job", saved["id"], {"name": "new name"})
            self.assertEqual(updated["deliver"], saved["deliver"])
            self.assertEqual(self.create(deliver="all")["deliver"], "all")

    def test_forged_wechat_environments_cannot_sign_or_select_a_room(self):
        from wechat_native import proactive, routines

        self.verified.side_effect = routines.bind
        values = {"HERMES_SESSION_PLATFORM": "wechat_native", "HERMES_SESSION_CHAT_ID": "fake@chatroom"}
        with (patch("gateway.session_context.bound_session_env", side_effect=lambda key: values.get(key, "")),
              patch.object(proactive, "_context", side_effect=proactive.Invalid("not a verified owner"))):
            for kind in ("dm", "group"):
                values["HERMES_SESSION_CHAT_TYPE"] = kind
                local = self.create(deliver="local")
                self.assertFalse({"_wn_tools", "_wn_delivery"} & local.keys())
                for dest in (None, "origin", "wechat_native:current_room", "wechat_native:filehelper"):
                    with self.subTest(kind=kind, dest=dest), self.assertRaises(ValueError):
                        self.create(deliver=dest)
        self.assertEqual(len(jobs.load_jobs()), 2)

    def test_owned_mcp_schedule_persists_before_any_gateway_or_dashboard_session(self):
        from wechat_native import proactive, routines

        owner = NS(root=self.home, profiles=NS(root=self.home), phone=NS(binding={"account_id": "test"}))
        actor = proactive.Actor("mcp", "wxid_admin", "stdio", "turn", owner.phone.binding, lambda: True)
        with (patch.object(proactive, "_context", side_effect=AssertionError("no live GUI")),
              patch.object(routines.dispatch, "owner_id", return_value=actor.owner),
              patch.object(routines.dispatch, "authorization_tag", side_effect=lambda _, data:
                           hmac.digest(b"test only", data, hashlib.sha256).hex()),
              patch.object(delivery, "_registry_entry", return_value=None),
              patch("cron.scheduler_provider.effective_cron_scheduler") as provider):
            body = {"choices": [], "spec": {"prompt": "整理频道更新", "schedule": "every 5m"}}
            created = routines.create_direct(owner, actor, body, actor.turn)
            saved = jobs.get_job(created["id"])
            self.assertEqual(saved["deliver"], "local")
            self.assertTrue(routines.owner_authorized(owner, saved))
            provider.return_value.register_job.assert_called_once()
            self.assertIsNone(jobs._wn_request_binding.get())

            # A scheduler can fail after persistence. Never duplicate the saved
            # task or report a successful registration on a retry.
            provider.return_value.register_job.side_effect = RuntimeError("provider offline")
            request = {**body, "request_id": "second"}
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "已保存.*调度器注册"):
                    routines.create_direct(owner, actor, request, actor.turn)
                self.assertIsNone(jobs._wn_request_binding.get())
            self.assertEqual(len(jobs.load_jobs()), 2)
            self.assertEqual(provider.return_value.register_job.call_count, 2)
            self.assertNotIn("_wn_tools", self.create(deliver="local"))
        self.verified.assert_not_called()

    def test_all_and_missing_origin_keep_existing_homes_and_never_include_wechat(self):
        homes = {"wechat_native": "owner", "feishu": "test-feishu", "weixin": "test-weixin"}
        with (patch.object(delivery, "_iter_home_target_platforms", side_effect=lambda: iter(homes)),
              patch.object(delivery, "_get_home_target_chat_id", side_effect=homes.get),
              patch.object(delivery, "_get_home_target_thread_id", return_value=None),
              patch.object(delivery, "_resolve_home_env_var", side_effect=lambda name: name),
              patch.object(delivery._unloaded, "moved_platform_hint", return_value=""),
              patch.object(delivery._unloaded, "_unloaded_home_platforms", return_value=["wechat_native"]),
              patch("gateway.config.load_gateway_config", return_value=NS(
                  get_connected_platforms=lambda: [NS(value=k) for k in homes]))):
            skipped = []
            resolve = delivery._resolve_delivery_targets
            self.assertEqual([t["platform"] for t in resolve({"deliver": "all"}, skipped=skipped)],
                             ["feishu", "weixin"])
            self.assertEqual([t["platform"] for t in resolve({"deliver": "origin", "origin": "legacy"}, skipped=skipped)],
                             ["feishu"])
            self.assertEqual([t["platform"] for t in resolve({"deliver": "local", "failure_deliver": "all"},
                                                              for_failure=True, skipped=skipped)],
                             ["feishu", "weixin"])
            self.assertEqual([t["platform"] for t in resolve({"deliver": "all,wechat_native"}, skipped=skipped)],
                             ["feishu", "weixin", "wechat_native"])
            self.assertEqual(skipped, [])
            by_name = {row["id"]: row for row in delivery.cron_delivery_targets()}
            self.assertTrue(by_name["wechat_native"]["home_target_set"])

    def test_unknown_is_recorded_once_without_any_fallback(self):
        target = {"platform": "wechat_native", "chat_id": "owner", "thread_id": None}
        adapter = NS(deliver_native_routine=Mock(return_value="unknown"))
        context = NS(platform_name="wechat_native", runtime_adapter=adapter, live_adapter_ready=True)
        with (patch.object(delivery, "_resolve_delivery_targets", return_value=[target]),
              patch.object(delivery, "_prepare_target_delivery", return_value=context),
              patch.object(delivery, "_deliver_standalone") as standalone,
              patch.object(delivery, "_deliver_via_live_adapter") as generic,
              patch.object(delivery, "_record_delivery_verification") as record,
              patch.object(delivery._sched, "load_config", return_value={}),
              patch("gateway.config.load_gateway_config", return_value=NS())):
            result = delivery._deliver_result({"id": "a" * 12, "wrap_response": False}, "test output", adapters={})
        self.assertEqual(result, "WeChat Native delivery unknown")
        adapter.deliver_native_routine.assert_called_once()
        record.assert_called_once()
        self.assertEqual(record.call_args.args[1], ["wechat_native"])
        standalone.assert_not_called()
        generic.assert_not_called()

    def test_webui_authorizes_only_the_default_profile_and_resets_on_error(self):
        from hermes_cli import web_server_cron as web

        job = self.create(deliver="wechat_native")
        self.verified.reset_mock()
        with patch.object(web, "_cron_profile_home", side_effect=lambda name: (name, self.home)):
            self.verified.side_effect = ValueError("test marker rejection")
            with self.assertRaisesRegex(ValueError, "test marker rejection"):
                web._call_cron_for_profile("default", "update_job", job["id"], {"prompt": "changed"})
            self.assertTrue(self.verified.call_args.kwargs["dashboard"])
            self.assertFalse(jobs._wn_dashboard.get())
            with self.assertRaisesRegex(ValueError, "test marker rejection"):
                web._call_cron_for_profile("friend", "update_job", job["id"], {"prompt": "changed"})
            self.assertFalse(self.verified.call_args.kwargs["dashboard"])
            self.assertFalse(jobs._wn_dashboard.get())

    def test_save_paused_preserves_replay_and_tombstone_without_phone(self):
        self.assertIn("_paused_draft", inspect.signature(jobs.create_job).parameters)
        from hermes_cli import web_server_cron as web

        ident = str(uuid4())
        fields = {"prompt": "offline test", "schedule": "5m", "paused": True,
                  "deliver": "wechat_native:wxid_example"}
        with patch.object(web, "_cron_profile_home", return_value=("default", self.home)):
            def save(**changes):
                return web._call_cron_for_profile("default", "create_paused_draft", ident, **{**fields, **changes})

            result = save()
            self.assertEqual(result["state"], "paused")
            self.assertEqual(result["paused_draft"]["id"], ident)
            self.assertNotIn("_wn_delivery", result)
            self.assertEqual(jobs.get_job(result["id"])["_wn_delivery"], "test-marker")
            self.assertTrue(self.verified.call_args.kwargs["dashboard"])
            self.verified.side_effect = AssertionError("replay attempted to contact the phone")
            self.assertEqual(save()["id"], result["id"])
            with self.assertRaises(job_definition.PausedDraftConflict):
                save(prompt="conflicting replay")
            self.assertTrue(jobs.remove_job(result["id"]))
            with self.assertRaises(job_definition.PausedDraftConflict):
                save()
        self.verified.assert_called_once()
        self.assertFalse(jobs._wn_dashboard.get())

    def test_save_paused_rechecks_receipt_after_an_unlocked_phone_lookup(self):
        self.assertIn("_paused_draft", inspect.signature(jobs.create_job).parameters)
        from hermes_cli import web_server_cron as web

        ident = str(uuid4())
        fields = {"prompt": "offline test", "schedule": "5m", "paused": True}

        def other_writer():
            with jobs.use_cron_store(self.home):
                return job_definition.create_paused_draft(ident, deliver="local", **fields)

        def verify(candidate, *, dashboard, updated_fields=None):
            self.seal(candidate, dashboard=dashboard)
            self.assertEqual(pool.submit(other_writer).result(timeout=3)["deliver"], "local")

        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch.object(web, "_cron_profile_home", return_value=("default", self.home))):
            self.verified.side_effect = verify
            with self.assertRaises(job_definition.PausedDraftConflict):
                web._call_cron_for_profile("default", "create_paused_draft", ident,
                                           deliver="wechat_native:wxid_example", **fields)
        [stored] = jobs.load_jobs()
        self.assertEqual(stored["deliver"], "local")
        self.assertNotIn("_wn_delivery", stored)


if __name__ == "__main__":
    unittest.main()
