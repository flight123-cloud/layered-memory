"""User actions (actions.py) and the local viewer (ui.py)."""

import http.client
import os
import shutil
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


def test_project_labels_and_token(tmp_path, monkeypatch):
    from lmem.ui import project_label, ui_token
    assert project_label("deerflow--researcher--u-alice") == {"base": "deerflow", "agent": "researcher", "user": "alice"}
    assert project_label("deerflow--u-bob") == {"base": "deerflow", "agent": "", "user": "bob"}
    assert project_label("myrepo-1a2b3c4d") == {"base": "myrepo-1a2b3c4d", "agent": "", "user": ""}
    monkeypatch.delenv("LMEM_UI_TOKEN", raising=False)
    a = ui_token(tmp_path)
    assert a == ui_token(tmp_path) and oct((tmp_path / "ui.token").stat().st_mode & 0o777) == "0o600"
    b = ui_token(tmp_path, rotate=True)
    assert b != a and ui_token(tmp_path) == b
    monkeypatch.setenv("LMEM_UI_TOKEN", "from-env")
    assert ui_token(tmp_path) == "from-env"


def test_ui_health_cookie_and_dream_guard(ui, monkeypatch):
    req, url, *_ = ui
    assert req("GET", "/health", cookie=False)[:2] == (200, {"ok": True})
    assert req("GET", "/health", cookie=False, headers={"Host": "evil.example"})[0] == 403
    code, _, r = req("GET", "/" + url.split("/", 3)[3], cookie=False)
    assert code == 303 and "Max-Age=2592000" in r.getheader("Set-Cookie")
    monkeypatch.setenv("LMEM_LLM", "no-such-provider")
    assert req("GET", "/api/p/demo/overview")[1]["llm"]["ready"] is False
    code, body, _ = req("POST", "/api/p/demo/dream", {})
    assert code == 400 and "no-such-provider" in body["error"]


def test_ui_start_status_url_stop(tmp_path):
    import os
    import socket
    import subprocess
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "LMEM_HOME": str(tmp_path), "PYTHONPATH": str(root)}
    env.pop("LMEM_UI_TOKEN", None)
    lmem = lambda *a: subprocess.run([sys.executable, "-m", "lmem", "ui", *a, "--port", str(port)],  # noqa: E731
                                     capture_output=True, text=True, env=env, timeout=30)
    assert lmem("status").returncode == 3
    r = lmem("start")
    try:
        assert r.returncode == 0, r.stdout + r.stderr
        link = r.stdout.strip().splitlines()[-1]
        assert link.startswith(f"http://127.0.0.1:{port}/?t=")
        assert lmem("url").stdout.strip() == link              # same link while running
        st = json.loads(lmem("status").stdout)
        assert st["port"] == port and st["healthy"]
        assert "already running" in lmem("start").stdout
        assert lmem("stop").stdout.strip() == "stopped"
    finally:
        lmem("stop")  # clean up without masking an earlier failure
    assert lmem("status").returncode == 3 and not (tmp_path / "ui.json").exists()
    assert lmem("url").stdout.strip() == link                  # token survives a restart


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0 or not shutil.which("git"),
                    reason="needs root (to chown) and git")
def test_commits_work_in_a_store_owned_by_another_user(tmp_path):
    """DeerFlow's container and the lmem-ui container may run as different users; git refuses
    "dubious ownership" repos unless told the store is safe."""
    import subprocess
    from lmem.dream import _git_commit
    s = Store("p", home=tmp_path)
    n = s.add_note("first")
    _git_commit(s.root, "first")
    subprocess.run(["chown", "-R", "1000:1000", str(s.root)], check=True)
    assert subprocess.run(["git", "status"], cwd=s.root, capture_output=True).returncode != 0
    actions.mark_wrong(s, n.id, "other user")
    log = subprocess.run(["git", "-c", f"safe.directory={s.root}", "log", "--format=%s"], cwd=s.root,
                         capture_output=True, text=True).stdout
    assert log.splitlines()[0].startswith(f"user: mark {n.id} wrong")


def test_servers_do_not_reverse_resolve_on_startup(tmp_path, monkeypatch):
    """HTTPServer.server_bind calls socket.getfqdn, which hung lmem ui on a macOS runner."""
    import socket
    from lmem import http_api, ui

    def boom(*a, **k):
        raise AssertionError("reverse DNS lookup on startup")
    monkeypatch.setattr(socket, "getfqdn", boom)
    srv, _ = ui.make_server("127.0.0.1", 0, home=str(tmp_path))
    srv.server_close()
    monkeypatch.setenv("LMEM_HTTP_TOKEN", "x")
    http_api.make_server("127.0.0.1", 0, home=str(tmp_path)).server_close()


# -------------------------------------------------------------- timeline ----

def _replay(tl):
    st = {}
    for f in tl["frames"]:
        st.update(f["pre"]); st.update(f["dream"]); st.update(f["reconcile"])
    return st


def test_timeline_frames_follow_dreams_and_actions(store):
    from lmem.ui import timeline
    bad = mt_moon_sessions(store)
    Dreamer(store, fake_llm()).run()
    good = next(n for n in store.load_notes() if n.status == "verified")
    actions.mark_wrong(store, good.id, "outdated")            # same second as the dream: needs exact times
    Dreamer(store, fake_llm()).run()                           # applies the removal
    store.add_note("written after the last dream")

    tl = timeline(store)
    kinds = [f["kind"] for f in tl["frames"]]
    assert kinds == ["dream", "dream", "now"]
    f1, f2, now = tl["frames"]
    assert bad.id in f1["written"] and f1["pre"][bad.id] == "unverified"
    assert f1["dream"][bad.id] == "wrong"
    fix = next(c for c in f1["changes"] if c["id"] == bad.id)["replaced_by"]
    assert f1["dream"][fix] == "verified"                      # the correction enters as verified
    assert f2["actions"][0]["action"] == "mark_wrong" and f2["pre"][good.id] == "wrong"
    assert f2["user_invalidated"] == [good.id]
    assert len(now["written"]) == 1 and not now["dream"]
    assert f1["memory_lines"] and f1["wiki_pages"] == 2
    st = _replay(tl)
    assert st == {n.id: n.status for n in store.load_notes()}  # the replay ends where memory is
    assert tl["reconciled"] == 0 and tl["approximate"] == 0


def test_timeline_old_reports_are_approximate_and_reconciled(store):
    from lmem.ui import timeline
    mt_moon_sessions(store)
    Dreamer(store, fake_llm()).run()
    rp = next((store.root / "dreams").glob("*.json"))
    r = json.loads(rp.read_text())
    for k in ("changes", "memory_before", "memory_after", "finished_t", "user_invalidated"):
        r.pop(k)                                               # what a 0.1 report looks like
    rp.write_text(json.dumps(r))
    tl = timeline(store)
    f = tl["frames"][0]
    assert f["approximate"] and f["counts_reported"]["wrong"] == 1 and f["memory_lines"] is None
    assert tl["reconciled"] >= 1
    assert _replay(tl) == {n.id: n.status for n in store.load_notes()}


def test_timeline_without_dreams(store):
    from lmem.ui import timeline
    assert timeline(store)["frames"] == []
    n = store.add_note("only a note")
    tl = timeline(store)
    assert [f["kind"] for f in tl["frames"]] == ["now"] and tl["frames"][0]["pre"] == {n.id: "unverified"}


def test_timeline_endpoint(ui):
    req, *_ = ui
    code, tl, _ = req("GET", "/api/p/demo/timeline")
    assert code == 200 and tl["frames"][0]["kind"] == "dream" and len(tl["order"]) == len(tl["notes"])
