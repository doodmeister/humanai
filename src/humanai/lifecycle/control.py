"""start / stop / off / on / status (SPEC 3, 3.1, 3.3). Stopping works from the registry alone: the
daemon's HTTP shutdown is only the graceful first step, never required."""
from __future__ import annotations

import os
import sys
import time

import psutil

from humanai.lifecycle import autostart, neo4j, procs, registry
from humanai.lifecycle.state import Mode, Refused, StartKind, guard, read_state, update_state
from humanai.settings import Layout, Settings

EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_BUSY = 0, 1, 3, 4


def start(s: Settings, layout: Layout, kind: StartKind = StartKind.EXPLICIT, say=print, daemon_too: bool = True,
          lock_wait: float = 0.0) -> int:
    """Neo4j (owned, or a validated external one), then the daemon. `serve` passes SERVE and runs the
    daemon itself in the foreground once this returns. `daemon_too=False` (`start --neo4j-only`) starts only
    Neo4j, for store maintenance and component tests that open the stores in-process. `lock_wait` > 0
    (on-demand start) waits for a concurrent starter instead of failing busy, then finds the stack running."""
    layout.ensure()
    try:
        with registry.lifecycle_lock(layout, lock_wait):
            guard(layout, kind)  # inside the lock so a concurrent `off` cannot race us
            live = registry.prune(layout)
            owned_neo = [e for e in live if e.role.startswith("neo4j")]
            daemon = [e for e in live if e.role == "daemon"]
            if (daemon or not daemon_too) and (owned_neo or (s.neo4j.mode != "owned" and daemon)):
                if kind in (StartKind.EXPLICIT, StartKind.SERVE):
                    say("start: already running (" + ", ".join(f"{e.role} pid {e.pid}" for e in daemon or owned_neo)
                        + "); nothing started")
                    return EXIT_FAIL
                return EXIT_OK
            if kind in (StartKind.EXPLICIT, StartKind.SERVE):
                update_state(layout, mode=Mode.ON.value)
            ready = 0.0
            if s.neo4j.mode == "owned" and owned_neo:
                say(f"neo4j: already running (owned pid {owned_neo[0].pid})")
            elif s.neo4j.mode == "owned":
                proc, warns = neo4j.launch(s, layout, say)
                for w in warns:
                    say(f"warning: {w}")
                try:
                    ready = neo4j.wait_ready(s, layout, proc)
                except neo4j.Neo4jError:
                    # register the server JVM(s) the bootloader spawned BEFORE killing it, or they are orphaned
                    neo4j.register_jvms(layout, proc, s.neo4j.bolt_port)
                    procs.force_kill(registry.alive(layout, "neo4j") + registry.alive(layout, "neo4j-jvm"))
                    registry.prune(layout)
                    raise
                neo4j.register_jvms(layout, proc, s.neo4j.bolt_port)
                say(f"neo4j: ready in {ready:.1f}s, authenticated, {neo4j.uri(s)} (owned pid {proc.pid})")
            else:
                ok, detail = neo4j.check_auth(s, layout)
                if not ok:
                    say(f"neo4j (external, not owned): not reachable: {detail}")
                    return EXIT_FAIL
                say(f"neo4j (external, not owned): {detail}")
            update_state(layout, last_start={"kind": kind.value, "at": time.time(), "neo4j_ready_seconds": round(ready, 2)})
            if kind is StartKind.SERVE or not daemon_too:
                return EXIT_OK
            pid, secs = launch_daemon(s, layout)
            say(f"daemon: ready in {secs:.1f}s (pid {pid}, loopback, authenticated)")
            return EXIT_OK
    except Refused as e:
        say(f"refused: {e}")
        return EXIT_REFUSED
    except registry.LockBusy as e:
        say(f"start: {e}; try again shortly")
        return EXIT_BUSY
    except (neo4j.Neo4jError, DaemonStartError) as e:
        say(f"start failed: {e}")
        return EXIT_FAIL


class DaemonStartError(Exception):
    pass


