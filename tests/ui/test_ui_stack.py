"""WP-18 integration: export/import, `humanai demo` and the inspection UI against the real daemon on an isolated
native install (Neo4j + MiniLM + LanceDB). Tests share one install and run in file order; the last one turns it off."""
import http.client
import json
import threading
import urllib.parse
from datetime import datetime, timezone

import pytest

from humanai import importexport as ie
from humanai import ui
from humanai.auth import ProfileStore
from humanai.contracts import ClientKind, Scope
from humanai.daemon.client import call, cli_token
from humanai.lifecycle import registry
from humanai.settings import load

from conftest import cli

pytestmark = pytest.mark.integration
DEMO = {n: str(ie.demo_id("memory:" + n)) for n in ("pref", "fix", "test", "procedure", "dream", "deleted")}


def api(root, method, path, body=None, token=None):
    s, layout = load(root)
    return call(layout, method, path, body, token=token or cli_token(s, layout), timeout=300)


def token_for(root, namespace) -> str:
    s, layout = load(root)
    store = ProfileStore(s, layout)
    p, _ = store.create(ClientKind.cli, namespace, list(Scope), ["operator"], label=f"test:{namespace}")
    return store.read_token(str(p.profile_id))


def export(root, ns) -> dict:
    return api(root, "GET", f"/v1/export?namespace={urllib.parse.quote(ns)}")


def canon(doc: dict) -> dict:
    """An export without its own timestamp, for equality."""
    return {k: v for k, v in doc.items() if k != "exported_at"}


def report(out: str) -> list[dict]:
    """The JSON report objects a CLI import/demo printed, in order."""
    dec, i, found = json.JSONDecoder(), 0, []
    while (i := out.find("{", i)) != -1:
        try:
            obj, end = dec.raw_decode(out, i)
        except ValueError:
            i += 1
            continue
        if isinstance(obj, dict) and "dry_run" in obj:
            found.append(obj)
        i = end
    return found


def test_demo_dry_run_writes_nothing_then_import_preserves_everything_and_repeats_idempotently(root):
    assert export(root, "demo")["memories"] == []
    code, out = cli(root, "demo", "--dry-run")
    assert code == 0, out
    (dry,) = report(out)
    assert dry["dry_run"] and dry["valid"] and dry["counts"]["memory"] == {"create": 5} and dry["written"] is None
    empty = export(root, "demo")
    assert empty["memories"] == empty["events"] == empty["goals"] == empty["tombstones"] == []  # nothing written

    code, out = cli(root, "demo")
    assert code == 0, out
    dry, done = report(out)
    assert dry["dry_run"] and not done["dry_run"] and done["detail"] == "imported"
    assert sorted(done["written"]["memory"]) == sorted(v for k, v in DEMO.items() if k != "deleted")
    assert done["deletions"] == {"deleted_again": 0, "tombstones_added": 1, "already": 0}
    assert done["indexing"] == "indexed" and "browse it: humanai ui --namespace demo" in out

    bundle, got = ie.demo_bundle(), export(root, "demo")
    keep = ("id", "record_version", "scope", "kind", "content", "event_time", "recorded_time", "provenance", "revision",
            "lifecycle", "epistemic_status", "attribution", "assertion", "tags", "namespace")
    by = {m["id"]: m for m in got["memories"]}
    for m in bundle["memories"]:
        assert {k: by[m["id"]][k] for k in keep} == {k: m[k] for k in keep}, m["id"]
    assert [{k: t[k] for k in ("id", "kind", "last_version", "deleted_at")} for t in got["tombstones"]] == \
        [{k: datetime.fromisoformat(t[k]).astimezone(timezone.utc).isoformat() if k == "deleted_at" else t[k]
          for k in ("id", "kind", "last_version", "deleted_at")} for t in bundle["tombstones"]]
    assert {e["id"]: e["content"] for e in got["events"]} == {e["id"]: e["content"] for e in bundle["events"]}
    assert sorted((g["id"], g["version"]) for g in got["goals"]) == sorted((g["id"], g["version"]) for g in bundle["goals"])
    assert [(g["id"], g["version"]) for g in got["goal_versions"]] == [(g["id"], g["version"]) for g in bundle["goal_versions"]]

    code, out = cli(root, "demo")  # repeat: idempotent
    assert code == 0, out
    again = report(out)[-1]
    assert again["written"] == {"memory": [], "event": [], "goal": [], "goal_version": [], "alias": []}
    assert again["counts"]["memory"] == {"unchanged": 5} and again["counts"]["tombstone"] == {"unchanged": 1}
    assert canon(export(root, "demo")) == canon(got)

    tok = token_for(root, "demo")  # real retrieval over the imported records (indexed through the import)
    hits = api(root, "POST", "/v1/tools/memory_search", {"query": "indentation preference"}, tok)["hits"]
    assert DEMO["fix"] in [h["record"]["id"] for h in hits]

    api(root, "POST", "/v1/memory/delete", {"memory_id": DEMO["test"]}, tok)  # deletion wins over a re-import
    code, out = cli(root, "demo")
    assert code == 0, out
    final = report(out)[-1]
    assert {"type": "memory", "id": DEMO["test"], "action": "skipped_deleted",
            "detail": "deleted here; a deleted id is never written again"} in final["items"]
    assert final["written"]["memory"] == []
    assert api(root, "POST", "/v1/tools/memory_get", {"ids": [DEMO["test"]]}, tok)["records"] == []


