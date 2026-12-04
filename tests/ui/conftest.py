"""Isolated install for WP-18 integration: app-owned native Neo4j on a free port, pinned MiniLM, embedded LanceDB,
the real daemon. Run from PowerShell (graceful Neo4j stop needs a console). Torn down with `off`."""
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


def cli(root: Path, *args: str, timeout: float = 900) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace", env=ENV, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


@pytest.fixture(scope="session")
def root(tmp_path_factory) -> Path:
    r = tmp_path_factory.getbasetemp() / "ui root ü"
    try:  # `off` even when setup fails half-way, so no owned process outlives the test
        (r / "config").mkdir(parents=True)
        lines = ["[neo4j]", f"bolt_port = {free_port()}"]
        cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
        if any(cache.glob("neo4j-community-*")):
            lines.append(f"download_cache = '{cache.as_posix()}'")
        lines += ["[daemon]", "tick_seconds = 1", "[retention]", "interval_minutes = 0"]
        (r / "config" / "settings.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
        s, layout = load(r)
        m = s.embedding.models[s.embedding.active]
        shutil.copytree(model_dir(load()[1], m), model_dir(layout, m))
        for args in (("install",), ("start",)):
            code, out = cli(r, *args)
            assert code == 0, out
        yield r
    finally:
        code, out = cli(r, "off", timeout=180)
        assert "owned processes remaining: 0" in out, out
