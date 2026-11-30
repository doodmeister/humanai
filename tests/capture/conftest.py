"""Isolated install for WP-05: app-owned native Neo4j on a free port, pinned MiniLM, embedded LanceDB."""
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from humanai.capture import CaptureService
from humanai.embedding import model_dir, provision, shared
from humanai.graph import GraphStore
from humanai.settings import load
from humanai.vector import VectorIndex


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_cli(root: Path, *args: str, timeout: float = 600) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace")
    return r.returncode, r.stdout + r.stderr


@pytest.fixture(scope="session")
def root(tmp_path_factory) -> Path:
    r = tmp_path_factory.getbasetemp() / "capture root ü"
    (r / "config").mkdir(parents=True)
    lines = ["[neo4j]", f"bolt_port = {_free_port()}"]
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    (r / "config" / "settings.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    s, layout = load(r)
    m = s.embedding.models[s.embedding.active]
    if (src := model_dir(load()[1], m)).exists():
        shutil.copytree(src, model_dir(layout, m))
    else:
        provision(s, layout, s.embedding.active)
    try:  # `off` even when setup fails half-way, so no owned Neo4j outlives the test
        for cmd in (("install",), ("start", "--neo4j-only")):  # stores are opened in-process: no daemon
            code, out = run_cli(r, *cmd)
            assert code == 0, out
        yield r
    finally:
        run_cli(r, "off", timeout=180)


def open_env(root: Path):
    s, layout = load(root)
    store = GraphStore.open(s, layout)
    emb = shared(s, layout)
    idx = VectorIndex.open_current(s, layout, emb.version, emb.dim)
    return s, layout, store, emb, idx, CaptureService(s, store, idx, emb)


@pytest.fixture(scope="session")
def env(root):
    e = open_env(root)
    yield e
    e[2].close()
