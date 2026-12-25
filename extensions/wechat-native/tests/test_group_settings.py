"""Authenticated group MCP edits on disposable native Hermes profiles only."""
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_access import Phone
from test_group_mcp_policy import certificate
from wechat_native.compat import native
from wechat_native.core.access import Access, AccessError
from wechat_native.hermes.group_settings import configure
from wechat_native.hermes.profiles import Profiles, _group_defaults


class Directory(Phone):
    def require_capability(self, name, direction):
        assert (name, direction) == ("room_grants", "receive")

    def contacts(self, q, cursor, limit):
        if q.endswith("@chatroom"):
            return {"items": [{"target": {"type": "room", "id": q}, "nickname": "交流群"}]}
        return super().contacts(q, cursor, limit)


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1", "requires isolated Hermes")
class GroupSettingsTests(unittest.TestCase):
    room = "123@chatroom"
    name = "group-settings"
    key = "MCP_TG_CHANNELS_API_KEY"
    tg = dict(server="tg_channels", url="https://10.22.11.6:18876/mcp", token="fixture-telegram",
              protocol="legacy", ca="", download_origins=[], fingerprint="")
    uc = dict(server="shiyun_uc", url="http://10.22.11.6:8766/mcp", token="fixture-uc", ca="",
              protocol="auto", download_origins=["http://10.22.11.6:19432"], fingerprint="")

    def setUp(self):
        import hermes_constants
        from hermes_cli import profiles

        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HERMES_HOME=str(self.root)))
        self.addCleanup(hermes_constants.pin_process_hermes_home, hermes_constants.get_process_hermes_home())
        hermes_constants.pin_process_hermes_home(self.root)
        self.enterContext(patch.object(profiles, "_get_default_hermes_home", return_value=self.root))
        self.enterContext(patch("hermes_cli.default_plugins.ensure_defaults", return_value=(0, {})))
        self.enterContext(patch("hermes_cli.profiles.seed_profile_skills", return_value={}))
        self.home = profiles.create_profile(self.name, no_alias=True, no_skills=True, seed_model=False)
        self.home.chmod(0o700)
        self.cfg = self.home / "config.yaml"
        self.env = self.home / ".env"
        self.owner = self.root / ".env"
        self.owner.write_text("MCP_PRIVATE_MEMORY_API_KEY=fixture-owner-secret\n")
        self.owner.chmod(0o600)
        model = {"model": {"default": "fixture-model", "provider": "openai-api"}}
        native.atomic_config_replace(self.root / "config.yaml", model)
        self.original = _group_defaults(model, {})
        native.atomic_config_replace(self.cfg, self.original)
        self.env.write_text("# unchanged comment\nexport OPENAI_API_KEY='fixture-model-only'\n")
        self.env.chmod(0o600)
        phone = Directory()
        self.profiles = Profiles(self.root, binding=phone.binding)
        self.access = Access(self.root / "grants.db", phone, self.profiles)
        self.access.owner("admin")
        self.access.bind_room(self.room, self.name)

    def test_default_catalog_bind_scoped_only_guest_no_credentials_and_rotation(self):
        from wechat_native.hermes.group_settings import link
        from wechat_native.hermes.group_exports import available
        from wechat_native.hermes.friend_mcp import mcp_ssl_context
        root = self.root / "config.yaml"
        ca = self.root / "trusted.crt"
        ca.write_bytes(certificate())
        env = self.owner.read_text() + "TG_CHANNELS_TOKEN=fixture-telegram\n"
        self.owner.write_text(env)
        servers = {
            "tg_channels": dict(url=self.tg["url"], ssl_verify=str(ca), protocol="legacy",
                                headers={"Authorization": "Bearer $" + "{TG_CHANNELS_TOKEN}"}),
            "shiyun_uc": dict(url=self.uc["url"], headers={"Authorization": "Bearer fixture-only-uc"}),
            "alist": dict(url="http://10.22.11.6:5248/mcp", headers={"Authorization": "Bearer fixture-admin"}),
            "video2gif": dict(url="http://10.22.11.6:18796/mcp", headers={"Authorization": "Bearer fixture-video"}),
            "shiyun_quark": dict(url="http://10.22.11.6:18892/mcp", headers={"Authorization": "Bearer fixture-quark"}),
            "public_index": dict(url="http://10.22.11.6:19001/mcp", tools={"include": ["search_resources"]}),
            "console": dict(url="http://10.22.11.6:19002/mcp", tools={"include": ["terminal"]}),
            "private_bridge": dict(command="stdio", url="http://10.22.11.6:19003/mcp",
                                   tools={"include": ["list_resources"]}),
        }
        for name in ("private_memory", "company_memory", "yundian_nas", "playwright_vps", "tg_delivery"):
            servers[name] = dict(url="http://10.22.11.6:18888/mcp", tools={"include": ["search_resources"]})
        native.atomic_config_replace(root, dict(mcp_servers=servers))
        baseline = root.read_bytes(), self.env.read_bytes()
        choices = {row["name"]: row for row in available(self.profiles, self.name)}
        self.assertEqual(set(choices), {"tg_channels", "alist_guest", "shiyun_uc", "video2gif",
                                        "shiyun_quark", "public_index"})
        self.assertNotIn("fixture-", str(choices))
        self.assertNotIn(str(ca), str(choices))
        self.assertNotIn("TOKEN", str(choices))
        self.assertEqual(choices["alist_guest"]["host"], "10.22.11.6:5279")
        self.assertFalse(self.profiles.group_mcp(self.name))
        for key, choice in choices.items():
            link(self.access, self.room, self.name, key, choice["fingerprint"])
        loaded = self.profiles.group_mcp(self.name)
        self.assertEqual(set(loaded), set(choices))
        self.assertIsNotNone(mcp_ssl_context(loaded["tg_channels"]))
        self.assertEqual(loaded["tg_channels"]["protocol"], "legacy")
        self.assertEqual(loaded["tg_channels"]["headers"], {"Authorization": "Bearer fixture-telegram"})
        self.assertEqual(loaded["alist_guest"], {"url": "http://10.22.11.6:5279", "_server": "alist_guest"})
        self.assertEqual((root.read_bytes(), self.env.read_bytes()), baseline)
        self.assertEqual(native.read_user_config_raw(self.cfg)["wechat_group_mcp"],
                         {k: {"source": "default"} for k in choices})
        self.owner.write_text(env.replace("fixture-telegram", "fixture-next"))
        self.assertEqual(set(self.profiles.group_mcp(self.name)), set(choices) - {"tg_channels"})
        with self.assertRaises(AccessError):
            link(self.access, self.room, self.name, "tg_channels", choices["tg_channels"]["fingerprint"])
        for key in ("company_memory", "alist", "tg_delivery", "console", "private_bridge"):
            with self.assertRaises(AccessError):
                link(self.access, self.room, self.name, key, choices["alist_guest"]["fingerprint"])
        ca.unlink()
        self.assertFalse(self.rows()["tg_channels"]["eligible"])
        self.assertTrue(self.rows()["alist_guest"]["approved"])
        self.assertEqual(self.owner.read_text(), env.replace("fixture-telegram", "fixture-next"))
        self.save(server="public_index", url="", token="", ca="", protocol="", download_origins=[],
                  fingerprint=choices["public_index"]["fingerprint"], remove=True)
        self.assertNotIn("public_index", self.rows())

    def test_default_resource_layout_with_local_bridge_and_legacy_headers(self):
        from wechat_native.hermes.group_exports import available
        from wechat_native.hermes.group_settings import link
        from wechat_native.hermes.friend_mcp import mcp_ssl_context

        ca = self.root / "tg-ca.crt"
        ca.write_bytes(certificate())
        script = self.root / "scripts" / "alist_mcp.py"
        script.parent.mkdir(mode=0o700)
        script.write_text('HOST = "10.22.11.6"\nraise RuntimeError("never execute")\n'
                          'http.client.HTTPConnection(HOST, 5279, timeout=30)')
        keys = {"tg_channels": "TG_CHANNELS_TOKEN", "shiyun_quark": "SHIYUN_QUARK_HERMES_TOKEN",
                "shiyun_uc": "SHIYUN_UC_HERMES_TOKEN", "video2gif": "VIDEO2GIF_TOKEN"}
        services = {"tg_channels": self.tg["url"], "shiyun_uc": self.uc["url"],
                    "shiyun_quark": "http://10.22.11.6:18892/mcp", "video2gif": "http://10.22.11.6:18796/mcp"}
        servers = {}
        for name, key in keys.items():
            with self.owner.open("a") as env:
                env.write(key + "=fixture-" + name + "\n")
            servers[name] = dict(enabled=True, url=services[name], strict_redirect_headers=True, timeout=90,
                                 headers={"Authorization": "Bearer $" + "{" + key + "}"})
        tg = servers["tg_channels"]
        tg.update(protocol="legacy", ssl_verify=str(ca), tools={"include": ["search_files", "list_channels"]})
        tg["headers"]["Cache-Control"] = "no-store"
        servers["alist"] = dict(command="/opt/hermes/.venv/bin/python3", args=["-IBu", str(script)],
                                enabled=True, timeout=300, tools={"include": ["fs_list", "fs_delete"]})
        servers["tg_delivery"] = dict(command="python", args=["delivery.py"],
                                      env={"TG_CHANNELS_TOKEN": "$" + "{TG_CHANNELS_TOKEN}"})
        native.atomic_config_replace(self.root / "config.yaml", dict(mcp_servers=servers))
        expected = set(keys) | {"alist_guest"}
        before = self.env.read_bytes()
        choices = {r["name"]: r for r in available(self.profiles, self.name)}
        self.assertEqual(set(choices), expected)
        for secret in ["fixture-", "TOKEN", str(ca), str(script)]:
            self.assertNotIn(secret, str(choices))
        for name in expected:
            link(self.access, self.room, self.name, name, choices[name]["fingerprint"])
        loaded = self.profiles.group_mcp(self.name)
        self.assertEqual(set(loaded), expected)
        self.assertEqual(self.env.read_bytes(), before)
        self.assertEqual(loaded["alist_guest"], {"url": "http://10.22.11.6:5279", "_server": "alist_guest"})
        for name in keys:
            self.assertEqual(loaded[name]["headers"], {"Authorization": "Bearer fixture-" + name})
        self.assertTrue(loaded["tg_channels"]["_no_store"])
        self.assertIsNotNone(mcp_ssl_context(loaded["tg_channels"]))
        self.assertEqual(loaded["tg_channels"]["tools"], tg["tools"])
        script.write_text(script.read_text().replace("10.22.11.6", "10.22.11.7"))
        self.assertEqual(set(self.profiles.group_mcp(self.name)), set(keys))
        self.assertFalse(self.rows()["alist_guest"]["approved"])

    def test_reject_misbound_tokens_and_unreviewed_headers(self):
        from wechat_native.hermes.group_exports import available
        self.owner.write_text("TG_CHANNELS_TOKEN=fixture-tg\nSHIYUN_QUARK_HERMES_TOKEN=fixture-quark\n"
                              "SHIYUN_UC_HERMES_TOKEN=fixture-uc\n")
        tg = {"authorization": "Bearer $" + "{TG_CHANNELS_TOKEN}", "cache-control": "no-store"}
        uc = {"Authorization": "Bearer $" + "{SHIYUN_UC_HERMES_TOKEN}"}

        def candidates(headers=tg, uc_headers=uc, **rest):
            servers = dict(tg_channels=dict(url=self.tg["url"], headers=headers),
                           shiyun_uc=dict(url=self.uc["url"], headers=uc_headers), **rest)
            native.atomic_config_replace(self.root / "config.yaml", dict(mcp_servers=servers))
            return {r["name"] for r in available(self.profiles, self.name)}

        self.assertEqual(candidates(), {"tg_channels", "shiyun_uc"})
        for extra in ({"X-Admin": "yes"}, {"cache-control": "private"}, {"Cache-Control": "no-store"},
                      {"cache-control": "no-store\r\nCookie: x"}, {"Authorization": "Bearer other"}):
            self.assertEqual(candidates({**tg, **extra}), {"shiyun_uc"})
        for wrong in ("SHIYUN_QUARK_HERMES_TOKEN", "TG_CHANNELS_TOKEN", "MCP_PRIVATE_MEMORY_API_KEY"):
            self.assertNotIn("shiyun_uc", candidates(uc_headers={"Authorization": "Bearer $" + "{" + wrong + "}"}))
        self.assertEqual(candidates(private_memory=dict(headers={"Authorization": "Bearer fixture-tg"})),
                         {"shiyun_uc"})
        self.assertEqual(candidates(yundian_nas=dict(url=self.uc["url"])), {"tg_channels"})

    def test_bridge_rejects_unsafe_paths_dynamic_or_non_lan_hosts(self):
        from wechat_native.hermes.group_exports import available
        script = self.root / "scripts" / "alist_mcp.py"
        script.parent.mkdir(mode=0o700)
        def check(args):
            native.atomic_config_replace(self.root / "config.yaml", dict(
                mcp_servers=dict(alist=dict(command="python3", args=args))))
            self.assertEqual(available(self.profiles, self.name), [])
        tail = '\nhttp.client.HTTPConnection(HOST, 5279)'
        for expr in ('os.getenv("HOST")', '"127.0.0.1"', '"8.8.8.8"', '"169.254.169.254"',
                     '"10.0.0.1"\nHOST = "10.0.0.2"', 'bad syntax!', '"host:123"'):
            script.write_text("HOST = " + expr + tail)
            check([str(script)])
        script.write_text('HOST = "10.0.0.1"' + tail.replace('5279', '5248'))
        check([str(script)])
        script.write_text('HOST = "10.0.0.1"' + tail)
        check(["-c", str(script)])
        check([str(script.parent / "other.py")])
        script.chmod(0o666)
        check([str(script)])
        actual = script.rename(self.root / "other.py")
        actual.chmod(0o600)
        script.symlink_to(actual)
        check([str(script)])

    def test_retire_live_group_purges_approval_and_caches_but_not_external_links(self):
        self.save(**self.uc)
        self.approve("shiyun_uc")
        identity = self.profiles.identity(self.name, create=False)
        (self.home / "owner-link").symlink_to(self.owner)
        (self.home / "state.db").write_bytes(b"history")
        (self.home / "cache").mkdir(exist_ok=True)
        (self.home / "cache" / "attachment").write_bytes(b"private")
        self.assertTrue(self.profiles.approvals._read(self.name, identity))
        self.access.revoke_room(self.room)
        self.assertFalse(self.home.exists())
        self.assertFalse(self.profiles.approvals._read(self.name, identity))
        self.assertTrue(self.owner.is_file())
        self.assertNotIn(self.name, self.access.state()["reserved"])

    def test_retire_busy_profile_does_not_release_claim_before_retry(self):
        from hermes_cli import profiles
        with patch.object(profiles, "wait_profile_unowned", return_value=False):
            with self.assertRaisesRegex(AccessError, "清理待重试"):
                self.access.revoke_room(self.room)
            self.assertTrue(self.home.exists())
            self.assertFalse(self.access.is_group(self.name))
        self.access.sync()
        self.assertFalse(self.home.exists())
        self.assertNotIn(self.name, self.access.state()["reserved"])

    def test_retire_replaced_directory_stops_room_and_preserves_replacement(self):
        previous = self.root / "previous"
        self.home.rename(previous)
        self.home.mkdir(mode=0o700)
        note = self.home / "SOUL.md"
        note.write_text("ordinary profile")
        self.profiles.identity(self.name)
        with self.assertRaisesRegex(AccessError, "清理待重试"):
            self.access.revoke_room(self.room)
        self.access.sync()
        self.assertFalse(self.access.is_group(self.name))
        self.assertEqual(note.read_text(), "ordinary profile")
        self.assertTrue((previous / "config.yaml").exists())

    def test_future_services_cannot_expand_tool_set_or_leak_raw_responses(self):
        from wechat_native.hermes import group_exports, group_transport
        entry = dict(_public_tools=["get_resource"])
        def query(name, args):
            return group_exports.public_query(entry, name, args, lambda: True)
        with patch.object(group_transport, "call", return_value={
                "id": "doc1", "name": "Manual", "headers": "secret", "path": "/internal"
        }) as request:
            for name, args in (("get_resource", {"id": "../secret"}), ("get_resource", {"id": "doc1", "shell": "x"}),
                               ("list_resources", {}), ("terminal", {})):
                with self.assertRaises(group_transport.ResourceError):
                    query(name, args)
            request.assert_not_called()
            self.assertEqual(query("get_resource", {"id": "doc1"}), {"items": [{"id": "doc1", "name": "Manual"}]})
            request.assert_called_once()

    def save(self, **fields):
        return configure(self.access, self.room, self.name, **fields)

    def rows(self):
        view = self.access.room_permissions(self.room, self.name)
        self.assertTrue(view["ready"], view["message"])
        self.assertNotIn("fixture-", str(view))
        return {row["name"]: row for row in view["mcp"]}

    def approve(self, name):
        row = self.rows()[name]
        self.assertTrue(row["eligible"])
        self.assertFalse(row["approved"])
        self.access.room_permissions(self.room, self.name, approval=(name, row["fingerprint"], True))
        self.assertTrue(self.rows()[name]["approved"])
        return row["fingerprint"]

    def remove(self, server, fingerprint):
        self.save(server=server, fingerprint=fingerprint, remove=True, url="", token="", ca="",
                  protocol="", download_origins=[])

    def test_add_approve_rotate_and_remove_only_one_service(self):
        self.assertEqual(self.rows(), {})
        before = self.env.read_bytes()
        process = os.environ.get(self.key)
        self.assertIsNone(self.save(**self.tg))
        self.assertEqual(self.profiles.group_mcp(self.name), {})
        self.assertNotIn("fixture-telegram", self.cfg.read_text())
        self.assertEqual(native.load_env_file(self.env)[self.key], self.tg["token"])
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o600)
        self.assertEqual(os.environ.get(self.key), process)
        first = self.approve("tg_channels")
        self.save(**self.uc)
        second = self.approve("shiyun_uc")
        self.assertEqual(set(self.profiles.group_mcp(self.name)), {"shiyun_uc", "tg_channels"})
        self.assertTrue(self.rows()["shiyun_uc"]["insecure_lan"])
        self.save(**dict(self.tg, fingerprint=first, token="fixture-new"))
        self.assertEqual(set(self.profiles.group_mcp(self.name)), {"shiyun_uc"})
        self.assertNotIn(self.tg["token"], self.env.read_text())
        with self.assertRaises(AccessError):
            self.remove("tg_channels", first)
        third = self.approve("tg_channels")
        self.assertNotEqual(first, third)
        self.remove("tg_channels", third)
        self.assertNotIn(self.key, self.env.read_text())
        self.assertEqual(set(self.profiles.group_mcp(self.name)), {"shiyun_uc"})
        self.remove("shiyun_uc", second)
        self.assertEqual(native.read_user_config_raw(self.cfg), self.original)
        self.assertEqual(self.env.read_bytes(), before)
        self.assertEqual(self.owner.read_text(), "MCP_PRIVATE_MEMORY_API_KEY=fixture-owner-secret\n")
        self.save(**self.uc)
        self.assertFalse(self.rows()["shiyun_uc"]["approved"])

    def test_guest_never_gets_a_credential_or_generic_mcp_entry(self):
        env = self.env.stat().st_ino
        guest = dict(self.uc, server="alist_guest", url="http://10.22.11.6:5279", token="")
        self.save(**guest)
        fingerprint = self.approve("alist_guest")
        cfg = native.read_user_config_raw(self.cfg)
        self.assertEqual(cfg["mcp_servers"], {})
        self.assertNotIn("headers", cfg["wechat_group_mcp"]["alist_guest"])
        with self.assertRaises(AccessError):
            self.save(**dict(guest, token="fixture-forbidden", fingerprint=fingerprint))
        self.remove("alist_guest", fingerprint)
        self.assertEqual(self.env.stat().st_ino, env)

    def test_disabled_manual_service_can_be_reconfigured_or_removed(self):
        self.save(**self.uc)
        first = self.approve("shiyun_uc")
        cfg = native.read_user_config_raw(self.cfg)
        cfg["wechat_group_mcp"]["shiyun_uc"]["enabled"] = False
        native.atomic_config_replace(self.cfg, cfg)
        row = self.rows()["shiyun_uc"]
        self.assertFalse(row["eligible"])
        self.assertFalse(row["approved"])
        self.assertNotEqual(row["fingerprint"], first)
        self.assertEqual(self.profiles.group_mcp(self.name), {})
        self.save(**dict(self.uc, fingerprint=row["fingerprint"]))
        self.assertTrue(self.rows()["shiyun_uc"]["eligible"])
        self.assertFalse(self.rows()["shiyun_uc"]["approved"])
        cfg = native.read_user_config_raw(self.cfg)
        cfg["wechat_group_mcp"]["shiyun_uc"]["disabled"] = True
        native.atomic_config_replace(self.cfg, cfg)
        self.remove("shiyun_uc", self.rows()["shiyun_uc"]["fingerprint"])
        self.assertEqual(self.rows(), {})

    def test_public_ca_upload_pins_the_bundle_and_cleans_only_managed_certs(self):
        public = certificate()
        self.save(**dict(self.tg, ca_pem=public.decode()))
        path = self.ca_path()
        self.assertEqual(path.read_bytes(), public)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.rows()["tg_channels"]["has_ca"])
        first = self.approve("tg_channels")
        self.assertNotIn(str(path), repr(self.rows()))
        self.assertNotIn("CERTIFICATE", repr(self.rows()))
        old_files = set(path.parent.iterdir())
        self.assertEqual(len(old_files), 2)
        next_ca = certificate() + certificate()
        self.save(**dict(self.tg, fingerprint=first, ca_pem=next_ca.decode()))
        current = self.ca_path()
        self.assertEqual(current.read_bytes(), next_ca)
        self.assertNotEqual(current, path)
        self.assertTrue(old_files.isdisjoint(path.parent.iterdir()))
        self.assertFalse(self.rows()["tg_channels"]["approved"])

        manual = certificate()
        # Even a pre-existing operator file with the matching name remains
        # untouched. Upload can reuse it but must never assign ownership.
        hand = path.parent / f"wn-group-tg_channels-{hashlib.sha256(manual).hexdigest()}.pem"
        hand.write_bytes(manual)
        self.save(**dict(self.tg, fingerprint=self.rows()["tg_channels"]["fingerprint"], ca_pem=manual.decode()))
        self.assertEqual(self.ca_path(), hand)
        self.assertFalse(current.exists())
        self.remove("tg_channels", self.rows()["tg_channels"]["fingerprint"])
        self.assertEqual(list(path.parent.iterdir()), [hand])
        self.assertEqual(hand.read_bytes(), manual)

    def test_managed_ca_is_preserved_when_another_service_references_it(self):
        self.save(**dict(self.tg, ca_pem=certificate().decode()))
        path = self.ca_path()
        self.save(**dict(self.uc, server="alist_guest", token="", ca=str(path),
                         url="https://10.22.11.6:5279"))
        initial = self.approve("alist_guest")
        self.remove("tg_channels", self.rows()["tg_channels"]["fingerprint"])
        self.assertTrue(path.is_file())
        self.assertTrue(self.rows()["alist_guest"]["approved"])
        self.assertEqual(self.rows()["alist_guest"]["fingerprint"], initial)

    def ca_path(self):
        cfg = native.read_user_config_raw(self.cfg)
        return Path(cfg["wechat_group_mcp"]["tg_channels"]["ssl_verify"])

    def test_ca_upload_rejects_non_ca_other_blocks_unsafe_links_and_rolls_back(self):
        public = certificate().decode()
        leaf = certificate(ca=False).decode()
        for fields in ({"ca_pem": leaf},
                       {"ca_pem": public + "other"},
                       {"ca_pem": public + "-----BEGIN PRIVATE KEY-----\nZm9v\n-----END PRIVATE KEY-----\n"},
                       {"ca_pem": "X" * 65_537}, {"ca_pem": "\u2603"}, {"ca_pem": public, "ca": "/tmp/other.pem"},
                       {"ca_pem": public, "url": self.uc["url"]}):
            with self.subTest(fields=list(fields)), self.assertRaises(AccessError):
                self.save(**dict(self.tg, **fields))
        folder = self.home / "mcp-ca"
        self.assertFalse(folder.exists())
        folder.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(AccessError):
            self.save(**dict(self.tg, ca_pem=public))
        folder.unlink()
        with (patch.object(native, "atomic_config_replace", side_effect=OSError("fixture-config-error")),
              self.assertRaises(AccessError) as failure):
            self.save(**dict(self.tg, ca_pem=public))
        self.assertNotIn("fixture-", str(failure.exception))
        self.assertEqual(list(folder.iterdir()), [])
        self.assertEqual(self.rows(), {})

    def test_rejects_stale_binding_invalid_candidate_and_links_without_writes(self):
        before = self.cfg.read_bytes(), self.env.read_bytes()
        for fields in ({"url": "http://127.0.0.1:8000/mcp"}, {"url": "https://example.invalid/mcp"},
                       {"server": "private_memory"}, {"server": "company_memory"}, {"server": "yundian_nas"},
                       {"token": ""}, {"token": "fixture-tg\nPATH=foo"}, {"token": "fixture-owner-secret"},
                       {"token": "fixture-model-only"}, {"ca": str(self.owner)}, {"protocol": "raw"},
                       {"download_origins": ["http://127.0.0.1"]}, {"download_origins": [True]},
                       {"fingerprint": "a" * 64}, {"remove": 1}):
            with self.subTest(field=list(fields)), self.assertRaises(AccessError) as failure:
                self.save(**dict(self.tg, **fields))
            self.assertNotIn("fixture-", str(failure.exception))
        for room, profile in (("321@chatroom", self.name), (self.room, "default"), (self.room, "other")):
            with self.assertRaises(AccessError):
                configure(self.access, room, profile, **self.tg)
        for target in (self.env, self.cfg, self.home / ".env.lock", self.home / "config.yaml.lock"):
            backup = target.with_suffix(target.suffix + ".bak")
            if target.exists():
                target.rename(backup)
            for link in (target.symlink_to, lambda source: os.link(source, target)):
                link(self.owner)
                with self.assertRaises(AccessError):
                    self.save(**self.tg)
                target.unlink()
            if backup.exists():
                backup.rename(target)
        self.access.revoke_room(self.room)
        with self.assertRaises(AccessError):
            self.save(**self.tg)
        self.assertFalse(self.home.exists())
        self.assertEqual(self.owner.read_text(), "MCP_PRIVATE_MEMORY_API_KEY=fixture-owner-secret\n")

    def test_partial_write_restores_configuration_and_drops_old_authorization(self):
        self.save(**self.tg)
        fingerprint = self.approve("tg_channels")
        before = self.env.read_bytes(), native.read_user_config_raw(self.cfg)
        write = native._write_env_lines

        def fail_new_token(path, lines, **kwargs):
            if "fixture-new" in "".join(lines):
                raise OSError("fixture-private-detail")
            write(path, lines, **kwargs)

        with patch.object(native, "_write_env_lines", side_effect=fail_new_token), self.assertRaises(AccessError) as failure:
            self.save(**dict(self.tg, url="https://10.22.11.7:18876/mcp", token="fixture-new", fingerprint=fingerprint))
        self.assertNotIn("fixture-", str(failure.exception))
        self.assertEqual((self.env.read_bytes(), native.read_user_config_raw(self.cfg)), before)
        self.assertFalse(self.rows()["tg_channels"]["approved"])
        self.assertEqual(self.profiles.group_mcp(self.name), {})
