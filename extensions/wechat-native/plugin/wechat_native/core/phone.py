"""Bound HTTPS calls and bounded SSE hints for a single paired phone.

The consumer owns the durable cursor and action ledger. Even an interrupted
POST /actions may have committed, so this transport never repeats a send.
Media bytes may resume independently of delivery.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import json
import re
import ssl
import time
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import urlencode, urlsplit

_BINDING_HEADERS = {
    "ledger_id": "X-Ledger-Id",
    "installation_id": "X-Installation-Id",
    "account_id": "X-Account-Id",
    "binding_epoch": "X-Binding-Epoch",
}
_STATES = {"queued", "preparing", "submitting", "unknown", "sent", "failed", "cancelled", "expired"}
_MAX_SEQ = 2**63 - 1
_MAX_PAGE = 16 << 20
# Only the daemon's fixed error vocabulary is suitable for the durable receipt log.
_ACTION_ERRORS = {
    "unauthenticated", "scope_denied", "target_denied", "invalid_request", "binding_mismatch",
    "ledger_mismatch", "idempotency_conflict", "wechat_not_ready", "invalid_content",
    "unsupported_capability", "queue_full", "insufficient_storage", "service_not_ready",
    "payload_too_large", "identity_unverified", "media_cache_full",
}
_TRANSCRIPT_LIMIT = 15.0
_TRANSCRIPT_POLLS = (0.35, 0.65, 1.0, 1.5, 2.0, 2.5, 3.0, 3.0)
_IO_ERRORS = (OSError, http.client.HTTPException, TypeError, ValueError, OverflowError, RecursionError)


class PhoneError(Exception):
    """Only stable error names and a numeric HTTP status may reach logs."""

    def __init__(self, status: int, code: str = "phone_error"):
        self.status = status
        self.code = code
        super().__init__(f"{code} ({status})")

    @property
    def retryable_rejection(self):
        """Only documented errors that precede the phone's send transaction."""
        return (self.status, self.code) in {
            (429, "queue_full"), (503, "wechat_not_ready"),
            (507, "insufficient_storage"), (429, "media_cache_full"),
        }

    @property
    def rejected(self):
        # A 2xx response with the wrong binding is a verification failure.
        # Keep probing, as the original action could already have committed.
        return (self.status in {400, 401, 403, 409, 410, 413, 422}
                and self.code not in {"binding_mismatch", "receipt_mismatch"})


def _require(ok, code="invalid_response"):
    if not ok:
        raise PhoneError(0, code)


def _seq(value):
    return type(value) is int and 0 <= value <= _MAX_SEQ


def _valid_binding(value):
    return (isinstance(value, dict) and value.keys() == _BINDING_HEADERS.keys()
            and _seq(value["binding_epoch"]) and value["binding_epoch"] > 0
            and all(isinstance(value[k], str) and re.fullmatch(r"[!-~]{1,256}", value[k])
                    and "," not in value[k]
                    for k in _BINDING_HEADERS if k != "binding_epoch"))


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _key(key):
    _require(isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9._~-]{1,128}", key), "invalid_key")
    return {"Idempotency-Key": key}


def signed_favorite(body: dict, binding: dict, owner: str, secret: bytes, *, key="", timestamp=None) -> dict:
    """Bind one owner request to the phone, operation, payload and optional write key."""
    stamp = int(time.time()) if timestamp is None else timestamp
    fields = ["wn-favorites-v2", binding["ledger_id"], binding["installation_id"], binding["account_id"],
              str(binding["binding_epoch"]), owner, str(stamp), "add" if key else "query", key,
              body.get("origin_event_id", ""), body.get("source_event_id", ""), body.get("kind", ""),
              body.get("q", ""), str(body.get("limit", 0)), body.get("cursor", ""), body.get("id", ""),
              hashlib.sha256(body.get("text", "").encode()).hexdigest(), body.get("url", ""), body.get("title", "")]
    _require(all("\n" not in field and "\r" not in field for field in fields), "invalid_request")
    signature = hmac.digest(secret, "\n".join(fields).encode(), "sha256").hex()
    return {**body, "owner_id": owner, "timestamp": stamp, "signature": signature}


