---
name: memory
description: How this project's persistent memory works (lmem). Use when deciding whether to save something for future sessions, when a topic feels familiar from earlier work, or when the user asks what you remember, to fix a memory, or to consolidate memory.
---

# Persistent memory (lmem)

Memory exists so that a future you, starting a fresh session with no context, wastes less effort
and repeats fewer mistakes on this project.

## What you have

- **Injected memory**: the `<memory>` block at the start of the session. It is small and was
  verified by the dreaming pass. Treat it as a strong hint, and verify it when that is cheap.
- **`memory_search`**: searches wiki pages, notes and past session transcripts. Reach for it
  when something feels familiar or before you re-derive something.
- **`wiki_read`**: reads a full wiki page. Links in memory look like `[[slug]]`; page `index` lists them all.
- **`memory_note`**: saves an observation for future sessions.

## What is worth a note

Record what a future session would waste time without: tested rules, goals, strategies that
worked, dead ends and why they failed, environment and tooling quirks, user preferences.
Uncertain observations are fine; give your `confidence` and `volatility` (high means it may
change within days, low means it is stable). Do not note one-off task details.

Notes are predictions. Dreaming checks them against the transcript, corrects wrong or stale
ones, folds them into the wiki and promotes the important ones into injected memory, so you
never need to organize memory yourself. If memory contradicts what you observe, trust the
observation and note the correction.

## When the user asks about memory

- "What do you remember about X?" → `memory_search`, then answer from the results.
- "That memory is wrong" → `memory_note` with the correct fact and high confidence; the next dream will supersede the old note.
- "Consolidate / dream now" → run `lmem dream --background` (or `/lmem:dream`).
- Status → `lmem status`.
