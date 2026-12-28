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


def rec(kind="episodic", days=0.0, accessed=None, importance=0.3, lifecycle="active", recorded=None,
        source_type="chat") -> MemoryRecord:
    t = NOW - timedelta(days=days)
    return MemoryRecord(
        id=uuid.uuid4(), record_version=1, namespace="ns", scope="project", kind=kind, content="x", event_time=t,
        recorded_time=t if recorded is None else NOW - timedelta(days=recorded),
        provenance={"source_actor": "user", "source_type": source_type}, epistemic_status="user_asserted",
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


def test_a_note_exactly_at_the_limit_is_kept():
    """WP-35 (decisions.md #81)."""
    d = decide(S, rec(days=2 * S.retention.episode_half_life_days), NOW, [])
    assert d.activation == S.retention.archive_activation == 0.25 and d.action == "keep"


def test_age_counts_from_the_recording_date_of_a_backdated_note():
    d = decide(S, rec(days=400, recorded=1), NOW, [])
    assert d.action == "keep" and d.activation > 0.9, d
    assert decide(S, rec(days=400, recorded=90), NOW, []).action == "archive"


@pytest.mark.parametrize("source", ["mcp:claude_code", "mcp:codex", "correction", "correction:codex"])
def test_a_note_saved_on_purpose_ages_out_only_when_rated_low(source):
    d = decide(S, rec(days=400, importance=0.5, source_type=source), NOW, [])  # 0.5 = the client gave no rating
    assert d.action == "keep" and "saved on purpose" in d.reason, d
    assert decide(S, rec(days=400, importance=0.3, source_type=source), NOW, []).action == "archive"


def test_automatic_episodes_and_working_notes_still_age_out():
    assert decide(S, rec(days=400, importance=0.5, source_type="cognition"), NOW, []).action == "archive"
    assert decide(S, rec(kind="working", days=400, importance=0.5, source_type="mcp:codex"), NOW, []).action == "archive"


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


# ---------------- ASCII path for neo4j-admin (incident 2026-12-21: `backup` failed on a non-ASCII Linux root) ----------

@pytest.fixture
def ascii_free(tmp_path, monkeypatch):
    """A non-ASCII root on a host without 8.3 names, with its own fallback root and one dump directory."""
    root = tmp_path / "root ü"
    (root / "config").mkdir(parents=True)
    (root / "config" / "settings.toml").write_text(
        f"[paths]\nascii_fallback_root = '{(tmp_path / 'fb').as_posix()}'\n", encoding="utf-8")
    monkeypatch.setattr(backup.procs, "java_safe_path", lambda p: p if str(p).isascii() else None)
    monkeypatch.setattr(backup.procs, "WIN", False)
    d = root / "dump"
    d.mkdir()
    return *load(root), d


def test_dump_goes_through_an_ascii_transfer_directory(ascii_free):
    s, layout, d = ascii_free
    with backup._admin_dir(s, layout, d, load=False) as to:
        assert str(to).isascii() and list(to.iterdir()) == []
        (to / "neo4j.dump").write_bytes(b"dump")
    assert (d / "neo4j.dump").read_bytes() == b"dump" and not to.exists()


def test_failed_dump_leaves_nothing_behind(ascii_free):
    s, layout, d = ascii_free
    with pytest.raises(backup.BackupError), backup._admin_dir(s, layout, d, load=False) as to:
        (to / "neo4j.dump").write_bytes(b"part")
        raise backup.BackupError("neo4j-admin failed")
    assert not to.exists() and list(d.iterdir()) == []


def test_load_reads_a_copy_and_keeps_the_backup(ascii_free):
    s, layout, d = ascii_free
    (d / "neo4j.dump").write_bytes(b"dump")
    with backup._admin_dir(s, layout, d, load=True) as frm:
        assert str(frm).isascii() and (frm / "neo4j.dump").read_bytes() == b"dump"
    assert (d / "neo4j.dump").read_bytes() == b"dump" and not frm.exists()


def test_windows_without_short_names_still_refuses(ascii_free, monkeypatch):
    monkeypatch.setattr(backup.procs, "WIN", True)
    s, layout, d = ascii_free
    with pytest.raises(backup.BackupError, match="set backup.dir to an ASCII path"), \
            backup._admin_dir(s, layout, d, load=False):
        pass
