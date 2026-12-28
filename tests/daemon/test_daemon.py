"""WP-07 integration: the real daemon on an isolated native install (root with a space, `ü`, `漢`).

Real Neo4j + MiniLM + LanceDB, CLI clients as separate processes from different working directories.
Run from PowerShell (the graceful Neo4j stop needs a console; see HANDOFF 2026-11-28).
"""
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil
import pytest

from humanai.daemon.client import ApiCallError, call, cli_token
from humanai.embedding import model_dir
from humanai.lifecycle import neo4j, procs, registry, secrets
from humanai.lifecycle.state import read_state
from humanai.settings import load

pytestmark = pytest.mark.integration
ENV = dict(os.environ, PYTHONIOENCODING="utf-8")
SSE_CLIENT = r"""
import sys, urllib.request
from humanai.daemon.client import cli_token, endpoint
from humanai.settings import load
s, layout = load(sys.argv[1])
meta = endpoint(layout)
req = urllib.request.Request(f"http://{meta['host']}:{meta['port']}/v1/events",
                             headers={"Authorization": "Bearer " + cli_token(s, layout)})
with urllib.request.urlopen(req, timeout=120) as r:
    for line in r:
        print(line.decode().strip(), flush=True)
"""


FAST = "[daemon]\ntick_seconds = 1\n[purge]\ncheck_seconds = 2\nmin_age_seconds = 5\n"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_settings(root: Path, extra: str = "") -> None:
    base = (root / "config" / "base.toml").read_text(encoding="utf-8")
    (root / "config" / "settings.toml").write_text(base + extra, encoding="utf-8")


def make_root(base: Path, name: str, neo4j_lines: list[str]) -> Path:
    r = base / name
    (r / "config").mkdir(parents=True)
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    lines = ["[neo4j]", *neo4j_lines, 'checkpoint_interval = "2s"']
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    (r / "config" / "base.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    write_settings(r, FAST)
    s, layout = load(r)
    m = s.embedding.models[s.embedding.active]
    shutil.copytree(model_dir(load()[1], m), model_dir(layout, m))  # pinned model, SHA-256 re-verified on load
    return r


def cli(root: Path, *args: str, cwd: Path | None = None, timeout: float = 300) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True, cwd=cwd,
                       timeout=timeout, encoding="utf-8", errors="replace", env=ENV)
    return r.returncode, r.stdout + r.stderr


def tool(root: Path, name: str, body: dict, cwd: Path | None = None) -> tuple[int, dict]:
    rc, out = cli(root, "tool", name, json.dumps(body), cwd=cwd)
    return rc, json.loads(out)


def status_json(root: Path, cwd: Path | None = None) -> dict:
    rc, out = cli(root, "status", cwd=cwd)
    assert rc == 0, out
    line = [x for x in out.splitlines() if '"status_json"' in x]
    assert line, out
    return json.loads(line[0])["status_json"]


def next_data(q: queue.Queue, timeout: float = 30) -> str:
    end = time.monotonic() + timeout
    while True:
        line = q.get(timeout=max(0.1, end - time.monotonic()))
        if line.startswith("data:"):
            return line


def wait_until(pred, timeout: float, what: str):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if v := pred():
            return v
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture(scope="module")
def roots(tmp_path_factory):
    base = tmp_path_factory.getbasetemp()
    a = make_root(base, "daemon root ü 漢", [f"bolt_port = {free_port()}"])
    cwd1, cwd2 = base / "client one", base / "client two ü 漢"
    cwd1.mkdir()
    cwd2.mkdir()
    rc, out = cli(a, "install", timeout=900)
    assert rc == 0, out
    yield a, cwd1, cwd2
    for r in base.glob("daemon root*"):  # safety net: never leave owned processes behind
        cli(r, "off", timeout=180)


