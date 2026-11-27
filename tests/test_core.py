"""Core tests. Run: python -m pytest -q tests"""

import json
import os
import re
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lmem.dream import Dreamer  # noqa: E402
from lmem.inject import enforce_budget, render  # noqa: E402
from lmem.llm import FunctionLLM, extract_json  # noqa: E402
from lmem.mcp_server import handle  # noqa: E402
from lmem.normalize import from_claude_code_jsonl, from_langchain_messages, from_openai_messages  # noqa: E402
from lmem.store import Note, Store  # noqa: E402
from lmem.tools import call_tool  # noqa: E402


@pytest.fixture
def store(tmp_path):
    return Store("demo", home=tmp_path)


def mt_moon_sessions(store):
    """Session 1 writes a WRONG note (landmark on the west side). Session 2 shows it's east."""
    store.replace_session("s1", [
        {"role": "user", "content": "Get through Mt. Moon to Cerulean City."},
        {"role": "assistant", "content": "I think the exit ladder is on the west side of the cave."},
        {"role": "tool_call", "tool_name": "move", "content": '{"dir": "west"}'},
        {"role": "tool_result", "content": "Dead end. No ladder on the west side.", "is_error": True},
    ])
    store.replace_session("s2", [
        {"role": "user", "content": "Try again to exit Mt. Moon."},
        {"role": "tool_call", "tool_name": "move", "content": '{"dir": "east"}'},
        {"role": "tool_result", "content": "Found the exit ladder on the east side of the cave. Reached Cerulean City."},
        {"role": "assistant", "content": "Exited Mt. Moon via the east ladder. Also: run tests with --runInBand in CI."},
    ])
    for s in ("s1", "s2"):
        store.mark_session(s)
    return store.add_note("Mt. Moon exit ladder is on the west side of the cave", evidence="s1#1",
                          volatility="low", confidence=0.7)


def fake_llm():
    """Deterministic stand-in for a model, keyed on which dream prompt it receives."""
    def fn(system, user):
        if "Return JSON only:\n{\"verdicts\"" in user:
            ids = re.findall(r"### NOTE (\S+)", user)
            out = []
            for i in ids:
                block = user.split(f"### NOTE {i}")[1].split("### NOTE")[0]
                if "west side" in block and "east side" in block:
                    out.append({"id": i, "verdict": "wrong", "reason": "s2 shows the ladder is east",
                                "corrected_claim": "Mt. Moon exit ladder is on the EAST side of the cave"})
                else:
                    out.append({"id": i, "verdict": "verified", "reason": "supported"})
            return json.dumps({"verdicts": out})
        if "TRANSCRIPTS:" in user:
            return "```json\n" + json.dumps({"notes": [
                {"claim": "Run the test suite with --runInBand in CI", "evidence": "s2#3",
                 "confidence": 0.8, "volatility": "low"}]}) + "\n```"
        if "NEW VERIFIED NOTES:" in user:
            ids = re.findall(r"- \[(n-[^\]]+)\]", user.split("NEW VERIFIED NOTES:")[1])
            return json.dumps({"pages": [
                {"slug": "mt-moon", "title": "Mt. Moon", "content":
                    "# Mt. Moon\nCave between Pewter and Cerulean.\n- Exit ladder: east side.\n- See [[ci]] and [[ghost-page]]"},
                {"slug": "ci", "title": "CI", "content": "# CI\nTest settings.\n- Use --runInBand."}],
                "integrated": {i: ("ci" if n % 2 else "mt-moon") for n, i in enumerate(ids)}, "deleted": []})
        if "Write MEMORY.md" in user:
            return "# Memory\n- Mt. Moon: exit via the east ladder, see [[mt-moon]]\n- CI: [[ci]]\n- broken [[nope]]"
        raise AssertionError("unexpected prompt")
    return FunctionLLM(fn)


# ----------------------------------------------------------------- tests ----

def test_note_roundtrip():
    n = Note(id="n-1", claim="多行\n声明", tags=["a"], confidence=0.9)
    assert Note.from_markdown(n.to_markdown()) == n


def test_search_layers_and_cjk(store):
    store.replace_session("a", [{"role": "user", "content": "部署脚本需要先运行数据库迁移"}])
    store.add_note("deploy requires running migrations first", status="verified")
    (store.wiki_dir / "deploy.md").write_text("# Deploy\nmigrations then restart")
    hits = store.search("migrations")
    assert hits[0]["layer"] == "wiki" and any(h["layer"] == "note:verified" for h in hits)
    assert store.search("数据库迁移")[0]["layer"] == "transcript"
    assert store.search("迁移")  # 2-char CJK falls back to LIKE


def test_budget():
    text, over = enforce_budget("\n".join(f"line {i}" for i in range(500)), 200, 100000)
    assert over and len(text.splitlines()) == 201


def test_dream_fixes_wrong_note_and_builds_layers(store):
    bad = mt_moon_sessions(store)
    rep = Dreamer(store, fake_llm()).run()
    assert not rep.warnings, rep.warnings
    assert rep.wrong == 1 and rep.corrected and "EAST" in rep.corrected[0]["new"]
    assert store.get_note(bad.id).status == "wrong"
    assert rep.new_notes == 1
    assert set(rep.pages_created) == {"mt-moon", "ci"}
    assert rep.links_fixed == 2  # [[ghost-page]] in wiki + [[nope]] in MEMORY.md
    mem = store.memory_file.read_text()
    assert "[[mt-moon]]" in mem and "[[nope]]" not in mem
    assert "mt-moon" in store.read_wiki("index")
    assert store.state()["pending_sessions"] == []
    injected = render(store)
    assert "east ladder" in injected and "## Memory" in injected
    assert list((store.root / "dreams").glob("*.json"))


