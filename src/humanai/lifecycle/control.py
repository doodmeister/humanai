"""start / stop / off / on / status (SPEC 3, 3.1, 3.3). Works from the registry alone: no daemon needed."""
from __future__ import annotations

import time

import psutil

from humanai.lifecycle import autostart, neo4j, procs, registry
from humanai.lifecycle.state import Mode, Refused, StartKind, guard, read_state, update_state
from humanai.settings import Layout, Settings

EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_BUSY = 0, 1, 3, 4


def start(s: Settings, layout: Layout, kind: StartKind = StartKind.EXPLICIT, say=print) -> int:
    layout.ensure()
    try:
        with registry.lifecycle_lock(layout):
            guard(layout, kind)  # inside the lock so a concurrent `off` cannot race us
            live = registry.prune(layout)
            if any(e.role.startswith("neo4j") for e in live):
                if kind in (StartKind.EXPLICIT, StartKind.SERVE):
                    say("start: already running (owned Neo4j pid " + ", ".join(str(e.pid) for e in live if e.role == "neo4j")
                        + "); nothing started")
                    return EXIT_FAIL
                return EXIT_OK
            if kind in (StartKind.EXPLICIT, StartKind.SERVE):
                update_state(layout, mode=Mode.ON.value)
            ready = 0.0
            if s.neo4j.mode == "owned":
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
            say("daemon: not built yet (WP-07); only Neo4j was started")
            update_state(layout, last_start={"kind": kind.value, "at": time.time(), "neo4j_ready_seconds": round(ready, 2)})
            return EXIT_OK
    except Refused as e:
        say(f"refused: {e}")
        return EXIT_REFUSED
    except registry.LockBusy as e:
        say(f"start: {e}; try again shortly")
        return EXIT_BUSY
    except neo4j.Neo4jError as e:
        say(f"start failed: {e}")
        return EXIT_FAIL


def shutdown(s: Settings, layout: Layout, timeout: float, say=print) -> dict:
    """Graceful first (console control event for Neo4j, terminate for children), forced only after
    `timeout`. Only registry entries whose PID+start time still match are touched."""
    entries = registry.prune(layout)
    procs_by_pid = {e.pid: p for e in entries if (p := e.process())}
    mem = sum(_rss(p) for p in procs_by_pid.values())
    report = {"stopped": [], "graceful": [], "forced": [], "remaining": [], "events": [],
              "mem_released_mb": round(mem / 2**20, 1), "ports": sorted({pt for e in entries for pt in e.ports})}
    for e in entries:
        if e.stop == "console_ctrl":
            ok, detail = procs.send_console_interrupt(e.pid, s.lifecycle.ctrl_event_timeout_seconds)
            report["events"].append(f"{e.role} pid {e.pid}: {detail}")
        elif e.role != "neo4j-jvm" and (p := procs_by_pid.get(e.pid)):  # JVMs stop with their console
            try:
                p.terminate()
            except psutil.Error:
                pass
    _, alive = psutil.wait_procs(list(procs_by_pid.values()), timeout=timeout)
    still = {p.pid for p in alive}
    gone = [e for e in entries if e.pid not in still]
    report["graceful"] = [f"{e.role}:{e.pid}" for e in gone]
    if still:
        survivors = procs.force_kill([e for e in entries if e.pid in still])
        report["forced"] = [f"{e.role}:{e.pid}" for e in entries if e.pid in still and e not in survivors]
        report["remaining"] = [f"{e.role}:{e.pid}" for e in survivors]
    report["stopped"] = report["graceful"] + report["forced"]
    registry.prune(layout)
    report["listening_ports"] = listening_on(report["ports"])
    return report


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
            update_state(layout, mode=Mode.STOPPED.value, last_shutdown_reason="stop")  # persist first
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
        changes = {"mode": Mode.OFF.value, "last_shutdown_reason": "off"}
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
