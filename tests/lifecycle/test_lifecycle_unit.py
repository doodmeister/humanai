"""Unit tests for WP-01 building blocks (no Neo4j)."""
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import psutil
import pydantic
import pytest

from humanai import cli
from humanai.lifecycle import autostart, control, neo4j, procs, registry, secrets, state
from humanai.lifecycle.state import Mode, Refused, StartKind, guard, read_state, update_state
from humanai.settings import load

pytestmark = pytest.mark.unit


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "root ü 漢"
    r.mkdir()
    return r


def write_settings(root: Path, text: str) -> None:
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "settings.toml").write_text(text, encoding="utf-8")


def test_settings_defaults_and_override(root):
    s, layout = load(root)
    assert s.lifecycle.off_timeout_seconds == 30 and s.lifecycle.on_demand_wait_seconds == 45
    assert s.lifecycle.idle_hold_horizon_minutes == 15 and s.lifecycle.idle_shutdown_minutes == 0
    write_settings(root, "[neo4j]\nbolt_port = 12345\n")
    s2, _ = load(root)
    assert s2.neo4j.bolt_port == 12345 and s2.neo4j.version == s.neo4j.version
    assert layout.secrets_file == root / "config" / "secrets.json"


def test_settings_reject_unknown_key_and_version(root):
    write_settings(root, "[neo4j]\nbolt_prot = 1\n")
    with pytest.raises(pydantic.ValidationError):
        load(root)
    write_settings(root, "settings_version = 99\n")
    with pytest.raises(ValueError, match="settings_version"):
        load(root)


@pytest.mark.parametrize("mode,kind,allowed", [
    (Mode.ON, StartKind.EXPLICIT, True), (Mode.ON, StartKind.LOGIN, True), (Mode.ON, StartKind.ON_DEMAND, True),
    (Mode.STOPPED, StartKind.EXPLICIT, True), (Mode.STOPPED, StartKind.SERVE, True),
    (Mode.STOPPED, StartKind.LOGIN, False), (Mode.STOPPED, StartKind.ON_DEMAND, False),
    (Mode.STOPPED, StartKind.SCHEDULED, False),
    (Mode.OFF, StartKind.EXPLICIT, False), (Mode.OFF, StartKind.SERVE, False), (Mode.OFF, StartKind.LOGIN, False),
    (Mode.OFF, StartKind.ON_DEMAND, False), (Mode.OFF, StartKind.SCHEDULED, False),
])
def test_guard_matrix(root, mode, kind, allowed):
    _, layout = load(root)
    update_state(layout, mode=mode.value)
    if allowed:
        guard(layout, kind)
    else:
        with pytest.raises(Refused) as e:
            guard(layout, kind)
        assert e.value.code == "disabled"
        assert e.value.command == ("humanai on" if mode is Mode.OFF else "humanai start")


@pytest.mark.parametrize("before", [Mode.ON, Mode.STOPPED])
def test_on_restores_mode_before_off(root, before):
    from humanai.lifecycle import control
    s, layout = load(root)
    update_state(layout, mode=before.value)
    assert control.off(s, layout, say=lambda *_: None) == 0
    assert control.on(s, layout, say=lambda *_: None) == 0
    assert read_state(layout)["mode"] == before.value
    assert control.on(s, layout, say=lambda *_: None) == 0  # `on` when not off changes nothing
    assert read_state(layout)["mode"] == before.value


def test_registry_requires_matching_start_time(root):
    _, layout = load(root)
    me = psutil.Process()
    good = registry.owned_from(me, "child")
    reused = registry.Owned(role="child", pid=me.pid, create_time=me.create_time() - 100)
    registry.save(layout, [good, reused])
    assert good.process() is not None and reused.process() is None
    assert [e.create_time for e in registry.prune(layout)] == [good.create_time]


@pytest.mark.parametrize("ignore_sigterm", [False, pytest.param(True, marks=pytest.mark.skipif(
    sys.platform == "win32", reason="Windows has no SIGTERM to ignore"))])
