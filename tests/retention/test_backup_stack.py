"""WP-12 backup/restore on isolated native installs (S15): real daemon + app-owned Neo4j, real `neo4j-admin database
dump/load`, real SQLite backup API, real LanceDB rebuild, real retrieval. No mocks. Run from PowerShell."""
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from humanai import backup
from humanai.contracts import Scope
from humanai.daemon.client import call, cli_token
from humanai.embedding import shared
from humanai.graph import GraphStore
from humanai.lifecycle import control, registry
from humanai.retrieval import Query, RetrievalService, View
from humanai.settings import load
from humanai.vector import VectorIndex

from conftest import cli, make_root, teardown

pytestmark = pytest.mark.integration


def api(root, method, path, body=None):
    s, layout = load(root)
    return call(layout, method, path, body, token=cli_token(s, layout), timeout=s.daemon.client_timeout_seconds)


def remember(root, text, key) -> str:
    return api(root, "POST", "/v1/tools/experience_record", {"idempotency_key": key, "event": {
        "content": text, "occurred_at": datetime.now(timezone.utc).isoformat(), "source_actor": "user",
        "scope": "project", "kind_hint": "semantic"}})["memory_ids"][0]


def test_backup_running_stack_then_isolated_restore_keeps_deletions(root, tmp_path_factory):
    s, layout = load(root)
    code, out = cli(root, "start")
    assert code == 0, out
    try:
        x = remember(root, "the backup canary word is periwinkle", "canary")
        y = remember(root, "the lab door code changes every month", "keeper")

        # recall through the real API path: access metadata moves, confidence and version do not
        before = api(root, "POST", "/v1/tools/memory_get", {"ids": [y]})["records"][0]
        for _ in range(3):
            pkt = api(root, "POST", "/v1/tools/context_get", {"query": "how often does the lab door code change?",
                                                              "scope": "project"})
            assert y in [i["memory_id"] for i in pkt["items"]]
        after = api(root, "POST", "/v1/tools/memory_get", {"ids": [y]})["records"][0]
        assert after["access"]["access_count"] == before["access"]["access_count"] + 3
        assert (after["confidence"], after["record_version"]) == (before["confidence"], before["record_version"])

        pid_before = api(root, "GET", "/v1/status")["pid"]
        code, out = cli(root, "backup")
        assert code == 0, out
        bpath = Path(out.strip().splitlines()[-1])
        assert backup.verify(bpath) == [], out
        man = json.loads((bpath / "manifest.json").read_text(encoding="utf-8"))
        assert man["stack_before"] == {"mode": "on", "daemon": True, "neo4j": True} and man["ledger_reconciled"]
        assert {"neo4j/neo4j.dump", "operations.sqlite3", "data/selfstate.json"} <= set(man["files"])
        assert not any("secrets" in f or "vector" in f for f in man["files"])
        st = api(root, "GET", "/v1/status")  # returned to the state it was in: running
        assert st["pid"] != pid_before and st["source_hash"] == st["source_hash_on_disk"]

        # an interrupted backup (staging, no completion) is never listed as valid
        staged = backup.backups_dir(s, layout) / ".staging-19990101T000000Z-dead00"
        (staged / "neo4j").mkdir(parents=True)
        (staged / "neo4j" / "neo4j.dump").write_bytes(b"partial")
        listing = {Path(b["path"]).name: b for b in backup.list_backups(s, layout)}
        assert listing[bpath.name]["valid"] and not listing[staged.name]["valid"]

        # delete after the backup, rebuild indexes: the deletion ledger records it (content-free)
        assert api(root, "POST", "/v1/memory/delete", {"memory_id": x})["deleted"]
        api(root, "POST", "/v1/reindex")
        assert x in layout.deletions_file.read_text(encoding="utf-8")
        assert "periwinkle" not in layout.deletions_file.read_text(encoding="utf-8")
    finally:  # leave Neo4j running for the in-process retention tests; stop only the daemon
        neo = {e.pid for e in registry.prune(layout) if e.role.startswith("neo4j")}
        control.shutdown(s, layout, s.lifecycle.stop_timeout_seconds, exclude_pids=neo)

    target = tmp_path_factory.getbasetemp() / "restore target ü"
    try:
        make_root(tmp_path_factory.getbasetemp(), target.name)
        code, out = cli(target, "restore", str(bpath))
        assert code == 0, out
        report, _ = json.JSONDecoder().raw_decode(out[out.index("{\n"):])
        assert report["ready"] and report["deletions"]["deleted_again"] >= 1, report
        ts, tl = load(target)
        assert not registry.prune(tl)  # restore leaves the target as it found it (stopped)
        code, out = cli(target, "start", "--neo4j-only")
        assert code == 0, out
        with GraphStore.open(ts, tl) as g:
            ns = ts.auth.default_namespace
            assert g.get_memory(ns, list(Scope), x) is None and g.is_tombstoned(x)
            kept = g.get_memory(ns, list(Scope), y)
            assert kept is not None and str(kept.id) == y and kept.content == "the lab door code changes every month"
            assert kept.provenance.source_event_ids and g.get_event(ns, str(kept.provenance.source_event_ids[0]))
            emb = shared(ts, tl)
            idx = VectorIndex.open_current(ts, tl, emb.version, emb.dim)
            assert idx.generation == report["vector_generation"]
            got = idx.indexed_versions([x, y])
            assert x not in got and got.get(y) == kept.record_version
            rt = RetrievalService(ts, g, idx, emb)
            try:
                view = View(ns, (Scope.project,))
                assert x not in {str(h.record.id) for h in rt.search(Query("periwinkle canary word", view)).hits}
                assert y in {str(h.record.id) for h in rt.search(Query("lab door code", view)).hits}
            finally:
                rt.close()
        assert x in tl.deletions_file.read_text(encoding="utf-8") and tl.ledger.exists()
    finally:
        teardown(target)
        shutil.rmtree(target, ignore_errors=True)
