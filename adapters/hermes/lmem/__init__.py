"""lmem memory provider for Hermes Agent (Nous Research).

Install: copy this folder to ``$HERMES_HOME/plugins/lmem/`` (``pip install lmem`` first), then
run ``hermes memory setup`` and pick ``lmem`` (or set ``memory.provider: lmem``).

Mapping onto Hermes' MemoryProvider lifecycle:
  system_prompt_block  -> injected MEMORY.md + purpose guidance       (layer 3)
  prefetch             -> cheap local FTS recall for the incoming turn (optional)
  get_tool_schemas     -> memory_note / memory_search / wiki_read
  sync_turn            -> snapshot of the session's messages            (layer 0)
  on_pre_compress      -> archive before compaction drops turns
  on_session_end       -> archive + mark pending + maybe start a dream
Storage is profile-scoped under ``<hermes_home>/lmem/`` to respect Hermes' multiplexing contract.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from agent.memory_provider import MemoryProvider, is_trivial_prompt, spawn_context_thread

logger = logging.getLogger(__name__)

try:
    from lmem.dream import maybe_dream_async
    from lmem.inject import render
    from lmem.normalize import from_openai_messages
    from lmem.store import Store, slug
    from lmem.tools import TOOLS, call_tool
    _IMPORT_ERROR = ""
except ImportError as exc:  # pragma: no cover - surfaced via unavailable_reason()
    _IMPORT_ERROR = str(exc)


class LmemMemoryProvider(MemoryProvider):
    @property
    def name(self) -> str:
        return "lmem"

    def __init__(self) -> None:
        self._store = None
        self._session_id = ""
        self._writes = True
        self._prefetch = True

    # ---------------------------------------------------------- lifecycle --
    def is_available(self) -> bool:
        return not _IMPORT_ERROR

    def unavailable_reason(self) -> str:
        return f"lmem is not installed ({_IMPORT_ERROR}); run `pip install lmem`" if _IMPORT_ERROR else ""

    def initialize(self, session_id: str, **kwargs) -> None:
        home = Path(kwargs.get("hermes_home") or os.environ.get("HERMES_HOME") or "~/.hermes").expanduser()
        cfg = self._load_cfg(home)
        project = cfg.get("project") or os.environ.get("LMEM_PROJECT") or f"hermes-{slug(home.name) or 'default'}"
        self._store = Store(project, home=home / "lmem")
        self._session_id = session_id
        # Only the primary agent writes; subagents, cron and flush contexts read only.
        self._writes = kwargs.get("agent_context", "primary") == "primary"
        self._prefetch = bool(cfg.get("prefetch", True))
        self._mode = cfg.get("guidance_mode", "purpose")

    def system_prompt_block(self) -> str:
        return render(self._store, mode=self._mode) if self._store else ""

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        if not (self._store and self._prefetch) or is_trivial_prompt(query):
            return ""
        hits = [h for h in self._store.search(query, limit=4, layers=("wiki", "notes")) if h.get("snippet")]
        if not hits:
            return ""
        return "Possibly relevant memory:\n" + "\n".join(f"- ({h['layer']} {h['ref']}) {h['snippet']}" for h in hits)

    def sync_turn(self, user_content: str, assistant_content: str, *, session_id: str = "",
                  messages: list[dict[str, Any]] | None = None, **_: Any) -> None:
        if not (self._store and self._writes):
            return
        sid = session_id or self._session_id
        msgs = messages or [{"role": "user", "content": user_content}, {"role": "assistant", "content": assistant_content}]
        if messages:
            spawn_context_thread(self._archive, name="lmem-sync", args=(sid, msgs)).start()
        else:
            self._store.append_events(sid, from_openai_messages(msgs))

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [{"name": t["name"], "description": t["description"], "parameters": t["parameters"]} for t in TOOLS]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs) -> str:
        if not self._store:
            return json.dumps({"error": "lmem not initialized"})
        if tool_name == "memory_note" and not self._writes:
            return json.dumps({"error": "memory writes are disabled in this agent context"})
        return call_tool(self._store, tool_name, args or {}, session_id=self._session_id)

    def on_pre_compress(self, messages: list[dict[str, Any]]) -> str:
        if self._store and self._writes and messages:
            self._archive(self._session_id, messages)
        return ""

    def on_session_end(self, messages: list[dict[str, Any]]) -> None:
        if not (self._store and self._writes):
            return
        if messages:
            self._archive(self._session_id, messages)
        self._store.mark_session(self._session_id)
        try:
            maybe_dream_async(self._store)
        except Exception as exc:
            logger.warning("lmem: could not start dream: %s", exc)

    def on_session_switch(self, new_session_id: str, *, parent_session_id: str = "", reset: bool = False,
                          rewound: bool = False, **kwargs) -> None:
        if self._store and self._writes and self._session_id and self._session_id != new_session_id:
            self._store.mark_session(self._session_id)
        self._session_id = new_session_id

    def shutdown(self) -> None:
        pass

    # ------------------------------------------------------------- config --
    def get_config_schema(self) -> list[dict[str, Any]]:
        return [
            {"key": "project", "description": "Memory project id (default: hermes-<profile>)", "default": ""},
            {"key": "guidance_mode", "description": "purpose (strong models) or strict (weaker models)",
             "default": "purpose", "choices": ["purpose", "strict"]},
            {"key": "prefetch", "description": "Inject local search hits before each turn", "type": "boolean",
             "default": True},
            {"key": "dream_every", "description": "Dream after this many ended sessions", "type": "integer",
             "default": 6, "minimum": 1},
        ]

    def save_config(self, values: dict[str, Any], hermes_home: str) -> None:
        path = Path(hermes_home) / "lmem" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        current = json.loads(path.read_text()) if path.exists() else {}
        current.update({k: v for k, v in values.items() if v not in (None, "")})
        path.write_text(json.dumps(current, indent=2))

    def backup_paths(self) -> list[str]:
        return []  # everything lives inside HERMES_HOME

    # ------------------------------------------------------------ helpers --
    @staticmethod
    def _load_cfg(home: Path) -> dict[str, Any]:
        p = home / "lmem" / "config.json"
        try:
            return json.loads(p.read_text()) if p.exists() else {}
        except json.JSONDecodeError:
            return {}

    def _archive(self, sid: str, messages: list[dict[str, Any]]) -> None:
        try:
            self._store.sync_snapshot(sid, from_openai_messages(messages))
        except Exception as exc:
            logger.warning("lmem: archive failed: %s", exc)


def register(ctx) -> None:
    ctx.register_memory_provider(LmemMemoryProvider())
