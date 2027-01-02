"""Pinned transport contract. No network, live data or certificates are needed."""
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
import unittest
from unittest.mock import patch

from nas_modes import nas_file_modes
from test_phone import BINDING, ENDPOINT, HEADERS, OTHER, Reply
from wechat_native.phone import Phone, PhoneError
from wechat_native.transport_media import _CHUNK


IDENT = "21" * 16
UPLOAD = "u_" + IDENT
MEDIA = "m_" + IDENT
CREATE = {"binding": BINDING, "upload_id": UPLOAD, "offset": 0}
EVENT = {"binding": BINDING, "event_id": "71" * 24, "type": "message",
         "data": {"kind": "file", "direction": "incoming"}}
DOC = "报价 单 #1 & +%（复核）.docx"
MP4_FTYP = b"\0\0\0\x18ftypisom\0\0\0\0isomavc1"


def capabilities(kind, direction, *, mime=None, limit=None):
    if kind != "video":
        return ()
    cap = dict(name=kind, enabled=True, direction=direction,
               max_bytes=limit or 128 << 20, mime_types=[mime or "video/mp4"])
    return (Reply({"binding": BINDING, **BINDING, "service": "ready", "hook": "ready"}),
            Reply({"binding": BINDING, "items": [cap]}))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def reference(data, kind="file", name=DOC, mime="application/octet-stream"):
    return dict(binding=BINDING, kind=kind, filename=name, bytes=len(data), sha256=digest(data),
                mime_type=mime, media_id=MEDIA, quality="original")


def pickup(data, **changes):
    obj = dict(event_id=EVENT["event_id"], state="ready", **reference(data))
    obj.update(changes)
    return Reply(obj)


def offset(value, status=204):
    reply = Reply(b"", status)
    del reply.headers["Content-Type"]
    reply.headers["Upload-Offset"] = str(value)
    return reply


def download(data, start=0, content=None):
    reply = Reply(data[start:] if content is None else content, 206, mime="application/octet-stream")
    reply.headers["ETag"] = '"' + digest(data) + '"'
    reply.headers["X-Content-SHA256"] = digest(data)
    reply.headers["Content-Length"] = str(len(data) - start)
    reply.headers["Content-Range"] = f"bytes {start}-{len(data)-1}/{len(data)}"
    return reply


class MediaTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.source = self.home / "staged"
        with patch("wechat_native.phone.ssl.SSLContext"):
            self.phone = Phone(ENDPOINT, self.home, BINDING)
        connection = patch("wechat_native.phone.http.client.HTTPSConnection")
        sleep = patch("wechat_native.transport_media.time.sleep")
        self.addCleanup(connection.stop)
        self.addCleanup(sleep.stop)
        self.conn = connection.start().return_value
        sleep.start()

    def wire(self, *responses):
        self.conn.reset_mock()
        self.conn.getresponse.side_effect = responses
        return self.conn.request.call_args_list

    def test_gateway_rediscovery_pending_uses_live_transport_generation(self):
        """Old adapter is still serving a turn while discovery imports fresh classes."""
        import wechat_native
        from wechat_native.updates.loader import Sources

        root = Path(wechat_native.__file__).parent
        alias = "_media_rediscovery_fixture"
        raw = b"# Playbook\n" + b"x" * 10229
        for signed in (False, True):
            with (self.subTest(signed=signed), patch.dict(sys.modules),
                  patch.object(sys, "meta_path", list(sys.meta_path)),
                  patch("wechat_native.phone.ssl.SSLContext")):
                if signed:
                    src = {f.relative_to(root).as_posix(): f.read_bytes()
                           for part in ("core", "hermes") for f in (root / part).glob("*.py")}
                    sys.meta_path.insert(0, Sources(alias, src))

                def discover():
                    for name in list(sys.modules):
                        if name.startswith(alias + "."):
                            del sys.modules[name]
                    package = sys.modules[alias] = ModuleType(alias)
                    package.__path__ = [] if signed else [str(root)]
                    return import_module(alias + ".hermes.inbound"), import_module(alias + ".core.phone")

                inbound, first = discover()
                phone = first.Phone(ENDPOINT, self.home, BINDING, check_media_size=lambda size: None)
                _, second = discover()
                self.assertIsNot(first.PhoneError, second.PhoneError)
                pending = Reply(dict(binding=BINDING, event_id=EVENT["event_id"], kind="file", state="pending"))
                calls = self.wire(pending, pickup(raw, filename="example_playbook.md"), download(raw))
                result = inbound._fetch(phone, EVENT, self.home, lambda: True)
                self.assertEqual(result["path"].read_bytes(), raw)
                self.assertEqual([c.args[0] for c in calls], ["POST", "POST", "GET"])
                self.assertEqual(calls[0].args, calls[1].args)
                self.assertIsNone(calls[0].kwargs["body"])
                self.assertIsNone(calls[1].kwargs["body"])
                # The upload side must catch the live connection's typed
                # errors after discovery too, then resume the same handle.
                calls = self.wire(Reply(CREATE, 201), TimeoutError(), offset(len(raw), 200), Reply(reference(raw)))
                uploaded = phone.upload_media(result["path"], "file", DOC)
                self.assertEqual(uploaded, dict(type="file", media_id=MEDIA, sha256=digest(raw)))
                self.assertEqual([c.args[0] for c in calls], ["POST", "PATCH", "HEAD", "POST"])
                self.assertEqual(calls[1].kwargs["body"], raw)

    def test_ambiguous_chunk_recovers_from_checkpoint_without_duplication(self):
        data = b"a" * _CHUNK + b"tail"
        self.source.write_bytes(data)
        calls = self.wire(Reply(CREATE, 201), TimeoutError(), offset(_CHUNK, 200),
                          offset(len(data)), Reply(reference(data)))
        ids = []
        out = self.phone.upload_media(self.source, "file", DOC, sha256=digest(data), checkpoint=ids.append)
        self.assertEqual(ids, [UPLOAD])
        self.assertEqual(out, {"type": "file", "media_id": MEDIA, "sha256": digest(data)})
        uri = "/v1/uploads/" + UPLOAD
        self.assertEqual([c.args for c in calls], [("POST", "/v1/uploads"), ("PATCH", uri),
                         ("HEAD", uri), ("PATCH", uri), ("POST", uri + "/complete")])
        self.assertFalse(HEADERS.keys() & calls[0].kwargs["headers"].keys())
        declaration = json.loads(calls[0].kwargs["body"])
        self.assertEqual(declaration, dict(binding=BINDING, filename=DOC, kind="file", bytes=len(data),
                                           mime_type="application/octet-stream", sha256=digest(data)))
        for call in calls[1:]:
            self.assertTrue(HEADERS.items() <= call.kwargs["headers"].items())
        self.assertEqual(calls[1].kwargs["headers"]["Content-Type"], "application/octet-stream")
        self.assertEqual(calls[1].kwargs["body"], data[:_CHUNK])
        self.assertEqual(calls[3].kwargs["headers"]["Upload-Offset"], str(_CHUNK))
        self.assertEqual(calls[3].kwargs["body"], b"tail")

    def test_cache_hit_skips_only_patch_and_still_validates_the_media_receipt(self):
        data = b"same attachment for two groups"
        self.source.write_bytes(data)
        cached = {**CREATE, "offset": len(data)}
        ids = []
        calls = self.wire(Reply(cached, 201), Reply(reference(data)))
        ref = self.phone.upload_media(self.source, "file", DOC, checkpoint=ids.append)
        self.assertEqual(ids, [UPLOAD])
        self.assertEqual(calls[0].kwargs["headers"]["X-Media-Reuse"], "1")
        self.assertEqual([c.args for c in calls], [("POST", "/v1/uploads"),
                                                   ("POST", "/v1/uploads/" + UPLOAD + "/complete")])
        self.assertEqual(ref, {"type": "file", "media_id": MEDIA, "sha256": digest(data)})
        self.wire(Reply(cached, 201), Reply(reference(b"different bytes")))
        with self.assertRaises(PhoneError):
            self.phone.upload_media(self.source, "file", DOC)
        self.wire(Reply({**cached, "offset": 1}, 201))
        with self.assertRaises(PhoneError):
            self.phone.upload_media(self.source, "file", DOC)

    def test_resume_after_restart_and_lost_complete(self):
        data = b"document"
        self.source.write_bytes(data)
        calls = self.wire(offset(3, 200), offset(len(data)), TimeoutError("do not log"))
        with self.assertRaises(PhoneError) as err:
            self.phone.upload_media(self.source, "file", DOC, upload_id=UPLOAD)
        self.assertEqual(err.exception.code, "transport")
        self.assertNotIn("do not log", str(err.exception))
        self.assertEqual(calls[1].kwargs["body"], data[3:])
        calls = self.wire(offset(len(data), 200), Reply(reference(data)))
        self.phone.upload_media(self.source, "file", DOC, upload_id=UPLOAD)
        self.assertEqual([c.args[0] for c in calls], ["HEAD", "POST"])
        self.assertEqual(calls[1].args[1], "/v1/uploads/" + UPLOAD + "/complete")

    def test_offset_conflict_may_probe_but_binding_conflict_stops(self):
        self.source.write_bytes(b"abc")
        failure = Reply({}, 409)
        failure.headers["X-Error-Code"] = "offset_mismatch"
        calls = self.wire(Reply(CREATE, 201), failure, offset(0, 200), offset(3), Reply(reference(b"abc")))
        self.phone.upload_media(self.source, "file", DOC)
        self.assertEqual([c.args[0] for c in calls], ["POST", "PATCH", "HEAD", "PATCH", "POST"])
        failure = Reply({}, 409)
        failure.headers["X-Error-Code"] = "binding_mismatch"
        calls = self.wire(Reply(CREATE, 201), failure)
        with self.assertRaises(PhoneError) as err:
            self.phone.upload_media(self.source, "file", DOC)
        self.assertEqual(err.exception.code, "binding_mismatch")
        self.assertEqual(len(calls), 2)

    def test_media_type_and_signature(self):
        for data, kind, name, mime in ((b"\x89PNG\r\n\x1a\n", "image", "图.png", "image/png"),
                                       (b"\xff\xd8\xff", "image", "图.jpg", "image/jpeg"),
                                       (b"GIF89a", "native_gif", "动.GIF", "image/gif")):
            self.source.write_bytes(data)
            calls = self.wire(Reply(CREATE, 201), offset(len(data)), Reply(reference(data, kind, name, mime)))
            self.assertEqual(self.phone.upload_media(self.source, kind, name)["type"], kind)
            self.assertEqual(json.loads(calls[0].kwargs["body"])["mime_type"], mime)
        self.wire()
        with self.assertRaises(PhoneError):
            self.phone.upload_media(self.source, "image", "bad.jpg")
        self.conn.request.assert_not_called()

    def test_preflight_rejects_unsafe_files_or_stale_digest(self):
        self.source.write_bytes(b"test")
        for name in ["", "..", "../file", "C:\\file", "\n", "a\x00.txt", "ab\u202e.doc", "长" * 86]:
            with self.assertRaises(PhoneError):
                self.phone.upload_media(self.source, "file", name)
        with self.assertRaises(PhoneError):
            self.phone.upload_media(self.source, "file", DOC, sha256="a" * 64)
        linked = self.home / "link"
        linked.symlink_to(self.source)
        with self.assertRaises(PhoneError):
            self.phone.upload_media(linked, "file", DOC)
        with self.source.open("wb") as f:
            f.truncate(1 << 31)
        with self.assertRaises(PhoneError) as err:
            self.phone.upload_media(self.source, "file", DOC)
        self.assertEqual(err.exception.code, "media_too_large")
        self.conn.request.assert_not_called()

    def test_revocation_after_checkpoint_stops_upload(self):
        self.source.write_bytes(b"abc")
        ids = []
        calls = self.wire(Reply(CREATE, 201))
        with self.assertRaises(PhoneError) as err:
            self.phone.upload_media(self.source, "file", DOC, checkpoint=ids.append, cancelled=lambda: bool(ids))
        self.assertEqual(err.exception.code, "cancelled")
        self.assertEqual(len(calls), 1)

    def test_upload_rejects_inconsistent_or_cross_epoch_responses(self):
        self.source.write_bytes(b"abc")
        for reply in (Reply({**CREATE, "binding": OTHER}, 201), Reply({**CREATE, "offset": False}, 201),
                      Reply({**CREATE, "upload_id": "../path"}, 201)):
            calls = self.wire(reply)
            with self.assertRaises(PhoneError):
                self.phone.upload_media(self.source, "file", DOC)
            self.assertEqual(len(calls), 1)
        for change in ({"binding": OTHER}, {"filename": "oops"}, {"sha256": "0" * 64},
                       {"bytes": False}, {"media_id": "m_" + "1" * 32}, {"quality": "thumbnail"}):
            self.wire(offset(3, 200), Reply({**reference(b"abc"), **change}))
            with self.assertRaises(PhoneError):
                self.phone.upload_media(self.source, "file", DOC, upload_id=UPLOAD)
        calls = self.wire(offset(4, 200))
        with self.assertRaises(PhoneError):
            self.phone.upload_media(self.source, "file", DOC, upload_id=UPLOAD)
        self.assertEqual(len(calls), 1)

    def test_quoted_media_uses_only_the_current_event_id_and_validates_the_original_kind(self):
        data = b"sample document"
        ref = dict(message_id="101", kind="file", available=True, event_id="other-event", path="/untrusted")
        quoted = {**EVENT, "data": dict(direction="incoming", kind="quote", message_id="102", quoted_media=True,
            sender_id="friend", conversation=dict(type="room", id="room@chatroom"), quoted=ref,
            mentions_self=True, mentions_verified=True, mentions_all=False, native_mentions=["self"])}
        calls = self.wire(pickup(data), download(data))
        with patch.object(self.phone, "validate_media_size") as size_policy:
            result = self.phone.fetch_quoted_media(quoted, self.home)
        size_policy.assert_called_once_with(len(data))
        self.assertEqual(result["path"].read_bytes(), data)
        self.assertEqual(calls[0].args, ("POST", "/v1/events/" + EVENT["event_id"] + "/media"))
        self.assertIsNone(calls[0].kwargs["body"])
        for reply in (pickup(data, event_id=ref["event_id"]), pickup(data, kind="image")):
            calls = self.wire(reply)
            with self.assertRaisesRegex(PhoneError, "invalid_media"):
                self.phone.fetch_quoted_media(quoted, self.home)
            self.assertEqual(len(calls), 1)
        calls = self.wire()
        with self.assertRaisesRegex(PhoneError, "invalid_event"):
            self.phone.fetch_quoted_media({**quoted, "data": {**quoted["data"], "mentions_verified": False}}, self.home)
        self.assertFalse(calls)

    def test_direct_quote_only_posts_the_verified_outer_event(self):
        data = b"# Playbook"
        ref = dict(message_id="901", kind="file", available=True, event_id="untrusted", path="/untrusted")
        outer = dict(direction="incoming", kind="quote", message_id="902", quoted_media=True,
                     sender_id="friend", conversation=dict(type="contact", id="friend"), quoted=ref,
                     mentions_self=False, mentions_verified=False, mentions_all=False, native_mentions=[])
        calls = self.wire(pickup(data, filename="example.md"), download(data))
        result = self.phone.fetch_quoted_media(dict(EVENT, data=outer), self.home)
        self.assertEqual(result["path"].read_bytes(), data)
        self.assertEqual(calls[0].args, ("POST", f"/v1/events/{EVENT['event_id']}/media"))
        self.assertIsNone(calls[0].kwargs["body"])
        calls = self.wire()
        for changes in (dict(sender_id="someone_else"), dict(mentions_verified=True),
                        dict(room_grant=True), dict(quoted_media=False), dict(native_mentions=["friend"])):
            with self.assertRaisesRegex(PhoneError, "invalid_event"):
                self.phone.fetch_quoted_media(dict(EVENT, data={**outer, **changes}), self.home)
        self.assertFalse(calls)

    def test_fetch_resumes_with_strong_etag_and_verifies_before_publish(self):
        data = b"sample document"
        calls = self.wire(pickup(data), download(data, content=data[:3]), download(data, start=3))
        result = self.phone.fetch_media(EVENT, self.home)
        self.assertEqual(result["filename"], DOC)
        self.assertEqual(result["path"].suffix, ".docx")
        self.assertEqual(result["path"].read_bytes(), data)
        self.assertEqual(result["path"].stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.home.iterdir()), [result["path"]])
        self.assertEqual(calls[0].args, ("POST", f"/v1/events/{EVENT['event_id']}/media"))
        self.assertIsNone(calls[0].kwargs["body"])
        for call in calls:
            self.assertTrue(HEADERS.items() <= call.kwargs["headers"].items())
        for call, start in zip(calls[1:], [0, 3]):
            self.assertEqual(call.args, ("GET", "/v1/media/" + MEDIA))
            self.assertEqual(call.kwargs["headers"]["Range"], f"bytes={start}-{len(data)-1}")
            self.assertEqual(call.kwargs["headers"]["If-Range"], '"' + digest(data) + '"')

    def test_nas_download_publishes_non_executable_attachment(self):
        data = b"sample document"
        self.wire(pickup(data), download(data))
        with nas_file_modes():
            result = self.phone.fetch_media(EVENT, self.home)
        self.assertEqual(result["path"].stat().st_mode & 0o7777, 0o600)

    def test_transfer_denied_during_read_does_not_resume_or_publish(self):
        denied = Reply({}, 503)
        denied.headers["X-Error-Code"] = "scope_denied"
        calls = self.wire(pickup(b"sample"), denied)
        with self.assertRaisesRegex(PhoneError, "scope_denied"):
            self.phone.fetch_media(EVENT, self.home)
        self.assertEqual([c.args[0] for c in calls], ["POST", "GET"])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_non_ready_never_fetches_bytes(self):
        for state, expected in (("pending", "media_pending"), ("unavailable", "media_unavailable"),
                                ("too_large", "media_too_large"), ("thumbnail", "thumbnail_only")):
            calls = self.wire(Reply(dict(binding=BINDING, event_id=EVENT["event_id"], state=state, kind="file")))
            with self.assertRaises(PhoneError) as err:
                self.phone.fetch_media(EVENT, self.home)
            self.assertEqual((err.exception.status, err.exception.code), (200, expected))
            self.assertEqual(len(calls), 1)
        for status, expected in ((404, "media_event_missing"), (410, "media_expired"),
                                 (413, "media_too_large"), (422, "invalid_media")):
            self.wire(Reply({}, status))
            with self.assertRaises(PhoneError) as err:
                self.phone.fetch_media(EVENT, self.home)
            self.assertEqual((err.exception.status, err.exception.code), (status, expected))

    def test_ready_event_with_missing_or_expired_bytes_keeps_exact_failure(self):
        for status, expected in ((404, "media_handle_missing"), (410, "media_expired")):
            calls = self.wire(pickup(b"test"), Reply({}, status))
            with self.assertRaises(PhoneError) as err:
                self.phone.fetch_media(EVENT, self.home)
            self.assertEqual((err.exception.status, err.exception.code), (status, expected))
            self.assertEqual([c.args[0] for c in calls], ["POST", "GET"])
            self.assertEqual(list(self.home.iterdir()), [])

    def test_media_missing_status_cannot_mask_an_explicit_denial(self):
        for status, code in ((404, "scope_denied"), (410, "binding_mismatch"), (422, "target_denied")):
            denied = Reply({}, status)
            denied.headers["X-Error-Code"] = code
            calls = self.wire(denied)
            with self.assertRaises(PhoneError) as err:
                self.phone.fetch_media(EVENT, self.home)
            self.assertEqual((err.exception.status, err.exception.code), (status, code))
            self.assertEqual(len(calls), 1)

    def test_verified_originals_use_mime_not_untrusted_extension(self):
        for data, kind, mime, suffix in [(b"\x89PNG\r\n\x1a\n", "image", "image/png", ".png"),
                                         (b"GIF89a", "native_gif", "image/gif", ".gif"),
                                         (MP4_FTYP, "video", "video/mp4", ".mp4")]:
            self.wire(*capabilities(kind, "receive"), pickup(data, kind=kind, mime_type=mime), download(data))
            event = {**EVENT, "data": {**EVENT["data"], "kind": kind}}
            obj = self.phone.fetch_media(event, self.home)
            self.assertEqual(obj["path"].suffix, suffix)
            self.assertEqual(obj["filename"], DOC)
            self.assertEqual(obj["sha256"], digest(data))

    def test_sticker_receive_codecs_do_not_relax_native_gif_sends(self):
        event = dict(EVENT, data=dict(EVENT["data"], kind="native_gif"))
        for raw, mime, suffix in ((b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
                                  (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
                                  (b"RIFF\x0c\x00\x00\x00WEBPVP8L\x00\x00\x00\x00", "image/webp", ".webp")):
            with self.subTest(mime=mime):
                self.wire(pickup(raw, kind="native_gif", filename="misleading.gif", mime_type=mime), download(raw))
                obj = self.phone.fetch_media(event, self.home)
                self.assertEqual(obj["path"].suffix, suffix)
                self.assertEqual(obj["path"].read_bytes(), raw)
                self.wire(pickup(raw, kind="native_gif", mime_type="image/gif"), download(raw))
                with self.assertRaisesRegex(PhoneError, "invalid_media"):
                    self.phone.fetch_media(event, self.home)
                calls = self.wire()
                self.source.write_bytes(raw)
                with self.assertRaisesRegex(PhoneError, "invalid_media"):
                    self.phone.upload_media(self.source, "native_gif", "mislabeled.gif")
                self.assertFalse(calls)

    def test_video_wire_mime_and_size_cap(self):
        from wechat_native.transport_media import _size

        self.source.write_bytes(MP4_FTYP)
        name = "视频 1.mp4"
        calls = self.wire(*capabilities("video", "send"), Reply(CREATE, 201), offset(len(MP4_FTYP)),
                          Reply(reference(MP4_FTYP, "video", name, "video/mp4")))
        expected = {"type": "video", "media_id": MEDIA, "sha256": digest(MP4_FTYP)}
        self.assertEqual(self.phone.upload_media(self.source, "video", name), expected)
        self.assertEqual(json.loads(calls[2].kwargs["body"])["mime_type"], "video/mp4")
        self.assertEqual(calls[3].kwargs["body"], MP4_FTYP)
        for kind in ("native_gif", "image", "file", "video"):
            _size(kind, (1 << 31) - 1)
            with self.assertRaises(PhoneError):
                _size(kind, 1 << 31)
        self.wire(*capabilities("video", "send", limit=1 << 30))
        self.assertEqual(self.phone.require_capability("video", "send")["max_bytes"], 1 << 30)

    def test_explicit_decline_before_allocation_can_negotiate_file(self):
        data = b"GIF89a"
        self.source.write_bytes(data)
        error = Reply({}, 422)
        error.headers["X-Error-Code"] = "invalid_media"
        ids = []
        calls = self.wire(error, Reply(CREATE, 201), offset(len(data)), Reply(reference(data)))
        self.assertEqual(self.phone.upload_media(self.source, "native_gif", DOC, checkpoint=ids.append)["type"], "file")
        self.assertEqual(ids, [UPLOAD])
        self.assertEqual([json.loads(call.kwargs["body"])["kind"] for call in calls[:2]], ["native_gif", "file"])
        for refused in (Reply({}, 422), Reply({}, 403), TimeoutError()):
            calls = self.wire(refused)
            with self.assertRaises(PhoneError):
                self.phone.upload_media(self.source, "native_gif", DOC)
            self.assertEqual(len(calls), 1)

    def test_native_candidate_can_complete_as_same_original_file_only(self):
        for kind, data in (("image", b"\xff\xd8\xff"), ("native_gif", b"GIF89a"), ("video", MP4_FTYP)):
            name = "附件 01.mp4"
            self.source.write_bytes(data)
            plain = reference(data, name=name)
            calls = self.wire(*capabilities(kind, "send"), Reply(CREATE, 201), offset(len(data)), Reply(plain))
            result = self.phone.upload_media(self.source, kind, name)
            self.assertEqual(result, dict(type="file", media_id=MEDIA, sha256=digest(data)))
            self.assertEqual([c.args[0] for c in calls if c.args[0] != "GET"], ["POST", "PATCH", "POST"])
            self.assertEqual(json.loads(calls[-3].kwargs["body"])["kind"], kind)
            calls = self.wire(offset(len(data), 200), Reply(plain))
            self.assertEqual(self.phone.upload_media(self.source, kind, name, upload_id=UPLOAD), result)
            self.assertEqual([c.args[0] for c in calls], ["HEAD", "POST"])
            for delta in (dict(filename="changed"), dict(sha256="0" * 64), dict(bytes=1),
                          dict(mime_type="application/pdf"), dict(kind="file", media_id="m_" + "2" * 32),
                          dict(binding=OTHER), dict(kind="voice")):
                with self.subTest(kind=kind, delta=delta):
                    calls = self.wire(offset(len(data), 200), Reply({**plain, **delta}))
                    with self.assertRaises(PhoneError):
                        self.phone.upload_media(self.source, kind, name, upload_id=UPLOAD)
                    self.assertEqual(len(calls), 2)

    def test_network_or_bad_digest_never_triggers_a_second_upload(self):
        self.source.write_bytes(MP4_FTYP)
        for error in (TimeoutError(), Reply({}, 403), Reply({}, 409), Reply({}, 422)):
            calls = self.wire(*capabilities("video", "send"), Reply(CREATE, 201), offset(len(MP4_FTYP)), error)
            with self.assertRaises(PhoneError):
                self.phone.upload_media(self.source, "video")
            self.assertEqual([c.args[0] for c in calls], ["GET", "GET", "POST", "PATCH", "POST"])

    def test_voice_bytes_and_truncated_video_are_rejected(self):
        for payload, kind in ((b"RIFFwave-file", "voice"), (MP4_FTYP[:12], "video"),
                              (b"\x00\x00\x00\x10ftypqt  isom", "video")):
            self.source.write_bytes(payload)
            with self.subTest(kind=kind), self.assertRaises(PhoneError):
                self.phone.upload_media(self.source, kind)
        event = {**EVENT, "data": {**EVENT["data"], "kind": "voice"}}
        with self.assertRaises(PhoneError):
            self.phone.fetch_media(event, self.home)
        self.conn.request.assert_not_called()
        self.wire(*capabilities("video", "receive"),
                  pickup(b"RIFFwave-file", kind="video", mime_type="video/mp4"), download(b"RIFFwave-file"))
        with self.assertRaises(PhoneError):
            self.phone.fetch_media({**EVENT, "data": {**EVENT["data"], "kind": "video"}}, self.home)
        self.assertEqual(list(self.home.iterdir()), [self.source])

    def test_video_honours_directional_limits_before_transferring_any_bytes(self):
        self.source.write_bytes(MP4_FTYP)
        calls = self.wire(*capabilities("video", "send", limit=5), Reply(CREATE, 201), offset(len(MP4_FTYP)),
                          Reply(reference(MP4_FTYP, name=self.source.name)))
        self.assertEqual(self.phone.upload_media(self.source, "video")["type"], "file")
        self.assertEqual(json.loads(calls[2].kwargs["body"])["kind"], "file")
        event = {**EVENT, "data": {**EVENT["data"], "kind": "video"}}
        calls = self.wire(*capabilities("video", "receive", limit=5),
                          pickup(MP4_FTYP, kind="video", mime_type="video/mp4"))
        with self.assertRaises(PhoneError) as err:
            self.phone.fetch_media(event, self.home)
        self.assertEqual(err.exception.code, "media_too_large")
        self.assertEqual([c.args[0] for c in calls], ["GET", "GET", "POST"])
        self.assertEqual(list(self.home.iterdir()), [self.source])

    def test_fetch_rejects_cross_epoch_or_malformed_data(self):
        for change in ({"binding": OTHER}, {"event_id": "../a"}, {"type": "message.revoked"}):
            with self.assertRaises(PhoneError):
                self.phone.fetch_media({**EVENT, **change}, self.home)
        self.conn.request.assert_not_called()
        for change in ({"event_id": "other"}, {"binding": OTHER}, {"quality": "thumbnail"},
                       {"kind": "image"}, {"media_id": "../file"}, {"filename": "../../a"},
                       {"bytes": True}, {"bytes": 1 << 31}, {"sha256": "not a digest"}):
            calls = self.wire(pickup(b"test", **change))
            with self.assertRaises(PhoneError):
                self.phone.fetch_media(EVENT, self.home)
            self.assertEqual(len(calls), 1)
        self.assertFalse(list(self.home.iterdir()))

    def test_download_rejects_damaged_or_ambiguous_bytes_and_cleans_up(self):
        raw = b"abcd"
        self.wire(pickup(raw), Reply(raw, status=200, mime="application/octet-stream"))
        with self.assertRaises(PhoneError) as err:
            self.phone.fetch_media(EVENT, self.home)
        self.assertEqual(err.exception.code, "invalid_media")
        for header in ("ETag", "Content-Range", "Content-Length", "X-Content-SHA256", "Content-Encoding"):
            res = download(raw)
            res.headers[header] = "conflicting"
            self.wire(pickup(raw), res)
            with self.assertRaises(PhoneError):
                self.phone.fetch_media(EVENT, self.home)
        self.wire(pickup(raw), download(raw, content=b"abcc"))
        with self.assertRaises(PhoneError):
            self.phone.fetch_media(EVENT, self.home)
        self.wire(pickup(raw, kind="image", mime_type="image/jpeg"), download(raw))
        with self.assertRaises(PhoneError):
            self.phone.fetch_media({**EVENT, "data": {**EVENT["data"], "kind": "image"}}, self.home)
        calls = self.wire(pickup(raw), TimeoutError(), TimeoutError(), TimeoutError())
        with self.assertRaises(PhoneError) as err:
            self.phone.fetch_media(EVENT, self.home)
        self.assertEqual(err.exception.code, "transport")
        self.assertEqual(len(calls), 4)
        self.assertFalse(list(self.home.iterdir()))

    def test_download_refuses_public_directory(self):
        os.chmod(self.home, 0o755)
        calls = self.wire(pickup(b"test"))
        with self.assertRaises(PhoneError) as err:
            self.phone.fetch_media(EVENT, self.home)
        self.assertEqual(err.exception.code, "media_storage")
        self.assertEqual(len(calls), 1)
