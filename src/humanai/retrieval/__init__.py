"""Retrieval and working context (SPEC 6): ONE service shared by chat, MCP and cognition. Read-only.

Pipeline per query: plan (kinds, lifecycles, time range) -> dense (LanceDB) and lexical (Neo4j full-text)
candidates concurrently on a bounded worker pool -> canonical validation (stale vectors rejected) ->
reciprocal rank fusion (ranks, never raw scores) -> bounded graph expansion (every node on the path must be
visible) -> rerank -> token-budgeted context packet with ids, reasons and evidence.

Visibility is a `View`: one namespace plus explicit scopes, optionally plus the user's global namespace
(user scope only). Every candidate is checked against the view's [namespace, scope] pairs before and
after expansion. Retrieved content is evidence text: nothing here interprets it.
"""
from __future__ import annotations

import logging
import math
import re
import statistics
import threading
import time
from collections import Counter, OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone

from humanai.contracts import (AttributionMode, ClientKind, Conflict, ContextGetOut, ContextItem, EpistemicStatus,
                               GoalSummary, Lifecycle, MemoryKind, MemoryRecord, Scope, SourceActor)
from humanai.settings import Settings
from humanai.vector import reject_stale

log = logging.getLogger(__name__)
CURRENT = (Lifecycle.active.value, Lifecycle.disputed.value)
# ponytail: a cheap lexical cue for historical lookups; a reasoner-based planner can replace it
HISTORY_RE = re.compile(r"\b(before|previous(ly)?|earlier|used to|former(ly)?|originally|at first|history|past)\b",
                        re.IGNORECASE)
WORD_RE = re.compile(r"\w+")
# English function words (the NLTK list plus question/auxiliary forms): they carry no topical signal for BM25,
# and Neo4j's english analyzer only drops ~30 of them, so "who do I ..." would match every "I do ..." memory.
STOPWORDS = frozenset("""
a about above after again against all am an and any are as at be because been before being below between both but
by can cannot could couldn did didn do does doesn doing don down during each few for from further had has have
having he her here hers herself him himself his how i if in into is isn it its itself just let me more most my
myself no nor not now of off on once only or other our ours ourselves out over own same she should so some such
than that the their theirs them themselves then there these they this those through to too under until up us very
was we were what when where which while who whom whose why will with would you your yours yourself yourselves
s t ll re ve d m o y also get got still right currently anymore ever okay ok please
""".split())
MODES = ("dense", "lexical", "hybrid")
ASSISTANTS = {ClientKind.claude_code.value: "Claude Code", ClientKind.codex.value: "Codex"}  # not cli, ui: the user
STAGES = ("query_embedding", "dense", "lexical", "graph", "search", "context")  # status `latency` (SPEC 10)


@dataclass(frozen=True)
class View:
    namespace: str
    scopes: tuple[Scope, ...]
    user_namespace: str | None = None  # the user's global preferences; visible only through an explicit user scope

    def groups(self) -> list[tuple[str, list[str]]]:
        out = [(self.namespace, [Scope(x).value for x in self.scopes])]
        if self.user_namespace and self.user_namespace != self.namespace and Scope.user in self.scopes:
            out.append((self.user_namespace, [Scope.user.value]))
        return out

    def pairs(self) -> list[list[str]]:
        return [[ns, sc] for ns, scopes in self.groups() for sc in scopes]

    def allows(self, r: MemoryRecord) -> bool:
        return [r.namespace, r.scope.value] in self.pairs()


@dataclass(frozen=True)
class Query:
    text: str
    view: View
    mode: str = "hybrid"
    kinds: tuple[MemoryKind, ...] | None = None
    time_range: tuple[datetime | None, datetime | None] | None = None  # filters event_time
    lifecycles: tuple[str, ...] | None = None  # None = planned from the query (current, or + superseded for history)
    task: str | None = None  # task/goal text: an extra alignment ranking
    event_id: str | None = None  # foreground event: the packet is computed once per event
    token_budget: int | None = None


@dataclass
class Hit:
    record: MemoryRecord
    score: float
    reasons: list[str] = field(default_factory=list)


