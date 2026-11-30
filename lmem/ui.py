"""`lmem ui`: a local web page for looking back at what memory holds and how it got there.

    lmem ui [run|start|stop|status|url] [--port 7378] [--listen 127.0.0.1] [--no-open]

Security model (transcripts can hold secrets from tool output):
- binds 127.0.0.1 by default. --listen 0.0.0.0 exists for containers whose port is published
  to the host's 127.0.0.1 only; either way, requests whose Host is not a local name are refused
  (DNS rebinding), so the page is reachable from the machine itself or through an SSH tunnel;
- a random token (kept in $LMEM_HOME/ui.token, mode 600, or $LMEM_UI_TOKEN) is part of the login
  link; opening it sets an HttpOnly, SameSite=Strict cookie, and every /api request needs it;
- state-changing requests must be POSTs with a JSON body and, when the browser sends an
  Origin, it must be this server's own origin (CSRF).
Actions change notes only (see actions.py); MEMORY.md is still written by dreaming alone.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import actions
from .inject import budget, bootstrap_memory
from .store import Note, Store, lmem_home, make_http_server

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
EVIDENCE_RE = re.compile(r"^(?P<sid>[^#]+)#(?P<turn>\d+)$")
SUPERSEDED_BY_RE = re.compile(r"superseded by (n-[\w-]+)")
LINK_RE = re.compile(r"\[\[([^\]|#]+)(?:\|[^\]]+)?\]\]")


# ------------------------------------------------------------------ data ----

def ui_token(home: Path, rotate: bool = False) -> str:
    """The login token: $LMEM_UI_TOKEN, else $LMEM_HOME/ui.token (created, or replaced on rotate)."""
    if os.environ.get("LMEM_UI_TOKEN"):
        return os.environ["LMEM_UI_TOKEN"]
    p = home / "ui.token"
    if not rotate and p.exists() and p.read_text().strip():
        return p.read_text().strip()
    home.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(24)
    fd = os.open(p, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    return tok


def login_url(token: str, port: int) -> str:
    return f"http://127.0.0.1:{port}/?t={token}"


def project_label(pid: str) -> dict:
    """DeerFlow buckets are named <base>[--<agent>][--u-<user>] (see adapters/deerflow)."""
    parts = pid.split("--")
    out = {"base": parts[0], "agent": "", "user": ""}
    for p in parts[1:]:
        if p.startswith("u-"):
            out["user"] = p[2:]
        else:
            out["agent"] = p
    return out


def llm_status(store: Store) -> dict:
    from .llm import LLMError, from_config
    try:
        llm = from_config(store.config())
        return {"ready": True, "backend": type(llm).__name__}
    except LLMError as exc:
        return {"ready": False, "error": str(exc)}


def list_projects(home: Path) -> list[dict]:
    out = []
    if home.exists():
        for d in sorted(home.iterdir()):
            if d.is_dir() and (d / "notes").is_dir():
                st = {}
                try:
                    st = json.loads((d / "state.json").read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    pass
                mtime = max((p.stat().st_mtime for p in d.glob("*/*") if p.is_file()), default=d.stat().st_mtime)
                out.append({"id": d.name, "label": project_label(d.name), "notes": len(list((d / "notes").glob("*.md"))),
                            "last_dream": st.get("last_dream", ""), "mtime": mtime})
    out.sort(key=lambda p: -p["mtime"])
    return out


def _brief(n: Note) -> dict:
    return {"id": n.id, "claim": n.claim, "status": n.status, "created": n.created,
            "volatility": n.volatility, "confidence": n.confidence, "evidence": n.evidence}


def _reports(store: Store) -> list[dict]:
    out = []
    for i, p in enumerate(sorted((store.root / "dreams").glob("*.json")), 1):
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        r["no"], r["file"] = i, p.stem
        out.append(r)
    return out


def _superseded_by(n: Note, notes: dict[str, Note]) -> str:
    m = SUPERSEDED_BY_RE.search(n.verify_note or "")
    if m and m.group(1) in notes:
        return m.group(1)
    for other in notes.values():
        if other.supersedes == n.id:
            return other.id
    return ""


def overview(store: Store) -> dict:
    from .cli import status_dict
    from .dream import is_dreaming
    st = status_dict(store)
    notes = store.load_notes()
    reports = _reports(store)
    by_id = {n.id: n for n in notes}
    recent = [{"when": r.get("finished") or r.get("started", ""), "kind": "dream", "ref": r["no"],
               "counts": _counts(r), "pages": len(r.get("pages_created", [])) + len(r.get("pages_updated", []))}
              for r in reports[-6:]]
    recent += [{"when": a.get("ts", ""), "kind": "action", "action": a.get("action", ""),
                "ref": a.get("new_id") or a.get("id"),
                "claim": by_id[a["id"]].claim if a.get("id") in by_id else ""} for a in actions.read_log(store)[-6:]]
    recent += [{"when": n.created, "kind": "note", "ref": n.id, "claim": n.claim}
               for n in sorted(notes, key=lambda n: n.created)[-6:]]
    recent.sort(key=lambda e: e["when"], reverse=True)
    cfg = store.config()
    return {**st, "dreaming": is_dreaming(store), "dream_every": int(cfg.get("dream_every", 6)), "llm": llm_status(store),
            "auto_dream": bool(cfg.get("auto_dream", True)),
            "user_invalidated": len(store.state().get("user_invalidated", [])),
            "wiki_pages": len([p for p in store.wiki_pages() if p != "index"]), "recent": recent[:10]}


def _counts(r: dict) -> dict:
    return {k: r.get(k, 0) for k in ("new_notes", "verified", "wrong", "stale", "uncertain", "expired")}


def memory(store: Store) -> dict:
    max_lines, max_chars = budget(store)
    if store.memory_file.exists():
        text, source = store.memory_file.read_text(encoding="utf-8"), "dream"
    else:
        text, source = bootstrap_memory(store), "bootstrap"
    return {"text": text, "source": source, "lines": len(text.strip().splitlines()), "chars": len(text.strip()),
            "max_lines": max_lines, "max_chars": max_chars,
            "pending_removals": len(store.state().get("user_invalidated", []))}


def notes_list(store: Store) -> list[dict]:
    return [_brief(n) for n in sorted(store.load_notes(), key=lambda n: n.created, reverse=True)]


def note_detail(store: Store, note_id: str) -> dict | None:
    notes = {n.id: n for n in store.load_notes()}
    n = notes.get(note_id)
    if not n:
        return None
    origin = ("user" if (n.verify_note or "").startswith("written by user") else
              "correction" if n.supersedes else
              "dream" if "derived from transcript by dreaming" in (n.verify_note or "") else "agent")
    trail = [{"when": n.created, "kind": "created", "origin": origin, "evidence": n.evidence}]
    for r in _reports(store):
        for c in r.get("changes", []):
            if c.get("id") == n.id and c.get("verdict") != "added":
                trail.append({"when": r.get("finished") or r.get("started", ""), "kind": "dream", "dream": r["no"],
                              "verdict": c.get("verdict"), "text": c.get("reason", ""),
                              "replaced_by": c.get("replaced_by", "")})
        if n.id in r.get("user_invalidated", []):
            trail.append({"when": r.get("finished", ""), "kind": "dream", "dream": r["no"], "verdict": "removed",
                          "text": "removed from wiki and injected memory"})
    for a in actions.read_log(store):
        if a.get("id") == n.id or a.get("new_id") == n.id:
            trail.append({"when": a.get("ts", ""), "kind": "user", "action": a.get("action"),
                          "text": a.get("reason", ""), "replaced_by": a.get("new_id", "") if a.get("id") == n.id else ""})
    trail.sort(key=lambda e: e["when"])
    by = _superseded_by(n, notes) if n.status in ("wrong", "stale", "superseded") else ""
    out = {**_brief(n), "verify_note": n.verify_note, "last_verified": n.last_verified,
           "uncertain_count": n.uncertain_count, "wiki_page": n.wiki_page if n.wiki_page != "_seen" else "",
           "tags": n.tags, "superseded_by": by and _brief(notes[by]),
           "supersedes": n.supersedes and n.supersedes in notes and _brief(notes[n.supersedes]),
           "pending_removal": n.id in store.state().get("user_invalidated", []), "trail": trail}
    m = EVIDENCE_RE.match(n.evidence or "")
    if m:
        out["evidence_session"], out["evidence_turn"] = m.group("sid"), int(m.group("turn"))
    return out


def dreams(store: Store) -> list[dict]:
    notes = {n.id: n for n in store.load_notes()}
    out = []
    for r in reversed(_reports(store)):
        changes = []
        replacements = {c.get("replaced_by") for c in r.get("changes", []) if c.get("replaced_by")}
        for c in r.get("changes", []):
            if c.get("verdict") in ("verified", "uncertain"):
                continue  # shown as counts; the list is for what changed
            if c.get("verdict") == "added" and c.get("id") in replacements:
                continue  # already shown as the replacement of the note it corrects
            n, rb = notes.get(c.get("id", "")), notes.get(c.get("replaced_by", ""))
            changes.append({**c, "claim": n.claim if n else "", "replaced_claim": rb.claim if rb else ""})
        diff = []
        if r.get("memory_after") or r.get("memory_before"):
            for line in difflib.ndiff(r.get("memory_before", "").splitlines(), r.get("memory_after", "").splitlines()):
                if line[:1] in "+- ":
                    diff.append([line[:1], line[2:]])
        out.append({"no": r["no"], "file": r["file"], "started": r.get("started", ""), "finished": r.get("finished", ""),
                    "counts": _counts(r),
                    "changes": changes, "corrected": r.get("corrected", []) if not r.get("changes") else [],
                    "user_invalidated": [{"id": i, "claim": notes[i].claim if i in notes else ""}
                                         for i in r.get("user_invalidated", [])],
                    "pages_created": r.get("pages_created", []), "pages_updated": r.get("pages_updated", []),
                    "pages_deleted": r.get("pages_deleted", []), "sessions": r.get("sessions_processed", []),
                    "warnings": r.get("warnings", []), "memory_diff": diff})
    return out


def wiki_index(store: Store) -> list[dict]:
    from .dream import _summary, _title
    return [{"slug": k, "title": _title(v) or k, "summary": _summary(v)}
            for k, v in store.wiki_pages().items() if k != "index"]


def wiki_page(store: Store, slug: str) -> dict | None:
    pages = store.wiki_pages()
    if slug not in pages:
        return None
    backlinks = [k for k, v in pages.items() if k not in (slug, "index") and slug in LINK_RE.findall(v)]
    mem = store.memory_file.read_text(encoding="utf-8") if store.memory_file.exists() else ""
    sources = [_brief(n) for n in store.load_notes() if n.wiki_page == slug]
    return {"slug": slug, "content": pages[slug], "backlinks": backlinks, "in_memory": slug in LINK_RE.findall(mem),
            "sources": sources}


def sessions(store: Store) -> list[dict]:
    out = []
    for sid in reversed(store.list_sessions()):
        ev = store.read_session(sid)
        first = next((e["content"] for e in ev if e.get("role") == "user"), "")
        out.append({"id": sid, "title": first.strip().splitlines()[0][:80] if first.strip() else sid,
                    "when": ev[0].get("ts", "") if ev else "", "turns": len(ev)})
    return out


def session_detail(store: Store, sid: str) -> dict | None:
    if sid not in store.list_sessions():
        return None
    cites: dict[int, list] = {}
    for n in store.load_notes():
        m = EVIDENCE_RE.match(n.evidence or "")
        if m and m.group("sid") == sid:
            cites.setdefault(int(m.group("turn")), []).append(_brief(n))
    return {"id": sid, "events": store.read_session(sid), "cites": cites}


# ---------------------------------------------------------------- server ----

def make_server(listen: str = "127.0.0.1", port: int = 7378, home: str | None = None,
                default_project: str | None = None, token: str | None = None) -> tuple[ThreadingHTTPServer, str]:
    """Returns (server, login URL). `listen` other than 127.0.0.1 is meant for containers only."""
    home_path = lmem_home(home)
    token = token or ui_token(home_path)
    stores: dict[str, Store] = {}
    lock = threading.Lock()
    page = resources.files("lmem").joinpath("ui/index.html").read_text(encoding="utf-8")

    def store_for(pid: str) -> Store | None:
        root = home_path / pid
        if "/" in pid or pid.startswith(".") or not (root / "notes").is_dir():
            return None  # never create a project from a URL
        with lock:
            if pid not in stores:
                stores[pid] = Store(pid, root=root)
            return stores[pid]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _host_ok(self) -> bool:
            h = (self.headers.get("Host") or "").strip()
            name = h[1:h.index("]")] if h.startswith("[") and "]" in h else h.rsplit(":", 1)[0]
            return name in LOCAL_HOSTS

        def _authed(self) -> bool:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "lmem_ui" and secrets.compare_digest(v, token):
                    return True
            return False

        def do_GET(self):
            if not self._host_ok():
                return self._json(403, {"error": "foreign host"})
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/health":
                return self._json(200, {"ok": True})
            if u.path == "/":
                if q.get("t") and secrets.compare_digest(q["t"], token):
                    return self._send(303, b"", "text/plain", {
                        "Location": "/",
                        "Set-Cookie": f"lmem_ui={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=2592000"})
                if not self._authed():
                    return self._send(401, "Not logged in: open the link from `lmem ui url`.".encode(),
                                      "text/plain; charset=utf-8")
                return self._send(200, page.encode(), "text/html; charset=utf-8", {
                    "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                               "script-src 'self' 'unsafe-inline'; img-src 'self' data:"})
            if not u.path.startswith("/api/"):
                return self._json(404, {"error": "not found"})
            if not self._authed():
                return self._json(401, {"error": "unauthorized"})
            parts = [unquote(p) for p in u.path.split("/")[2:] if p]
            if parts == ["projects"]:
                return self._json(200, {"projects": list_projects(home_path), "default": default_project})
            if len(parts) < 3 or parts[0] != "p":
                return self._json(404, {"error": "not found"})
            store = store_for(parts[1])
            if not store:
                return self._json(404, {"error": "no such project"})
            rest = parts[2:]
            obj = None
            if rest == ["overview"]:
                obj = overview(store)
            elif rest == ["memory"]:
                obj = memory(store)
            elif rest == ["notes"]:
                obj = {"notes": notes_list(store)}
            elif len(rest) == 2 and rest[0] == "notes":
                obj = note_detail(store, rest[1])
            elif rest == ["dreams"]:
                obj = {"dreams": dreams(store)}
            elif rest == ["wiki"]:
                obj = {"pages": wiki_index(store)}
            elif len(rest) == 2 and rest[0] == "wiki":
                obj = wiki_page(store, rest[1])
            elif rest == ["sessions"]:
                obj = {"sessions": sessions(store)}
            elif len(rest) == 2 and rest[0] == "sessions":
                obj = session_detail(store, rest[1])
            elif rest == ["search"]:
                obj = {"results": store.search(q.get("q", ""), limit=20)}
            if obj is None:
                return self._json(404, {"error": "not found"})
            return self._json(200, obj)

        def do_POST(self):
            if not self._host_ok():
                return self._json(403, {"error": "foreign host"})
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).hostname not in LOCAL_HOSTS:
                return self._json(403, {"error": "cross-origin request"})
            if not self._authed():
                return self._json(401, {"error": "unauthorized"})
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                return self._json(415, {"error": "Content-Type must be application/json"})
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n).decode() or "{}") if n else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                return self._json(400, {"error": "invalid JSON"})
            parts = [unquote(p) for p in urlparse(self.path).path.split("/")[2:] if p]
            if len(parts) < 3 or parts[0] != "p":
                return self._json(404, {"error": "not found"})
            store = store_for(parts[1])
            if not store:
                return self._json(404, {"error": "no such project"})
            rest = parts[2:]
            if rest == ["dream"]:
                from .cli import spawn_dream
                from .dream import is_dreaming
                if is_dreaming(store):
                    return self._json(409, {"error": "a dream is already running"})
                llm = llm_status(store)
                if not llm["ready"]:
                    return self._json(400, {"error": llm["error"]})
                spawn_dream(store)
                return self._json(202, {"started": True})
            if len(rest) == 3 and rest[0] == "notes" and rest[2] in actions.ACTIONS:
                reason = str(body.get("reason", ""))[:500]
                try:
                    if rest[2] == "correct":
                        n = actions.correct(store, rest[1], str(body.get("claim", ""))[:1000], reason)
                    else:
                        n = actions.ACTIONS[rest[2]](store, rest[1], reason)
                except actions.ActionError as exc:
                    return self._json(400, {"error": str(exc)})
                return self._json(200, {"ok": True, "id": n.id, "status": n.status})
            return self._json(404, {"error": "not found"})

    srv = make_http_server((listen, port), H)
    return srv, login_url(token, srv.server_address[1])
