"""WP-17 integration: source installations whose configuration the gate copies into its own isolated install.
Run from PowerShell (graceful Neo4j stop needs a console)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from humanai.embedding import model_dir
from humanai.settings import load

ENV = dict(os.environ, PYTHONIOENCODING="utf-8")


def cli(root: Path, *args: str, timeout: float = 3600) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace", env=ENV, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


def make_source(base: Path, extra: str = "") -> Path:
    """A source installation: only the Neo4j download cache pointer (no re-download), the provisioned pinned
    model copied from the operator's install, plus `extra` configuration under test."""
    src = base / "source install"
    (src / "config").mkdir(parents=True)
    lines = []
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines += ["[neo4j]", f"download_cache = '{cache.as_posix()}'"]
    (src / "config" / "settings.toml").write_text("\n".join(lines) + "\n" + extra, encoding="utf-8")
    s, layout = load(src)
    m = s.embedding.models[s.embedding.active]
    shutil.copytree(model_dir(load()[1], m), model_dir(layout, m))
    return src


@pytest.fixture
def source(tmp_path) -> Path:
    return make_source(tmp_path)