def launch_daemon(s: Settings, layout: Layout) -> tuple[int, float]:
    """Detached daemon (hidden console, breakaway from the caller's job where allowed), registered
    before it is waited on. Returns (daemon pid, seconds to ready)."""
    from humanai.daemon.client import ApiCallError, DaemonDown, call

    log = layout.logs / "daemon.log"
    procs.rotate_log(log, s.paths.log_keep_files)
    argv = [sys.executable, "-m", "humanai", "--root", str(layout.root), "serve", "--spawned"]
    t0 = time.monotonic()
    proc, _warns = procs.launch_detached_console(argv, layout.root, dict(os.environ, PYTHONIOENCODING="utf-8"), log)
    # Windows: a venv python.exe is a redirector whose child is the real daemon, which registers itself as `daemon`.
    # Linux: the launched process is the daemon, so it is registered as that (it skips a PID already listed).
    role, how = ("daemon-launcher", "wait") if procs.WIN else ("daemon", "http")
    registry.add(layout, registry.owned_from(psutil.Process(proc.pid), role, stop=how, argv0="humanai serve"))
    while True:
        try:
            st = call(layout, "GET", "/v1/status", timeout=2)
            return st["pid"], time.monotonic() - t0
        except (DaemonDown, ApiCallError, KeyError):
            pass
        if proc.poll() is not None:
            registry.prune(layout)
            raise DaemonStartError(f"daemon exited with {proc.returncode} before ready; log {log}:\n{_tail(log)}")
        if time.monotonic() - t0 > s.daemon.ready_timeout_seconds:
            procs.force_kill(registry.alive(layout, "daemon"))
            registry.prune(layout)
            raise DaemonStartError(f"daemon not ready after {s.daemon.ready_timeout_seconds}s; log {log}:\n{_tail(log)}")
        time.sleep(0.2)


def _tail(path, lines: int = 20) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def shutdown(s: Settings, layout: Layout, timeout: float, say=print, exclude_pids: set[int] = frozenset()) -> dict:
    """Daemon first (it drains and closes its store handles), then Neo4j and children. Graceful first
    (HTTP shutdown request for the daemon, console control event for Neo4j, terminate for children),
    forced only after `timeout`. Only registry entries whose PID+start time still match are touched."""
    entries = [e for e in registry.prune(layout) if e.pid not in exclude_pids]
    report = {"stopped": [], "graceful": [], "forced": [], "remaining": [], "events": [],
              "mem_released_mb": round(sum(_rss(p) for e in entries if (p := e.process())) / 2**20, 1),
              "ports": sorted({pt for e in entries for pt in e.ports})}
    reason = read_state(layout).get("last_shutdown_reason", "stop")
    daemons = [e for e in entries if e.role.startswith("daemon")]
    for phase in (daemons, [e for e in entries if e not in daemons]):
        procs_by_pid = {e.pid: p for e in phase if (p := e.process())}
        for e in phase:
            if e.stop == "http":
                report["events"].append(f"{e.role} pid {e.pid}: {_http_stop(s, layout, reason)}")
            elif e.stop == "console_ctrl":
                ok, detail = procs.send_console_interrupt(e.pid, s.lifecycle.ctrl_event_timeout_seconds)
                report["events"].append(f"{e.role} pid {e.pid}: {detail}")
            elif e.stop == "terminate" and e.role != "neo4j-jvm" and (p := procs_by_pid.get(e.pid)):
                try:  # JVMs stop with their console; `wait` entries (daemon launcher) exit with their child
                    p.terminate()
                except psutil.Error:
                    pass
        _, alive = psutil.wait_procs(list(procs_by_pid.values()), timeout=timeout)
        still = {p.pid for p in alive}
        report["graceful"] += [f"{e.role}:{e.pid}" for e in phase if e.pid not in still]
        if still:
            survivors = procs.force_kill([e for e in phase if e.pid in still])
            report["forced"] += [f"{e.role}:{e.pid}" for e in phase if e.pid in still and e not in survivors]
            report["remaining"] += [f"{e.role}:{e.pid}" for e in survivors]
    report["stopped"] = report["graceful"] + report["forced"]
    registry.prune(layout)
    report["listening_ports"] = listening_on(report["ports"])
    return report


def _http_stop(s: Settings, layout: Layout, reason: str) -> str:
    from humanai.daemon.client import ApiCallError, DaemonDown, call
    try:
        call(layout, "POST", "/v1/shutdown", {"reason": reason}, timeout=s.daemon.http_stop_timeout_seconds)
        return f"graceful shutdown requested (reason {reason})"
    except (DaemonDown, ApiCallError, OSError) as e:
        return f"graceful request failed ({e}); forced stop follows the timeout"


def listening_on(ports: list[int]) -> list[int]:
    return sorted({c.laddr.port for c in psutil.net_connections(kind="inet")
                   if c.status == psutil.CONN_LISTEN and c.laddr.port in ports})


def _rss(p: psutil.Process) -> int:
    try:
        return p.memory_info().rss
    except psutil.Error:
        return 0


