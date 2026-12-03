"""WP-14 integration: one provider missing on a real daemon (isolated install, native Neo4j). Run from PowerShell.

`[providers] enabled = ["codex", "claude"]` with the Codex runtime pointed at a file that does not exist: the daemon
starts, reports codex unavailable with the operator's next step (never a silent switch), attaches claude only if
Claude's own diagnostics say it is usable, and local memory works either way.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from humanai.daemon.client import call
from humanai.embedding import model_dir
from humanai.providers.claude import diagnose as claude_diagnose
from humanai.settings import load

pytestmark = pytest.mark.integration
ENV = dict(os.environ, PYTHONIOENCODING="utf-8")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli(root: Path, *args: str, timeout: float = 600) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace", env=ENV, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


@pytest.fixture(scope="module")
def root(tmp_path_factory):
    r = tmp_path_factory.mktemp("codex root ü")
    (r / "config").mkdir()
    missing = (r / "no codex here" / "codex.exe").as_posix()
    lines = ["[neo4j]", f"bolt_port = {free_port()}"]
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    lines += ["[providers]", 'enabled = ["codex", "claude"]', f"codex_exe = '{missing}'"]
    (r / "config" / "settings.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    s, layout = load(r)
    m = s.embedding.models[s.embedding.active]
    shutil.copytree(model_dir(load()[1], m), model_dir(layout, m))
    try:  # `off` even when setup fails half-way
        for cmd in (("install",), ("start",)):
            code, out = cli(r, *cmd)
            assert code == 0, out
        yield r
    finally:
        code, out = cli(r, "off", timeout=180)
        assert "owned processes remaining: 0" in out, out


def tool(root: Path, name: str, body: dict) -> dict:
    code, out = cli(root, "tool", name, json.dumps(body))
    assert code == 0, out
    return json.loads(out)


def test_missing_codex_is_reported_and_memory_still_works(root):
    s, layout = load(root)
    st = call(layout, "GET", "/v1/status")["providers"]
    assert st["enabled"] == ["codex", "claude"]
    codex = st["diagnosis"]["codex"]
    assert codex["available"] is False and "missing binary" in codex["detail"] and "codex_exe" in codex["action"]
    assert "codex" not in st["active_runs"]  # not attached, nothing silently substituted
    claude_ok = claude_diagnose(s).available
    assert st["diagnosis"]["claude"]["available"] is claude_ok  # each provider by its own diagnostics
    assert st["reasoner"] == ("claude" if claude_ok else None)
    w = tool(root, "experience_record", {"event": {"content": "the release train for Vega leaves on Thursdays",
                                                  "occurred_at": "2026-12-03T09:00:00Z", "source_actor": "user"},
                                        "idempotency_key": "codex-missing"})
    assert w["indexing_status"] == "indexed", w
    found = tool(root, "memory_search", {"query": "when does the Vega release train leave?"})
    assert w["memory_ids"][0] in json.dumps(found), found
    code, out = cli(root, "status")
    assert code == 0 and "codex" in out, out
