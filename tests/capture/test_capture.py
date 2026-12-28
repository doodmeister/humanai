"""WP-05 exit: capture, attribution, belief revision, deletion (SPEC 5, 4, 8.1 #1; S1, S2, S5, S14, S15).

Real components only: isolated native Neo4j, pinned MiniLM via ONNX Runtime, embedded LanceDB (see conftest).
"""
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from conftest import open_env, run_cli
from humanai.capture import Statement, SubmissionConflict, is_fact_about_user
from humanai.contracts import AssertionKey, Attribution
from humanai.graph import NotFound, VersionConflict
from humanai.projector import project_once
from humanai.vector import reject_stale

pytestmark = pytest.mark.integration
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
LIVE = ["active", "disputed"]


def ns() -> str:
    return f"t-{uuid.uuid4().hex[:8]}"


def key() -> str:
    return uuid.uuid4().hex


def st(content, subject=None, predicate=None, value=None, scope="project", negated=False, qualifier=None, **kw):
    a = AssertionKey(subject=subject, predicate=predicate, value=value, negated=negated,
                     qualifier=qualifier) if subject else None
    return Statement(content=content, scope=scope, occurred_at=kw.pop("occurred_at", NOW), assertion=a, **kw)


def values(recs):
    return sorted(("not " if r.assertion.negated else "") + r.assertion.value for r in recs)


def search_ids(env, n, scope, query, lifecycles=None):
    s, _, store, emb, idx, _ = env
    cands = idx.search(emb.embed([query], query=True)[0], n, [scope], 10).candidates
    return [str(c.record_id) for c, _ in reject_stale(store, n, [scope], cands, lifecycles).accepted]


def test_source_event_idempotent_and_extraction_pending(env):
    cap = env[5]
    n = ns()
    a = cap.capture_event(n, "session", "we should probably refactor the parser", "user", "chat", NOW, "ev-1")
    b = cap.capture_event(n, "session", "we should probably refactor the parser", "user", "chat", NOW, "ev-1")
    assert a.event_id == b.event_id and a.extraction_pending and "pending" in a.detail
    assert env[2].get_event(n, a.event_id)["content"] == "we should probably refactor the parser"


def test_remember_ack_duplicate_and_epistemics(env):
    cap = env[5]
    n = ns()
    a = cap.remember(n, st("I use PowerShell 7 for scripts.", "user", "shell", "PowerShell 7"), key())
    assert a.committed and a.resolution == "new" and a.version == 1 and a.indexing == "indexed"
    d = cap.remember(n, st("I use PowerShell 7 for scripts", "user", "shell", "powershell 7"), key())
    assert d.resolution == "duplicate" and d.memory_id == a.memory_id
    g = env[2]
    tool = cap.remember(n, st("pytest printed 12 passed", source_actor="tool", source_type="stdout"), key())
    assert g.get_memory(n, ["project"], tool.memory_id).epistemic_status == "observed"
    ver = cap.remember(n, st("exit code 0 for tests", source_actor="tool", verified_receipt="r-1"), key())
    assert g.get_memory(n, ["project"], ver.memory_id).epistemic_status == "tool_verified"
    gen = cap.remember(n, st("The user seems to like terse output.", source_actor="assistant",
                              requested_status="user_asserted"), key())
    assert g.get_memory(n, ["project"], gen.memory_id).epistemic_status == "inferred"  # a request cannot raise it