@dataclass
class Result:
    hits: list[Hit]
    mode: str  # exact | ann | lexical_only (dense unavailable) | none
    degraded: list[str] = field(default_factory=list)
    history: bool = False
    stats: dict = field(default_factory=dict)


def attribution_note(r: MemoryRecord) -> str | None:
    """Why this item must not be presented as a fact about the user (SPEC 5 false-memory resistance)."""
    if r.epistemic_status == EpistemicStatus.hypothetical:
        return "hypothetical, not an observed fact"
    if r.attribution.mode in (AttributionMode.quoted, AttributionMode.reported):
        who = r.attribution.speaker or "someone else"
        return f"{r.attribution.mode.value} from {who} about {r.attribution.about}, not the user's own assertion"
    if r.attribution.about != "user":
        return f"about {r.attribution.about}, not the user"
    if r.epistemic_status in (EpistemicStatus.inferred, EpistemicStatus.generated_summary):
        return f"{r.epistemic_status.value}, unconfirmed"
    return None


def relayed_by(r: MemoryRecord) -> str | None:
    """The assistant between the user and this record, if any (WP-30). An assistant writes in the user's name, and
    that keeps the user's authority; the reader is told, so it can weigh or check what it reads."""
    origin, _, client = r.provenance.source_type.partition(":")
    said_by_user = r.provenance.source_actor == SourceActor.user
    if origin in ("mcp", "correction") and client in ASSISTANTS:
        return f"{'relayed' if said_by_user else 'recorded'} by {ASSISTANTS[client]}"
    if r.provenance.source_type == "correction" and said_by_user:  # written before WP-30, or by an import
        return "correction, author not recorded"
    return None


def _norm(text: str) -> str:
    return " ".join(text.casefold().split())


