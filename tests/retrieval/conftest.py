"""Isolated install for WP-06: app-owned native Neo4j on a free port, pinned MiniLM, embedded LanceDB.

Production retrieval/vector settings (no test overrides beyond port and paths). The fixture corpus is
loaded once through the real `CaptureService` under a unique namespace prefix.
"""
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
from humanai.retrieval import RetrievalService
from humanai.retrieval.evaluation import load_corpus, new_prefix
from humanai.settings import load
from humanai.vector import VectorIndex


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli(root: Path, *args: str, timeout: float = 600) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace")
    return r.returncode, r.stdout + r.stderr


class Env:
    def __init__(self, root: Path):
        self.root = root
        self.s, self.layout = load(root)
        self.store = GraphStore.open(self.s, self.layout)
        self.emb = shared(self.s, self.layout)
        self.idx = VectorIndex.open_current(self.s, self.layout, self.emb.version, self.emb.dim)
        self.cap = CaptureService(self.s, self.store, self.idx, self.emb)
        self.svc = RetrievalService(self.s, self.store, self.idx, self.emb, capture=self.cap)

    def close(self):
        self.svc.close()
        self.store.close()


@pytest.fixture(scope="session")
def root(tmp_path_factory) -> Path:
    r = tmp_path_factory.getbasetemp() / "retrieval root ü"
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
            code, out = cli(r, *cmd)
            assert code == 0, out
        yield r
    finally:
        cli(r, "off", timeout=180)


@pytest.fixture(scope="session")
def env(root):
    e = Env(root)
    yield e
    e.close()


@pytest.fixture(scope="session")
def corpus(env):
    """(prefix, key -> memory id): the fixture corpus captured once for the session."""
    prefix = new_prefix()
    return prefix, load_corpus(env.cap, prefix)
