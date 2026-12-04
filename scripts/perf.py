"""Performance report (SPEC 10, WP-19): `uv run python scripts/perf.py --memories 10000 [100000] --out docs/perf.json`.

Same path as the gate (`humanai.eval.gate.prepare`): an isolated install made from this machine's configuration,
`install` + `start --neo4j-only` as a user would run them. Per dataset size:
  1. in-process production composition (`Daemon.open_services`, what `serve` runs): the labeled fixture corpus plus
     synthetic distractors in the same namespaces/scopes, all written through the capture door (`remember`);
     ANN maintenance as the daemon's background step runs it; >= 200 varied labeled queries after a warmup pass:
     per-mode search latency (query embedding cached = excluded), query embedding alone, context assembly with the
     embedding cache cleared (= included), 4-way concurrent hybrid, and recall@5 / nDCG@10 of the same runs;
  2. the real daemon (`stop` -> `start`, timed cold start): idle and active CPU/RSS of the daemon and Neo4j,
     `context_get` latency through the authenticated HTTP API, and the goal-execution path (a real pytest step).
Disk growth per size. `off` at the end must leave 0 owned processes.
"""
from __future__ import annotations

import argparse
import json
import math
import platform
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psutil

from humanai.eval import gate as G

SEED = 20261204
MIN_QUERIES = 200
SYNTH_QUERIES = 150
LOAD_WORKERS = 8
CONCURRENCY = 4
IDLE_SECONDS = 30
GOAL_RUNS = 3
IMPORT_BATCH = 1000    # records per capture-door import transaction (`--import-above`)
MAINTAIN_EVERY = 2000  # writes between maintenance steps during the load (the daemon runs one every 600 s)

# ---------------- synthetic distractors: varied facts with unique entities, each with a paraphrased query ----------------

SYL = ["ka", "lo", "mi", "ra", "ven", "tor", "sel", "qui", "dan", "bri", "mo", "zen", "pa", "lu", "rex", "ti",
       "nor", "vel", "cas", "fi", "go", "har", "jun", "ost", "ple", "sun", "wy", "xan", "yor", "ell"]
PEOPLE = ["Ana Ruiz", "Ben Okafor", "Chen Wei", "Divya Nair", "Erik Holm", "Fatima Zahra", "Goran Petrov",
          "Hana Sato", "Ivo Novak", "Jade Brooks", "Kofi Mensah", "Lena Vogel", "Mateo Rossi", "Nia Clarke"]
