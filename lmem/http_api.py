"""Local HTTP API for non-Python hosts (e.g. the DeepSeek Harness TypeScript plugin).

Binds 127.0.0.1 by default. Project is chosen per request via the ``X-LMEM-Project``
header or ``?project=``.

Security (on by default, because any web page can send requests to localhost):
- every endpoint except /health needs ``Authorization: Bearer <token>``. The token is
  ``$LMEM_HTTP_TOKEN`` or, if unset, a random one generated into ``$LMEM_HOME/http.token``
  (mode 600) that local clients read. ``lmem serve-http --no-token`` turns this off.
- requests carrying a browser ``Origin`` header are refused, and the ``Host`` header must name
  the bound address (blocks DNS rebinding).
- POST/PUT bodies must be ``application/json`` (no CORS-free "simple" form posts).

    GET  /health                      (no auth)
    GET  /inject                      -> {"text": ...}
    GET  /search?q=...&limit=8        -> {"results": [...]}
    GET  /wiki/<page>                 -> {"page":..., "content":...}
    POST /tools/<name>   {args..., "_session_id"?}   -> tool JSON
    POST /sessions/<id>/events   {"events": [...]}   (append)
    PUT  /sessions/<id>          {"events": [...]}   (replace snapshot)
    POST /sessions/<id>/end                          -> marks pending, may start a dream
    POST /dream          {"dry_run": false}          -> starts a dream in the background
    GET  /status
"""

from __future__ import annotations

import json
import os
import secrets
import threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from .inject import render
from .store import Store, lmem_home, make_http_server
from .tools import TOOL_NAMES, call_tool


class _Stores:
    def __init__(self, home: str | None):
        self.home, self._stores, self._lock = home, {}, threading.Lock()

    def get(self, project: str) -> Store:
        with self._lock:
            if project not in self._stores:
                self._stores[project] = Store(project, home=self.home)
            return self._stores[project]


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def token_path(home: str | None = None) -> Path:
    return lmem_home(home) / "http.token"


def ensure_token(home: str | None = None) -> str:
    """$LMEM_HTTP_TOKEN, else the token stored in $LMEM_HOME/http.token (created on first use)."""
    if os.environ.get("LMEM_HTTP_TOKEN"):
        return os.environ["LMEM_HTTP_TOKEN"]
    p = token_path(home)
    if p.exists() and p.read_text().strip():
        return p.read_text().strip()
    p.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(32)
    fd = os.open(p, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    return tok


def make_server(host: str = "127.0.0.1", port: int = 7377, home: str | None = None,
                default_project: str = "default", *, require_token: bool = True) -> ThreadingHTTPServer:
    stores = _Stores(home)
    token = ensure_token(home) if require_token else ""
    allowed_hosts = LOCAL_HOSTS | {host}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def _send(self, code: int, obj) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            if host in ("0.0.0.0", "::"):
                return True  # explicitly exposed; the token is the guard
            h = (self.headers.get("Host") or "").strip()
            name = h[1:h.index("]")] if h.startswith("[") and "]" in h else h.rsplit(":", 1)[0]
            return name in allowed_hosts

        def _ctx(self, *, public: bool = False, body: bool = False):
            if self.headers.get("Origin") or not self._host_ok():
                self._send(403, {"error": "browser or foreign-host requests are not allowed"})
                return None
            if public:
                return True
            if token and not secrets.compare_digest(self.headers.get("Authorization", ""), f"Bearer {token}"):
                self._send(401, {"error": "unauthorized"})
                return None
            if body and int(self.headers.get("Content-Length") or 0) and \
                    (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                self._send(415, {"error": "Content-Type must be application/json"})
                return None
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            project = self.headers.get("X-LMEM-Project") or q.get("project") or default_project
            parts = [unquote(p) for p in u.path.strip("/").split("/") if p]
            return stores.get(project), parts, q

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode())
            except json.JSONDecodeError:
                return {}

        def do_GET(self):
            if urlparse(self.path).path.strip("/") == "health":
                if self._ctx(public=True):
                    self._send(200, {"ok": True})
                return
            ctx = self._ctx()
            if not ctx:
                return
            store, parts, q = ctx
            if parts == ["inject"]:
                return self._send(200, {"text": render(store, mode=q.get("mode"))})
            if parts == ["search"]:
                return self._send(200, {"results": store.search(q.get("q", ""), limit=int(q.get("limit", 8)))})
            if len(parts) == 2 and parts[0] == "wiki":
                return self._send(200, json.loads(call_tool(store, "wiki_read", {"page": parts[1]})))
            if parts == ["status"]:
                from .cli import status_dict
                return self._send(200, status_dict(store))
            self._send(404, {"error": "not found"})

        def do_PUT(self):
            ctx = self._ctx(body=True)
            if not ctx:
                return
            store, parts, _ = ctx
            if len(parts) == 2 and parts[0] == "sessions":
                n = store.replace_session(parts[1], self._body().get("events", []))
                return self._send(200, {"events": n})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            ctx = self._ctx(body=True)
            if not ctx:
                return
            store, parts, _ = ctx
            body = self._body()
            if len(parts) == 2 and parts[0] == "tools" and parts[1] in TOOL_NAMES:
                sid = str(body.pop("_session_id", ""))
                return self._send(200, json.loads(call_tool(store, parts[1], body, session_id=sid)))
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "events":
                return self._send(200, {"appended": store.append_events(parts[1], body.get("events", []))})
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "end":
                from .dream import maybe_dream_async
                pending = store.mark_session(parts[1])
                return self._send(200, {"pending": pending, "dream_started": maybe_dream_async(store)})
            if parts == ["dream"]:
                from .cli import spawn_dream
                spawn_dream(store, dry_run=bool(body.get("dry_run")))
                return self._send(202, {"started": True})
            self._send(404, {"error": "not found"})

    return make_http_server((host, port), H)
