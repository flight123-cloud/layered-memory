"""Model-facing guidance. Per the article: tell the model what memory is FOR rather than
prescribing HOW to use it; fixed rules hurt strong models. A strict mode exists for weaker
models, where fixed rules helped."""

PURPOSE = """\
## Memory
You have persistent memory across sessions. Its purpose: let a future you, starting a fresh
session with no context, avoid wasted effort and repeated mistakes on this project.

- Above is your injected memory (the most important, already-verified items). Details live in
  the wiki; use {lookup} when something feels familiar or you are about to re-derive something.
- Use `{note}` for things a future session would waste time without: tested rules,
  goals, working strategies, dead ends, environment quirks, user preferences. Uncertain
  observations are fine. Give your confidence, and how fast it may go stale (volatility).
- Notes are predictions, not facts. A background process re-checks them against the
  transcript, fixes errors, and promotes what proves useful. You do not need to organize memory.
- Treat memory as a hint and verify it when it is cheap to do so. If it contradicts what you
  observe, trust the observation and note the correction.
"""

STRICT = """\
## Memory (strict mode)
You have persistent memory across sessions. Follow these rules:
1. At the start of a task, call `{search}` with the task's key terms.
2. After any failed attempt that cost more than one step, call `{note}` describing
   the failure and its cause (volatility=medium).
3. After confirming a rule that works (a command, config, or API behavior), call `{note}`
   (volatility=low, confidence>=0.8).
4. When the user states a preference, call `{note}` (volatility=low).
5. Before ending, if you learned something that would save time next time, note it.
Keep each note to one or two sentences and a single fact.
"""


def guidance(mode: str = "purpose", *, note_tool: str = "memory_note", search_tool: str = "memory_search",
             read_tool: str | None = "wiki_read") -> str:
    """Tool names are parameters because hosts expose memory under their own names
    (e.g. DeerFlow's tool mode uses memory_add / memory_search)."""
    lookup = f"`{search_tool}`" + (f" / `{read_tool}`" if read_tool else "")
    text = STRICT if mode == "strict" else PURPOSE
    return text.format(note=note_tool, search=search_tool, lookup=lookup)
