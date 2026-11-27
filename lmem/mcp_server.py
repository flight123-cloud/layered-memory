"""Minimal MCP server over stdio (JSON-RPC 2.0, newline-delimited). Stdlib only.

Exposes memory_note / memory_search / wiki_read to any MCP host (Claude Code, DeerFlow,
DeepSeek Harness via its MCP client, Cursor...). Notes record the host session id: the tool's
`_session_id` argument or LMEM_SESSION_ID if given, else (Claude Code) the session registered by
this server's own host process via the hooks (see sessions.py)."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from . import __version__
from .normalize import from_claude_code_jsonl
from .sessions import lookup
from .store import Store
from .tools import TOOLS, call_tool

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def current_session(store: Store) -> str:
    """Session id last announced by a SessionStart hook for this project (last-resort fallback:
    wrong when several sessions run on one project)."""
    p = store.root / "current_session"
    return p.read_text().strip() if p.exists() else ""


def resolve_session(store: Store, args: dict) -> tuple[str, str]:
    """(session_id, transcript_path) for a tool call; pops `_session_id` from args."""
    explicit = str(args.pop("_session_id", "") or os.environ.get("LMEM_SESSION_ID", ""))
    if explicit:
        return explicit, ""
    hit = lookup(store)
    if hit:
        return str(hit["session_id"]), str(hit.get("transcript_path") or "")
    return current_session(store), ""


def _tool_list() -> list[dict]:
    return [{"name": t["name"], "description": t["description"], "inputSchema": t["parameters"]} for t in TOOLS]


def handle(store: Store, msg: dict) -> dict | None:
    mid, method, params = msg.get("id"), msg.get("method", ""), msg.get("params") or {}
    if mid is None:  # notification
        return None
    try:
        if method == "initialize":
            v = params.get("protocolVersion")
            result: Any = {"protocolVersion": v if v in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                           "capabilities": {"tools": {"listChanged": False}},
                           "serverInfo": {"name": "lmem", "version": __version__},
                           "instructions": "Persistent layered memory. Notes are verified later by an offline "
                                           "dreaming pass; only dreaming writes the injected memory."}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": _tool_list()}
        elif method == "tools/call":
            args = dict(params.get("arguments") or {})
            sid, transcript = resolve_session(store, args)
            if params.get("name") == "memory_note" and sid and transcript:
                # Archive up to now first, so the note's evidence points at the current turn
                # instead of wherever the last Stop hook left the archive.
                try:
                    store.sync_snapshot(sid, from_claude_code_jsonl(transcript))
                except Exception:
                    pass
            text = call_tool(store, params.get("name", ""), args, session_id=sid)
            result = {"content": [{"type": "text", "text": text}], "isError": '"error"' in text[:12]}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(exc)}}


def serve(store: Store) -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            out = handle(store, msg)
        if out is not None:
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
            sys.stdout.flush()
