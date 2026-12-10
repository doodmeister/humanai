"""WP-18 unit tests (pure; a fake API stands in for the daemon in the UI guard tests)."""
import ast
import copy
import http.client
import threading
import urllib.parse
from pathlib import Path

import pytest

from humanai import importexport as ie
from humanai import ui
from humanai.contracts import Scope

pytestmark = pytest.mark.unit
ALL = list(Scope)


def empty() -> dict:
    return {"memory": {}, "event": {}, "goal": {}, "tombstoned": set()}


def planned(raw: dict, ns: str = "target", present: dict | None = None, allowed=ALL) -> dict:
    doc, errors = ie.parse(raw)
    assert doc is not None, errors
    return ie.plan(ie.remap(doc, ns), ns, allowed, present or empty(), 1000)


def action(rep: dict, rid) -> str:
    """Unchanged records are counted, not listed."""
    return next((i["action"] for i in rep["items"] if i["id"] == str(rid)), "unchanged")


def test_demo_bundle_is_a_valid_export_with_every_kind_of_history():
    raw = ie.demo_bundle()
    doc, errors = ie.parse(raw)
    assert errors == [] and doc.format == "humanai-export" and doc.format_version == 2
    by = {str(m.id): m for m in doc.memories}
    old, new = by[str(ie.demo_id("memory:pref"))], by[str(ie.demo_id("memory:fix"))]
    assert old.lifecycle == "superseded" and old.revision.superseded_by == new.id and old.record_version == 2
    assert new.revision.supersedes == [old.id] and new.revision.kind == "correction"
    assert {str(e.id) for e in doc.events} >= {str(x) for m in doc.memories for x in m.provenance.source_event_ids}
    dream = by[str(ie.demo_id("memory:dream"))]
    assert dream.epistemic_status == "hypothetical" and dream.attribution.mode == "hypothetical"
    assert by[str(ie.demo_id("memory:procedure"))].lifecycle == "candidate"
    assert [g.version for g in doc.goal_versions] == [1] and {g.version for g in doc.goals} == {1, 2}
    t = raw["tombstones"][0]
    assert set(t) <= {"id", "namespace", "record_type", "kind", "last_version", "deleted_at", "from_ledger"}  # no content
    assert ie.demo_bundle() == raw  # deterministic: ids and times
    assert all(m.namespace == "demo" for m in doc.memories)


def test_parse_rejects_wrong_format_version_and_invalid_records():
    raw = ie.demo_bundle()
    assert ie.parse({"format": "other"})[0] is None
    bad = {**raw, "format_version": 3}
    assert "not supported" in ie.parse(bad)[1][0]
    assert ie.parse({**raw, "format_version": 1})[1] == []  # WP-24: a format 1 export still imports
    broken = copy.deepcopy(raw)
    broken["memories"][0]["confidence"] = 7
    doc, errors = ie.parse(broken)
    assert doc is None and any("confidence" in e for e in errors)
    naive = copy.deepcopy(raw)
    naive["events"][0]["occurred_at"] = "2026-01-01T00:00:00"
    assert any("timezone" in e for e in ie.parse(naive)[1])


