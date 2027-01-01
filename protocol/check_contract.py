"""Offline structural and safety checks only. No networking, ADB or file writes."""

import json
import re
from pathlib import Path

BASE = Path(__file__).resolve().parent
EVENT_MEDIA = "/events/{event_id}/media"
EVENT_TRANSCRIPT = "/events/{event_id}/transcript"
EVENT_TYPING = "/events/{event_id}/typing"
FAVORITE_QUERY = "/favorites/query"
FAVORITE_ADD = "/favorites"
M4_MEDIA = {"image", "native_gif", "file"}
PHASE2_MEDIA = {"video"}
STICKER_TYPES = {"image/gif", "image/png", "image/jpeg", "image/webp"}
MAX_MEDIA_BYTES = (1 << 31) - 1
EVENT_WINDOW_SECONDS = 7 * 24 * 60 * 60


def require(ok, reason):
    if not ok:
        raise SystemExit("FAIL " + reason)


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key " + key)
        result[key] = value
    return result


def read(name):
    return json.loads((BASE / name).read_text(encoding="utf-8"),
                      object_pairs_hook=unique_keys)


def resolve(doc, item):
    if "$ref" not in item:
        return item
    pointer = item["$ref"]
    require(pointer.startswith("#/components/"), "non-local reference")
    target = doc
    for key in pointer[2:].split("/"):
        require(key in target, "missing " + pointer)
        target = target[key]
    return target


def check_nodes(doc, value):
    if isinstance(value, list):
        for item in value:
            check_nodes(doc, item)
    elif isinstance(value, dict):
        resolve(doc, value)
        if value.get("type") == "object":
            require(set(value.get("required", [])) <= value["properties"].keys(),
                    "required property without definition")
        for item in value.values():
            check_nodes(doc, item)


def check_operations(doc):
    expected = {
        "/status": "get", "/capabilities": "get",
        "/contacts": "get", "/rooms/{id}/members": "get", "/people": "get put",
        "/actions": "post", "/actions/by-key": "get", "/actions/{id}": "get",
        "/actions/{id}/cancel": "post", "/actions/{id}/reconcile": "post",
        "/events": "get", "/events/stream": "get", "/events/ack": "post",
        EVENT_MEDIA: "post", EVENT_TRANSCRIPT: "post", EVENT_TYPING: "post", "/uploads": "post",
        "/uploads/{id}": "head patch", "/uploads/{id}/complete": "post",
        "/media/{id}": "get head", "/diagnostics/check": "post",
        "/friend-requests": "post", FAVORITE_QUERY: "post", FAVORITE_ADD: "post",
    }
    paths = doc["paths"]
    require(paths.keys() == expected.keys(), "unexpected route set")
    ids = set()
    for path, methods in expected.items():
        require(set(methods.split()) == paths[path].keys(), path)
        for verb, op in paths[path].items():
            require("security" not in op and op.get("x-required-scope"),
                    "security override or missing scope at " + path)
            reserved = path in ("/contacts", "/rooms/{id}/members")
            favorite = path in (FAVORITE_QUERY, FAVORITE_ADD)
            future = path == "/friend-requests" or favorite or path == EVENT_TYPING
            expected_m2 = ("absent" if future or path in ("/people", EVENT_MEDIA, EVENT_TRANSCRIPT)
                           else "reserved" if reserved else "handler")
            require(op["x-m2"] == expected_m2,
                    "M2 operation availability at " + path)
            require(op["x-m3"] == ("absent" if future or path in (EVENT_MEDIA, EVENT_TRANSCRIPT) else "handler"),
                    "M3 operation availability at " + path)
            require(op["x-m4"] == ("absent" if future or path == EVENT_TRANSCRIPT else "handler"),
                    "M4 operation availability at " + path)
            require(op["x-m5"] == ("absent" if future else "handler"),
                    "M5 operation availability at " + path)
            require(op["operationId"] not in ids, "duplicate operationId")
            ids.add(op["operationId"])
            params = [resolve(doc, p) for p in op.get("parameters", [])]
            supplied = {p["name"] for p in params if p["required"]}
            identity = {"X-Ledger-Id", "X-Installation-Id", "X-Account-Id", "X-Binding-Epoch"}
            if path in ("/actions", "/uploads", "/status", "/diagnostics/check"):
                require(not supplied & identity, "unexpected binding headers " + path)
            else:
                require(identity <= supplied, "missing binding headers " + path)
            require({p["name"] for p in params if p["in"] == "path" and p["required"]}
                    == set(re.findall(r"\{([^}]+)\}", path)), "path parameters at " + path)
            if path in ("/actions", "/actions/by-key", FAVORITE_ADD):
                require("Idempotency-Key" in supplied, "missing original key")
            if path == "/events":
                require("after" in supplied, "missing cursor")
            if verb == "patch":
                require("Upload-Offset" in supplied, "missing resume offset")
            if verb == "head":
                require(all("content" not in resolve(doc, r)
                            for r in op["responses"].values()), "HEAD body")
    require("202" in paths["/actions"]["post"]["responses"], "durable receipt")
    require("410" in paths["/events"]["get"]["responses"], "expired cursor")
    ack = paths["/events/ack"]["post"]
    require(ack["x-required-scope"] == "events.read" and ack["requestBody"]["required"],
            "event ACK authorization")
    require({"200", "400", "409", "410"} <= ack["responses"].keys(), "ACK recovery")
    body = resolve(doc, ack["requestBody"]["content"]["application/json"]["schema"])
    require(body["required"] == ["after"] and body["additionalProperties"] is False
            and body["properties"]["after"]["minimum"] == 0, "explicit ACK position")
    response = resolve(doc, ack["responses"]["200"]["content"]["application/json"]["schema"])
    require(set(response["required"]) == {"binding", "after"}, "bound ACK response")
    require("206" in paths["/media/{id}"]["get"]["responses"], "media range")
    return len(ids)


