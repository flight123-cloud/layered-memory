"""User actions (actions.py) and the local viewer (ui.py)."""

import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lmem import actions  # noqa: E402
from lmem.dream import Dreamer  # noqa: E402
from lmem.store import Store  # noqa: E402
from test_core import fake_llm, mt_moon_sessions  # noqa: E402


@pytest.fixture
def store(tmp_path):
    return Store("demo", home=tmp_path)


# --------------------------------------------------------------- actions ----

def test_mark_wrong_is_applied_by_the_next_dream(store):
    mt_moon_sessions(store)
    Dreamer(store, fake_llm()).run()
    ci = next(n for n in store.load_notes() if "runInBand" in n.claim and n.status == "verified")
    assert ci.wiki_page in ("ci", "mt-moon")  # the scripted model assigns pages by list position

    actions.mark_wrong(store, ci.id, "we dropped jest")
    assert store.get_note(ci.id).status == "wrong"
    assert store.state()["user_invalidated"] == [ci.id]
    assert actions.read_log(store)[-1]["action"] == "mark_wrong"

    prompts = []

    def spy(system, user):
        prompts.append(user)
        return fake_llm().fn(system, user)
    from lmem.llm import FunctionLLM
    rep = Dreamer(store, FunctionLLM(spy)).run()
    assert rep.user_invalidated == [ci.id]
    integrate = next(p for p in prompts if "INVALIDATED CLAIMS (remove or correct)" in p)
    promote = next(p for p in prompts if "Write MEMORY.md" in p)
    assert ci.claim in integrate.split("INVALIDATED CLAIMS")[1]
    assert ci.claim in promote.split("INVALIDATED CLAIMS")[1]
    assert store.get_note(ci.id).status == "wrong"          # the user's verdict is not re-judged
    assert store.get_note(ci.id).wiki_page == ""
    assert store.state()["user_invalidated"] == []


def test_correct_confirm_recheck(store):
    n = store.add_note("deploy with make ship")
    new = actions.correct(store, n.id, "deploy with ./scripts/deploy.sh", "make target was removed")
    assert new.status == "verified" and new.supersedes == n.id
    old = store.get_note(n.id)
    assert old.status == "superseded" and new.id in old.verify_note
    assert store.state()["user_invalidated"] == [n.id]

    back = actions.recheck(store, n.id, "oops")
    assert back.status == "unverified" and store.state()["user_invalidated"] == []

    assert actions.confirm(store, n.id).status == "verified"
    with pytest.raises(actions.ActionError):
        actions.confirm(store, n.id)                         # already verified
    with pytest.raises(actions.ActionError):
        actions.recheck(store, n.id)                         # only rejected notes go back
    with pytest.raises(actions.ActionError):
        actions.correct(store, new.id, "   ")
    with pytest.raises(actions.ActionError):
        actions.mark_wrong(store, "n-missing")
    assert [a["action"] for a in actions.read_log(store)] == ["correct", "recheck", "confirm"]


def test_dream_report_records_per_note_changes(store):
    bad = mt_moon_sessions(store)
    rep = Dreamer(store, fake_llm()).run()
    by = {c["id"]: c for c in rep.changes}
    assert by[bad.id]["verdict"] == "wrong" and by[bad.id]["replaced_by"]
    assert by[by[bad.id]["replaced_by"]]["verdict"] == "added"
    assert rep.memory_before == "" and "Mt. Moon" in rep.memory_after


# -------------------------------------------------------------------- ui ----

