"""Command line: `lmem <command>` (or `python -m lmem`)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from .store import Store, project_id_for


def _store(args, cwd: str | None = None) -> Store:
    if getattr(args, "root", None):
        return Store(args.project or Path(args.root).name, root=args.root)
    # Inside Claude Code, CLAUDE_PROJECT_DIR is the project root for hooks and the MCP server alike,
    # so the project id stays stable even after the session cd's into a subdirectory.
    cwd = os.environ.get("CLAUDE_PROJECT_DIR") or cwd
    return Store(args.project or project_id_for(cwd), home=getattr(args, "home", None))


def status_dict(store: Store) -> dict:
    notes = store.load_notes()
    by_status: dict[str, int] = {}
    for n in notes:
        by_status[n.status] = by_status.get(n.status, 0) + 1
    st = store.state()
    return {"project": store.project, "root": str(store.root), "sessions": len(store.list_sessions()),
            "notes": by_status, "wiki_pages": len([p for p in store.wiki_pages() if p != "index"]),
            "memory_md": store.memory_file.exists(), "pending_sessions": len(st.get("pending_sessions", [])),
            "last_dream": st.get("last_dream", ""), "flags": st.get("flags", {}), "metrics": st.get("metrics", {})}


def spawn_dream(store: Store, dry_run: bool = False) -> None:
    cmd = [sys.executable, "-m", "lmem", "dream", "--root", str(store.root), "--project", store.project]
    if dry_run:
        cmd.append("--dry-run")
    log = (store.root / "dreams" / "last-run.log").open("a")
    subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
                     env={**os.environ, "LMEM_DISABLE_HOOKS": "1"})


# ------------------------------------------------------- Claude Code hooks ----

def run_hook(event: str, args) -> int:
    """Claude Code hook entry. Reads the hook JSON on stdin. Never fails the host session."""
    if os.environ.get("LMEM_DISABLE_HOOKS"):
        return 0
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        data = {}
    try:
        from .inject import render
        from .normalize import from_claude_code_jsonl
        store = _store(args, cwd=data.get("cwd"))
        sid = str(data.get("session_id", ""))
        if sid:
            from .sessions import register
            register(store, sid, str(data.get("transcript_path") or ""))  # lets the MCP server find us
        if event == "session-start":
            if sid:
                (store.root / "current_session").write_text(sid)
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                     "additionalContext": render(store)}}, ensure_ascii=False))
        elif event in ("stop", "pre-compact", "session-end"):
            tp = data.get("transcript_path")
            if sid and tp:
                store.sync_snapshot(sid, from_claude_code_jsonl(tp))
            if event == "session-end" and sid:
                from .dream import maybe_dream_async
                store.mark_session(sid)
                maybe_dream_async(store)
    except Exception as exc:  # report but never block
        print(f"lmem hook {event}: {type(exc).__name__}: {exc}", file=sys.stderr)
    return 0


# -------------------------------------------------------------------- main ----

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lmem", description="Layered agent memory with offline dreaming")
    ap.add_argument("--project", help="project id (default: derived from cwd or $LMEM_PROJECT)")
    ap.add_argument("--home", help="memory home (default: $LMEM_HOME or ~/.lmem)")
    ap.add_argument("--root", help="explicit project directory (overrides --home/--project)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("inject", help="print the injected memory block")
    p.add_argument("--mode", choices=["purpose", "strict"])
    p.add_argument("--no-guidance", action="store_true")

    p = sub.add_parser("note", help="add a note")
    p.add_argument("claim")
    p.add_argument("--confidence", type=float, default=0.6)
    p.add_argument("--volatility", choices=["high", "medium", "low"], default="medium")
    p.add_argument("--session", default="")

    p = sub.add_parser("search", help="search all layers")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=8)

    p = sub.add_parser("wiki", help="print a wiki page")
    p.add_argument("page", nargs="?", default="index")

    sub.add_parser("status", help="show memory status")

    p = sub.add_parser("archive", help="import a session transcript")
    p.add_argument("--format", choices=["claude-code", "dsh", "events"], required=True)
    p.add_argument("--file", required=True)
    p.add_argument("--session", help="session id (default: file stem)")
    p.add_argument("--end", action="store_true", help="also mark the session ended")

    p = sub.add_parser("end-session", help="mark a session ended (counts toward auto-dream)")
    p.add_argument("session")

    p = sub.add_parser("dream", help="run the dreaming pass now")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--background", action="store_true")

    sub.add_parser("serve-mcp", help="run the MCP server on stdio")

    p = sub.add_parser("serve-http", help="run the local HTTP API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=7377)
    p.add_argument("--no-token", action="store_true",
                   help="do not require a bearer token (any local process or web page can then use the API)")

    p = sub.add_parser("ui", help="local memory viewer: run (default), start, stop, status, url")
    p.add_argument("action", nargs="?", default="run", choices=["run", "start", "stop", "status", "url"],
                   help="run in the foreground (default), start/stop in the background, show status, print the "
                        "login link")
    p.add_argument("--port", type=int, default=7378)
    p.add_argument("--listen", default="127.0.0.1",
                   help="bind address; 0.0.0.0 only inside a container whose port is published to 127.0.0.1")
    p.add_argument("--no-open", action="store_true", help="print the login link instead of opening a browser")
    p.add_argument("--new-token", action="store_true", help="replace the login token (old links stop working)")

    p = sub.add_parser("hook", help="Claude Code hook entry (reads JSON on stdin)")
    p.add_argument("event", choices=["session-start", "stop", "pre-compact", "session-end"])

    args = ap.parse_args(argv)

    if args.cmd == "hook":
        return run_hook(args.event, args)
    if args.cmd == "serve-http":
        from .http_api import make_server, token_path
        srv = make_server(args.host, args.port, home=args.home, default_project=args.project or project_id_for(),
                          require_token=not args.no_token)
        auth = ("NO AUTH (--no-token)" if args.no_token else
                "token from $LMEM_HTTP_TOKEN" if os.environ.get("LMEM_HTTP_TOKEN") else
                f"token in {token_path(args.home)}")
        print(f"lmem HTTP API on http://{args.host}:{args.port} ({auth})", file=sys.stderr)
        srv.serve_forever()
        return 0

    if args.cmd == "ui":
        from . import ui_ctl
        if args.action != "run":
            return {"start": ui_ctl.start, "stop": ui_ctl.stop, "status": ui_ctl.status, "url": ui_ctl.url}[
                args.action](args)
        from .store import lmem_home
        home = lmem_home(args.home)
        guess = args.project or project_id_for(os.environ.get("CLAUDE_PROJECT_DIR"))
        default = guess if (home / guess / "notes").is_dir() else None  # don't create a project just by looking
        return ui_ctl.run(args, default)

    store = _store(args)
    if args.cmd == "inject":
        from .inject import render
        print(render(store, mode=args.mode, with_guidance=not args.no_guidance))
    elif args.cmd == "note":
        n = store.add_note(args.claim, confidence=args.confidence, volatility=args.volatility,
                           session_id=args.session, evidence=args.session)
        print(n.id)
    elif args.cmd == "search":
        for r in store.search(args.query, limit=args.limit):
            print(f"[{r['layer']}] {r['ref']}: {r['snippet']}")
    elif args.cmd == "wiki":
        text = store.read_wiki(args.page)
        print(text if text is not None else f"no page {args.page!r}; pages: {', '.join(store.wiki_pages())}")
    elif args.cmd == "status":
        print(json.dumps(status_dict(store), ensure_ascii=False, indent=2))
    elif args.cmd == "archive":
        from .normalize import FORMATS
        sid = args.session or Path(args.file).stem
        events = json.loads(Path(args.file).read_text()) if args.format == "events" else FORMATS[args.format](args.file)
        print(f"archived {store.replace_session(sid, events)} events as {sid}")
        if args.end:
            store.mark_session(sid)
    elif args.cmd == "end-session":
        from .dream import maybe_dream_async
        print(json.dumps({"pending": store.mark_session(args.session), "dream_started": maybe_dream_async(store)}))
    elif args.cmd == "dream":
        if args.background:
            spawn_dream(store, args.dry_run)
            print("dream started in background")
            return 0
        from .dream import Dreamer
        from .llm import from_config
        rep = Dreamer(store, from_config(store.config())).run(dry_run=args.dry_run)
        print(json.dumps(asdict(rep), ensure_ascii=False, indent=2))
        return 1 if rep.warnings and not (rep.verified or rep.new_notes or rep.memory_lines) else 0
    elif args.cmd == "serve-mcp":
        from .mcp_server import serve
        serve(store)
    return 0