def check_m3(doc):
    profile = doc["x-m3-profile"]
    for key in ("android-user", "wechat-build", "transport", "client-pin", "max-json-bytes"):
        require(profile[key] == doc["x-m2-profile"][key], "M3 device or transport " + key)
    require(profile["paired-client"] == "wechat-native" and
            set(profile["scopes"]) == {"status.read", "events.read", "actions.read",
                                      "actions.send", "contacts.read", "people.manage", "media.write"},
            "dedicated paired identity and scopes")
    require(profile["stream-scope"] == ["paired_client", "binding"]
            and profile["reply-window-seconds"] == EVENT_WINDOW_SECONDS, "binding and reply window")
    paths, schemas = doc["paths"], doc["components"]["schemas"]
    for path in ("/contacts", "/rooms/{id}/members"):
        op = paths[path]["get"]
        params = [resolve(doc, p) for p in op["parameters"]]
        query = {p["name"]: p for p in params if p["in"] == "query"}
        require(query.keys() == {"q", "cursor", "limit"} and
                query["limit"]["schema"] == {"type": "integer", "minimum": 1,
                                             "maximum": 200, "default": 50}, "directory pagination")
        require(op["x-required-scope"] == "contacts.read" and
                op["responses"]["410"]["$ref"].endswith("/DirectoryExpired"),
                "directory access and expiry")
        if "{id}" in path:
            room = next(p for p in params if p["name"] == "id")
            pattern = resolve(doc, room["schema"])["pattern"]
            require(re.fullmatch(pattern, "123@chatroom") and
                    not re.fullmatch(pattern, "wxid_person"), "room ID only")
    require({"nickname", "remark", "is_friend", "target", "cached_at"} <=
            set(schemas["Contact"]["required"]), "contact identity and friendship fields")
    action = schemas["ActionRequest"]
    require(paths["/actions"]["post"]["x-controlled-target-scope"] == "people.manage"
            and action["if"] == {"required": ["delivery"]}
            and action["else"]["else"]["required"] == ["reply_to_event_id"]
            and "reply_to_event_id" in action["properties"]
            and "mentions" not in schemas["Text"]["properties"], "group reply authority")
    kinds = {e["properties"]["type"]["enum"][0]: e for e in schemas["Event"]["oneOf"]
             if e.get("x-m3") != "reserved"}
    require(kinds.keys() == set(profile["events"]) == {"message", "message.revoked", "action.changed"},
            "M3 event types")
    redacted = kinds["message.revoked"]["properties"]["data"]
    require(redacted["properties"] == {} and not redacted["additionalProperties"],
            "revocation must remove message data")
    msg = resolve(doc, kinds["message"]["properties"]["data"])
    require({"direction", "conversation", "sender_id", "native_mentions", "mentions_all",
             "mentions_self", "mentions_verified"} <= set(msg["required"])
            and msg["properties"]["direction"]["const"] == "incoming"
            and "local_id" not in msg["properties"] and not msg["additionalProperties"],
            "incoming messages only, no local row IDs")
    room_rule = next(rule for rule in msg["allOf"] if "conversation" in rule["if"]["properties"])
    mention, bot_quote = room_rule["then"]["oneOf"]
    group, quote_props = mention["properties"], bot_quote["properties"]
    require(set(msg["properties"]) == {"message_id", "conversation", "direction", "sender_id", "kind",
            "text", "native_mentions", "mentions_verified", "mentions_all", "mentions_self",
            "owner_bot_quote", "quoted_media", "quoted", "room_grant"},
            "only current message evidence belongs on the wire")
    require(room_rule["if"]["properties"]["conversation"]["properties"]["type"]["const"] == "room"
            and group["mentions_verified"]["const"] is True and group["mentions_self"]["const"] is True
            and group["mentions_all"]["const"] is False and group["native_mentions"]["minItems"] == 1
            and room_rule["else"]["properties"]["native_mentions"]["maxItems"] == 0
            and all(room_rule["else"]["properties"][k]["const"] is False
                    for k in ("mentions_verified", "mentions_self", "mentions_all"))
            and mention["not"] == {"required": ["owner_bot_quote"]}
            and room_rule["else"]["not"] == {"required": ["owner_bot_quote"]}
            and bot_quote["required"] == ["owner_bot_quote"]
            and quote_props["kind"]["const"] == "quote"
            and quote_props["message_id"]["pattern"] == "^[1-9][0-9]{0,18}$"
            and quote_props["quoted"]["properties"]["available"]["const"] is True
            and quote_props["quoted"]["properties"]["kind"]["not"]["const"] == "unknown"
            and msg["properties"]["owner_bot_quote"]["pattern"] == "^[1-9][0-9]{0,18}$"
            and all(quote_props[k]["const"] is False for k in ("mentions_verified", "mentions_self", "mentions_all"))
            and quote_props["native_mentions"]["maxItems"] == 0,
            "each room event requires its own native mention or a verified owner quote of a bot message")
    for path, method in (("/events", "get"), ("/events/ack", "post")):
        expired = resolve(doc, paths[path][method]["responses"]["410"])
        event_error = expired["content"]["application/json"]["schema"]
        require(any("cursor_range" in clause.get("required", ()) for clause in event_error["allOf"]),
                "event gap must return available range")


def check_room_grants(doc):
    profile = doc["x-room-grants"]
    require(profile["since"] == "0.15.0" and profile["paired-client"] == "wechat-native"
            and profile["peer-requires"] == ["m3", "m4", "phase2", "room_grants"]
            and profile["capability"] == {"name": "room_grants", "direction": "receive"},
            "paired and negotiated room admission")
    require(profile["session-scope"] == ["binding", "room", "sender"]
            and profile["triggers"] == ["verified_native_mention", "owner_bot_quote"]
            and profile["reply-to"] == "same_room_event"
            and all(profile[k] is False for k in ("requires-friend", "allow-personal-fallback",
                                                 "allow-admin-origin", "backfill-history")),
            "public room members cannot acquire individual or owner authority")
    paths, schemas = doc["paths"], doc["components"]["schemas"]
    for op in paths["/people"].values():
        require(op["x-required-scope"] == "people.manage" and op["x-required-client"] == "wechat-native",
                "only the paired client can manage room grants")
        response = resolve(doc, op["responses"]["200"]["content"]["application/json"]["schema"])
        require(response is schemas["People"] and not response["additionalProperties"]
                and set(response["required"]) == response["properties"].keys() == {"binding", "people", "rooms"}
                and resolve(doc, response["properties"]["binding"]) is schemas["Binding"],
                "read and update both return bound person and room lists")
    put = paths["/people"]["put"]
    request = put["requestBody"]
    body = resolve(doc, request["content"]["application/json"]["schema"])
    require(request["required"] and body["required"] == ["people"] and not body["additionalProperties"]
            and body["properties"].keys() == {"people", "rooms"} and "default" not in body["properties"]["rooms"]
            and profile["require-explicit-rooms-when-active"] is True
            and put["x-max-json-bytes"] == 192 * 1024 and "413" in put["responses"],
            "an older sender-only client cannot silently remove active room grants")
    header = doc["components"]["parameters"]["RoomGrants"]
    require(profile["client-header"] == header["name"] == "X-Wechat-Room-Grants"
            and header["in"] == "header" and header["required"] is False
            and header["schema"] == {"type": "string", "const": "1"}, "room-aware client header")
    for op in (paths["/events"]["get"], put):
        require(sum(resolve(doc, p) is header for p in op["parameters"]) == 1
                and op["responses"]["422"] == {"$ref": "#/components/responses/Error422"},
                "old clients must not receive room events or replace active room grants")
    for field, schema, identity, good, bad in (
            ("people", "PeopleList", "PersonId", "wxid_test-1", "123@chatroom"),
            ("rooms", "RoomGrantList", "RoomId", "123@chatroom", "wxid_test-1")):
        items = resolve(doc, body["properties"][field])
        require(items is schemas[schema] is resolve(doc, schemas["People"]["properties"][field])
                and items["type"] == "array" and items["uniqueItems"] and items["maxItems"] == 500
                and items.get("minItems", 0) == 0, "separately bounded, distinct, non-null " + field)
        item = resolve(doc, items["items"])
        require(item is schemas[identity] and re.fullmatch(item["pattern"], good)
                and not re.fullmatch(item["pattern"], bad), "distinct person and room grant IDs")
    message = schemas["Message"]
    flag = message["properties"]["room_grant"]
    scoped = message["dependentSchemas"]["room_grant"]["properties"]
    require(profile["event-flag"] == "data.room_grant" and flag["type"] == "boolean" and flag["const"] is True
            and "room_grant" not in message["required"]
            and scoped["message_id"]["pattern"] == "^[1-9][0-9]{0,18}$"
            and scoped["conversation"]["properties"]["type"] == {"const": "room"},
            "room marker must be true, on a native room event and never on a private message")


