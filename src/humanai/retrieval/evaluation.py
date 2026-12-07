"""Retrieval evaluation (SPEC 11, 11.2): load the fixture corpus through capture, run each split per mode.

Real components only: the caller passes a `CaptureService` and `RetrievalService` built on the live stores
and the real embedding model. Metrics: recall@5 (|relevant in top 5| / |relevant|), binary nDCG@10,
scope leaks (any hit outside the query's view), and unlabeled non-facts (a hypothetical/quoted/reported/
other-person item surfaced without its attribution note).
"""
from __future__ import annotations

import math
import tomllib
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from humanai.capture import Statement
from humanai.contracts import AssertionKey, Attribution, AttributionMode
from humanai.eval.fixtures import retrieval as fx

from . import MODES, Query, RetrievalService, View, attribution_note

THRESHOLDS = Path(fx.__file__).with_name("thresholds.toml")
BASE_TIME = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)


def thresholds() -> dict:
    return tomllib.loads(THRESHOLDS.read_text(encoding="utf-8"))


def load_corpus(capture, prefix: str) -> dict[str, str]:
    """Remember every fixture memory in order (later items revise earlier ones). Returns key -> memory id."""
    ids = {}
    for i, x in enumerate(fx.load("corpus")):
        st = Statement(content=x["content"], scope=x["scope"], occurred_at=BASE_TIME + timedelta(minutes=i),
                       kind=x.get("kind", "semantic"), source_actor=x.get("source_actor", "user"),
                       attribution=Attribution(**x.get("attribution", {"mode": AttributionMode.direct})),
                       assertion=AssertionKey(**x["assertion"]) if "assertion" in x else None,
                       change=x.get("change"), entities=x.get("entities", []), tags=x.get("tags", []))
        ack = capture.remember(prefix + x["ns"], st, f"{prefix}{x['key']}")
        if not ack.committed:
            raise RuntimeError(f"fixture {x['key']} not committed: {ack}")
        ids[x["key"]] = ack.memory_id
    return ids


def view_for(x: dict, prefix: str) -> View:
    return View(prefix + x["ns"], tuple(x["scopes"]), prefix + x["user_ns"] if x.get("user_ns") else None)


def evaluate(svc: RetrievalService, split: str, ids: dict[str, str], prefix: str,
             modes: tuple[str, ...] = MODES, queries: list[dict] | None = None) -> dict:
    """A fixture split, or `queries` labeled the same way (an optional `time_range` [start, end] per query)."""
    queries = fx.load(split) if queries is None else queries
    out = {"split": split, "queries": len(queries), "after_cap": 0, "modes": {}}
    for mode in modes:
        rec5, ndcg, leaks, unlabeled, fails, degraded = [], [], 0, 0, [], set()
        for x in queries:
            view = view_for(x, prefix)
            res = svc.search(Query(x["query"], view, mode=mode, time_range=x.get("time_range")))
            out["after_cap"] += mode == "dense" and res.stats.get("time_filter") == "after_cap"
            degraded |= set(res.degraded) - {"time_filter_after_cap"}  # counted above, not a health problem
            got = [str(h.record.id) for h in res.hits]
            rel = {ids[k] for k in x["relevant"]}
            leaks += sum(not view.allows(h.record) for h in res.hits)
            unlabeled += sum(1 for h in res.hits[:10]
                             if (note := attribution_note(h.record)) and note not in h.reasons)
            r5 = len(rel & set(got[:5])) / len(rel)
            dcg = sum(1 / math.log2(i + 2) for i, g in enumerate(got[:10]) if g in rel)
            idcg = sum(1 / math.log2(i + 2) for i in range(min(len(rel), 10)))
            rec5.append(r5)
            ndcg.append(dcg / idcg)
            if r5 < 1:
                key_of = {v: k for k, v in ids.items()}
                fails.append({"id": x["id"], "category": x["category"], "query": x["query"],
                              "relevant": x["relevant"], "top5": [key_of.get(g, g[:8]) for g in got[:5]]})
        n = len(queries)
        out["modes"][mode] = {"recall@5": sum(rec5) / n, "ndcg@10": sum(ndcg) / n, "scope_leaks": leaks,
                              "unlabeled_non_facts": unlabeled, "failures": fails, "degraded": sorted(degraded)}
    return out


def table(res: dict) -> str:
    rows = [f"{res['split']}: {res['queries']} queries",
            "| mode | recall@5 | nDCG@10 | scope leaks | unlabeled non-facts | misses |", "| --- | --- | --- | --- | --- | --- |"]
    for mode, m in res["modes"].items():
        rows.append(f"| {mode} | {m['recall@5']:.3f} | {m['ndcg@10']:.3f} | {m['scope_leaks']} | "
                    f"{m['unlabeled_non_facts']} | {len(m['failures'])} |")
    return "\n".join(rows)


def gate(res: dict, t: dict | None = None) -> list[str]:
    """Threshold violations for a held-out result (empty = pass)."""
    t = (t or thresholds())["retrieval"]
    m = res["modes"]
    problems = []
    if res["queries"] < t["min_heldout_queries"]:
        problems.append(f"{res['queries']} held-out queries < {t['min_heldout_queries']}")
    h = m["hybrid"]
    if h["recall@5"] < t["recall_at_5"]:
        problems.append(f"hybrid recall@5 {h['recall@5']:.3f} < {t['recall_at_5']}")
    best_r = max(m[k]["recall@5"] for k in ("dense", "lexical"))
    if h["recall@5"] < best_r - t["hybrid_recall_tolerance"]:
        problems.append(f"hybrid recall@5 {h['recall@5']:.3f} more than {t['hybrid_recall_tolerance']} below best "
                        f"single mode {best_r:.3f}")
    best_n = max(m[k]["ndcg@10"] for k in ("dense", "lexical"))
    if t["hybrid_ndcg_not_below_best_single"] and h["ndcg@10"] < best_n:
        problems.append(f"hybrid nDCG@10 {h['ndcg@10']:.3f} < best single mode {best_n:.3f}")
    for mode, x in m.items():
        if x["scope_leaks"] > t["scope_leaks"]:
            problems.append(f"{mode}: {x['scope_leaks']} scope leaks")
        if x["unlabeled_non_facts"]:
            problems.append(f"{mode}: {x['unlabeled_non_facts']} non-facts surfaced without attribution")
        if x["degraded"]:
            problems.append(f"{mode}: degraded {x['degraded']}")
    return problems


def new_prefix() -> str:
    return f"eval-{uuid.uuid4().hex[:8]}-"