class RetrievalService:
    def __init__(self, s: Settings, store, index=None, embedder=None, capture=None):
        self.s, self.store, self.index, self.embedder = s, store, index, embedder
        self.r = s.retrieval
        self.pool = ThreadPoolExecutor(self.r.workers, thread_name_prefix="retrieval")
        self._qvec: OrderedDict[tuple[str, str], object] = OrderedDict()
        self._packets: OrderedDict[tuple, tuple[ContextGetOut, frozenset[str]]] = OrderedDict()
        self._lock = threading.Lock()
        self._gen: Counter[str] = Counter()  # per-namespace invalidation count: in-flight builds compare it
        self.cache_hits = 0
        self._stages: dict[str, deque[float]] = {k: deque(maxlen=self.r.latency_window) for k in STAGES}
        if capture is not None:
            capture.invalidators.append(self.invalidate)

    def close(self) -> None:
        self.pool.shutdown(wait=True)

    # ---------- per-stage latency (SPEC 10): bounded windows of numbers, no query text ----------

    def _timed(self, stage: str, t0: float) -> None:
        self._stages[stage].append((time.perf_counter() - t0) * 1000)

    def stage_latency(self) -> dict[str, dict]:
        out = {}
        for k, q in self._stages.items():
            xs = sorted(q)
            pct = (lambda p: xs[0] if len(xs) == 1 else statistics.quantiles(xs, n=100, method="inclusive")[p - 1])
            out[k] = {"n": len(xs), "p50_ms": round(pct(50), 2), "p95_ms": round(pct(95), 2)} if xs else {"n": 0}
        return out

    # ---------- caches ----------

    def _embed_query(self, text: str):
        key = (self.embedder.version, _norm(text))
        with self._lock:
            if key in self._qvec:
                self._qvec.move_to_end(key)
                return self._qvec[key]
        t0 = time.perf_counter()
        vec = self.embedder.embed([text], query=True)[0]
        self._timed("query_embedding", t0)
        with self._lock:
            self._qvec[key] = vec
            while len(self._qvec) > self.r.query_cache_size:
                self._qvec.popitem(last=False)
        return vec

    def invalidate(self, namespace: str, memory_id: str) -> None:
        """Capture hook (revision/deletion): drop every packet that could include the namespace."""
        with self._lock:
            self._gen[namespace] += 1
            for k in [k for k, (_, nss) in self._packets.items() if namespace in nss]:
                del self._packets[k]

    # ---------- candidate generators ----------

    def _dense(self, q: Query, text: str, lifecycles: list[str], k: int | None = None, only: Scope | None = None,
               questions: bool = False) -> tuple[list[tuple[MemoryRecord, float]], dict]:
        """The `k` closest records by text, or by the questions saved with them; `only` narrows to one scope."""
        k = k or self.r.dense_k
        vec = self._embed_query(text)
        t0 = time.perf_counter()
        found, info = [], {"mode": "exact", "rejected": 0}
        window = None  # vectors carry no event time: restrict to the window's ids so the cap cannot starve it
        if q.time_range:
            window = self.store.ids_in_window(q.view.pairs(), lifecycles, q.time_range,
                                              self.r.time_prefilter_max_ids + 1)
            if len(window) > self.r.time_prefilter_max_ids:
                window, info["time_filter"] = None, "after_cap"  # wide window: post-filter, reported in stats
        for ns, scopes in q.view.groups():
            if only and not (scopes := [x for x in scopes if x == only]):
                continue
            res = self.index.search(vec, ns, scopes, k, questions=questions,
                                    kinds=[k.value for k in q.kinds] if q.kinds else None, ids=window,
                                    lifecycles=lifecycles)  # before the cap: dead rows must not use it up
            info["mode"] = res.mode if res.mode == "ann" else info["mode"]
            info["probed_fraction"] = res.probed_fraction
            v = reject_stale(self.store, ns, scopes, res.candidates, lifecycles)
            info["rejected"] += len(v.rejected)
            found += [(rec, c.score) for c, rec in v.accepted]
        found.sort(key=lambda x: -x[1])
        self._timed("dense", t0)
        return found[:k], info

    def _lexical(self, q: Query, lifecycles: list[str]) -> list[tuple[MemoryRecord, float]]:
        t0 = time.perf_counter()
        terms = [w for w in WORD_RE.findall(q.text.lower()) if w not in STOPWORDS]
        got = self.store.fulltext(q.view.pairs(), terms, lifecycles, self.r.lexical_k, q.time_range)
        self._timed("lexical", t0)
        return [(r, s) for r, s in got if not q.kinds or r.kind in q.kinds]

    # ---------- search ----------

    def search(self, q: Query) -> Result:
        t0 = time.perf_counter()
        try:
            return self._search(q)
        finally:
            self._timed("search", t0)

    def _search(self, q: Query) -> Result:
        if q.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        history = q.lifecycles is None and bool(HISTORY_RE.search(q.text))
        lifecycles = list(q.lifecycles or (CURRENT + ((Lifecycle.superseded.value,) if history else ())))
        degraded: list[str] = []
        stats: dict = {}
        jobs = {}
        if q.mode in ("dense", "hybrid"):
            if self.index is None or self.embedder is None:
                degraded.append("semantic_search: no vector index/embedder configured")
            else:
                jobs["dense"] = self.pool.submit(self._dense, q, q.text, lifecycles)
                if q.mode == "hybrid":
                    jobs["question"] = self.pool.submit(self._dense, q, q.text, lifecycles, 1, questions=True)
                    if len(q.view.pairs()) > 1 and Scope.session in q.view.scopes:
                        jobs["session"] = self.pool.submit(self._dense, q, q.text, lifecycles, self.r.session_k,
                                                           Scope.session)
                if q.task and q.mode == "hybrid":
                    jobs["task"] = self.pool.submit(self._dense, q, q.task, lifecycles)
        if q.mode in ("lexical", "hybrid"):
            jobs["lexical"] = self.pool.submit(self._lexical, q, lifecycles)
        lists: dict[str, list[tuple[MemoryRecord, float]]] = {}
        vmode = "none"
        for name, fut in jobs.items():
            try:
                out = fut.result()
            except Exception as e:  # the vector store is derived: report degraded, never pretend semantic health
                if name == "lexical":
                    raise
                log.warning("semantic search failed; answered from keywords only", exc_info=True)
                if (why := f"semantic_search: {type(e).__name__}: {e}") not in degraded:  # one store, several lists
                    degraded.append(why)
                continue
            if name != "lexical":
                out, info = out
                stats[f"{name}_rejected_stale"] = info["rejected"]
                if "time_filter" in info:
                    stats["time_filter"] = info["time_filter"]
                    if "time_filter_after_cap" not in degraded:  # in-range results can be starved: tell the client
                        degraded.append("time_filter_after_cap")
                vmode = info["mode"] if name == "dense" else vmode
            lists[name] = [(r, s) for r, s in out if q.view.allows(r) and self._in_time(q, r)]
            stats[name] = len(lists[name])
        mode = vmode if "dense" in lists else ("lexical_only" if "lexical" in lists else "none")

        if q.mode != "hybrid":
            only = lists.get(q.mode, [])
            hits = [Hit(r, s, [f"{q.mode} #{i + 1} ({s:.3f})"]) for i, (r, s) in enumerate(only)]
            return Result(self._label(hits), mode, degraded, history, stats)

        # A list of few candidates always has a first place to give: these two count only when they are really close.
        best = max((s for _, s in lists.get("dense", [])), default=-1.0)
        for name, floor in (("question", best), ("session", best - self.r.session_margin)):
            if name in lists:
                lists[name] = [(r, s) for r, s in lists[name] if s >= floor]
                stats[name] = len(lists[name])
        weights = {"dense": self.r.weight_dense, "lexical": self.r.weight_lexical, "task": self.r.weight_task,
                   "question": self.r.weight_question, "session": self.r.weight_session}
        fused: dict[str, Hit] = {}
        for name, items in lists.items():
            for rank, (rec, raw) in enumerate(items):
                h = fused.setdefault(str(rec.id), Hit(rec, 0.0))
                h.score += weights[name] / (self.r.rrf_k + rank + 1)
                h.reasons.append(f"{name} #{rank + 1} ({raw:.3f})")
        seeds = [k for k, _ in sorted(fused.items(), key=lambda kv: -kv[1].score)[:self.r.graph_seeds]]
        tg = time.perf_counter()
        expanded = self.store.neighbors(q.view.pairs(), seeds, self.r.graph_hops, lifecycles, self.r.graph_max)
        self._timed("graph", tg)
        seed_rank = {sid: i for i, sid in enumerate(seeds)}
        expanded = sorted([(r, why) for r, why in expanded if q.view.allows(r) and self._in_time(q, r)
                           and (not q.kinds or r.kind in q.kinds)],  # recheck after expansion
                          key=lambda x: (seed_rank.get(x[1]["seed"], len(seeds)), len(x[1]["rels"])))
        stats["graph"] = len(expanded)
        for rank, (rec, why) in enumerate(expanded):
            h = fused.setdefault(str(rec.id), Hit(rec, 0.0))
            h.score += self.r.weight_graph / (self.r.rrf_k + rank + 1)
            via = f" via {', '.join(why['via'])}" if why["via"] else ""
            h.reasons.append(f"graph: {'/'.join(why['rels'])}{via} from {why['seed'][:8]}")
        hits = self._dedupe(sorted(fused.values(), key=lambda h: -h.score))
        return Result(self._label(self._rerank(hits)), mode, degraded, history, stats)

    @staticmethod
    def _in_time(q: Query, r: MemoryRecord) -> bool:
        if not q.time_range:
            return True
        start, end = q.time_range
        return (start is None or r.event_time >= start) and (end is None or r.event_time <= end)

    @staticmethod
    def _dedupe(hits: list[Hit]) -> list[Hit]:
        """Same canonical content from the same provenance is one item (the best-ranked one)."""
        seen, out = set(), []
        for h in hits:
            key = (h.record.namespace, _norm(h.record.content))
            if key not in seen:
                seen.add(key)
                out.append(h)
        return out

    def _rerank(self, hits: list[Hit]) -> list[Hit]:
        """Relevance dominates; confidence, importance and recency nudge. Salience (affect) is not a term."""
        if not hits:
            return hits
        top = max(h.score for h in hits) or 1.0
        now = datetime.now(timezone.utc)
        for h in hits:
            r = h.record
            seen = max(r.event_time, r.access.last_access or r.event_time)  # recall refreshes activation (SPEC 5.1)
            age_days = max(0.0, (now - seen).total_seconds() / 86400)
            recency = math.exp(-math.log(2) * age_days / self.r.recency_half_life_days)
            h.score = (h.score / top + self.r.rerank_confidence * r.confidence
                       + self.r.rerank_importance * r.importance + self.r.rerank_recency * recency)
        return sorted(hits, key=lambda h: -h.score)

    @staticmethod
    def _label(hits: list[Hit]) -> list[Hit]:
        for h in hits:
            r = h.record
            if r.lifecycle == Lifecycle.superseded:
                h.reasons.insert(0, f"historical: superseded ({r.revision.kind or 'revised'}) by "
                                    f"{r.revision.superseded_by}")
            elif r.lifecycle == Lifecycle.disputed:
                h.reasons.insert(0, "disputed: see conflicts")
            if note := attribution_note(r):
                h.reasons.insert(0, note)
        return hits

    # ---------- context packet ----------

    def tokens(self, text: str) -> int:
        return max(1, math.ceil(len(text) / self.r.chars_per_token))

    def context(self, q: Query) -> ContextGetOut:
        t0 = time.perf_counter()
        try:
            return self._context(q)
        finally:
            self._timed("context", t0)

    def _context(self, q: Query) -> ContextGetOut:
        key = (q.event_id, q.view, q.text, q.mode, q.kinds, q.time_range, q.lifecycles, q.task, q.token_budget)
        nss = frozenset(ns for ns, _ in q.view.groups())
        if q.event_id:
            with self._lock:
                gen0 = [self._gen[ns] for ns in nss]
                if key in self._packets:
                    self.cache_hits += 1
                    self._packets.move_to_end(key)
                    return self._packets[key][0]
        budget = min(q.token_budget or self.r.max_tokens, self.r.max_tokens)
        items: list[ContextItem] = []
        chosen: list[MemoryRecord] = []
        used = 0

        def add(rec: MemoryRecord, score: float, reason: str, limit: int) -> bool:
            nonlocal used
            source = relayed_by(rec)
            cost = self.tokens(rec.content) + self.tokens(reason) + (self.tokens(source) if source else 0)
            if used + cost > limit or len(items) >= self.r.max_items:
                return False
            items.append(ContextItem(memory_id=rec.id, record_version=rec.record_version, kind=rec.kind,
                                     content=rec.content, reason=reason, source=source, score=round(score, 6)))
            chosen.append(rec)
            used += cost
            return True

        pairs = q.view.pairs()
        reserve = min(self.r.commitment_reserve_tokens, budget)
        for c in self.store.commitments(pairs, datetime.now(timezone.utc), self.r.max_items):
            add(c, 1.0, "commitment due", reserve)
        res = self.search(q)
        taken = {str(r.id) for r in chosen}
        for h in res.hits:
            if str(h.record.id) not in taken:
                add(h.record, h.score, "; ".join(h.reasons), budget)
        conflicts = self._conflicts(q.view, chosen)
        goals = [GoalSummary(goal_id=g.id, description=g.description, status=g.status)
                 for g in self.store.active_goals(pairs, self.r.max_goals)]
        evidence = list(dict.fromkeys([str(r.id) for r in chosen]
                                      + [str(e) for r in chosen for e in r.provenance.source_event_ids]))
        out = ContextGetOut(items=items, conflicts=conflicts, goals=goals, continuity="", evidence_ids=evidence,
                            token_count=used, degraded=res.degraded)
        if q.event_id:
            with self._lock:
                if [self._gen[ns] for ns in nss] != gen0:
                    return out  # invalidated mid-build: serve this answer once, never cache it
                self._packets[key] = (out, nss)
                while len(self._packets) > self.r.packet_cache_size:
                    self._packets.popitem(last=False)
        return out

    def _conflicts(self, view: View, chosen: list[MemoryRecord]) -> list[Conflict]:
        out, seen = [], set()
        for r in chosen:
            if r.lifecycle != Lifecycle.disputed or not r.revision.contradicts:
                continue
            others = [o for o in self.store.get_memories(r.namespace, [r.scope], [str(x) for x in r.revision.contradicts])
                      .values() if view.allows(o)]
            ids = frozenset([str(r.id)] + [str(o.id) for o in others])
            if len(ids) < 2 or ids in seen:
                continue
            seen.add(ids)
            desc = "unresolved: " + " vs ".join(f"'{x.content}'" for x in [r, *others])
            out.append(Conflict(memory_ids=sorted(ids), description=desc))
        return out