def check_m4(doc):
    previous, profile = doc["x-m3-profile"], doc["x-m4-profile"]
    require(all(profile[k] == v for k, v in previous.items() if k != "scopes")
            and set(profile["scopes"]) == set(previous["scopes"]) | {"media.read"},
            "M4 must preserve M3 identity and add only media.read")
    require(profile["event-media"] == {"window-seconds": EVENT_WINDOW_SECONDS, "max-cache-seconds": EVENT_WINDOW_SECONDS,
                                       "allow-as-attachment": False}, "inbound media lifetime and use")
    paths, schemas = doc["paths"], doc["components"]["schemas"]
    op = paths[EVENT_MEDIA]["post"]
    require(op["x-required-scope"] == "media.read" and op["x-required-client"] == "wechat-native"
            and op["x-required-additional-scopes"] == ["events.read"], "event media authorization")
    params = [resolve(doc, p) for p in op["parameters"]]
    require("requestBody" not in op and len(params) == 5 and all(p["required"] for p in params)
            and all(p["in"] == ("path" if p["name"] == "event_id" else "header") for p in params),
            "event media only accepts event_id and binding headers")
    event_id = next(p["schema"] for p in params if p["name"] == "event_id")
    pattern = resolve(doc, event_id)["pattern"]
    require(re.fullmatch(pattern, "event-1") and not re.fullmatch(pattern, "../other"),
            "opaque event path segment")
    require({"200", "400", "401", "403", "404", "409", "413", "422", "503", "507"}
            <= op["responses"].keys(), "event media errors")
    response = resolve(doc, op["responses"]["200"]["content"]["application/json"]["schema"])
    ready, status = response["oneOf"]
    common = {"binding", "event_id", "kind", "state"}
    metadata = {"media_id", "sha256", "bytes", "mime_type", "filename", "quality", "expires_at"}
    for branch, fields in ((ready, common | metadata), (status, common)):
        props = branch["properties"]
        require(set(branch["required"]) == props.keys() == fields
                and branch["additionalProperties"] is False and props["event_id"] == event_id
                and resolve(doc, props["binding"]) == schemas["Binding"]
                and M4_MEDIA <= set(resolve(doc, props["kind"])["enum"]),
                "closed, bound event media response")
    props = ready["properties"]
    require(props["state"]["const"] == "ready" and props["quality"]["const"] == "original"
            and set(status["properties"]["state"]["enum"]) == {"pending", "thumbnail", "unavailable"},
            "download original media only when ready")
    digest = resolve(doc, props["sha256"])["pattern"]
    require(re.fullmatch(digest, "a" * 64) and not re.fullmatch(digest, "a" * 63), "full SHA-256")
    for schema in (ready, schemas["UploadRequest"], schemas["Media"]):
        fields = schema["properties"]
        require(resolve(doc, fields["bytes"])["minimum"] == 1, "positive media length")
        name = resolve(doc, fields["filename"])
        require(name["x-max-utf8-bytes"] == 255 and re.fullmatch(name["pattern"], "中文 #1 (草稿).pdf")
                and not re.fullmatch(name["pattern"], "../escape"), "safe original basename")
    formats = {entry["properties"]["kind"]["const"]: entry["properties"]
               for entry in schemas["MediaFormat"]["oneOf"]}
    require(M4_MEDIA <= formats.keys()
            and formats["native_gif"]["mime_type"]["const"] == "image/gif"
            and set(formats["image"]["mime_type"]["enum"]) == {"image/jpeg", "image/png"}
            and "application/octet-stream" in formats["file"]["mime_type"]["enum"],
            "native GIF and still image separation")
    for download in paths["/media/{id}"].values():
        require(download["x-required-scope"] == "media.read" and download["x-event-media"] == {
            "required-client": "wechat-native", "additional-scopes": ["events.read"]},
            "check event authority on every inbound read")
        for code in ("200", "206") if "206" in download["responses"] else ("200",):
            headers = download["responses"][code]["headers"]
            require(all(headers[k]["required"] for k in ("ETag", "X-Content-SHA256", "Content-Length"))
                    and headers["X-Content-SHA256"]["schema"]["pattern"] == digest, "download integrity")


def check_phase2_media(doc):
    schemas = doc["components"]["schemas"]
    kinds = M4_MEDIA | PHASE2_MEDIA
    incoming, status = schemas["EventMedia"]["oneOf"]
    require(set(schemas["Attachment"]["properties"]["type"]["enum"]) == kinds
            and set(resolve(doc, status["properties"]["kind"])["enum"]) == kinds,
            "all media kinds on send and inbound status")
    for schema in (incoming, schemas["UploadRequest"], schemas["Media"]):
        fields = schema["properties"]
        require(set(resolve(doc, fields["kind"])["enum"]) == kinds
                and resolve(doc, fields["bytes"])["maximum"] == MAX_MEDIA_BYTES
                and "duration_ms" not in fields, "media size envelope and derived duration")
        rules = [resolve(doc, item) for item in schema["allOf"]]
        expected = "EventMediaFormat" if schema is incoming else "MediaFormat"
        require(rules == [schemas[expected]], "distinct receive and upload media formats")
    event_format = schemas["EventMediaFormat"]
    sticker = schemas["InboundStickerMime"]
    require(event_format["if"] == {"properties": {"kind": {"const": "native_gif"}}}
            and resolve(doc, event_format["then"]["properties"]["mime_type"]) is sticker
            and sticker["type"] == "string" and set(sticker["enum"]) == STICKER_TYPES
            and resolve(doc, event_format["else"]) is schemas["MediaFormat"],
            "only received stickers expand the MIME list")
    branches = schemas["MediaFormat"]["oneOf"]
    formats = {s["properties"]["kind"]["const"]: s for s in branches}
    require(formats.keys() == kinds and len(branches) == len(kinds)
            and all(schema["properties"]["bytes"]["maximum"] == MAX_MEDIA_BYTES
                    for schema in formats.values()), "signed Android file length for all media kinds")
    video = formats["video"]["properties"]
    require(video["mime_type"]["const"] == "video/mp4",
            "native video is MP4 only")


