"""WP-01 exit scenario on a real native Neo4j in an isolated install whose root has a space, `ü` and `漢`.

Real components only (SPEC 11.1): bootstrap script, Neo4j Community, Java, Job Objects and HKCU autostart
(Linux: process groups and XDG autostart).
The pinned Neo4j archive is reused from the user download cache when present (its SHA-256 is still verified).
"""
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from humanai.embedding import model_dir
from humanai.lifecycle import autostart, procs, registry
from humanai.lifecycle.neo4j import find_java
from humanai.settings import load

pytestmark = pytest.mark.integration
WS = Path(__file__).resolve().parents[2]
if sys.platform == "win32":
    BOOTSTRAP = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                 str(WS / "scripts" / "bootstrap.ps1"), "-Root"]
    GRACEFUL = "console Ctrl-C helper exit 0"
else:
    BOOTSTRAP = ["sh", str(WS / "scripts" / "bootstrap.sh"), "--root"]
    GRACEFUL = "SIGTERM to process group"
SLEEP_JAVA = "public class Sleep { public static void main(String[] a) throws Exception { Thread.sleep(600000); } }\n"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def java_pids() -> set[int]:
    out = set()
    for p in psutil.process_iter(["name"]):
        if (p.info["name"] or "").lower().startswith("java"):
            out.add(p.pid)
    return out


@pytest.fixture(scope="module")
def root(tmp_path_factory) -> Path:
    r = tmp_path_factory.getbasetemp() / "hai root ü 漢"
    (r / "config").mkdir(parents=True)
    lines = ["[neo4j]", f"bolt_port = {free_port()}"]
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    lines += ["[lifecycle]", "stop_timeout_seconds = 60", "off_timeout_seconds = 30"]
    (r / "config" / "settings.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    # like the Neo4j archive: reuse the user's provisioned model (SHA-256 re-verified on load) instead of downloading
    s, layout = load(r)
    m = s.embedding.models[s.embedding.active]
    if (src := model_dir(load()[1], m)).exists():
        shutil.copytree(src, model_dir(layout, m))
    yield r
    # safety net: never leave owned processes behind if an assertion failed mid-way
    subprocess.run([sys.executable, "-m", "humanai", "--root", str(r), "off"], capture_output=True, timeout=180)
    s, layout = load(r)
    autostart.remove(autostart.entry_name(s, layout))


@pytest.fixture(scope="module")
def unrelated_java(tmp_path_factory):
    s, _ = load(tmp_path_factory.getbasetemp())
    src = tmp_path_factory.mktemp("unrelated") / "Sleep.java"
    src.write_text(SLEEP_JAVA, encoding="ascii")
    p = subprocess.Popen([str(find_java(s)), str(src)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    yield p
    p.kill()  # by our own handle, never by name
    p.wait(timeout=30)


def cli(root: Path, *args: str, timeout: float = 300) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace")
    return r.returncode, r.stdout + r.stderr


def test_native_lifecycle(root: Path, unrelated_java: subprocess.Popen):
    s, layout = load(root)

    # bootstrap from a clean data root, then static doctor green for Python, Java, Neo4j
    b = subprocess.run(BOOTSTRAP + [str(root)], capture_output=True, timeout=900, encoding="utf-8", errors="replace")
    out = b.stdout + b.stderr
    assert b.returncode == 0, out
    for line in ("✓ python:", "✓ java:", "✓ neo4j install:", "✓ neo4j config hardened:", "✓ secrets file permissions:", " 0 fail"):
        assert line in out, out
    assert model_dir(layout, s.embedding.models[s.embedding.active]).exists(), out  # the model step ran

    assert unrelated_java.poll() is None
    before = java_pids()

    # start: the app-owned Neo4j (authenticated readiness), then the daemon (WP-07); no other java process
    rc, out = cli(root, "start")
    assert rc == 0 and "authenticated" in out and "daemon: ready" in out, out
    owned = registry.alive(layout, "neo4j")
    assert {e.role for e in owned} == {"neo4j", "neo4j-jvm"}, owned
    assert java_pids() - before == {e.pid for e in owned}, "start launched a java process it does not own"

    # second start fails cleanly and starts nothing
    rc, out = cli(root, "start")
    assert rc == 1 and "already running" in out, out
    assert {e.pid for e in registry.alive(layout, "neo4j")} == {e.pid for e in owned}
    assert java_pids() - before == {e.pid for e in owned}

    # doctor --live: loopback only, no non-loopback connections, unbuilt components warn
    rc, out = cli(root, "doctor", "--live")
    assert rc == 0, out
    assert "✓ neo4j local-only network: listening only on ['127.0.0.1:" in out, out
    assert "✓ neo4j authenticated" in out and "✓ daemon up, source hash matches" in out, out
    assert "✓ memory store/retrieve/delete" in out and " 0 fail" in out, out  # built by WP-05

    # stop: graceful by console control event (Linux: SIGTERM to the process group), never forced; unrelated java untouched
    rc, out = cli(root, "stop")
    assert rc == 0, out
    assert GRACEFUL in out and "force-terminated after timeout: -" in out, out
    assert "owned processes remaining: 0" in out and "owned ports listening: 0" in out, out
    assert not any(e.process() for e in owned)
    assert unrelated_java.poll() is None

    # stopped: on-demand / login / scheduled refuse until an explicit start; live doctor names the command
    for flag in ("--on-demand", "--login", "--scheduled"):
        rc, out = cli(root, "start", flag)
        assert rc == 3 and "humanai start" in out, (flag, out)
    assert not registry.alive(layout)
    rc, out = cli(root, "doctor", "--live")
    assert rc == 1 and "state is stopped; run `humanai start`" in out, out

    # explicit start clears `stopped`
    rc, out = cli(root, "start")
    assert rc == 0, out
    rc, out = cli(root, "start", "--on-demand")
    assert rc == 0, out  # already running: on-demand is satisfied without a second start

    # a registered Job-Object child, and an enabled login entry, then `off` with the daemon absent (dead)
    procs.force_kill(registry.alive(layout, "daemon"))  # by registry PID + start time
    job = procs.ChildJob()  # keep the reference: on Windows the job closes, and kills the child, when it is collected
    child = job.spawn(layout, [sys.executable, "-c", "import time; time.sleep(600)"])
    name = autostart.entry_name(s, layout)
    autostart.install(name, autostart.command(layout))
    assert autostart.status(name) == "enabled"
    assert not registry.alive(layout, "daemon")
    neo = registry.alive(layout, "neo4j")

    rc, out = cli(root, "off")
    assert rc == 0, out
    assert GRACEFUL in out and "force-terminated after timeout: -" in out, out
    assert "owned processes remaining: 0" in out and "owned ports listening: 0" in out, out
    assert child.poll() is not None
    assert not any(e.process() for e in neo)
    assert unrelated_java.poll() is None, "off touched an unrelated java.exe"
    assert autostart.status(name) == "disabled", "off must disable (not delete) the login entry"

    # off: every start kind refuses; live doctor names `on`
    for args in (("start",), ("start", "--login"), ("start", "--on-demand"), ("start", "--scheduled")):
        rc, out = cli(root, *args)
        assert rc == 3 and "humanai on" in out, (args, out)
    assert not registry.alive(layout)
    rc, out = cli(root, "doctor", "--live")
    assert rc == 1 and "state is off" in out, out

    # on: clears off, restores the login entry to its previous state, starts nothing by itself
    rc, out = cli(root, "on")
    assert rc == 0 and autostart.status(name) == "enabled", out
    assert not registry.alive(layout)
