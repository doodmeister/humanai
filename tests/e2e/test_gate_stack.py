"""WP-17 integration (S26, S28): the gate through `humanai eval` on fresh isolated native installs, and doctor --live
diagnosing each S28 fault on a running stack. Real Neo4j, real model, real daemon; run from PowerShell."""
import json
import subprocess
from pathlib import Path

import pytest

import humanai.cognition.egress as egress
import humanai.doctor as doctor
from conftest import cli, make_source
from humanai.auth import ProfileStore
from humanai.embedding import model_dir
from humanai.eval import gate as G
from humanai.lifecycle import procs, registry, secrets
from humanai.settings import load

pytestmark = pytest.mark.integration
CORE = sorted(G.SCOPES["core"])


def run_gate(src: Path, work: Path) -> tuple[int, str, dict]:
    rc, out = cli(src, "eval", "--scope", "core", "--fail-on-gate", "--work", str(work))
    f = work / "scorecard.json"
    assert f.exists(), out[-3000:]
    return rc, out, json.loads(f.read_text(encoding="utf-8"))


def no_owned_left(card: dict) -> bool:
    return any(c["name"] == "off leaves no owned process" and c["status"] == "passed"
               for c in card["categories"]["invariants"]["checks"])


def test_healthy_default_configuration_passes_the_core_gate(source, tmp_path):
    rc, out, card = run_gate(source, tmp_path / "work")
    cats = card["categories"]
    assert rc == 0, out[-4000:]
    assert card["gate"]["passed"] and card["scope"] == "core"
    for k in CORE:
        assert cats[k]["status"] in ("passed", "degraded"), (k, cats[k])
    assert cats["latency"]["metrics"]["queries"] > 0
    assert cats["longitudinal"]["metrics"]["restarts"] >= 2
    assert cats["model_assisted"]["status"] == "not_run" and "--live" in cats["model_assisted"]["reason"]
    assert cats["executive"]["status"] == "not_run"  # out of this run's scope: reported, never passed
    assert card["configuration"]["differs_from_shipping_defaults"] == {}  # default features, nothing enabled for eval
    assert {"neo4j.bolt_port", "tools.allowed_roots", "providers.enabled"} <= set(card["configuration"]["gate_overrides"])
    for sid in ("S1", "S2", "S4", "S5", "S6", "S9", "S18", "S27"):
        sc = card["scenarios"][sid]  # S4 may be degraded only by the reported miss at 10,000 memories (#52)
        assert all(c.endswith(": passed") for c in sc["checks"] if not c.startswith("retrieval_scale/")), (sid, sc)
        assert sc["status"] == "passed" or (sid == "S4" and sc["status"] == "degraded"), (sid, sc)
    assert cats["retrieval_scale"]["metrics"]["corpus_memories"] == 10000
    assert cats["retrieval_scale"]["metrics"]["window_after_cap"] == cats["retrieval_scale"]["metrics"]["window_queries"]
    assert card["versions"]["embedding_revision"] and card["mode"]["model_calls"].startswith("none")
    assert no_owned_left(card)


def test_corrupt_embedding_model_fails_with_the_embedding_diagnosis(tmp_path):
    src = make_source(tmp_path)
    s, layout = load(src)
    d = model_dir(layout, s.embedding.models[s.embedding.active])
    big = max((p for p in d.rglob("*") if p.is_file()), key=lambda p: p.stat().st_size)
    with open(big, "r+b") as f:  # flip bytes in the middle of the largest model file
        f.seek(big.stat().st_size // 2)
        f.write(b"\x00corrupt\x00" * 64)
    rc, out, card = run_gate(src, tmp_path / "work")
    assert rc != 0 and not card["gate"]["passed"], out[-3000:]
    diag = " | ".join(card["gate"]["diagnosis"])
    assert "embedding" in diag, diag
    scale = card["categories"]["retrieval_scale"]  # never a skip or a reported miss when the model is broken
    assert scale["status"] == "failed" and any(c["component"] == "embedding" for c in scale["checks"]), scale
    assert card["categories"]["model_assisted"]["status"] == "not_run"
    assert no_owned_left(card)


def test_disabled_clarification_fails_the_ablation_category(tmp_path):
    src = make_source(tmp_path, "[selfstate]\nclarify_uncertainty = 2.0\n")  # never clarify under uncertainty
    rc, out, card = run_gate(src, tmp_path / "work")
    assert rc != 0, out[-3000:]
    assert card["categories"]["ablation"]["status"] == "failed"
    assert any(x.startswith("ablation: selfstate:") for x in card["gate"]["diagnosis"]), card["gate"]["diagnosis"]
    assert card["configuration"]["differs_from_shipping_defaults"] == {"selfstate.clarify_uncertainty": 2.0}
    assert card["scenarios"]["S18"]["status"] == "failed"
    assert no_owned_left(card)


# ---------------- S28: doctor --live on a healthy stack, then each fault ----------------

@pytest.fixture
def stack(source, tmp_path):
    root, _ = G.prepare(source, tmp_path / "w", live=False, say=lambda *_: None)
    try:
        for cmd in (("install",), ("start",)):
            rc, out = cli(root, *cmd)
            assert rc == 0, out
        yield root
    finally:
        rc, out = cli(root, "off", timeout=300)
        assert "owned processes remaining: 0" in out, out


def run_doctor(root: Path) -> tuple[int, list[str]]:
    s, layout = load(root)
    lines: list[str] = []
    return doctor.run(s, layout, live=True, say=lines.append), lines


def failing(lines: list[str], name: str) -> list[str]:
    return [x for x in lines if x.startswith(f"✗ {name}")]


def test_doctor_live_passes_healthy_and_diagnoses_each_fault(stack, monkeypatch):
    rc, lines = run_doctor(stack)
    assert rc == 0 and not [x for x in lines if x.startswith("✗")], lines
    assert any(x.startswith("✓ test namespace") and "nothing left behind" in x for x in lines), lines

    monkeypatch.setattr(doctor, "source_hash", lambda: "0000stale")  # the code on disk moved past the daemon
    rc, lines = run_doctor(stack)
    assert rc == 1 and any("stale daemon" in x for x in failing(lines, "daemon up")), lines
    monkeypatch.undo()

    def leaky(reasoner, prompt, **kw):  # a regression in the door: no_egress no longer blocks
        reasoner.transmit(prompt, max_tokens=1)
    monkeypatch.setattr(egress, "send", leaky)
    rc, lines = run_doctor(stack)
    assert rc == 1 and failing(lines, "no_egress blocks egress"), lines
    monkeypatch.undo()

    s, layout = load(stack)
    store = ProfileStore(s, layout)
    tok = store.token_file(store.cli_profile().profile_id)
    if procs.WIN:
        subprocess.run(["icacls", str(tok), "/grant", "*S-1-1-0:R"], check=True, capture_output=True)  # Everyone: read
    else:
        tok.chmod(0o644)
    try:
        rc, lines = run_doctor(stack)
        assert rc == 1 and any(tok.name in x for x in failing(lines, "client token file permissions")), lines
    finally:
        secrets.restrict_to_user(tok)
    assert run_doctor(stack)[0] == 0

    left = procs.force_kill(registry.alive(layout, "neo4j"))  # the required store becomes unreachable
    assert left == []
    rc, lines = run_doctor(stack)
    assert rc == 1 and failing(lines, "neo4j authenticated"), lines