def check_uploads(doc):
    paths, components = doc["paths"], doc["components"]
    responses = components["responses"]
    rejected = responses["ErrorUpload422"]
    invalid_media = "invalid_media"
    require(invalid_media in components["schemas"]["Error"]["properties"]["code"]["enum"],
            "upload declaration error in common error schema")
    for name, value in (("X-Error-Code", invalid_media), ("X-Retryable", False)):
        header = rejected["headers"][name]
        require(header["required"] and header["schema"]["const"] == value,
                "definitive upload format rejection in headers")
    base, specific = rejected["content"]["application/json"]["schema"]["allOf"]
    require(resolve(doc, base) == components["schemas"]["Error"]
            and specific["properties"] == {"code": {"const": invalid_media},
                                           "retryable": {"const": False}},
            "definitive upload format rejection in JSON")
    require([(path, verb, code) for path, methods in paths.items() for verb, op in methods.items()
             for code, response in op["responses"].items() if resolve(doc, response) == rejected]
            == [("/uploads", "post", "422")], "format rejection is specific to upload creation")
    complete = paths["/uploads/{id}/complete"]["post"]["responses"]
    published = complete["200"]["content"]["application/json"]["schema"]
    require(resolve(doc, published) == components["schemas"]["Media"]
            and resolve(doc, complete["422"]) == responses["Error422"],
            "completion returns published type and retains independent content errors")
    generic_codes = responses["Error422"]["content"]["application/json"]["schema"]["allOf"][1]
    require(invalid_media not in generic_codes["properties"]["code"]["enum"],
            "other 422 errors cannot signal reclassification")


def check_phase2_quote(doc):
    schemas = doc["components"]["schemas"]
    request, quote = schemas["ActionRequest"], schemas["Quote"]
    choices = request["properties"]["content"]["oneOf"]
    text = quote["properties"]["text"]
    require({item["$ref"].split("/")[-1] for item in choices} == {
                "Text", "Quote", "Attachment", "RoomMention", "RoomMentionBatch"}
            and set(quote["required"]) == quote["properties"].keys() == {"type", "text"}
            and not quote["additionalProperties"] and quote["properties"]["type"]["const"] == "quote"
            and text["maxLength"] == 8000 and re.search(text["pattern"], "引用回复")
            and not re.search(text["pattern"], "  "), "text-only quote without sender-supplied metadata")
    require(any(rule["if"]["properties"]["content"]["properties"]["type"]["const"] == "quote"
                and rule["then"]["required"] == ["reply_to_event_id"] for rule in request["allOf"])
            and request["else"]["if"]["properties"]["target"]["properties"]["id"]["const"] == "filehelper"
            and request["else"]["then"]["not"]["required"] == ["reply_to_event_id"],
            "every native quote requires the source event, never filehelper")
    message = schemas["Message"]
    quoted = resolve(doc, message["properties"]["quoted"])
    require(set(message["properties"]["kind"]["enum"]) == M4_MEDIA | PHASE2_MEDIA | {"text", "quote", "voice"}
            and any(rule["if"]["properties"].get("kind", {}).get("const") == "quote"
                    and set(rule["then"]["required"]) == {"text", "quoted"}
                    and rule["else"]["not"]["required"] == ["quoted"] for rule in message["allOf"]),
            "incoming quotes separate current text and original context")
    require(set(quoted["required"]) == {"message_id", "kind", "available"}
            and not quoted["additionalProperties"]
            and {key: prop["type"] for key, prop in quoted["properties"].items()}
            == {"message_id": "string", "kind": "string", "text": "string", "available": "boolean"},
            "no grant, sender or room authority in quoted context")
    source = quoted["properties"]
    id_pattern = source["message_id"]["pattern"]
    unavailable, opaque = quoted["allOf"]
    require(re.fullmatch(id_pattern, "9223372036854775807") and not re.fullmatch(id_pattern, "0")
            and not re.fullmatch(id_pattern, "01") and not re.fullmatch(id_pattern, "event_1")
            and set(source["kind"]["enum"]) == set(message["properties"]["kind"]["enum"]) | {"unknown"}
            and source["text"]["maxLength"] == 8000, "native quoted identity and text bounds")
    require(unavailable["if"]["properties"]["available"]["const"] is False
            and unavailable["then"]["properties"]["kind"]["const"] == "unknown"
            and set(opaque["if"]["properties"]["kind"]["not"]["enum"]) == {"text", "quote"}
            and opaque["then"]["not"]["required"] == ["text"], "redact unavailable or media quote body")
    # Excluding owner_bot_quote leaves only the real mention branch in a room.
    # check_m3 also requires a private event to have no mention fields set.
    marker = message["properties"]["quoted_media"]
    evidence = message["dependentSchemas"]["quoted_media"]
    media = evidence["properties"]
    original = media["quoted"]["properties"]
    require(marker["type"] == "boolean" and marker["const"] is True
            and "quoted_media" not in message["required"]
            and media["kind"]["const"] == "quote" and media["message_id"]["pattern"] == id_pattern
            and set(media["conversation"]["properties"]["type"]["enum"]) == {"room", "contact"}
            and "mentions_self" not in media
            and evidence["not"] == {"required": ["owner_bot_quote"]}
            and original["available"]["const"] is True
            and set(original["kind"]["enum"]) == M4_MEDIA | PHASE2_MEDIA,
            "only native room mentions or same-contact quotes can reference incoming media")
    route = doc["paths"][EVENT_MEDIA]["post"]["x-quoted-media"]
    require(route["since"] == "0.14.0"
            and set(route["peer-requires"]) == {"m3", "m4", "phase2", "quoted_media"}
            and route["event-flag"] == "data.quoted_media" and route["lookup"] == "outer_quote_event_id"
            and route["source"] == {"room": "earlier_incoming_same_room",
                                    "contact": "earlier_incoming_same_contact_same_sender"}
            and route["requires-original-event"] is False,
            "quoted media uses only the current outer event and a verified earlier incoming row")
    header = doc["components"]["parameters"]["DirectQuotes"]
    users = [(path, method) for path, ops in doc["paths"].items() for method, op in ops.items()
             for param in op.get("parameters", []) if resolve(doc, param) is header]
    require(users == [("/events", "get")]
            and route["direct-client-header"] == header["name"] == "X-WeChat-Direct-Quotes"
            and header["in"] == "header" and header["required"] is False
            and header["schema"] == {"type": "string", "const": "1"},
            "only event pages negotiate the optional private quoted-media flag")


