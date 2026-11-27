"""Turn each framework's message format into lmem's event shape:
``{"role": user|assistant|tool_call|tool_result|system, "content": str, "tool_name"?: str, "is_error"?: bool}``
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict):
                if b.get("type") in ("text", "input_text", "output_text"):
                    parts.append(str(b.get("text", "")))
                elif b.get("type") == "tool_result":
                    parts.append(_text_of(b.get("content")))
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict):
        return str(content.get("text") or json.dumps(content, ensure_ascii=False))
    return str(content)


def _args(a: Any) -> str:
    return a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)


# ------------------------------------------------------------ Claude Code ----

def from_claude_code_jsonl(path: str | Path) -> list[dict]:
    """Claude Code transcript (``transcript_path`` given to hooks): one JSON object per line."""
    events: list[dict] = []
    p = Path(path)
    if not p.exists():
        return events
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        # Sidechain records are subagent turns: not part of this session's conversation.
        if rec.get("type") not in ("user", "assistant") or rec.get("isMeta") or rec.get("isSidechain"):
            continue
        msg = rec.get("message") or {}
        ts = (rec.get("timestamp") or "")[:19]
        content = msg.get("content")
        if isinstance(content, str):
            if content.strip():
                events.append({"role": msg.get("role", rec["type"]), "content": content, "ts": ts})
            continue
        for b in content or []:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text" and b.get("text", "").strip():
                events.append({"role": msg.get("role", rec["type"]), "content": b["text"], "ts": ts})
            elif t == "tool_use":
                events.append({"role": "tool_call", "tool_name": b.get("name", ""),
                               "content": _args(b.get("input", {})), "ts": ts})
            elif t == "tool_result":
                events.append({"role": "tool_result", "content": _text_of(b.get("content")),
                               "is_error": bool(b.get("is_error")), "ts": ts})
    return events


# ----------------------------------------------------- OpenAI style (Hermes) ----

def from_openai_messages(messages: list[dict]) -> list[dict]:
    events: list[dict] = []
    names: dict[str, str] = {}
    for m in messages or []:
        role = m.get("role")
        if role == "system":
            continue
        if role == "tool":
            events.append({"role": "tool_result", "content": _text_of(m.get("content")),
                           "tool_name": names.get(m.get("tool_call_id", ""), m.get("name", ""))})
            continue
        text = _text_of(m.get("content"))
        if text.strip():
            events.append({"role": "assistant" if role == "assistant" else "user", "content": text})
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", tc)
            names[tc.get("id", "")] = fn.get("name", "")
            events.append({"role": "tool_call", "tool_name": fn.get("name", ""), "content": _args(fn.get("arguments", ""))})
    return events


# --------------------------------------------------- LangChain (DeerFlow) ----

def from_langchain_messages(messages: list[Any]) -> list[dict]:
    events: list[dict] = []
    for m in messages or []:
        if isinstance(m, dict):
            mtype, content = m.get("type") or m.get("role"), m.get("content")
            tool_calls, name, status = m.get("tool_calls") or [], m.get("name", ""), m.get("status", "")
        else:
            mtype, content = getattr(m, "type", ""), getattr(m, "content", "")
            tool_calls, name, status = getattr(m, "tool_calls", None) or [], getattr(m, "name", "") or "", \
                getattr(m, "status", "")
        if mtype in ("system", "developer"):
            continue
        if mtype == "tool":
            events.append({"role": "tool_result", "content": _text_of(content), "tool_name": name,
                           "is_error": status == "error"})
            continue
        text = _text_of(content)
        role = "assistant" if mtype in ("ai", "assistant", "AIMessageChunk") else "user"
        if text.strip():
            events.append({"role": role, "content": text})
        for tc in tool_calls:
            events.append({"role": "tool_call", "tool_name": tc.get("name", ""), "content": _args(tc.get("args", {}))})
    return events


# ------------------------------------------------------- DeepSeek Harness ----

def from_dsh_event(event: dict) -> dict | None:
    """One DSH ``session/event`` record (already JSON) -> lmem event (or None to skip).
    The TS adapter normally does this itself; this exists for offline imports of DSH JSONL logs."""
    t, data = event.get("type"), event.get("data") or {}
    if t == "user/message":
        return {"role": "user", "content": _text_of(data.get("content"))}
    if t == "assistant/message":
        text = _text_of((data.get("message") or {}).get("content"))
        return {"role": "assistant", "content": text} if text.strip() else None
    if t == "tool/call":
        return {"role": "tool_call", "tool_name": data.get("name", ""), "content": _args(data.get("arguments", ""))}
    if t == "tool/result":
        msg = data.get("message") or {}
        return {"role": "tool_result", "content": _text_of(msg.get("content")), "is_error": bool(msg.get("isError"))}
    return None


def from_dsh_jsonl(path: str | Path) -> list[dict]:
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            e = from_dsh_event(json.loads(line))
        except json.JSONDecodeError:
            continue
        if e:
            out.append(e)
    return out


FORMATS = {
    "claude-code": from_claude_code_jsonl,
    "dsh": from_dsh_jsonl,
}
