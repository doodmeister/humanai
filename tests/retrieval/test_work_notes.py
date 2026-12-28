"""Recall over notes shaped like a real install (finding 10 of the review, decisions.md #81): long, overlapping, no
structured value, no linked name. Real stores, production settings.
"""
import statistics
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from humanai.capture import Statement
from humanai.contracts import RevisionKind
from humanai.retention import RetentionService
from humanai.retrieval import Query, View
from work_notes import NOTES, QUESTIONS, REMINDER

pytestmark = pytest.mark.integration
DAY0 = datetime.now(timezone.utc) - timedelta(days=20)
SCOPES = ("user", "project", "session")  # what `register` gives a client


def save(env, n, text, day, kind="episodic", scope="project", **kw):
    """As `experience_record` saves it for Claude Code: no assertion, no names, no rating."""
    actor = kw.pop("source_actor", "user" if scope == "user" else "assistant")
    a = env.cap.remember(n, Statement(content=text, scope=scope, occurred_at=DAY0 + timedelta(days=day), kind=kind,
                                      source_actor=actor, source_type="mcp:claude_code", **kw), uuid.uuid4().hex)
    assert a.committed and a.memory_id, a
    return a.memory_id


@pytest.fixture(scope="module")
def notes(env):
    n = f"work-{uuid.uuid4().hex[:8]}"
    return n, {key: save(env, n, text, day, kind, scope) for key, day, kind, scope, text in NOTES}


def view(n):
    return View(n, SCOPES, "user")


def ranks(env, n, ids, find):
    """Question -> place of the right note (1 = first), or None."""
    out = {}
    for text, key in QUESTIONS:
        got = find(text)
        out[text] = got.index(ids[key]) + 1 if ids[key] in got else None
    return out


def found(env, n, text, **kw):
    return [str(h.record.id) for h in env.svc.search(Query(text, view(n), **kw)).hits]


def packet(env, n, text):
    return [str(i.memory_id) for i in env.svc.context(Query(text, view(n))).items]


def test_the_notes_have_the_shape_of_a_real_install(env, notes):
    n, ids = notes
    recs = [r for sc in ("project", "user") for r in env.store.get_memories(n, [sc], list(ids.values())).values()]
    assert len(recs) == len(NOTES) == len(set(ids)) and {k for _, k in QUESTIONS} <= set(ids)
    assert statistics.median(len(r.content) for r in recs) >= 300 and max(len(r.content) for r in recs) >= 500
    assert all(r.assertion is None and not r.entity_refs and r.importance == 0.5 for r in recs)


def test_long_overlapping_notes_are_recalled(env, notes):
    n, ids = notes
    search, pkt = ranks(env, n, ids, lambda t: found(env, n, t)), ranks(env, n, ids, lambda t: packet(env, n, t))
    print("\nsearch", sorted(search.values(), key=str), {t: r for t, r in search.items() if r != 1})
    print("packet", {t: r for t, r in pkt.items() if r != 1})
    assert not {t: r for t, r in search.items() if r is None or r > 5}
    assert not {t: r for t, r in pkt.items() if r is None}


def test_an_open_reminder_heads_packets_until_it_is_closed_and_hides_no_answer(env, notes):
    """Finding 1 on notes of this length: the reminder takes space, never the place of the answer."""
    n, ids = notes
    r = save(env, n, REMINDER, 17, "prospective")
    with_it = {t: packet(env, n, t) for t, _ in QUESTIONS}
    assert all(p[0] == r for p in with_it.values())
    assert not [t for t, k in QUESTIONS if ids[k] not in with_it[t]]
    env.cap.correct(n, list(SCOPES), r, "Done: every item was finished.", 1, uuid.uuid4().hex, close="completed",
                    client="claude_code")
    assert not [t for t, _ in QUESTIONS if packet(env, n, t)[0] == r]


def test_two_months_without_use_archive_none_of_them(env, notes):
    """Finding 5: notes saved on purpose with the default kind and rating do not fade."""
    n, ids = notes
    later = RetentionService(env.s, env.layout, env.cap)
    plan = {d.id: d for d in later.dry_run(namespace=n, days_ahead=61)}
    assert set(ids.values()) <= set(plan) and not [plan[i].reason for i in ids.values() if plan[i].action != "keep"]


def test_a_corrected_long_note_answers_with_its_new_text(env, notes):
    """Finding 2 and 3 without a structured value: only the new version is found, the old one only as history."""
    n = f"work-{uuid.uuid4().hex[:8]}"
    text = {k: x for k, _, _, _, x in NOTES}["fan-control"]
    for k, day, kind, scope, x in NOTES[:8]:
        if k != "fan-control":
            save(env, n, x, day, kind, scope)
    old = save(env, n, text, 4)
    new = env.cap.correct(n, list(SCOPES), old, text.replace("27 degrees", "25 degrees"), 1, uuid.uuid4().hex,
                          client="claude_code").memory_id
    got = found(env, n, "at what temperature do the roof fans switch on?")
    assert got[0] == new and old not in got
    assert env.store.get_memory(n, ["project"], old).revision.kind == RevisionKind.correction