def check_transcript(doc):
    paths, schemas = doc["paths"], doc["components"]["schemas"]
    op = paths[EVENT_TRANSCRIPT]["post"]
    require(op["x-since"] == "0.5.2" and op["x-required-client"] == "wechat-native"
            and op["x-required-scope"] == "media.read"
            and op["x-required-additional-scopes"] == ["events.read"], "transcript authorization")
    require(op["parameters"] == paths[EVENT_MEDIA]["post"]["parameters"],
            "transcript only accepts event_id and binding headers")
    request = op["requestBody"]
    require(request["required"] and request["content"] == {
        "application/json": {"schema": {"type": "object", "properties": {},
                                        "additionalProperties": False}}
    }, "explicit empty transcript request")
    require(op["responses"].keys() ==
            {"200", "400", "401", "403", "404", "409", "413", "422", "429", "503", "507"},
            "transcript response set")
    response = resolve(doc, op["responses"]["200"]["content"]["application/json"]["schema"])
    require(response == schemas["EventTranscript"], "transcript schema")
    ready, status = response["oneOf"]
    media_fields = schemas["EventMedia"]["oneOf"][0]["properties"]
    common = {"binding", "event_id", "state"}
    for branch, fields in ((ready, common | {"text"}), (status, common)):
        properties = branch["properties"]
        require(branch["type"] == "object" and branch["additionalProperties"] is False
                and set(branch["required"]) == properties.keys() == fields
                and all(properties[k] == media_fields[k] for k in ("binding", "event_id")),
                "closed transcript branch with bound source event")
    require(ready["properties"]["state"]["const"] == "ready"
            and set(status["properties"]["state"]["enum"]) == {"pending", "unavailable"},
            "only ready has transcript text")
    definition = ready["properties"]["text"]
    require(definition["type"] == "string"
            and (definition["minLength"], definition["maxLength"]) == (1, 8000)
            and re.search(definition["pattern"], "你好")
            and not re.search(definition["pattern"], " \u3000")
            and all(re.search(definition["not"]["pattern"], value)
                    for value in ("你好\r", "你好\n", "你好\t", "你好\0", "你好\x7f", "你好\x85"))
            and not re.search(definition["not"]["pattern"], "你好，微信。"), "bounded transcript")
    require(any(rule["if"]["properties"] == {"kind": {"const": "voice"}}
                and rule["then"]["properties"] == {"text": False}
                for rule in schemas["Message"]["allOf"]), "voice events carry no text")


def check_m5(doc):
    old, profile = doc["x-m4-profile"], doc["x-m5-profile"]
    require(all(profile[k] == v for k, v in old.items()), "M5 preserves M4 identity and scopes")
    phase = profile["phase2"]
    directions = {"voice": ["receive"], "video": ["send", "receive"], "quote": ["send", "receive"]}
    require(set(phase["peer-requires"]) == {"m3", "m4", "phase2"}
            and phase["capabilities"] == directions
            and phase["voice"] == {"peer-requires": ["voice_text"], "window-seconds": EVENT_WINDOW_SECONDS,
                                   "max-native-starts": 1}, "negotiated Phase 2 only")
    capability = doc["components"]["schemas"]["Capability"]
    rules = capability["allOf"]
    names = {rule["if"]["properties"]["name"]["const"]: rule["then"] for rule in rules}
    send_only = {"typing", "room_mention", "room_mention_batch", "room_mention_cron",
                 "owner_dm_direct", "owner_room_direct"}
    require(names.keys() == directions.keys() | send_only | {"favorites_owner", "room_grants", "friend_requests", "native_gif"}
            and names["friend_requests"] == names["favorites_owner"]
            and len(rules) == len(names)
            and all(names[k]["properties"] == {"direction": {"const": "send"},
                                               "max_bytes": False, "mime_types": False}
                    for k in send_only)
            and names["favorites_owner"]["properties"] == {"direction": {"enum": ["read", "send"]},
                                                           "max_bytes": False, "mime_types": False}
            and all(names[k]["properties"] == {"direction": {"const": "receive"},
                                               "max_bytes": False, "mime_types": False}
                    for k in ("voice", "room_grants"))
            and all(names[k]["properties"]["direction"]["enum"] == ["send", "receive"]
                    for k in ("video", "quote", "native_gif")), "capability directions")
    sticker = names["native_gif"]
    require(sticker["if"] == {"properties": {"direction": {"const": "receive"}}}
            and resolve(doc, sticker["then"]["properties"]["mime_types"]["items"])
                is doc["components"]["schemas"]["InboundStickerMime"]
            and sticker["else"]["properties"]["mime_types"]["items"] == {"const": "image/gif"},
            "receiving stickers never extends native GIF upload capabilities")
    video = names["video"]["properties"]
    require(capability["properties"]["max_bytes"]["maximum"] == MAX_MEDIA_BYTES
            and video["max_bytes"]["maximum"] == MAX_MEDIA_BYTES
            and video["mime_types"]["items"]["enum"] == ["video/mp4"], "negotiated video limits")
    check_phase2_media(doc)
    check_phase2_quote(doc)
    check_transcript(doc)


def check_typing(doc):
    op = doc["paths"][EVENT_TYPING]["post"]
    require(op["x-required-client"] == "wechat-native"
            and op["x-required-scope"] == "actions.send"
            and op["x-required-additional-scopes"] == ["events.read"]
            and op["x-required-origin"] == "direct_inbound" and op["x-since"] == "0.9.0",
            "typing bound to an authorized private event")
    schemas = doc["components"]["schemas"]
    request = resolve(doc, op["requestBody"]["content"]["application/json"]["schema"])
    response = resolve(doc, op["responses"]["200"]["content"]["application/json"]["schema"])
    require(op["requestBody"]["required"] and request == {
        "type": "object", "additionalProperties": False, "required": ["active"],
        "properties": {"active": {"type": "boolean"}},
    }, "closed typing request without a caller-supplied target")
    require(response["additionalProperties"] is False
            and set(response["required"]) == {"binding", "event_id", "active"}
            and response["properties"] == {"binding": {"$ref": "#/components/schemas/Binding"},
                                          "event_id": {"$ref": "#/components/schemas/EventId"},
                                          "active": {"type": "boolean"}}, "bound typing acknowledgement")
    typing, = [rule["then"]["properties"] for rule in schemas["Capability"]["allOf"]
               if rule["if"]["properties"]["name"]["const"] == "typing"]
    require(typing == {"direction": {"const": "send"}, "max_bytes": False, "mime_types": False},
            "typing is a transient send capability without media")


