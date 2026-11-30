"""Isolated install for WP-04 tests: app-owned native Neo4j on a free port + the pinned MiniLM model.

The model is copied from the user install when present (SHA-256 is re-verified on load), else provisioned.
"""
import os
import shutil
import socket
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from humanai.contracts import MemoryRecord
from humanai.embedding import model_dir, provision, shared
from humanai.graph import GraphStore
from humanai.settings import load

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli(root: Path, *args: str, timeout: float = 600) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace")
    return r.returncode, r.stdout + r.stderr


@pytest.fixture(scope="session")
def root(tmp_path_factory) -> Path:
    r = tmp_path_factory.getbasetemp() / "vector root ü"
    (r / "config").mkdir(parents=True)
    lines = ["[neo4j]", f"bolt_port = {free_port()}"]
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    lines += ["[vector]", "ann_min_rows = 2000", "ann_rows_per_partition = 128", "nprobes = 4", "validate_samples = 5",
              "[projector]", "batch_size = 64"]
    (r / "config" / "settings.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    s, layout = load(r)
    m = s.embedding.models[s.embedding.active]
    real = model_dir(load()[1], m)
    if real.exists():
        shutil.copytree(real, model_dir(layout, m))
    else:
        provision(s, layout, s.embedding.active)
    try:  # `off` even when setup fails half-way, so no owned Neo4j outlives the test
        code, out = cli(r, "install")
        assert code == 0, out
        code, out = cli(r, "start", "--neo4j-only")  # stores are opened in-process: no daemon
        assert code == 0, out
        yield r
    finally:
        cli(r, "off", timeout=180)


@pytest.fixture(scope="session")
def env(root):
    s, layout = load(root)
    store = GraphStore.open(s, layout)
    yield s, layout, store, shared(s, layout)
    store.close()


def memory(namespace: str, content: str, **kw) -> MemoryRecord:
    d = dict(id=uuid.uuid4(), record_version=1, namespace=namespace, scope="user", kind="semantic",
             content=content, event_time=NOW, recorded_time=NOW,
             provenance={"source_actor": "user", "source_type": "chat"}, epistemic_status="user_asserted",
             confidence=0.9, importance=0.5, salience=0.5, access={"access_count": 0}, lifecycle="active",
             revision={}, indexing={"content_version": 1, "status": "pending"},
             retention={"sensitivity": "normal", "protected": False}, attribution={"mode": "direct"})
    d.update(kw)
    return MemoryRecord(**d)