def test_start_status_two_clients_one_daemon(roots):
    root, cwd1, cwd2 = roots
    rc, out = cli(root, "start")
    assert rc == 0 and "neo4j: ready" in out and "daemon: ready" in out, out
    rc, out = cli(root, "status", cwd=cwd1)
    assert rc == 0, out
    for needle in ("daemon     pid", "neo4j      pid", "cpu ", "rss ", "cold start:", "neo4j_ready_seconds",
                   "embedding_load_seconds", "daemon_ready_seconds", "vector owner: pid"):
        assert needle in out, (needle, out)
    a, b = status_json(root, cwd1), status_json(root, cwd2)
    assert a["pid"] == b["pid"] == a["vector_owner_pid"] == b["vector_owner_pid"]
    assert a["source_hash"] == a["source_hash_on_disk"]
    assert [e.pid for e in registry.alive(load(root)[1], "daemon") if e.role == "daemon"] == [a["pid"]]
    # client 1 writes, client 2 (other cwd, space + non-ASCII) reads it through the same daemon
    rc, w = tool(root, "experience_record", {"event": {"content": "the build server for Orion is called Kestrel",
                                                      "occurred_at": "2026-11-30T09:00:00Z", "source_actor": "user"},
                                            "idempotency_key": "two-clients"}, cwd=cwd1)
    assert rc == 0 and w["indexing_status"] == "indexed", w
    rc, pkt = tool(root, "context_get", {"query": "what is Orion's build server called?"}, cwd=cwd2)
    assert rc == 0 and w["memory_ids"][0] in [i["memory_id"] for i in pkt["items"]], pkt


def test_s1_recall_after_restart_through_daemon(roots):
    root, cwd1, cwd2 = roots
    rc, w = tool(root, "experience_record", {"event": {"content": "Use concise answers for project Orion",
                                                      "occurred_at": "2026-11-30T09:05:00Z", "source_actor": "user",
                                                      "kind_hint": "semantic", "scope": "project"},
                                            "idempotency_key": "s1-pref"}, cwd=cwd1)
    assert rc == 0, w
    rc, out = cli(root, "stop")
    assert rc == 0 and "owned processes remaining: 0" in out, out
    rc, out = cli(root, "start")
    assert rc == 0 and "daemon: ready" in out, out
    rc, pkt = tool(root, "context_get", {"query": "how should I answer questions about Orion?", "scope": "project"},
                   cwd=cwd2)
    assert rc == 0, pkt
    assert pkt["items"][0]["memory_id"] == w["memory_ids"][0], pkt
    assert w["event_id"] in pkt["evidence_ids"], "recalled without its original source event"


def test_s14_idempotency_and_versions(roots):
    root, cwd1, _ = roots
    s, layout = load(root)
    body = {"event": {"content": "the Orion deploy window is Tuesday", "occurred_at": "2026-11-30T09:10:00Z",
                      "source_actor": "user"}, "idempotency_key": "s14"}
    _, first = tool(root, "experience_record", body, cwd=cwd1)
    _, again = tool(root, "experience_record", body, cwd=cwd1)
    assert again["replayed"] and again["memory_ids"] == first["memory_ids"] and again["event_id"] == first["event_id"]
    mid, token = first["memory_ids"][0], cli_token(s, layout)

    def correct(text):
        try:
            return call(layout, "POST", "/v1/tools/memory_correct",
                        {"memory_id": mid, "correction": text, "expected_version": 1}, token=token)
        except ApiCallError as e:
            return e.body
    with ThreadPoolExecutor(4) as ex:  # duplicate clients racing on one version
        results = list(ex.map(correct, [f"the Orion deploy window is {d}" for d in ("Wednesday", "Thursday", "Friday", "Monday")]))
    wins = [r for r in results if "memory_id" in r]
    losses = [r for r in results if "error" in r]
    assert len(wins) == 1 and len(losses) == 3, results
    assert all(r["error"]["code"] == "version_conflict" and r["error"]["details"]["current_version"] >= 2
               for r in losses), losses
    rc, stale = tool(root, "memory_correct", {"memory_id": mid, "correction": "x", "expected_version": 9})
    assert rc == 1 and stale["error"]["code"] == "version_conflict", stale