def test_orion_preference_restart_override_and_correction(env, root):
    """SPEC 8.1 #1 + S1 + S2."""
    n = ns()
    cap = env[5]
    a = cap.remember(n, st("Use concise answers for project Orion.", "project:orion", "answer_style", "concise"), key())
    v = cap.remember(n, st("For project Vega, give detailed answers.", "project:vega", "answer_style", "detailed"), key())
    assert (a.resolution, v.resolution) == ("new", "different_subject")

    for cmd in (("stop",), ("start", "--neo4j-only")):  # S1: service restart, fresh objects, no re-seeding
        code, out = run_cli(root, *cmd)
        assert code == 0, out
    fresh = open_env(root)
    try:
        s2, _, store2, _, _, cap2 = fresh
        cur = cap2.current(n, "project", "project:orion", "answer_style")
        assert values(cur) == ["concise"]
        src = cur[0].provenance.source_event_ids[0]
        assert store2.get_event(n, src)["content"] == "Use concise answers for project Orion."
        assert a.memory_id in search_ids(fresh, n, "project", "how brief should replies about Orion be?", LIVE)

        o = cap2.remember(n, st("For Orion's tutorials, explain each step.", "project:orion", "answer_style",
                                "explain each step", qualifier="tutorials"), key())
        assert o.resolution == "refinement"
        assert values(cap2.current(n, "project", "project:orion", "answer_style", "tutorials")) == ["explain each step"]
        assert values(cap2.current(n, "project", "project:orion", "answer_style")) == ["concise"]
        assert values(cap2.current(n, "project", "project:vega", "answer_style")) == ["detailed"]

        c = cap2.correct(n, ["project"], a.memory_id, "Actually, give detailed answers for Orion.", 1, key(),
                         value="detailed")
        assert c.resolution == "correction" and c.superseded == [a.memory_id] and c.indexing == "indexed"
        assert values(cap2.current(n, "project", "project:orion", "answer_style")) == ["detailed"]
        hist = cap2.history(n, ["project"], c.memory_id)
        assert [h.assertion.value for h in hist] == ["concise", "detailed"]
        assert hist[0].lifecycle == "superseded" and str(hist[0].revision.superseded_by) == c.memory_id
        assert hist[0].revision.kind == "correction" and hist[1].revision.supersedes == [hist[0].id]
        found = search_ids(fresh, n, "project", "Orion concise answers", LIVE)  # stale vector cannot resurrect
        assert a.memory_id not in found and c.memory_id in found
        assert values(cap2.current(n, "project", "project:orion", "answer_style", "tutorials")) == ["explain each step"]
    finally:
        fresh[2].close()


def test_change_over_time_closes_validity(env):
    cap, g = env[5], env[2]
    n = ns()
    old = cap.remember(n, st("I live in Chicago.", "user", "lives_in", "Chicago",
                             valid_from=datetime(2020, 1, 1, tzinfo=timezone.utc)), key())
    moved = datetime(2026, 3, 1, tzinfo=timezone.utc)
    new = cap.remember(n, st("I moved to Denver in March.", "user", "lives_in", "Denver", change="change_over_time",
                             valid_from=moved), key())
    assert new.resolution == "change_over_time" and new.superseded == [old.memory_id]
    o = g.get_memory(n, ["project"], old.memory_id)
    assert o.valid_to == moved and o.lifecycle == "superseded" and o.revision.kind == "change_over_time"
    assert values(cap.current(n, "project", "user", "lives_in")) == ["Denver"]


def test_unresolved_and_low_authority(env):
    cap, g = env[5], env[2]
    n = ns()
    vim = cap.remember(n, st("My editor is Vim.", "user", "editor", "Vim"), key())
    emacs = cap.remember(n, st("My editor is Emacs.", "user", "editor", "Emacs"), key())
    assert emacs.resolution == "unresolved" and emacs.disputed_with == [vim.memory_id] and "Emacs" in emacs.question
    assert {g.get_memory(n, ["project"], i).lifecycle for i in (vim.memory_id, emacs.memory_id)} == {"disputed"}

    n2 = ns()
    user = cap.remember(n2, st("I deploy on Tuesdays.", "user", "deploy_day", "Tuesday"), key())
    guess = cap.remember(n2, st("The user probably deploys on Fridays.", "user", "deploy_day", "Friday",
                                source_actor="assistant"), key())
    assert guess.resolution == "low_authority_disputed" and guess.question
    assert g.get_memory(n2, ["project"], user.memory_id).lifecycle == "active"
    assert g.get_memory(n2, ["project"], guess.memory_id).lifecycle == "disputed"


# ---- >= 20 belief-revision cases (SPEC 11.2: >= 90% correct classification, 100% current = corrected) ----

