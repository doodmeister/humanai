"""WP-24 exit: entity matching (proposal docs/proposals/entity-matching.md, decisions.md #64: 1A, 2A, 3A).

Real components only: isolated native Neo4j, embedded LanceDB (see conftest).
"""
import json
import threading
import uuid
from datetime import datetime, timezone

import pytest

from humanai import importexport
from humanai.capture import InvalidMerge, Statement
from humanai.contracts import MCP_TOOLS, AssertionKey, Attribution, ClientKind, EntityAlias, RevisionKind, Scope
from humanai.graph import InvalidWrite
from humanai.graph.migrations import _backfill_names

pytestmark = pytest.mark.integration
P = Scope.project


def ns() -> str:
    return f"t-{uuid.uuid4().hex[:8]}"


def fact(cap, n, subject, value, predicate="lives_in", change=None, actor="user"):
    st = Statement(content=f"{subject} {predicate} {value}.", scope=P, occurred_at=datetime.now(timezone.utc),
                   attribution=Attribution(mode="direct", about=subject), source_actor=actor, change=change,
                   assertion=AssertionKey(subject=subject, predicate=predicate, value=value))
    return cap.remember(n, st, uuid.uuid4().hex)


def rec(store, n, mid):
    return store.get_memory(n, [P], mid)


def life(store, n, mid) -> str:
    return rec(store, n, mid).lifecycle.value


def values(recs) -> list[str]:
    return sorted(r.assertion.value for r in recs)


def ids(xs) -> list[str]:
    return sorted(str(x) for x in xs)


def two_names(cap, n):
    """'Sam lives in Denver' and 'Sam Lee lives in Austin', stored under two names (today: two subjects)."""
    sam, lee = fact(cap, n, "person:sam", "Denver"), fact(cap, n, "person:sam lee", "Austin")
    assert (sam.resolution, lee.resolution) == ("new", "different_subject")
    return sam.memory_id, lee.memory_id


# ---------- 1A: the normal form is the only automatic match ----------

def test_the_normal_form_meets_as_one_subject_and_keeps_the_text(env):
    _, store, cap = env
    n = ns()
    a = fact(cap, n, "Person:Sam", "Denver")
    b = fact(cap, n, "person:sam", "Austin")
    assert (b.resolution, b.disputed_with) == ("unresolved", [a.memory_id])
    assert values(cap.current(n, P, "PERSON:SAM", "Lives-In")) == ["Austin", "Denver"]
    assert rec(store, n, a.memory_id).assertion.subject == "Person:Sam"  # stored as written


def test_the_migration_backfills_names_written_before_it(env):
    _, store, cap = env
    n = ns()
    a = fact(cap, n, "Person:Old Name", "Lima")
    store.driver.execute_query("MATCH (m:Memory {id: $id}) REMOVE m.a_subject_norm, m.a_predicate_norm",
                               {"id": a.memory_id}, database_=store.database)
    assert cap.current(n, P, "person:old name", "lives_in") == []  # a pre-migration node is not found by name
    with store.driver.session(database=store.database) as s:
        _backfill_names(s)
    assert values(cap.current(n, P, "person:old name", "lives_in")) == ["Lima"]


# ---------- merge: operator only, previewed, disputes, never supersedes ----------

def test_a_merge_dry_run_writes_nothing(env):
    _, store, cap = env
    n = ns()
    sam, lee = two_names(cap, n)
    fact(cap, n, "person:sam", "tea", "drinks")
    fact(cap, n, "person:sam lee", "tea", "drinks")
    pv = cap.merge(n, P, "person:sam", "Person:Sam Lee")
    assert not pv.applied and pv.memories == {"person:sam": 2, "person:sam_lee": 2}
    [c] = pv.conflicts
    assert (c.predicate, c.values, ids(c.memory_ids)) == ("lives_in", ["Austin", "Denver"], ids([sam, lee]))
    assert [x.predicate for x in pv.same] == ["drinks"] and pv.same[0].memory_ids == []
    assert cap.aliases(n) == [] and life(store, n, sam) == life(store, n, lee) == "active"


