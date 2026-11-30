"""Storage for the five memory layers.

Layout under ``$LMEM_HOME/<project>/`` (default ``~/.lmem``)::

    transcripts/<session>.jsonl   layer 0: normalized event log (ground truth)
    notes/<id>.md                 layer 1: notes = predictions, with evidence
    wiki/*.md + wiki/index.md     layer 2: structured representation
    MEMORY.md                     layer 3: injected context (written by dreaming only)
    dreams/<ts>.json              dreaming reports
    index.db                      SQLite FTS index over all layers
    state.json                    pending sessions, metrics, flags
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

MAX_EVENT_CHARS = 4000
VOLATILITIES = ("high", "medium", "low")
STATUSES = ("unverified", "verified", "stale", "wrong", "superseded")


def make_http_server(address: tuple, handler):
    """ThreadingHTTPServer without the reverse-DNS lookup HTTPServer.server_bind does
    (socket.getfqdn), which can hang for a long time on macOS and on hosts with broken DNS.
    The name it looks up is never used here."""
    import socketserver
    from http.server import ThreadingHTTPServer

    class _Server(ThreadingHTTPServer):
        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]

    return _Server(address, handler)


def lmem_home(home: str | os.PathLike | None = None) -> Path:
    return Path(home or os.environ.get("LMEM_HOME") or "~/.lmem").expanduser()


def project_id_for(path: str | os.PathLike | None = None) -> str:
    """Stable project id: env override, else <dirname>-<hash of abs path>."""
    if os.environ.get("LMEM_PROJECT"):
        return slug(os.environ["LMEM_PROJECT"])
    p = Path(path or os.getcwd()).resolve()
    h = hashlib.sha1(str(p).encode()).hexdigest()[:8]
    return f"{slug(p.name) or 'root'}-{h}"


def slug(text: str) -> str:
    s = re.sub(r"[^\w\-]+", "-", text.strip().lower(), flags=re.UNICODE).strip("-")
    return s[:80]


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


# ---------------------------------------------------------------- notes ----


@dataclass
class Note:
    id: str
    claim: str
    evidence: str = ""            # "<session_id>#<turn>" pointing into transcripts
    confidence: float = 0.6
    volatility: str = "medium"    # high | medium | low -> how often dreaming re-checks it
    status: str = "unverified"    # unverified | verified | stale | wrong | superseded
    created: str = field(default_factory=now_iso)
    last_verified: str = ""
    verify_note: str = ""
    session_id: str = ""
    tags: list[str] = field(default_factory=list)
    wiki_page: str = ""           # set once integrated into the wiki
    supersedes: str = ""
    uncertain_count: int = 0      # consecutive "uncertain" verdicts; the note expires after a few
    created_t: float = field(default_factory=time.time)  # exact creation time (orders it against dreams)

    def to_markdown(self) -> str:
        meta = asdict(self)
        claim = meta.pop("claim")
        lines = ["---"] + [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in meta.items()]
        return "\n".join(lines + ["---", claim, ""])

    @classmethod
    def from_markdown(cls, text: str) -> "Note":
        m = re.match(r"---\n(.*?)\n---\n?(.*)", text, re.S)
        if not m:
            raise ValueError("note without front matter")
        meta: dict[str, Any] = {}
        for line in m.group(1).splitlines():
            if ": " in line:
                k, v = line.split(": ", 1)
                try:
                    meta[k.strip()] = json.loads(v)
                except json.JSONDecodeError:
                    meta[k.strip()] = v
        known = {f for f in cls.__dataclass_fields__}
        meta = {k: v for k, v in meta.items() if k in known}
        return cls(claim=m.group(2).strip(), **meta)


def new_note_id() -> str:
    return time.strftime("n-%Y%m%d-%H%M%S-") + secrets.token_hex(2)


# ---------------------------------------------------------------- store ----


class Store:
    """One project's memory. Safe to share across threads within a process."""

    def __init__(self, project: str | None = None, home: str | os.PathLike | None = None,
                 root: str | os.PathLike | None = None):
        self.project = slug(project) if project else project_id_for()
        self.root = Path(root) if root else lmem_home(home) / self.project
        for d in ("transcripts", "notes", "wiki", "dreams"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db_path = self.root / "index.db"
        self._db_ready = False  # created on first use: hooks that only register or inject never touch SQLite

    # paths
    @property
    def transcripts_dir(self) -> Path: return self.root / "transcripts"
    @property
    def notes_dir(self) -> Path: return self.root / "notes"
    @property
    def wiki_dir(self) -> Path: return self.root / "wiki"
    @property
    def memory_file(self) -> Path: return self.root / "MEMORY.md"

    # ------------------------------------------------------------ db -------
    @contextmanager
    def _db(self):
        """One write transaction. BEGIN IMMEDIATE takes the write lock up front, so concurrent
        processes wait on the busy timeout instead of failing with "database is locked" when a
        read would have to be upgraded to a write mid-transaction."""
        with self._lock:
            if not self._db_ready:
                self._init_db()
                self._db_ready = True
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
            finally:
                conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=30)
        conn.isolation_level = None  # we manage transactions explicitly
        return conn

    def _init_db(self) -> None:
        """Create the index. Several processes may do this at once on a fresh store (two sessions
        starting together); SQLite can then report "locked" without waiting (journal-mode switch,
        schema changes), so retry with backoff."""
        delay, deadline = 0.05, time.monotonic() + 30
        while True:
            try:
                conn = self._connect()
                try:
                    if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                        conn.execute("PRAGMA journal_mode=WAL")
                    for table, cols in (("events_fts", "content, session_id UNINDEXED, turn UNINDEXED, role UNINDEXED"),
                                        ("docs_fts", "content, layer UNINDEXED, ref UNINDEXED")):
                        try:
                            conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} "
                                         f"USING fts5({cols}, tokenize='trigram')")
                        except sqlite3.OperationalError as exc:
                            if "tokenizer" not in str(exc).lower():
                                raise  # e.g. locked: must not silently fall back to a worse index
                            conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} USING fts5({cols})")
                    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
                finally:
                    conn.close()
                return
            except sqlite3.OperationalError as exc:
                busy = "locked" in str(exc).lower() or "busy" in str(exc).lower()
                if not busy or time.monotonic() > deadline:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 1.0)

    # ------------------------------------------------------ transcripts ----
    def replace_session(self, session_id: str, events: list[dict]) -> int:
        """Write a full snapshot of a session (idempotent; for frameworks that hand over
        the whole message list each time)."""
        sid = slug(session_id) or "session"
        events = [self._clean_event(sid, i, e) for i, e in enumerate(events)]
        path = self.transcripts_dir / f"{sid}.jsonl"
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events), encoding="utf-8")
        os.replace(tmp, path)
        with self._db() as c:
            c.execute("DELETE FROM events_fts WHERE session_id = ?", (sid,))
            c.executemany("INSERT INTO events_fts(content, session_id, turn, role) VALUES (?,?,?,?)",
                          [(self._event_text(e), sid, e["turn"], e["role"]) for e in events])
        return len(events)

    def sync_snapshot(self, session_id: str, events: list[dict]) -> int:
        """Store a full message-list snapshot without losing history.

        If the snapshot extends what is archived, replace it. If the host rewrote history
        (compaction/summarization shrank or changed earlier turns), keep the archive and append
        only events not already present, since the transcript is the ground truth for dreaming."""
        existing = self.read_session(session_id)
        key = lambda e: (e.get("role"), str(e.get("content") or "")[:2000])  # noqa: E731
        if len(events) >= len(existing) and all(key(a) == key(b) for a, b in zip(existing, events)):
            # Common case (hooks fire every turn): the snapshot only grew. Append the tail instead of
            # rewriting and reindexing the whole session, which made long sessions quadratic.
            return self.append_events(session_id, events[len(existing):])
        # History was rewritten: append what is new, counting duplicates so that a message repeated
        # on purpose ("yes", "continue") is not dropped just because it appeared before.
        remaining = Counter(key(e) for e in existing)
        new = []
        for e in events:
            if remaining[key(e)] > 0:
                remaining[key(e)] -= 1
            else:
                new.append(e)
        return self.append_events(session_id, new)

    def append_events(self, session_id: str, events: list[dict]) -> int:
        """Append incremental events (for frameworks that stream events)."""
        sid = slug(session_id) or "session"
        if not events:
            return 0
        start = len(self.read_session(sid))
        events = [self._clean_event(sid, start + i, e) for i, e in enumerate(events)]
        with (self.transcripts_dir / f"{sid}.jsonl").open("a", encoding="utf-8") as f:
            for e in events:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        with self._db() as c:
            c.executemany("INSERT INTO events_fts(content, session_id, turn, role) VALUES (?,?,?,?)",
                          [(self._event_text(e), sid, e["turn"], e["role"]) for e in events])
        return len(events)

    def read_session(self, session_id: str) -> list[dict]:
        path = self.transcripts_dir / f"{slug(session_id)}.jsonl"
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def list_sessions(self) -> list[str]:
        files = sorted(self.transcripts_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
        return [p.stem for p in files]

    def event_window(self, ref: str, radius: int = 3) -> list[dict]:
        """Events around an evidence ref like ``sess-1#12``."""
        sid, _, turn = ref.partition("#")
        events = self.read_session(sid)
        if not events:
            return []
        try:
            t = int(turn)
        except ValueError:
            return []  # turn unknown: callers fall back to searching
        return [e for e in events if abs(e["turn"] - t) <= radius]

    @staticmethod
    def _clean_event(sid: str, turn: int, e: dict) -> dict:
        content = str(e.get("content") or "")
        if len(content) > MAX_EVENT_CHARS:
            content = content[:MAX_EVENT_CHARS] + " …[truncated]"
        out = {"session_id": sid, "turn": turn, "role": e.get("role", "user"), "content": content,
               "ts": e.get("ts") or now_iso()}
        if e.get("tool_name"):
            out["tool_name"] = e["tool_name"]
        if e.get("is_error"):
            out["is_error"] = True
        return out

    @staticmethod
    def _event_text(e: dict) -> str:
        return f"{e.get('tool_name', '')} {e['content']}".strip()

    # ------------------------------------------------------------ notes ----
    def add_note(self, claim: str, *, evidence: str = "", confidence: float = 0.6,
                 volatility: str = "medium", session_id: str = "", tags: Iterable[str] = (),
                 status: str = "unverified", supersedes: str = "") -> Note:
        if volatility not in VOLATILITIES:
            volatility = "medium"
        note = Note(id=new_note_id(), claim=claim.strip(), evidence=evidence, confidence=float(confidence),
                    volatility=volatility, session_id=session_id, tags=list(tags), status=status,
                    supersedes=supersedes)
        self.save_note(note)
        return note

    def save_note(self, note: Note, notes_dir: Path | None = None) -> None:
        d = notes_dir or self.notes_dir
        (d / f"{note.id}.md").write_text(note.to_markdown(), encoding="utf-8")

    def load_notes(self, notes_dir: Path | None = None) -> list[Note]:
        out = []
        for p in sorted((notes_dir or self.notes_dir).glob("*.md")):
            try:
                out.append(Note.from_markdown(p.read_text(encoding="utf-8")))
            except Exception:
                continue
        return out

    def get_note(self, note_id: str) -> Note | None:
        p = self.notes_dir / f"{note_id}.md"
        return Note.from_markdown(p.read_text(encoding="utf-8")) if p.exists() else None

    # ------------------------------------------------------------- wiki ----
    def wiki_pages(self, wiki_dir: Path | None = None) -> dict[str, str]:
        d = wiki_dir or self.wiki_dir
        return {p.stem: p.read_text(encoding="utf-8") for p in sorted(d.glob("*.md"))}

    def read_wiki(self, page: str) -> str | None:
        p = self.wiki_dir / f"{slug(page.removesuffix('.md'))}.md"
        return p.read_text(encoding="utf-8") if p.exists() else None

    # ----------------------------------------------------------- search ----
    def _reindex_docs(self) -> None:
        """Rebuild the notes/wiki index when files changed (cheap: corpora are small)."""
        stamp = max([p.stat().st_mtime for p in self.notes_dir.glob("*.md")] +
                    [p.stat().st_mtime for p in self.wiki_dir.glob("*.md")] + [0.0])
        count = len(list(self.notes_dir.glob("*.md"))) + len(list(self.wiki_dir.glob("*.md")))
        key = f"{stamp}:{count}"
        with self._db() as c:
            row = c.execute("SELECT v FROM meta WHERE k='docs_stamp'").fetchone()
            if row and row[0] == key:
                return
            c.execute("DELETE FROM docs_fts")
            for n in self.load_notes():
                if n.status in ("unverified", "verified"):
                    c.execute("INSERT INTO docs_fts(content, layer, ref) VALUES (?,?,?)",
                              (n.claim, f"note:{n.status}", n.id))
            for name, text in self.wiki_pages().items():
                c.execute("INSERT INTO docs_fts(content, layer, ref) VALUES (?,?,?)", (text, "wiki", name))
            c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('docs_stamp', ?)", (key,))

    @staticmethod
    def _fts_query(query: str) -> str | None:
        terms = [t for t in re.split(r"[\s,;:，。；：、!?！？()（）\[\]\"']+", query) if len(t) >= 3]
        if not terms:
            return None
        return " OR ".join('"' + t.replace('"', '""') + '"' for t in terms[:12])

    @staticmethod
    def _like_terms(query: str) -> list[str]:
        return [t for t in re.split(r"[\s,;:，。；：、!?！？]+", query) if t][:6]

    def search(self, query: str, *, limit: int = 8, layers: Iterable[str] = ("wiki", "notes", "transcripts")) -> list[dict]:
        """Search all layers; results ranked wiki > verified notes > unverified notes > transcripts."""
        layers = set(layers)
        self._reindex_docs()
        q = self._fts_query(query)
        results: list[dict] = []
        with self._db() as c:
            if layers & {"wiki", "notes"}:
                rows = []
                if q:
                    rows = c.execute("SELECT layer, ref, snippet(docs_fts, 0, '[', ']', '…', 24), bm25(docs_fts) "
                                     "FROM docs_fts WHERE docs_fts MATCH ? ORDER BY bm25(docs_fts) LIMIT ?",
                                     (q, limit * 2)).fetchall()
                if not rows:
                    rows = self._like(c, "docs_fts", "layer, ref, substr(content, 1, 240), 0", query, limit * 2)
                for layer, ref, snip, score in rows:
                    kind = "wiki" if layer == "wiki" else "notes"
                    if kind in layers:
                        results.append({"layer": layer, "ref": ref, "snippet": snip, "score": score})
            if "transcripts" in layers:
                rows = []
                if q:
                    rows = c.execute("SELECT session_id, turn, role, snippet(events_fts, 0, '[', ']', '…', 24), "
                                     "bm25(events_fts) FROM events_fts WHERE events_fts MATCH ? "
                                     "ORDER BY bm25(events_fts) LIMIT ?", (q, limit)).fetchall()
                if not rows:
                    rows = self._like(c, "events_fts", "session_id, turn, role, substr(content, 1, 240), 0", query, limit)
                for sid, turn, role, snip, score in rows:
                    results.append({"layer": "transcript", "ref": f"{sid}#{turn}", "role": role,
                                    "snippet": snip, "score": score})
        prio = {"wiki": 0, "note:verified": 1, "note:unverified": 2, "transcript": 3}
        results.sort(key=lambda r: (prio.get(r["layer"], 9), r["score"]))
        return results[:limit]

    def _like(self, c, table: str, cols: str, query: str, limit: int) -> list:
        terms = self._like_terms(query)
        if not terms:
            return []
        where = " OR ".join("content LIKE ?" for _ in terms)
        return c.execute(f"SELECT {cols} FROM {table} WHERE {where} LIMIT ?",
                         [f"%{t}%" for t in terms] + [limit]).fetchall()

    def search_events(self, query: str, limit: int = 5) -> list[dict]:
        return [r for r in self.search(query, limit=limit, layers=("transcripts",))]

    # ------------------------------------------------------------ state ----
    def state(self) -> dict:
        p = self.root / "state.json"
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        return {"pending_sessions": [], "last_dream": "", "flags": {}, "metrics": {}}

    def save_state(self, state: dict) -> None:
        with self._lock:
            p = self.root / "state.json"
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)

    def update_state(self, fn) -> dict:
        with self._lock:
            s = self.state()
            fn(s)
            self.save_state(s)
            return s

    def mark_session(self, session_id: str) -> int:
        """Record a session as not yet dreamed over; returns number pending."""
        sid = slug(session_id)
        s = self.update_state(lambda st: st["pending_sessions"].append(sid)
                              if sid not in st["pending_sessions"] else None)
        return len(s["pending_sessions"])

    def config(self) -> dict:
        """Merged config: ~/.lmem/config.json < <project>/config.json."""
        cfg: dict = {}
        for p in (self.root.parent / "config.json", self.root / "config.json"):
            if p.exists():
                try:
                    cfg.update(json.loads(p.read_text(encoding="utf-8")))
                except json.JSONDecodeError:
                    pass
        return cfg