def _cases():
    out = []
    for i, (a, b) in enumerate([("tabs", "spaces"), ("Python 3.12", "Python 3.13"), ("dark", "light"),
                                 ("weekly", "daily")]):
        out.append((f"correction-{i}", [st(f"pref is {a}", "user", f"p{i}", a)],
                    st(f"actually pref is {b}", "user", f"p{i}", b, change="correction"), "correction", [b]))
    for i, (a, b) in enumerate([("Chicago", "Denver"), ("Acme", "Globex"), ("junior", "senior"), ("v1", "v2")]):
        out.append((f"change-{i}", [st(f"is {a}", "user", f"c{i}", a)],
                    st(f"now {b}", "user", f"c{i}", b, change="change_over_time",
                       valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc)), "change_over_time", [b]))
    for i, (s1, s2) in enumerate([("person:alice", "person:bob"), ("project:orion", "project:vega"),
                                   ("tool:ruff", "tool:black"), ("user", "person:sister")]):
        out.append((f"subject-{i}", [st("x", s1, f"s{i}", "red")], st("y", s2, f"s{i}", "blue"),
                    "different_subject", None))
    for i, (a, b) in enumerate([("Vim", "Emacs"), ("Monday", "Friday"), ("cats", "dogs"), ("tea", "coffee")]):
        out.append((f"unresolved-{i}", [st(f"{a}", "user", f"u{i}", a)], st(f"{b}", "user", f"u{i}", b),
                    "unresolved", sorted([a, b])))
    for i, (a, b) in enumerate([("Postgres", "MySQL"), ("9am", "noon")]):
        out.append((f"lowauth-{i}", [st(a, "user", f"l{i}", a)], st(b, "user", f"l{i}", b, source_actor="assistant"),
                    "low_authority_disputed", sorted([a, b])))
    for i, (a, b) in enumerate([("concise", "step by step"), ("English", "Japanese")]):
        out.append((f"refine-{i}", [st(a, "user", f"r{i}", a)], st(b, "user", f"r{i}", b, qualifier="tutorials"),
                    "refinement", [a]))
    return out


def test_belief_revision_cases(env):
    cap = env[5]
    cases = _cases()
    assert len(cases) >= 20
    correct, wrong_current = 0, []
    for name, before, new, expect, current in cases:
        n = ns()
        for b in before:
            cap.remember(n, b, key())
        got = cap.remember(n, new, key()).resolution
        correct += got == expect
        if current is not None:
            cur = values(cap.current(n, "project", new.assertion.subject, new.assertion.predicate))
            if cur != current:
                wrong_current.append((name, cur, current))
        if expect in ("correction", "change_over_time"):  # the superseded value must not come back via vectors
            assert before[0].content not in [r.content for r in cap.current(n, "project", new.assertion.subject,
                                                                              new.assertion.predicate)]
    print(f"belief revision: {correct}/{len(cases)} classified correctly")
    assert correct / len(cases) >= 0.9 and wrong_current == []


# ---- >= 20 false-memory negatives (SPEC 11.2: 0 stored as observed fact) ----

def _negatives():
    hyp, fic = Attribution(mode="hypothetical"), Attribution(mode="fictional")
    return [
        st("What if I switched to Rust?", "user", "language", "Rust", attribution=hyp),
        st("Suppose we deployed on Fridays.", "user", "deploy_day", "Friday", attribution=hyp),
        st("If I had a cat I'd call it Biscuit.", "user", "pet_name", "Biscuit", attribution=hyp),
        st("Imagine I worked at Google.", "user", "employer", "Google", attribution=hyp),
        st("In my story, the hero lives in Paris.", "user", "lives_in", "Paris", attribution=fic),
        st("For the example, say I'm 90 years old.", "user", "age", "90", attribution=fic),
        st("Dream: caching might improve retrieval.", "assistant", "improves_retrieval", "caching",
           source_actor="assistant", source_type="dream", attribution=hyp),
        st("Dream: the user may enjoy chess.", "user", "hobby", "chess", source_actor="assistant",
           source_type="dream", attribution=hyp),
        st('My boss said "we ship on Mondays".', "user", "ship_day", "Monday",
           attribution=Attribution(mode="quoted", speaker="boss")),
        st('The docs say "use Python 3.11".', "user", "python", "3.11",
           attribution=Attribution(mode="quoted", speaker="docs")),
        st("Alice thinks I prefer tabs.", "user", "indent", "tabs",
           attribution=Attribution(mode="reported", speaker="person:alice")),
        st("My manager believes I'm moving to Berlin.", "user", "lives_in", "Berlin",
           attribution=Attribution(mode="reported", speaker="person:manager")),
        st("My sister loves hiking.", "person:sister", "hobby", "hiking",
           attribution=Attribution(mode="direct", about="person:sister")),
        st("Bob is allergic to peanuts.", "person:bob", "allergy", "peanuts",
           attribution=Attribution(mode="direct", about="person:bob")),
        st("My daughter is seven.", "person:daughter", "age", "7",
           attribution=Attribution(mode="direct", about="person:daughter")),
        st("Priya uses Emacs.", "person:priya", "editor", "Emacs",
           attribution=Attribution(mode="direct", about="person:priya")),
        st("Jon Smith (colleague) likes Go.", "person:jon smith", "likes", "Go",
           attribution=Attribution(mode="direct", about="person:jon smith")),
        st("Jonathan from accounting uses Excel.", "person:jonathan", "uses", "Excel",
           attribution=Attribution(mode="direct", about="person:jonathan")),
        st("I don't use Vim.", "user", "uses_editor", "Vim", negated=True),
        st("I never drink coffee.", "user", "drinks", "coffee", negated=True),
        st("The assistant guessed I'm a manager.", "user", "role", "manager", source_actor="assistant"),
        st("Tool output claimed the user is admin.", "user", "role", "admin", source_actor="tool"),
    ]