@pytest.fixture
def ui(tmp_path):
    from lmem.ui import make_server
    s = Store("demo", home=tmp_path)
    bad = mt_moon_sessions(s)
    Dreamer(s, fake_llm()).run()
    srv, url = make_server("127.0.0.1", 0, home=str(tmp_path), default_project="demo")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def req(method, path, body=None, headers=None, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        h = {"Host": f"127.0.0.1:{port}", **(headers or {})}
        if cookie:
            h["Cookie"] = f"lmem_ui={url.split('t=')[1]}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        try:
            return r.status, json.loads(raw), r
        except json.JSONDecodeError:
            return r.status, raw.decode(), r
    yield req, url, s, bad, tmp_path
    srv.shutdown()


def test_ui_login_and_guards(ui):
    req, url, *_ = ui
    path = url.split(":", 2)[2][url.split(":", 2)[2].index("/"):]
    code, _, r = req("GET", path, cookie=False)
    assert code == 303 and "SameSite=Strict" in r.getheader("Set-Cookie") and "HttpOnly" in r.getheader("Set-Cookie")
    assert req("GET", "/", cookie=False)[0] == 401
    assert req("GET", "/?t=wrong", cookie=False)[0] == 401
    code, html, r = req("GET", "/")
    assert code == 200 and "<title>lmem</title>" in html and "default-src 'self'" in r.getheader("Content-Security-Policy")
    assert req("GET", "/api/projects", cookie=False)[0] == 401
    assert req("GET", "/api/projects", headers={"Host": "evil.example"})[0] == 403
    assert req("POST", "/api/p/demo/dream", {}, headers={"Origin": "https://evil.example"})[0] == 403
    assert req("POST", "/api/p/demo/dream", {}, headers={"Content-Type": "text/plain"})[0] == 415


def test_ui_read_endpoints(ui):
    req, _, s, bad, tmp = ui
    code, p, _ = req("GET", "/api/projects")
    assert code == 200 and p["default"] == "demo" and [x["id"] for x in p["projects"]] == ["demo"]
    assert req("GET", "/api/p/nope/overview")[0] == 404 and not (tmp / "nope").exists()
    assert req("GET", "/api/p/..%2Fetc/overview")[0] == 404

    ov = req("GET", "/api/p/demo/overview")[1]
    assert ov["sessions"] == 2 and ov["notes"]["wrong"] == 1 and ov["recent"][0]["kind"] == "dream"
    mem = req("GET", "/api/p/demo/memory")[1]
    assert mem["source"] == "dream" and "[[mt-moon]]" in mem["text"] and mem["max_lines"] == 200

    d = req("GET", f"/api/p/demo/notes/{bad.id}")[1]
    assert d["status"] == "wrong" and "EAST" in d["superseded_by"]["claim"]
    assert d["evidence_session"] == "s1" and d["evidence_turn"] == 1
    assert [e["kind"] for e in d["trail"]] == ["created", "dream"] and d["trail"][1]["verdict"] == "wrong"

    dreams = req("GET", "/api/p/demo/dreams")[1]["dreams"]
    assert dreams[0]["no"] == 1 and any(c["id"] == bad.id for c in dreams[0]["changes"])
    assert any(k == "+" and "Mt. Moon" in line for k, line in dreams[0]["memory_diff"])

    page = req("GET", "/api/p/demo/wiki/mt-moon")[1]
    assert page["in_memory"] and page["sources"]
    sess = req("GET", "/api/p/demo/sessions/s1")[1]
    assert len(sess["events"]) == 4 and bad.id in [n["id"] for n in sess["cites"]["1"]]  # with its correction
    assert req("GET", "/api/p/demo/search?q=ladder")[1]["results"]


def test_ui_actions(ui):
    req, _, s, bad, _ = ui
    good = next(n for n in s.load_notes() if n.status == "verified")
    code, r, _ = req("POST", f"/api/p/demo/notes/{good.id}/wrong", {"reason": "not true anymore"})
    assert code == 200 and r["status"] == "wrong"
    assert req("GET", "/api/p/demo/overview")[1]["user_invalidated"] == 1
    trail = req("GET", f"/api/p/demo/notes/{good.id}")[1]["trail"]
    assert trail[-1] == {**trail[-1], "kind": "user", "action": "mark_wrong", "text": "not true anymore"}
    code, r, _ = req("POST", f"/api/p/demo/notes/{good.id}/wrong", {})
    assert code == 400 and "already" in r["error"]
    code, r, _ = req("POST", f"/api/p/demo/notes/{good.id}/recheck", {})
    assert code == 200 and r["status"] == "unverified"
    code, r, _ = req("POST", f"/api/p/demo/notes/{good.id}/correct", {"claim": "a better claim"})
    assert code == 200 and s.get_note(r["id"]).supersedes == good.id
    assert req("POST", "/api/p/demo/notes/x/delete", {})[0] == 404