def test_plan_actions_per_record_and_namespace_remap():
    raw = ie.demo_bundle()
    rep = planned(raw)
    assert rep["valid"] and rep["counts"]["memory"] == {"create": 5} and rep["counts"]["tombstone"] == {"tombstone": 1}
    assert rep["counts"]["event"] == {"create": 3} and rep["counts"]["goal"] == {"create": 2}
    doc = ie.remap(ie.parse(raw)[0], "elsewhere")
    assert {m.namespace for m in doc.memories} | {g.namespace for g in doc.goals} | {e.namespace for e in doc.events} \
        | {t.namespace for t in doc.tombstones} | {g.namespace for g in doc.goal_versions} == {"elsewhere"}
    pref, fix, test, proc, dream = (str(ie.demo_id("memory:" + n)) for n in ("pref", "fix", "test", "procedure", "dream"))
    gone = str(ie.demo_id("memory:deleted"))
    p = empty()
    p["memory"] = {pref: ("target", 1), fix: ("target", 1), test: ("target", 3), gone: ("target", 1)}
    p["tombstoned"] = {proc}
    p["event"] = {str(ie.demo_id("event:pref")): "target"}
    rep = planned(raw, present=p)
    assert rep["valid"], rep["errors"]
    assert (action(rep, pref), action(rep, fix), action(rep, test), action(rep, proc), action(rep, dream)) == \
        ("update", "unchanged", "kept_newer", "skipped_deleted", "create")
    assert action(rep, gone) == "delete"  # the export's deletion is applied here too
    assert rep["counts"]["event"] == {"unchanged": 1, "create": 2}
    assert all(i["action"] != "unchanged" for i in rep["items"])  # listed items are the changes; counts cover all
    p2 = empty()
    p2["tombstoned"] = {gone}
    assert planned(raw, present=p2)["counts"]["tombstone"] == {"unchanged": 1}


def test_plan_errors_block_the_import():
    raw = ie.demo_bundle()
    fix = str(ie.demo_id("memory:fix"))
    p = empty()
    p["memory"] = {fix: ("someone-else", 1)}
    rep = planned(raw, present=p)
    assert not rep["valid"] and "exists in namespace 'someone-else'" in rep["errors"][0]
    dup = copy.deepcopy(raw)
    dup["memories"].append(dup["memories"][1])
    assert any("duplicate id" in e for e in planned(dup)["errors"])
    both = copy.deepcopy(raw)
    both["tombstones"].append({**both["tombstones"][0], "id": fix})
    assert any("both a record and a tombstone" in e for e in planned(both)["errors"])
    assert any("not allowed" in e for e in planned(raw, allowed=[Scope.user])["errors"])


def test_plan_warns_about_links_it_cannot_create():
    raw = copy.deepcopy(ie.demo_bundle())
    raw["memories"] = [m for m in raw["memories"] if m["id"] != str(ie.demo_id("memory:test"))]
    rep = planned(raw)
    assert rep["valid"] and any("refers to memory" in w and str(ie.demo_id("memory:test")) in w for w in rep["warnings"])


class FakeStore:
    def presence(self, *_):
        return empty()


class FakeCapture:
    def __init__(self):
        self.calls = []

    def import_namespace(self, *a):
        self.calls.append(a)
        return {"written": {"memory": [str(m.id) for m in a[1]]}, "deletions": {}, "indexing": "indexed"}


def test_run_writes_only_a_valid_non_dry_run_through_the_capture_door():
    raw, cap = ie.demo_bundle(), FakeCapture()
    rep = ie.run(cap, FakeStore(), raw, "target", ALL, True, 10)
    assert rep["dry_run"] and rep["valid"] and rep["written"] is None and cap.calls == []
    assert ie.run(cap, FakeStore(), {"format": "x"}, "target", ALL, False, 10)["valid"] is False and cap.calls == []
    assert ie.run(cap, FakeStore(), raw, "target", [Scope.user], False, 10)["written"] is None and cap.calls == []
    rep = ie.run(cap, FakeStore(), raw, "target", ALL, False, 10)
    assert rep["detail"] == "imported" and len(cap.calls) == 1
    ns, mems, events, goals, versions, tombs, aliases = cap.calls[0]
    assert ns == "target" and {m.namespace for m in mems} == {"target"} and len(mems) == 5
    assert {e["namespace"] for e in events} == {"target"} and len(tombs) == 1 and len(versions) == 1


# ---------------- UI ----------------

EVIL = "<script>alert(1)</script>"


def record(content=EVIL) -> dict:
    return ie.demo_bundle()["memories"][1] | {"content": content, "tags": [EVIL]}