def _print_report(r: dict, say) -> None:
    for ev in r["events"]:
        say(f"  graceful stop request: {ev}")
    say(f"  stopped gracefully: {', '.join(r['graceful']) or '-'}")
    say(f"  force-terminated after timeout: {', '.join(r['forced']) or '-'}")
    say(f"  memory released: {r['mem_released_mb']} MB")
    say(f"owned processes remaining: {len(r['remaining'])}{' (' + ', '.join(r['remaining']) + ')' if r['remaining'] else ''}")
    say(f"owned ports listening: {len(r['listening_ports'])}{' ' + str(r['listening_ports']) if r['listening_ports'] else ''}")


def stop(s: Settings, layout: Layout, say=print) -> int:
    layout.ensure()
    try:
        with registry.lifecycle_lock(layout, s.lifecycle.lock_wait_seconds):
            update_state(layout, mode=Mode.STOPPED.value, last_shutdown_reason="stop", last_shutdown_at=time.time())  # persist first
            r = shutdown(s, layout, s.lifecycle.stop_timeout_seconds, say)
    except registry.LockBusy as e:
        say(f"stop: {e}")
        return EXIT_BUSY
    say("stop: state is now `stopped`; on-demand, login and scheduled starts refuse until `humanai start`")
    _print_report(r, say)
    return EXIT_OK if not r["remaining"] and not r["listening_ports"] else EXIT_FAIL


def off(s: Settings, layout: Layout, say=print) -> int:
    """Kill switch. Never needs the daemon; proceeds even if the lock is held by a hung operation."""
    layout.ensure()
    name = autostart.entry_name(s, layout)

    def _do() -> dict:
        prev_mode = read_state(layout)["mode"]
        changes = {"mode": Mode.OFF.value, "last_shutdown_reason": "off", "last_shutdown_at": time.time()}
        if prev_mode != Mode.OFF.value:  # remember prior mode and login entry only on the first `off`
            changes["mode_before_off"] = prev_mode
            st = autostart.status(name)
            changes["autostart_prev"] = st
            if st == "enabled":
                autostart.disable(name)
                say(f"off: login-startup entry {name!r} disabled (kept, previous state remembered)")
        update_state(layout, **changes)
        return shutdown(s, layout, s.lifecycle.off_timeout_seconds, say)

    try:
        with registry.lifecycle_lock(layout, s.lifecycle.lock_wait_seconds):
            r = _do()
    except registry.LockBusy:
        say("off: lifecycle lock busy (hung operation?); proceeding anyway")
        r = _do()
    say("off: state is now `off`; nothing starts until `humanai on`")
    _print_report(r, say)
    return EXIT_OK if not r["remaining"] and not r["listening_ports"] else EXIT_FAIL


def on(s: Settings, layout: Layout, start_after: bool = False, say=print) -> int:
    """Undo `off` only: restore the prior mode (a pre-off `stopped` stays stopped) and login entry."""
    layout.ensure()
    st = read_state(layout)
    name = autostart.entry_name(s, layout)
    if st["mode"] == Mode.OFF.value:
        if st.get("autostart_prev") == "enabled" and autostart.status(name) == "disabled":
            autostart.enable(name)
            say(f"on: login-startup entry {name!r} re-enabled")
        st = update_state(layout, mode=st.get("mode_before_off") or Mode.ON.value, autostart_prev=None, mode_before_off=None)
    say(f"on: state is now `{st['mode']}`" + (" (run `humanai start` to clear it)" if st["mode"] == Mode.STOPPED.value else ""))
    return start(s, layout, StartKind.EXPLICIT, say) if start_after else EXIT_OK


def status(s: Settings, layout: Layout, say=print) -> int:
    st = read_state(layout)
    say(f"root: {layout.root}")
    say(f"state: {st['mode']}  last shutdown: {st.get('last_shutdown_reason', '-')}  last start: {st.get('last_start', '-')}")
    say(f"login startup: {autostart.status(autostart.entry_name(s, layout))}")
    live = registry.prune(layout)
    if not live:
        say("owned processes: none")
    for e in live:
        p = e.process()
        if not p:
            continue
        try:
            cpu = p.cpu_percent(interval=0.2)
            say(f"  {e.role:10} pid {e.pid:<7} cpu {cpu:5.1f}%  rss {_rss(p) / 2**20:7.1f} MB  ports {e.ports}")
        except psutil.Error:
            pass
    return EXIT_OK