def test_merge_disputes_with_a_question_and_unmerge_restores(env):
    _, store, cap = env
    n = ns()
    sam, lee = two_names(cap, n)
    m = cap.merge(n, P, "person:sam", "person:sam lee", apply=True, idempotency_key="m1")
    assert m.applied and not m.replayed and m.alias.canonical == "person:sam_lee"
    assert life(store, n, sam) == life(store, n, lee) == "disputed"  # never "latest wins"
    assert "'Austin' or 'Denver'" in m.conflicts[0].question
    assert values(cap.current(n, P, "person:sam", "lives_in")) == ["Austin", "Denver"]
    assert values(cap.current(n, P, "person:sam lee", "lives_in")) == ["Austin", "Denver"]
    again = cap.merge(n, P, "person:sam", "person:sam lee", apply=True, idempotency_key="m1")
    assert again.replayed and again.alias.id == m.alias.id and len(cap.aliases(n)) == 1

    dry = cap.unmerge(n, str(m.alias.id))
    assert not dry.applied and ids(dry.restored) == ids([sam, lee]) and cap.aliases(n)[0].lifecycle == "active"
    u = cap.unmerge(n, str(m.alias.id), apply=True)
    assert u.applied and u.alias.lifecycle == "revoked" and u.alias.version == 2 and ids(u.restored) == ids([sam, lee])
    for mid in (sam, lee):
        r = rec(store, n, mid)
        assert (r.lifecycle.value, r.revision.contradicts, r.record_version) == ("active", [], 3)
    assert values(cap.current(n, P, "person:sam", "lives_in")) == ["Denver"]  # the names no longer compete
    assert cap.unmerge(n, str(m.alias.id), apply=True).replayed  # already revoked: reported, not an error


def test_an_unmerge_reaches_search_caches_and_links(env):
    """WP-35 (decisions.md #81): bugs planted by the 2026-12 review that no test caught."""
    s, store, cap = env
    n = ns()
    sam, lee = two_names(cap, n)
    m = cap.merge(n, P, "person:sam", "person:sam lee", apply=True)
    links = lambda: store.driver.execute_query(  # noqa: E731
        "MATCH (a:Memory {namespace: $n})-[r:CONTRADICTS]->() RETURN count(r) AS c", {"n": n},
        database_=store.database).records[0]["c"]
    assert links() == 2 and cap.index.indexed_versions([sam, lee]) == {sam: 2, lee: 2}
    dropped = []
    hook = lambda namespace, mid: dropped.append(mid)  # noqa: E731
    cap.invalidators.append(hook)
    try:
        cap.unmerge(n, str(m.alias.id), apply=True)
    finally:
        cap.invalidators.remove(hook)
    assert ids(dropped) == ids([sam, lee])  # cached packets that still say "disputed" go
    assert cap.index.indexed_versions([sam, lee]) == {sam: 3, lee: 3}  # search at once, not at the next pass
    assert links() == 0


def test_a_weaker_source_never_disputes_a_stronger_one(env):
    _, store, cap = env
    n = ns()
    sam = fact(cap, n, "person:sam", "Denver").memory_id
    guess = fact(cap, n, "person:sam lee", "Austin", actor="assistant").memory_id  # inferred
    m = cap.merge(n, P, "person:sam", "person:sam lee", apply=True)
    assert ids(m.conflicts[0].memory_ids) == [guess]
    assert (life(store, n, sam), life(store, n, guess)) == ("active", "disputed")


def test_writes_after_a_merge_meet_and_unmerge_undoes_a_supersession(env):
    _, store, cap = env
    n = ns()
    sam = fact(cap, n, "person:sam", "Denver").memory_id
    m = cap.merge(n, P, "person:sam", "person:sam lee", apply=True)
    assert m.conflicts == []
    lee = fact(cap, n, "person:sam lee", "Austin", change=RevisionKind.change_over_time)
    assert (lee.resolution, lee.superseded) == ("change_over_time", [sam])
    assert life(store, n, sam) == "superseded"
    assert values(cap.current(n, P, "person:sam", "lives_in")) == ["Austin"]
    u = cap.unmerge(n, str(m.alias.id), apply=True)
    assert ids(u.restored) == ids([sam, lee.memory_id]) and u.changed_since == []
    old, new = rec(store, n, sam), rec(store, n, lee.memory_id)
    assert (old.lifecycle.value, old.valid_to, old.revision.superseded_by) == ("active", None, None)
    assert (new.lifecycle.value, new.revision.supersedes, new.revision.kind) == ("active", [], None)


def test_a_record_changed_since_is_listed_not_touched(env):
    _, store, cap = env
    n = ns()
    sam, lee = two_names(cap, n)
    m = cap.merge(n, P, "person:sam", "person:sam lee", apply=True)
    fix = cap.correct(n, [P], sam, "Sam lives in Boston.", expected_version=2, idempotency_key=uuid.uuid4().hex,
                      value="Boston")
    assert fix.superseded == [sam] and fix.disputed_with == [lee]  # WP-32: Boston or Austin is still open
    assert (life(store, n, fix.memory_id), life(store, n, lee)) == ("disputed", "disputed")
    u = cap.unmerge(n, str(m.alias.id), apply=True)
    assert ids(u.restored) == ids([lee, fix.memory_id]) and ids(u.changed_since) == [sam]
    assert [life(store, n, x) for x in (sam, lee, fix.memory_id)] == ["superseded", "active", "active"]


