"""Regression against the real Hermes files staged by the optional cron overlay."""
from concurrent.futures import ThreadPoolExecutor
import inspect
from pathlib import Path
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


@unittest.skipUnless(jobs is not None and hasattr(jobs, "_wn_dashboard"), "requires staged Hermes cron overlay")
class CronOverlayTests(unittest.TestCase):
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

    def seal(self, job, *, dashboard=False):
        self.assertEqual(getattr(jobs._jobs_lock_state, "depth", 0), 0)
        job["_wn_delivery"] = "test-marker"

    def create(self, **fields):
        return jobs.create_job(**{"prompt": "test routine", "schedule": "5m", **fields})

    def test_legacy_string_origin_and_other_channel_updates_do_not_bind(self):
        legacy = self.create(origin="legacy metadata", deliver="origin")
        self.assertEqual(jobs.update_job(legacy["id"], {"prompt": "new legacy text"})["origin"],
                         "legacy metadata")
        unrelated = self.create(deliver=["all", "feishu"], failure_deliver="weixin")
        self.assertEqual(jobs.update_job(unrelated["id"], {"prompt": "changed others"})["deliver"],
                         ["all", "feishu"])
        self.verified.assert_not_called()

    def test_phone_verification_is_outside_the_global_write_lock(self):
        job = self.create(deliver="wechat_native:wxid_example")
        unrelated = self.create(deliver="local")

        def other_writer():
            with jobs.use_cron_store(self.home):
                return jobs.update_job(unrelated["id"], {"prompt": "unrelated write succeeded"})

        def verify(candidate, *, dashboard):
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

        def verify(candidate, *, dashboard):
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

        def verify_after_delete(candidate, *, dashboard):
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
        with patch("gateway.session_context.bound_session_env", side_effect=values.get):
            self.assertEqual(self.create()["deliver"], "wechat_native")
            self.assertEqual(self.create(deliver="local")["deliver"], "local")
        self.verified.assert_called_once()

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
        if "_paused_draft" not in inspect.signature(jobs.create_job).parameters:
            self.skipTest("upstream v1.0.4 does not have the Save Paused draft endpoint")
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
            self.assertEqual(result["_wn_delivery"], "test-marker")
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
        if "_paused_draft" not in inspect.signature(jobs.create_job).parameters:
            self.skipTest("upstream v1.0.4 does not have the Save Paused draft endpoint")
        from hermes_cli import web_server_cron as web

        ident = str(uuid4())
        fields = {"prompt": "offline test", "schedule": "5m", "paused": True}

        def other_writer():
            with jobs.use_cron_store(self.home):
                return job_definition.create_paused_draft(ident, deliver="local", **fields)

        def verify(candidate, *, dashboard):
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