def test_real_capture_history_exports_and_reimports_idempotently_and_conflicts_elsewhere(root, tmp_path):
    now = datetime.now(timezone.utc).isoformat()
    ev = {"content": "My editor is vim.", "occurred_at": now, "source_actor": "user", "scope": "user",
          "assertion": {"subject": "user", "predicate": "uses_editor", "value": "vim"}}
    first = api(root, "POST", "/v1/tools/experience_record", {"event": ev, "idempotency_key": "wp18-editor"})["memory_ids"][0]
    fixed = api(root, "POST", "/v1/tools/memory_correct", {"memory_id": first, "correction": "My editor is helix.",
                                                           "expected_version": 1})["memory_id"]
    gone = api(root, "POST", "/v1/tools/experience_record", {"event": {**ev, "content": "My cat is called Mitten.",
                                                                      "assertion": None},
                                                             "idempotency_key": "wp18-cat"})["memory_ids"][0]
    api(root, "POST", "/v1/memory/delete", {"memory_id": gone})

    f = tmp_path / "export ü.json"
    code, out = cli(root, "export", str(f))
    assert code == 0 and "format humanai-export v2" in out, out
    doc = json.loads(f.read_text(encoding="utf-8"))
    by = {m["id"]: m for m in doc["memories"]}
    assert by[first]["lifecycle"] == "superseded" and by[first]["revision"]["superseded_by"] == fixed
    assert by[fixed]["revision"]["supersedes"] == [first] and by[fixed]["lifecycle"] == "active"
    assert gone not in by and [t for t in doc["tombstones"] if t["id"] == gone]
    assert "Mitten" not in f.read_text(encoding="utf-8")  # deletion metadata is content-free; source text purged
    assert {e["id"] for e in doc["events"]} >= {x for m in doc["memories"] for x in m["provenance"]["source_event_ids"]}

    code, out = cli(root, "import", str(f), "--dry-run", "--namespace", "elsewhere")
    assert code == 1, out
    (rep,) = report(out)
    assert not rep["valid"] and any("exists in namespace" in e for e in rep["errors"]) and rep["written"] is None
    assert export(root, "elsewhere")["memories"] == []

    code, out = cli(root, "import", str(f))  # back into its own namespace: nothing changes
    assert code == 0, out
    rep = report(out)[-1]
    assert rep["written"] == {"memory": [], "event": [], "goal": [], "goal_version": [], "alias": []}
    assert set(rep["counts"]["memory"]) == {"unchanged"} and canon(export(root, rep["namespace"]))["memories"] == doc["memories"]

    bogus = tmp_path / "bogus.json"
    bogus.write_text(json.dumps({"format": "humanai-export", "format_version": 99}), encoding="utf-8")
    code, out = cli(root, "import", str(bogus))
    assert code == 1 and "not supported" in out, out


class Browser:
    def __init__(self, srv: ui.Server):
        self.srv, self.cookie = srv, None
        self.host = f"127.0.0.1:{srv.server_address[1]}"

    def go(self, method, path, form=None, headers=None):
        c = http.client.HTTPConnection(*self.srv.server_address[:2], timeout=300)
        h = {"Cookie": self.cookie} if self.cookie else {}
        body = urllib.parse.urlencode(form) if form is not None else None
        if method == "POST":
            h |= {"Origin": f"http://{self.host}", "Content-Type": "application/x-www-form-urlencoded"}
        try:
            c.request(method, path, body=body, headers=h | (headers or {}))
            r = c.getresponse()
            out = r.status, dict(r.getheaders()), r.read().decode()
        finally:
            c.close()
        if "Set-Cookie" in out[1]:
            self.cookie = out[1]["Set-Cookie"].split(";")[0]
        return out