def check_favorites(doc):
    profile, schemas = doc["x-phase3-profile"], doc["components"]["schemas"]
    old = doc["x-m5-profile"]
    require(profile["extends"] == "x-m5-profile"
            and set(profile["scopes"]) == set(old["scopes"]) | {"favorites.read", "favorites.write"},
            "Phase 3 extends only the paired native client's privileges")
    rules = profile["favorites"]
    require(rules["peer-requires"] == ["favorites"] and rules["origin"] == "owner_signed_or_private_inbound"
            and rules["owner-pin"] == "sha256-bound-wxid" and rules["window-seconds"] == EVENT_WINDOW_SECONDS
            and rules["public-events"] is False, "private, owner-only favorite access")
    require(rules["idempotency-scope"] == doc["x-delivery"]["idempotency-scope"]
            and rules["max-native-writes-per-key"] == 1 and rules["replay"] == "lookup_only",
            "one favorite permit and lookup-only replay")
    signature = rules["owner-signature"]
    require(signature["since"] == "0.13.0" and signature["algorithm"] == "HMAC-SHA256"
            and signature["max-clock-skew-seconds"] == 300 and signature["capability"] == "favorites_owner"
            and signature["domain"] == "wn-favorites-v2" and signature["fields"] == (
                "ledger_id installation_id account_id binding_epoch owner_id timestamp operation "
                "Idempotency-Key origin_event_id source_event_id kind q limit cursor id sha256(text) url title"
            ).split(), "signed favorite request fields and order")
    for path, scope, body, response in (
            (FAVORITE_QUERY, "favorites.read", "FavoriteQuery", "FavoritePage"),
            (FAVORITE_ADD, "favorites.write", "FavoriteAdd", "FavoriteReceipt")):
        op = doc["paths"][path]["post"]
        require(op["x-since"] == "0.6.0" and op["x-phase3"] == "handler"
                and op["x-required-client"] == "wechat-native" and op["x-required-scope"] == scope
                and op["x-required-additional-scopes"] == ["events.read"]
                and op["x-required-origin"] == rules["origin"], "favorite authorization " + path)
        names = ["Ledger", "Installation", "Account", "Epoch"] + (["Key"] if path == FAVORITE_ADD else [])
        require(op["parameters"] == [{"$ref": "#/components/parameters/" + n} for n in names],
                "favorite credentials only in required headers")
        request = op["requestBody"]
        require(request["required"] and resolve(doc, request["content"]["application/json"]["schema"])
                == schemas[body], "mandatory favorite envelope")
        result = op["responses"]
        expected = {"200", "400", "401", "403", "409", "413", "422", "429", "503", "504", "507"}
        if path == FAVORITE_QUERY:
            expected.add("410")
        require(result.keys() == expected
                and resolve(doc, result["200"]["content"]["application/json"]["schema"]) == schemas[response],
                "favorite responses")
    timeout = doc["components"]["responses"]["Error504"]["content"]["application/json"]["schema"]
    require("wechat_timeout" in schemas["Error"]["properties"]["code"]["enum"]
            and timeout["allOf"][1]["properties"] == {"code": {"const": "wechat_timeout"},
                                                      "retryable": {"const": False}},
            "ambiguous write timeout must not authorize a new request")

    def closed(branch, mandatory, optional=""):
        require(branch["type"] == "object" and branch["additionalProperties"] is False
                and set(branch["required"]) == set(mandatory.split())
                and branch["properties"].keys() == set((mandatory + " " + optional).split()),
                "unexpected favorite fields for " + mandatory)
        return branch["properties"]

    event = schemas["FavoriteEventId"]
    require(re.fullmatch(event["pattern"], "a" * 48)
            and all(not re.fullmatch(event["pattern"], s) for s in ("123", "a" * 47, "A" * 48, "x" * 48)),
            "favorite origin must be a phone event ID")
    fid = schemas["FavoriteId"]
    require(re.fullmatch(fid["pattern"], "9223372036854775807")
            and all(not re.fullmatch(fid["pattern"], s) for s in ("0", "01", "-1", "a", "1" * 20)),
            "favorite local identifier syntax")
    proof = ["owner_id", "timestamp", "signature"]
    require(schemas["FavoriteAuthority"]["oneOf"] == [
        {"required": ["origin_event_id"], "not": {"anyOf": [{"required": [k]} for k in proof]}},
        {"required": proof},
    ], "legacy owner DM or complete signed request only")

    def authorized(branch, mandatory, optional=""):
        fields = closed(branch, mandatory, "origin_event_id owner_id timestamp signature " + optional)
        require(branch["allOf"] == [{"$ref": "#/components/schemas/FavoriteAuthority"}]
                and resolve(doc, fields["owner_id"]) == schemas["PersonId"]
                and fields["timestamp"]["type"] == "integer" and fields["timestamp"]["minimum"] == 1
                and fields["signature"]["pattern"] == "^[a-f0-9]{64}$",
                "complete, bound favorite authority")
        return fields

    listing, detail = schemas["FavoriteQuery"]["oneOf"]
    search = authorized(listing, "", "q kind limit cursor")
    lookup = authorized(detail, "id")
    require(resolve(doc, lookup["id"]) == fid and search["q"]["maxLength"] == 128
            and search["limit"] == {"type": "integer", "minimum": 1, "maximum": 20, "default": 10}
            and resolve(doc, search["cursor"])["maxLength"] == 256,
            "separate bounded search and single favorite detail")
    page = closed(schemas["FavoritePage"], "binding items", "next_cursor")
    item = closed(resolve(doc, page["items"]["items"]), "id kind synced", "title text url updated_ms")
    require(resolve(doc, page["binding"]) == schemas["Binding"] and page["items"]["maxItems"] == 20
            and page["next_cursor"] == search["cursor"] and resolve(doc, item["id"]) == fid
            and item["kind"] == search["kind"] and set(resolve(doc, item["kind"])["enum"])
            == {"text", "note", "link", "image", "file", "chat", "video", "voice", "other"}
            and item["synced"]["type"] == "boolean" and item["text"]["maxLength"] == 4000,
            "bounded favorite metadata, no paths or native attachments")
    memo, link, message = schemas["FavoriteAdd"]["oneOf"]
    note = authorized(memo, "kind text")
    web = authorized(link, "kind url", "title")
    source = authorized(message, "kind source_event_id")
    require(all(resolve(doc, f["origin_event_id"]) == event for f in (search, lookup, note, web, source))
            and source["kind"]["const"] == "message" and resolve(doc, source["source_event_id"]) == event,
            "all operations bind any supplied origin, only message has a source event")
    address = resolve(doc, web["url"])
    require(set(note["kind"]["enum"]) == {"text", "note"} and note["text"]["maxLength"] == 4000
            and not re.search(note["text"]["pattern"], " \n")
            and web["kind"]["const"] == "link" and web["title"]["maxLength"] == 200
            and address["x-max-utf8-bytes"] == 2048 and web["url"] == item["url"]
            and re.fullmatch(address["pattern"], "https://example.invalid/path?q=1")
            and all(not re.fullmatch(address["pattern"], s)
                    for s in ("file:///tmp", "https://user@host", "https://test/a b")),
            "typed favorite payloads with safe URLs")
    known, other = schemas["FavoriteReceipt"]["oneOf"]
    confirmed = closed(known, "binding state id")
    pending = closed(other, "binding state")
    require(confirmed["binding"] == pending["binding"] == page["binding"]
            and resolve(doc, confirmed["id"]) == fid
            and set(confirmed["state"]["enum"]) == {"local", "synced"}
            and set(pending["state"]["enum"]) == {"unknown", "unavailable"},
            "favorite receipts require evidence and distinguish local from synced")


