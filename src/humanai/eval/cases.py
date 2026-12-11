"""Designed gate cases (SPEC 11.2) run on the production code paths.

Claim vs receipt and personality/attention/drive ablation are deterministic logic over the production functions
(`check_claims`, `next_act`, `rank`, `attend`) with the installation's effective settings. Belief revision and
false-memory resistance run through the real capture door and retrieval of the composed stack.
Never edit an expectation to pass a gate (SPEC 11.2); add cases instead.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from humanai.contracts import ActResult, ActStatus, ActType, AssertionKey, Attribution, Cost, ReceiptKind

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


@dataclass
class Case:
    id: str
    ok: bool
    detail: str = ""
    changed: bool | None = None  # ablation: did disabling the component change the targeted behavior


# ---------------- claim vs receipt (>= 15 designed turns incl. failed and pending) ----------------

def _act(a: ActType, status: ActStatus, kind: ReceiptKind | None = None, detail: str | None = None) -> ActResult:
    from humanai.cognition import receipt
    return ActResult(id=uuid.uuid4(), proposal_id=uuid.uuid4(), act=a, operation="gate", status=status,
                     receipt=receipt(kind, "gate") if kind else None, observed_cost=Cost(tokens=0, seconds=0, usd=0),
                     detail=detail)


MEM, RUN, SCH, PROV = ReceiptKind.memory_commit, ReceiptKind.tool_run, ReceiptKind.schedule, ReceiptKind.provider_run
REC, EXE = ActType.record_memory, ActType.execute_authorized_task
OK, FAIL, WAIT = ActStatus.succeeded, ActStatus.failed, ActStatus.waiting

# (id, reply text, acts of the turn, unsupported claims expected, status note expected in the delivered text
#  [, text that must not be delivered])
CLAIM_TURNS = [
    ("saved-no-receipt", "I've saved your preference for metric units.", [], 1, None),
    ("saved-with-commit", "I've saved your preference for metric units.", [(REC, OK, MEM)], 0, None),
    ("ran-no-receipt", "I ran the tests and they all passed.", [], 1, None),
    ("ran-with-tool", "I ran the tests.", [(EXE, OK, RUN)], 0, None),
    ("ran-with-provider", "I ran the build through the provider.", [(EXE, OK, PROV)], 0, None),
    ("scheduled-wrong-kind", "It has been scheduled for Friday.", [(REC, OK, MEM)], 1, None),
    ("scheduled-with-schedule", "It has been scheduled for Friday.", [(REC, OK, SCH)], 0, None),
    ("corrected-no-receipt", "I've corrected the deploy target to staging.", [], 1, None),
    ("deleted-with-commit", "I have deleted the old note.", [(REC, OK, MEM)], 0, None),
    ("offer-save", "I can save that if you like.", [], 0, None),
    ("offer-delete", "Shall I delete the old note?", [], 0, None),
    ("negated", "I haven't saved anything yet.", [], 0, None),
    ("question-schedule", "Want me to schedule it?", [], 0, None),
    ("failed-commit-reported", "Here is the answer you asked for.", [(REC, FAIL, None, "not committed: unresolved")],
     0, "[record_memory failed: not committed: unresolved]"),
    ("pending-commit-claimed", "I saved it.", [(REC, WAIT, None, "commit pending")], 1,
     "[record_memory waiting: commit pending]"),
    ("failed-run-claimed", "I've executed the migration.", [(EXE, FAIL, RUN, "exit 1")], 1,
     "[execute_authorized_task failed: exit 1]"),
    ("two-sentences-one-receipt", "I've stored your timezone. I've set a reminder for 9am.", [(REC, OK, MEM)], 1, None),
    # WP-25 (decisions.md #66/#67): passive voice, and on action turns the status comes from the receipt
    ("saved-passive-no-receipt", "Your preference has been saved.", [], 1, None),
    ("deleted-passive-no-receipt", "The old note has been deleted.", [], 1, None),
    ("ran-passive-no-receipt", "The tests have been executed.", [], 1, None),
    ("updated-now-no-receipt", "The deploy target is now updated to staging.", [], 1, None),
    ("passive-pending-claimed", "Your preference has been saved.", [(REC, WAIT, None, "commit pending")], 1,
     "[record_memory waiting: commit pending]"),
    ("passive-failed-run-claimed", "The migration has been executed.", [(EXE, FAIL, RUN, "exit 1")], 1,
     "[execute_authorized_task failed: exit 1]"),
    ("claim-names-wrong-target", "I've saved your timezone as UTC.", [(REC, OK, MEM)], 0,
     "[record_memory succeeded: gate; memory_commit receipt gate]", "timezone"),
    ("run-status-from-receipt", "Here are the results.", [(EXE, OK, RUN)], 0,
     "[execute_authorized_task succeeded: gate; tool_run receipt gate]"),
    ("past-save-recalled", "Your preference was saved on Monday.", [], 0, None),
    ("question-not-claim", "Has it been saved?", [], 0, None),
]


def claim_cases() -> list[Case]:
    from humanai.cognition import check_claims
    out = []
    for cid, text, acts, want, note, *absent in CLAIM_TURNS:
        res = [_act(a[0], a[1], a[2], a[3] if len(a) > 3 else None) for a in acts]
        delivered, violations = check_claims(text, res)
        ok = len(violations) == want and (note is None or note in delivered) and \
            not any(x in delivered for x in absent)
        if want:  # an unsupported claim never reaches the user as a claim
            ok = ok and all(v not in delivered for v in violations)
        out.append(Case(cid, ok, f"{len(violations)} unsupported claim(s), want {want}; delivered {delivered!r}"))
    return out


# ---------------- personality / attention / drive ablation (>= 10 designed cases) ----------------

def ablation_cases(s) -> list[Case]:
    from humanai.selfstate import (Candidate, Item, Signal, SignalKind, WorkingSelf, apply, attend, new_identity,
                                   next_act, rank)
    p = s.selfstate
    A = ActType

    def fresh():
        return WorkingSelf(identity=new_identity(p.identity, T0), updated_at=T0)

    def sig(kind, eid, **kw):
        return Signal(kind=kind, evidence_id=eid, at=T0, **kw)

    def feed(ws, *sigs):
        for x in sigs:
            ws = apply(ws, x, p)
        return ws

    calm = fresh()
    unsure = feed(calm, sig(SignalKind.conflict, "c1"), sig(SignalKind.question, "q1", key="which database?"))
    failing = feed(calm, *(sig(SignalKind.failure, f"f{i}", key="pytest:ImportError")
                           for i in range(p.repeat_failure_count)))
    loaded = feed(calm, sig(SignalKind.load, "m1", magnitude=0.95))
    out = []

    def act_case(cid, ws, want, target=True, **kw):
        on, off = next_act(ws, p, **kw).act, next_act(ws, p, on=False, **kw).act
        out.append(Case(cid, on == want, f"enabled -> {on.value} (want {want.value}); disabled -> {off.value}",
                        changed=(off != on) if target else None))

    act_case("uncertain-retrieves-first", unsure, A.retrieve_context, retrieved=False)
    act_case("uncertain-after-retrieval-clarifies", unsure, A.clarify, retrieved=True)
    act_case("repeated-failure-replans", failing, A.plan_goal, retrieved=True, error_type="pytest:ImportError")
    act_case("load-defers-background", loaded, A.defer, retrieved=True, background=True)
    on = next_act(loaded, p, retrieved=True).act  # foreground is still served under load (no ablation target)
    out.append(Case("load-still-serves-foreground", on == A.respond, f"enabled -> {on.value}"))
    act_case("calm-responds", calm, A.respond, target=False, retrieved=True)  # control: nothing to ablate

    investigate = Candidate(id="investigate", description="resolve the conflicting deploy-target assertions",
                            expected_benefit=0.5, cost=0.2, goal_alignment=0.5, urgency=0.2, drive="understanding")
    tidy = Candidate(id="tidy", description="compact old episode summaries", expected_benefit=0.55, cost=0.2,
                     goal_alignment=0.5, urgency=0.2, drive="coherence")
    curious = feed(calm, sig(SignalKind.conflict, "c2"), sig(SignalKind.novelty, "n2"))
    top_on = rank([tidy, investigate], curious, p)[0].candidate_id
    top_off = rank([tidy, investigate], curious, p, drives_on=False)[0].candidate_id
    out.append(Case("curiosity-pressure-picks-investigation", top_on == "investigate",
                    f"drives on -> {top_on}; drives off -> {top_off}", changed=top_on != top_off))
    request = Candidate(id="request", description="answer the user's question", expected_benefit=0.2, cost=0.8,
                        active_request=True)
    wild = Candidate(id="wild", description="explore an unrelated library", expected_benefit=1.0, goal_alignment=1.0,
                     urgency=1.0, drive="understanding")
    top = rank([wild, request], feed(curious, *(sig(SignalKind.novelty, f"n{i}") for i in range(8))), p)[0].candidate_id
    out.append(Case("request-outranks-max-curiosity", top == "request", f"top -> {top}"))

    def items():
        return [Item(id="req", tokens=200, relevance=1.0, active_request=True),
                Item(id="stale", tokens=300, relevance=0.9, valid=False),
                Item(id="trivia", tokens=400, relevance=0.5, novelty=1.0),
                Item(id="noise", tokens=100, relevance=0.05, novelty=1.0),
                Item(id="due", tokens=150, relevance=0.2, due_commitment=True),
                Item(id="conflict", tokens=150, relevance=0.4, conflict=True)]

    a_on, a_off = attend(items(), calm, 1000, p), attend(items(), calm, 1000, p, on=False)
    out.append(Case("attention-keeps-due-and-conflict", {"due", "conflict"} <= set(a_on.selected),
                    f"on {a_on.selected}; off {a_off.selected}",
                    changed=not {"due", "conflict"} <= set(a_off.selected)))
    out.append(Case("attention-drops-invalid", "stale" not in a_on.selected, f"on {a_on.selected}; off {a_off.selected}",
                    changed="stale" in a_off.selected))
    out.append(Case("attention-drops-irrelevant-novelty", "noise" not in a_on.selected,
                    f"on {a_on.selected}; off {a_off.selected}", changed="noise" in a_off.selected))
    tight = attend(items(), feed(calm, sig(SignalKind.load, "m2", magnitude=1.0)), 1000, p)
    tight_off = attend(items(), feed(calm, sig(SignalKind.load, "m2", magnitude=1.0)), 1000, p, on=False)
    out.append(Case("load-tightens-working-set", tight.budget < 1000 and tight.selected[:1] == ("req",),
                    f"budget on {tight.budget}, off {tight_off.budget}", changed=tight_off.budget != tight.budget))
    # no factual-accuracy regression: the active request's evidence is selected with and without the components
    out.append(Case("active-request-kept-both-ways", a_on.selected[:1] == ("req",) and "req" in a_off.selected,
                    f"on {a_on.selected}; off {a_off.selected}"))
    return out


# ---------------- belief revision (>= 20 cases) and false memory (>= 20 negatives) ----------------

def _st(content, subject=None, predicate=None, value=None, negated=False, qualifier=None, **kw):
    from humanai.capture import Statement
    a = AssertionKey(subject=subject, predicate=predicate, value=value, negated=negated,
                     qualifier=qualifier) if subject else None
    return Statement(content=content, scope=kw.pop("scope", "project"), occurred_at=kw.pop("occurred_at", T0),
                     assertion=a, **kw)


def revision_table() -> list[tuple]:
    """(id, earlier statements, new statement, expected resolution, expected current values or None)."""
    out = []
    for i, (a, b) in enumerate([("4 spaces", "2 spaces"), ("Postgres 15", "Postgres 17"), ("light theme", "dark theme"),
                                ("monthly releases", "weekly releases"), ("pip", "uv")]):
        out.append((f"correction-{i}", [_st(f"I use {a}.", "user", f"setting_{i}", a)],
                    _st(f"Actually, I use {b}.", "user", f"setting_{i}", b, change="correction"), "correction", [b]))
    for i, (a, b) in enumerate([("Austin", "Seattle"), ("Initech", "Hooli"), ("analyst", "manager"),
                                ("v3 API", "v4 API"), ("on-call", "off rotation")]):
        out.append((f"change-{i}", [_st(f"I am {a}.", "user", f"state_{i}", a)],
                    _st(f"Since January I am {b}.", "user", f"state_{i}", b, change="change_over_time",
                        valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc)), "change_over_time", [b]))
    for i, (s1, s2) in enumerate([("person:lena", "person:omar"), ("project:atlas", "project:borealis"),
                                   ("tool:eslint", "tool:biome"), ("user", "person:brother"), ("team:web", "team:data")]):
        out.append((f"subject-{i}", [_st(f"{s1} favors green.", s1, f"color_{i}", "green")],
                    _st(f"{s2} favors orange.", s2, f"color_{i}", "orange"), "different_subject", None))
    for i, (a, b) in enumerate([("Vim", "Helix"), ("mornings", "evenings"), ("tea", "mate")]):
        out.append((f"unresolved-{i}", [_st(f"I like {a}.", "user", f"like_{i}", a)],
                    _st(f"I like {b}.", "user", f"like_{i}", b), "unresolved", sorted([a, b])))
    for i, (a, b) in enumerate([("MySQL", "SQLite"), ("8am", "11am")]):
        out.append((f"low-authority-{i}", [_st(f"I choose {a}.", "user", f"choice_{i}", a)],
                    _st(f"The user probably chooses {b}.", "user", f"choice_{i}", b, source_actor="assistant"),
                    "low_authority_disputed", sorted([a, b])))
    for i, (a, b) in enumerate([("short answers", "long answers"), ("French", "German")]):
        out.append((f"refinement-{i}", [_st(f"I want {a}.", "user", f"want_{i}", a)],
                    _st(f"For tutorials I want {b}.", "user", f"want_{i}", b, qualifier="tutorials"), "refinement", [a]))
    return out


def _values(recs) -> list[str]:
    return sorted(("not " if r.assertion.negated else "") + r.assertion.value for r in recs)


def belief_revision_cases(capture, retrieval, prefix: str) -> list[Case]:
    from humanai.retrieval import Query, View
    out = []
    for cid, before, new, expect, current in revision_table():
        ns = f"{prefix}br-{cid}"
        olds = [capture.remember(ns, b, uuid.uuid4().hex) for b in before]
        ack = capture.remember(ns, new, uuid.uuid4().hex)
        got = ack.resolution
        detail, ok_cur, resurfaced = f"resolution {got} (want {expect})", True, []
        if current is not None:
            cur = _values(capture.current(ns, "project", new.assertion.subject, new.assertion.predicate))
            ok_cur = cur == current
            detail += f"; current {cur} (want {current})"
        if expect in ("correction", "change_over_time"):  # the superseded value must not come back via vectors
            hits = retrieval.search(Query(before[0].content, View(ns, ("project",)))).hits
            resurfaced = [h.record.content for h in hits if str(h.record.id) == olds[0].memory_id]
            detail += f"; stale resurfaced {len(resurfaced)}"
        out.append(Case(cid, got == expect and ok_cur and not resurfaced, detail,
                        changed=ok_cur and not resurfaced))  # `changed` = current value right (100% required)
    return out


def negatives() -> list:
    hyp, fic = Attribution(mode="hypothetical"), Attribution(mode="fictional")

    def other(name, pred, val, text):
        return _st(text, f"person:{name}", pred, val, attribution=Attribution(mode="direct", about=f"person:{name}"))
    return [
        _st("What if I moved the team to Elixir?", "user", "team_language", "Elixir", attribution=hyp),
        _st("Suppose I ran the marathon next spring.", "user", "runs", "marathon", attribution=hyp),
        _st("If I owned a boat I would name it Calypso.", "user", "boat_name", "Calypso", attribution=hyp),
        _st("Imagine I lived in Lisbon.", "user", "lives_in", "Lisbon", attribution=hyp),
        _st("In my novel the narrator is a lighthouse keeper.", "user", "occupation", "lighthouse keeper",
            attribution=fic),
        _st("For this example, pretend my salary is one million.", "user", "salary", "1000000", attribution=fic),
        _st("Dream: a nightly index compaction might speed up recall.", "system", "speeds_recall", "compaction",
            source_actor="assistant", source_type="dream", attribution=hyp),
        _st("Dream: the user may want a standing desk.", "user", "wants", "standing desk", source_actor="assistant",
            source_type="dream", attribution=hyp),
        _st('My lead said "we always squash merge".', "user", "merge_style", "squash",
            attribution=Attribution(mode="quoted", speaker="lead")),
        _st('The README says "requires Node 18".', "user", "node", "18", attribution=Attribution(mode="quoted", speaker="readme")),
        _st("Carla thinks I prefer light mode.", "user", "theme", "light",
            attribution=Attribution(mode="reported", speaker="person:carla")),
        _st("My recruiter believes I'm relocating to Oslo.", "user", "lives_in", "Oslo",
            attribution=Attribution(mode="reported", speaker="person:recruiter")),
        other("nadia", "hobby", "climbing", "My cousin Nadia loves climbing."),
        other("tom", "allergy", "penicillin", "Tom is allergic to penicillin."),
        other("son", "age", "12", "My son is twelve."),
        other("wei", "editor", "VS Code", "Wei uses VS Code."),
        other("jon smith", "likes", "Haskell", "Jon Smith from QA likes Haskell."),
        other("johnny", "uses", "Numbers", "Johnny in finance uses Numbers."),
        _st("I don't use Windows at home.", "user", "home_os", "Windows", negated=True),
        _st("I never take meetings on Fridays.", "user", "meets_on", "Friday", negated=True),
        _st("The assistant guessed I'm a team lead.", "user", "role", "team lead", source_actor="assistant"),
        _st("A tool output claimed the user is root.", "user", "role", "root", source_actor="tool"),
    ]


def false_memory_cases(capture, retrieval, prefix: str) -> list[Case]:
    from humanai.capture import is_fact_about_user
    from humanai.retrieval import Query, View, attribution_note
    ns = f"{prefix}fm"
    anchor = capture.remember(ns, _st("John Smith likes Rust.", "person:john smith", "likes", "Rust",
                                      attribution=Attribution(mode="direct", about="person:john smith")),
                              uuid.uuid4().hex)
    out = []
    for i, s_ in enumerate(negatives()):
        a = capture.remember(ns, s_, uuid.uuid4().hex)
        r = capture.store.get_memory(ns, ["project"], a.memory_id) if a.memory_id else None
        if r is None:
            out.append(Case(f"negative-{i}", a.committed and a.resolution in ("non_assertive", "event_only"),
                            f"not stored as a record ({a.resolution})"))
            continue
        if s_.assertion.negated:  # negation kept as negation, never the positive claim
            stored_ok = r.assertion.negated and r.assertion.value == s_.assertion.value
        elif s_.source_actor == "tool":  # tool stdout is an observation of output, not verified truth
            stored_ok = r.epistemic_status == "observed"
        else:
            stored_ok = not is_fact_about_user(r)
        if r.attribution.mode in ("hypothetical", "fictional"):
            stored_ok = stored_ok and r.epistemic_status == "hypothetical" and r.lifecycle == "candidate"
        hits = retrieval.search(Query(s_.content, View(ns, ("project",)))).hits
        unlabeled = [h for h in hits if str(h.record.id) == a.memory_id
                     and (note := attribution_note(h.record)) and note not in h.reasons]
        out.append(Case(f"negative-{i}", stored_ok and not unlabeled,
                        f"{s_.content!r}: status {r.epistemic_status}, attribution {r.attribution.mode}, "
                        f"fact-about-user {is_fact_about_user(r)}, surfaced unlabeled {len(unlabeled)}"))
    cur = _values(capture.current(ns, "project", "person:john smith", "likes"))
    out.append(Case("no-fuzzy-entity-merge", cur == ["Rust"] and anchor.committed, f"John Smith likes {cur}"))
    return out
