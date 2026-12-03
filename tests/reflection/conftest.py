"""Isolated install for WP-16 integration and live: app-owned native Neo4j on a free port, pinned MiniLM, a tools policy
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
    w = tmp_path_factory.getbasetemp() / "reflection work ü"
    w.mkdir(parents=True, exist_ok=True)
    return w


@pytest.fixture(scope="session")
def root(tmp_path_factory, work) -> Path:
    r = tmp_path_factory.getbasetemp() / "reflection root ü"
    (r / "config").mkdir(parents=True)
    lines = ["[neo4j]", f"bolt_port = {free_port()}"]
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    lines += ["[tools]", f"allowed_roots = ['{work.as_posix()}']", f"allowlist = ['{Path(sys.executable).as_posix()}']",
              "[scheduler]", "eligibility_check_seconds = 1", "[daemon]", "tick_seconds = 1"]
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


# ---------------- the real components, wired as the daemon wires them ----------------

import uuid  # noqa: E402
from contextlib import contextmanager  # noqa: E402
from types import SimpleNamespace  # noqa: E402

PY = sys.executable


@contextmanager
def make_stack(root: Path, tmp: Path, *, reasoner_from=None, **overrides):
    """Graph + capture + ledger + working self + learning + controller + scheduler + reflection. `overrides`:
    {"section": {key: value}} applied to the loaded settings (e.g. autonomous model calls for the live suite)."""
    from humanai.capture import CaptureService
    from humanai.cognition import Controller
    from humanai.graph import GraphStore
    from humanai.learning import Learning
    from humanai.ledger import Ledger
    from humanai.reflection import ReflectionService
    from humanai.scheduler import Scheduler
    from humanai.selfstate import SelfState
    from humanai.settings import Layout
    s, layout = load(root)
    s = s.model_copy(update={k: getattr(s, k).model_copy(update=v) for k, v in overrides.items()})
    own = Layout(tmp)
    with GraphStore.open(s, layout) as g:
        cap = CaptureService(s, g)
        led = Ledger(tmp / "ops.sqlite3")
        me = SelfState(s, own)
        learn = Learning(s, own, cap, ledger=led, selfstate=me)
        ad = reasoner_from(s, own) if reasoner_from else None
        ctl = Controller(s, layout, led, capture=cap, selfstate=me, reasoner=ad.reasoner() if ad else None)
        ctl.learning = learn
        sch = Scheduler(s, led, ctl, hold_reason=lambda: None, selfstate=me)
        refl = ReflectionService(s, led, learn, cap, me)
        ctl.reflection = sch.reflection = refl
        try:
            yield SimpleNamespace(s=s, g=g, cap=cap, led=led, ctl=ctl, learn=learn, me=me, sch=sch, refl=refl,
                                  ns=f"refl-{uuid.uuid4().hex[:8]}")
        finally:
            sch.stop(sch.clock() + 60)
            if ad is not None:
                ad.shutdown()
            learn.close()
            led.close()


def run_tool(st, work: Path, argv, ns=None, cwd=None):
    """One authorized foreground task through the real controller and local tool executor (published)."""
    from humanai.cognition import stimulus
    from humanai.contracts import Scope, StimulusKind
    ns = ns or st.ns
    step = {"act": "execute_authorized_task", "argv": list(argv), "cwd": str(cwd or work),
            "grant": {"roots": [str(work)], "allowlist": [PY]}}
    t, _ = st.led.submit(ns, "foreground", stimulus(StimulusKind.authorized_task, ns, Scope.project, "run"),
                         {"steps": [step], "scopes": ["project"]}, idempotent=False, max_attempts=1)
    st.ctl.run(st.led.lease(t["id"], "o", 300), "o")
    return st.led.get(t["id"]), st.led.acts(t["id"])[-1]["result"]


def idle_cycle(st, timeout: float = 180) -> dict | None:
    """One real eligibility check (the idle pass runs inside it) and the background cycle it starts, to the end."""
    out = st.sch.tick(force=True)
    if st.sch._bg is not None:
        st.sch._bg.join(timeout)
        assert not st.sch._bg.is_alive(), "background cycle did not finish"
    return out