def test_reused_key_is_refused_and_a_commitment_can_be_closed_by_a_companion(roots):
    """WP-27 over the tool surface an MCP client has."""
    root, cwd1, _ = roots
    ev = {"content": "Open item: ship the importer", "occurred_at": "2026-11-30T09:10:00Z", "source_actor": "user",
          "kind_hint": "prospective"}
    rc, w = tool(root, "experience_record", {"event": ev, "idempotency_key": "wp27"}, cwd=cwd1)
    assert rc == 0, w
    rc, e = tool(root, "experience_record", {"event": {**ev, "content": "Another note"}, "idempotency_key": "wp27"}, cwd=cwd1)
    assert rc == 1 and e["error"]["code"] == "invalid_argument" and e["error"]["details"]["idempotency_key_reused"], e
    mid = w["memory_ids"][0]

    def items():
        return {i["memory_id"]: i["reason"] for i in tool(root, "context_get", {"query": "favourite colour"})[1]["items"]}
    assert items()[mid] == "commitment due"
    rc, c = tool(root, "memory_correct", {"memory_id": mid, "correction": "The importer shipped", "expected_version": 1,
                                          "close": "completed"}, cwd=cwd1)
    assert rc == 0 and c["supersedes"] == mid, c
    got = items()
    assert mid not in got and got.get(c["memory_id"]) != "commitment due", got
    rc, e = tool(root, "memory_correct", {"memory_id": c["memory_id"], "correction": "x", "expected_version": 1,
                                          "close": "completed"}, cwd=cwd1)
    assert rc == 1 and e["error"]["code"] == "invalid_argument", e


def test_a_client_sees_a_conflict_and_settles_it(roots):
    """WP-32 over the tool surface an MCP client has."""
    root, cwd1, _ = roots

    def record(value):
        rc, w = tool(root, "experience_record", {"event": {
            "content": f"The gateway port is {value}", "occurred_at": "2026-11-30T09:10:00Z", "source_actor": "user",
            "kind_hint": "semantic", "assertion": {"subject": "gateway", "predicate": "port", "value": value}},
            "idempotency_key": f"wp32-{value}"}, cwd=cwd1)
        assert rc == 0, w
        return w
    a, b = record("8000"), record("9000")
    assert a["disputed_with"] == [] and a["question"] is None
    assert b["disputed_with"] == a["memory_ids"] and "8000" in b["question"] and "9000" in b["question"], b
    body = {"memory_id": a["memory_ids"][0], "correction": "The gateway port is 9000", "expected_version": 2}
    rc, e = tool(root, "memory_correct", body, cwd=cwd1)
    assert rc == 1 and e["error"]["code"] == "invalid_argument" and "value" in e["error"]["message"], e
    rc, c = tool(root, "memory_correct", {**body, "value": "9000"}, cwd=cwd1)
    assert rc == 0 and c["supersedes"] == body["memory_id"] and c["disputed_with"] == [] and c["cleared_value"] is None, c
    got = tool(root, "memory_get", {"ids": [c["memory_id"], b["memory_ids"][0]]})[1]["records"]
    assert [(r["lifecycle"], r["assertion"]["value"]) for r in got] == [("active", "9000")] * 2, got