def test_every_page_escapes_stored_content():
    task = {"id": "t1", "updated_at": "2026-12-04T00:00:00", "created_at": "2026-12-04T00:00:00", "origin": EVIL,
            "idle_unit": None, "kind": "user_turn", "state": "succeeded", "objective": EVIL, "summary": EVIL}
    st = {"paused": False, "budgets": {EVIL: 1}, "cognition": {"reasoner": EVIL}, "providers": {EVIL: EVIL}}
    pages = [ui.render_health(st, [{"id": EVIL, "kind": EVIL, "target": EVIL, "tool_input": {EVIL: EVIL}}], EVIL),
             ui.render_chat([task]), ui.tasks_table([task]),
             ui.render_search(EVIL, {"hits": [{"record": record(), "score": 1.0, "reason": EVIL}], "mode": "hybrid",
                                     "degraded": [EVIL]}),
             ui.render_record(record(), {str(ie.demo_id("memory:pref")): record()}),
             ui.render_goals([{"goal": ie.demo_bundle()["goals"][0] | {"description": EVIL}, "ready": False,
                               "blocked_reasons": [EVIL]}], [task], [task]),
             ui.render_trace({"task": task, "acts": [], "receipts": [EVIL], "payload": {EVIL: EVIL},
                              "pending_requests": []}),
             ui.page(EVIL, "", EVIL, EVIL)]
    for html in pages:
        assert "<script" not in html.lower() and "&lt;script&gt;" in html


def test_ui_package_talks_only_to_the_daemon_api():
    """No store, ledger, capture or daemon-internal import: every view and action is an HTTP call."""
    src = Path(ui.__file__)
    mods = set()
    for node in ast.walk(ast.parse(src.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
        elif isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
    own = {m for m in mods if m.startswith("humanai")}
    assert own <= {"humanai.daemon.client", "humanai.settings", "humanai.auth", "humanai.contracts"}, own
    assert "urllib.request" not in mods  # the only HTTP client is humanai.daemon.client


class FakeApi:
    def __init__(self):
        self.calls = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/v1/status":
            return {"paused": False, "budgets": {}, "cognition": {}}
        if path == "/v1/requests":
            return {"pending": []}
        return {}


@pytest.fixture
def server(tmp_path):
    srv = ui.Server(("127.0.0.1", 0), FakeApi(), tmp_path / "none.json", "ns")
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def req(srv, method, path, headers=None, body=None):
    c = http.client.HTTPConnection(*srv.server_address[:2], timeout=10)
    try:
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read().decode()
    finally:
        c.close()


def test_ui_requires_login_cookie_own_host_and_same_origin_posts(server):
    assert req(server, "GET", "/")[0] == 403
    assert req(server, "GET", "/login?key=wrong")[0] == 403
    code, h, _ = req(server, "GET", "/login?key=" + urllib.parse.quote(server.login_key))
    assert code == 303 and "HttpOnly" in h["Set-Cookie"] and "SameSite=Strict" in h["Set-Cookie"]
    cookie = {"Cookie": h["Set-Cookie"].split(";")[0]}
    code, h, body = req(server, "GET", "/", cookie)
    assert code == 200 and "Capability health" in body and "script-src" not in h["Content-Security-Policy"]
    host = f"127.0.0.1:{server.server_address[1]}"
    assert req(server, "GET", "/", {**cookie, "Host": "evil.example:80"})[0] == 403  # DNS rebinding
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    before = len(server.api.calls)
    assert req(server, "POST", "/pause", {**cookie, **form})[0] == 403  # no Origin
    assert req(server, "POST", "/pause", {**cookie, **form, "Origin": "http://evil.example"})[0] == 403
    assert req(server, "POST", "/pause", {**form, "Origin": f"http://{host}"})[0] == 403  # no cookie
    assert len(server.api.calls) == before  # nothing reached the daemon
    code, h, _ = req(server, "POST", "/pause", {**cookie, **form, "Origin": f"http://{host}"})
    assert code == 303 and server.api.calls[-1] == ("POST", "/v1/pause", None)
