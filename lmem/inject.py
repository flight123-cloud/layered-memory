"""Layer 3: the injected context, under a hard budget.

Injected memory costs tokens in every session, carries errors forward, and long instruction
files degrade instruction following, so the budget is enforced deterministically here no
matter what dreaming produced."""

from __future__ import annotations

from .guidance import guidance
from .store import Store

DEFAULT_MAX_LINES = 200
DEFAULT_MAX_CHARS = 8000   # ~2k tokens


def budget(store: Store) -> tuple[int, int]:
    cfg = store.config()
    return int(cfg.get("inject_max_lines", DEFAULT_MAX_LINES)), int(cfg.get("inject_max_chars", DEFAULT_MAX_CHARS))


def enforce_budget(text: str, max_lines: int, max_chars: int) -> tuple[str, bool]:
    lines = text.strip().splitlines()
    over = False
    if len(lines) > max_lines:
        lines, over = lines[:max_lines], True
    out = "\n".join(lines)
    if len(out) > max_chars:
        out, over = out[:max_chars].rsplit("\n", 1)[0], True
    if over:
        out += "\n…(memory truncated to fit the injection budget; details are in the wiki)"
    return out, over


def bootstrap_memory(store: Store, limit: int = 15) -> str:
    """Before the first dream there is no MEMORY.md: show the strongest recent notes."""
    notes = [n for n in store.load_notes() if n.status in ("verified", "unverified")]
    notes.sort(key=lambda n: (n.status != "verified", -n.confidence, n.created), reverse=False)
    if not notes:
        return ""
    rows = [f"- {n.claim}" + ("" if n.status == "verified" else " (unverified)") for n in notes[:limit]]
    return "# Project memory (bootstrap, not yet consolidated)\n" + "\n".join(rows)


def render(store: Store, *, mode: str | None = None, with_guidance: bool = True, **tool_names) -> str:
    max_lines, max_chars = budget(store)
    body = store.memory_file.read_text(encoding="utf-8") if store.memory_file.exists() else bootstrap_memory(store)
    body, over = enforce_budget(body, max_lines, max_chars) if body else ("", False)
    if over:
        store.update_state(lambda s: s["flags"].__setitem__("inject_overflow", True))
    parts = []
    if body:
        parts.append(f"<memory project=\"{store.project}\">\n{body}\n</memory>")
    if with_guidance:
        parts.append(guidance(mode or store.config().get("guidance_mode", "purpose"), **tool_names))
    return "\n\n".join(parts)