def test_questions_travel_through_the_tools_and_can_be_added_later(roots):
    """WP-36 over the tool surface an MCP client has, and the CLI that fills the gap for older memories."""
    root, cwd1, _ = roots

    def record(k, **ev):
        rc, w = tool(root, "experience_record", {"event": {"occurred_at": "2026-12-28T09:00:00Z", "source_actor": "user",
                                                          "kind_hint": "semantic", **ev}, "idempotency_key": k}, cwd=cwd1)
        assert rc == 0, w
        return w["memory_ids"][0]

    def stored(mid):
        return tool(root, "memory_get", {"ids": [mid]})[1]["records"][0]
    a = record("wp36-a", content="Vega keeps its general ledger in NetSuite.", questions=["What ERP do we use?"])
    b = record("wp36-b", content="Vega payroll runs on the 15th.")
    assert stored(a)["questions"] == ["What ERP do we use?"]
    rc, c = tool(root, "memory_correct", {"memory_id": a, "correction": "Vega keeps its ledger in SAP.",
                                          "expected_version": 1, "questions": ["Where is the ledger?"]}, cwd=cwd1)
    assert rc == 0 and stored(c["memory_id"])["questions"] == ["Where is the ledger?"], c
    rc, out = cli(root, "questions", "missing", "--limit", "500")
    rows = json.loads(out)["memories"]
    assert rc == 0 and b in [r["memory_id"] for r in rows] and not {a, c["memory_id"]} & {r["memory_id"] for r in rows}, out
    row = next(r for r in rows if r["memory_id"] == b)
    assert row["content"] == "Vega payroll runs on the 15th." and row["record_version"] == 1
    rc, out = cli(root, "questions", "set", b, "When is payday?", "--version", "1")
    assert rc == 0 and json.loads(out)["indexing_status"] == "indexed", out
    assert stored(b)["questions"] == ["When is payday?"] and stored(b)["record_version"] == 2
    rc, out = cli(root, "questions", "set", b, "When is payday, really?", "--version", "1")
    assert rc == 1 and "version_conflict" in out, out


def test_saved_notes_outlive_the_archive_age_and_archived_ones_can_be_listed(roots):
    """WP-28 over the tool surface and the CLI."""
    root, cwd1, _ = roots
    ev = {"content": "Decision: ship the importer on Fridays", "occurred_at": "2020-01-01T00:00:00Z", "source_actor": "user"}
    ids = {}
    for key, extra in (("unrated", {}), ("passing", {"content": "The lift was slow today", "importance": 0.2})):
        rc, w = tool(root, "experience_record", {"event": {**ev, **extra}, "idempotency_key": f"wp28-{key}"}, cwd=cwd1)
        assert rc == 0, w
        ids[key] = w["memory_ids"][0]

    def plan(*args):
        rc, out = cli(root, "retention", "dry-run", *args)
        assert rc == 0, out
        return {d["id"]: d["action"] for d in json.loads(out)["decisions"]}
    now, later = plan(), plan("--days", "61")
    assert now[ids["unrated"]] == now[ids["passing"]] == "keep"  # backdated, but recorded today
    assert (later[ids["unrated"]], later[ids["passing"]]) == ("keep", "archive")
    rc, out = cli(root, "retention", "archived")
    assert rc == 0 and json.loads(out)["archived"] == [], out
    rc, out = cli(root, "unarchive", ids["passing"], "--version", "1")
    assert rc == 1 and "not archived" in out, out


def test_profiles_revocation_and_scope(roots):
    root, _, _ = roots
    s, layout = load(root)
    rc, out = cli(root, "profile", "create", "--kind", "codex", "--namespace", "default", "--scopes", "session")
    assert rc == 0, out
    prof = json.loads(out)
    token = secrets.read(Path(prof["token_file"]))["token"]
    assert token not in out
    ok = call(layout, "POST", "/v1/tools/memory_search", {"query": "Orion"}, token=token)
    assert ok["mode"] in ("exact", "ann")
    with pytest.raises(ApiCallError) as e:  # narrowing only: session-only profile cannot ask for project
        call(layout, "POST", "/v1/tools/context_get", {"query": "Orion", "scope": "project"}, token=token)
    assert e.value.status == 403 and e.value.code == "scope_denied"
    with pytest.raises(ApiCallError) as e:  # companions cannot use operator routes
        call(layout, "POST", "/v1/pause", token=token)
    assert e.value.code == "scope_denied"
    rc, out = cli(root, "profile", "revoke", prof["profile_id"])
    assert rc == 0, out
    for bad in (token, "", "made-up"):
        with pytest.raises(ApiCallError) as e:
            call(layout, "POST", "/v1/tools/memory_search", {"query": "Orion"}, token=bad or "x")
        assert e.value.status == 401 and e.value.code == "unauthenticated", e.value.body


