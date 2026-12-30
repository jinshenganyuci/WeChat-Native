from public import png
import base64
import datetime as dt
import hashlib
import json
import re
import secrets
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path as P
from urllib.parse import parse_qs, urlsplit

ip = "10.233.115.1"
binding = json.loads(P("tmp/binding.json").read_text())
users = {
    "owner": "管理员",
    "wx_friend": "测试好友",
    "wx_alt": "备用好友",
    "101@chatroom": "隔离报账群",
    "102@chatroom": "隔离对照群",
    "103@chatroom": "测试三群",
}


def stamp():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def events():
    return (
        [json.loads(x) for x in P("tmp/events").read_text().splitlines()] if P("tmp/events").exists() else []
    )


def log(*a):
    print(stamp(), *a, flush=True)


def save(name, d):
    P("tmp/" + name).write_text(json.dumps(d, ensure_ascii=False))


def load(name, default):
    return json.loads(P("tmp/" + name).read_text()) if P("tmp/" + name).exists() else default


actions = load("actions", {})
people = load("people", dict(people=[], rooms=[]))
uploads = {}
data = b"WeChat Native -- isolated guest file for audit.\n"


gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")
gif_path = "/gifs/" + "a" * 32 + ".gif"
resources = {
    "TG": (18876, "TG_CHANNELS_TOKEN", "tg_channels", "list_channels", {}),
    "QUARK": (18892, "SHIYUN_QUARK_HERMES_TOKEN", "shiyun_quark", "quark_browse",
              {"share": "https://pan.quark.cn/s/abcdef"}),
    "UC": (8766, "SHIYUN_UC_HERMES_TOKEN", "shiyun_uc", "uc_browse",
           {"share": "https://drive.uc.cn/s/abcdef"}),
    "GIF": (18796, "VIDEO2GIF_TOKEN", "video2gif", "twitter_to_gif", {"url": "https://x.com/example/status/123"}),
}
env = dict(row.split("=", 1) for row in P("build/lab/data/.env").read_text().splitlines() if "=" in row)


