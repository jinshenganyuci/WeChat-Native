"""Default project placement against Hermes' native project store and gateway."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(os.environ.get("WECHAT_NATIVE_TEST_HERMES") == "1", "requires the offline Hermes image")
class ProjectTests(unittest.TestCase):
    def setUp(self):
        from hermes_cli import projects_db
        from wechat_native import projects

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.db, self.projects = projects_db, projects
        self.scope = {"profile": "default"} if hasattr(projects_db, "shared_projects_root") else {}

    def connect(self):
        return self.db.connect_closing(self.home / "projects.db", **self.scope)

    def test_concurrent_first_chats_share_a_folderless_project(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = set(pool.map(self.projects._project_id, [self.home] * 8))
        with self.connect() as conn:
            project, = self.db.list_projects(conn, **self.scope)
            self.assertEqual(project.name, "WeChat-Native")
            self.assertEqual(ids, {project.id})
            self.assertFalse(project.folders)
            self.assertIsNone(self.db.get_active_id(conn, **self.scope))

    def test_reuse_exact_visible_name_and_leave_archived_project_alone(self):
        with self.connect() as conn:
            self.db.create_project(conn, name="wechat-native", **self.scope)
            manual = self.db.create_project(conn, name="WeChat-Native", **self.scope)
        self.assertEqual(self.projects._project_id(self.home), manual)
        with self.connect() as conn:
            self.assertTrue(self.db.archive_project(conn, manual, **self.scope))
        replacement = self.projects._project_id(self.home)
        self.assertNotEqual(replacement, manual)
        with self.connect() as conn:
            rows = self.db.list_projects(conn, include_archived=True, **self.scope)
            self.assertEqual({p.id for p in rows if p.archived}, {manual})
            self.assertEqual([p.id for p in rows if not p.archived and p.name == "WeChat-Native"], [replacement])

    def test_another_profile_does_not_gain_access_to_a_private_project(self):
        friend = self.home / "profiles" / "friend"
        friend.mkdir(parents=True)
        owner_id = self.projects._project_id(self.home)
        friend_id = self.projects._project_id(friend)
        self.assertNotEqual(owner_id, friend_id)
        self.assertFalse(self.db.is_active_project_id(friend, owner_id))
        self.assertFalse(self.db.is_active_project_id(self.home, friend_id))

    def test_public_room_sidebar_project_separates_same_names_profiles_and_personal_swimlanes(self):
        first = self.home / "profiles" / "room-one"
        second = self.home / "profiles" / "room-two"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        original = self.projects._project_id(self.home)
        a = self.projects.ensure_group_project(first, "1@chatroom", "洪流")
        alias = self.projects.ensure_group_project(first, "1@chatroom", "改名了")
        b = self.projects.ensure_group_project(second, "2@chatroom", "洪流")
        self.assertEqual(a, alias)
        self.assertEqual(len({original, a, b}), 3)
        for home, visible, hidden in ((first, a, b), (second, b, a)):
            self.assertTrue(self.db.is_active_project_id(home, visible))
            self.assertFalse(self.db.is_active_project_id(home, hidden))
            self.assertFalse(self.db.is_active_project_id(home, original))
        self.assertFalse(self.db.is_active_project_id(self.home, a))
        if self.scope:
            root, profile = self.db.shared_projects_root(first)
            with self.db.connect_closing(root / "projects.db", profile=profile) as conn:
                row, = self.db.list_projects(conn, profile=profile)
                self.assertEqual(row.agents, ["room-one"])
                self.assertTrue(row.name.startswith("微信 · 洪流 · "))
                self.assertFalse(row.primary_path or row.folders)

    def test_never_overwrite_sidebar_changes(self):
        store = Mock()
        for project_id, revision in [("", 0), ("p_other", 0), (None, 1)]:
            store.sessions.get.return_value = NS(source="wechat_native", chat_type="group",
                                                 project_id=project_id, runtime_revision=revision)
            self.projects.file_new_session(store, "session")
        store.runtime.mutate.assert_not_called()
        store.runtime.current_epoch.assert_not_called()

    def test_existing_sessions_and_other_platforms_bypass_filing(self):
        for source, chat_type, existing in [("wechat_native", "dm", True), ("weixin", "dm", False),
                                            ("wechat_native", "channel", False)]:
            with self.subTest(source=source, chat_type=chat_type):
                hook = self.create_row(source, chat_type, existing)
                hook.assert_not_called()

    def test_project_failure_does_not_interrupt_peer_registration(self):
        hook = self.create_row("wechat_native", "group", False)
        hook.assert_called_once()

    def create_row(self, source, chat_type, existing):
        from gateway.platform_registry import platform_registry
        from gateway.session_recovery import SessionRecoveryMixin

        host = Mock()
        store = host._persistence_for_key.return_value
        store.sessions.get.return_value = object() if existing else None
        spec = dict(source=source, chat_type=chat_type, session_id="session", origin_json=None)
        hook = Mock(side_effect=RuntimeError("project unavailable"))
        entry = NS(adapter_factory=NS(file_new_session=hook))
        errors = Mock()
        with patch.object(platform_registry, "loaded_entry_any_scope", return_value=entry):
            SessionRecoveryMixin._create_session_row(host, "key", spec, None, None, log=errors)
        errors.assert_not_called()
        store.sessions.create.assert_called_once()
        host._record_gateway_session_peer.assert_called_once()
        return hook
