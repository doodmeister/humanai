"""Isolated install for WP-11 integration: app-owned native Neo4j on a free port, pinned MiniLM, a tools policy
that grants only a temp directory and this interpreter. Run from PowerShell (graceful Neo4j stop needs a console)."""
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from humanai.embedding import model_dir
from humanai.settings import load

ENV = dict(os.environ, PYTHONIOENCODING="utf-8")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli(root: Path, *args: str, timeout: float = 600) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace", env=ENV, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


@pytest.fixture(scope="session")
def work(tmp_path_factory) -> Path:
    w = tmp_path_factory.getbasetemp() / "goal work ü"
    w.mkdir(parents=True, exist_ok=True)
    return w


@pytest.fixture(scope="session")
def root(tmp_path_factory, work) -> Path:
    r = tmp_path_factory.getbasetemp() / "goals root ü"
    (r / "config").mkdir(parents=True)
    lines = ["[neo4j]", f"bolt_port = {free_port()}"]
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    lines += ["[tools]", f"allowed_roots = ['{work.as_posix()}']", f"allowlist = ['{Path(sys.executable).as_posix()}']",
              "[scheduler]", "eligibility_check_seconds = 1", "[daemon]", "tick_seconds = 1", "[goals]", "check_seconds = 1"]
    (r / "config" / "settings.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    s, layout = load(r)
    m = s.embedding.models[s.embedding.active]
    shutil.copytree(model_dir(load()[1], m), model_dir(layout, m))
    try:  # `off` even when setup fails half-way, so no owned Neo4j outlives the test
        for cmd in (("install",), ("start", "--neo4j-only")):
            code, out = cli(r, *cmd)
            assert code == 0, out
        yield r
    finally:
        code, out = cli(r, "off", timeout=180)
        assert "owned processes remaining: 0" in out, out
