"""lmem as a DeerFlow 2.0 memory backend.

config.yaml (repo root)::

    memory:
      enabled: true
      mode: tool                  # model gets memory_search / memory_add / ... backed by lmem
      manager_class: lmem_deerflow.manager:LmemDeerFlowManager   # dotted path works
      backend_config:
        project: deerflow         # base project id
        storage_path: ~/.lmem     # lmem home
        per_user: true            # one memory per user_id
        per_agent: true           # one memory per agent_name
        guidance_mode: purpose    # purpose | strict
        query_recall: true        # add search hits for the current query to the injected context

With ``mode: tool`` DeerFlow's own memory tools map onto lmem (memory_add -> create_fact -> an
unverified note). With ``mode: middleware`` the model only gets injection; add the lmem MCP server
for notes (only when per_user/per_agent are false, so both write the same bucket).

Mapping onto DeerFlow's MemoryManager contract:
  add / add_nowait  -> transcript snapshot for the thread (layer 0); thread counts toward auto-dream
  get_context       -> injected MEMORY.md (+ optional query recall)         (layer 3)
  search            -> FTS over wiki/notes/transcripts (enables mode: tool)
  get_memory        -> notes shown as DeerMem-shape facts in Settings > Memory
  create_fact       -> unverified note (model's memory_add in tool mode, or a UI add)
  update_fact       -> user edit: supersedes the old note with a verified one
  delete_fact       -> note marked wrong (kept for audit; dreaming strips it from the wiki)
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any, ClassVar, Literal

from pydantic import PrivateAttr

from deerflow.agents.memory.manager import MemoryManager  # the only deerflow import (portability rule)

from lmem.dream import maybe_dream_async
from lmem.inject import render
from lmem.normalize import from_langchain_messages
from lmem.store import Note, Store, slug

logger = logging.getLogger(__name__)

_ACTIVE = ("verified", "unverified")


class LmemDeerFlowManager(MemoryManager):
    supports_search: ClassVar[bool] = True

    _cfg: dict = PrivateAttr(default_factory=dict)
    _stores: dict = PrivateAttr(default_factory=dict)
    _lock: Any = PrivateAttr(default_factory=threading.Lock)

    def model_post_init(self, __context: Any) -> None:
        c = dict(self.backend_config or {})
        self._cfg = {
            "project": slug(str(c.get("project", "deerflow"))) or "deerflow",
            "home": c.get("storage_path") or None,
            "per_user": bool(c.get("per_user", True)),
            "per_agent": bool(c.get("per_agent", True)),
            "guidance_mode": c.get("guidance_mode", "purpose"),
            "query_recall": bool(c.get("query_recall", True)),
        }

    @classmethod
    def from_config(cls, backend_config: dict[str, Any] | None = None, *,
                    mode: Literal["middleware", "tool"] = "middleware", **host_hooks: Any) -> "LmemDeerFlowManager":
        return cls(backend_config=backend_config, mode=mode)

    # ------------------------------------------------------------ buckets --
    def _store(self, user_id: str | None, agent_name: str | None) -> Store:
        name = self._cfg["project"]
        if self._cfg["per_agent"] and agent_name:
            name += f"--{slug(agent_name)}"
        if self._cfg["per_user"] and user_id:
            name += f"--u-{slug(user_id)}"
        with self._lock:
            if name not in self._stores:
                self._stores[name] = Store(name, home=self._cfg["home"])
            return self._stores[name]

    # ------------------------------------------------------------- tier 1 --
    def add(self, thread_id: str, messages: list[Any], *, agent_name: str | None = None,
            user_id: str | None = None, trace_id: str | None = None) -> None:
        store = self._store(user_id, agent_name)
        try:
            store.sync_snapshot(thread_id, from_langchain_messages(messages))
            store.mark_session(thread_id)  # threads have no explicit end in DeerFlow
            maybe_dream_async(store)
        except Exception as exc:  # memory must never break a run
            logger.warning("lmem add failed for thread %s: %s", thread_id, exc)

    def add_nowait(self, thread_id: str, messages: list[Any], *, agent_name: str | None = None,
                   user_id: str | None = None) -> None:
        self.add(thread_id, messages, agent_name=agent_name, user_id=user_id)

    def get_context(self, user_id: str | None, *, agent_name: str | None = None, thread_id: str | None = None,
                    query: str | None = None) -> str:
        try:
            store = self._store(user_id, agent_name)
            tools = ({"note_tool": "memory_add", "search_tool": "memory_search", "read_tool": None}
                     if self.mode == "tool" else {"note_tool": "memory_note", "read_tool": "wiki_read"})
            text = render(store, mode=self._cfg["guidance_mode"], **tools)
            if query and self._cfg["query_recall"]:
                hits = store.search(query, limit=4, layers=("wiki", "notes"))
                if hits:
                    text += "\n\nPossibly relevant memory:\n" + "\n".join(
                        f"- ({h['layer']} {h['ref']}) {h['snippet']}" for h in hits)
            return text
        except Exception as exc:
            logger.warning("lmem get_context failed: %s", exc)
            return ""

    # ------------------------------------------------------------- tier 2 --
    def search(self, query: str, top_k: int = 5, *, user_id: str | None = None, agent_name: str | None = None,
               category: str | None = None) -> list[dict[str, Any]]:
        hits = self._store(user_id, agent_name).search(query, limit=top_k * 2)
        out = [{"id": h["ref"], "content": h["snippet"], "category": h["layer"].split(":")[0],
                "confidence": 0.9 if h["layer"] in ("wiki", "note:verified") else 0.5, "source": h["layer"]}
               for h in hits]
        if category:
            out = [h for h in out if h["category"] == category]
        return out[:top_k]

    def get_memory(self, *, user_id: str | None = None, agent_name: str | None = None) -> dict[str, Any]:
        store = self._store(user_id, agent_name)
        notes = [n for n in store.load_notes() if n.status in _ACTIVE]
        return {
            "version": "1.0",
            "lastUpdated": store.state().get("last_dream") or datetime.now().isoformat(timespec="seconds"),
            "user": {}, "history": {},
            "facts": [self._fact(n) for n in notes],
        }

    def import_memory(self, memory_data: dict[str, Any], *, user_id: str | None = None,
                      agent_name: str | None = None) -> dict[str, Any]:
        store = self._store(user_id, agent_name)
        for f in memory_data.get("facts", []):
            if isinstance(f, dict) and f.get("content"):
                store.add_note(str(f["content"]), confidence=float(f.get("confidence", 0.5)),
                               tags=[str(f.get("category", "context"))])
        return self.get_memory(user_id=user_id, agent_name=agent_name)

    # ------------------------------------------------------------- tier 3 --
    def create_fact(self, content: str, category: str = "context", confidence: float = 0.5, *,
                    agent_name: str | None = None, user_id: str | None = None) -> tuple[dict[str, Any], str | None]:
        store = self._store(user_id, agent_name)
        # In mode: tool this is the model's memory_add, i.e. a prediction: store it unverified and let
        # dreaming check it against the thread transcripts.
        n = store.add_note(content, confidence=confidence, volatility="medium", tags=[category])
        return self.get_memory(user_id=user_id, agent_name=agent_name), n.id

    def update_fact(self, fact_id: str, content: str | None = None, category: str | None = None,
                    confidence: float | None = None, *, agent_name: str | None = None,
                    user_id: str | None = None) -> dict[str, Any]:
        store = self._store(user_id, agent_name)
        old = store.get_note(fact_id)
        if old is None:
            raise KeyError(fact_id)
        if content and content != old.claim:
            old.status, old.verify_note = "superseded", "edited by user"
            store.save_note(old)
            store.add_note(content, confidence=confidence or 0.95, volatility=old.volatility,
                           tags=[category] if category else old.tags, status="verified", supersedes=old.id)
        else:
            if category:
                old.tags = [category]
            if confidence is not None:
                old.confidence = confidence
            store.save_note(old)
        return self.get_memory(user_id=user_id, agent_name=agent_name)

    def delete_fact(self, fact_id: str, *, agent_name: str | None = None, user_id: str | None = None) -> dict[str, Any]:
        store = self._store(user_id, agent_name)
        n = store.get_note(fact_id)
        if n is None:
            raise KeyError(fact_id)
        n.status, n.verify_note = "wrong", "deleted by user"  # kept for audit; dreaming strips it from wiki
        store.save_note(n)
        return self.get_memory(user_id=user_id, agent_name=agent_name)

    def reload_memory(self, *, user_id: str | None = None, agent_name: str | None = None) -> dict[str, Any]:
        return self.get_memory(user_id=user_id, agent_name=agent_name)

    @staticmethod
    def _fact(n: Note) -> dict[str, Any]:
        return {"id": n.id, "content": n.claim, "category": (n.tags or ["context"])[0],
                "confidence": n.confidence, "createdAt": n.created, "source": n.evidence or "lmem",
                "status": n.status}


MANAGER_CLASS = LmemDeerFlowManager