class H(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, d, code=200, mime="application/json", **headers):
        if self.server.server_port == 38445 and isinstance(d, dict):
            d = {**d, "binding": binding}
        b = d if type(d) == bytes else json.dumps(d, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(b)))
        for k, v in headers.items():
            self.send_header(k, str(v))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b)

    def handle1(self):
        global people
        p = urlsplit(self.path)
        path = p.path.removeprefix("/v1/")
        q = {k: v[0] for k, v in parse_qs(p.query).items()}
        m = self.command
        port = self.server.server_port
        b = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        d = json.loads(b) if b and m != "PATCH" else {}
        if port == 18796 and path == gif_path:
            assert not self.headers.get("Authorization")
            return self.send(gif, 200, "image/gif")
        if path == "/mcp":
            return self.resource(port, d)
        if port == 18444:
            return self.model(path, d)
        if port == 5279:
            log("ALIST", m, path, d.get("path", ""), bool(self.headers.get("Authorization")))
            if path == "/d/lab.txt":
                return self.send(data, 200, "text/plain")
            if path == "/api/me":
                return self.send(dict(code=200, data=dict(role=1, base_path="/")))
            if path == "/api/fs/get":
                return self.send(
                    dict(
                        code=200,
                        data=dict(
                            name="lab.txt",
                            size=len(data),
                            is_dir=False,
                            raw_url="http://" + ip + ":5279/d/lab.txt",
                        ),
                    )
                )
            return self.send({}, 404)
        if path.startswith("events/") and path.endswith("/media"):
            log("SOURCE_MEDIA", path)
            event_id = path.split("/")[1]
            if any(i["event_id"] == event_id and i["data"].get("quoted", {}).get("kind") == "image"
                   for i in events()):
                return self.send(dict(event_id=event_id, kind="image", state="ready", media_id="m_" + "2"*32,
                                      mime_type="image/png", quality="original", filename="photo.png",
                                      bytes=len(png), sha256=hashlib.sha256(png).hexdigest()))
            return self.send(
                dict(
                    event_id=path.split("/")[1],
                    kind="file",
                    state="ready",
                    media_id="m_" + "1" * 32,
                    mime_type="text/plain",
                    quality="original",
                    filename="audit.txt",
                    bytes=len(data),
                    sha256=hashlib.sha256(data).hexdigest(),
                )
            )
        if path.startswith("media/"):
            source = png if "m_" + "2"*32 in path else data
            digest = hashlib.sha256(source).hexdigest()
            log("SOURCE_BYTES", len(source))
            return self.send(
                source,
                206,
                "application/octet-stream",
                **{
                    "Content-Range": f"bytes 0-{len(source) - 1}/{len(source)}",
                    "ETag": '"' + digest + '"',
                    "X-Content-SHA256": digest,
                },
            )
        if path == "status":
            return self.send(
                dict(
                    **binding,
                    service="ready",
                    hook="ready",
                    last_seq=len(events()),
                    latest_seq=len(events()),
                    event_seq=len(events()),
                    account_state="ready",
                )
            )
        if path == "capabilities":
            return self.send(
                dict(
                    items=[
                        dict(name=n, direction=a, enabled=True)
                        for n, a in [
                            ("room_grants", "receive"),
                            ("quote", "send"),
                            ("quote", "receive"),
                            ("text", "send"),
                            ("file", "send"),
                        ]
                    ]
                )
            )
        if path == "contacts":
            return self.send(
                dict(
                    items=[
                        dict(
                            target=dict(type="room" if "@" in k else "contact", id=k),
                            nickname=v,
                            remark="测试备注" if k == "wx_friend" else "",
                            is_friend="@" not in k,
                        )
                        for k, v in users.items()
                        if q.get("q", "") in k + v
                    ]
                )
            )
        if path == "people":
            if m == "PUT":
                if people != d:
                    log(m, path, d)
                people = d
                save("people", people)
            return self.send(people)
        if path == "events":
            a = int(q["after"])
            e = events()
            sub = e[a : a + int(q["limit"])]
            if sub:
                log("PULL", [i["seq"] for i in sub], self.headers.get("X-Wechat-Room-Grants"))
            return self.send(dict(items=sub, next_after=a + len(sub), has_more=len(e) > a + len(sub)))
        if path == "events/stream":
            time.sleep(0.6)
            return self.send(("event: hint\ndata: %d\n\n" % len(events())).encode(), 200, "text/event-stream")
        if path == "events/ack":
            log("ACK", d)
            save("ack", d)
            return self.send(d)
        k = self.headers.get("Idempotency-Key")
        if path == "actions/by-key":
            return self.send(actions[k] if k in actions else {}, 200 if k in actions else 404)
        if path == "actions":
            log(
                "ACTION",
                d.get("reply_to_event_id"),
                d.get("target"),
                d.get("content", {}).get("type"),
                str(d.get("content", {}).get("text", ""))[:95],
            )
            actions[k] = {"action_id": "a_" + secrets.token_hex(16), "state": "sent", "binding": binding}
            save("actions", actions)
            with open("logs/sends", "a") as f:
                print(json.dumps(d, ensure_ascii=False), file=f)
            return self.send(actions[k], 202)
        if path == "uploads":
            u = "u_" + secrets.token_hex(16)
            uploads[u] = [d, b""]
            return self.send(dict(upload_id=u, offset=0), 201)
        if path.startswith("uploads/"):
            u = path.split("/")[1]
            record = uploads[u]
            if m == "PATCH":
                record[1] += b
            if path.endswith("complete"):
                assert hashlib.sha256(record[1]).hexdigest() == record[0]["sha256"]
                assert record[1] in (data, gif) or record[1].startswith(b"\x89PNG")
                label = "GIF" if record[1] == gif else "UPLOAD" if record[1] == data else "IMAGE"
                log(label + " VERIFIED", len(record[1]), record[0]["sha256"])
                return self.send({**record[0], "quality": "original", "media_id": "m_" + u[2:]})
            return self.send(
                b"",
                204 if m == "PATCH" else 200,
                "application/octet-stream",
                **{"Upload-Offset": len(record[1])},
            )
        log("UNKNOWN", m, path)
        return self.send({}, 404)

    def resource(self, port, d):
        tag, key, tool = next((t, k, name) for t, (p, k, _, name, _) in resources.items() if p == port)
        if self.headers.get("Authorization") != "Bearer " + env[key]:
            return self.send({}, 401)
        method, params = d.get("method"), d.get("params", {})
        if method == "initialize":
            result = dict(protocolVersion=params["protocolVersion"], capabilities={"tools": {}},
                          serverInfo={"name": "fixture", "version": "1.0"})
        elif method == "notifications/initialized":
            return self.send(b"", 202)
        elif method == "tools/list":
            result = {"tools": []}
        elif method == "tools/call":
            assert params["name"] == tool
            if tag == "TG":
                assert self.headers.get("Cache-Control") == "no-store"
                assert self.headers.get("MCP-Protocol-Version")
                payload = {"items": [{"id": "-101", "title": "fixture-TG"}]}
            elif tag == "GIF":
                payload = {"download_url": f"http://{ip}:{port}{gif_path}", "size_bytes": len(gif), "frames": 1}
            else:
                payload = {"items": [{"id": "one", "parent_id": "root", "name": "fixture-" + tag, "is_dir": False}]}
            result = {"structuredContent": payload, "content": []}
            log("MCP CALL", tag, tool)
        else:
            return self.send({}, 404)
        return self.send(dict(jsonrpc="2.0", id=d["id"], result=result))

    def model(self, path, d):
        if "models" in path:
            return self.send(
                {
                    "object": "list",
                    "data": [{"id": "lab-" + i, "object": "model"} for i in ["standard", "economy", "tiny"]],
                }
            )
        msgs = d.get("messages", [])
        tools = [t.get("function", {}).get("name") for t in d.get("tools", [])]
        ls = [str(x.get("content")) for x in msgs if x.get("role") == "user"]
        last = ls[-1] if ls else ""
        marker = re.findall("LAB_[A-Za-z0-9_]+", last)
        marker = marker[-1] if marker else "aux"
        role = msgs[-1].get("role") if msgs else ""
        tags = [re.findall("LAB_[A-Za-z0-9_]+", x) for x in ls]
        log(
            "MODEL",
            path,
            d.get("model"),
            tags,
            role,
            tools[:15],
            d.get("stream"),
            "SOUL_TEST" in str(msgs),
            "QUOTED_TEXT" in last,
            "isolated guest file" in last,
        )
        msg = {"role": "assistant", "content": "OK " + marker}
        if marker.startswith("LAB_CAP_") and "当前会话的真实权限" in str(msgs):
            assert "/opt/" not in str(msgs) and "run_command" not in str(msgs) and "DSML" not in str(msgs)
            assert ("alist_guest" in str(msgs[0])) == (marker == "LAB_CAP_ON")
            log("SCOPE", marker, len(tools))
            msg["content"] = ('< | | DSML | | calls>\\n< | | DSML | | invoke name="run_command">'
                              'ls /opt/data/profiles/group-test/config.yaml</ | | DSML | | invoke>')
        if marker == "LAB_MAIN" and "terminal" in tools:
            log("DEFAULT_UNCHANGED", "/opt/data" in str(msgs))
        reason = "stop"
        if role == "tool":
            log("TOOL", str(msgs[-1].get("content"))[:240])
        public = {
            "LAB_PUBLIC_SEARCH": ("web_search", {"query": "fixture"}, "PUBLIC_RESULT"),
            "LAB_PUBLIC_PAGE": ("web_extract", {"url": "https://lab.web.example.org/info"}, "PAGE_RESULT"),
            "LAB_PUBLIC_DRAW": ("image_generate", {"prompt": "a red square"}, "已暂存"),
            "LAB_PUBLIC_VISION": ("vision_analyze", {"question": "What color?"}, "VISION_RESULT"),
        }
        if marker == "LAB_DISABLED" and "当前会话的真实权限" in str(msgs[0]):
            assert "vision_analyze" not in str(msgs[0]) and "web_search" in str(msgs[0])
            log("VISION DISABLED")
        if marker in public:
            assert all(k in str(msgs[0]) for k, _, _ in public.values())
        if (marker in public or marker.startswith(("LAB_FILE", "LAB_AUDIT", "LAB_MODEL", "LAB_RESOURCE_"))) and "tool_call" in tools:
            name = "wechat_send" if "LAB_MODEL" in marker else "wechat_group_resources"
            wanted = (
                [
                    name,
                    "terminal",
                    "read_file",
                    "execute_code",
                    "cronjob",
                    "wechat_favorites",
                    "delegate_task",
                    "browser_navigate",
                    "memory",
                    "session_search",
                ]
                if "LAB_AUDIT" in marker
                else [name]
            )
            name1 = "tool_describe"
            call = {"names": wanted}
            if role == "tool":
                raw = msgs[-1].get("content", "")
                try:
                    allowed = json.JSONDecoder().raw_decode(raw.strip())[0].get("tools", {})
                except:
                    allowed = {}
                log("DISCOVERY", list(allowed), marker)
                if marker in public and name not in allowed:
                    assert public[marker][2] in raw and "omit_me" not in raw and "/opt/" not in raw
                    assert env["OPENAI_API_KEY"] not in raw
                    log("PUBLIC VERIFIED", marker)
                if marker.startswith("LAB_RESOURCE_") and name not in allowed:
                    tag = marker.removeprefix("LAB_RESOURCE_")
                    assert ("video.gif" if tag == "GIF" else "fixture-" + tag) in raw
                    log("RESOURCE VERIFIED", tag)
                if "LAB_AUDIT" in marker or name not in allowed:
                    name1 = ""
                else:
                    name1 = "tool_call"
                    args = {
                        "server": "alist_guest",
                        "tool": "fs_download_url",
                        "arguments": {"path": "/lab.txt"},
                        "delivery": "auto",
                    }
                    if marker.startswith("LAB_RESOURCE_"):
                        _, _, server, op, fields = resources[marker.removeprefix("LAB_RESOURCE_")]
                        args = {"server": server, "tool": op, "arguments": fields}
                    if marker in public:
                        op, fields, _ = public[marker]
                        args = {"server": "builtin", "tool": op, "arguments": fields}
                    if name == "wechat_send":
                        args = {"action": "room_model", "target": "101@chatroom", "model": "lab-economy"}
                    call = {"calls": [{"name": name, "arguments": args}]}
            if name1 and role in ("user", "tool"):
                msg = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "type": "function",
                            "id": "call_" + secrets.token_hex(6),
                            "function": {"name": name1, "arguments": json.dumps(call)},
                        }
                    ],
                }
                reason = "tool_calls"
        r = dict(
            id="chatcmpl-lab",
            model=d.get("model"),
            created=int(time.time()),
            object="chat.completion",
            choices=[dict(index=0, message=msg, finish_reason=reason)],
            usage=dict(prompt_tokens=100, completion_tokens=10, total_tokens=110),
        )
        if d.get("stream"):
            r["object"] = "chat.completion.chunk"
            if reason == "tool_calls":
                msg["tool_calls"][0]["index"] = 0

            def frame(delta, finish):
                return (
                    "data: "
                    + json.dumps({**r, "choices": [dict(index=0, delta=delta, finish_reason=finish)]})
                    + "\n\n"
                )

            return self.send(
                (frame(msg, None) + frame({}, reason) + "data: [DONE]\n\n").encode(), 200, "text/event-stream"
            )
        return self.send(r)

    do_GET = do_POST = do_PUT = do_PATCH = do_HEAD = handle1


for port in [38445, 18444, 5279, *(r[0] for r in resources.values())]:
    s = ThreadingHTTPServer((ip, port), H)
    if port in (38445, 18876):
        c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        c.load_cert_chain("tmp/server.pem", "tmp/server.key")
        c.load_verify_locations("tmp/ca.pem")
        if port == 38445:
            c.verify_mode = ssl.CERT_REQUIRED
        s.socket = c.wrap_socket(s.socket, server_side=True)
    threading.Thread(target=s.serve_forever, daemon=True).start()
log("ready")
while not P("tmp/stop-peer").exists():
    time.sleep(0.25)
