"""Which host session is this process serving?

Claude Code gives hooks the session id (and transcript path) on stdin, but its MCP servers get
neither, and several sessions on one project can run at once. Hooks and MCP servers are both
descendants of the same Claude Code process, so the SessionStart/Stop hooks register their
nearest ancestor processes under the session, and the MCP server looks up its own ancestors,
nearest first. The nearest shared ancestor is that session's Claude Code process, so concurrent
sessions do not mix, and a /clear (new session id, same process) simply re-registers.
"""

from __future__ import annotations

import json
import os
import subprocess
import time

from .store import Store

REGISTER_DEPTH = 4   # hook -> shell -> claude (-> wrapper); enough to reach the host process


def ancestors(pid: int | None = None, depth: int = 12) -> list[int]:
    """Parent, grandparent, ... of `pid` (default: this process), nearest first, excluding pid 1."""
    out: list[int] = []
    cur = os.getpid() if pid is None else pid
    for _ in range(depth):
        parent = _ppid(cur)
        if not parent or parent <= 1 or parent in out:
            break
        out.append(parent)
        cur = parent
    return out


def _ppid(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return int(f.read().rsplit(")", 1)[1].split()[1])   # comm may contain spaces/parens
    except (OSError, ValueError, IndexError):
        pass
    try:  # macOS / BSD
        r = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _path(store: Store):
    return store.root / "sessions.json"


def _load(store: Store) -> dict:
    try:
        return json.loads(_path(store).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def register(store: Store, session_id: str, transcript_path: str = "") -> None:
    """Called from a hook: map this hook's nearest ancestors to the session."""
    entry = {"session_id": session_id, "transcript_path": transcript_path, "ts": time.time()}
    with store._lock:
        reg = {k: v for k, v in _load(store).items() if k.isdigit() and _alive(int(k))}
        for pid in ancestors()[:REGISTER_DEPTH]:
            reg[str(pid)] = entry
        p = _path(store)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(reg), encoding="utf-8")
        os.replace(tmp, p)


def lookup(store: Store) -> dict | None:
    """Called from the MCP server: the session registered by our nearest ancestor, if any."""
    reg = _load(store)
    for pid in ancestors():
        hit = reg.get(str(pid))
        if hit and hit.get("session_id"):
            return hit
    return None