def test_dream_dry_run_changes_nothing(store):
    mt_moon_sessions(store)
    before = sorted(p.name for p in store.notes_dir.glob("*"))
    rep = Dreamer(store, fake_llm()).run(dry_run=True)
    assert rep.wrong == 1
    assert sorted(p.name for p in store.notes_dir.glob("*")) == before
    assert not store.memory_file.exists()


def test_failed_step_is_isolated(store):
    mt_moon_sessions(store)
    def fn(system, user):
        if "Write MEMORY.md" in user:
            raise RuntimeError("model down")
        return fake_llm().fn(system, user)
    rep = Dreamer(store, FunctionLLM(fn)).run()
    assert any("promote failed" in w for w in rep.warnings)
    assert rep.wrong == 1 and (store.wiki_dir / "index.md").exists()


def test_tools(store):
    out = json.loads(call_tool(store, "memory_note", {"claim": "use pnpm not npm", "volatility": "low"},
                               session_id="x"))
    assert out["status"] == "unverified"
    assert json.loads(call_tool(store, "memory_search", {"query": "pnpm"}))["results"]
    assert "error" in json.loads(call_tool(store, "wiki_read", {"page": "missing"}))
    assert "error" in json.loads(call_tool(store, "nope", {}))


def test_mcp_protocol(store):
    init = handle(store, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert handle(store, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    tools = handle(store, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    assert {t["name"] for t in tools} == {"memory_note", "memory_search", "wiki_read"}
    r = handle(store, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                       "params": {"name": "memory_note", "arguments": {"claim": "x is y", "_session_id": "s9"}}})
    assert not r["result"]["isError"]
    assert store.load_notes()[0].session_id == "s9"


def test_mcp_stdio_subprocess(tmp_path):
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    r = subprocess.run([sys.executable, "-m", "lmem", "--home", str(tmp_path), "--project", "p", "serve-mcp"],
                       input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True, text=True,
                       cwd=ROOT, timeout=30)
    lines = [json.loads(l) for l in r.stdout.splitlines()]
    assert lines[1]["result"]["tools"]


def test_http_api(tmp_path):
    from lmem.http_api import make_server
    srv = make_server("127.0.0.1", 0, home=str(tmp_path))
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def req(method, path, body=None):
        r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                   data=json.dumps(body).encode() if body is not None else None,
                                   headers={"X-LMEM-Project": "web", "Content-Type": "application/json"})
        with urllib.request.urlopen(r) as resp:
            return json.loads(resp.read())
    assert req("POST", "/sessions/t1/events", {"events": [{"role": "user", "content": "hello world"}]})["appended"] == 1
    assert req("POST", "/sessions/t1/events", {"events": [{"role": "assistant", "content": "hi again"}]})["appended"] == 1
    assert req("POST", "/tools/memory_note", {"claim": "greeting works", "_session_id": "t1"})["saved"]
    assert "greeting works" in req("GET", "/inject")["text"]
    assert req("GET", "/search?q=hello")["results"]
    assert req("POST", "/sessions/t1/end")["pending"] == 1
    store = Store("web", home=tmp_path)
    assert [e["turn"] for e in store.read_session("t1")] == [0, 1]
    assert store.load_notes()[0].evidence == "t1#1"
    srv.shutdown()


def test_claude_code_hooks(tmp_path):
    tp = tmp_path / "t.jsonl"
    tp.write_text("\n".join(json.dumps(x) for x in [
        {"type": "user", "message": {"role": "user", "content": "fix the build"}, "timestamp": "2026-11-27T10:00:00Z"},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "running it"}, {"type": "tool_use", "name": "Bash", "input": {"command": "make"}}]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "content": "error: missing libfoo", "is_error": True}]}},
    ]))
    env = {**os.environ, "LMEM_HOME": str(tmp_path / "home"), "LMEM_PROJECT": "cc"}
    env.pop("LMEM_DISABLE_HOOKS", None)
    hook = {"session_id": "abc", "transcript_path": str(tp), "cwd": str(tmp_path)}
    out = subprocess.run([sys.executable, "-m", "lmem", "hook", "session-start"], input=json.dumps(hook),
                         capture_output=True, text=True, env=env, cwd=ROOT)
    assert json.loads(out.stdout)["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    subprocess.run([sys.executable, "-m", "lmem", "hook", "session-end"], input=json.dumps(hook),
                   capture_output=True, text=True, env=env, cwd=ROOT, check=True)
    store = Store("cc", home=tmp_path / "home")
    ev = store.read_session("abc")
    assert [e["role"] for e in ev] == ["user", "assistant", "tool_call", "tool_result"] and ev[3]["is_error"]
    assert store.state()["pending_sessions"] == ["abc"]


def test_normalizers():
    oa = from_openai_messages([
        {"role": "system", "content": "sys"}, {"role": "user", "content": "q"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "function": {"name": "grep", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "1", "content": "hit"}])
    assert [e["role"] for e in oa] == ["user", "tool_call", "tool_result"] and oa[2]["tool_name"] == "grep"
    lc = from_langchain_messages([{"type": "human", "content": "q"},
                                  {"type": "ai", "content": "", "tool_calls": [{"name": "web", "args": {"q": 1}}]},
                                  {"type": "tool", "content": "boom", "name": "web", "status": "error"}])
    assert lc[2]["is_error"] and lc[1]["tool_name"] == "web"


def test_extract_json():
    assert extract_json('Sure!\n```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('prefix [1, 2] suffix') == [1, 2]
