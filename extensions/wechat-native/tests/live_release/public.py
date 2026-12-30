"""TLS-only provider fixtures in the disposable container's network namespace."""
import base64
import json
import ssl
import struct
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def chunk(kind, value):
    return struct.pack(">I", len(value)) + kind + value + struct.pack(">I", zlib.crc32(kind + value))


png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 6, 0, 0, 0))
       + chunk(b"IDAT", zlib.compress((b"\0" + b"\xff\0\0\xff" * 16) * 16)) + chunk(b"IEND", b""))


class Public(BaseHTTPRequestHandler):
    def send(self, data, mime="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers["Host"] == "lab.openai.example.org" and self.path.startswith("/v1/models"):
            assert self.headers["Authorization"] == "Bearer " + key
            return self.send(b'{"object":"list","data":[]}')
        assert not any(self.headers.get(k) for k in ("Authorization", "Cookie", "Proxy-Authorization"))
        if self.headers["Host"] == "html.duckduckgo.com":
            assert self.path.startswith("/html/?q=")
            return self.send((b'<div><a class="result__a" href="https://lab.web.example.org/info">'
                              b'PUBLIC_RESULT</a></div>') * 5, "text/html")
        assert self.headers["Host"] == "lab.web.example.org"
        return self.send(b"<body>PAGE_RESULT<script>omit_me</script></body>", "text/html")

    def do_POST(self):
        assert self.headers["Host"] == "lab.openai.example.org"
        assert self.headers["Authorization"] == "Bearer " + key
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/images/generations":
            assert body == {"model": "gpt-image-2", "prompt": "a red square", "n": 1}
            return self.send(json.dumps({"data": [{"b64_json": base64.b64encode(png).decode()}]}).encode())
        assert self.path == "/v1/chat/completions"
        assert body["model"] == "gpt-5.4-mini"
        (msg,) = body["messages"]
        image = msg["content"][1]["image_url"]["url"]
        assert image.startswith("data:image/png;base64,") and base64.b64decode(image.split(",")[1]).startswith(b"\x89PNG")
        return self.send(b'{"choices":[{"message":{"content":"VISION_RESULT red"}}]}')


if __name__ == "__main__":
    key = dict(row.split("=", 1) for row in Path("build/lab/data/.env").read_text().splitlines()
               if "=" in row)["OPENAI_API_KEY"]
    with ThreadingHTTPServer(("93.184.216.34", 443), Public) as srv:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain("tmp/feed.pem", "tmp/feed.key")
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        srv.timeout = 1
        while not Path("tmp/stop-peer").exists():
            srv.handle_request()
