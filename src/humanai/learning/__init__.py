"""Learning loop (SPEC 8, 8.1, 7.4).

Verified outcomes (tool exit status, check receipts; never a model's "done") feed:
- capability estimates per provider/version + tool + task family (Beta(1,1), sample counts, recent failure
  signatures, evidence refs; `unavailable` kept apart from failures; repeated failures -> strategy change/request);
- procedures learned from a real failed-then-repaired run: same argument list, the repair moved the working
  directory to the project root -> one verified episode + a candidate procedure with a root-marker precondition,
  applied later through lookup in the same namespace/scope/family, promoted only by independent tasks
  (candidate -> validated -> active), rejected/deprecated by failed applications, every state a new version;
- recurring outcome patterns (independent tasks only; counterexamples kept), stored as hypotheses;
- autobiographical chapters built from actual episodes after meaningful change, derived from them (a corrected or
  deleted source makes the chapter stale through the graph's DERIVED_FROM links);
- a held-out gate for policy changes (proposal, evaluation delta, active version, rollback) and trait proposals
  that a scoped procedure or self-summaries can never satisfy.

Procedures, patterns and chapters are canonical memory written through the capture door. `data/learning.sqlite3`
keeps the operational evidence they are computed from (observations, applications, capability counts, policy
versions); the daemon is its only writer. Nothing here calls a model.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from humanai.contracts import (AssertionKey, AttributionMode, EpistemicStatus, Lifecycle, MemoryKind, MemoryRecord,
                               RevisionKind, Scope, SourceActor)
from humanai.settings import Layout, Settings

SUCCESS, FAILURE, UNAVAILABLE, UNVERIFIED, CANCELLED = "success", "failure", "unavailable", "unverified", "cancelled"
STATES = ("candidate", "validated", "active", "deprecated", "rejected")
APPLICABLE = ("candidate", "validated", "active")
SELECTION = "procedure_selection"  # the gated procedure-selection policy
PY_EXES = {"python", "py", "pythonw"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# =============================== pure logic (unit-tested without stores) ===============================

def family(argv: list[str]) -> str:
    """Task family of a command: `python -m pytest`/`pytest` -> python-tests; `python -m X` -> python:X; else the
    executable name. ponytail: a closed mapping; a payload `family` overrides it."""
    stem = re.sub(r"[\d.]+$", "", Path(argv[0]).stem.lower()) or Path(argv[0]).stem.lower()
    if stem == "pytest" or (stem in PY_EXES and argv[1:3] == ["-m", "pytest"]):
        return "python-tests"
    if stem in PY_EXES and len(argv) > 2 and argv[1] == "-m":
        return f"python:{argv[2]}"
    return stem


def _key(p: str | Path) -> str:
    return os.path.normcase(os.path.realpath(p))


def _inside(p: str | Path, roots: Iterable[str]) -> bool:
    k = Path(_key(p))
    return any(k == Path(_key(r)) or k.is_relative_to(Path(_key(r))) for r in roots)


def find_root(cwd: str | Path, roots: Iterable[str], markers: Iterable[str]) -> Path | None:
    """Root-detection precondition: the nearest directory at or above `cwd`, still inside a granted root, that
    contains a project-root marker. Never looks outside the grant."""
    roots, markers = list(roots), list(markers)
    p = Path(os.path.realpath(cwd))
    while _inside(p, roots):
        if any((p / m).exists() for m in markers):
            return p
        if p.parent == p:
            break
        p = p.parent
    return None


def signature(stderr: str, stdout: str = "") -> str:
    """Normalized error signature: the last meaningful error line, paths/numbers/hex removed."""
    lines = [x.strip() for x in (stderr or stdout or "").splitlines() if x.strip()]
    errs = [x for x in lines if re.search(r"error|exception|fail|not found|denied", x, re.I)]
    line = (errs or lines or [""])[-1]
    line = re.sub(r"([A-Za-z]:)?[\\/][^\s'\"]+", "<path>", line)
    line = re.sub(r"0x[0-9a-f]+|\d+(\.\d+)?", "#", line, flags=re.I)
    return line[:160]


@dataclass(frozen=True)
class Obs:
    """One verified run outcome."""
    id: str
    at: float
    namespace: str
    scope: str
    task_id: str
    family: str
    argv: tuple[str, ...]
    cwd: str
    outcome: str  # success | failure | unavailable | unverified | cancelled
    exit_status: int | None = None
    signature: str = ""
    receipt_id: str | None = None
    provider: str = "local"
    tool: str = ""
    procedure_id: str | None = None


def classify_run(status: str, exit_status: int | None, denied: str | None = None) -> str:
    """Local tool run: the exit status is the verification. A denied/missing tool is unavailable, not a failure."""
    if denied:
        return UNAVAILABLE
    if status == "cancelled":
        return CANCELLED
    return SUCCESS if status == "exited" and exit_status == 0 else FAILURE


def classify_delegation(run_ok: bool, checks: list[bool], unavailable: bool = False) -> str:
    """Delegated run: the provider's own completion is a claim. Success needs a passing check receipt; no check
    means `unverified` (never counted as a success)."""
    if unavailable:
        return UNAVAILABLE
    if not run_ok or (checks and not all(checks)):
        return FAILURE
    return SUCCESS if checks else UNVERIFIED


def repair_rule(failed: Obs, fixed: Obs, roots: Iterable[str], markers: Iterable[str]) -> tuple[str | None, str]:
    """Is `fixed` a working-directory repair of `failed`? Only the identical command moved to the project root
    counts: a changed argument list (deselecting/skipping tests, ignoring errors, anything else) is never learned."""
    if failed.argv != fixed.argv:
        return None, "the argument list changed: only the identical command in another directory is a learnable repair"
    if failed.outcome != FAILURE or fixed.outcome != SUCCESS:
        return None, "not a verified failure followed by a verified success"
    if _key(failed.cwd) == _key(fixed.cwd):
        return None, "same working directory: nothing to learn about where to run it"
    root = find_root(failed.cwd, roots, markers)
    if root is None or _key(root) != _key(fixed.cwd):
        return None, "the successful directory is not the project root above the failed one"
    return "cwd_to_root", f"identical command failed in {failed.cwd} and succeeded in the project root {fixed.cwd}"


@dataclass
class Estimate:
    """Smoothed success estimate from verified outcomes; `unknown` until one is observed."""
    successes: int = 0
    failures: int = 0
    unavailable: int = 0
    unverified: int = 0
    streak: int = 0  # consecutive verified failures
    last: str | None = None
    recent: list[str] = field(default_factory=list)  # recent failure signatures
    evidence: list[str] = field(default_factory=list)  # receipt ids

    @property
    def n(self) -> int:
        return self.successes + self.failures

    @property
    def value(self) -> float | None:
        return None if self.n == 0 else (self.successes + 1) / (self.n + 2)

    def label(self) -> str:
        if self.n == 0:
            return "unknown (no verified outcome)" + (f"; {self.unavailable} unavailable" if self.unavailable else "")
        return (f"{self.value:.2f} from {self.n} verified ({self.successes} ok, {self.failures} failed)"
                + (f"; {self.unavailable} unavailable" if self.unavailable else ""))


def update(e: Estimate, outcome: str, sig: str, evidence: str | None, keep_recent: int, keep_evidence: int) -> Estimate:
    e = Estimate(**{**asdict(e), "recent": list(e.recent), "evidence": list(e.evidence)})
    if outcome == SUCCESS:
        e.successes, e.streak = e.successes + 1, 0
    elif outcome == FAILURE:
        e.failures, e.streak = e.failures + 1, e.streak + 1
        e.recent = (e.recent + [sig or "unspecified"])[-keep_recent:]
    elif outcome == UNAVAILABLE:
        e.unavailable += 1
        e.recent = (e.recent + [f"unavailable: {sig}"])[-keep_recent:]
    elif outcome == UNVERIFIED:
        e.unverified += 1
    else:
        return e  # cancelled: says nothing about capability
    e.last = outcome
    if evidence:
        e.evidence = (e.evidence + [evidence])[-keep_evidence:]
    return e


def advise(e: Estimate, key: str, change_after: int) -> str | None:
    """A repeated relevant failure forces an observable change: a prerequisite request when the tooling is
    unavailable, a strategy change after repeated verified failures. One bad result is not general inability."""
    if e.last == UNAVAILABLE:
        return f"prerequisite missing for {key} ({e.recent[-1] if e.recent else 'unavailable'}): request it; " \
               "this is not a reasoning failure"
    if e.streak >= change_after:
        return f"{e.streak} consecutive verified failures for {key} ({e.recent[-1]}): change strategy (apply a " \
               "learned procedure, use another tool/provider, or ask for what is missing) instead of repeating it"
    return None


def next_state(state: str, ok: bool, independent_ok: int, failed: int, validate_after: int, activate_after: int,
               reject_after: int, deprecate_after: int) -> str:
    """Procedure lifecycle (SPEC 8.1). Only independent successful applications promote; failures reject an
    unvalidated candidate or deprecate a validated/active one. Rejected/deprecated never come back by themselves."""
    if state not in APPLICABLE:
        return state
    if not ok:
        if state == "candidate" and failed >= reject_after:
            return "rejected"
        if state != "candidate" and failed >= deprecate_after:
            return "deprecated"
        return state
    if independent_ok >= activate_after:
        return "active"
    if independent_ok >= validate_after and state == "candidate":
        return "validated"
    return state


@dataclass(frozen=True)
class Event:
    group: str  # what it is about (e.g. the same command in the same place)
    root: str  # the independent source (task id / original event): derived copies share their root
    outcome: str
    sig: str = ""
    evidence: str | None = None


def patterns(events: Iterable[Event], min_support: int) -> list[dict]:
    """Recurring outcomes per group, counting independent roots only (three summaries of one event count once).
    Counterexamples are independent roots in the same group with another outcome."""
    by: dict[str, dict[tuple[str, str], set[str]]] = {}
    ev: dict[tuple[str, str, str], list[str]] = {}
    for e in events:
        by.setdefault(e.group, {}).setdefault((e.outcome, e.sig), set()).add(e.root)
        if e.evidence:
            ev.setdefault((e.group, e.outcome, e.sig), []).append(e.evidence)
    out = []
    for g, outs in by.items():
        for (o, sig), roots in outs.items():
            if len(roots) >= min_support:
                counter = set().union(*(r for (o2, _), r in outs.items() if o2 != o)) - roots
                out.append({"group": g, "outcome": o, "sig": sig, "support": len(roots), "roots": sorted(roots),
                            "counterexamples": sorted(counter), "evidence": ev.get((g, o, sig), [])[-10:]})
    return out


def heldout(case_id: str, fraction: float) -> bool:
    """Deterministic split: the same case is always on the same side."""
    return int(hashlib.sha256(case_id.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF < fraction


def selection_replay(params: dict, cases: list[dict]) -> tuple[float, int, int]:
    """Replay the procedure-selection policy over recorded applications: (score, harm, n). Applying a procedure
    whose recorded application succeeded scores 1; applying one that failed is harm; not applying scores 0."""
    t = float(params["min_apply_estimate"])
    applied = [c for c in cases if c["estimate"] >= t]
    ok = sum(c["outcome"] == SUCCESS for c in applied)
    return ok, len(applied) - ok, len(cases)


def gate_decision(current: tuple[float, int, int], proposed: tuple[float, int, int], min_cases: int) -> tuple[bool, str]:
    """Adopt only on a held-out improvement that adds no harm; too few held-out cases is insufficient evidence."""
    (sc, hc, n), (sp, hp, _) = current, proposed
    if n < min_cases:
        return False, f"insufficient held-out evidence ({n} < {min_cases} cases); current policy stays active"
    if sp <= sc:
        return False, f"no held-out improvement (score {sp} vs {sc}); current policy stays active"
    if hp > hc:
        return False, f"more harm on held-out cases ({hp} vs {hc}); current policy stays active"
    return True, f"held-out score {sc} -> {sp}, harm {hc} -> {hp} over {n} cases"


INDEPENDENT = (EpistemicStatus.user_asserted, EpistemicStatus.observed, EpistemicStatus.tool_verified)
SELF_KINDS = (MemoryKind.procedural, MemoryKind.self_model, MemoryKind.autobiographical)


def trait_evidence(records: Iterable[MemoryRecord], min_namespaces: int) -> tuple[bool, str, list[str]]:
    """A stable trait needs independent, directly attested evidence from several namespaces. Procedures,
    self-model notes, chapters and anything derived from other records (self-summaries) do not count, and
    repeated copies of one source event count once."""
    usable, roots, dropped = [], set(), 0
    for r in records:
        if (r.kind in SELF_KINDS or r.epistemic_status not in INDEPENDENT or r.provenance.source_memory_ids
                or r.attribution.mode != AttributionMode.direct or r.lifecycle != Lifecycle.active):
            dropped += 1
            continue
        root = str(r.provenance.source_event_ids[0]) if r.provenance.source_event_ids else str(r.id)
        if root not in roots:
            roots.add(root)
            usable.append(r)
    spaces = sorted({r.namespace for r in usable})
    if len(spaces) < min_namespaces:
        return False, (f"refused: independent evidence spans {len(spaces)} namespace(s) {spaces} (< {min_namespaces}); "
                       f"{dropped} item(s) were procedures, self-summaries or derived records. A scoped procedure "
                       "cannot become a global trait"), [str(r.id) for r in usable]
    return True, f"independent evidence from {len(spaces)} namespaces ({len(usable)} source events)", \
        [str(r.id) for r in usable]


# =============================== the service ===============================

@dataclass
class Advice:
    """What the learning loop decided before a run; `cwd` is where the run should happen."""
    cwd: str
    procedure_id: str | None = None
    procedure_key: str | None = None
    state: str | None = None
    estimate: float | None = None
    applied: bool = False
    reason: str = ""
    family: str = ""
    application_id: str | None = None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS observations(id TEXT PRIMARY KEY, at REAL, namespace TEXT, scope TEXT, task_id TEXT,
  family TEXT, provider TEXT, tool TEXT, argv TEXT, cwd TEXT, outcome TEXT, exit_status INTEGER, signature TEXT,
  receipt_id TEXT, procedure_id TEXT, episode_id TEXT);
CREATE INDEX IF NOT EXISTS obs_ns ON observations(namespace, scope, family, at);
CREATE INDEX IF NOT EXISTS obs_rc ON observations(receipt_id);
CREATE TABLE IF NOT EXISTS procedures(key TEXT PRIMARY KEY, namespace TEXT, scope TEXT, family TEXT, rule TEXT,
  state TEXT, memory_id TEXT, episodes TEXT, source_tasks TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS applications(id TEXT PRIMARY KEY, at REAL, namespace TEXT, scope TEXT, family TEXT,
  procedure_key TEXT, procedure_id TEXT, task_id TEXT, decision TEXT, reason TEXT, cwd_from TEXT, cwd_to TEXT,
  estimate REAL, outcome TEXT, receipt_id TEXT);
CREATE TABLE IF NOT EXISTS capability(key TEXT PRIMARY KEY, provider TEXT, version TEXT, tool TEXT, family TEXT,
  body TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS patterns(key TEXT PRIMARY KEY, namespace TEXT, scope TEXT, memory_id TEXT, support INTEGER,
  counter INTEGER, updated REAL);
CREATE TABLE IF NOT EXISTS chapter_queue(namespace TEXT, scope TEXT, episode_id TEXT, at REAL,
  PRIMARY KEY(namespace, scope, episode_id));
CREATE TABLE IF NOT EXISTS chapters(memory_id TEXT PRIMARY KEY, namespace TEXT, scope TEXT, title TEXT,
  episodes TEXT, at REAL);
CREATE TABLE IF NOT EXISTS policy(name TEXT, version INTEGER, params TEXT, status TEXT, detail TEXT, at REAL,
  PRIMARY KEY(name, version));
"""