DBS = ["PostgreSQL", "SQLite", "DynamoDB", "Redis", "Cassandra", "MongoDB", "ClickHouse", "MariaDB"]
SINKS = ["Loki", "Elasticsearch", "Datadog", "a rotating local file", "Splunk", "CloudWatch"]
LANGS = ["Python", "Rust", "Go", "TypeScript", "Java", "C#", "Kotlin", "Elixir"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
ERRS = ["a timeout talking to the cache", "an expired signing certificate", "a missing environment variable",
        "a flaky clock-dependent assertion", "an out-of-memory kill", "a schema migration that never ran"]
FIXES = ["the fixture was pinned", "the certificate was rotated", "the variable was added to CI",
         "the clock was injected", "the heap limit was raised", "the migration was re-applied"]
STYLES = ["short bullet points", "a changelog table", "plain prose with a summary first", "one line per ticket"]
FILLER = ["The team discussed this in the weekly sync and nobody objected.",
          "This came up again during the quarterly planning review.",
          "A note was added to the onboarding guide so new people see it early.",
          "Someone suggested revisiting it after the next major release, but no date was set.",
          "The decision was recorded in the project wiki with a link to the original thread.",
          "There is a dashboard panel for it, although few people look at it regularly."]

TEMPLATES = [  # (memory, query); {e} = unique entity
    ("{e} stores its records in {db}.", "which database does {e} keep its data in?"),
    ("The on-call owner for {e} this quarter is {p}.", "who is on call for {e}?"),
    ("{e} is deployed every {day} at {h}:00.", "on what day and time does {e} get released?"),
    ("Build {e} with `{tool} build --target {t}`.", "what command builds {e}?"),
    ("{e} exposes its health endpoint on port {port}.", "which port serves the {e} health check?"),
    ("The budget for {e} in Q{q} is {amt} dollars.", "how much money is allocated to {e} for Q{q}?"),
    ("Logs for {e} are shipped to {sink}.", "where do the logs of {e} end up?"),
    ("{e} was rewritten from {l1} to {l2} last year.", "what language is {e} written in now?"),
    ("On {date} the {e} test suite failed with {err} until {fix}.", "why did the {e} tests break on {date}?"),
    ("{p} asked that {e} release notes use {style}.", "how should the release notes for {e} be formatted?"),
    ("{e} must not be restarted during the {day} batch window.", "when is it unsafe to restart {e}?"),
    ("The staging copy of {e} runs at {e2}.internal:{port}.", "what is the staging address for {e}?"),
]


def _name(rng: random.Random, used: set[str]) -> str:
    while True:
        n = "".join(rng.choice(SYL) for _ in range(rng.choice((3, 4)))).capitalize()
        if n not in used:
            used.add(n)
            return n


def synth(n: int, rng: random.Random, used: set[str]) -> list[dict]:
    """n synthetic memories, each {key, ns, scope, content, query, entity}; lengths vary with 0-4 filler sentences."""
    out = []
    for _ in range(n):
        e = _name(rng, used)
        mem, q = rng.choice(TEMPLATES)
        d = datetime(2026, 1, 1) + timedelta(days=rng.randrange(330))
        i = rng.randrange(len(ERRS))
        v = dict(e=e, db=rng.choice(DBS), p=rng.choice(PEOPLE), day=rng.choice(DAYS), h=rng.randrange(6, 22),
                 tool=rng.choice(["make", "cargo", "gradle", "npm run", "just"]), t=rng.choice(["prod", "edge", "arm64"]),
                 port=rng.randrange(1025, 65000), q=rng.randrange(1, 5), amt=rng.randrange(5, 900) * 1000,
                 sink=rng.choice(SINKS), l1=rng.choice(LANGS), l2=rng.choice(LANGS), date=d.strftime("%B %d"),
                 err=ERRS[i], fix=FIXES[i], style=rng.choice(STYLES),
                 e2=e.lower())
        content = " ".join([mem.format(**v), *rng.sample(FILLER, rng.choice((0, 0, 1, 2, 4)))])
        ns, scope = rng.choices([("orion", "project"), ("vega", "project"), ("me", "user")], [4, 3, 3])[0]
        out.append({"key": f"syn-{e}", "ns": ns, "scope": scope, "content": content, "query": q.format(**v),
                    "entity": e, "episodic": "{date}" in mem})
    return out


# ---------------- helpers ----------------

def pct(xs: list[float], q: int) -> float:
    return round(G._pct(xs, q), 2) if xs else 0.0


def lat(xs: list[float]) -> dict:
    return {"n": len(xs), "p50_ms": pct(xs, 50), "p95_ms": pct(xs, 95), "max_ms": round(max(xs), 2) if xs else 0.0}


def du(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0


def owned_procs(layout) -> dict[str, psutil.Process]:
    from humanai.lifecycle import registry
    out = {}
    for role in ("daemon", "neo4j"):
        for e in registry.alive(layout, role):
            out[role] = psutil.Process(e.pid)
    return out


class Sampler:
    """CPU (% of one core) and RSS of the owned daemon and Neo4j, sampled every second in a thread."""

    def __init__(self, procs: dict[str, psutil.Process]):
        self.procs, self.rows, self._stop = procs, {k: [] for k in procs}, threading.Event()
        for p in procs.values():
            p.cpu_percent(None)
        self.t = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.wait(1.0):
            for k, p in self.procs.items():
                try:
                    with p.oneshot():
                        rss = sum(c.memory_info().rss for c in [p, *p.children(recursive=True)])
                        self.rows[k].append((p.cpu_percent(None), rss))
                except psutil.Error:
                    pass

    def __enter__(self):
        self.t.start()
        return self

    def __exit__(self, *a):
        self._stop.set()
        self.t.join()

    def summary(self) -> dict:
        out = {}
        for k, rows in self.rows.items():
            if rows:
                cpu, rss = [r[0] for r in rows], [r[1] for r in rows]
                out[k] = {"samples": len(rows), "cpu_mean_pct_of_one_core": round(sum(cpu) / len(cpu), 1),
                          "cpu_max_pct_of_one_core": round(max(cpu), 1), "rss_steady_mb": round(rss[-1] / 2**20, 1),
                          "rss_peak_mb": round(max(rss) / 2**20, 1), "cpu_series": [round(c) for c in cpu]}
        return out


def machine(s, layout) -> dict:
    jv = subprocess.run(["java", "-version"], capture_output=True, text=True).stderr.splitlines()
    vm = psutil.virtual_memory()
    cpu = platform.processor()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            cpu = winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
    except Exception:
        pass
    m = s.embedding.models[s.embedding.active]
    return {"cpu": cpu, "cores_physical": psutil.cpu_count(False), "threads": psutil.cpu_count(True),
            "ram_total_gb": round(vm.total / 2**30, 1), "ram_available_gb_at_start": round(vm.available / 2**30, 1),
            "os": platform.platform(), "python": sys.version.split()[0], "java": jv[0] if jv else "?",
            "neo4j": s.neo4j.version, "neo4j_heap": f"{s.neo4j.heap_initial}/{s.neo4j.heap_max}",
            "neo4j_pagecache": s.neo4j.pagecache, "embedding": f"{m.repo}@{m.revision}", "embedding_dim": m.dim,
            "onnx_intra_op_threads": s.embedding.intra_op_threads, "embedding_batch": s.embedding.batch_size,
            "retrieval_workers": s.retrieval.workers, "ann_min_rows": s.vector.ann_min_rows,
            "nprobes": s.vector.nprobes, "dense_k": s.retrieval.dense_k, "lexical_k": s.retrieval.lexical_k,
            "graph_hops": s.retrieval.graph_hops, "context_max_tokens": s.retrieval.max_tokens}


# ---------------- phase 1: in-process production composition ----------------

def quality(runs: list[tuple[dict, list[str]]]) -> dict:
    r5, nd = [], []
    for q, got in runs:
        rel = set(q["relevant"])
        r5.append(len(rel & set(got[:5])) / len(rel))
        dcg = sum(1 / math.log2(i + 2) for i, g in enumerate(got[:10]) if g in rel)
        nd.append(dcg / sum(1 / math.log2(i + 2) for i in range(min(len(rel), 10))))
    return {"queries": len(runs), "recall@5": round(sum(r5) / len(r5), 3), "ndcg@10": round(sum(nd) / len(nd), 3)}


def record(ns: str, x: dict, at: datetime):
    from humanai.contracts import MemoryRecord
    return MemoryRecord.model_validate({
        "id": str(uuid.uuid4()), "record_version": 1, "namespace": ns, "scope": x["scope"],
        "kind": "episodic" if x["episodic"] else "semantic", "content": x["content"], "entity_refs": [x["entity"]],
        "event_time": at.isoformat(), "recorded_time": at.isoformat(),
        "provenance": {"source_actor": "user", "source_type": "import"}, "epistemic_status": "user_asserted",
        "confidence": 0.9, "importance": 0.5, "salience": 0.5, "access": {"access_count": 0}, "lifecycle": "active",
        "revision": {}, "indexing": {"content_version": 1, "status": "pending"},
        "retention": {"sensitivity": "normal", "protected": False}, "attribution": {"mode": "direct"}})


def phase_inprocess(root: Path, prefix: str, ids: dict, target: int, syn_all: list[dict], queries: list[dict],
                    say, import_above: int) -> dict:
    from humanai.capture import Statement
    from humanai.daemon import Daemon
    from humanai.retrieval import MODES, Query
    from humanai.retrieval import evaluation as E
    from humanai.settings import load
    s, layout = load(root)
    d = Daemon(s, layout)
    t0 = time.perf_counter()
    d.open_services()
    out = {"open_services_s": round(time.perf_counter() - t0, 2)}
    try:
        if not ids:
            ids.update(E.load_corpus(d.capture, prefix))
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        todo = [x for x in syn_all if x["key"] not in ids][:max(0, target - len(ids))]

        def put(i_x):
            i, x = i_x
            st = Statement(content=x["content"], scope=x["scope"], occurred_at=base + timedelta(seconds=i),
                           kind="episodic" if x["episodic"] else "semantic", entities=[x["entity"]])
            ack = d.capture.remember(prefix + x["ns"], st, prefix + x["key"])
            if not ack.committed:
                raise RuntimeError(f"{x['key']} not committed: {ack}")
            return x["key"], ack.memory_id

        n_put = max(0, min(len(todo), import_above - len(ids)))
        bulk, todo = todo[n_put:], todo[:n_put]
        say(f"loading {len(todo)} memories by remember ({LOAD_WORKERS} writers), {len(bulk)} by batched import ...")
        t0 = time.perf_counter()
        start_n, maint_log = len(ids), []
        from humanai.projector import PROJECTION_LOCK
        with ThreadPoolExecutor(LOAD_WORKERS) as ex:
            for n, (k, mid) in enumerate(ex.map(put, enumerate(todo, start=len(ids))), 1):
                ids[k] = mid
                if n % MAINTAIN_EVERY == 0:
                    with PROJECTION_LOCK:
                        maint_log.append(d.index.maintain())
                    say(f"  {start_n + n} memories, {n / (time.perf_counter() - t0):.0f}/s; {maint_log[-1]}")
        put_s = time.perf_counter() - t0
        t1 = time.perf_counter()
        for b in range(0, len(bulk), IMPORT_BATCH):
            by_ns: dict[str, list] = {}
            for i, x in enumerate(bulk[b:b + IMPORT_BATCH], start=len(ids)):
                rec = record(prefix + x["ns"], x, base + timedelta(seconds=i))
                by_ns.setdefault(prefix + x["ns"], []).append((x["key"], rec))
            for ns, pairs in by_ns.items():
                out_i = d.capture.import_namespace(ns, [r for _, r in pairs], [], [], [], [])
                if len(out_i["written"].get("memory", [])) != len(pairs) or out_i["indexing"] != "indexed":
                    raise RuntimeError(f"import batch not fully written/indexed: {out_i['indexing']}")
                ids.update({k: str(r.id) for k, r in pairs})
            with PROJECTION_LOCK:
                maint_log.append(d.index.maintain())
            if (b // IMPORT_BATCH) % 10 == 9:
                say(f"  {len(ids)} memories, {(b + IMPORT_BATCH) / (time.perf_counter() - t1):.0f}/s; {maint_log[-1]}")
        import_s = time.perf_counter() - t1
        load_s = time.perf_counter() - t0
        todo = todo + bulk
        t0 = time.perf_counter()
        maint = d.index.maintain()
        out["load"] = {"memories_total": len(ids), "added": len(todo), "seconds": round(load_s, 1),
                       "per_second": round(len(todo) / load_s, 1) if load_s else None, "writers": LOAD_WORKERS,
                       "by_remember": n_put, "remember_s": round(put_s, 1),
                       "by_import": len(bulk), "import_s": round(import_s, 1), "import_batch": IMPORT_BATCH,
                       "maintain_during_load": maint_log, "maintain": maint, "maintain_s": round(time.perf_counter() - t0, 1),
                       "vector_rows": d.index.table.count_rows()}
        lens = [len(x["content"]) for x in syn_all[:len(ids)]]
        out["content_chars"] = {"min": min(lens), "p50": sorted(lens)[len(lens) // 2], "max": max(lens)}
        say(f"  loaded {len(ids)} in {load_s:.0f}s; {maint}")

        def view(q):
            return E.view_for(q, prefix)

        def resolve(q):
            return {**q, "relevant": [ids[k] for k in q["relevant"]]}

        qs = [resolve(q) for q in queries]
        say(f"warmup + timed queries ({len(qs)} per mode) ...")
        for q in qs:  # warmup: model, caches, query embeddings
            d.retrieval.search(Query(q["query"], view(q)))
        modes, errors, vmodes, graph = {}, 0, set(), []  # graph: records added by expansion per hybrid query
        for mode in MODES:
            ms, runs = [], []
            for q in qs:
                t0 = time.perf_counter()
                try:
                    res = d.retrieval.search(Query(q["query"], view(q), mode=mode))
                except Exception:
                    errors += 1
                    continue
                ms.append((time.perf_counter() - t0) * 1000)
                vmodes.add(res.mode)
                if mode == "hybrid":
                    graph.append(res.stats.get("graph", 0))
                runs.append((q, [str(h.record.id) for h in res.hits]))
            syn_ids = {v for k, v in ids.items() if k.startswith("syn-")}
            misses = [{"id": q["id"], "category": q.get("category"), "query": q["query"],
                       "top5_synthetic": sum(g in syn_ids for g in got[:5]),
                       "relevant_rank": next((i + 1 for i, g in enumerate(got) if g in q["relevant"]), None)}
                      for q, got in runs if q["set"] == "heldout" and not set(q["relevant"]) <= set(got[:5])]
            modes[mode] = {**lat(ms), "heldout_misses": misses,
                           "quality_fixture_heldout": quality([r for r in runs if r[0]["set"] == "heldout"]),
                           "quality_fixture_all": quality([r for r in runs if r[0]["set"] != "synthetic"]),
                           "quality_synthetic": quality([r for r in runs if r[0]["set"] == "synthetic"])}
        emb, ctx, ctx_tokens = [], [], []
        for q in qs:
            t0 = time.perf_counter()
            d.embedder.embed([q["query"]], query=True)
            emb.append((time.perf_counter() - t0) * 1000)
            with d.retrieval._lock:
                d.retrieval._qvec.clear()  # context assembly INCLUDING query embedding
            t0 = time.perf_counter()
            pkt = d.retrieval.context(Query(q["query"], view(q)))
            ctx.append((time.perf_counter() - t0) * 1000)
            ctx_tokens.append(pkt.token_count)
        conc = []

        def one(q):
            t0 = time.perf_counter()
            d.retrieval.search(Query(q["query"], view(q)))
            return (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        with ThreadPoolExecutor(CONCURRENCY) as ex:
            conc = list(ex.map(one, qs))
        wall = time.perf_counter() - t0
        out.update({"queries": len(qs), "errors": errors, "vector_search_mode": sorted(vmodes),
                    "graph_expansion": {"queries_with_expansion": sum(1 for g in graph if g),
                                        "records_added_mean": round(sum(graph) / len(graph), 2) if graph else 0},
                    "search": modes, "query_embedding": lat(emb),
                    "context_incl_embedding": {**lat(ctx), "mean_tokens": round(sum(ctx_tokens) / len(ctx_tokens))},
                    "hybrid_concurrent": {**lat(conc), "concurrency": CONCURRENCY,
                                          "throughput_qps": round(len(qs) / wall, 1)},
                    "harness_rss_mb": round(psutil.Process().memory_info().rss / 2**20, 1)})
    finally:
        d.close_services()
    return out


# ---------------- phase 2: the real daemon ----------------

def phase_daemon(root: Path, work: Path, prefix: str, queries: list[dict], say) -> dict:
    from humanai.auth import ProfileStore
    from humanai.contracts import ClientKind, Scope
    from humanai.daemon.client import call, cli_token
    from humanai.settings import load
    s, layout = load(root)
    out = {}
    rc, o = G.cli(root, "stop", timeout=300)
    assert rc == 0 and "owned processes remaining: 0" in o, o[-500:]
    t0 = time.perf_counter()
    rc, o = G.cli(root, "start")
    wall = time.perf_counter() - t0
    assert rc == 0 and "daemon: ready" in o, o[-800:]
    neo = re.search(r"neo4j: ready in ([\d.]+)s", o)
    dae = re.search(r"daemon: ready in ([\d.]+)s", o)
    out["cold_start"] = {"wall_s": round(wall, 1), "neo4j_ready_s": float(neo.group(1)) if neo else None,
                         "daemon_ready_s_incl_model_load": float(dae.group(1)) if dae else None}
    say(f"cold start: {out['cold_start']}")
    procs = owned_procs(layout)
    time.sleep(5)  # let startup work (reconcile, first scheduler tick) settle
    say(f"idle sampling {IDLE_SECONDS}s ...")
    with Sampler(procs) as sm:
        time.sleep(IDLE_SECONDS)
    out["idle"] = sm.summary()
    store = ProfileStore(s, layout)
    prof, _ = store.create(ClientKind.cli, prefix + "orion", [Scope.project, Scope.user], ["companion"], label="perf")
    token = store.read_token(str(prof.profile_id))
    ms, errors = [], 0
    orion = [q for q in queries if q["ns"] == "orion"]
    batch = (orion * (MIN_QUERIES // max(1, len(orion)) + 1))[:MIN_QUERIES]
    say(f"active: {len(batch)} context_get calls through the HTTP API ...")
    with Sampler(procs) as sm:
        for i, q in enumerate(batch):
            t0 = time.perf_counter()
            try:
                call(layout, "POST", "/v1/tools/context_get", {"query": q["query"] + ("" if i < len(orion) else f" #{i}")},
                     token=token, timeout=60)
            except Exception:
                errors += 1
                continue
            ms.append((time.perf_counter() - t0) * 1000)
    out["active_context_get"] = {"api": {**lat(ms), "errors": errors,
                                         "note": "HTTP + auth + daemon pool; first pass per text embeds the query"},
                                 "resources": sm.summary()}
    proj = work / "projects" / "perf" / "proj"
    (proj / "tests").mkdir(parents=True, exist_ok=True)
    (proj / "pyproject.toml").write_text("[project]\nname = 'calc'\nversion = '0'\n", encoding="utf-8")
    (proj / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (proj / "tests" / "test_calc.py").write_text(G.TEST, encoding="utf-8")
    api = G.Api(root)
    runs = []
    say(f"goal execution: {GOAL_RUNS} goals with a real pytest step ...")
    with Sampler(procs) as sm:
        for i in range(GOAL_RUNS):
            t0 = time.perf_counter()
            g = api.tool("goal_upsert", {"goal": G._goal(f"perf: run the calc tests ({i})", proj, proj.parent)})
            gid = str(g.get("goal_id") or g.get("goal", {}).get("id") or g.get("id"))
            st = G._wait(lambda: (x := api.tool("goal_status", {"goal_id": gid})["goal"]["status"])
                         in ("succeeded", "failed", "blocked") and x, 180, poll=0.2) or "timeout"
            runs.append({"status": st, "seconds": round(time.perf_counter() - t0, 2)})
    tasks = call(layout, "GET", "/v1/tasks?view=all&limit=50", token=cli_token(s, layout))["tasks"]
    for r in tasks:
        if "perf: run the calc tests" in (r.get("objective") or "") and r["created_at"] and r["updated_at"]:
            secs = (datetime.fromisoformat(r["updated_at"]) - datetime.fromisoformat(r["created_at"])).total_seconds()
            runs.append({"task": r["id"][:8], "state": r["state"], "task_created_to_done_s": round(secs, 2)})
    out["goal_execution"] = {"runs": runs, "resources": sm.summary(),
                             "note": "goal_upsert -> scheduler -> controller -> tool executor (pytest subprocess) -> "
                                     "verified outcome; polled every 0.2 s"}
    st = call(layout, "GET", "/v1/status")
    out["status_excerpt"] = {k: st.get(k) for k in ("vector", "embedding", "degraded", "last_background", "budgets")
                             if k in st}
    return out


# ---------------- ANN vs exact on an existing perf root ----------------

def ann_vs_exact(root: Path, report: Path, say) -> dict:
    """Same dense queries, ANN (configured nprobes/refine) vs forced exact scan: top-10 overlap and latency."""
    from humanai.daemon import Daemon
    from humanai.eval.fixtures import retrieval as fx
    from humanai.settings import load
    rep_ = json.loads(report.read_text(encoding="utf-8"))
    rng = random.Random(SEED)
    used = {e for x in fx.load("corpus") for e in x.get("entities", [])}
    syn = synth(max(s["memories"] for s in rep_["sizes"]), rng, used)
    rc, o = G.cli(root, "on")
    rc, o = G.cli(root, "start", "--neo4j-only")
    assert rc == 0, o[-500:]
    s, layout = load(root)
    d = Daemon(s, layout)
    d.open_services()
    try:
        ns = set(d.index.table.search().select(["namespace"]).limit(None).to_arrow().column("namespace").to_pylist())
        texts = [q["query"] for split in ("dev", "heldout") for q in fx.load(split)] +                 [x["query"] for x in rng.sample(syn[:10000], SYNTH_QUERIES)]
        overlap, ann_ms, exact_ms = [], [], []
        for text in texts:
            vec = d.embedder.embed([text], query=True)[0]
            for n in sorted(ns):
                scopes = ["user"] if n.endswith("-me") else ["project", "session"]
                t0 = time.perf_counter()
                a = d.index.search(vec, n, scopes, 10)
                ann_ms.append((time.perf_counter() - t0) * 1000)
                t0 = time.perf_counter()
                e = d.index.search(vec, n, scopes, 10, exact=True)
                exact_ms.append((time.perf_counter() - t0) * 1000)
                if e.candidates:
                    ea = {c.record_id for c in e.candidates}
                    overlap.append(len(ea & {c.record_id for c in a.candidates}) / len(ea))
        out = {"searches": len(ann_ms), "ann_mode": a.mode, "probed_fraction": round(a.probed_fraction, 3),
               "partitions": d.index.ann_partitions(), "ann_recall@10_vs_exact": round(sum(overlap) / len(overlap), 3),
               "ann": lat(ann_ms), "exact": lat(exact_ms), "rows": d.index.table.count_rows()}
    finally:
        d.close_services()
        G.cli(root, "off", timeout=300)
    rep_["ann_vs_exact"] = out
    report.write_text(json.dumps(rep_, indent=2), encoding="utf-8")
    say(f"ann vs exact: {out}")
    return out


# ---------------- main ----------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--memories", type=int, nargs="+", default=[10000])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--work", type=Path)
    ap.add_argument("--import-above", type=int, default=10**9,
                    help="memories beyond this count are written by the capture door's batched import path")
    ap.add_argument("--ann-vs-exact", type=Path, metavar="ROOT",
                    help="only compare ANN with exact search on an existing perf install root; adds to --out")
    a = ap.parse_args(argv)
    if a.ann_vs_exact:
        ann_vs_exact(a.ann_vs_exact, a.out, print)
        return 0
    from humanai.eval.fixtures import retrieval as fx
    from humanai.retrieval import evaluation as E
    from humanai.settings import load
    say = lambda m: print(m, flush=True)  # noqa: E731
    work = Path(a.work or tempfile.mkdtemp(prefix="humanai-perf-"))
    root, overrides = G.prepare(None, work, live=False, say=say)
    s, layout = load(root)
    rng = random.Random(SEED)
    used = {e for x in fx.load("corpus") for e in x.get("entities", [])}
    syn_all = synth(max(a.memories), rng, used)
    fixture_q = [{**q, "set": split} for split in ("dev", "heldout") for q in fx.load(split)]
    syn_q = [{"query": x["query"], "ns": x["ns"] if x["ns"] != "me" else "orion", "scopes": ["project", "user"],
              "user_ns": "me", "relevant": [x["key"]], "set": "synthetic", "id": x["key"]}
             for x in rng.sample(syn_all[:min(a.memories) - len(fx.load("corpus"))], SYNTH_QUERIES)]
    queries = fixture_q + syn_q
    assert len(queries) >= MIN_QUERIES, len(queries)
    report = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "seed": SEED,
              "command": "uv run python scripts/perf.py " + " ".join(sys.argv[1:]), "machine": machine(s, layout),
              "install_overrides": overrides, "queries": {"fixture_dev": 52, "fixture_heldout": 58,
                                                         "synthetic": len(syn_q), "total": len(queries)},
              "sizes": []}
    prefix, ids = E.new_prefix(), {}
    try:
        rc, o = G.cli(root, "install")
        assert rc == 0, o[-800:]
        disk0 = du(layout.root / "data")
        for n in sorted(a.memories):
            say(f"== {n} memories")
            rc, o = G.cli(root, "start", "--neo4j-only")
            assert rc == 0, o[-800:]
            size = {"memories": n, "in_process": phase_inprocess(root, prefix, ids, n, syn_all, queries, say,
                                                                 a.import_above)}
            size["daemon"] = phase_daemon(root, work, prefix, queries, say)
            rc, o = G.cli(root, "stop", timeout=300)
            size["disk"] = {"data_dir_mb": round(du(layout.root / "data") / 2**20, 1),
                            "growth_mb_since_install": round((du(layout.root / "data") - disk0) / 2**20, 1),
                            "parts_mb": {p.name: round(du(p) / 2**20, 1) for p in (layout.root / "data").iterdir()
                                         if p.is_dir()}}
            report["sizes"].append(size)
            a.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    finally:
        rc, o = G.cli(root, "off", timeout=300)
        m = re.search(r"owned processes remaining: (\d+)", o)
        report["off"] = {"exit": rc, "owned_remaining": int(m.group(1)) if m else None}
        a.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        say(f"off: {report['off']}; report: {a.out}; work dir: {work}")
    return 0 if report["off"]["owned_remaining"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