def check_admin_delivery(doc):
    profile = doc["x-admin-delivery"]
    op = doc["paths"]["/actions"]["post"]
    require(profile["since"] == "0.7.0" and profile["extends"] == "x-phase3-profile"
            and profile["paired-client"] == "wechat-native" and profile["owner-pin"] == "sha256-bound-wxid"
            and profile["default-targets"] == ["owner", "filehelper"]
            and profile["owner-dm-window-seconds"] == EVENT_WINDOW_SECONDS
            and profile["additional-scope"] == "delivery.send"
            and op["x-admin-delivery-scopes"] == ["actions.send", "people.manage", "delivery.send"],
            "dedicated admin signature in addition to paired client and current owner")
    schemas = doc["components"]["schemas"]
    request = schemas["ActionRequest"]
    signed = request["then"]
    require(request["if"] == {"required": ["delivery"]}
            and signed["not"] == {"required": ["reply_to_event_id"]}
            and signed["if"]["properties"]["target"]["properties"]["type"]["const"] == "room"
            and signed["then"]["properties"]["delivery"]["required"] == ["confirmation"],
            "admin deliveries exclude replies and quotes, room delivery requires signed proof")
    deadline = signed["properties"]["deadline"]["pattern"]
    require(re.fullmatch(deadline, "2000-01-01T00:00:00Z")
            and re.fullmatch(deadline, "2000-01-01T00:00:00+00:00")
            and not re.fullmatch(deadline, "2000-01-01T00:00:00.9Z"), "whole-second delivery deadline")
    proof = resolve(doc, request["properties"]["delivery"])
    props = proof["properties"]
    require(proof == schemas["AdminDelivery"] and not proof["additionalProperties"]
            and set(proof["required"]) == {"channel", "owner_id", "signature"}
            and props.keys() == set(proof["required"]) | {"origin_event_id", "confirmation"}
            and resolve(doc, props["owner_id"]) == schemas["PersonId"]
            and set(props["channel"]["enum"]) == {"owner_dm", "owner_room", "webui", "cron"}
            and props["signature"]["pattern"] == "^[0-9a-f]{64}$", "closed admin delivery envelope")
    dm, room, other = proof["then"], proof["else"]["then"], proof["else"]["else"]
    direct = profile["owner-dm-direct"]
    require(direct["since"] == "0.12.0" and direct["requires-origin-event"] is True
            and direct["capability"] == {"name": "owner_dm_direct", "direction": "send"}
            and direct["external-proof"] == "^[0-9a-f]{64}$", "authenticated owner DM direct capability")
    group = profile["owner-room-direct"]
    require(group["since"] == "0.13.0" and group["requires-origin-event"] is True
            and group["capability"] == {"name": "owner_room_direct", "direction": "send"}
            and group["window-seconds"] == EVENT_WINDOW_SECONDS
            and group["proof"] == "^[0-9a-f]{64}$"
            and proof["else"]["if"]["properties"]["channel"]["const"] == "owner_room"
            and room["required"] == ["origin_event_id", "confirmation"]
            and room["properties"]["confirmation"]["pattern"] == group["proof"],
            "authenticated owner room requires both a native source and signed operation proof")
    dm_proof = dm["properties"]["confirmation"]["pattern"]
    require(proof["if"]["properties"]["channel"]["const"] == "owner_dm"
            and dm["required"] == ["origin_event_id"]
            and props["origin_event_id"]["pattern"] == "^[0-9a-f]{48}$"
            and all(re.fullmatch(dm_proof, s) for s in ("a" * 64, "a" * 48 + ":" + "b" * 8))
            and not any(re.fullmatch(dm_proof, s) for s in (
                "", "x" * 64, "A" * 64, "a" * 63, "0" * 65, "a" * 48, "a" * 48 + ":" + "b" * 9))
            and other["not"] == {"required": ["origin_event_id"]}
            and other["properties"]["confirmation"]["pattern"] == "^[0-9a-f]{64}$"
            and other["if"]["properties"]["channel"]["const"] == "cron"
            and other["then"]["required"] == ["confirmation"], "separate origin and channel evidence")
    mac = profile["signature"]
    require(mac["algorithm"] == "HMAC-SHA256" and mac["encoding"] == "lowercase-hex"
            and mac["key-bytes"] == 32 and mac["fields"] == [
                "wn-delivery-v1", "binding.ledger_id", "binding.installation_id", "binding.account_id",
                "binding.binding_epoch", "Idempotency-Key", "delivery.channel", "delivery.owner_id",
                "delivery.origin_event_id", "delivery.confirmation", "target.type", "target.id", "content.type",
                "sha256(content.text)", "content.media_id", "content.sha256", "unix_seconds(deadline)",
                "offline_policy", "depends_on_action_id"], "signed binding, target, approval and payload")