def test_second_daemon_fails_cleanly(roots):
    root, _, _ = roots
    layout = load(root)[1]
    before = {e.pid for e in registry.alive(layout)}
    for args in (("serve",), ("serve", "--spawned")):
        rc, out = cli(root, *args, timeout=120)
        assert rc == 1 and ("already running" in out or "another daemon" in out), (args, out)
    assert {e.pid for e in registry.alive(layout)} == before


def test_sse_one_client_killed_other_keeps_working(roots):
    root, cwd1, cwd2 = roots
    subs, lines = [], [queue.Queue(), queue.Queue()]
    for i, cwd in enumerate((cwd1, cwd2)):
        p = subprocess.Popen([sys.executable, "-c", SSE_CLIENT, str(root)], cwd=cwd, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, env=ENV, encoding="utf-8")
        threading.Thread(target=lambda p=p, q=lines[i]: [q.put(x) for x in p.stdout], daemon=True).start()
        subs.append(p)
    for q in lines:
        assert '"hello"' in next_data(q, 60)
    wait_until(lambda: status_json(root)["subscribers"] == 2, 30, "two SSE subscribers")
    subs[0].kill()  # by our own handle
    subs[0].wait(timeout=30)
    rc, out = cli(root, "pause", cwd=cwd2)
    assert rc == 0, out
    got = next_data(lines[1])
    assert '"paused": true' in got, got
    assert cli(root, "resume")[0] == 0
    assert '"paused": false' in next_data(lines[1])
    assert status_json(root, cwd2)["subscribers"] == 1
    subs[1].kill()
    subs[1].wait(timeout=30)


def test_idle_daemon_cpu_near_zero(roots):
    root, _, _ = roots
    pid = status_json(root)["pid"]
    p = psutil.Process(pid)
    t0, c0 = time.monotonic(), sum(p.cpu_times()[:2])
    time.sleep(5)
    pct = 100 * (sum(p.cpu_times()[:2]) - c0) / (time.monotonic() - t0)
    assert pct < 2.0, f"idle daemon used {pct:.2f}% CPU"


def test_chat_and_reindex_through_daemon(roots):
    root, cwd1, _ = roots
    rc, out = cli(root, "chat", "what is the Orion build server called?", cwd=cwd1)
    assert rc == 0, out
    turn = json.loads(out)
    assert turn["reply"] is None and any("no reply generated" in x for x in turn["degraded"])  # no fake reply
    assert "Kestrel" in json.dumps(turn["context"]["items"])
    before = status_json(root)["vector_generation"]
    rc, out = cli(root, "reindex", timeout=900)
    assert rc == 0, out
    gen = json.loads(out)["generation"]
    assert gen != before and status_json(root)["vector_generation"] == gen
    rc, pkt = tool(root, "context_get", {"query": "what is Orion's build server called?"}, cwd=cwd1)
    assert rc == 0 and "Kestrel" in json.dumps(pkt["items"]), pkt


