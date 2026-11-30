"""Thin HTTP client of the daemon (stdlib only, so CLI clients start fast and never open stores)."""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

from humanai.lifecycle import registry, secrets
from humanai.settings import Layout, Settings


class DaemonDown(Exception):
    pass


class ApiCallError(Exception):
    def __init__(self, status: int, body: dict):
        err = body.get("error", {})
        super().__init__(f"{err.get('code', status)}: {err.get('message', body)}")
        self.status, self.body, self.code = status, body, err.get("code")


def endpoint(layout: Layout) -> dict:
    """daemon.json of a live, registered daemon, else DaemonDown."""
    meta = secrets.read(layout.daemon_file)
    pid = meta.get("pid")
    if not pid or meta.get("clean_exit") or not any(e.pid == pid for e in registry.alive(layout, "daemon")):
        raise DaemonDown("daemon is not running; run `humanai start`")
    return meta


def cli_token(s: Settings, layout: Layout) -> str:
    from humanai.auth import ProfileStore
    store = ProfileStore(s, layout)
    return store.read_token(str(store.cli_profile().profile_id))


def call(layout: Layout, method: str, path: str, body: dict | None = None, token: str | None = None,
         timeout: float = 30, meta: dict | None = None) -> dict:
    meta = meta or endpoint(layout)
    host = meta["host"] if ":" not in meta["host"] else f"[{meta['host']}]"
    req = urllib.request.Request(f"http://{host}:{meta['port']}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token or meta['control_token']}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read() or b"{}")
        except ValueError:
            payload = {}
        raise ApiCallError(e.code, payload) from None
    except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
        raise DaemonDown(f"daemon not reachable at {host}:{meta['port']}: {e}") from None


# ---------------- on-demand start (SPEC 3.3), shared by the MCP bridge and CLI commands ----------------

class StartRefused(Exception):
    """The daemon is not reachable and was not (or not yet) started; carries the SPEC 9 error fields."""

    def __init__(self, code: str, message: str, retryable: bool = False, details: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.retryable, self.details = code, message, retryable, details or {}

    def envelope(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "retryable": self.retryable,
                          "details": self.details}}


_start_lock = threading.Lock()
_starter: threading.Thread | None = None


def refuse_if_disabled(layout: Layout) -> None:
    from humanai.lifecycle.state import Mode, read_state
    mode = read_state(layout)["mode"]
    if mode == Mode.OFF.value:
        raise StartRefused("disabled", "HumanAI is off; nothing starts. Run `humanai on --start`.", False,
                           {"state": mode, "command": "humanai on --start"})
    if mode == Mode.STOPPED.value:
        raise StartRefused("disabled", "HumanAI was stopped; on-demand start is disabled. Run `humanai start`.",
                           False, {"state": mode, "command": "humanai start"})


def ensure_daemon(s: Settings, layout: Layout, say=lambda _m: None) -> dict:
    """Endpoint of the running daemon, starting the stack on demand if allowed. One start per process
    (single flight) and, across processes, one start under the lifecycle lock; the caller waits at most
    `on_demand_wait_seconds`, after which the start keeps going and the caller gets `starting: true`."""
    global _starter
    refuse_if_disabled(layout)
    try:
        return endpoint(layout)
    except DaemonDown:
        pass
    cmd = {"command": "humanai start"}
    if not s.lifecycle.on_demand_start:
        raise StartRefused("unavailable", "the daemon is not running and on-demand start is disabled; "
                           "run `humanai start`", False, cmd)
    from humanai.lifecycle import procs
    if why := procs.breakaway_blocked():
        raise StartRefused("unavailable", f"cannot start on demand: {why}; run `humanai start`", False, cmd)
    wait = s.lifecycle.on_demand_wait_seconds
    deadline = time.monotonic() + wait
    with _start_lock:
        if _starter is None or not _starter.is_alive():
            _starter = threading.Thread(target=_start, args=(s, layout, wait, say), name="on-demand-start")
            _starter.start()  # not a daemon thread: an exiting caller still lets the start finish
        t = _starter
    t.join(max(0.0, deadline - time.monotonic()))
    if t.is_alive():
        raise StartRefused("unavailable", f"the stack is still starting after {wait:g}s; retry shortly", True,
                           {"starting": True})
    rc = getattr(t, "rc", None)
    try:
        return endpoint(layout)
    except DaemonDown:
        pass
    from humanai.lifecycle.control import EXIT_BUSY, EXIT_REFUSED
    if rc == EXIT_REFUSED:
        refuse_if_disabled(layout)
    if rc == EXIT_BUSY:  # another process is still starting (or stopping) the stack
        raise StartRefused("unavailable", "another process is starting the stack; retry shortly", True,
                           {"starting": True})
    raise StartRefused("unavailable", f"on-demand start failed (exit {rc}): {getattr(t, 'detail', '')}".strip(),
                       True, {**cmd, "starting": False})


def _start(s: Settings, layout: Layout, wait: float, say) -> None:
    from humanai.lifecycle import control
    from humanai.lifecycle.state import StartKind
    t = threading.current_thread()
    lines: list[str] = []

    def log(m: str) -> None:
        lines.append(m)
        say(f"on-demand start: {m}")
    try:
        t.rc = control.start(s, layout, StartKind.ON_DEMAND, say=log, lock_wait=wait)
    except Exception as e:  # reported to the waiting caller, never swallowed
        t.rc, lines = control.EXIT_FAIL, lines + [f"{type(e).__name__}: {e}"]
    t.detail = " | ".join(lines[-3:])


def call_starting(s: Settings, layout: Layout, method: str, path: str, body: dict | None, token: str,
                  timeout: float, say=lambda _m: None) -> dict:
    """`call`, starting the stack first when no daemon is registered (never while stopped/off). A daemon
    that is registered but slow or unreachable is reported, not restarted, so a request is never sent twice."""
    refuse_if_disabled(layout)
    meta = ensure_daemon(s, layout, say)
    return call(layout, method, path, body, token=token, timeout=timeout, meta=meta)