def test_a_deleted_memory_is_not_restored(env):
    _, store, cap = env
    n = ns()
    sam, lee = two_names(cap, n)
    m = cap.merge(n, P, "person:sam", "person:sam lee", apply=True)
    cap.delete(n, sam, uuid.uuid4().hex)
    u = cap.unmerge(n, str(m.alias.id), apply=True)
    assert ids(u.restored) == [lee] and store.is_tombstoned(sam) and rec(store, n, sam) is None


def test_the_merge_rules(env):
    _, store, cap = env
    n = ns()
    two_names(cap, n)
    m = cap.merge(n, P, "person:sam", "person:sam lee", apply=True)
    assert cap.merge(n, P, "person:samuel lee", "person:sam").alias.canonical == "person:sam_lee"  # into its canonical
    for alias, canonical in (("person:sam lee", "Person:Sam-Lee"),  # same subject after the normal form
                             ("person:sam", "person:x"),  # already merged
                             ("person:sam lee", "person:x"),  # has names merged into it (a chain)
                             ("user", "person:x")):  # the author is never an alias
        with pytest.raises(InvalidMerge):
            cap.merge(n, P, alias, canonical)
    assert cap._group(n, Scope.user, "person:sam") == {"person:sam"}  # another scope: not merged
    assert cap._group(ns(), P, "person:sam") == {"person:sam"}  # another namespace: not merged
    chain = EntityAlias(id=uuid.uuid4(), namespace=n, scope=P, alias="person:x", canonical="person:sam", version=1,
                        lifecycle="active", created_at=datetime.now(timezone.utc))
    with pytest.raises(InvalidWrite):  # the store refuses a chain whoever asks
        store.commit_memories(n, [], [], alias=chain)
    assert [a.id for a in cap.aliases(n)] == [m.alias.id]


def test_a_keyless_record_can_still_be_corrected(env):
    """Regression (found by tests/learning): a correction of a record without an assertion key needs no links."""
    _, store, cap = env
    n = ns()
    st = Statement(content="Chapter one: the build.", scope=P, occurred_at=datetime.now(timezone.utc))
    old = cap.remember(n, st, uuid.uuid4().hex).memory_id
    ack = cap.correct(n, [P], old, "Chapter one: the build, rewritten.", expected_version=1,
                      idempotency_key=uuid.uuid4().hex)
    assert ack.superseded == [old] and life(store, n, old) == "superseded"