def check_room_mention(doc):
    profile = doc["x-room-mention"]
    require(profile["since"] == "0.10.0"
            and profile["extends"] == "x-admin-delivery"
            and profile["peer-requires"] == ["m3", "m4", "phase2", "room_mention"]
            and profile["capability"] == {"name": "room_mention", "direction": "send"}
            and profile["external-delivery-required"] is True and profile["max-members"] == 512
            and all(profile[prop] is False for prop in ("allow-self", "allow-all", "allow-offline-queue",
                                                        "allow-text-fallback")),
            "native room mention requires negotiation and external delivery")
    schemas = doc["components"]["schemas"]
    for flag in ("batch", "cron"):
        ext = profile[flag]
        require(ext["since"] == "0.12.0"
                and ext["capability"] == {"name": "room_mention_" + flag, "direction": "send"}
                and ext["peer-requires"] == [*profile["peer-requires"], "room_mention_batch"],
                "room mention extensions require explicit negotiation")
    require(profile["batch"]["allows-empty-body"] is True, "negotiated mention-only delivery")
    for name, field in (("RoomMention", "member_id"), ("RoomMentionBatch", "member_ids")):
        schema = schemas[name]
        props = schema["properties"]
        require(schema["type"] == "object" and schema["additionalProperties"] is False
                and set(schema["required"]) == props.keys() == {"type", "text", field}
                and props["type"] == {"const": "mention"}
                and not {field, "mentions"} & schemas["Text"]["properties"].keys(),
                "closed mention content without mixing single/batch fields or plain text")
        member = props[field]
        if field == "member_ids":
            require(member["type"] == "array" and member["uniqueItems"] is True
                    and member["minItems"] == 2 and member["maxItems"] == profile["max-members"],
                    "batch mention ID list must contain 2 to 512 unique members")
            member = member["items"]
        require(resolve(doc, member) == schemas["PersonId"]
                and all(re.fullmatch(member["not"]["pattern"], v) for v in ("ALL", "Everyone"))
                and not re.fullmatch(member["not"]["pattern"], "wxid_fixture"),
                "only individual IDs may be mentioned")
    text = schemas["RoomMention"]["properties"]["text"]
    batch = schemas["RoomMentionBatch"]["properties"]["text"]
    valid = ["@测试成员\u2005请检查。", "@Alpha Beta\u2005\n说明如下\n", "@📄\u2005x", "@甲\u2005", "@甲\u2005　\n"]
    invalid = ["@测试成员 请检查。", "@甲\u2005内容\u2005尾巴", "@甲乙 \u2005a",
               "@ 甲乙\u2005a", "@\u2005a", "@@甲\u2005a", "@所有人\u2005a", "@ALL\u2005a",
               "@甲\n乙\u2005a", "@甲\u2005a\0", "@" + "测" * 129 + "\u2005b"]
    require(text["type"] == "string" and text["minLength"] == 3 and text["maxLength"] == 8000
            and all(re.fullmatch(text["pattern"], v) for v in valid)
            and not any(re.fullmatch(text["pattern"], v) for v in invalid + ["@甲\u2005@乙\u2005通知"]),
            "single mention prefix must designate exactly one member")
    prefix = "@一\u2005"
    require(batch["type"] == "string" and batch["minLength"] == 6 and batch["maxLength"] == 8000
            and all(re.fullmatch(batch["pattern"], prefix + v) for v in valid)
            and not any(re.fullmatch(batch["pattern"], prefix + v) for v in invalid)
            and not any(re.fullmatch(batch["pattern"], v) for v in valid)
            and re.fullmatch(batch["pattern"], prefix * 512)
            and not re.fullmatch(batch["pattern"], prefix * 513),
            "multi-member mention requires contiguous prefixes and optional body")
    request = schemas["ActionRequest"]
    rule = [entry["then"] for entry in request["allOf"]
            if entry["if"]["properties"]["content"]["properties"]["type"] == {"const": "mention"}]
    require(rule == [{"required": ["delivery"], "properties": {
                "target": {"properties": {"type": {"const": "room"}}},
                "delivery": {"required": ["confirmation"], "properties": {
                    "channel": {"enum": ["owner_dm", "owner_room", "webui", "cron"]},
                }},
                "offline_policy": {"const": "reject"},
            }}], "native mention needs a signed, online-only admin room delivery")
    mac, base = profile["signature"], doc["x-admin-delivery"]["signature"]
    require(all(mac[k] == base[k] for k in ("algorithm", "encoding", "key-bytes"))
            and mac["fields"] == ["wn-delivery-mention-v1", *base["fields"][1:], "content.member_id"],
            "native mention signature is distinct and binds the exact member ID")
    multi = profile["batch"]["signature"]
    require(all(multi[k] == base[k] for k in ("algorithm", "encoding", "key-bytes"))
            and multi["fields"] == ["wn-delivery-mention-v2", *base["fields"][1:], "content.member_ids[*]"],
            "batch mention binds every member in order using a separate signature version")


def check_delivery(doc):
    rules = doc["x-delivery"]
    require(rules["authority"] == "phone" and rules["durable-before-response"] is True,
            "receipt authority")
    require(rules["idempotency-scope"] ==
            ["paired_client", "installation_id", "account_id", "Idempotency-Key"],
            "key namespace")
    require(rules["permit-commit-state"] == "submitting"
            and rules["allow-permit-reissue"] is False, "one-shot permit")
    require(set(rules["cancel-before-permit"]) == {"queued", "preparing"},
            "cancel boundary")
    transitions = rules["state-transitions"]
    schemas = doc["components"]["schemas"]
    states = schemas["Action"]["properties"]["state"]["enum"]
    require(set(states) == transitions.keys(), "state coverage")
    for state, next_states in transitions.items():
        require(set(next_states) <= set(states), "unknown state")
        if "submitting" in next_states:
            require(state == "preparing", "invalid permit source")
    for state in ("sent", "failed", "cancelled", "expired"):
        require(transitions[state] == [], "terminal regression")
    require(set(transitions["submitting"]) == {"sent", "failed", "unknown"}
            and set(transitions["unknown"]) == {"sent", "failed"}, "resend risk")


def check_fixture(doc, fixture):
    request = fixture.pop("request")
    key = fixture.pop("idempotency_key")
    require(fixture == {
        "fixture_only": True, "send_enabled": False, "device": "OnePlus 13",
        "android_user": 999, "package": "com.tencent.mm", "wechat_version": "8.0.81",
        "wechat_build": 3240, "abi": "arm64-v8a",
    } and fixture["fixture_only"] is True and fixture["send_enabled"] is False,
            "M1 isolation")
    components = doc["components"]
    schemas = components["schemas"]
    require(re.fullmatch(components["parameters"]["Key"]["schema"]["pattern"], key),
            "fixture key")
    for name, obj in (("ActionRequest", request), ("Binding", request["binding"]),
                      ("Target", request["target"]), ("Text", request["content"])):
        schema = schemas[name]
        require(set(schema["required"]) <= obj.keys() <= schema["properties"].keys(),
                "fixture fields " + name)
        for prop, value in obj.items():
            field = schema["properties"][prop]
            if "enum" in field:
                require(value in field["enum"], "fixture enum " + prop)
    require(request["target"] == {"type": "contact", "id": "filehelper"},
            "filehelper only")
    require(request["binding"] == {"ledger_id": "fixture-ledger",
            "installation_id": "fixture-installation", "account_id": "fixture-account",
            "binding_epoch": 1}, "synthetic binding only")
    require(request["deadline"] == "2000-01-01T00:00:00Z"
            and request["offline_policy"] == "reject"
            and request["content"] == {"type": "text", "text": "M1 offline fixture"},
            "expired offline fixture only")


def main():
    doc = read("openapi.json")
    require(doc["openapi"].startswith("3.1."), "OpenAPI version")
    require(doc["info"]["version"] == "1.0.0-draft.15", "mobile protocol version")
    require([s["url"] for s in doc["servers"]] == ["https://phone.invalid/v1"],
            "placeholder HTTPS only")
    require(doc["security"] == [{"clientCertificate": []}]
            and doc["components"]["securitySchemes"]["clientCertificate"]["type"]
            == "mutualTLS", "mTLS required")
    profile = doc["x-m2-profile"]
    require(profile["transport"] == "TLS 1.3"
            and profile["client-pin"] == "sha256-leaf-der-hex-lower"
            and profile["android-user"] == 999 and profile["wechat-build"] == 3240
            and profile["target"] == {"type": "contact", "id": "filehelper"}
            and profile["events"] == ["action.changed"], "M2 isolation profile")
    check_nodes(doc, doc)
    count = check_operations(doc)
    check_delivery(doc)
    check_m3(doc)
    check_room_grants(doc)
    check_m4(doc)
    check_m5(doc)
    check_uploads(doc)
    check_favorites(doc)
    check_typing(doc)
    check_admin_delivery(doc)
    check_room_mention(doc)
    check_fixture(doc, read("fixtures/m1.json"))
    print(f"PASS offline contract ({count} operations, M1 fixture, M2/M3/M4/M5 profiles, Phase 2/3, "
          "admin delivery, typing, owner DM/room, owner favorites, native quoted media, "
          "room grants, single/batch/Cron room mentions)")


if __name__ == "__main__":
    main()
