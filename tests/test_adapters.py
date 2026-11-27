"""Adapter tests against the frameworks' REAL base classes.

Set HERMES_SRC to a hermes-agent checkout and run under a Python where `deerflow` is importable
(e.g. DeerFlow's backend venv) to exercise both; each test skips when its framework is absent."""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HERMES_SRC = os.environ.get("HERMES_SRC", "/home/claude/refs/hermes-agent")

from lmem.store import Store  # noqa: E402


def _load_hermes_plugin():
    if not Path(HERMES_SRC, "agent", "memory_provider.py").exists():
        pytest.skip("hermes-agent source not available")
    sys.path.insert(0, HERMES_SRC)
    spec = importlib.util.spec_from_file_location("lmem_hermes_plugin", ROOT / "adapters/hermes/lmem/__init__.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_hermes_provider(tmp_path):
    mod = _load_hermes_plugin()
    from agent.memory_provider import MemoryProvider

    registered = []
    mod.register(type("Ctx", (), {"register_memory_provider": lambda self, p: registered.append(p)})())
    p = registered[0]
    assert isinstance(p, MemoryProvider) and p.name == "lmem" and p.is_available()

    p.initialize("sess-1", hermes_home=str(tmp_path), platform="cli", agent_context="primary")
    assert "## Memory" in p.system_prompt_block()
    names = {s["name"] for s in p.get_tool_schemas()}
    assert names == {"memory_note", "memory_search", "wiki_read"}

    out = json.loads(p.handle_tool_call("memory_note", {"claim": "deploys need VPN", "volatility": "low"}))
    assert out["status"] == "unverified"
    msgs = [{"role": "user", "content": "deploy please"}, {"role": "assistant", "content": "connecting VPN first"}]
    p.sync_turn("deploy please", "connecting VPN first", session_id="sess-1", messages=msgs)
    import time; time.sleep(0.3)  # sync_turn archives on a background thread
    assert "VPN" in p.prefetch("how do we deploy with the VPN?")
    assert p.prefetch("ok") == ""  # trivial prompts skip recall

    # compaction rewrites history: the archive must keep the original turns
    p.on_pre_compress(msgs)
    p.sync_turn("", "", session_id="sess-1", messages=[{"role": "user", "content": "[summary of earlier turns]"},
                                                       {"role": "user", "content": "next step?"}])
    time.sleep(0.3)
    store = Store(p._store.project, home=tmp_path / "lmem")
    contents = [e["content"] for e in store.read_session("sess-1")]
    assert contents[:2] == ["deploy please", "connecting VPN first"] and "next step?" in contents

    p.on_session_end(msgs)
    assert store.state()["pending_sessions"] == ["sess-1"]

    sub = mod.LmemMemoryProvider()
    sub.initialize("child", hermes_home=str(tmp_path), platform="cli", agent_context="subagent")
    assert "disabled" in sub.handle_tool_call("memory_note", {"claim": "x"})

    p.save_config({"guidance_mode": "strict"}, str(tmp_path))
    q = mod.LmemMemoryProvider()
    q.initialize("s2", hermes_home=str(tmp_path), platform="cli")
    assert "strict mode" in q.system_prompt_block()


def test_deerflow_manager(tmp_path):
    pytest.importorskip("deerflow.agents.memory.manager")
    sys.path.insert(0, str(ROOT / "adapters/deerflow"))
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from deerflow.agents.memory.manager import MemoryManager
    from lmem_deerflow.manager import LmemDeerFlowManager

    m = LmemDeerFlowManager.from_config({"project": "df", "storage_path": str(tmp_path)}, mode="tool")
    assert isinstance(m, MemoryManager) and m.supports_search

    msgs = [HumanMessage(content="find the Q3 report"),
            AIMessage(content="", tool_calls=[{"name": "web_search", "args": {"q": "Q3 report"}, "id": "t1"}]),
            ToolMessage(content="403 forbidden from intranet", tool_call_id="t1", name="web_search", status="error"),
            AIMessage(content="The intranet blocks web_search; use the file tool instead.")]
    m.add("thread-1", msgs, agent_name="research", user_id="alice")

    ctx = m.get_context("alice", agent_name="research", query="intranet report")
    assert "memory_add" in ctx and "wiki_read" not in ctx  # tool-mode names

    doc, fid = m.create_fact("Intranet blocks web_search", "knowledge", 0.7, agent_name="research", user_id="alice")
    assert fid and doc["facts"][0]["content"] == "Intranet blocks web_search"
    assert m.search("intranet", user_id="alice", agent_name="research")
    assert not m.search("intranet", user_id="bob", agent_name="research")  # per-user isolation

    doc = m.update_fact(fid, content="Intranet blocks web_search; use the file tool", agent_name="research",
                        user_id="alice")
    assert [f["content"] for f in doc["facts"]] == ["Intranet blocks web_search; use the file tool"]
    doc = m.delete_fact(doc["facts"][0]["id"], agent_name="research", user_id="alice")
    assert doc["facts"] == []

    store = Store("df--research--u-alice", home=tmp_path)
    ev = store.read_session("thread-1")
    assert [e["role"] for e in ev] == ["user", "tool_call", "tool_result", "assistant"] and ev[2]["is_error"]

    # Gateway response shape accepted by DeerFlow's own pydantic model
    from deerflow.agents.memory import manager as _  # noqa: F401
    doc, _fid = m.create_fact("x", agent_name="research", user_id="alice")
    try:
        sys.path.insert(0, str(Path(sys.modules["deerflow"].__file__).parents[3]))
        from app.gateway.routers.memory import Fact
        Fact(**doc["facts"][0])
    except ImportError:
        pass
