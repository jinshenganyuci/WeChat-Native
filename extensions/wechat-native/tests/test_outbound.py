"""Exercise real private spool files and the Hermes final-response handoff."""
import asyncio
import hashlib
from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from nas_modes import nas_file_modes
from test_inbound import picture
from test_phone_media import MP4_FTYP
from wechat_native.outbound import Spool, Unsendable, has_media, stage_response
from wechat_native.phone import PhoneError


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1" and os.getenv("HERMES_HOME") == "/tmp/wn-check",
                     "requires disposable Docker-Hermes home")
class OutboundTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.owner = root / "owner"
        self.home = self.owner / "profiles/alice"
        self.other = self.owner / "profiles/bob"
        self.docs = self.home / "cache/documents"
        self.images = self.home / "cache/images"
        for directory in (self.docs, self.images, root / "state"):
            directory.mkdir(mode=0o700, parents=True)
        self.spool = Spool(root / "state")
        self.ticket = SimpleNamespace(event={"event_id": "e1"}, token="grant", profile="alice", owner=False)
        self.event = SimpleNamespace(media_urls=[], media_filenames=[])
        self.service = SimpleNamespace(spool=self.spool, pump=Mock(), route=Mock(return_value="grant"),
                                       profiles=SimpleNamespace(path=Mock(return_value=self.home)))
        self.service.pump.stage_parts.return_value = True

    @staticmethod
    def write(path, payload=b"test"):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(payload)
        path.chmod(0o600)
        return path

    def assert_empty(self):
        if self.spool.root.exists():
            self.assertEqual(list(self.spool.root.iterdir()), [])

    @staticmethod
    def animation(frame_count, size, duration=80):
        from PIL import Image

        with Image.new("RGB", size, "red") as red, Image.new("RGB", size, "blue") as blue:
            with BytesIO() as buffer:
                red.save(buffer, format="GIF", save_all=True, duration=duration, loop=0,
                         append_images=[(blue, red)[index % 2] for index in range(frame_count - 1)])
                data = buffer.getvalue()
        with Image.open(BytesIO(data)) as gif:
            assert gif.n_frames == frame_count
        return data

    def assert_snapshot(self, item, filename, data, kind):
        copy = Path(item["path"])
        self.assertEqual(item, dict(type=kind, filename=filename, path=str(copy),
                                    sha256=hashlib.sha256(data).hexdigest()))
        self.assertEqual(copy.name, filename)
        self.assertEqual(copy.parent.parent, self.spool.root)
        self.assertRegex(copy.parent.name, r"^[a-f0-9]{32}$")
        self.assertEqual(copy.stat().st_mode & 0o7777, 0o600)
        self.assertEqual(copy.parent.stat().st_mode & 0o7777, 0o700)
        self.assertEqual(copy.read_bytes(), data)
        return copy

    def test_private_snapshots_preserve_names_hashes_and_original_animation(self):
        gif = picture("GIF", animated=True)
        for path, data, kind in (
                (self.images / "双帧 #1.GIF", gif, "native_gif"),
                (self.images / "renamed.png", gif, "native_gif"),
                (self.images / "图 2.png", picture("PNG"), "image"),
                (self.images / "photo.JPG", picture("JPEG"), "image"),
                (self.docs / "报价 Q2 #3 + & (副本).bin", bytes(range(256)) * 1200, "file")):
            with self.subTest(name=path.name):
                self.write(path, data)
                item = self.spool.snapshot(path, self.home, False)
                copy = self.assert_snapshot(item, path.name, data, kind)
                path.write_bytes(b"changed after staging")
                self.assertEqual(copy.read_bytes(), data)
                self.spool.discard(copy)
                self.spool.discard(copy)
                self.assert_empty()
                self.assertEqual(path.read_bytes(), b"changed after staging")

    def test_nas_snapshot_is_not_executable(self):
        source = self.write(self.docs / "attachment.txt")
        with nas_file_modes():
            item = self.spool.snapshot(source, self.home, False)
        self.assertEqual(Path(item["path"]).stat().st_mode & 0o7777, 0o600)

    def test_reject_unsafe_display_names(self):
        path = self.write(self.docs / "opaque")
        for name in ("../other", "a/b", "a\\b", "bad\nname", "遮\u202e蔽", "文" * 86):
            with self.subTest(name=name), self.assertRaises(PhoneError):
                self.spool.snapshot(path, self.home, False, filename=name)
        self.assert_empty()

    def test_friend_can_read_own_cache_and_workspace(self):
        for source in (self.docs / "allowed.txt", self.home / "workspace/project/result.txt",
                       self.home / "artifacts/.generated/result.txt"):
            with self.subTest(source=source):
                self.write(source)
                item = self.spool.snapshot(source, self.home, False)
                self.assert_snapshot(item, source.name, b"test", "file")

    def test_friend_cannot_read_other_profiles_secrets_memories_or_cross_profile_links(self):
        owner = self.write(self.owner / "cache/documents/owner.txt")
        local = self.write(self.docs / "allowed.txt")
        secret = self.write(self.home / "auth.json")
        memory = self.write(self.home / "memories/USER.md")
        other_cache = self.write(self.other / "cache/documents/bob.txt")
        other_workspace = self.write(self.other / "workspace/result.txt")
        link = self.docs / "file-link"
        link.symlink_to(local)
        secret_link = self.docs / "shortcut.txt"
        secret_link.symlink_to(secret)
        tree = self.docs / "dir-link"
        tree.symlink_to(other_cache.parent, target_is_directory=True)
        hard = self.docs / "hard-link"
        hard.hardlink_to(other_workspace)
        hard_secret = self.docs / "secret-copy.txt"
        hard_secret.hardlink_to(secret)
        public = self.write(self.docs / "writable.txt")
        public.chmod(0o620)
        workspace = self.home / "workspace"
        workspace.mkdir()
        for source in (link, public, self.write(self.docs / ".hidden/result.jpg"), Path(os.path.relpath(local))):
            item = self.spool.snapshot(source, self.home, False)
            self.spool.discard(self.assert_snapshot(item, source.name, b"test", "file"))
        paths = (owner, secret, memory, other_cache, other_workspace,
                 workspace / "../../bob/workspace/result.txt", secret_link, tree / other_cache.name, hard, hard_secret)
        for path in paths:
            with self.subTest(path=path), self.assertRaises(Unsendable):
                self.spool.snapshot(path, self.home, False)
        self.assert_empty()

    def test_private_spool_directory_is_required_for_every_profile(self):
        local = self.write(self.docs / "allowed.txt")
        self.spool.root.mkdir()
        self.spool.root.chmod(0o755)
        for home, owner in ((self.home, False), (self.owner, True)):
            with self.subTest(owner=owner), self.assertRaises(Unsendable):
                self.spool.snapshot(local, home, owner)
        self.assert_empty()

    def test_owner_can_read_regular_files_without_profile_path_or_mode_restrictions(self):
        source = self.write(self.owner.parent / "external/.hidden/.result.txt")
        relative = Path(os.path.relpath(source))
        file_link = source.parent / "shortcut.txt"
        file_link.symlink_to(source)
        directory_link = source.parent.parent / "aliased"
        directory_link.symlink_to(source.parent, target_is_directory=True)
        hard_link = source.parent / "hardlink.txt"
        hard_link.hardlink_to(source)
        other = self.write(self.other / "workspace/result.txt")
        sources = [source, relative, file_link, directory_link / source.name, hard_link, other]
        for mode in (0o664, 0o666, 0o777):
            external = self.write(source.parent / f"mode-{mode:o}.txt")
            external.chmod(mode)
            sources.append(external)
        for path in sources:
            with self.subTest(path=path):
                item = self.spool.snapshot(path, self.owner, True)
                copy = self.assert_snapshot(item, path.name, b"test", "file")
                self.assertFalse(os.path.samefile(path, copy))

    def test_owner_can_read_file_owned_by_another_user(self):
        source = Path("/usr/bin/true").resolve()
        if not source.is_file() or source.stat().st_uid == os.geteuid():
            if os.geteuid() != 0:
                self.skipTest("requires a readable fixture with a different owner")
            source = self.write(self.owner.parent / "external/foreign-owner.txt")
            try:
                source.chmod(0o644)
                os.chown(source, 65534, -1)
            except PermissionError:
                self.skipTest("requires permission to set a different owner")
        self.assertNotEqual(source.stat().st_uid, os.geteuid())
        item = self.spool.snapshot(source, self.owner, True)
        self.assert_snapshot(item, source.name, source.read_bytes(), "file")

    def test_sweep_only_expired_attempts_and_never_follow_links(self):
        source = self.write(self.docs / "keep.txt")
        old, pending, fresh = (Path(self.spool.snapshot(source, self.home, False)["path"]) for _ in range(3))
        unrelated = self.write(self.spool.root / "unrelated/keep.txt")
        link = self.spool.root / ("e" * 32)
        link.symlink_to(self.docs, target_is_directory=True)
        last_week = time.time() - 6 * 86400
        os.utime(pending.parent, (last_week, last_week))
        expired = time.time() - 9 * 86400
        for directory in (old.parent, unrelated.parent, self.docs):
            os.utime(directory, (expired, expired))
        for path in (source, unrelated, link / source.name):
            with self.assertRaises(Unsendable):
                self.spool.discard(path)
        self.spool.sweep()
        self.assertFalse(old.parent.exists())
        self.assertTrue(link.is_symlink())
        for path in (source, unrelated, pending, fresh):
            self.assertEqual(path.read_bytes(), b"test")

    async def stage(self, *files, local=(), urls=(), caption="", document=False, voices=(), quote=False):
        extracted = SimpleNamespace(media_files=[(str(path), path in voices) for path in files],
                                    local_files=list(map(str, local)), images=[(url, "") for url in urls],
                                    force_document_attachments=document)
        self.assertEqual(has_media(extracted), bool(files or local or urls))
        return await stage_response(self.service, self.ticket, self.event, extracted, caption, quote=quote)

    def parts(self):
        commit = self.service.pump.stage_parts
        commit.assert_called_once()
        event, token, parts = commit.call_args.args
        self.assertEqual((event, token), (self.ticket.event, self.ticket.token))
        return parts

    def assert_safe_notice(self, part, sources):
        self.assertEqual(part["type"], "text")
        self.assertIn("附件未发送", part["text"])
        self.assertNotIn(str(self.owner.parent), part["text"])
        for path in sources:
            self.assertNotIn(path.name, part["text"])

    async def test_distinct_attachments_are_not_truncated_at_ten(self):
        files = [self.write(self.docs / f"report-{i}.txt") for i in range(13)]
        self.assertTrue(await self.stage(*files, files[0]))
        self.assertEqual([p["filename"] for p in self.parts()], [f.name for f in files])

    async def test_current_chat_receipt_skips_only_matching_name_and_bytes(self):
        self.ticket.owner = True
        self.ticket.profile = "default"
        self.service.profiles.path.return_value = self.owner
        sent = self.write(self.owner / "sent/日报.txt", b"original")
        changed = self.write(self.owner / "updated/日报.txt", b"updated")
        other = self.write(self.owner / "sent/摘要.txt", b"original")
        self.event._wn_delivered_files = frozenset({(sent.name, hashlib.sha256(b"original").hexdigest())})
        self.assertTrue(await self.stage(sent, changed, other, caption="附更新和摘要"))
        text, report, summary = self.parts()
        self.assertEqual(text, {"type": "text", "text": "附更新和摘要"})
        self.assert_snapshot(report, changed.name, b"updated", "file")
        self.assert_snapshot(summary, other.name, b"original", "file")
        self.assertEqual(len(list(self.spool.root.iterdir())), 2)

    async def test_owner_x_gif_scratch_stages_original_animation_and_hash(self):
        self.ticket.owner = True
        self.ticket.profile = "default"
        self.service.profiles.path.return_value = self.owner
        gif = self.animation(37, (480, 480))
        source = self.write(self.owner / "cache/scratch/x-gif.aB33qT9_/1234567890123456789.gif", gif)
        source.chmod(0o700)
        self.assertTrue(await self.stage(source, caption="动图"))
        self.service.profiles.path.assert_called_once_with("default")
        caption, animation = self.parts()
        self.assertEqual(caption, {"type": "text", "text": "动图"})
        self.assert_snapshot(animation, source.name, gif, "native_gif")
        self.assertEqual(source.read_bytes(), gif)

    async def test_gif_magic_preserves_originals_beyond_former_limits(self):
        still = picture("GIF")
        animated = picture("GIF", animated=True)
        self.assertEqual(still[:6], b"GIF87a")
        self.assertEqual(animated[:6], b"GIF89a")
        data = (
            ("still.bin", still),
            ("header-only.gif", b"GIF89a"),
            ("long.gif", self.animation(2, (8, 8), duration=31_000)),
            ("many.gif", self.animation(241, (8, 8))),
            ("large.gif", animated + bytes((5 << 20) + 1 - len(animated))),
            ("wide.gif", self.animation(2, (1025, 8))),
            ("many-pixels.gif", self.animation(17, (1000, 1000))),
        )
        sources = [self.write(self.images / name, payload) for name, payload in data]
        self.assertTrue(await self.stage(*sources))
        for part, (name, payload) in zip(self.parts(), data, strict=True):
            with self.subTest(name=name):
                self.assert_snapshot(part, name, payload, "native_gif")

    async def test_large_jpeg_and_png_are_staged_without_resizing(self):
        from PIL import Image

        sources = []
        with Image.new("RGB", (4001, 3000), "red") as image:
            for fmt, suffix in (("JPEG", ".jpg"), ("PNG", ".png")):
                with BytesIO() as buffer:
                    image.save(buffer, format=fmt)
                    sources.append(self.write(self.images / ("large" + suffix), buffer.getvalue()))
        self.assertTrue(await self.stage(*sources))
        for part, source in zip(self.parts(), sources, strict=True):
            with self.subTest(source=source):
                self.assert_snapshot(part, source.name, source.read_bytes(), "image")

    async def test_missing_empty_and_nonregular_owner_inputs_have_safe_hints(self):
        self.ticket.owner = True
        empty = self.write(self.docs / "no-content.txt", b"")
        directory = self.docs / "is-a-directory"
        directory.mkdir()
        fifo = self.docs / "is-a-fifo"
        os.mkfifo(fifo)
        sources = (self.docs / "missing.txt", empty, directory, fifo)
        self.assertTrue(await self.stage(*sources))
        for part, reason in zip(self.parts(), ("不存在", "为空", "普通文件", "普通文件"), strict=True):
            with self.subTest(reason=reason):
                self.assert_safe_notice(part, sources)
                self.assertRegex(part["text"], reason)
        self.assert_empty()

    async def test_unreadable_owner_input_has_safe_hint(self):
        self.ticket.owner = True
        source = self.write(self.docs / "not-readable.txt")
        source.chmod(0)
        if os.access(source, os.R_OK):
            self.skipTest("requires a process without permission to read mode 000 files")
        self.assertTrue(await self.stage(source))
        notice, = self.parts()
        self.assert_safe_notice(notice, (source,))
        self.assertRegex(notice["text"], "读取|权限")
        self.assert_empty()

    async def test_explicit_audio_is_an_unchanged_document_and_never_becomes_a_voice_action(self):
        path = self.write(self.home / "cache/audio/我的录音.wav", b"original audio")
        video = self.write(self.home / "cache/videos/example.mp4", MP4_FTYP)
        self.assertTrue(await self.stage(path, video, voices=(path,), caption="说明", quote=True))
        caption, audio, clip = self.parts()
        self.assertEqual((caption["type"], audio["type"], clip["type"]), ("quote", "file", "video"))
        self.assertEqual(audio["filename"], path.name)
        self.assertEqual(audio["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(Path(audio["path"]).read_bytes(), path.read_bytes())

    async def test_mp4_ftyp_is_a_video_candidate_and_other_formats_are_files(self):
        quicktime_ftyp = b"\0\0\0\x14ftypqt  \0\0\0\0qt  "
        data = (
            # The phone inspects tracks at upload completion. This fixture has only ftyp.
            ("candidate.mp4", MP4_FTYP, "video"),
            ("clip.mov", quicktime_ftyp, "file"),
            ("renamed-mov.mp4", quicktime_ftyp, "file"),
            ("fake.mp4", b"not mp4", "file"),
            ("bitmap.bmp", picture("BMP"), "file"),
            ("renamed-tiff.png", picture("TIFF"), "file"),
            ("renamed-png.gif", picture("PNG"), "image"),
        )
        sources = [self.write(self.docs / name, payload) for name, payload, _ in data]
        self.assertTrue(await self.stage(*sources))
        for part, (name, payload, kind) in zip(self.parts(), data, strict=True):
            with self.subTest(name=name):
                self.assert_snapshot(part, name, payload, kind)

    async def test_one_ordered_batch_deduplicates_references_and_restores_document_name(self):
        gif = self.write(self.images / "动画.gif", picture("GIF", animated=True))
        doc = self.write(self.docs / "wn_opaque.txt", "原文".encode())
        name = "产品 A #1 + & (中文).txt"
        self.event.media_urls, self.event.media_filenames = [str(doc)], [name]
        png = self.write(self.images / "from_url.png", picture("PNG"))
        url = "https://example.invalid/image.png?token=local"
        with patch("gateway.platforms.base.cache_image_from_url", return_value=str(png)) as cache:
            self.assertTrue(await self.stage(gif, gif, local=(doc, gif), urls=(url, url), caption="附件"))
            cache.assert_awaited_once_with(url, ".png", 0)
        self.service.profiles.path.assert_called_once_with("alice")
        caption, animation, document, image = self.parts()
        self.assertEqual(caption, {"type": "text", "text": "附件"})
        for item, path, kind, display in ((animation, gif, "native_gif", gif.name),
                                          (document, doc, "file", name), (image, png, "image", png.name)):
            self.assertEqual((item["type"], item["filename"]), (kind, display))
            self.assertEqual(Path(item["path"]).read_bytes(), path.read_bytes())

    async def test_force_document_keeps_native_gif_and_no_empty_caption(self):
        image = self.write(self.images / "image.png", picture("PNG"))
        video = self.write(self.docs / "candidate.mp4", MP4_FTYP)
        gif = self.write(self.images / "moving.gif", picture("GIF", animated=True))
        still = self.write(self.images / "still.bin", picture("GIF"))
        self.assertTrue(await self.stage(image, video, gif, still, document=True))
        parts = ((image, "file"), (video, "file"), (gif, "native_gif"), (still, "native_gif"))
        for part, (source, kind) in zip(self.parts(), parts, strict=True):
            with self.subTest(source=source):
                self.assert_snapshot(part, source.name, source.read_bytes(), kind)

    async def test_revoked_ticket_stops_before_any_io_or_commit(self):
        self.service.route.return_value = "regranted"
        with patch("gateway.platforms.base.cache_image_from_url") as cache:
            self.assertFalse(await self.stage(self.docs / "unused", urls=["https://example.invalid/img.png"]))
            cache.assert_not_awaited()
        self.service.profiles.path.assert_not_called()
        self.service.pump.stage_parts.assert_not_called()
        self.assert_empty()

    async def test_denied_content_has_safe_hints_and_never_leaks_a_path_or_url(self):
        secret = self.write(self.owner / "cache/documents/owner-private.txt")
        memory = self.write(self.home / "memories/USER.md")
        with patch("gateway.platforms.base.cache_image_from_url") as cache:
            self.assertTrue(await self.stage(secret, memory, urls=["http://example.invalid/secret.png"]))
            cache.assert_not_awaited()
        parts = self.parts()
        self.assertEqual(len(parts), 3)
        self.assertIn("HTTPS", parts[2]["text"])
        for item in parts:
            self.assert_safe_notice(item, (secret, memory))
            self.assertNotIn("example.invalid", item["text"])
            self.assertNotIn("secret.png", item["text"])
        self.assert_empty()

    async def test_rejected_batch_and_precommit_cancellation_discard_unowned_files(self):
        source = self.write(self.docs / "keep.txt")
        self.service.pump.stage_parts.return_value = False
        self.assertFalse(await self.stage(source, caption="not accepted"))
        self.assert_empty()
        with patch("gateway.platforms.base.cache_image_from_url", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.stage(source, urls=["https://example.invalid/other.png"])
        self.service.pump.stage_parts.assert_called_once()
        self.assert_empty()
        self.assertTrue(source.is_file())

    async def test_cancelled_snapshot_is_reclaimed_when_copy_finishes(self):
        entered, release, discarded = threading.Event(), threading.Event(), threading.Event()
        copy, remove = self.spool.snapshot, self.spool.discard
        def slow_copy(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            return copy(*args, **kwargs)
        def cleanup(path):
            remove(path)
            discarded.set()
        with patch.object(self.spool, "snapshot", slow_copy), patch.object(self.spool, "discard", cleanup):
            task = asyncio.create_task(self.stage(self.write(self.docs / "slow.bin")))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
            self.assertTrue(await asyncio.to_thread(discarded.wait, 5))
        self.assert_empty()
        self.service.pump.stage_parts.assert_not_called()

    async def test_cancellation_during_commit_cannot_delete_queued_bytes(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        def commit(*_):
            entered.set()
            try:
                return release.wait(5)
            finally:
                finished.set()

        self.service.pump.stage_parts.side_effect = commit
        task = asyncio.create_task(self.stage(self.write(self.docs / "keep.txt")))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        self.assertTrue(await asyncio.to_thread(finished.wait, 3))
        self.assertEqual(Path(self.parts()[0]["path"]).read_bytes(), b"test")
