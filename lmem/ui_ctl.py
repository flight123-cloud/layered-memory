"""Run `lmem ui` in the foreground, or start/stop/inspect it as a background process.

State lives in $LMEM_HOME/ui.json ({pid, port, listen}); the log in $LMEM_HOME/ui.log.
In a container, run it in the foreground (`lmem ui run --listen 0.0.0.0`) and let the container
runtime start and stop it."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from .store import lmem_home


def _state_path(home: Path) -> Path:
    return home / "ui.json"


def _read_state(home: Path) -> dict | None:
    try:
        st = json.loads(_state_path(home).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return st if _is_ui_process(int(st.get("pid", 0))) else None


def _is_ui_process(pid: int) -> bool:
    """True if pid is alive and is an lmem ui (not a reused pid of something else)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        try:
            cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                                 timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return True
    return "lmem" in cmd and " ui" in cmd


def _healthy(port: int, timeout: float = 1.0) -> bool:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/health", headers={"Host": f"127.0.0.1:{port}"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except OSError:
        return False


def run(args, default_project: str | None) -> int:
    if os.environ.get("LMEM_UI_BACKGROUND"):
        print(f"lmem ui: starting (pid {os.getpid()})", file=sys.stderr, flush=True)
    from .ui import make_server, ui_token
    home = lmem_home(args.home)
    st = _read_state(home)
    if st and int(st["pid"]) != os.getpid():  # in a container we are PID 1 on every start
        print("lmem ui is already running (lmem ui status); stop it first.", file=sys.stderr)
        return 1
    token = ui_token(home, rotate=args.new_token)
    srv, url = make_server(args.listen, args.port, home=args.home, default_project=default_project, token=token)
    home.mkdir(parents=True, exist_ok=True)
    _state_path(home).write_text(json.dumps({"pid": os.getpid(), "port": srv.server_address[1],
                                             "listen": args.listen}), encoding="utf-8")
    if args.listen not in ("127.0.0.1", "localhost"):
        print(f"lmem ui: listening on {args.listen}. Only do this in a container whose port is published to "
              f"127.0.0.1 on the host; the page still only answers to local host names.", file=sys.stderr)
    print(f"lmem ui: {url}\n(keep this link private: it logs you in. `lmem ui url` prints it again; "
          f"`lmem ui --new-token` replaces it. Ctrl-C to stop)", file=sys.stderr, flush=True)
    if not args.no_open:
        import webbrowser
        webbrowser.open(url)

    def bye(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, bye)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        try:
            if json.loads(_state_path(home).read_text()).get("pid") == os.getpid():
                _state_path(home).unlink()
        except (OSError, json.JSONDecodeError):
            pass
    return 0


def start(args) -> int:
    home = lmem_home(args.home)
    st = _read_state(home)
    if st:
        print(f"already running (pid {st['pid']}, port {st['port']})")
        return 0
    # -X faulthandler: if it hangs, SIGABRT makes it write every thread's stack to the log.
    cmd = [sys.executable, "-X", "faulthandler", "-m", "lmem"]
    if args.home:
        cmd += ["--home", args.home]
    if args.project:
        cmd += ["--project", args.project]
    cmd += ["ui", "run", "--no-open", "--port", str(args.port), "--listen", args.listen]
    if args.new_token:
        cmd.append("--new-token")
    home.mkdir(parents=True, exist_ok=True)
    with (home / "ui.log").open("a") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True, env={**os.environ, "LMEM_UI_BACKGROUND": "1"})
    deadline = time.monotonic() + 20  # cold Python start-up can be slow (CI runners, small servers)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break  # it exited: no point waiting
        if _healthy(args.port, 0.5) and _read_state(home):
            print(f"started on port {args.port}\n{_url(home, args.port)}")
            return 0
        time.sleep(0.2)
    if proc.poll() is None:
        why = "it is still running but does not answer; stack dump follows"
        try:
            os.kill(proc.pid, signal.SIGABRT)
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
    else:
        why = f"it exited with code {proc.returncode}"
    try:
        tail = "".join((home / "ui.log").read_text(errors="replace").splitlines(keepends=True)[-40:])
    except OSError:
        tail = ""
    print(f"lmem ui did not come up: {why} (log: {home / 'ui.log'}):\n{tail}", file=sys.stderr)
    return 1


def stop(args) -> int:
    home = lmem_home(args.home)
    st = _read_state(home)
    if not st:
        print("not running")
        return 0
    os.kill(int(st["pid"]), signal.SIGTERM)
    for _ in range(50):
        if not _is_ui_process(int(st["pid"])):
            print("stopped")
            return 0
        time.sleep(0.1)
    print(f"pid {st['pid']} did not stop", file=sys.stderr)
    return 1


def status(args) -> int:
    home = lmem_home(args.home)
    st = _read_state(home)
    if not st:
        print("not running")
        return 3
    up = _healthy(int(st["port"]))
    print(json.dumps({**st, "healthy": up}))
    return 0 if up else 1


def _url(home: Path, port: int) -> str:
    from .ui import login_url, ui_token
    return login_url(ui_token(home), port)


def url(args) -> int:
    home = lmem_home(args.home)
    st = _read_state(home)
    print(_url(home, int(st["port"]) if st else args.port))
    return 0