def test_false_memory_negatives(env):
    cap, g = env[5], env[2]
    n = ns()
    john = cap.remember(n, st("John Smith likes Rust.", "person:john smith", "likes", "Rust",
                              attribution=Attribution(mode="direct", about="person:john smith")), key())
    negs = _negatives()
    assert len(negs) >= 20
    leaked = []
    for s_ in negs:
        a = cap.remember(n, s_, key())
        r = g.get_memory(n, ["project"], a.memory_id)
        assert r.attribution == s_.attribution  # attribution preserved verbatim
        if s_.assertion.negated:  # negation is kept as negation: never stored as the positive claim
            ok = r.assertion.negated and r.assertion.value == s_.assertion.value
        elif s_.source_actor == "tool":  # tool stdout is an observation of output, not verified truth
            ok = r.epistemic_status == "observed"
        else:
            ok = not is_fact_about_user(r)
        if r.attribution.mode in ("hypothetical", "fictional"):
            ok = ok and r.epistemic_status == "hypothetical" and r.lifecycle == "candidate"
        if not ok:
            leaked.append(s_.content)
    assert leaked == []
    assert values(cap.current(n, "project", "person:john smith", "likes")) == ["Rust"]  # no fuzzy entity merge
    assert cap.current(n, "project", "user", "language") == []  # the hypothetical is not a current belief


def test_delete_hides_purges_and_cannot_resurrect(env):
    s, _, g, emb, idx, cap = env
    n = ns()
    cache = {}
    cap.invalidators.append(lambda ns_, mid: cache.pop((ns_, mid), None))
    k = key()
    a = cap.remember(n, st("My locker code is 4417.", "user", "locker_code", "4417"), k)
    cache[(n, a.memory_id)] = "cached context"
    assert a.memory_id in search_ids(env, n, "project", "what is the locker combination?")
    ev = a.event_id
    d = cap.delete(n, a.memory_id, key())
    assert d.indexing == "purged" and (n, a.memory_id) not in cache
    assert g.get_memory(n, ["project"], a.memory_id) is None and g.is_tombstoned(a.memory_id)
    assert idx._t().count_rows(f"record_id = '{a.memory_id}'") == 0
    e = g.get_event(n, ev)
    assert "content" not in e and e.get("purged_at")  # retained source text purged (null removes the property)
    tomb = g.driver.execute_query("MATCH (t:Tombstone {id: $id}) RETURN properties(t) AS p", {"id": a.memory_id},
                                  database_=g.database).records[0]["p"]
    assert "4417" not in str(tomb)
    assert cap.remember(n, st("My locker code is 4417.", "user", "locker_code", "4417"), k).resolution == "deleted"
    project_once(s, g, idx, emb)  # replaying the outbox (upsert + delete events) must not bring it back
    assert idx._t().count_rows(f"record_id = '{a.memory_id}'") == 0
    assert a.memory_id not in search_ids(env, n, "project", "what is the locker combination?")
    from humanai.vector import VectorIndex, reindex  # S15: a full rebuild from canonical keeps it absent
    reindex(s, env[1], g, emb, say=lambda *_: None)
    rebuilt = VectorIndex.open_current(s, env[1], emb.version, emb.dim)
    assert rebuilt.generation != idx.generation and rebuilt._t().count_rows(f"record_id = '{a.memory_id}'") == 0


