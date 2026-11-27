"""Model-facing tools, shared by MCP, HTTP and native adapters.

Deliberately minimal and with no tool that writes MEMORY.md: only dreaming writes the
injected layer, so one session's mistake cannot reach every future session directly."""

from __future__ import annotations

import json
from typing import Any

from .store import Store

TOOLS: list[dict[str, Any]] = [
    {
        "name": "memory_note",
        "description": (
            "Save an observation for future sessions: a tested rule, goal, working strategy, dead end, "
            "environment quirk or user preference. It is treated as a prediction and verified later "
            "against the transcript, so uncertain observations are fine; state your confidence."),
        "parameters": {
            "type": "object",
            "properties": {
                "claim": {"type": "string", "description": "One self-contained fact or rule, 1-2 sentences."},
                "confidence": {"type": "number", "description": "0-1, how sure you are. Default 0.6."},
                "volatility": {"type": "string", "enum": ["high", "medium", "low"],
                               "description": "How fast it may go stale: high = may change within days "
                                              "(versions, current status); low = stable (conventions, preferences)."},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["claim"],
        },
    },
    {
        "name": "memory_search",
        "description": ("Search persistent memory: wiki pages, notes and past session transcripts. Use it when a "
                        "topic feels familiar or before re-deriving something a past session may have figured out."),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "description": "Default 8."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "wiki_read",
        "description": "Read a memory wiki page in full (follow links from injected memory or search results). "
                       "Use page 'index' for the table of contents.",
        "parameters": {
            "type": "object",
            "properties": {"page": {"type": "string"}},
            "required": ["page"],
        },
    },
]

TOOL_NAMES = {t["name"] for t in TOOLS}


def call_tool(store: Store, name: str, args: dict[str, Any], *, session_id: str = "", turn: int | None = None) -> str:
    """Execute a tool; always returns a JSON string."""
    try:
        if name == "memory_note":
            claim = str(args.get("claim", "")).strip()
            if not claim:
                return json.dumps({"error": "claim is required"})
            if turn is None and session_id:
                n = len(store.read_session(session_id))
                turn = n - 1 if n else None  # transcript not archived yet: turn unknown
            evidence = (f"{session_id}#{turn}" if turn is not None else session_id) if session_id else ""
            note = store.add_note(claim, evidence=evidence, confidence=float(args.get("confidence", 0.6)),
                                  volatility=str(args.get("volatility", "medium")), session_id=session_id,
                                  tags=args.get("tags") or [])
            return json.dumps({"saved": note.id, "status": "unverified"})
        if name == "memory_search":
            hits = store.search(str(args.get("query", "")), limit=int(args.get("limit", 8)))
            return json.dumps({"results": hits}, ensure_ascii=False)
        if name == "wiki_read":
            page = str(args.get("page", "index"))
            text = store.read_wiki(page)
            if text is None:
                return json.dumps({"error": f"no wiki page '{page}'",
                                   "pages": sorted(store.wiki_pages())[:50]}, ensure_ascii=False)
            return json.dumps({"page": page, "content": text}, ensure_ascii=False)
        return json.dumps({"error": f"unknown tool {name}"})
    except Exception as exc:  # never crash the host agent loop
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"})
