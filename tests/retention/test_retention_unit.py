"""WP-12 unit suite (labeled): pure retention policy, backup manifest validity, deletion-ledger merge. No stores."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from humanai import backup
from humanai.contracts import MemoryKind, MemoryRecord
from humanai.retention import activation, decide
from humanai.settings import load

pytestmark = pytest.mark.unit
NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
S, _ = load()


def rec(kind="episodic", days=0.0, accessed=None, importance=0.3, lifecycle="active") -> MemoryRecord:
    t = NOW - timedelta(days=days)
    return MemoryRecord(
        id=uuid.uuid4(), record_version=1, namespace="ns", scope="project", kind=kind, content="x", event_time=t,
        recorded_time=t, provenance={"source_actor": "user", "source_type": "chat"}, epistemic_status="user_asserted",
        confidence=0.9, importance=importance, salience=importance,
        access={"access_count": 1 if accessed is not None else 0,
                "last_access": NOW - timedelta(days=accessed) if accessed is not None else None},
        lifecycle=lifecycle, revision={}, indexing={"content_version": 1, "status": "indexed"},
        retention={"sensitivity": "normal", "protected": False}, attribution={"mode": "direct"})


def test_activation_halves_per_half_life_and_recall_refreshes_it():
    half = S.retention.episode_half_life_days
    assert activation(rec(days=0), NOW, half) == 1.0
    assert activation(rec(days=half), NOW, half) == pytest.approx(0.5)
    assert activation(rec(days=2 * half), NOW, half) == pytest.approx(0.25)
    assert activation(rec(days=3 * half, accessed=1), NOW, half) == pytest.approx(0.5 ** (1 / half))


def test_decide_gives_a_reason_for_every_outcome():
    half = S.retention.episode_half_life_days
    old = 3 * half  # activation 0.125 < 0.25
    d = decide(S, rec(days=old), NOW, [])
    assert d.action == "archive" and "activation 0.125 < 0.25" in d.reason and "unpinned" in d.reason
    assert decide(S, rec(days=half), NOW, []).reason == "activation 0.5 >= 0.25"
    assert decide(S, rec(days=old, accessed=1), NOW, []).action == "keep"  # recently useful
    assert "significant" in decide(S, rec(days=old, importance=0.9), NOW, []).reason
    assert "no age-based archive" in decide(S, rec(kind="semantic", days=old), NOW, []).reason
    assert "no age-based archive" in decide(S, rec(kind="autobiographical", days=old), NOW, []).reason
    assert "lifecycle archived" in decide(S, rec(days=old, lifecycle="archived"), NOW, []).reason
    for rule in ("user-pinned", "active commitment", "unresolved contradiction", "dependency of open goal g"):
        d = decide(S, rec(days=old), NOW, [rule])
        assert d.action == "keep" and d.reason == f"protected: {rule}"


def _fake_backup(tmp_path, name="20260101T000000Z-abc123"):
    d = tmp_path / name
    (d / "neo4j").mkdir(parents=True)
    (d / "neo4j" / "neo4j.dump").write_bytes(b"dump")
    (d / "data").mkdir()
    (d / "data" / "deletions.jsonl").write_text('{"id": "a", "namespace": "n"}\n', encoding="utf-8")
    files = {p.relative_to(d).as_posix(): {"sha256": backup._sha256(p), "bytes": p.stat().st_size}
             for p in d.rglob("*") if p.is_file()}
    (d / "manifest.json").write_text(json.dumps({"format": backup.FORMAT, "neo4j": {"database": "neo4j"},
                                                 "files": files}), encoding="utf-8")
    return d


def test_manifest_is_the_completion_marker(tmp_path):
    d = _fake_backup(tmp_path)
    assert backup.verify(d) == []
    (d / "neo4j" / "neo4j.dump").write_bytes(b"dumq")
    assert backup.verify(d) == ["checksum mismatch: neo4j/neo4j.dump"]
    (d / "manifest.json").unlink()
    assert "no manifest.json" in backup.verify(d)[0]
    staged = _fake_backup(tmp_path, ".staging-20260101T000000Z-def456")
    assert "interrupted backup" in backup.verify(staged)[0]  # even with a manifest, staging is never valid


def test_deletion_ledgers_merge_by_id(tmp_path):
    a = [{"id": "1", "namespace": "n", "deleted_at": "t1"}, {"id": "2", "namespace": "n", "deleted_at": "t2"}]
    b = [{"id": "2", "namespace": "n", "deleted_at": "t9"}, {"id": "3", "namespace": "m", "deleted_at": "t3"}]
    merged = backup.merge_ledgers(a, b)
    assert [e["id"] for e in merged] == ["1", "2", "3"] and merged[1]["deleted_at"] == "t2"
    f = tmp_path / "d" / "deletions.jsonl"
    backup.write_ledger(f, merged)
    assert backup.read_ledger(f) == merged and backup.read_ledger(tmp_path / "missing") == []