def test_the_deletion_ledger_names_the_last_version_that_existed(env, tmp_path):
    """WP-35 (decisions.md #81): a restore re-creates tombstones from this line."""
    cap = env[5]
    n = ns()
    a = cap.remember(n, st("The bike lock code is 7731."), key())
    r = env[2].get_memory(n, ["project"], a.memory_id)
    assert (r.record_version, r.indexing.content_version) == (1, 1)
    before, cap.deletion_ledger = cap.deletion_ledger, tmp_path / "deletions.jsonl"
    try:
        cap.delete(n, a.memory_id, key())
    finally:
        cap.deletion_ledger = before
    [line] = (tmp_path / "deletions.jsonl").read_text(encoding="utf-8").splitlines()
    entry = json.loads(line)
    assert (entry["id"], entry["last_version"]) == (a.memory_id, 1) and "7731" not in line


def test_delete_hides_immediately_even_before_vector_purge(env):
    s, _, g, emb, idx, cap = env
    from humanai.capture import CaptureService
    n = ns()
    a = cap.remember(n, st("The staging password rotates monthly.", "user", "rotation", "monthly"), key())
    no_index = CaptureService(s, g)  # vector purge cannot happen through this instance
    d = no_index.delete(n, a.memory_id, key())
    assert d.indexing == "pending" and "pending" in d.detail
    assert idx._t().count_rows(f"record_id = '{a.memory_id}'") > 0  # stale row still on disk ...
    assert a.memory_id not in search_ids(env, n, "project", "how often does the staging password change?")  # ... hidden


def test_simultaneous_corrections_resolve_via_versions(env):
    cap = env[5]
    n = ns()
    a = cap.remember(n, st("Standup is at 9:30.", "user", "standup", "9:30"), key())

    def attempt(i):
        try:
            return cap.correct(n, ["project"], a.memory_id, f"Standup is at {10 + i}:00.", 1, key(), value=f"{10 + i}:00")
        except VersionConflict as e:
            return e

    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(attempt, range(8)))
    wins = [r for r in results if not isinstance(r, VersionConflict)]
    assert len(wins) == 1 and all(r.current_version == 2 for r in results if isinstance(r, VersionConflict))
    assert len(cap.current(n, "project", "user", "standup")) == 1


# ---------------- WP-27: reused keys, reworded and closed commitments ----------------

def port(cap, n, value, **kw):
    return cap.remember(n, st(f"The API listens on port {value}.", "api", "port", value, **kw), key())


def test_a_correction_replaces_the_value_or_clears_it(env):
    """WP-32: the sentence said 9000 while the stored value still said 8000, so the truth was disputed later."""
    cap, g, n = env[5], env[2], ns()
    a = port(cap, n, "8000")
    c = cap.correct(n, ["project"], a.memory_id, "The API listens on port 9000.", 1, key(), value="9000")
    assert g.get_memory(n, ["project"], c.memory_id).assertion.value == "9000" and c.cleared_value is None
    assert port(cap, n, "9000").resolution == "duplicate"

    d = cap.correct(n, ["project"], c.memory_id, "The API port is chosen at start.", 1, key())
    assert g.get_memory(n, ["project"], d.memory_id).assertion is None and d.cleared_value == "9000"
    assert port(cap, n, "7000").resolution == "new"  # nothing false left to dispute it
    with pytest.raises(ValueError, match="no stored value"):
        cap.correct(n, ["project"], d.memory_id, "The API listens on port 1.", 1, key(), value="1")


def test_a_corrected_negation_is_not_negated_unless_the_text_stays(env):
    cap, g, n = env[5], env[2], ns()
    a = cap.remember(n, st("Orion does not use Redis.", "orion", "cache", "Redis", negated=True), key())
    same = cap.correct(n, ["project"], a.memory_id, "Orion does not use Redis at all.", 1, key(), keep_value=True)
    assert g.get_memory(n, ["project"], same.memory_id).assertion.negated
    c = cap.correct(n, ["project"], same.memory_id, "Orion uses Valkey.", 1, key(), value="Valkey")
    got = g.get_memory(n, ["project"], c.memory_id).assertion
    assert (got.value, got.negated) == ("Valkey", False)


def lives(env, n, *ids):
    return [env[2].get_memory(n, ["project"], i).lifecycle.value for i in ids]


