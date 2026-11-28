"""Incident 2026-11-28 regression tests (decisions.md #18).

A readiness failure must fail fast on rejected credentials (no lockout loop), and must leave no
orphaned Neo4j JVM behind; an 8.3 path that aliases another directory must be refused.
"""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from humanai.lifecycle import neo4j, registry, secrets
from humanai.settings import load

WS = Path(__file__).resolve().parents[2]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def java_pids() -> set[int]:
    return {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower().startswith("java")}


@pytest.mark.unit
def test_aliased_short_path_is_refused(tmp_path):
    s, layout = load(tmp_path / "root")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with pytest.raises(neo4j.Neo4jError, match="different directory"):
        neo4j.resolve_paths(s, layout, safe=lambda p: elsewhere if p.name == "neo4j" and "data" in p.parts else p)


@pytest.mark.integration
def test_rejected_credentials_fail_fast_without_orphans(tmp_path_factory):
    root = tmp_path_factory.getbasetemp() / "start failure ü"
    (root / "config").mkdir(parents=True)
    lines = ["[neo4j]", f"bolt_port = {free_port()}"]
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    (root / "config" / "settings.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def cli(*args, timeout=600):
        r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                           timeout=timeout, encoding="utf-8", errors="replace")
        return r.returncode, r.stdout + r.stderr

    try:
        code, out = cli("install")
        assert code == 0, out
        s, layout = load(root)
        p = neo4j.resolve_paths(s, layout)
        assert (p.data / "dbms" / "auth.ini").exists()  # the password landed where the server will read it
        secrets.write(layout.secrets_file, {neo4j.SECRET_KEY: "definitely-not-the-password"})
        before = java_pids()
        t0 = time.monotonic()
        code, out = cli("start")
        took = time.monotonic() - t0
        assert code == 1 and "rejected the stored credentials" in out, out
        assert took < s.neo4j.ready_timeout_seconds, f"waited {took:.0f}s: polled into the auth lockout"
        time.sleep(2)
        assert registry.prune(layout) == []
        leaked = [pid for pid in java_pids() - before
                  if psutil.pid_exists(pid) and str(p.home).lower() in " ".join(psutil.Process(pid).cmdline()).lower()]
        assert leaked == [], f"orphaned Neo4j JVM(s) after a failed start: {leaked}"
    finally:
        cli("off", timeout=180)


@pytest.mark.unit
def test_password_never_starts_with_a_dash(monkeypatch):
    monkeypatch.setattr(neo4j.pysecrets, "token_urlsafe", lambda n: "-starts-like-an-option")
    assert not neo4j.new_password().startswith("-")