def _action_id(value):
    return (isinstance(value, str) and value != "by-key"
            and re.fullmatch(r"[a-zA-Z0-9_~-][a-zA-Z0-9._~-]{0,255}", value))


def _people(ids):
    _require(isinstance(ids, list) and len(ids) <= 500
             and all(isinstance(x, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", x) for x in ids)
             and len(set(ids)) == len(ids), "invalid_people")
    return ids


def _rooms(ids):
    _require(isinstance(ids, list) and len(ids) <= 500
             and all(isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}@chatroom", x) for x in ids)
             and len(set(ids)) == len(ids), "invalid_rooms")
    return ids


def _valid_mention(room, member, text, *, assembled=False):
    """Check the native payload, never the language used to request it."""
    from .access import _person

    ids = [member] if isinstance(member, str) else member
    if (not isinstance(room, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}@chatroom", room)
            or not isinstance(ids, list) or not ids
            or not all(_person(uid) and uid.casefold() != "everyone" for uid in ids) or len(set(ids)) != len(ids)
            or not isinstance(text, str) or (not assembled and (len(text) > 8000 or len(ids) > 512))):
        return False
    *prefixes, body = text.split("\u2005")
    if len(prefixes) != len(ids):
        return False
    for prefix in prefixes:
        label = prefix[1:]
        if (not prefix.startswith("@") or not 0 < len(label) <= 128 or label.strip() != label
                or label.casefold() in {"所有人", "全体成员", "everyone", "all"}
                or any(c in "@＠\u2028\u2029" or unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in label)):
            return False
    return not any(unicodedata.category(c) in ("Cc", "Cs") and c not in "\r\n\t" for c in body)


def _mention_ids(content):
    if content.keys() == {"type", "text", "member_id"} and isinstance(content["member_id"], str):
        return [content["member_id"]]
    ids = content.get("member_ids")
    _require(content.keys() == {"type", "text", "member_ids"} and isinstance(ids, list)
             and 2 <= len(ids) <= 512, "invalid_mention")
    return ids


def _delivery_signature(secret: bytes, key: str, body: dict) -> str:
    """The paired daemon authenticates these same UTF-8 fields before granting a permit."""
    binding, proof = body["binding"], body["delivery"]
    target, content = body["target"], body["content"]
    expires = datetime.fromisoformat(body["deadline"].replace("Z", "+00:00"))
    _require(expires.tzinfo == timezone.utc and expires.microsecond == 0
             and isinstance(secret, bytes) and len(secret) == 32, "invalid_delivery")
    fields = ["wn-delivery-v1", binding["ledger_id"], binding["installation_id"], binding["account_id"],
              str(binding["binding_epoch"]), key, proof["channel"], proof["owner_id"],
              proof.get("origin_event_id", ""), proof.get("confirmation", ""), target["type"], target["id"],
              content["type"], hashlib.sha256(content.get("text", "").encode()).hexdigest(),
              content.get("media_id", ""), content.get("sha256", ""), str(int(expires.timestamp())),
              body.get("offline_policy", "reject"), body.get("depends_on_action_id", "")]
    if content["type"] == "mention":
        ids = _mention_ids(content)
        fields[0] = "wn-delivery-mention-v1" if len(ids) == 1 else "wn-delivery-mention-v2"
        fields.extend(ids)
    _require(all(isinstance(v, str) and "\n" not in v and "\r" not in v for v in fields), "invalid_delivery")
    return hmac.digest(secret, "\n".join(fields).encode(), "sha256").hex()


class Phone:
    def __init__(self, endpoint: str, cert_dir: Path, binding: dict, *,
                 current_enrollment: Callable[[], dict | None] | None = None,
                 check_media_size: Callable[[int], None] | None = None):
        self._current_enrollment = current_enrollment
        self._check_media_size = check_media_size
        _require(_valid_binding(binding), "invalid_binding")
        self._binding = dict(binding)
        self._headers = {header: str(binding[k]) for k, header in _BINDING_HEADERS.items()}
        _require(isinstance(endpoint, str) and re.fullmatch(r"[!-~]+", endpoint)
                 and not any(c in endpoint for c in "@?#%\\"), "invalid_endpoint")
        try:
            url = urlsplit(endpoint)
            _require(url.scheme == "https" and url.hostname and not url.netloc.endswith(":")
                     and url.path in ("", "/", "/v1", "/v1/") and url.port != 0,
                     "invalid_endpoint")
            self._host, self._port = url.hostname, url.port or 443
        except ValueError:
            raise PhoneError(0, "invalid_endpoint") from None
        try:
            directory = Path(cert_dir)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_3
            ctx.load_verify_locations(cafile=str(directory / "ca.pem"))
            # Never prompt for a password on a service worker's stdin.
            ctx.load_cert_chain(str(directory / "client.pem"), str(directory / "client.key"), password=b"")
            self._ctx = ctx
        except _IO_ERRORS:
            raise PhoneError(0, "tls_configuration") from None

    enrollment = None

    def _active(self):
        if self.enrollment is None:
            return True
        try:
            rec = self._current_enrollment() if self._current_enrollment else None
            return rec is not None and rec['enabled'] and rec['generation'] == self.enrollment['generation']
        except Exception:
            return False

    def validate_media_size(self, size: int):
        # No policy means no download, including on a partial host upgrade.
        if self._check_media_size is None:
            raise PhoneError(403, "media_policy_unavailable")
        self._check_media_size(size)

    def refresh_certificate(self):
        rec = self.enrollment
        if rec and self._active():
            from .pairing_client import renew
            if renew(rec['endpoint'], rec['device']):
                refreshed = Phone(rec['endpoint'], rec['device'], self.binding)
                self._ctx = refreshed._ctx

    @property
    def binding(self) -> dict:
        return self._binding.copy()

    def _check(self, value):
        if not _valid_binding(value) or value != self._binding:
            raise PhoneError(409, "binding_mismatch")

    @contextmanager
    def _response(self, method, path, *, body=None, headers=None, expected=200, stream=False,
                  binary=False, timeout=12):
        if not self._active():
            raise PhoneError(403, "disabled")
        mime = "text/event-stream" if stream else "application/json"
        if binary:
            mime = "application/octet-stream"
        fields = {"Accept": mime}
        # New actions and uploads have a JSON binding only. Sending both is an error.
        if path not in ("status", "actions", "uploads"):
            fields.update(self._headers)
        if headers:
            fields.update(headers)
        try:
            if binary and body is not None:
                _require(method == "PATCH" and isinstance(body, bytes), "invalid_request")
                fields["Content-Type"] = mime
            elif body is not None:
                fields["Content-Type"] = "application/json"
                body = json.dumps(body, ensure_ascii=False, allow_nan=False,
                                  separators=(",", ":")).encode("utf-8")
                limit = 196608 if (method, path) == ("PUT", "people") else 65536
                _require(len(body) <= limit, "request_too_large")
            # Bypass environment proxies and redirects. Only the pairing CA is loaded.
            with closing(http.client.HTTPSConnection(self._host, self._port, context=self._ctx,
                                                     timeout=20 if stream else timeout)) as conn:
                conn.request(method, "/v1/" + path, body=body, headers=fields)
                with conn.getresponse() as res:
                    if res.status != expected:
                        # Keep the daemon's public errors on directory reads, ordinary
                        # replies and uploads too. Never forward arbitrary phone text.
                        codes = res.headers.get_all("X-Error-Code") or []
                        if len(codes) == 1 and codes[0] in _ACTION_ERRORS:
                            if codes[0] == "ledger_mismatch" and (binary or path.endswith("/media")):
                                raise PhoneError(res.status, "binding_mismatch")
                            raise PhoneError(res.status, codes[0])
                        if (method == "POST" and path.startswith("events/") and path.endswith("/transcript")
                                and res.status == 404 and codes == ["not_found"]):
                            raise PhoneError(404, "transcript_source_unavailable")
                        if (method == "POST" and path == "uploads" and res.status == 422
                                and codes == ["invalid_media"]):
                            raise PhoneError(422, "invalid_media")
                        if res.status == 409 and binary and method == "PATCH" and codes == ["offset_mismatch"]:
                            raise PhoneError(409, "offset_mismatch")
                        if binary and method == "GET" and res.status == 200:
                            # The phone ignored Range because the strong ETag changed.
                            raise PhoneError(0, "invalid_media")
                        raise PhoneError(res.status, "http")
                    if method != "HEAD" and expected != 204:
                        _require(res.headers.get_content_type() == mime)
                    yield res
        except ssl.SSLEOFError:
            raise PhoneError(0, "transport") from None
        except ssl.SSLError:
            raise PhoneError(0, "tls") from None
        except _IO_ERRORS:
            raise PhoneError(0, "transport") from None

    def _json(self, method, path, **kwargs):
        with self._response(method, path, **kwargs) as res:
            length = res.length
            _require(length is None or 0 <= length <= _MAX_PAGE)
            raw = res.read(_MAX_PAGE + 1)
            _require(len(raw) <= _MAX_PAGE and (length is None or length == len(raw)))
            try:
                obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                                 parse_constant=lambda _: _require(False))
            except (ValueError, RecursionError):
                raise PhoneError(0, "invalid_response") from None
            _require(isinstance(obj, dict))
            self._check(obj.get("binding"))
            return obj

    def status(self, **limits) -> dict:
        obj = self._json("GET", "status", **limits)
        if any(obj.get(k) != self._binding[k] for k in ("ledger_id", "installation_id")):
            raise PhoneError(409, "binding_mismatch")
        return obj

    def require_capability(self, kind: str, direction: str, **limits) -> dict:
        """Negotiate each action against the current binding and Hook connection."""
        _require((kind in ("voice", "video", "quote", "typing") and direction in ("send", "receive"))
                 or (kind == "room_grants" and direction == "receive")
                 or (kind in ("friend_requests", "favorites_owner") and direction in ("read", "send"))
                 or (kind in ("room_mention", "room_mention_batch", "room_mention_cron", "owner_dm_direct",
                              "owner_room_direct")
                     and direction == "send"),
                 "invalid_request")
        if kind == "voice" and direction == "send":
            raise PhoneError(422, "unsupported_capability")
        state = self.status(**limits)
        if state.get("service") != "ready" or state.get("hook") != "ready":
            raise PhoneError(503, "not_ready")
        items = self._json("GET", "capabilities", **limits).get("items")
        _require(isinstance(items, list) and all(isinstance(item, dict) for item in items))
        # A Hook can disconnect between these two GETs. The daemon then
        # exposes only its disabled baseline, even for a Phase 2 installation.
        if items and all(item.get("enabled") is False and item.get("disabled_reason") == "wechat_not_ready"
                         for item in items):
            raise PhoneError(503, "not_ready")
        matches = [item for item in items if item.get("name") == kind and item.get("direction") == direction]
        if len(matches) != 1 or matches[0].get("enabled") is not True:
            raise PhoneError(422, "unsupported_capability")
        result = matches[0]
        if kind == "voice":
            if result.get("max_bytes") or result.get("mime_types"):
                raise PhoneError(422, "unsupported_capability")
        if kind == "video":
            from .transport_media import _MIME
            size, mimes = result.get("max_bytes"), result.get("mime_types")
            _require(type(size) is int and size > 0 and isinstance(mimes, list) and mimes
                     and all(mime in _MIME[kind] for mime in mimes) and len(set(mimes)) == len(mimes))
        return result

    def typing(self, event: dict, active: bool) -> None:
        """A transient indication bound only to a specific incoming DM. Never retry."""
        data = event.get("data")
        event_id = event.get("event_id")
        _require(type(active) is bool and event.get("type") == "message" and _action_id(event_id)
                 and isinstance(data, dict) and data.get("direction") == "incoming"
                 and isinstance(data.get("sender_id"), str) and bool(data["sender_id"])
                 and data.get("conversation") == {"type": "contact", "id": data["sender_id"]}, "invalid_event")
        self._check(event.get("binding"))
        result = self._json("POST", f"events/{event_id}/typing", body={"active": active}, timeout=2.5)
        _require(result.get("event_id") == event_id and result.get("active") is active)

    def transcript(self, event: dict, *, allowed: Callable[[], bool] | None = None) -> str:
        """Ask the paired WeChat for this event's native transcript. No audio is retrieved."""
        _require(isinstance(event, dict) and event.get("type") == "message"
                 and isinstance(event.get("data"), dict) and event["data"].get("direction") == "incoming"
                 and event["data"].get("kind") == "voice" and _action_id(event.get("event_id")),
                 "invalid_event")
        deadline = time.monotonic() + _TRANSCRIPT_LIMIT

        def check():
            self._check(event.get("binding"))
            if allowed is not None and not allowed():
                raise PhoneError(0, "cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PhoneError(0, "transcript_timeout")
            return remaining

        self.require_capability("voice", "receive", timeout=min(3, check()))
        event_id = event["event_id"]
        for delay in (*_TRANSCRIPT_POLLS, None):
            # The endpoint operates on one authenticated event. Poll only an
            # explicit pending result, never a transport or binding failure.
            obj = self._json("POST", f"events/{event_id}/transcript", body={}, timeout=min(4, check()))
            remaining = check()
            self._check(obj.get("binding"))
            state = obj.get("state")
            _require(obj.get("event_id") == event_id and state in ("ready", "pending", "unavailable")
                     and obj.keys() <= {"binding", "event_id", "state", "text"})
            if state == "ready":
                text = obj.get("text")
                _require(isinstance(text, str) and 0 < len(text) <= 8000 and text.strip()
                         and not any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in text),
                         "invalid_transcript")
                return text.strip()
            _require("text" not in obj)
            if state == "unavailable":
                raise PhoneError(0, "transcript_unavailable")
            if delay is None or delay >= remaining:
                raise PhoneError(0, "transcript_timeout")
            time.sleep(delay)

    def friend_requests(self, body: dict) -> dict:
        return self._json("POST", "friend-requests", body=body, timeout=20)

    def favorites_query(self, body: dict) -> dict:
        return self._json("POST", "favorites/query", body=body, timeout=15)

    def favorites_add(self, body: dict, key: str) -> dict:
        # The write is never retried here. On uncertain results the daemon's
        # durable key already protects the original request.
        return self._json("POST", "favorites", body=body, headers=_key(key), timeout=20)

    def page(self, after: int, limit: int = 50) -> dict:
        _require(_seq(after) and type(limit) is int and 1 <= limit <= 200, "invalid_page")
        obj = self._json("GET", f"events?after={after}&limit={limit}", headers={"X-Wechat-Room-Grants": "1"})
        items = obj.get("items")
        _require(isinstance(items, list) and len(items) <= limit)
        for seq, event in enumerate(items, after + 1):
            _require(isinstance(event, dict) and _seq(event.get("seq")) and event["seq"] == seq
                     and isinstance(event.get("event_id"), str) and event["event_id"]
                     and isinstance(event.get("data"), dict))
            self._check(event.get("binding"))
            if event.get("type") == "action.changed":
                self._check(event["data"].get("binding"))
        _require(_seq(obj.get("next_after")) and obj["next_after"] == after + len(items)
                 and type(obj.get("has_more")) is bool and (not obj["has_more"] or items))
        return obj

    def ack(self, after: int) -> None:
        _require(_seq(after), "invalid_cursor")
        obj = self._json("POST", "events/ack", body={"after": after})
        _require(_seq(obj.get("after")) and obj["after"] == after)

    def hints(self, after: int) -> Iterator[int]:
        """Yield only new high-water marks. Return on EOF or a 30 s maintenance tick."""
        _require(_seq(after), "invalid_cursor")
        with self._response("GET", "events/stream", stream=True) as res:
            until = time.monotonic() + 30
            beats = 0
            while beats < 2 and time.monotonic() < until:
                line = res.readline(128)
                if not line:
                    return
                if line in (b": heartbeat\n", b": heartbeat\r\n"):
                    _require(res.readline(4) in (b"\n", b"\r\n"))
                    beats += 1
                    continue
                _require(line in (b"event: hint\n", b"event: hint\r\n"))
                data = re.fullmatch(rb"data: (0|[1-9][0-9]{0,18})\r?\n", res.readline(128))
                _require(data and res.readline(4) in (b"\n", b"\r\n"))
                latest = int(data[1])
                _require(_seq(latest) and latest >= after, "cursor_regression")
                if latest > after:
                    after = latest
                    yield latest

    def _directory(self, path, q, cursor, limit):
        _require(type(limit) is int and 1 <= limit <= 200
                 and all(isinstance(s, str) and len(s) <= 256 for s in (q, cursor)),
                 "invalid_query")
        try:
            params = {k: v for k, v in (("q", q), ("cursor", cursor), ("limit", limit)) if v}
            query = urlencode(params)
        except UnicodeError:
            raise PhoneError(0, "invalid_query") from None
        obj = self._json("GET", f"{path}?{query}")
        _require(isinstance(obj.get("items"), list) and len(obj["items"]) <= limit
                 and all(isinstance(row, dict) and isinstance(row.get("target"), dict)
                         for row in obj["items"]))
        if "next_cursor" in obj:
            nxt = obj["next_cursor"]
            _require(isinstance(nxt, str) and 0 < len(nxt) <= 256 and nxt != cursor)
        return obj

    def contacts(self, q: str = "", cursor: str = "", limit: int = 50) -> dict:
        return self._directory("contacts", q, cursor, limit)

    def members(self, room: str, q: str = "", cursor: str = "", limit: int = 50) -> dict:
        _require(isinstance(room, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}@chatroom", room),
                 "invalid_room")
        return self._directory(f"rooms/{room}/members", q, cursor, limit)

    def people(self) -> list[str]:
        return _people(self._json("GET", "people").get("people"))

    def replace_people(self, people: list[str], *, rooms: list[str] | None = None) -> None:
        ids = _people(people).copy()
        body = {"people": ids}
        if rooms is not None:
            # A phone predating room grants rejects unknown fields. Negotiate
            # the empty set without relying on a live Hook during revocation.
            rooms = _rooms(rooms).copy()
            if rooms or "rooms" in self._json("GET", "people"):
                body["rooms"] = rooms
        response = self._json("PUT", "people", body=body, headers={"X-Wechat-Room-Grants": "1"})
        _require(set(_people(response.get("people"))) == set(ids), "people_mismatch")
        if "rooms" in body or "rooms" in response:
            _require(set(_rooms(response.get("rooms"))) == set(rooms or []), "rooms_mismatch")

    def upload_media(self, path: Path, kind: str, filename: str | None = None, *,
                     sha256: str | None = None, upload_id: str | None = None,
                     checkpoint: Callable[[str], None] | None = None,
                     cancelled: Callable[[], bool] | None = None) -> dict:
        """Stage bytes, returning action.content only. No send is implied."""
        from .transport_media import upload
        return upload(self, path, kind, filename, sha256, upload_id, checkpoint, cancelled)

    def fetch_media(self, event: dict, directory: Path) -> dict:
        """Retrieve a verified attachment into an existing, private profile directory."""
        from .transport_media import fetch
        return fetch(self, event, directory)

    def fetch_quoted_media(self, event: dict, directory: Path) -> dict:
        """Retrieve the original attachment referenced by this authenticated event."""
        from .transport_media import fetch
        return fetch(self, event, directory, quoted=True)

    def _action(self, obj):
        _require(_action_id(obj.get("action_id")) and isinstance(obj.get("state"), str)
                 and obj["state"] in _STATES)
        return obj

    def submit(self, key: str, request: dict) -> dict:
        """The pump negotiates before recording its one right to POST. Only POST here."""
        _require(isinstance(request, dict), "invalid_request")
        self._check(request.get("binding", self._binding))
        content = request.get("content")
        if isinstance(content, dict) and content.get("type") == "voice":
            raise PhoneError(422, "unsupported_capability")
        if isinstance(content, dict) and content.get("type") == "mention":
            target, proof = request.get("target"), request.get("delivery")
            _require(request.get("action") == "send" and request.get("offline_policy", "reject") == "reject"
                     and request.keys() <= {"action", "binding", "target", "content", "delivery",
                                            "deadline", "offline_policy", "depends_on_action_id"}
                     and ("depends_on_action_id" not in request or _action_id(request["depends_on_action_id"]))
                     and isinstance(target, dict) and target.keys() == {"type", "id"} and target["type"] == "room"
                     and _valid_mention(target["id"], _mention_ids(content), content["text"])
                     and isinstance(proof, dict) and proof.get("channel") in ("owner_dm", "owner_room", "webui", "cron")
                     and isinstance(proof.get("confirmation"), str) and bool(proof["confirmation"])
                     and isinstance(proof.get("signature"), str) and re.fullmatch("[a-f0-9]{64}", proof["signature"]),
                     "invalid_mention")
        elif isinstance(content, dict) and content.keys() & {"member_id", "member_ids"}:
            raise PhoneError(0, "invalid_mention")
        if isinstance(content, dict) and content.get("type") == "quote":
            # Resolve the quoted message only at the paired phone from the
            # authenticated origin. No user- or model-supplied quote object.
            _require(request.get("action") == "send" and _action_id(request.get("reply_to_event_id"))
                     and request.keys() <= {"action", "binding", "target", "content", "reply_to_event_id",
                                            "deadline", "offline_policy", "depends_on_action_id"}
                     and request.get("target") != {"type": "contact", "id": "filehelper"}
                     and content.keys() == {"type", "text"} and isinstance(content["text"], str)
                     and content["text"].strip() and len(content["text"]) <= 8000, "invalid_request")
        headers = _key(key)
        limits = {"timeout": 2} if key.startswith("wn-progress-") else {}
        return self._action(self._json("POST", "actions", expected=202, headers=headers,
                                      body={**request, "binding": self._binding}, **limits))

    def submit_delivery(self, key: str, request: dict, *, channel: str, owner_id: str,
                        origin_event_id: str, confirmation: str, secret: bytes) -> dict:
        """The caller commits its unique send permit first. Neither body nor key is retained here."""
        self._check(request.get("binding"))
        _require(request.get("action") == "send" and "reply_to_event_id" not in request
                 and "delivery" not in request and channel in ("owner_dm", "owner_room", "webui", "cron")
                 and request["content"]["type"] in ("text", "image", "native_gif", "file", "video", "mention"),
                 "invalid_delivery")
        if channel == "owner_room":
            _require(isinstance(origin_event_id, str) and re.fullmatch("[a-f0-9]{48}", origin_event_id)
                     and isinstance(confirmation, str) and re.fullmatch("[a-f0-9]{64}", confirmation),
                     "invalid_delivery")
        proof = {"channel": channel, "owner_id": owner_id}
        if origin_event_id:
            proof["origin_event_id"] = origin_event_id
        if confirmation:
            proof["confirmation"] = confirmation
        body = {**request, "delivery": proof}
        proof["signature"] = _delivery_signature(secret, key, body)
        return self.submit(key, body)

    def by_key(self, key: str) -> dict | None:
        try:
            return self._action(self._json("GET", "actions/by-key", headers=_key(key)))
        except PhoneError as exc:
            if exc.status == 404:
                return None
            raise

    def reconcile(self, action_id: str) -> dict:
        _require(_action_id(action_id), "invalid_action")
        obj = self._action(self._json("POST", f"actions/{action_id}/reconcile"))
        _require(obj["action_id"] == action_id)
        return obj
