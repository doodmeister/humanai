"""WP-09 integration: working self through the real daemon on an isolated native install.

Real Neo4j + MiniLM + LanceDB + daemon; root with a space and non-ASCII. Run from PowerShell (graceful Neo4j
stop needs a console). The persisted state is edited in-process only while the stack is stopped (the daemon
is the single writer).
"""
import json
import os
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from humanai.embedding import model_dir
from humanai.selfstate import Choice, SelfState, Signal, SignalKind
from humanai.settings import load

pytestmark = pytest.mark.integration
ENV = dict(os.environ, PYTHONIOENCODING="utf-8")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli(root: Path, *args: str, timeout: float = 300) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace", env=ENV)
    return r.returncode, r.stdout + r.stderr


def tool(root: Path, name: str, body: dict) -> dict:
    rc, out = cli(root, "tool", name, json.dumps(body))
    assert rc == 0, out
    return json.loads(out)


def self_status(root: Path) -> dict:
    rc, out = cli(root, "status")
    assert rc == 0, out
    line = [x for x in out.splitlines() if '"status_json"' in x]
    assert line, out
    return json.loads(line[0])["status_json"]["self"]


def ok(rc_out, needle: str) -> None:
    rc, out = rc_out
    assert rc == 0 and needle in out, out


@pytest.fixture(scope="module")
def root(tmp_path_factory):
    r = tmp_path_factory.getbasetemp() / "self root ü 漢"
    (r / "config").mkdir(parents=True)
    lines = ["[neo4j]", f"bolt_port = {free_port()}"]
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    (r / "config" / "settings.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    s, layout = load(r)
    m = s.embedding.models[s.embedding.active]
    shutil.copytree(model_dir(load()[1], m), model_dir(layout, m))
    try:
        ok(cli(r, "install", timeout=900), "")
        yield r
    finally:
        rc, out = cli(r, "off", timeout=180)
        assert "owned processes remaining: 0" in out, out


def test_identity_projection_and_persistence_across_restart(root):
    ok(cli(root, "start"), "daemon: ready")
    st = self_status(root)
    ident = st["identity_id"]
    assert st["display_name"] == "HumanAI" and st["identity_version"] == 1
    pkt = tool(root, "context_get", {"query": "what are we working on?"})
    assert ident in pkt["continuity"] and "HumanAI" in pkt["continuity"], pkt["continuity"]
    s, layout = load(root)
    disk = json.loads(layout.selfstate_file.read_text(encoding="utf-8"))
    assert disk["identity"]["id"] == ident and disk["updated_at"]

    # stack stopped -> this process is the only writer: record evidence-triggered state and a focus change
    ok(cli(root, "stop"), "owned processes remaining: 0")
    now = datetime.now(timezone.utc)
    own = SelfState(s, layout)
    own.observe(Signal(kind=SignalKind.conflict, evidence_id="ev-conflict-1", at=now))
    own.observe(Signal(kind=SignalKind.question, evidence_id="ev-q-1", at=now, key="which deploy target?"))
    own.request_focus(s.auth.default_namespace, Choice(focus_target="settle the deploy target", selected=("m-1",),
                                                       deferred=(), budget=500, salience={}), "user request", "ev-req")
    written = own.state.appraisal.uncertainty

    ok(cli(root, "start"), "daemon: ready")
    st = self_status(root)
    assert st["identity_id"] == ident and st["focus"] == "settle the deploy target"
    assert 0 < st["appraisal"]["uncertainty"] <= written  # persisted, decayed by elapsed time, never reset
    cont = tool(root, "context_get", {"query": "what are we working on?"})["continuity"]
    assert ident in cont and "focus: settle the deploy target" in cont and "which deploy target?" in cont, cont

    # explicit configuration renames the assistant: new identity version, same UUID, history kept
    with open(layout.settings_file, "a", encoding="utf-8") as f:
        f.write('[selfstate.identity]\ndisplay_name = "Wren"\n')
    ok(cli(root, "stop"), "owned processes remaining: 0")
    ok(cli(root, "start"), "daemon: ready")
    st = self_status(root)
    assert st["identity_id"] == ident and st["display_name"] == "Wren" and st["identity_version"] == 2
    disk = json.loads(layout.selfstate_file.read_text(encoding="utf-8"))
    assert [v["display_name"] for v in disk["identity"]["versions"]] == ["HumanAI", "Wren"]
    assert "Wren" in tool(root, "context_get", {"query": "who are you?"})["continuity"]
