"""WP-20 live: the fictional sample note through the normal CLI path with an enabled reasoner (Claude; costs a cent).
WP-23 live: a note that changes a stored belief; the real model reuses the stored key name (about a cent more).

    uv run pytest tests/extraction -q -m live

Isolated install (native Neo4j + daemon) with `[providers] enabled = ["claude"]`. Nothing scripted: the daemon's own
scheduler picks the job, the reasoner extracts, local validation filters, the CLI accepts. Run from PowerShell.
"""
import json
import time

import pytest
from conftest import make_root, run_cli, started

from humanai.providers.claude import diagnose
from humanai.settings import load

pytestmark = pytest.mark.live
NOTE = ("I'm mastering the EP in REAPER. Sam says she prefers Logic. I might try Logic someday. "
        "I told Sam I'd send her the mix Friday.")
# the labeled set: which sentence should yield which kind (None = omit)
LABELS = {"I'm mastering the EP in REAPER.": "fact", "Sam says she prefers Logic.": "reported",
          "I might try Logic someday.": None, "I told Sam I'd send her the mix Friday.": "commitment"}
WAIT = 420  # seconds: scheduler eligibility check (60 s) + one reasoning run + a repair turn


def cli_json(root, *args):
    code, out = run_cli(root, *args)
    return code, json.loads(out[out.index("{"):])


@pytest.fixture(scope="module")
def live_root(tmp_path_factory):
    s, _ = load()
    dg = diagnose(s)
    if not dg.available:
        pytest.skip(f"claude unavailable: {dg.detail} ({dg.action})")
    yield from started(make_root(tmp_path_factory.getbasetemp() / "extraction live ü",
                                 ("[providers]", 'enabled = ["claude"]')))


def test_live_sample_note(live_root, tmp_path):
    note = tmp_path / "note.txt"
    note.write_text(NOTE, encoding="utf-8")
    code, r = cli_json(live_root, "extract", "submit", str(note), "--source", "user-note", "--scope", "project")
    assert code == 0 and r["event_id"], r
    deadline, st = time.monotonic() + WAIT, {}
    while time.monotonic() < deadline:
        _, st = cli_json(live_root, "extract", "status", r["event_id"])
        if st["state"] not in ("pending", "running"):
            break
        time.sleep(10)
    assert st["state"] == "preview_ready", st
    cands = st["candidates"]
    for c in cands:
        assert NOTE[c["span"][0]:c["span"][1]] == c["quote"]
        assert c["kind"] != "commitment" or c["disposition"] == "review_only"
        assert c["kind"] != "reported" or c["attribution"]["speaker"] == "Sam"
    sentence = {c["id"]: next((k for k in LABELS if c["quote"] in k or k in c["quote"]), None) for c in cands}
    right = [c for c in cands if sentence[c["id"]] and LABELS[sentence[c["id"]]] == c["kind"]]
    wanted = [k for k, v in LABELS.items() if v]
    precision = len(right) / len(cands) if cands else 1.0
    recall = len({sentence[c["id"]] for c in right}) / len(wanted)
    assert not [c for c in cands if sentence[c["id"]] == "I might try Logic someday."], cands  # speculation omitted
    pick = next(c for c in cands if c["disposition"] == "pending")
    code, a = cli_json(live_root, "extract", "accept", r["event_id"], pick["id"])
    assert code == 0 and a["committed"], a
    code, hits = cli_json(live_root, "tool", "memory_search", json.dumps({"query": pick["statement"]}))
    assert a["memory_id"] in [h["record"]["id"] for h in hits["hits"]]
    print(f"\nLIVE provider=claude model={load()[0].providers.claude_reasoning_model or 'default'} "
          f"candidates={len(cands)} kinds={[(c['kind'], c['disposition']) for c in cands]} "
          f"dropped={st['dropped']} precision={precision:.2f} recall={recall:.2f} accepted={pick['kind']}")


def wait_preview(root, event_id) -> dict:
    deadline, st = time.monotonic() + WAIT, {}
    while time.monotonic() < deadline:
        _, st = cli_json(root, "extract", "status", event_id)
        if st["state"] not in ("pending", "running"):
            break
        time.sleep(10)
    assert st["state"] == "preview_ready", st
    return st


def test_live_a_moved_note_meets_the_stored_belief(live_root, tmp_path):
    """The real model sees only the stored key names (never 'Denver') and must reuse `lives_in` for its key."""
    seed = {"event": {"content": "I live in Denver.", "occurred_at": "2026-01-05T12:00:00Z", "source_actor": "user",
                      "scope": "project",
                      "assertion": {"subject": "user", "predicate": "lives_in", "value": "Denver"}},
            "idempotency_key": "live-seed-denver"}
    code, rec = cli_json(live_root, "tool", "experience_record", json.dumps(seed))
    assert code == 0 and rec["memory_ids"], rec
    old = rec["memory_ids"][0]
    note = tmp_path / "move.txt"
    # no relative date: an uncertain candidate is review-only (WP-20), and this test needs one it can approve
    note.write_text("Big news: I moved to Austin. The new place is near the lake.", encoding="utf-8")
    code, r = cli_json(live_root, "extract", "submit", str(note), "--source", "user-note", "--scope", "project")
    assert code == 0, r
    st = wait_preview(live_root, r["event_id"])
    keyed = [c for c in st["candidates"] if c.get("assertion")]
    print(f"\nLIVE keys={[(c['assertion'], c.get('key_reason')) for c in st['candidates']]}")
    [move] = [c for c in keyed if c["assertion"]["value"].casefold() == "austin"]
    assert (move["assertion"]["subject"], move["assertion"]["predicate"]) == ("user", "lives_in"), move
    assert [x["memory_id"] for x in move["meets"]["conflicts"]] == [old], move
    code, a = cli_json(live_root, "extract", "accept", r["event_id"], move["id"], "--as", "change")
    assert code == 0 and (a["resolution"], a["superseded"]) == ("change_over_time", [old]), a