@pytest.fixture
def browser(root):
    s, layout = load(root)
    srv = ui.make_server(s, layout, "demo", port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield Browser(srv)
    finally:
        srv.shutdown()
        srv.server_close()


def test_ui_views_and_actions_go_through_the_daemon_api(root, browser):
    tok = token_for(root, "demo")  # the test's own view of the daemon, independent of the UI's profile
    assert browser.go("GET", "/")[0] == 403
    code, h, _ = browser.go("GET", "/login?key=" + browser.srv.login_key)
    assert code == 303 and browser.cookie

    code, _, page = browser.go("GET", "/")
    assert code == 200 and "Budgets (rolling 24 h)" in page and "daily_background_tokens" in page
    assert "Capability health" in page and "projection lag" in page and "Pause" in page

    code, _, page = browser.go("GET", "/memory?q=" + urllib.parse.quote("indentation preference"))
    assert code == 200 and "four spaces" in page and DEMO["fix"][:8] in page
    code, _, page = browser.go("GET", f"/memory/{DEMO['fix']}")
    assert code == 200 and "Provenance" in page and "supersedes" in page and DEMO["pref"][:8] in page
    assert "correction" in page and "Delete this memory" in page

    code, h, _ = browser.go("POST", f"/memory/{DEMO['fix']}/correct",
                            {"correction": "The user prefers two spaces for indentation.", "expected_version": "1",
                             "value": "two spaces"})
    assert code == 303, h
    new = h["Location"].split("?")[0].rsplit("/", 1)[1]
    got = {r["id"]: r for r in api(root, "POST", "/v1/tools/memory_get", {"ids": [DEMO["fix"], new]}, tok)["records"]}
    assert got[DEMO["fix"]]["lifecycle"] == "superseded" and got[new]["revision"]["supersedes"] == [DEMO["fix"]]
    assert got[new]["content"] == "The user prefers two spaces for indentation."
    assert got[new]["assertion"]["value"] == "two spaces"  # WP-32
    assert "name='value'" in browser.go("GET", f"/memory/{new}")[2]
    code, _, page = browser.go("POST", f"/memory/{DEMO['fix']}/correct",  # stale version: the daemon refuses
                               {"correction": "x", "expected_version": "1"})
    assert code == 409 and "version_conflict" in page

    code, h, _ = browser.go("POST", f"/memory/{DEMO['procedure']}/delete", {})
    assert code == 303 and "deleted" in urllib.parse.unquote(h["Location"])
    assert api(root, "POST", "/v1/tools/memory_get", {"ids": [DEMO["procedure"]]}, tok)["records"] == []
    assert browser.go("GET", f"/memory/{DEMO['procedure']}")[0] == 404

    assert browser.go("POST", "/pause", {})[0] == 303 and api(root, "GET", "/v1/status")["paused"] is True
    assert browser.go("POST", "/resume", {})[0] == 303 and api(root, "GET", "/v1/status")["paused"] is False

    code, h, _ = browser.go("POST", "/chat", {"message": "What do you remember about my indentation preference?"})
    assert code == 303
    tid = urllib.parse.unquote(h["Location"]).split("task ")[1].split(":")[0]
    assert api(root, "POST", "/v1/tools/cognition_status", {"task_id": tid}, tok)["task_id"] == tid
    code, _, page = browser.go("GET", "/chat")
    assert code == 200 and "indentation preference" in page and tid[:8] in page
    code, _, page = browser.go("GET", f"/tasks/{tid}")
    assert code == 200 and "Acts" in page and "retriev" in page.lower()

    code, _, page = browser.go("GET", "/goals")
    assert code == 200 and "Ship version 1 of the demo project" in page and "Open jobs" in page
    code, _, page = browser.go("GET", "/history")
    assert code == 200 and "Reflection and dream units" in page and "Reported outcomes" in page

    before = api(root, "GET", "/v1/status")["paused"]
    assert browser.go("POST", "/pause", {}, {"Origin": "http://evil.example"})[0] == 403
    assert browser.go("GET", "/", headers={"Host": f"evil.example:{browser.srv.server_address[1]}"})[0] == 403
    assert api(root, "GET", "/v1/status")["paused"] == before


def test_ui_answers_disabled_and_starts_nothing_while_off(root, browser):
    code, out = cli(root, "off", timeout=180)
    assert "owned processes remaining: 0" in out, out
    browser.go("GET", "/login?key=" + browser.srv.login_key)
    code, _, page = browser.go("GET", "/")
    assert code == 503 and "disabled" in page and "humanai on --start" in page
    assert browser.go("POST", "/pause", {})[0] == 503
    _, layout = load(root)
    assert registry.alive(layout, "daemon") == [] and registry.alive(layout, "neo4j") == []
    with pytest.raises(Exception, match="not running"):  # nothing was started on the UI's behalf
        api(root, "GET", "/v1/status")