def test_deleted_text_leaves_every_file_in_the_data_folder(roots):
    """WP-33: the review's proof. Search every file for the text of a deleted note and find none."""
    root, cwd1, _ = roots
    s, layout = load(root)
    mark = f"ZEBRA{uuid.uuid4().hex}"
    want = [mark.lower().encode(), mark.lower().encode("utf-16-le"), mark.lower().encode("utf-16-be")]
    data = [layout.data, neo4j.resolve_paths(s, layout).data]  # the second is elsewhere when the root is not ASCII

    def files():
        out = []
        for f in {f for d in data for f in d.rglob("*") if f.is_file()}:
            try:
                b = f.read_bytes().lower()
            except FileNotFoundError:  # removed meanwhile
                continue
            except PermissionError:  # Windows refuses to read a held lock (SQLite's -shm holds locks, never rows)
                assert f.name in ("store_lock", "database_lock", "write.lock") or f.name.endswith("-shm"), f
                continue
            out += [f.name] if any(w in b for w in want) else []
        return out
    rc, w = tool(root, "experience_record", {"event": {
        "content": f"The alarm code is {mark}", "occurred_at": "2026-11-30T09:30:00Z", "source_actor": "user",
        "assertion": {"subject": f"alarm {mark}", "predicate": "code", "value": mark}}, "idempotency_key": "wp33"},
        cwd=cwd1)
    assert rc == 0 and files(), w
    d = call(layout, "POST", "/v1/memory/delete", {"memory_id": w["memory_ids"][0]}, token=cli_token(s, layout))
    assert d["indexing_status"] == "purged" and "backups keep it" in d["detail"], d
    try:
        wait_until(lambda: not files(), 60, "the deleted text to leave the files")
    except AssertionError:
        pytest.fail(f"still in {files()}; {status_json(root)['purge']}")
    # the text can be gone from the files while the purge is still filling the space it freed last
    wait_until(lambda: status_json(root)["purge"]["pending_since"] is None, 60, "the purge to finish")
    st = status_json(root)["purge"]
    assert st["error"] is None and st["last"] and not files(), st
    rc, pkt = tool(root, "context_get", {"query": "what is Orion's build server called?"}, cwd=cwd1)
    assert rc == 0 and "Kestrel" in json.dumps(pkt["items"]), pkt


def test_a_failed_indexing_step_is_in_the_log_after_a_restart(roots):
    """WP-29: the log says what failed and where, never what the note said."""
    root, cwd1, _ = roots
    layout = load(root)[1]
    log = layout.logs / "daemon.log"
    assert f"pid {status_json(root)['pid']}" in log.read_text(encoding="utf-8")  # a healthy daemon's log is not empty
    table = next((layout.vector / status_json(root)["vector_generation"]).glob("*.lance"))
    aside = table.with_name(table.name + ".aside")
    table.rename(aside)  # the index cannot be read or written
    table.write_text("not a table", encoding="utf-8")
    try:
        rc, w = tool(root, "experience_record", {"event": {"content": "zebra-note: the spare key is under the fern",
                                                          "occurred_at": "2026-11-30T09:20:00Z", "source_actor": "user"},
                                                "idempotency_key": "wp29"}, cwd=cwd1)
        assert rc == 0 and w["indexing_status"] == "failed", w  # the note itself is safe
        wait_until(lambda: "background pass failed" in log.read_text(encoding="utf-8"), 60, "the projector's failure")
    finally:
        table.unlink()
        aside.rename(table)
    wait_until(lambda: status_json(root)["projection_lag"] == 0, 60, "the projector to catch up")
    assert cli(root, "stop")[0] == 0
    rc, out = cli(root, "start")
    assert rc == 0, out
    old = log.with_name("daemon.log.1").read_text(encoding="utf-8")
    assert "ERROR" in old and "Traceback" in old and "humanai.capture: indexing of" in old, old
    assert "humanai.daemon: background pass failed" in old and "in project_once" in old, old
    assert "humanai.daemon: stopping: reason stop" in old, old
    assert "zebra" not in old, old


def test_crash_is_recorded_and_daemon_restarts(roots):
    root, _, _ = roots
    layout = load(root)[1]
    neo = registry.alive(layout, "neo4j")
    procs.force_kill(registry.alive(layout, "daemon"))  # by registry PID + start time
    rc, out = cli(root, "start")
    assert rc == 0 and "neo4j: already running" in out and "daemon: ready" in out, out
    assert read_state(layout)["last_shutdown_reason"] == "crash"
    assert {e.pid for e in registry.alive(layout, "neo4j")} == {e.pid for e in neo}