class Learning:
    def __init__(self, s: Settings, layout: Layout, capture, *, ledger=None, selfstate=None,
                 versions: Callable[[str], str] = lambda provider: "", path: Path | None = None):
        self.s, self.p, self.capture, self.ledger, self.selfstate = s, s.learning, capture, ledger, selfstate
        self.versions = versions
        self.path = Path(path or layout.learning_db)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_SCHEMA)
        if not self._q("SELECT 1 FROM policy WHERE name=?", SELECTION):  # version 1 = the settings default
            self._x("INSERT INTO policy VALUES(?,?,?,?,?,?)", SELECTION, 1,
                    json.dumps({"min_apply_estimate": self.p.min_apply_estimate}), "active",
                    "initial value from [learning] min_apply_estimate", time.time())

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def _q(self, sql: str, *a) -> list[sqlite3.Row]:
        with self._lock:
            return self.db.execute(sql, a).fetchall()

    def _x(self, sql: str, *a) -> None:
        with self._lock:
            self.db.execute(sql, a)

    # ----------------------------- procedures: lookup and application -----------------------------

    @staticmethod
    def proc_key(ns: str, scope: str, fam: str) -> str:
        return f"{ns}|{scope}|{fam}|working_directory"

    def _proc_record(self, ns: str, scope: str, fam: str) -> MemoryRecord | None:
        """The current procedure version (active/disputed lifecycle: a stale or superseded one is never applied)."""
        recs = self.capture.current(ns, Scope(scope), f"procedure:{fam}", "working_directory")
        return recs[0] if recs else None

    @staticmethod
    def state_of(rec: MemoryRecord) -> str:
        return next((t.split(":", 1)[1] for t in rec.tags if t.startswith("state:")), "candidate")

    def _proc_estimate(self, key: str) -> tuple[float, int, int]:
        rows = self._q("SELECT outcome FROM applications WHERE procedure_key=? AND decision='applied' "
                       "AND outcome IN (?,?)", key, SUCCESS, FAILURE)
        ok = sum(r["outcome"] == SUCCESS for r in rows)
        return (ok + 1) / (len(rows) + 2), ok, len(rows) - ok

    def policy(self, name: str = SELECTION) -> tuple[int, dict]:
        r = self._q("SELECT version, params FROM policy WHERE name=? AND status='active' ORDER BY version DESC LIMIT 1",
                    name)[0]
        return r["version"], json.loads(r["params"])

    def before_run(self, ns: str, scope: str, task_id: str, argv: list[str], cwd: str, roots: Iterable[str],
                   apply: bool = True, fam: str | None = None) -> Advice:
        """Apply a learned procedure through lookup in this namespace/scope/family, only when its precondition holds
        inside this run's grant. Every decision (applied or refused) is recorded with its reason."""
        fam = fam or family(argv)
        adv = Advice(cwd=cwd, family=fam)
        rec = self._proc_record(ns, scope, fam)
        if rec is None:
            adv.reason = "no learned procedure for this family in this namespace/scope"
            return adv
        key = self.proc_key(ns, scope, fam)
        state = self.state_of(rec)
        est = self._proc_estimate(key)[0]
        adv.procedure_id, adv.procedure_key, adv.state, adv.estimate = str(rec.id), key, state, est
        root = find_root(cwd, list(roots), self.p.root_markers)
        if not apply:
            adv.reason = "procedure application off for this task (memory-only baseline)"
        elif state not in APPLICABLE:
            adv.reason = f"procedure is {state}"
        elif est < (t := self.policy()[1]["min_apply_estimate"]):
            adv.reason = f"procedure estimate {est:.2f} below the selection policy threshold {t}"
        elif root is None:
            adv.reason = (f"precondition not met: no project-root marker ({', '.join(self.p.root_markers)}) at or "
                          f"above {cwd} inside the granted roots")
        elif _key(root) == _key(cwd):
            adv.reason = "already at the project root"
        else:
            adv.cwd, adv.applied = str(root), True
            adv.reason = (f"applied {state} procedure {rec.id}: run {fam} from the project root {root}"
                          + ("" if state == "active" else f" (uncertain: {state}, estimate {est:.2f})"))
        if adv.applied or (apply and state in APPLICABLE and root is None):  # a refusal of an applicable procedure
            adv.application_id = str(uuid.uuid4())
            self._x("INSERT INTO applications VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", adv.application_id, time.time(),
                    ns, scope, fam, key, adv.procedure_id, task_id, "applied" if adv.applied else "refused", adv.reason,
                    cwd, adv.cwd, est, None, None)
        return adv

    # ----------------------------- after a run -----------------------------

    def after_run(self, ns: str, scope: str, task_id: str, argv: list[str], adv: Advice, status: str,
                  exit_status: int | None, stderr: str, stdout: str, receipt_id: str | None, roots: Iterable[str],
                  denied: str | None = None) -> list[str]:
        """Record the verified outcome and learn from it. Returns human-readable changes (for the act result)."""
        roots = list(roots)
        outcome = classify_run(status, exit_status, denied)
        sig = denied or ("" if outcome == SUCCESS else signature(stderr, stdout))
        o = Obs(str(uuid.uuid4()), time.time(), ns, scope, task_id, adv.family or family(argv), tuple(argv), adv.cwd,
                outcome, exit_status, sig, receipt_id, "local", Path(argv[0]).stem.lower(),
                adv.procedure_id if adv.applied else None)
        prev = self._last_obs(ns, scope, o.family)
        self._x("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", o.id, o.at, ns, scope, task_id,
                o.family, o.provider, o.tool, json.dumps(argv), o.cwd, outcome, exit_status, sig, receipt_id,
                o.procedure_id, None)
        changes = self.observe_capability("local", "", o.tool, o.family, outcome, sig, receipt_id)
        if adv.applied and outcome in (SUCCESS, FAILURE):
            changes += self._applied_outcome(adv, task_id, outcome, receipt_id)
        if outcome == SUCCESS and not adv.applied and prev is not None and prev.outcome == FAILURE \
                and prev.task_id != task_id and o.at - prev.at <= self.p.repair_window_minutes * 60:
            # a success that a procedure produced is that procedure's outcome, not a new repair
            rule, why = repair_rule(prev, o, roots, self.p.root_markers)
            changes += self._learn(prev, o, why) if rule else [f"not learned: {why}"]
        changes += self._patterns(ns, scope, o.family)
        return changes

    def _last_obs(self, ns: str, scope: str, fam: str) -> Obs | None:
        """The previous verified run of this family here (any argv: `repair_rule` refuses a changed command)."""
        rows = self._q("SELECT * FROM observations WHERE namespace=? AND scope=? AND family=? AND outcome IN (?,?) "
                       "ORDER BY at DESC LIMIT 1", ns, scope, fam, SUCCESS, FAILURE)
        return self._obs(rows[0]) if rows else None

    @staticmethod
    def _obs(r: sqlite3.Row) -> Obs:
        return Obs(r["id"], r["at"], r["namespace"], r["scope"], r["task_id"], r["family"], tuple(json.loads(r["argv"])),
                   r["cwd"], r["outcome"], r["exit_status"], r["signature"] or "", r["receipt_id"], r["provider"],
                   r["tool"], r["procedure_id"])

    def observe_capability(self, provider: str, version: str, tool: str, fam: str, outcome: str, sig: str,
                           evidence: str | None) -> list[str]:
        key = f"{provider}{'@' + version if version else ''}/{tool}/{fam}"
        rows = self._q("SELECT body FROM capability WHERE key=?", key)
        est = update(Estimate(**json.loads(rows[0]["body"])) if rows else Estimate(), outcome, sig, evidence,
                     self.p.recent_failures_kept, self.p.evidence_kept)
        self._x("INSERT OR REPLACE INTO capability VALUES(?,?,?,?,?,?,?)", key, provider, version, tool, fam,
                json.dumps(asdict(est)), time.time())
        changes = [f"capability {key}: {est.label()}"]
        if (advice := advise(est, key, self.p.strategy_change_failures)) is not None:
            changes.append(advice)
            self._limit(key, advice, evidence)
        elif est.last == SUCCESS:
            self._limit(key, None, evidence)
        return changes

    def _limit(self, key: str, advice: str | None, evidence: str | None) -> None:
        """Working-self limits (WP-09) from observed outcomes; a prerequisite request is also an open question."""
        if self.selfstate is None:
            return
        cur = [x for x in self.selfstate.state.limits if not x.startswith(f"{key}:")]
        new = cur + ([f"{key}: {advice}"] if advice else [])
        if tuple(new) != tuple(self.selfstate.state.limits):
            self.selfstate.set_limits(tuple(new), evidence or key)
        if advice and advice.startswith("prerequisite missing"):
            from humanai.selfstate import Signal, SignalKind
            self.selfstate.observe(Signal(kind=SignalKind.question, evidence_id=evidence or key, at=_now(),
                                          key=f"Missing prerequisite for {key}: can you provide it?"))

    def observations(self, limit: int) -> list[Obs]:
        """WP-16: the newest `limit` verified runs, oldest first (idle reflection reads unresolved failures)."""
        return [self._obs(r) for r in self._q("SELECT * FROM observations ORDER BY at DESC LIMIT ?", limit)][::-1]

    def estimates(self) -> dict[str, Estimate]:
        return {r["key"]: Estimate(**json.loads(r["body"])) for r in self._q("SELECT key, body FROM capability")}

    # ----------------------------- learning a procedure -----------------------------

    def _learn(self, failed: Obs, fixed: Obs, why: str) -> list[str]:
        """The observed error and the corrected run become one verified episode, and that episode becomes (or
        supports) a scoped candidate procedure."""
        from humanai.capture import Statement
        ns, scope, fam = fixed.namespace, fixed.scope, fixed.family
        cmd = " ".join(failed.argv[1:]) if len(failed.argv) > 1 else failed.argv[0]
        ep = self.capture.remember(ns, Statement(
            content=f"Running `{cmd}` ({fam}) in {failed.cwd} failed (exit {failed.exit_status}: {failed.signature}); "
                    f"the identical command run from the project root {fixed.cwd} succeeded (exit 0).",
            scope=Scope(scope), occurred_at=_now(), kind=MemoryKind.episodic, source_actor=SourceActor.tool,
            source_type="learning:repair", verified_receipt=fixed.receipt_id, importance=0.7,
            evidence=f"{failed.receipt_id},{fixed.receipt_id}", tags=["outcome", "repair", f"family:{fam}"]),
            f"{ns}:learning:repair:{failed.id}:{fixed.id}")
        if not ep.committed or not ep.memory_id:
            return [f"repair episode not committed: {ep.resolution} {ep.detail}".strip()]
        key = self.proc_key(ns, scope, fam)
        row = self._q("SELECT * FROM procedures WHERE key=?", key)
        tasks = sorted({failed.task_id, fixed.task_id})
        rec = self._proc_record(ns, scope, fam)
        if rec is not None and self.state_of(rec) in APPLICABLE and row:
            eps = list(dict.fromkeys(json.loads(row[0]["episodes"]) + [ep.memory_id]))
            src = sorted(set(json.loads(row[0]["source_tasks"])) | set(tasks))
            self._x("UPDATE procedures SET episodes=?, source_tasks=?, updated=? WHERE key=?", json.dumps(eps),
                    json.dumps(src), time.time(), key)
            return [f"repair episode {ep.memory_id} committed; supports existing procedure {rec.id}"]
        self._x("INSERT OR REPLACE INTO procedures VALUES(?,?,?,?,?,?,?,?,?,?)", key, ns, scope, fam, "cwd_to_root",
                "candidate", None, json.dumps([ep.memory_id]), json.dumps(tasks), time.time())
        ack = self._write_procedure(key, "candidate", rec, f"learned from repair episode {ep.memory_id}: {why}",
                                    fixed.receipt_id)
        return [f"repair episode {ep.memory_id} committed (tool_verified)",
                f"candidate procedure {ack.memory_id}: run {fam} from the project root" if ack.committed else
                f"procedure not committed: {ack.resolution} {ack.detail}".strip()]

    def _content(self, key: str, state: str) -> str:
        row = self._q("SELECT * FROM procedures WHERE key=?", key)[0]
        est, ok, bad = self._proc_estimate(key)
        unc = {"candidate": " Unvalidated: applied with visible uncertainty until an independent task confirms it.",
               "validated": " Validated by an independent task; not yet active.",
               "deprecated": " Deprecated after failed applications: not applied.",
               "rejected": " Rejected: its validation failed; not applied."}.get(state, "")
        return (f"Procedure ({state}): run {row['family']} from the project root, the nearest directory at or above "
                f"the working directory, inside the granted roots, that contains a root marker "
                f"({', '.join(self.p.root_markers)}). Precondition: such a marker exists; otherwise it does not apply. "
                f"Scope: namespace {row['namespace']}, {row['scope']}. Learned from verified episode(s) "
                f"{', '.join(json.loads(row['episodes']))}. Applications: {ok} succeeded, {bad} failed "
                f"(estimate {est:.2f}).{unc}")

    def _write_procedure(self, key: str, state: str, old: MemoryRecord | None, why: str, evidence: str | None):
        """Each state is a new version (supersession keeps the history); provenance = the source episodes, so a
        corrected or deleted episode makes the procedure stale and it stops being applied."""
        from humanai.capture import Statement
        row = self._q("SELECT * FROM procedures WHERE key=?", key)[0]
        ns, scope, fam = row["namespace"], row["scope"], row["family"]
        eps = json.loads(row["episodes"])
        tags = ["procedure", f"family:{fam}", f"state:{state}", "rule:cwd_to_root", "precondition:project_root_marker"]
        content = self._content(key, state)
        idem = f"{ns}:learning:procedure:{fam}:{state}:{uuid.uuid4()}"
        if old is None:
            ack = self.capture.remember(ns, Statement(
                content=content, scope=Scope(scope), occurred_at=_now(), kind=MemoryKind.procedural,
                source_actor=SourceActor.assistant, source_type="learning:procedure", importance=0.7, tags=tags,
                assertion=AssertionKey(subject=f"procedure:{fam}", predicate="working_directory", value="project_root"),
                sources=eps, evidence=evidence), idem)
        else:
            ack = self.capture.correct(ns, [Scope(scope)], str(old.id), content, old.record_version, idem,
                                       kind=RevisionKind.change_over_time, source_actor=SourceActor.assistant,
                                       evidence=f"{why}; {evidence or ''}".strip("; "), tags=tags, sources=eps,
                                       keep_value=True)
        if ack.committed:
            self._x("UPDATE procedures SET state=?, memory_id=?, updated=? WHERE key=?", state, ack.memory_id,
                    time.time(), key)
        return ack

    def _applied_outcome(self, adv: Advice, task_id: str, outcome: str, receipt_id: str | None) -> list[str]:
        """Record whether the procedure helped; promote only on independent tasks; reject/deprecate on failure."""
        self._x("UPDATE applications SET outcome=?, receipt_id=? WHERE id=?", outcome, receipt_id, adv.application_id)
        row = self._q("SELECT * FROM procedures WHERE key=?", adv.procedure_key)
        rec = self._proc_record(*adv.procedure_key.split("|")[:3])
        if not row or rec is None:
            return [f"procedure {adv.procedure_id} no longer current; outcome recorded only"]
        src = set(json.loads(row[0]["source_tasks"]))
        apps = self._q("SELECT task_id, outcome FROM applications WHERE procedure_key=? AND decision='applied' "
                       "AND outcome IN (?,?)", adv.procedure_key, SUCCESS, FAILURE)
        indep = len({a["task_id"] for a in apps if a["outcome"] == SUCCESS and a["task_id"] not in src})
        failed = sum(a["outcome"] == FAILURE for a in apps)
        state = self.state_of(rec)
        new = next_state(state, outcome == SUCCESS, indep, failed, self.p.validate_after, self.p.activate_after,
                         self.p.reject_after_failures, self.p.deprecate_after_failures)
        note = f"procedure {rec.id} {'helped' if outcome == SUCCESS else 'did not help'} (task {task_id})"
        if outcome == FAILURE:
            note += "; counterexample recorded"
        if new == state:
            return [note]
        ack = self._write_procedure(adv.procedure_key, new, rec, f"{state} -> {new} after task {task_id}", receipt_id)
        return [note, f"procedure {state} -> {new}: version {ack.memory_id}" if ack.committed else
                f"procedure state change not committed: {ack.detail}"]

    def procedures(self, ns: str, scope: str, fam: str | None = None) -> list[dict]:
        return [dict(r) for r in self._q("SELECT key, family, state, memory_id FROM procedures WHERE namespace=? AND "
                                         "scope=? AND memory_id IS NOT NULL", ns, scope) if fam in (None, r["family"])]

    def procedure(self, ns: str, scope: str, fam: str) -> dict | None:
        row = self._q("SELECT * FROM procedures WHERE key=?", self.proc_key(ns, scope, fam))
        if not row:
            return None
        d = dict(row[0])
        d["episodes"], d["source_tasks"] = json.loads(d["episodes"]), json.loads(d["source_tasks"])
        d["estimate"], d["successes"], d["failures"] = self._proc_estimate(d["key"])
        d["applications"] = [dict(r) for r in self._q("SELECT * FROM applications WHERE procedure_key=? ORDER BY at",
                                                       d["key"])]
        return d

    # ----------------------------- patterns -----------------------------

    def _patterns(self, ns: str, scope: str, fam: str) -> list[str]:
        """Recurring outcomes of the same command in the same place across independent tasks -> a hypothesis
        record (correlation, not cause), with support and counterexamples; re-versioned when they change."""
        from humanai.capture import Statement
        rows = self._q("SELECT * FROM observations WHERE namespace=? AND scope=? AND family=? AND outcome IN (?,?) "
                       "ORDER BY at DESC LIMIT 200", ns, scope, fam, SUCCESS, FAILURE)
        evs = [Event(f"{r['argv']}|{_key(r['cwd'])}", r["task_id"], r["outcome"], r["signature"] or "",
                     r["receipt_id"]) for r in rows]
        out = []
        for pt in patterns(evs, self.p.pattern_min_support):
            argv = json.loads(pt["group"].rsplit("|", 1)[0])
            cwd = next(r["cwd"] for r in rows if f"{r['argv']}|{_key(r['cwd'])}" == pt["group"])
            pk = hashlib.sha256(f"{ns}|{scope}|{pt['group']}|{pt['outcome']}|{pt['sig']}".encode()).hexdigest()[:16]
            have = self._q("SELECT * FROM patterns WHERE key=?", pk)
            if have and (have[0]["support"], have[0]["counter"]) == (pt["support"], len(pt["counterexamples"])):
                continue
            what = "succeeds" if pt["outcome"] == SUCCESS else f"fails ({pt['sig']})"
            content = (f"Recurring pattern (hypothesis; co-occurrence, not an established cause): `{' '.join(argv[1:])}` "
                       f"({fam}) in {cwd} {what} in {pt['support']} independent tasks; {len(pt['counterexamples'])} "
                       f"counterexample(s). Receipts: {', '.join(pt['evidence'][-5:])}.")
            tags = ["pattern", f"family:{fam}", "hypothesis"]
            idem = f"{ns}:learning:pattern:{pk}:{pt['support']}:{len(pt['counterexamples'])}"
            old = self.capture.store.get_memory(ns, [Scope(scope)], have[0]["memory_id"]) if have else None
            if old is not None and old.lifecycle in (Lifecycle.active, Lifecycle.disputed):
                ack = self.capture.correct(ns, [Scope(scope)], str(old.id), content, old.record_version, idem,
                                           kind=RevisionKind.change_over_time, source_actor=SourceActor.assistant,
                                           tags=tags, value=pt["outcome"] if old.assertion else None)
            else:
                ack = self.capture.remember(ns, Statement(
                    content=content, scope=Scope(scope), occurred_at=_now(), kind=MemoryKind.semantic,
                    source_actor=SourceActor.assistant, source_type="learning:pattern", tags=tags,
                    assertion=AssertionKey(subject=f"pattern:{fam}", predicate=f"outcome:{pk}", value=pt["outcome"]),
                    evidence=",".join(pt["evidence"][-5:])), idem)
            if ack.committed:
                self._x("INSERT OR REPLACE INTO patterns VALUES(?,?,?,?,?,?,?)", pk, ns, scope, ack.memory_id,
                        pt["support"], len(pt["counterexamples"]), time.time())
                out.append(f"pattern {ack.memory_id}: {what} x{pt['support']}")
        return out

    # ----------------------------- delegated runs -----------------------------

    def observe_delegation(self, provider: str, fam: str, run_ok: bool, checks: list[bool], unavailable: bool,
                           sig: str, evidence: str | None) -> list[str]:
        outcome = classify_delegation(run_ok, checks, unavailable)
        return self.observe_capability(provider, self.versions(provider) or "", "delegate", fam, outcome, sig, evidence)

    # ----------------------------- autobiographical chapters -----------------------------

    def on_published(self, ns: str, scope: str, episode_id: str, receipt_id: str | None) -> list[str]:
        """A published outcome episode counts toward the next chapter; a chapter is built only after meaningful
        change (`chapter_min_episodes` significant episodes), never on a timer tick."""
        if receipt_id:
            self._x("UPDATE observations SET episode_id=? WHERE receipt_id=?", episode_id, receipt_id)
        self._x("INSERT OR IGNORE INTO chapter_queue VALUES(?,?,?,?)", ns, scope, episode_id, time.time())
        q = self._q("SELECT episode_id FROM chapter_queue WHERE namespace=? AND scope=? ORDER BY at", ns, scope)
        if len(q) < self.p.chapter_min_episodes:
            return []
        ids = [r["episode_id"] for r in q]
        ack = self.build_chapter(ns, scope, f"{ns} work", ids)
        if ack.committed:
            self._x("DELETE FROM chapter_queue WHERE namespace=? AND scope=?", ns, scope)
            return [f"chapter {ack.memory_id} from {len(ids)} episodes"]
        return [f"chapter not committed: {ack.detail}"]

    def build_chapter(self, ns: str, scope: str, title: str, episode_ids: list[str], goal_ids: Iterable[str] = ()):
        """A grounded digest of actual episodes: their ids, verified outcomes, goal changes, lessons (procedures
        learned from them) and unresolved failures. Derived from the episodes (provenance), so correcting or
        deleting one makes the chapter stale; rebuilding supersedes it with the episodes that remain."""
        from humanai.capture import Ack, Statement
        recs = self.capture.store.get_memories(ns, [Scope(scope)], episode_ids)
        for _ in range(len(recs)):  # a corrected episode is cited through its current version
            moved = {str(r.revision.superseded_by): r for r in recs.values()
                     if r.lifecycle == Lifecycle.superseded and r.revision.superseded_by}
            if not moved:
                break
            recs = {k: v for k, v in recs.items() if v.lifecycle != Lifecycle.superseded}
            recs.update(self.capture.store.get_memories(ns, [Scope(scope)], list(moved)))
        eps = sorted((r for r in recs.values() if r.lifecycle == Lifecycle.active and r.kind == MemoryKind.episodic),
                     key=lambda r: r.event_time)
        if not eps:
            return Ack(False, "event_only", detail="no visible episodes to build a chapter from")
        ids = [str(r.id) for r in eps]
        rc = {}
        for r in eps:
            for ref in (r.provenance.evidence_excerpt or "").split(","):
                if ref and (o := self._q("SELECT outcome, exit_status, family, signature FROM observations "
                                         "WHERE receipt_id=?", ref.strip())):
                    rc[str(r.id)] = o[0]
        ok = [i for i, o in rc.items() if o["outcome"] == SUCCESS]
        bad = [i for i, o in rc.items() if o["outcome"] == FAILURE]
        lines = [f"Chapter “{title}” ({ns}, {scope}), {eps[0].event_time:%Y-%m-%d %H:%M} to "
                 f"{eps[-1].event_time:%Y-%m-%d %H:%M}Z, from {len(eps)} episodes. Verified outcomes: {len(ok)} "
                 f"succeeded, {len(bad)} failed, {len(eps) - len(rc)} without a run receipt."]
        lines += [f"- [{r.id}] {r.event_time:%m-%d %H:%M} {' '.join(r.content.split())[:140]}"
                  + (f" ({rc[str(r.id)]['outcome']})" if str(r.id) in rc else "") for r in eps]
        for gid in goal_ids:
            vs = self.capture.store.goal_versions(ns, gid)
            if vs:
                lines.append(f"Goal {gid}: " + " -> ".join(f"v{g.version} {g.status.value}" for g in vs))
        lessons = [p for p in self._q("SELECT * FROM procedures WHERE namespace=? AND scope=?", ns, scope)
                   if set(json.loads(p["episodes"])) & set(ids)]
        lines += [f"Lesson: procedure {p['memory_id']} ({p['state']}): run {p['family']} from the project root"
                  for p in lessons]
        fixed = {(o["family"]) for o in rc.values() if o["outcome"] == SUCCESS}
        lines += [f"Unresolved: [{i}] {rc[i]['family']} failed ({rc[i]['signature']})" for i in bad
                  if rc[i]["family"] not in fixed]
        lines.append("This chapter interprets the cited episodes; it is not an independent source of facts.")
        content = "\n".join(lines)
        tags = ["chapter", f"chapter:{title}"]
        idem = f"{ns}:learning:chapter:{hashlib.sha256(content.encode()).hexdigest()[:16]}"
        olds = [r for r in self.capture.store.find_by_key(ns, Scope(scope), f"chapter:{title}", "narrative")
                if r.lifecycle not in (Lifecycle.superseded, Lifecycle.deleted)]
        if olds:
            old = max(olds, key=lambda r: r.recorded_time)
            ack = self.capture.correct(ns, [Scope(scope)], str(old.id), content, old.record_version, idem,
                                       value=f"{len(ids)} episodes", kind=RevisionKind.change_over_time,
                                       source_actor=SourceActor.assistant, tags=tags, sources=ids)
        else:
            ack = self.capture.remember(ns, Statement(
                content=content, scope=Scope(scope), occurred_at=_now(), kind=MemoryKind.autobiographical,
                source_actor=SourceActor.assistant, source_type="learning:chapter", importance=0.8, tags=tags,
                requested_status=EpistemicStatus.generated_summary, sources=ids,
                assertion=AssertionKey(subject=f"chapter:{title}", predicate="narrative", value=f"{len(ids)} episodes")),
                idem)
        if ack.committed and ack.memory_id:
            self._x("INSERT OR REPLACE INTO chapters VALUES(?,?,?,?,?,?)", ack.memory_id, ns, scope, title,
                    json.dumps(ids), time.time())
        return ack

    def rebuild_stale_chapters(self, ns: str, scope: str) -> list[str]:
        """Regenerate chapters whose sources changed: only the episodes that are still visible are cited."""
        out = []
        for c in self._q("SELECT * FROM chapters WHERE namespace=? AND scope=?", ns, scope):
            rec = self.capture.store.get_memory(ns, [Scope(scope)], c["memory_id"])
            if rec is not None and "stale" in rec.tags and rec.lifecycle == Lifecycle.candidate:
                ack = self.build_chapter(ns, scope, c["title"], json.loads(c["episodes"]))
                out.append(f"chapter {c['memory_id']} rebuilt as {ack.memory_id}" if ack.committed else
                           f"chapter {c['memory_id']} not rebuilt: {ack.detail}")
        return out

    # ----------------------------- policy gate and traits -----------------------------

    def selection_cases(self) -> list[dict]:
        return [{"id": r["id"], "estimate": r["estimate"], "outcome": r["outcome"]} for r in
                self._q("SELECT id, estimate, outcome FROM applications WHERE decision='applied' AND outcome IN (?,?)",
                        SUCCESS, FAILURE)]

    def propose_policy(self, params: dict, name: str = SELECTION, dry_run: bool = False,
                       evaluate: Callable[[dict, list[dict]], tuple[float, int, int]] = selection_replay) -> dict:
        """Held-out gate (SPEC 8): evaluate the active and the proposed parameters on held-out recorded cases;
        store the proposal, both scores and the delta; adopt only on improvement without harm. A failed gate leaves
        the current policy active. `dry_run` evaluates without recording anything."""
        cur_v, cur = self.policy(name)
        cases = [c for c in self.selection_cases() if heldout(c["id"], self.p.heldout_fraction)]
        a, b = evaluate(cur, cases), evaluate({**cur, **params}, cases)
        ok, why = gate_decision(a, b, self.p.gate_min_cases)
        out = {"name": name, "current_version": cur_v, "current": cur, "proposed": {**cur, **params},
               "current_score": a, "proposed_score": b, "delta": b[0] - a[0], "adopted": ok and not dry_run,
               "detail": why, "dry_run": dry_run}
        if dry_run:
            return out
        with self._lock:
            v = self._q("SELECT MAX(version) AS v FROM policy WHERE name=?", name)[0]["v"] + 1
            if ok:
                self._x("UPDATE policy SET status='superseded' WHERE name=? AND status='active'", name)
            self._x("INSERT INTO policy VALUES(?,?,?,?,?,?)", name, v, json.dumps(out["proposed"]),
                    "active" if ok else "rejected", json.dumps({k: out[k] for k in ("current_version", "current_score",
                                                                                   "proposed_score", "delta", "detail")}),
                    time.time())
        out["version"] = v
        return out

    def rollback(self, name: str = SELECTION) -> dict:
        """Re-activate the previous adopted version; the rolled-back one is kept, marked rolled_back."""
        with self._lock:
            cur_v, _ = self.policy(name)
            prev = self._q("SELECT version FROM policy WHERE name=? AND status='superseded' AND version<? "
                           "ORDER BY version DESC LIMIT 1", name, cur_v)
            if not prev:
                return {"name": name, "rolled_back": False, "detail": f"v{cur_v} has no earlier adopted version"}
            self._x("UPDATE policy SET status='rolled_back' WHERE name=? AND version=?", name, cur_v)
            self._x("UPDATE policy SET status='active' WHERE name=? AND version=?", name, prev[0]["version"])
        return {"name": name, "rolled_back": True, "from": cur_v, "to": prev[0]["version"]}

    def policy_history(self, name: str = SELECTION) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM policy WHERE name=? ORDER BY version", name)]

    def propose_trait(self, trait: str, value: float, evidence: dict[str, list[str]]) -> dict:
        """Stable traits never change automatically. A proposal is recorded for the user's review only when the
        evidence is independent across namespaces; otherwise it is refused with the reason. `evidence` maps
        namespace -> memory ids."""
        recs = []
        for ns, ids in evidence.items():
            recs += list(self.capture.store.get_memories(ns, list(Scope), ids).values())
        ok, why, used = trait_evidence(recs, self.p.trait_min_namespaces)
        name = f"trait:{trait}"
        with self._lock:
            v = (self._q("SELECT MAX(version) AS v FROM policy WHERE name=?", name)[0]["v"] or 0) + 1
            self._x("INSERT INTO policy VALUES(?,?,?,?,?,?)", name, v, json.dumps({trait: value}),
                    "pending_review" if ok else "rejected", json.dumps({"detail": why, "evidence": used}), time.time())
        return {"trait": trait, "status": "pending_review" if ok else "rejected", "detail": why, "evidence": used}

    # ----------------------------- status -----------------------------

    def summary(self) -> dict:
        states: dict[str, int] = {}
        for r in self._q("SELECT state, COUNT(*) AS n FROM procedures GROUP BY state"):
            states[r["state"]] = r["n"]
        v, params = self.policy()
        return {"file": str(self.path), "procedures": states,
                "observations": self._q("SELECT COUNT(*) AS n FROM observations")[0]["n"],
                "applications": self._q("SELECT COUNT(*) AS n FROM applications")[0]["n"],
                "capabilities": self._q("SELECT COUNT(*) AS n FROM capability")[0]["n"],
                "patterns": self._q("SELECT COUNT(*) AS n FROM patterns")[0]["n"],
                "chapters": self._q("SELECT COUNT(*) AS n FROM chapters")[0]["n"],
                "selection_policy": {"version": v, **params}}


__all__ = ["Advice", "Estimate", "Event", "Learning", "Obs", "advise", "classify_delegation", "classify_run",
           "family", "find_root", "gate_decision", "heldout", "next_state", "patterns", "repair_rule",
           "selection_replay", "signature", "trait_evidence", "update"]