def test_off_counts_a_child_its_parent_has_not_reaped_as_stopped(root, ignore_sigterm):
    """On Linux an exited process stays a zombie until its parent reaps it. This test is that parent and does not
    reap before `off` returns; `off` must not wait for the timeout and then report the child as remaining."""
    write_settings(root, "[lifecycle]\noff_timeout_seconds = 3\n")
    _, layout = load(root)
    code = ("import signal, time; " + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_sigterm else "")
            + "print('up', flush=True); time.sleep(600)")
    job = procs.ChildJob()  # keep the reference: on Windows the job closes, and kills the child, when it is collected
    child = job.spawn(layout, [sys.executable, "-c", code], stdout=subprocess.PIPE)
    try:
        assert child.stdout.readline().strip() == b"up"
        r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), "off"], capture_output=True,
                           timeout=60, encoding="utf-8", errors="replace")
        assert r.returncode == 0 and "owned processes remaining: 0" in r.stdout, r.stdout + r.stderr
        how = "force-terminated after timeout" if ignore_sigterm else "stopped gracefully"
        assert f"{how}: child:{child.pid}" in r.stdout, r.stdout
        assert child.poll() is not None and not registry.alive(layout)
    finally:
        child.kill()
        child.wait(timeout=10)
        child.stdout.close()


def test_lock_is_exclusive_across_processes(root):
    _, layout = load(root)
    code = ("import sys; from pathlib import Path; from humanai.settings import load; from humanai.lifecycle import registry\n"
            "_, l = load(Path(sys.argv[1]))\n"
            "try:\n    with registry.lifecycle_lock(l): print('got')\n"
            "except registry.LockBusy: print('busy')\n")
    with registry.lifecycle_lock(layout):
        out = subprocess.run([sys.executable, "-c", code, str(root)], capture_output=True, text=True, timeout=60).stdout
    assert out.strip() == "busy"
    out = subprocess.run([sys.executable, "-c", code, str(root)], capture_output=True, text=True, timeout=60).stdout
    assert out.strip() == "got"  # released (also released by the OS if a holder dies)


def test_java_safe_path(tmp_path):
    assert procs.java_safe_path(tmp_path) == tmp_path if str(tmp_path).isascii() else True
    uni = tmp_path / "ü 漢"
    uni.mkdir()
    safe = procs.java_safe_path(uni)
    assert safe is None or (str(safe).isascii() and os.path.samefile(safe, uni))


def test_neo4j_paths_fall_back_to_ascii_root(root, tmp_path):
    fb = tmp_path / "ascii-fallback"
    write_settings(root, f"[paths]\nascii_fallback_root = '{fb.as_posix()}'\n")
    s, layout = load(root)
    p = neo4j.resolve_paths(s, layout, safe=lambda q: q if str(q).isascii() else None)
    assert p.fallback and all(str(x).isascii() and str(x).startswith(str(fb)) for x in (p.home, p.conf, p.data, p.logs, p.run))
    assert "decisions.md" in p.note
    ok, detail = secrets.user_only(next(fb.iterdir()))
    assert ok, detail


def test_hardening_is_local_only(root):
    s, layout = load(root)
    h = neo4j.hardening(s, neo4j.resolve_paths(s, layout))
    assert h["server.default_listen_address"] == "127.0.0.1"
    assert h["server.bolt.listen_address"] == f"127.0.0.1:{s.neo4j.bolt_port}"
    for k in ("server.http.enabled", "server.https.enabled", "dbms.routing.enabled", "dbms.usage_report.enabled",
              "dbms.fleet_manager.enabled", "server.fleet_discovery.enabled"):
        assert h[k] == "false", k


def test_loopback_classification():
    assert neo4j._loopback("127.0.0.1") and neo4j._loopback("::1") and neo4j._loopback("::ffff:127.0.0.1")
    assert not neo4j._loopback("192.168.1.5") and not neo4j._loopback("0.0.0.0")


def test_network_report_names_an_ipv4_mapped_listener_by_its_ipv4_address():
    """With IPv6 enabled, Linux lists Java's 127.0.0.1 listener as ::ffff:127.0.0.1 (decisions.md #71)."""
    import socket
    try:
        sock = socket.socket(socket.AF_INET6)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.bind(("::ffff:127.0.0.1", 0))
    except OSError as e:
        pytest.skip(f"no IPv6 here: {e}")
    with sock:
        sock.listen()
        listening, bad = neo4j.network_report([registry.owned_from(psutil.Process(), "neo4j")])
        assert f"127.0.0.1:{sock.getsockname()[1]}" in listening and not bad, (listening, bad)