def test_writes_under_two_names_serialize(env):
    _, store, cap = env
    n = ns()
    cap.merge(n, P, "person:sam", "person:sam lee", apply=True)
    acks = []
    ts = [threading.Thread(target=lambda a=a: acks.append(fact(cap, n, *a)))
          for a in (("person:sam", "Boston"), ("person:sam lee", "Chicago"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(a.resolution for a in acks) == ["new", "unresolved"]  # neither missed the other
    assert [life(store, n, a.memory_id) for a in acks] == ["disputed", "disputed"]


# ---------- 2A: suggestions, never merges ----------

def test_word_prefix_pairs_are_suggested_and_nothing_else(env):
    _, store, cap = env
    n = ns()
    for subject in ("person:sam", "person:sam lee", "person:john smith", "person:jon smith", "person:johnny",
                    "person:john", "user", "project:sam"):
        fact(cap, n, subject, "x", "likes")
    got = {(x["name"], x["possibly_same_as"]) for x in cap.suggest(n, P)}
    assert got == {("person:sam", "person:sam_lee"), ("person:john", "person:john_smith")}
    assert [x["possibly_same_as"] for x in cap.suggest(n, P, "Person:Sam")] == ["person:sam_lee"]
    assert cap.aliases(n) == []  # suggesting writes nothing
    cap.merge(n, P, "person:sam", "person:sam lee", apply=True)
    assert {x["name"] for x in cap.suggest(n, P)} == {"person:john"}  # a merged pair is no longer suggested


def test_extraction_review_suggests_then_meets_after_a_merge(env, tmp_path):
    from humanai.extraction import ExtractionService
    from humanai.ledger import Ledger
    s, _, cap = env
    n = ns()
    fact(cap, n, "person:sam lee", "Austin")
    ledger = Ledger(tmp_path / "ledger.db")
    try:
        x = ExtractionService(s, cap, ledger)
        cand = {"disposition": "pending", "assertion": {"subject": "person:sam", "predicate": "lives_in",
                                                        "value": "Denver"}}
        before = x._with_meets(n, {"scope": "project"}, cand)
        assert before["meets"]["conflicts"] == [] and [y["possibly_same_as"] for y in before["possibly_same"]] == [
            "person:sam_lee"]
        cap.merge(n, P, "person:sam", "person:sam lee", apply=True)
        after = x._with_meets(n, {"scope": "project"}, cand)
        assert after["possibly_same"] == [] and [y["value"] for y in after["meets"]["conflicts"]] == ["Austin"]
    finally:
        ledger.close()


# ---------- surfaces ----------

def test_no_mcp_tool_merges():
    assert not [t for t in MCP_TOOLS if any(w in t for w in ("entity", "merge", "alias"))]


def test_export_import_round_trip_keeps_the_merge_reversible(env):
    _, store, cap = env
    n = ns()
    sam, lee = two_names(cap, n)
    m = cap.merge(n, P, "person:sam", "person:sam lee", apply=True)
    doc = importexport.export(store, n)
    assert doc["format_version"] == 2 and [a["alias"]["alias"] for a in doc["aliases"]] == ["person:sam"]
    assert sorted(x["memory_id"] for x in doc["aliases"][0]["links"]) == ids([sam, lee])
    store.driver.execute_query("MATCH (x) WHERE x.namespace = $n DETACH DELETE x", {"n": n},
                               database_=store.database)  # a clean install
    rep = importexport.run(cap, store, doc, n, list(Scope), dry_run=False, max_items=50)
    assert rep["valid"] and rep["written"]["alias"] == [str(m.alias.id)], rep
    assert values(cap.current(n, P, "person:sam", "lives_in")) == ["Austin", "Denver"]
    assert ids(cap.unmerge(n, str(m.alias.id), apply=True).restored) == ids([sam, lee])
    v1 = {**doc, "format_version": 1, "aliases": []}
    assert importexport.parse(v1)[1] == []  # a format 1 export still imports (no aliases)


from conftest import run_cli  # noqa: E402


def cli_json(root, *args) -> tuple[int, dict]:
    code, out = run_cli(root, *args)
    return code, json.loads(out[out.index("{"):])


def test_cli_merge_and_unmerge_and_a_non_operator_is_refused(daemon_root):
    for subject, value in (("person:ana", "Lisbon"), ("person:ana ruiz", "Porto")):
        ev = {"content": f"{subject} lives in {value}.", "occurred_at": "2026-01-01T00:00:00Z", "source_actor": "user",
              "scope": "project", "attribution": {"mode": "direct", "about": subject},
              "assertion": {"subject": subject, "predicate": "lives_in", "value": value}}
        code, out = cli_json(daemon_root, "tool", "experience_record", json.dumps({"event": ev, "idempotency_key": subject}))
        assert code == 0, out
    code, sug = cli_json(daemon_root, "entity", "suggest")
    assert code == 0 and [(x["name"], x["possibly_same_as"]) for x in sug["suggestions"]] == [
        ("person:ana", "person:ana_ruiz")], sug
    code, pv = cli_json(daemon_root, "entity", "merge", "person:ana", "person:ana ruiz")
    assert code == 0 and not pv["applied"] and pv["conflicts"][0]["values"] == ["Lisbon", "Porto"], pv
    code, m = cli_json(daemon_root, "entity", "merge", "person:ana", "person:ana ruiz", "--apply", "--reason", "same")
    assert code == 0 and m["applied"], m
    code, ls = cli_json(daemon_root, "entity", "list")
    assert [(a["alias"], a["lifecycle"]) for a in ls["aliases"]] == [("person:ana", "active")], ls
    code, bad = cli_json(daemon_root, "entity", "merge", "person:ana", "person:x")
    assert code == 1 and bad["error"]["code"] == "invalid_argument", bad

    from humanai.auth import ProfileStore
    from humanai.daemon.client import ApiCallError, call
    from humanai.settings import load
    s, layout = load(daemon_root)
    profiles = ProfileStore(s, layout)
    p, _ = profiles.create(ClientKind.claude_code, "default", list(Scope), [], label="not-an-operator")
    try:
        with pytest.raises(ApiCallError) as e:
            call(layout, "POST", "/v1/entity/merge", {"alias": "person:ana ruiz", "canonical": "person:x",
                                                      "apply": True}, token=profiles.read_token(str(p.profile_id)),
                 timeout=30)
        assert e.value.body["error"]["code"] == "scope_denied"
    finally:
        profiles.remove(str(p.profile_id))

    code, u = cli_json(daemon_root, "entity", "unmerge", m["alias"]["id"], "--apply")
    assert code == 0 and u["alias"]["lifecycle"] == "revoked" and len(u["restored"]) == 2, u
