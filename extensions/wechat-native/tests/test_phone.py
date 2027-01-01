"""Offline wire-format tests. All sockets and certificate operations are mocked."""
import io
import json
import ssl
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from wechat_native.phone import Phone, PhoneError


BINDING = {"ledger_id": "l1", "installation_id": "i1", "account_id": "a1", "binding_epoch": 1}
HEADERS = {"X-Ledger-Id": "l1", "X-Installation-Id": "i1", "X-Account-Id": "a1", "X-Binding-Epoch": "1"}
OTHER = {**BINDING, "binding_epoch": 2}
ACTION = {"binding": BINDING, "action_id": "act_01", "state": "unknown"}
EVENT = {"binding": BINDING, "seq": 7, "event_id": "evt_1", "type": "message", "data": {}}
PAGE = {"binding": BINDING, "items": [EVENT], "next_after": 7, "has_more": False}
ENDPOINT = "https://gateway.invalid:38443/v1/"


class Reply(io.BytesIO):
    def __init__(self, obj, status=200, mime="application/json"):
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        super().__init__(data)
        self.length = len(data)
        self.headers = Message()
        self.headers["Content-Type"] = mime
        self.status = status


class PhoneTests(unittest.TestCase):
    def setUp(self):
        tls = patch("wechat_native.phone.ssl.SSLContext")
        client = patch("wechat_native.phone.http.client.HTTPSConnection")
        self.addCleanup(tls.stop)
        self.addCleanup(client.stop)
        self.tls = tls.start()
        self.client = client.start()
        self.conn = self.client.return_value
        self.phone = Phone(ENDPOINT, Path("pairing"), BINDING)

    def reply(self, *args, **kwargs):
        res = Reply(*args, **kwargs)
        self.conn.getresponse.return_value = res
        return res

    def request(self, method, path, bound=True):
        call = self.conn.request.call_args
        self.assertEqual(call.args, (method, "/v1/" + path))
        fields = call.kwargs["headers"]
        self.assertEqual({k: fields[k] for k in HEADERS if k in fields}, HEADERS if bound else {})
        return fields, call.kwargs["body"]

    def test_tls_and_fixed_binding(self):
        self.tls.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        ctx = self.tls.return_value
        self.assertEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_3)
        ctx.load_verify_locations.assert_called_once_with(cafile="pairing/ca.pem")
        ctx.load_cert_chain.assert_called_once_with("pairing/client.pem", "pairing/client.key", password=b"")
        self.phone.binding.update(OTHER)
        self.reply({"binding": BINDING, **BINDING, "hook": "ready"})
        self.assertEqual(self.phone.status()["hook"], "ready")
        self.request("GET", "status", bound=False)
        self.client.assert_called_once_with("gateway.invalid", 38443, context=ctx, timeout=12)
        self.conn.close.assert_called_once()

    def test_wrong_generation_or_outer_status(self):
        for data in ({"binding": OTHER}, {"binding": None},
                     {"binding": {**BINDING, "binding_epoch": True}}, {"installation_id": "i2"}):
            self.reply({"binding": BINDING, **BINDING, **data})
            with self.assertRaises(PhoneError) as err:
                self.phone.status()
            self.assertEqual(err.exception.status, 409)

    def test_unsafe_endpoint_and_header_rejected_before_request(self):
        for endpoint in ("http://bad", "https://a@b", "https://host/v1/../../", "https://host?key",
                         "https://host:65536", "https://host#token", "https://bad\r\nhost"):
            with self.assertRaises(PhoneError):
                Phone(endpoint, Path("."), BINDING)
        for bad in ({"account_id": "line\r\n"}, {"ledger_id": "one,two"}, {"binding_epoch": False}):
            with self.assertRaises(PhoneError):
                Phone(ENDPOINT, Path("."), {**BINDING, **bad})
        self.client.assert_not_called()

    def test_page_then_explicit_ack(self):
        self.reply(PAGE)
        self.assertEqual(self.phone.page(6), PAGE)
        fields, _ = self.request("GET", "events?after=6&limit=50")
        self.assertEqual(fields["X-Wechat-Room-Grants"], "1")
        self.assertEqual(fields["X-WeChat-Direct-Quotes"], "1")
        self.assertEqual(self.conn.request.call_count, 1)
        self.reply({"binding": BINDING, "after": 7})
        self.phone.ack(7)
        fields, body = self.request("POST", "events/ack")
        self.assertEqual(json.loads(body), {"after": 7})
        self.assertEqual(fields["Content-Type"], "application/json")
        self.reply({"binding": BINDING, "after": 8})
        with self.assertRaises(PhoneError):
            self.phone.ack(7)

    def test_favorites_are_bound_posts_and_writes_are_not_retried(self):
        request = {"origin_event_id": "e" * 48, "kind": "text", "text": "P3"}
        self.reply({"binding": BINDING, "items": []})
        self.assertEqual(self.phone.favorites_query(request)["items"], [])
        fields, body = self.request("POST", "favorites/query")
        self.assertNotIn("Idempotency-Key", fields)
        self.assertEqual(json.loads(body), request)
        self.reply({}, status=504)
        with self.assertRaises(PhoneError) as err:
            self.phone.favorites_add(request, "same-key")
        self.assertEqual(err.exception.status, 504)
        fields, body = self.request("POST", "favorites")
        self.assertEqual(fields["Idempotency-Key"], "same-key")
        self.assertEqual(json.loads(body), request)
        self.assertEqual(self.conn.request.call_count, 2)
        self.reply({"binding": OTHER, "items": []})
        with self.assertRaises(PhoneError) as err:
            self.phone.favorites_query(request)
        self.assertEqual(err.exception.status, 409)

    def test_page_gap_or_cross_binding_stops_consumption(self):
        for data in ({"items": [{**EVENT, "seq": 8}]}, {"items": [{**EVENT, "binding": OTHER}]},
                     {"items": [{**EVENT, "type": "action.changed", "data": {**ACTION, "binding": OTHER}}]},
                     {"next_after": 8}, {"items": [], "next_after": 6, "has_more": True}):
            self.reply({**PAGE, **data})
            with self.assertRaises(PhoneError):
                self.phone.page(6)
        self.reply({}, status=410)
        with self.assertRaises(PhoneError) as err:
            self.phone.page(6)
        self.assertEqual(err.exception.status, 410)
        self.assertTrue(all(call.args[0] == "GET" for call in self.conn.request.call_args_list))

    def test_sse_hints_ignore_duplicates_and_end_on_maintenance_tick(self):
        hint = b"event: hint\ndata: %d\n\n"
        beat = b": heartbeat\r\n\r\n"
        res = self.reply(hint % 6 + hint % 7 + hint % 7 + beat + beat + hint % 8, mime="text/event-stream")
        self.assertEqual(list(self.phone.hints(6)), [7])
        self.assertTrue(res.closed)
        headers, _ = self.request("GET", "events/stream")
        self.assertEqual(headers["Accept"], "text/event-stream")
        self.assertEqual(self.conn.request.call_count, 1)

    def test_eof_or_malformed_sse_does_not_reconnect(self):
        self.reply(b"", mime="text/event-stream")
        self.assertEqual(list(self.phone.hints(6)), [])
        for raw in (b"event: hint\ndata: 5\n\n", b"event: hint\ndata: 7\n", b"x" * 1024):
            self.reply(raw, mime="text/event-stream")
            with self.assertRaises(PhoneError):
                list(self.phone.hints(6))
        self.assertEqual(self.conn.request.call_count, 4)
        self.assertEqual(self.conn.close.call_count, 4)

    def test_directory_encodes_query_and_restricts_room_identifier(self):
        self.reply({"binding": BINDING, "items": [], "next_cursor": "opaque"})
        self.assertEqual(self.phone.contacts(q="阿 &+", cursor="a/b=")["next_cursor"], "opaque")
        url = urlsplit(self.conn.request.call_args.args[1])
        self.assertEqual(url.path, "/v1/contacts")
        self.assertEqual(parse_qs(url.query), {"q": ["阿 &+"], "cursor": ["a/b="], "limit": ["50"]})
        self.reply({"binding": BINDING, "items": []})
        self.phone.members("group@chatroom")
        self.request("GET", "rooms/group@chatroom/members?limit=50")
        with self.assertRaises(PhoneError):
            self.phone.members("../test@chatroom")
        with self.assertRaises(PhoneError):
            self.phone.contacts(limit=201)
        self.assertEqual(self.conn.request.call_count, 2)

    def test_people_replace_checks_returned_set(self):
        self.reply({"binding": BINDING, "people": ["a", "b"]})
        self.phone.replace_people(["b", "a"])
        _, body = self.request("PUT", "people")
        self.assertEqual(json.loads(body), {"people": ["b", "a"]})
        self.reply({"binding": BINDING, "people": []})
        self.assertEqual(self.phone.people(), [])
        self.request("GET", "people")
        self.reply({"binding": BINDING, "people": ["stranger"]})
        with self.assertRaises(PhoneError):
            self.phone.replace_people([])

    def test_independent_room_grants_roundtrip_and_capability_discovery(self):
        room = "123@chatroom"
        capability = {"name": "room_grants", "direction": "receive", "enabled": True}
        self.conn.getresponse.side_effect = [
            Reply({"binding": BINDING, **BINDING, "hook": "ready", "service": "ready"}),
            Reply({"binding": BINDING, "items": [capability]}),
            Reply({"binding": BINDING, "people": ["owner"], "rooms": [room]}),
        ]
        self.assertEqual(self.phone.require_capability("room_grants", "receive"), capability)
        self.phone.replace_people(["owner"], rooms=[room])
        fields, body = self.request("PUT", "people")
        self.assertEqual(fields["X-Wechat-Room-Grants"], "1")
        self.assertEqual(json.loads(body), {"people": ["owner"], "rooms": [room]})
        for extra in ({}, {"rooms": None}, {"rooms": []}, {"rooms": [room, room]}, {"rooms": ["x@chatroom"]}):
            self.conn.getresponse.side_effect = [Reply({"binding": BINDING, "people": ["owner"], **extra})]
            with self.assertRaises(PhoneError):
                self.phone.replace_people(["owner"], rooms=[room])

    def test_room_revocation_explicit_with_new_daemon_and_compatible_with_old_phone(self):
        people = {"people": ["owner"]}
        for previous, expected in (({"rooms": ["a@chatroom"]}, {"rooms": []}), ({}, {})):
            self.conn.getresponse.side_effect = [Reply({"binding": BINDING, **people, **previous}),
                                                 Reply({"binding": BINDING, **people, **expected})]
            self.phone.replace_people(["owner"], rooms=[])
            _, body = self.request("PUT", "people")
            self.assertEqual(json.loads(body), {**people, **expected})
        # No fallback when the phone fails to acknowledge an explicit clear.
        self.conn.getresponse.side_effect = [Reply({"binding": BINDING, **people, "rooms": ["a@chatroom"]}),
                                             Reply({"binding": BINDING, **people})]
        with self.assertRaises(PhoneError):
            self.phone.replace_people(["owner"], rooms=[])

    def test_group_grant_limits_do_not_share_a_count_or_the_control_body_limit(self):
        people = [str(i).zfill(128) for i in range(500)]
        rooms = [person + "@chatroom" for person in people]
        for invalid in (["person"], rooms + ["extra@chatroom"], rooms[:1] * 2, ["../a@chatroom"], [False]):
            with self.assertRaises(PhoneError):
                self.phone.replace_people(people, rooms=invalid)
        self.conn.request.assert_not_called()
        self.reply({"binding": BINDING, "people": people, "rooms": rooms})
        self.phone.replace_people(people, rooms=rooms)
        _, body = self.request("PUT", "people")
        self.assertGreater(len(body), 65536)
        self.assertEqual(json.loads(body), {"people": people, "rooms": rooms})

    def test_actions_only_post_once_and_reconcile_original_id(self):
        self.reply(ACTION, status=202)
        request = {"action": "send", "reply_to_event_id": "evt_1"}
        self.assertEqual(self.phone.submit("k", request), ACTION)
        fields, body = self.request("POST", "actions", bound=False)
        self.assertEqual(json.loads(body), {"binding": BINDING, **request})
        self.assertNotIn("binding", request)
        self.assertEqual(fields["Idempotency-Key"], "k")
        self.reply(ACTION)
        self.assertEqual(self.phone.by_key("k")["state"], "unknown")
        self.assertEqual(self.request("GET", "actions/by-key")[0]["Idempotency-Key"], "k")
        self.reply({**ACTION, "state": "sent"})
        self.assertEqual(self.phone.reconcile("act_01")["state"], "sent")
        self.assertIsNone(self.request("POST", "actions/act_01/reconcile")[1])
        self.reply({**ACTION, "action_id": "act_02"})
        with self.assertRaises(PhoneError):
            self.phone.reconcile("act_01")
        self.reply({}, status=404)
        self.assertIsNone(self.phone.by_key("k"))
        self.assertEqual(self.conn.request.call_count, 5)

    def test_capability_checks_are_bound_directional_and_fresh(self):
        ready = {"binding": BINDING, **BINDING, "service": "ready", "hook": "ready"}
        active = {"name": "quote", "direction": "receive", "enabled": True}

        def negotiate(items, binding=BINDING):
            self.conn.getresponse.side_effect = [Reply(ready), Reply({"binding": binding, "items": items})]
            return self.phone.require_capability("quote", "receive")

        self.assertEqual(negotiate([active]), active)
        self.request("GET", "capabilities")
        for items in ([], [active, active], [dict(active, direction="send")], [dict(active, enabled=False)]):
            with self.assertRaises(PhoneError) as error:
                negotiate(items)
            self.assertEqual(error.exception.code, "unsupported_capability")
        with self.assertRaises(PhoneError) as transient:
            negotiate([dict(name="text", direction="send", enabled=False, disabled_reason="wechat_not_ready")])
        self.assertEqual((transient.exception.code, transient.exception.status), ("not_ready", 503))
        with self.assertRaises(PhoneError) as err:
            negotiate([active], OTHER)
        self.assertEqual(err.exception.code, "binding_mismatch")
        self.conn.getresponse.side_effect = [Reply(dict(ready, hook="offline"))]
        with self.assertRaises(PhoneError) as err:
            self.phone.require_capability("voice", "receive")
        self.assertEqual(err.exception.status, 503)
        self.request("GET", "status", bound=False)

    def test_typing_negotiation_does_not_post(self):
        ready = {"binding": BINDING, **BINDING, "service": "ready", "hook": "ready"}
        active = {"name": "typing", "direction": "send", "enabled": True}
        self.conn.getresponse.side_effect = [Reply(ready), Reply({"binding": BINDING, "items": [active]}),
                                            Reply(ready), Reply({"binding": BINDING, "items": []})]
        self.assertEqual(self.phone.require_capability("typing", "send", timeout=2), active)
        with self.assertRaises(PhoneError) as err:
            self.phone.require_capability("typing", "send", timeout=2)
        self.assertEqual(err.exception.code, "unsupported_capability")
        self.assertEqual([call.args for call in self.conn.request.call_args_list],
                         [("GET", "/v1/status"), ("GET", "/v1/capabilities")] * 2)
        self.assertTrue(all(call.kwargs["timeout"] == 2 for call in self.client.call_args_list))

    def test_room_mention_capability_is_directional(self):
        ready = {"binding": BINDING, **BINDING, "service": "ready", "hook": "ready"}
        active = {"name": "room_mention", "direction": "send", "enabled": True}
        self.conn.getresponse.side_effect = [Reply(ready), Reply({"binding": BINDING, "items": [active]}),
                                            Reply(ready), Reply({"binding": BINDING, "items": []})]
        with self.assertRaises(PhoneError):
            self.phone.require_capability("room_mention", "receive")
        self.conn.request.assert_not_called()
        self.assertEqual(self.phone.require_capability("room_mention", "send"), active)
        with self.assertRaises(PhoneError) as err:
            self.phone.require_capability("room_mention", "send")
        self.assertEqual(err.exception.code, "unsupported_capability")
        self.assertEqual([call.args for call in self.conn.request.call_args_list],
                         [("GET", "/v1/status"), ("GET", "/v1/capabilities")] * 2)

    def test_mention_post_requires_a_proof_and_a_single_room(self):
        request = {"action": "send", "binding": BINDING, "target": {"type": "room", "id": "123@chatroom"},
                   "content": {"type": "mention", "member_id": "wxid_member", "text": "@演示\u2005测试"},
                   "offline_policy": "reject", "deadline": "2027-01-15T08:00:00+00:00"}
        proof = dict(channel="webui", owner_id="wxid_owner", confirmation="b" * 64,
                     origin_event_id="", secret=bytes([161]) * 32)
        with self.assertRaises(PhoneError):
            self.phone.submit("key", request)
        for attempt in ({"channel": "forged"}, {"confirmation": ""}):
            with self.assertRaises(PhoneError):
                self.phone.submit_delivery("key", request, **{**proof, **attempt})
        for update in ({"target": {"type": "contact", "id": "wxid_member"}},
                       {"offline_policy": "queue_until_deadline"}, {"depends_on_action_id": "invalid/id"},
                       {"content": {**request["content"], "type": "text"}},
                       {"content": {**request["content"], "member_id": "all"}}):
            with self.assertRaises(PhoneError):
                self.phone.submit_delivery("key", {**request, **update}, **proof)
        self.conn.request.assert_not_called()
        self.reply(ACTION, status=202)
        self.assertEqual(self.phone.submit_delivery("key", request, **proof), ACTION)
        _, body = self.request("POST", "actions", bound=False)
        sent = json.loads(body)
        self.assertEqual(sent["content"], request["content"])
        self.assertRegex(sent["delivery"]["signature"], "^[a-f0-9]{64}$")
        self.conn.request.assert_called_once()

    def test_batch_and_cron_mention_preserve_members_and_authenticated_dependency(self):
        request = {"action": "send", "binding": BINDING, "target": {"type": "room", "id": "123@chatroom"},
                   "content": {"type": "mention", "member_ids": ["wxid_a", "wxid_b"], "text": "@甲\u2005@乙\u2005"},
                   "offline_policy": "reject", "deadline": "2027-01-15T08:00:00+00:00", "depends_on_action_id": "act"}
        proof = dict(channel="cron", owner_id="wxid_owner", confirmation="b" * 64,
                     origin_event_id="", secret=bytes([161]) * 32)
        for invalid in ({"member_ids": []}, {"member_ids": ["wxid_a"]}, {"member_ids": ["wxid_a", "wxid_a"]},
                        {"member_id": "wxid_a"}, {"text": "@乙\u2005"}, {"text": "@甲\u2005@乙\u2005" + "x" * 8000},
                        {"member_ids": ["wxid_a", "Everyone"]}, {"member_ids": ["wxid_a", "invalid\nid"]},
                        {"member_ids": ["wxid_a", "all"]}, {"type": "text"}):
            with self.subTest(change=invalid.keys()), self.assertRaises(PhoneError):
                self.phone.submit_delivery("key", dict(request, content=dict(request["content"], **invalid)), **proof)
        self.conn.request.assert_not_called()
        self.reply(ACTION, status=202)
        self.assertEqual(self.phone.submit_delivery("key", request, **proof), ACTION)
        _, body = self.request("POST", "actions", bound=False)
        sent = json.loads(body)
        self.assertEqual(sent["content"], request["content"])
        self.assertEqual(sent["delivery"]["channel"], "cron")
        self.assertEqual(sent["depends_on_action_id"], "act")
        self.assertRegex(sent["delivery"]["signature"], "^[a-f0-9]{64}$")

    def test_new_phone_capabilities_are_advertised_individually(self):
        ready = {"binding": BINDING, **BINDING, "service": "ready", "hook": "ready"}
        for kind in ("room_mention_batch", "room_mention_cron", "owner_dm_direct", "owner_room_direct"):
            item = {"name": kind, "direction": "send", "enabled": True}
            self.conn.getresponse.side_effect = [Reply(ready), Reply({"binding": BINDING, "items": [item]})]
            with self.assertRaises(PhoneError):
                self.phone.require_capability(kind, "receive")
            self.assertEqual(self.phone.require_capability(kind, "send"), item)
        for direction in ("read", "send"):
            item = {"name": "favorites_owner", "direction": direction, "enabled": True}
            self.conn.getresponse.side_effect = [Reply(ready), Reply({"binding": BINDING, "items": [item]})]
            self.assertEqual(self.phone.require_capability("favorites_owner", direction), item)

    def test_room_direct_requires_the_original_event_and_proof_including_for_self(self):
        proof = dict(channel="owner_room", owner_id="wxid_owner", confirmation="b"*64,
                     origin_event_id="a"*48, secret=bytes([161])*32)
        req = {"action": "send", "binding": BINDING, "target": {"type": "contact", "id": "wxid_owner"},
               "content": {"type": "text", "text": "自己"}, "deadline": "2027-01-15T08:00:00+00:00"}
        for invalid in ({"origin_event_id": ""}, {"origin_event_id": "a"*47}, {"confirmation": ""}):
            with self.assertRaises(PhoneError):
                self.phone.submit_delivery("key", req, **{**proof, **invalid})
        self.conn.request.assert_not_called()
        mention = dict(req, target={"type": "room", "id": "123@chatroom"}, offline_policy="reject",
                       content={"type": "mention", "text": "@甲\u2005@乙\u2005", "member_ids": ["wxid_a", "wxid_b"]})
        for request in (req, mention):
            self.reply(ACTION, status=202)
            self.assertEqual(self.phone.submit_delivery("key", request, **proof), ACTION)
            _, body = self.request("POST", "actions", bound=False)
            result = json.loads(body)
            self.assertEqual(result["delivery"]["channel"], "owner_room")
            self.assertEqual(result["delivery"]["origin_event_id"], proof["origin_event_id"])
            self.assertEqual(result["delivery"]["confirmation"], proof["confirmation"])

    def test_stable_phone_errors_on_directory_replies_and_uploads(self):
        for call, status, code in ((lambda: self.phone.contacts(), 503, "wechat_not_ready"),
                                   (lambda: self.phone.submit("reply", {}), 403, "target_denied"),
                                   (lambda: self.phone._json("POST", "uploads"), 429, "media_cache_full"),
                                   (lambda: self.phone._json("POST", "uploads"), 507, "insufficient_storage")):
            self.reply({}, status=status).headers["X-Error-Code"] = code
            with self.assertRaises(PhoneError) as err:
                call()
            self.assertEqual((err.exception.status, err.exception.code), (status, code))

    def test_only_public_phone_rejection_codes_are_returned_for_delivery(self):
        for header, expected in (("invalid_content", "invalid_content"), ("secret-raw-detail", "http")):
            self.reply({}, status=422).headers["X-Error-Code"] = header
            with self.assertRaises(PhoneError) as err:
                self.phone.submit("key", {"delivery": {}, "action": "send"})
            self.assertEqual(err.exception.code, expected)

    def typing_event(self):
        return {**EVENT, "data": {"direction": "incoming", "sender_id": "friend",
                                  "conversation": {"type": "contact", "id": "friend"}}}

    def test_typing_start_and_stop_only_post_bound_origin_and_boolean(self):
        for active in (True, False):
            with self.subTest(active=active):
                self.reply({"binding": BINDING, "event_id": EVENT["event_id"], "active": active})
                self.assertIsNone(self.phone.typing(self.typing_event(), active))
                fields, body = self.request("POST", "events/evt_1/typing")
                self.assertEqual(fields["Content-Type"], "application/json")
                self.assertNotIn("Idempotency-Key", fields)
                payload = json.loads(body)
                self.assertEqual(set(payload), {"active"})
                self.assertIs(payload["active"], active)
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertTrue(all(call.kwargs["timeout"] == 2.5 for call in self.client.call_args_list))

    def test_typing_rejects_wrong_origin_before_network(self):
        event = self.typing_event()
        data = event["data"]
        cases = ((dict(event, binding=OTHER), True, "binding_mismatch"),
                 (dict(event, event_id="../other"), True, "invalid_event"),
                 (dict(event, type="action.changed"), True, "invalid_event"),
                 (dict(event, data=dict(data, direction="outgoing")), True, "invalid_event"),
                 (dict(event, data=dict(data, conversation={"type": "room", "id": "g@chatroom"})),
                  True, "invalid_event"),
                 (dict(event, data=dict(data, conversation={"type": "contact", "id": "other"})),
                  False, "invalid_event"),
                 (event, 1, "invalid_event"))
        for origin, active, expected in cases:
            with self.subTest(origin=origin, active=active):
                with self.assertRaises(PhoneError) as err:
                    self.phone.typing(origin, active)
                self.assertEqual(err.exception.code, expected)
        self.client.assert_not_called()

    def test_typing_checks_receipt_and_never_reposts_on_failure(self):
        receipt = {"binding": BINDING, "event_id": EVENT["event_id"], "active": True}
        cases = ((Reply(dict(receipt, binding=OTHER)), 409, "binding_mismatch"),
                 (Reply(dict(receipt, event_id="other")), 0, "invalid_response"),
                 (Reply(dict(receipt, active=1)), 0, "invalid_response"),
                 (Reply(dict(receipt, active=False)), 0, "invalid_response"),
                 (Reply({}, status=422), 422, "http"),
                 (TimeoutError("sensitive"), 0, "transport"))
        for response, status, code in cases:
            with self.subTest(status=status, code=code):
                self.conn.getresponse.side_effect = [response]
                self.conn.request.reset_mock()
                with self.assertRaises(PhoneError) as err:
                    self.phone.typing(self.typing_event(), True)
                self.assertEqual((err.exception.status, err.exception.code), (status, code))
                self.assertNotIn("sensitive", str(err.exception))
                self.conn.request.assert_called_once()

    def voice_event(self):
        return {**EVENT, "data": {"direction": "incoming", "kind": "voice"}}

    def transcript_wire(self, *result, **capability):
        ready = {"binding": BINDING, **BINDING, "service": "ready", "hook": "ready"}
        active = {"name": "voice", "direction": "receive", "enabled": True, **capability}
        self.conn.getresponse.side_effect = [Reply(ready), Reply({"binding": BINDING, "items": [active]}),
                                             *result]
        self.conn.request.reset_mock()

    def test_transcript_reuses_bound_event_and_only_polls_pending(self):
        pending = {"binding": BINDING, "event_id": EVENT["event_id"], "state": "pending"}
        self.transcript_wire(Reply(pending), Reply({**pending, "state": "ready", "text": " 你好 👋 "}))
        with patch("wechat_native.phone.time.sleep") as sleeping:
            self.assertEqual(self.phone.transcript(self.voice_event()), "你好 👋")
        sleeping.assert_called_once()
        self.assertEqual([call.args for call in self.conn.request.call_args_list],
                         [("GET", "/v1/status"), ("GET", "/v1/capabilities"),
                          ("POST", "/v1/events/evt_1/transcript"), ("POST", "/v1/events/evt_1/transcript")])
        for call in self.conn.request.call_args_list[2:]:
            self.assertEqual(json.loads(call.kwargs["body"]), {})
            self.assertEqual({name: call.kwargs["headers"][name] for name in HEADERS}, HEADERS)

    def test_transcript_refuses_legacy_voice_transfer_and_malformed_results(self):
        ready = {"binding": BINDING, "event_id": EVENT["event_id"], "state": "ready", "text": "你好"}
        for delta in ({"event_id": "another"}, {"binding": OTHER}, {"text": " "}, {"text": "中" * 8001},
                      {"text": "甲\u200b乙"}, {"text": "甲\0乙"}, {"text": "甲\n乙"}, {"state": []},
                      {"state": "unknown"}, {"state": "pending"}, {"codec": "old"}):
            self.transcript_wire(Reply({**ready, **delta}))
            with self.subTest(delta=delta), self.assertRaises(PhoneError):
                self.phone.transcript(self.voice_event())
            self.assertEqual(self.conn.request.call_count, 3)
        self.transcript_wire(max_bytes=4 << 20, mime_types=["audio/silk"])
        with self.assertRaises(PhoneError) as err:
            self.phone.transcript(self.voice_event())
        self.assertEqual(err.exception.code, "unsupported_capability")
        self.assertEqual(self.conn.request.call_count, 2)

    def test_transcript_failure_never_retries_network_or_loses_cancellation(self):
        base = {"binding": BINDING, "event_id": EVENT["event_id"], "state": "pending"}
        missing = Reply({}, 404)
        missing.headers["X-Error-Code"] = "not_found"
        with patch("wechat_native.phone.time.sleep") as sleeping:
            for reply, expected in ((TimeoutError("secret"), "transport"),
                                    (missing, "transcript_source_unavailable"),
                                    (Reply({**base, "state": "unavailable"}), "transcript_unavailable")):
                self.transcript_wire(reply)
                with self.assertRaises(PhoneError) as err:
                    self.phone.transcript(self.voice_event())
                self.assertEqual(err.exception.code, expected)
                self.assertEqual(self.conn.request.call_count, 3)
            self.transcript_wire(Reply(base))
            with self.assertRaises(PhoneError) as err:
                self.phone.transcript(self.voice_event(), allowed=Mock(side_effect=[True, True, False]))
            self.assertEqual(err.exception.code, "cancelled")
            self.assertEqual(self.conn.request.call_count, 3)
        sleeping.assert_not_called()

    def test_pending_is_bounded_and_no_voice_post_allowed(self):
        pending = {"binding": BINDING, "event_id": EVENT["event_id"], "state": "pending"}
        self.transcript_wire(Reply(pending))
        with (patch("wechat_native.phone.time.monotonic", side_effect=[0, 1, 13, 15]),
              self.assertRaises(PhoneError) as err):
            self.phone.transcript(self.voice_event())
        self.assertEqual(err.exception.code, "transcript_timeout")
        self.assertEqual(self.conn.request.call_count, 3)
        self.conn.request.reset_mock()
        with self.assertRaises(PhoneError):
            self.phone.require_capability("voice", "send")
        with self.assertRaises(PhoneError):
            self.phone.submit("unused", {"action": "send", "content": {"type": "voice"}})
        for event in (dict(self.voice_event(), event_id="../other"),
                      dict(self.voice_event(), binding=OTHER), EVENT):
            with self.assertRaises(PhoneError):
                self.phone.transcript(event)
        self.conn.request.assert_not_called()

    def test_quote_origin_can_only_be_provided_by_the_reply_anchor(self):
        request = dict(action="send", reply_to_event_id="evt_1", content={"type": "quote", "text": "回复"})
        for change in ({"reply_to_event_id": None}, {"reply_to_event_id": "../other"},
                       {"content": {"type": "quote", "text": " "}},
                       {"content": {"type": "quote", "text": "x" * 8001}},
                       {"target": {"type": "contact", "id": "filehelper"}},
                       {"quoted": {"message_id": "other"}},
                       {"content": {**request["content"], "quoted": {"message_id": "other"}}},
                       {"content": {**request["content"], "media_id": "wrong"}}):
            with self.assertRaises(PhoneError):
                self.phone.submit("key", {**request, **change})
        self.conn.request.assert_not_called()
        self.reply(ACTION, status=202)
        self.assertEqual(self.phone.submit("key", request)["state"], "unknown")
        headers, body = self.request("POST", "actions", bound=False)
        self.assertEqual(headers["Idempotency-Key"], "key")
        self.assertEqual(json.loads(body), {"binding": BINDING, **request})
        self.conn.request.assert_called_once()

    def test_action_wrong_binding_or_injection_never_sent(self):
        with self.assertRaises(PhoneError):
            self.phone.submit("k", {"binding": OTHER})
        with self.assertRaises(PhoneError):
            self.phone.submit("k\nheader", {})
        with self.assertRaises(PhoneError):
            self.phone.reconcile("../")
        self.client.assert_not_called()

    def test_post_timeout_not_retried_or_logged(self):
        self.conn.getresponse.side_effect = TimeoutError("sensitive")
        with self.assertRaises(PhoneError) as err:
            self.phone.submit("k", {"content": {"text": "sensitive"}})
        self.assertNotIn("sensitive", str(err.exception))
        self.assertEqual(err.exception.status, 0)
        self.conn.request.assert_called_once()
        self.conn.close.assert_called_once()

    def test_no_redirects_or_ambiguous_json(self):
        self.reply({"token": "sensitive"}, status=307)
        with self.assertRaises(PhoneError) as err:
            self.phone.by_key("k")
        self.assertEqual(err.exception.status, 307)
        self.assertNotIn("sensitive", str(err.exception))
        self.conn.request.assert_called_once()
        self.reply(b'{"binding":{},"binding":{}}')
        with self.assertRaises(PhoneError) as err:
            self.phone.status()
        self.assertEqual(err.exception.code, "invalid_response")