def test_secrets_user_only(root):
    f = root / "config" / "secrets.json"
    secrets.write(f, {"k": "v"})
    ok, detail = secrets.user_only(f)
    assert ok, detail
    assert secrets.read(f) == {"k": "v"}


def test_autostart_disable_keeps_entry(root):
    name = f"HumanAILocal-test-{uuid.uuid4().hex[:8]}"
    try:
        assert autostart.status(name) == "absent"
        autostart.install(name, [sys.executable, "-m", "humanai", "--root", str(root), "start", "--login"])
        assert autostart.status(name) == "enabled"
        autostart.disable(name)
        assert autostart.status(name) == "disabled"
        autostart.enable(name)
        assert autostart.status(name) == "enabled"
    finally:
        autostart.remove(name)
    assert autostart.status(name) == "absent"


@pytest.mark.parametrize("arg,written", [
    ("/opt/py/bin/python3", "/opt/py/bin/python3"),
    ("--root", "--root"),
    ("/home/me/my data ü", '"/home/me/my data ü"'),
    ("it's", '"it\'s"'),
    ("100%", "100%%"),
    ('a"b', r'"a\\"b"'),
    ("a$b", r'"a\\$b"'),
    ("a`b", r'"a\\`b"'),
    ("a\\b", r'"a\\\\b"'),
    ("", '""'),
])
def test_desktop_exec_uses_desktop_entry_quoting(tmp_path, monkeypatch, arg, written):
    """Desktop Entry spec, Exec key: only double quotes quote; \" ` $ \\ are backslash-escaped inside them, and the
    string-value rule then doubles every backslash; a literal % is %%."""
    monkeypatch.setattr(autostart, "WIN", False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    autostart.install("entry", ["cmd", arg])
    lines = (tmp_path / "autostart" / "entry.desktop").read_text(encoding="utf-8").splitlines()
    assert f"Exec=cmd {written}" in lines


def test_help_and_remediation_name_this_platforms_paths(tmp_path, capsys):
    script, data = ((r"scripts\bootstrap.ps1", r"%LOCALAPPDATA%\HumanAILocal") if sys.platform == "win32"
                    else ("sh scripts/bootstrap.sh", "$XDG_DATA_HOME/humanai"))
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert data in " ".join(capsys.readouterr().out.split())
    assert cli.main(["--root", str(tmp_path), "doctor"]) == 1  # nothing installed
    out = capsys.readouterr().out
    assert out.count(f"run {script}") == 3, out  # Neo4j, its config, secrets
    s, layout = load(tmp_path)
    if neo4j.find_java(s):
        with pytest.raises(neo4j.Neo4jError, match=re.escape(f"run {script}")):
            neo4j.launch(s, layout)


def test_rotate_log_bounded(tmp_path):
    log = tmp_path / "x.log"
    for i in range(6):
        log.write_text(str(i))
        procs.rotate_log(log, keep=3)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["x.log.1", "x.log.2", "x.log.3"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing violation")
def test_atomic_write_waits_out_a_briefly_held_target(tmp_path, monkeypatch):
    """Incident (decisions.md #62): os.replace failed with WinError 5 while another process held registry.json."""
    import json
    import threading
    import time

    path = tmp_path / "registry.json"
    state.write_json_atomic(path, {"v": 1})
    held = open(path, encoding="utf-8")  # no FILE_SHARE_DELETE: a replace now raises PermissionError
    threading.Timer(0.3, held.close).start()
    state.write_json_atomic(path, {"v": 2})  # retries until the holder lets go
    assert json.loads(path.read_text(encoding="utf-8")) == {"v": 2}
    monkeypatch.setattr(state, "RETRY_ATTEMPTS", 2)
    with open(path, encoding="utf-8"), pytest.raises(PermissionError):  # held past the budget: raised, never silent
        state.write_json_atomic(path, {"v": 3})
    assert json.loads(path.read_text(encoding="utf-8")) == {"v": 2}


@pytest.mark.parametrize("read", [state.read_json, secrets.read])
def test_a_refused_read_is_retried_then_raised(tmp_path, monkeypatch, read):
    """Incident (decisions.md #76): `start` crashed when Windows refused one read of registry.json. The refusal is
    simulated here, so it runs on every OS; the next test makes Windows refuse for real."""
    path = tmp_path / "registry.json"
    state.write_json_atomic(path, {"v": 1})
    real, refusals = Path.read_text, [2]

    def read_text(self, *a, **k):
        if self == path and refusals[0]:
            refusals[0] -= 1
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", read_text)
    assert read(path) == {"v": 1} and refusals == [0]
    monkeypatch.setattr(state, "RETRY_ATTEMPTS", 3)
    refusals[0] = 3
    with pytest.raises(PermissionError):  # refused past the budget: raised, never read as "no such file"
        read(path)
    assert read(tmp_path / "absent.json") == {}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing violation")
@pytest.mark.parametrize("read", [state.read_json, secrets.read])
def test_a_read_waits_out_a_file_held_without_sharing(tmp_path, monkeypatch, read):
    import threading

    import win32con
    import win32file
    path = tmp_path / "registry.json"
    state.write_json_atomic(path, {"v": 1})

    def hold():  # share mode 0: every other open is refused
        return win32file.CreateFile(str(path), win32con.GENERIC_READ, 0, None, win32con.OPEN_EXISTING, 0, None)
    held = hold()
    threading.Timer(0.3, held.Close).start()
    assert read(path) == {"v": 1}
    monkeypatch.setattr(state, "RETRY_ATTEMPTS", 2)
    held = hold()
    try:
        with pytest.raises(PermissionError):
            read(path)
    finally:
        held.Close()


@pytest.mark.parametrize("out, major", [
    ('openjdk version "21.0.12" 2026-07-21\nOpenJDK Runtime Environment', 21),
    ("Picked up JAVA_TOOL_OPTIONS: -Dhttps.proxyHost=127.0.0.1\nPicked up _JAVA_OPTIONS: -Xmx1g\n"
     'openjdk version "21.0.13.1" 2026-11-17\nOpenJDK 64-Bit Server VM', 21),
    ('java version "1.8.0_412"', 8),
])
def test_java_major_skips_picked_up_lines(monkeypatch, out, major):
    # incident 2026-12-20 (Linux verification): the JVM prints "Picked up ..." before the version line
    monkeypatch.setattr(neo4j.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="", stderr=out))
    got, raw = neo4j.java_major(Path("java"), 5)
    assert got == major and 'version "' in raw


@pytest.mark.parametrize("win, role, stop", [(True, "daemon-launcher", "wait"), (False, "daemon", "http")])
def test_launched_daemon_is_registered_by_what_its_pid_is(root, monkeypatch, win, role, stop):
    """Incident 2026-12-21: only on Windows is the launched process a redirector in front of the daemon. On Linux it
    is the daemon, and registering it as a launcher hid it from `start` and from the graceful HTTP stop."""
    from humanai.daemon import client
    s, layout = load(root)
    layout.ensure()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.DEVNULL)
    try:
        monkeypatch.setattr(procs, "WIN", win)
        monkeypatch.setattr(procs, "launch_detached_console", lambda *a, **k: (child, []))
        monkeypatch.setattr(client, "call", lambda *a, **k: {"pid": child.pid})
        assert control.launch_daemon(s, layout)[0] == child.pid
        assert [(e.role, e.stop, e.pid) for e in registry.load(layout)] == [(role, stop, child.pid)]
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="Linux default location")
def test_default_ascii_fallback_is_an_absolute_xdg_path(root, tmp_path, monkeypatch):
    """Incident 2026-12-21: the default was the relative directory `C:\\HumanAILocal-ascii` in the working directory."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    s, layout = load(root)
    fb = neo4j.ascii_fallback_dir(s, layout)
    assert fb.is_absolute() and fb.parent == tmp_path / "xdg" / s.paths.ascii_fallback_dir_linux and fb.is_dir()
    ok, detail = secrets.user_only(fb)
    assert ok, detail


def test_ascii_fallback_that_is_not_ascii_is_refused(root, tmp_path):
    write_settings(root, f"[paths]\nascii_fallback_root = '{(tmp_path / 'ü').as_posix()}'\n")
    with pytest.raises(neo4j.Neo4jError, match="ascii_fallback_root"):
        neo4j.ascii_fallback_dir(*load(root))
    assert not (tmp_path / "ü").exists()
