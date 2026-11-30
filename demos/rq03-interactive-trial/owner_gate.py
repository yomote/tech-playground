"""Narrow owner-only Tailnet gateway for one isolated RQ-03 fixed case.

Tailscale Serve terminates HTTPS and injects the login header. This loopback
gate checks that identity and injects the local backend capability itself.
"""

from __future__ import annotations

import argparse
import base64
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent
from tailnet_access import TailnetViewPolicy

MOUNT = "/trial-rq03-interactive"
GET_ROUTES = {"/", "/app.js", "/style.css", "/api/state"}
POST_ROUTES = {"/api/request", "/api/human", "/api/agent/mock", "/api/agent/real"}
MAX_BODY = 2048
MAX_REPLY = 8 * 1024 * 1024
MAX_REAL_SECONDS = 330


def local_route(raw: str, method: str, mount: str = MOUNT) -> str | None:
    if not raw or len(raw) > 512 or "\\" in raw or "%" in raw or "#" in raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc or parts.query or parts.fragment:
        return None
    if not parts.path.startswith(mount + "/"):
        return None
    local = parts.path[len(mount):]
    allowed = GET_ROUTES if method == "GET" else POST_ROUTES if method == "POST" else set()
    return local if local in allowed else None


def local_capability(root: Path) -> str | None:
    path = root / "private" / "local-ui-capability.txt"
    try:
        directory = path.parent.lstat()
        details = path.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o077
                or not stat.S_ISREG(details.st_mode) or details.st_mode & 0o077
                or details.st_size < 32 or details.st_size > 129
                or directory.st_uid != details.st_uid):
            return None
        value = path.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", value, re.ASCII):
            return None
        return value
    except (OSError, UnicodeError, ValueError):
        return None


class Handler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, *_args: object) -> None:
        pass  # No identity, capability, request, or model text in access logs.

    def respond(self, status: int, body: bytes, media: str = "application/json; charset=utf-8") -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def handle_request(self) -> None:
        if not self.server.access.allows(self.headers, self.client_address):
            return self.respond(403, b'{"error":"owner_access_denied"}')
        if self.path == self.server.mount and self.command == "GET":
            self.send_response(308)
            self.send_header("Location", self.server.mount + "/")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        target = local_route(self.path, self.command, self.server.mount)
        if target is None:
            return self.respond(404, b'{"error":"not_found"}')
        if (self.headers.get_all("Authorization", []) or self.headers.get_all("Cookie", [])
                or self.headers.get_all("X-RQ03-Operator-Capability", [])):
            return self.respond(400, b'{"error":"browser_credential_not_allowed"}')
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding", []) or len(lengths) > 1:
            return self.respond(400, b'{"error":"invalid_framing"}')
        if self.command == "GET" and lengths and lengths != ["0"]:
            return self.respond(400, b'{"error":"unexpected_body"}')
        payload = None
        if self.command == "POST":
            if self.headers.get_all("Origin", []) != [self.server.access.origin]:
                return self.respond(403, b'{"error":"same_origin_required"}')
            if self.headers.get_all("Content-Type", []) != ["application/json"]:
                return self.respond(415, b'{"error":"json_required"}')
            if len(lengths) != 1 or re.fullmatch(r"[0-9]{1,4}", lengths[0], re.ASCII) is None:
                return self.respond(400, b'{"error":"invalid_length"}')
            size = int(lengths[0])
            if not 2 <= size <= MAX_BODY:
                return self.respond(413, b'{"error":"invalid_length"}')
            payload = self.rfile.read(size)
            if len(payload) != size:
                return self.respond(400, b'{"error":"incomplete_body"}')
        capability = local_capability(self.server.content_root)
        if capability is None:
            return self.respond(503, b'{"error":"backend_capability_unavailable"}')
        authorization = "Basic " + base64.b64encode(("local:" + capability).encode("ascii")).decode("ascii")
        connection = HTTPConnection("127.0.0.1", self.server.backend_port, timeout=MAX_REAL_SECONDS)
        try:
            headers = {"Host": f"127.0.0.1:{self.server.backend_port}", "Authorization": authorization}
            if payload is not None:
                headers["Origin"] = f"http://127.0.0.1:{self.server.backend_port}"
                headers["Content-Type"] = "application/json"
            connection.request(self.command, target, body=payload, headers=headers)
            answer = connection.getresponse()
            body = answer.read(MAX_REPLY + 1)
            media = answer.getheader("Content-Type", "")
            if (len(body) > MAX_REPLY or 300 <= answer.status < 400
                    or media not in {"text/html; charset=utf-8", "text/javascript; charset=utf-8",
                                     "text/css; charset=utf-8", "application/json; charset=utf-8"}):
                return self.respond(502, b'{"error":"invalid_backend_response"}')
            return self.respond(answer.status, body, media)
        except (OSError, TimeoutError):
            return self.respond(503, b'{"error":"backend_unavailable_or_timeout"}')
        finally:
            connection.close()

    do_GET = handle_request
    do_POST = handle_request
    do_HEAD = handle_request
    do_OPTIONS = handle_request
    do_PUT = handle_request
    do_DELETE = handle_request
    do_PATCH = handle_request


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8771)
    parser.add_argument("--backend-port", type=int, default=8770)
    parser.add_argument("--content-root", type=Path, required=True)
    parser.add_argument("--mount", default=MOUNT,
                        help="exact Tailnet Serve path for this isolated instance")
    arguments = parser.parse_args()
    if re.fullmatch(r"/trial-rq03-[a-z0-9-]{1,64}", arguments.mount, re.ASCII) is None:
        parser.error("mount must be one /trial-rq03-... path without a trailing slash")
    server = ThreadingHTTPServer(("127.0.0.1", arguments.port), Handler)
    server.daemon_threads = True
    server.access = TailnetViewPolicy()
    server.backend_port = arguments.backend_port
    server.content_root = arguments.content_root.resolve()
    server.mount = arguments.mount
    print(f"RQ-03 owner gate 127.0.0.1:{arguments.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