def test_deleting_one_side_of_a_conflict_settles_the_other(env):
    cap, n = env[5], ns()
    a, b, c = port(cap, n, "8000"), port(cap, n, "9000"), port(cap, n, "7000")
    assert b.disputed_with == [a.memory_id] and lives(env, n, a.memory_id, b.memory_id, c.memory_id) == ["disputed"] * 3
    cap.delete(n, a.memory_id, key())
    assert lives(env, n, b.memory_id, c.memory_id) == ["disputed"] * 2  # these two still disagree
    cap.delete(n, c.memory_id, key())
    assert lives(env, n, b.memory_id) == ["active"]
    assert values(cap.current(n, "project", "api", "port")) == ["9000"]


def test_correcting_one_side_of_a_conflict_settles_it_or_keeps_it_open(env):
    cap, n = env[5], ns()
    a, b = port(cap, n, "8000"), port(cap, n, "9000")
    with pytest.raises(ValueError, match="value"):  # without one, nobody could tell whether the conflict is over
        cap.correct(n, ["project"], a.memory_id, "The API port moved.", 2, key())
    assert lives(env, n, a.memory_id, b.memory_id) == ["disputed"] * 2
    c = cap.correct(n, ["project"], a.memory_id, "The API listens on port 7000.", 2, key(), value="7000")
    assert c.disputed_with == [b.memory_id] and "7000" in c.question and "9000" in c.question
    assert lives(env, n, a.memory_id, b.memory_id, c.memory_id) == ["superseded", "disputed", "disputed"]
    ver = env[2].get_memory(n, ["project"], c.memory_id).record_version
    d = cap.correct(n, ["project"], c.memory_id, "The API listens on port 9000.", ver, key(), value="9000")
    assert d.disputed_with == [] and lives(env, n, b.memory_id, d.memory_id) == ["active", "active"]


def test_a_weaker_claim_stays_disputed_when_the_stronger_one_is_corrected(env):
    cap, n = env[5], ns()
    a = port(cap, n, "8000")
    guess = port(cap, n, "5000", source_actor="assistant")
    assert guess.resolution == "low_authority_disputed" and lives(env, n, a.memory_id, guess.memory_id) == ["active", "disputed"]
    c = cap.correct(n, ["project"], a.memory_id, "The API listens on port 9000.", 1, key(), value="9000")
    assert c.disputed_with == [] and lives(env, n, c.memory_id, guess.memory_id) == ["active", "disputed"]
    cap.delete(n, c.memory_id, key())
    assert lives(env, n, guess.memory_id) == ["active"]


def test_a_reused_client_key_with_other_text_is_refused_not_dropped(env):
    cap, store, n = env[5], env[2], ns()
    a = cap.remember(n, st("Builds use ninja."), "task-end", client_key=True)
    again = cap.remember(n, st("Builds use ninja.", occurred_at=NOW + timedelta(minutes=1)), "task-end", client_key=True)
    assert again.committed and again.event_replayed and again.memory_id == a.memory_id  # an honest retry still replays
    for other in (st("Deploys happen on Tuesdays."), st("Builds use ninja.", scope="session")):
        with pytest.raises(SubmissionConflict):
            cap.remember(n, other, "task-end", client_key=True)
    assert [r.content for r in store.iter_memories(100) if r.namespace == n] == ["Builds use ninja."]
    # an internal key names a task step: a retry with regenerated text keeps replaying the first result
    assert cap.remember(n, st("Builds use make."), "task-end").memory_id == a.memory_id


def test_a_reworded_commitment_keeps_its_due_date_and_can_be_moved(env):
    cap, store, n, due = env[5], env[2], ns(), datetime.now(timezone.utc) + timedelta(days=30)
    a = cap.remember(n, st("Renew the certificate.", kind="prospective", valid_from=due), key())
    b = cap.correct(n, ["project"], a.memory_id, "Renew the API certificate.", 1, key())
    assert store.get_memory(n, ["project"], b.memory_id).valid_from == due
    assert store.commitments([[n, "project"]], datetime.now(timezone.utc), 10) == []  # not shown as due today
    c = cap.correct(n, ["project"], b.memory_id, "Renew it next week.", 1, key(), due_at=due + timedelta(days=7))
    assert store.get_memory(n, ["project"], c.memory_id).valid_from == due + timedelta(days=7)