def test_stop_drains_and_records_reason(roots):
    root, _, _ = roots
    layout = load(root)[1]
    rc, out = cli(root, "stop")
    assert rc == 0, out
    assert "daemon:" in out and "graceful shutdown requested (reason stop)" in out, out
    assert "force-terminated after timeout: -" in out and "owned processes remaining: 0" in out, out
    st = read_state(layout)
    assert st["mode"] == "stopped" and st["last_shutdown_reason"] == "stop"
    assert st["last_drain"]["reason"] == "stop" and st["last_drain"]["interrupted"] == []
    assert secrets.read(layout.daemon_file)["clean_exit"] == "stop"


def test_idle_clock_starts_when_the_daemon_can_serve(roots):
    """Incident (WP-21 gate run, decisions.md #53): the idle window counted startup, so a window shorter than the
    startup stopped a fresh daemon before its first client request (and an on-demand start answered nobody)."""
    root, cwd1, _ = roots
    cli(root, "stop")
    rc, out = cli(root, "start")
    assert rc == 0, out
    try:
        st = status_json(root, cwd1)  # status is not activity
        # both clocks started together before the fix; now idle starts after the stores and the model are open
        assert st["idle_seconds"] < st["uptime_seconds"] - 1, (st["idle_seconds"], st["uptime_seconds"])
    finally:
        cli(root, "stop")


def test_idle_shutdown_stops_daemon_and_owned_neo4j(roots):
    root, cwd1, _ = roots
    layout = load(root)[1]
    write_settings(root, "[daemon]\ntick_seconds = 1\n[lifecycle]\nidle_shutdown_minutes = 0.1\n")  # 6 s window
    rc, out = cli(root, "start")
    assert rc == 0, out
    t_active = time.monotonic()
    while time.monotonic() - t_active < 12:  # client requests keep it up past the window
        assert tool(root, "memory_search", {"query": "Orion"}, cwd=cwd1)[0] == 0
        time.sleep(1)
    assert registry.alive(layout, "daemon"), "daemon stopped while clients were active"
    # status polling does not count as activity: it idles out while we watch
    wait_until(lambda: not registry.alive(layout), 90, "idle shutdown of daemon and owned Neo4j")
    st = read_state(layout)
    assert st["mode"] == "on" and st["last_shutdown_reason"] == "idle", st
    assert secrets.read(layout.daemon_file)["clean_exit"] == "idle"
    write_settings(root, "[daemon]\ntick_seconds = 1\n")


def test_idle_shutdown_leaves_user_managed_neo4j(roots, tmp_path_factory):
    owner, _, _ = roots
    rc, out = cli(owner, "start")  # plays the user's own Neo4j for the external install
    assert rc == 0, out
    s_own, l_own = load(owner)
    neo = registry.alive(l_own, "neo4j")
    ext = make_root(tmp_path_factory.getbasetemp(), "daemon root external",
                    ['mode = "external"', f'external_uri = "bolt://127.0.0.1:{s_own.neo4j.bolt_port}"'])
    secrets.write(load(ext)[1].secrets_file, secrets.read(l_own.secrets_file))
    write_settings(ext, "[daemon]\ntick_seconds = 1\n[lifecycle]\nidle_shutdown_minutes = 0.1\n")
    rc, out = cli(ext, "start")
    assert rc == 0 and "external, not owned" in out and "daemon: ready" in out, out
    l_ext = load(ext)[1]
    wait_until(lambda: not registry.alive(l_ext), 90, "external install's daemon idle shutdown")
    assert read_state(l_ext)["last_shutdown_reason"] == "idle"
    assert all(e.process() for e in neo), "idle shutdown stopped a Neo4j it does not own"
    rc, out = cli(owner, "off")
    assert rc == 0 and "owned processes remaining: 0" in out, out