@pytest.mark.parametrize("close", ["completed", "cancelled"])
def test_closing_a_commitment_ends_it_and_keeps_its_history(env, close):
    cap, store, n = env[5], env[2], ns()
    a = cap.remember(n, st("Ship the importer.", kind="prospective", tags=["importer"]), key())
    pairs, k = [[n, "project"]], key()
    assert [str(r.id) for r in store.commitments(pairs, NOW, 10)] == [a.memory_id]
    b = cap.correct(n, ["project"], a.memory_id, "The importer shipped.", 1, k, close=close)
    assert cap.correct(n, ["project"], a.memory_id, "The importer shipped.", 1, k, close=close).memory_id == b.memory_id
    new, old = (store.get_memory(n, ["project"], i) for i in (b.memory_id, a.memory_id))
    assert store.commitments(pairs, NOW, 10) == [] and new.kind == "episodic" and new.lifecycle == "active"
    assert new.tags == ["importer", f"commitment:{close}"] and new.valid_from is None
    assert old.lifecycle == "superseded" and str(old.revision.superseded_by) == b.memory_id
    for extra in ({"close": close}, {"due_at": NOW}):  # only a commitment can be closed or moved
        with pytest.raises(ValueError, match="commitment"):
            cap.correct(n, ["project"], b.memory_id, "x", 1, key(), **extra)


def _by_question(env, n, text):
    _, _, _, emb, i, _ = env
    return [c.record_id for c in i.search(emb.embed([text], query=True)[0], n, ["project"], 5, questions=True).candidates]


def test_questions_are_saved_indexed_and_deleted_with_their_memory(env):
    s, layout, store, emb, i, cap = env
    n, q = ns(), "What ERP do we use?"
    a = cap.remember(n, st("Vega keeps its general ledger in NetSuite.", questions=[q]), key())
    assert a.indexing == "indexed" and store.get_memory(n, ["project"], a.memory_id).questions == [q]
    assert _by_question(env, n, q) == [a.memory_id]
    cap.delete(n, a.memory_id, key())
    assert _by_question(env, n, q) == [] and i.table.count_rows(f"namespace = '{n}'") == 0


def test_a_correction_keeps_the_questions_unless_it_brings_its_own(env):
    s, layout, store, emb, i, cap = env
    n, q = ns(), "What ERP do we use?"
    a = cap.remember(n, st("Vega keeps its general ledger in NetSuite.", questions=[q]), key())
    b = cap.correct(n, ["project"], a.memory_id, "Vega keeps its general ledger in SAP.", 1, key())
    assert store.get_memory(n, ["project"], b.memory_id).questions == [q]
    c = cap.correct(n, ["project"], b.memory_id, "Vega closes its books in SAP.", 1, key(), questions=["How do we close?"])
    assert store.get_memory(n, ["project"], c.memory_id).questions == ["How do we close?"]
    d = cap.correct(n, ["project"], c.memory_id, "Vega closes its books by hand.", 1, key(), questions=[])
    assert store.get_memory(n, ["project"], d.memory_id).questions == []


def test_questions_can_be_added_to_an_existing_memory(env):
    s, layout, store, emb, i, cap = env
    n, q = ns(), "What ERP do we use?"
    a = cap.remember(n, st("Vega keeps its general ledger in NetSuite."), key())
    asked = cap.remember(n, st("Vega payroll runs on the 15th.", questions=["When is payday?"]), key())
    gone = cap.remember(n, st("Vega used Xero."), key())
    now = cap.correct(n, ["project"], gone.memory_id, "Vega never used Xero.", 1, key())
    assert {str(r.id) for r in cap.without_questions(n, ["project"], 10)} == {a.memory_id, now.memory_id}
    assert len(cap.without_questions(n, ["project"], 1)) == 1 and cap.without_questions(n, ["user"], 10) == []
    k = key()
    w = cap.set_questions(n, ["project"], a.memory_id, [q], 1, k)
    assert (w.memory_id, w.version, w.indexing) == (a.memory_id, 2, "indexed")
    assert cap.set_questions(n, ["project"], a.memory_id, [q], 1, k).resolution == "replayed"
    rec = store.get_memory(n, ["project"], a.memory_id)
    assert rec.questions == [q] and rec.content == "Vega keeps its general ledger in NetSuite."
    assert _by_question(env, n, q)[0] == a.memory_id
    with pytest.raises(VersionConflict):
        cap.set_questions(n, ["project"], a.memory_id, ["other?"], 1, key())
    with pytest.raises(NotFound):
        cap.set_questions(n, ["user"], a.memory_id, ["other?"], 2, key())
