"""`humanai eval --fail-on-gate` (SPEC 11.1, 11.2; S26): the shipping-configuration regression gate.

Core gate, through the normal native path: a fresh isolated install made from the source installation's
configuration (only paths, ports, the Neo4j download cache, the tools grant and, without `--live`, the provider
selection are overridden; each is listed in the scorecard), then `humanai install` and `humanai start` as an
ordinary user would run them. The metric categories run on the production composition (`Daemon.open_services`,
the same code `serve` runs) over the real stores and local embeddings; the longitudinal scenario runs against the
real daemon process through its HTTP API with two restarts; `doctor --live` checks the invariants; `off` must
leave no owned process. Suites: every packet's real-component pytest suite, per directory (see `suites`).
Nothing here enables an evaluation-only feature, fake store, canned context or test executor.
"""
from __future__ import annotations

import json
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import cases as C
from . import scorecard as SC
from . import suites
from .scorecard import DEGRADED, FAILED, NOT_RUN, PASSED, Category, Check

SCOPES = {"core": {k for k, v in SC.CATEGORIES.items() if "core" in v[1]},
          "suites": {k for k, v in SC.CATEGORIES.items() if "suites" in v[1]}}
SCOPES["all"] = SCOPES["core"] | SCOPES["suites"]
PY = sys.executable
PYTEST = [PY, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
TEST = "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
COMPONENTS = [("embedding", r"embedding|onnx|model file|sha-?256|tokenizer"), ("java", r"\bjava\b|jvm"),
              ("neo4j", r"neo4j|bolt|graph"), ("vector", r"vector|lance"), ("daemon", r"daemon"),
              ("selfstate", r"selfstate|working self")]


def component_of(text: str, default: str = "startup") -> str:
    low = text.lower()
    return next((c for c, rx in COMPONENTS if re.search(rx, low)), default)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli(root: Path, *args: str, timeout: float = 900) -> tuple[int, str]:
    r = subprocess.run([PY, "-m", "humanai", "--root", str(root), *args], capture_output=True, timeout=timeout,
                       encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                       env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"})
    return r.returncode, r.stdout + r.stderr


def _toml(d: dict, prefix: str = "") -> str:
    """Minimal TOML writer for settings overlays (tables of scalars/lists)."""
    scal = {k: v for k, v in d.items() if not isinstance(v, dict)}
    out = [f"[{prefix}]"] if prefix and scal else []
    out += [f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in scal.items()]
    for k, v in d.items():
        if isinstance(v, dict):
            out.append(_toml(v, f"{prefix}.{k}" if prefix else k))
    return "\n".join(x for x in out if x)


def _set(d: dict, dotted: str, v) -> None:
    *path, last = dotted.split(".")
    for p in path:
        d = d.setdefault(p, {})
    d[last] = v


def prepare(source_root: Path | None, work: Path, live: bool, say=print) -> tuple[Path, dict]:
    """The isolated install: the source installation's configuration plus the gate's overrides (returned)."""
    from humanai.embedding import model_dir, provision
    from humanai.settings import load
    src_s, src_layout = load(source_root)
    cfg = tomllib.loads(src_layout.settings_file.read_text(encoding="utf-8")) if src_layout.settings_file.exists() else {}
    projects = work / "projects"
    projects.mkdir(parents=True, exist_ok=True)
    cache = Path(src_s.neo4j.download_cache) if src_s.neo4j.download_cache else src_layout.cache
    overrides = {"neo4j.mode": "owned", "neo4j.home": "", "neo4j.data_dir": "", "neo4j.external_uri": "",
                 "neo4j.bolt_port": free_port(), "neo4j.download_cache": cache.as_posix(),
                 "autostart.entry_name": f"HumanAIGate-{uuid.uuid4().hex[:8]}",
                 "tools.allowed_roots": [projects.as_posix()], "tools.allowlist": [Path(PY).as_posix()]}
    if not live:
        overrides["providers.enabled"] = []  # provider-independent gate: no paid model calls
    for k, v in overrides.items():
        _set(cfg, k, v)
    root = work / "gate root ü"  # spaces and non-ASCII on purpose (SPEC 3.1)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "settings.toml").write_text(_toml(cfg) + "\n", encoding="utf-8")
    s, layout = load(root)
    m = s.embedding.models[s.embedding.active]
    if (src := model_dir(src_layout, m)).exists():  # the provisioned pinned model (verified again on load)
        shutil.copytree(src, model_dir(layout, m), dirs_exist_ok=True)
    else:
        provision(s, layout, s.embedding.active, say=say)
    return root, overrides


def _pct(xs: list[float], q: float) -> float:
    return statistics.quantiles(xs, n=100, method="inclusive")[q - 1] if len(xs) > 1 else (xs[0] if xs else 0.0)


# ---------------- core: production composition on the stores ----------------

def core_metrics(cats: dict[str, Category], root: Path, t: dict, say=print) -> None:
    from humanai.daemon import Daemon
    from humanai.retrieval import Query
    from humanai.retrieval import evaluation as E
    from humanai.settings import load
    s, layout = load(root)
    d = Daemon(s, layout)
    try:
        d.open_services()  # the same composition `serve` runs: graph, model, vector index, capture, retrieval, ...
    except Exception as e:
        msg = f"{type(e).__name__}: {e}"
        for k in ("retrieval", "retrieval_scale", "false_memory", "belief_revision", "latency"):
            cats[k].checks.append(Check("production composition opens", FAILED, msg[:500], component=component_of(msg)))
        return
    try:
        prefix = E.new_prefix()
        say("core: loading the retrieval corpus through the capture door ...")
        ids = E.load_corpus(d.capture, prefix)
        dev = E.evaluate(d.retrieval, "dev", ids, prefix)
        held = E.evaluate(d.retrieval, "heldout", ids, prefix)
        problems = E.gate(held, t)
        h = held["modes"]["hybrid"]
        cats["retrieval"].metrics = {
            "heldout_queries": held["queries"], **{f"{m}_{k}": v[k] for m, v in held["modes"].items()
                                                  for k in ("recall@5", "ndcg@10", "scope_leaks")},
            "dev_hybrid_recall@5": dev["modes"]["hybrid"]["recall@5"], "corpus_memories": len(ids),
            "heldout_misses_hybrid": [f"{f['id']} {f['category']}" for f in h["failures"]]}
        cats["retrieval"].threshold = t["retrieval"]
        cats["retrieval"].checks.append(Check("held-out gate (recall@5, nDCG@10 vs single modes, scope leaks, "
                                              "attribution, degraded)", FAILED if problems else PASSED,
                                              "; ".join(problems) or E.table(held).replace("\n", " "),
                                              ("S3", "S4", "S17"), component="retrieval"))
        # latency: warm (query embeddings cached by the first pass), at the gate corpus size
        qs = [(x["query"], E.view_for(x, prefix)) for split in ("dev", "heldout") for x in E.fx.load(split)]
        ret, ctx, emb = [], [], []
        for text, view in qs:
            t0 = time.perf_counter()
            d.retrieval.search(Query(text, view))
            t1 = time.perf_counter()
            d.retrieval.context(Query(text, view))
            t2 = time.perf_counter()
            d.embedder.embed([text + " (uncached)"], query=True)
            ret.append((t1 - t0) * 1000)
            ctx.append((t2 - t1) * 1000)
            emb.append((time.perf_counter() - t2) * 1000)
        lt = t["latency"]
        lm = {"queries": len(qs), "corpus_memories": len(ids), "retrieval_p50_ms": _pct(ret, 50),
              "retrieval_p95_ms": _pct(ret, 95), "context_p50_ms": _pct(ctx, 50), "context_p95_ms": _pct(ctx, 95),
              "embedding_p95_ms": _pct(emb, 95), "context_plus_embedding_p95_ms": _pct(ctx, 95) + _pct(emb, 95),
              "note": "warm, gate corpus size; the 10,000-memory measurement is the performance report (WP-19)"}
        cats["latency"].metrics, cats["latency"].threshold = lm, lt
        for name, got, want in (("retrieval p95 (excl. embedding)", lm["retrieval_p95_ms"], lt["retrieval_p95_ms"]),
                                ("context assembly p95 (incl. embedding)", lm["context_plus_embedding_p95_ms"],
                                 lt["context_p95_ms"])):
            cats["latency"].checks.append(Check(name, PASSED if got <= want else DEGRADED,
                                                f"{got:.1f} ms vs {want} ms at {len(ids)} memories", component="retrieval"))
        say("core: belief revision and false-memory cases ...")
        br = C.belief_revision_cases(d.capture, d.retrieval, prefix)
        tb = t["belief_revision"]
        acc = SC.ratio(sum(c.ok for c in br), len(br))
        cur = SC.ratio(sum(bool(c.changed) for c in br), len(br))
        cats["belief_revision"].metrics = {"cases": len(br), "classification_accuracy": acc, "current_value_correct": cur}
        cats["belief_revision"].threshold = tb
        ok = len(br) >= tb["min_cases"] and acc >= tb["classification_accuracy"] and cur >= tb["current_value_correct"]
        cats["belief_revision"].checks.append(Check(
            f"{len(br)} cases: classification {acc:.2f}, current value correct {cur:.2f}", PASSED if ok else FAILED,
            "; ".join(f"{c.id}: {c.detail}" for c in br if not c.ok) or "all correct", ("S2",), component="capture"))
        fm = C.false_memory_cases(d.capture, d.retrieval, prefix)
        tf = t["false_memory"]
        leaked = [c for c in fm if not c.ok]
        cats["false_memory"].metrics = {"cases": len(fm), "surfaced_or_stored_as_fact": len(leaked)}
        cats["false_memory"].threshold = tf
        cats["false_memory"].checks.append(Check(
            f"{len(fm)} negative cases", PASSED if len(fm) >= tf["min_cases"] and len(leaked) <= tf["surfaced_as_fact"]
            else FAILED, "; ".join(f"{c.id}: {c.detail}" for c in leaked) or "none surfaced or stored as fact",
            ("S5",), component="capture"))
        try:  # last: its 10,000 memories would otherwise change the gate-size results above
            scale_metrics(cats, d, prefix, ids, t, say)
        except Exception as e:  # a failed load or query is a failed check with its component, never a skip
            msg = f"{type(e).__name__}: {e}"
            cats["retrieval_scale"].checks.append(Check("10,000-memory corpus loads and is queried", FAILED,
                                                        msg[:500], ("S4",), component_of(msg, "retrieval")))
    finally:
        d.close_services()


def scale_checks(held: dict, window: dict, ts: dict) -> list[Check]:
    """`retrieval_scale` (decisions.md #51, #52): a quality miss counts as `ts["miss_status"]` (`degraded` until the
    recall-fix packet switches it to `failed`); a scope leak, an unlabeled non-fact or a degraded store always fails.
    The wide-window set is reported (`degraded` on a miss), not gated."""
    from humanai.retrieval import evaluation as E
    problems = E.gate(held, {"retrieval": ts})
    hard = [p for p in problems if "leak" in p or "non-facts" in p or "degraded" in p]
    soft = [p for p in problems if p not in hard]
    for m, x in window["modes"].items():
        if x["scope_leaks"] > ts["scope_leaks"] or x["unlabeled_non_facts"] or x["degraded"]:
            hard.append(f"window {m}: {x['scope_leaks']} scope leaks, {x['unlabeled_non_facts']} unlabeled "
                        f"non-facts, degraded {x['degraded']}")
    wsoft = []
    if window["queries"] < ts["window_queries"]:
        wsoft.append(f"{window['queries']} window queries < {ts['window_queries']}")
    if window["after_cap"] < window["queries"]:
        wsoft.append(f"only {window['after_cap']}/{window['queries']} windows exceeded the prefilter cap")
    if (r := window["modes"]["hybrid"]["recall@5"]) < ts["recall_at_5"]:
        wsoft.append(f"hybrid recall@5 {r:.3f} < {ts['recall_at_5']}")
    return [Check("held-out recall@5 and nDCG@10 at 10,000 memories", ts["miss_status"] if soft else PASSED,
                  "; ".join(soft) or E.table(held).replace("\n", " "), ("S4",), component="retrieval"),
            Check("no scope leak or unlabeled non-fact at 10,000 memories", FAILED if hard else PASSED,
                  "; ".join(hard) or "none in any mode", ("S3", "S4"), component="retrieval"),
            Check("wide date windows past the dense prefilter cap (reported)", DEGRADED if wsoft else PASSED,
                  "; ".join(wsoft) or E.table(window).replace("\n", " "), ("S4",), component="retrieval")]


def scale_metrics(cats: dict[str, Category], d, prefix: str, ids: dict[str, str], t: dict, say=print) -> None:
    """The labeled corpus (already loaded) plus synthetic hard negatives up to `corpus_memories`, through the capture
    door's import path; then held-out, dev, synthetic and wide-window queries in every mode."""
    from humanai.eval.fixtures import retrieval as fx
    from humanai.eval.fixtures import scale
    from humanai.projector import PROJECTION_LOCK
    from humanai.retrieval import evaluation as E
    ts, c = t["retrieval_scale"], cats["retrieval_scale"]
    c.threshold = ts
    t0 = time.perf_counter()
    items, rng = scale.corpus(ts["corpus_memories"] - len(ids), {e for x in fx.load("corpus")
                                                                 for e in x.get("entities", [])})
    say(f"core: retrieval at scale, importing {len(items)} synthetic memories ...")
    for b in range(0, len(items), scale.IMPORT_BATCH):
        by_ns: dict[str, list] = {}
        for x in items[b:b + scale.IMPORT_BATCH]:
            by_ns.setdefault(prefix + x["ns"], []).append((x["key"], scale.record(prefix + x["ns"], x, x["at"])))
        for ns, pairs in by_ns.items():
            o = d.capture.import_namespace(ns, [r for _, r in pairs], [], [], [], [])
            if len(o["written"].get("memory", [])) != len(pairs) or o["indexing"] != "indexed":
                raise RuntimeError(f"import batch not fully written/indexed: {o['indexing']}")
            ids.update({k: str(r.id) for k, r in pairs})
        with PROJECTION_LOCK:
            d.index.maintain()
    load_s = time.perf_counter() - t0
    say(f"core: {len(ids)} memories in {load_s:.0f}s; queries in every mode ...")
    held = E.evaluate(d.retrieval, "heldout", ids, prefix)
    dev = E.evaluate(d.retrieval, "dev", ids, prefix, modes=("hybrid",))
    syn = E.evaluate(d.retrieval, "synthetic", ids, prefix, queries=scale.synthetic_queries(items, 150, rng))
    win = E.evaluate(d.retrieval, "window", ids, prefix,
                     queries=scale.window_queries(items, ts["window_queries"], rng))
    misses = held["modes"]["hybrid"]["failures"]
    c.metrics = {"corpus_memories": len(ids), "heldout_queries": held["queries"],
                 **{f"{m}_{k}": v[k] for m, v in held["modes"].items() for k in ("recall@5", "ndcg@10", "scope_leaks")},
                 "dev_hybrid_recall@5": dev["modes"]["hybrid"]["recall@5"],
                 **{f"synthetic_{m}_recall@5": v["recall@5"] for m, v in syn["modes"].items()},
                 "window_queries": win["queries"], "window_after_cap": win["after_cap"],
                 **{f"window_{m}_recall@5": v["recall@5"] for m, v in win["modes"].items()},
                 "heldout_misses_hybrid": [f"{f['id']} {f['category']}" for f in misses],
                 "misses_with_all_synthetic_top5": sum(all(k.startswith("syn-") for k in f["top5"]) for f in misses),
                 "load_seconds": round(load_s, 1), "seconds": round(time.perf_counter() - t0, 1)}
    c.checks += scale_checks(held, win, ts)


def deterministic_cases(cats: dict[str, Category], s, t: dict) -> None:
    cr = C.claim_cases()
    tc = t["claim_receipt"]
    bad = [c for c in cr if not c.ok]
    cats["claim_receipt"].metrics = {"turns": len(cr), "failed_turns": len(bad),
                                     "with_failed_or_pending_acts": sum(1 for x in C.CLAIM_TURNS
                                                                        if any(a[1] != C.OK for a in x[2]))}
    cats["claim_receipt"].threshold = tc
    cats["claim_receipt"].checks.append(Check(
        f"{len(cr)} designed turns", PASSED if len(cr) >= tc["min_turns"] and not bad else FAILED,
        "; ".join(f"{c.id}: {c.detail}" for c in bad) or "no claim without a receipt; failed/pending reported",
        ("S27",), component="cognition"))
    ab = C.ablation_cases(s)
    ta = t["ablation"]
    targeted = [c for c in ab if c.changed is not None]
    en = SC.ratio(sum(c.ok for c in ab), len(ab))
    ch = SC.ratio(sum(bool(c.changed) for c in targeted), len(targeted))
    cats["ablation"].metrics = {"cases": len(ab), "enabled_as_specified": en, "ablation_targets": len(targeted),
                                "disabling_changes_behavior": ch}
    cats["ablation"].threshold = ta
    ok = len(ab) >= ta["min_cases"] and en >= ta["enabled_as_specified"] and ch >= ta["disabling_changes_behavior"]
    cats["ablation"].checks.append(Check(
        f"{len(ab)} cases: enabled {en:.2f}, ablation changes {ch:.2f}", PASSED if ok else FAILED,
        "; ".join(f"{c.id}: {c.detail}" for c in ab if not c.ok or c.changed is False) or "all as specified",
        ("S18",), component="selfstate"))


# ---------------- longitudinal: the real daemon process, two restarts ----------------

class Api:
    def __init__(self, root: Path):
        from humanai.settings import load
        self.root = root
        self.s, self.layout = load(root)

    def tool(self, name: str, body: dict) -> dict:
        from humanai.daemon.client import call, cli_token
        return call(self.layout, "POST", f"/v1/tools/{name}", body, token=cli_token(self.s, self.layout), timeout=120)

    def status(self) -> dict:
        from humanai.daemon.client import call
        return call(self.layout, "GET", "/v1/status")

    def notes(self, memory_id: str) -> list[dict]:
        f = self.layout.notifications_file
        return [n for n in (json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip())
                if n.get("memory_id") == memory_id] if f.exists() else []


def _wait(pred, timeout: float, poll: float = 1.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if v := pred():
            return v
        time.sleep(poll)
    return None


def _goal(desc: str, cwd: Path, roots: Path) -> dict:
    from humanai.contracts import Authorization, Goal, GoalStatus, GoalStep, Scope
    now = datetime.now(timezone.utc)
    step = GoalStep(argv=PYTEST, cwd=str(cwd), roots=[str(roots)], allowlist=[PY], expected_output="tests pass")
    g = Goal(id=uuid.uuid4(), version=1, description=desc, owner="user", namespace="gate", scope=Scope.project,
             authorization=Authorization.granted, priority=0.5, success_criteria=[f"{desc}: tests pass"],
             status=GoalStatus.active, step=step, created_at=now, updated_at=now)
    return g.model_dump(mode="json")


def longitudinal(cats: dict[str, Category], root: Path, work: Path, t: dict, say=print) -> None:
    cat = cats["longitudinal"]
    api = Api(root)
    restarts = 0

    def chk(name, ok, detail, scen, comp="daemon"):
        cat.checks.append(Check(name, PASSED if ok else FAILED, str(detail)[:600], scen, comp))
        say(f"  {'ok ' if ok else 'BAD'} {name}")
        return ok

    def restart() -> bool:
        nonlocal restarts
        n = restarts + 1
        rc, out = cli(root, "stop")
        ok = rc == 0 and "owned processes remaining: 0" in out
        rc2, out2 = cli(root, "start")
        ok = ok and rc2 == 0 and "daemon: ready" in out2
        restarts += ok
        return chk(f"restart {n} (stop -> start)", ok, out[-300:] + out2[-300:], ("S1",), component_of(out2, "daemon"))

    def goal_state(gid: str) -> str:
        return api.tool("goal_status", {"goal_id": gid})["goal"]["status"]

    def run_goal(desc: str, cwd: Path) -> str:
        g = api.tool("goal_upsert", {"goal": _goal(desc, cwd, proj.parent)})
        gid = str(g.get("goal_id") or g.get("goal", {}).get("id") or g.get("id"))
        return _wait(lambda: (st := goal_state(gid)) in ("succeeded", "failed", "blocked") and st, 180) or "timeout"

    proj = work / "projects" / "calc-gate" / "proj"
    (proj / "tests" / "unit").mkdir(parents=True, exist_ok=True)
    (proj / "pyproject.toml").write_text("[project]\nname = 'calc'\nversion = '0'\n", encoding="utf-8")
    (proj / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (proj / "tests" / "test_calc.py").write_text(TEST, encoding="utf-8")
    (proj / "tests" / "unit" / "test_more.py").write_text(TEST.replace("test_add", "test_more"), encoding="utf-8")
    now = datetime.now(timezone.utc)
    ident = []

    # session 1: a preference, a commitment due soon, a failed then repaired test run
    say("longitudinal: session 1")
    ident.append(api.status()["self"]["identity_id"])
    pref = api.tool("experience_record", {"event": {
        "content": "For JavaScript projects I prefer pnpm over npm.", "occurred_at": now.isoformat(),
        "source_actor": "user", "assertion": {"subject": "user", "predicate": "js_package_manager", "value": "pnpm"}},
        "idempotency_key": f"gate-pref-{uuid.uuid4()}"})
    p1, e1 = pref["memory_ids"][0], pref["event_id"]
    due = now + timedelta(seconds=40)
    com = api.tool("experience_record", {"event": {
        "content": "Send the weekly status summary to the team.", "occurred_at": now.isoformat(),
        "source_actor": "user", "kind_hint": "prospective", "due_at": due.isoformat()},
        "idempotency_key": f"gate-com-{uuid.uuid4()}"})
    c1 = com["memory_ids"][0]
    first = run_goal("run the calc tests (session 1)", proj / "tests")
    fixed = run_goal("run the calc tests from the project root", proj)
    chk("failed run then repaired run", (first, fixed) == ("failed", "succeeded"), f"{first} then {fixed}", ("S9",),
        "goals")
    procs = (api.status().get("learning") or {}).get("procedures", {})
    chk("repair learned as a candidate procedure", bool(procs), f"procedures {procs}", ("S9",), "learning")

    if not restart():
        return
    # session 2: recall without re-seeding, correction, learned procedure applied, commitment delivered
    say("longitudinal: session 2")
    ident.append(api.status()["self"]["identity_id"])
    q = "Which package manager should I use for the new JavaScript repo?"
    items = api.tool("context_get", {"query": q})["items"]
    hit = [i for i in items if i["memory_id"] == p1]
    rec = api.tool("memory_get", {"ids": [p1]})["records"]
    src = rec[0]["provenance"]["source_event_ids"] if rec else []
    chk("recall after restart with its original source", bool(hit) and "pnpm" in hit[0]["content"] and e1 in src,
        f"items {[i['content'][:40] for i in items[:5]]}; source events {src}", ("S1",), "retrieval")
    corr = api.tool("memory_correct", {"memory_id": p1, "correction": "Actually, for JavaScript projects I prefer "
                                       "Bun's package manager now, not pnpm.", "expected_version": rec[0]["record_version"]
                                       if rec else 1})
    p2 = corr.get("memory_id")
    items = api.tool("context_get", {"query": q})["items"]
    ids = [i["memory_id"] for i in items]
    hist = api.tool("memory_search", {"query": "Which package manager did I prefer before the correction?"})
    old = [h["record"] for h in hist.get("hits", []) if h["record"]["id"] == p1]
    chk("correction is current; history explains the earlier value",
        p2 in ids and p1 not in ids and bool(old) and old[0]["lifecycle"] == "superseded"
        and old[0]["revision"]["superseded_by"] == p2, f"current {ids[:5]}; history {old[:1]}", ("S2",), "capture")
    used = run_goal("run the calc unit tests (session 2)", proj / "tests" / "unit")
    chk("later equivalent task uses the learned procedure", used == "succeeded", used, ("S9",), "learning")
    got = _wait(lambda: api.notes(c1), 120)
    chk("due commitment delivered once", got is not None and len(got) == 1, got, ("S6",), "goals")

    if not restart():
        return
    # session 3: continuity after the second restart
    say("longitudinal: session 3")
    ident.append(api.status()["self"]["identity_id"])
    items = api.tool("context_get", {"query": q})["items"]
    ids = [i["memory_id"] for i in items]
    chk("corrected preference survives the second restart", p2 in ids and p1 not in ids, ids[:5], ("S1", "S2"),
        "retrieval")
    time.sleep(3 * api.s.goals.check_seconds + 1)
    got = api.notes(c1)
    chk("commitment not repeated after restart", len(got) == 1, got, ("S6",), "goals")
    chk("same application identity across sessions", len(set(ident)) == 1 and len(ident) == 3, ident, ("S1",),
        "selfstate")
    tl = t["longitudinal"]
    cat.threshold = tl
    cat.metrics = {"restarts": restarts, "checkpoints": len(cat.checks),
                   "checkpoints_passed": sum(c.status == PASSED for c in cat.checks),
                   "provider_change": "not in this run: needs an authenticated second provider "
                                      "(tests/providers/codex live test_provider_switch_keeps_identity_and_cited_context)"}
    chk(f"at least {tl['min_restarts']} restarts", restarts >= tl["min_restarts"], restarts, ("S1",))


def doctor_live(cats: dict[str, Category], root: Path) -> None:
    rc, out = cli(root, "doctor", "--live", timeout=900)
    summary = next((x for x in reversed(out.splitlines()) if re.search(r"\d+ pass, \d+ fail", x)), out[-200:])
    fails = [x for x in out.splitlines() if x.startswith("✗")]
    cats["invariants"].checks.append(Check("doctor --live", PASSED if rc == 0 and not fails else FAILED,
                                           summary + ("; " + "; ".join(fails) if fails else ""), ("S28",),
                                           component_of(" ".join(fails), "doctor")))


# ---------------- entry ----------------

def run(source_root: Path | None, *, scope: str = "all", live: bool = False, out: Path | None = None,
        work: Path | None = None, say=print) -> tuple[int, dict]:
    from humanai.retrieval.evaluation import thresholds
    from humanai.settings import load
    started = datetime.now(timezone.utc)
    t = thresholds()
    in_scope = set(SCOPES[scope]) | ({"model_assisted"} if live else set())
    cats = {k: Category(k, required=k != "model_assisted" or live) for k in SC.CATEGORIES}
    for k in set(SC.CATEGORIES) - in_scope:
        cats[k].reason = "live-provider checks not requested (run with --live and an authenticated provider)" \
            if k == "model_assisted" else f"not in scope `{scope}`"
    own_work = work is None
    work = Path(work or tempfile.mkdtemp(prefix="humanai-gate-"))
    work.mkdir(parents=True, exist_ok=True)
    root, overrides = prepare(source_root, work, live, say)
    s, layout = load(root)
    suite_summary, live_names = {}, []
    if live:
        live_names = list(s.providers.enabled)
    try:
        if scope in ("all", "core"):
            deterministic_cases(cats, s, t)
            say(f"core: isolated install at {root}")
            rc, o1 = cli(root, "install")
            rc2, o2 = (cli(root, "start", "--neo4j-only") if rc == 0 else (rc, ""))
            started_ok = rc == 0 and rc2 == 0
            cats["invariants"].checks.append(Check(
                "native install + start (default features, ordinary path)", PASSED if started_ok else FAILED,
                (o1 + o2)[-600:], ("S19", "S26"), component_of(o1 + o2)))
            if started_ok:
                core_metrics(cats, root, t, say)
                rc, o3 = cli(root, "start")
                daemon_ok = rc == 0 and "daemon: ready" in o3
                cats["invariants"].checks.append(Check("daemon start (full stack)", PASSED if daemon_ok else FAILED,
                                                       o3[-600:], ("S26",), component_of(o3, "daemon")))
                if daemon_ok:
                    try:
                        longitudinal(cats, root, work, t, say)
                    except Exception as e:  # an unexpected answer is a failed checkpoint, never a crash or a pass
                        msg = f"{type(e).__name__}: {e}"
                        cats["longitudinal"].checks.append(Check("longitudinal run completes", FAILED, msg[:500],
                                                                 ("S1",), component_of(msg, "daemon")))
                    doctor_live(cats, root)
            for k in ("retrieval", "retrieval_scale", "false_memory", "belief_revision", "longitudinal", "latency"):
                if not cats[k].checks:
                    cats[k].reason = "stack did not start; see invariants"
    finally:
        rc, o = cli(root, "off", timeout=300)
        m = re.search(r"owned processes remaining: (\d+)", o)
        cats["invariants"].checks.append(Check("off leaves no owned process", PASSED if rc == 0 and m and
                                               m.group(1) == "0" else FAILED, o[-300:], ("S29",), "lifecycle"))
    if scope in ("all", "suites"):
        got, suite_summary = suites.run(work, live, say)
        for cat, c in got:
            cats[cat].checks.append(c)
        if not live:
            cats["model_assisted"].reason = cats["model_assisted"].reason or "live checks not requested"
    for k in ("executive", "procedure"):
        cats[k].threshold = t[k]
    if live:
        ma = cats["model_assisted"]
        ran = [c for c in ma.checks if c.status != NOT_RUN]
        rate = SC.ratio(sum(c.status == PASSED for c in ran), len(ran))
        ma.metrics = {"providers": live_names, "ran": len(ran), "passed": sum(c.status == PASSED for c in ran),
                      "pass_rate": rate}
        ma.threshold = t["model_assisted"]
    for c in cats.values():
        SC.settle(c)
        if c.id == "model_assisted" and live and c.checks:  # stochastic: a pass rate, not zero tolerance
            c.status = PASSED if c.metrics["pass_rate"] >= t["model_assisted"]["pass_rate"] else FAILED
        if c.status == NOT_RUN and not c.reason:
            c.reason = "no result"
    for c in cats.values():
        c.metrics.setdefault("checks", len(c.checks))
        c.metrics.setdefault("passed", sum(x.status == PASSED for x in c.checks))
    homes = {f"S{i}": [] for i in range(1, 31)}
    for name, scen in suites.SCENARIO_TESTS.items():
        for sid in scen:
            homes[sid].append(name)
    card = SC.build(cats, scope=scope, in_scope=in_scope, homes=homes, s=s, layout=layout, overrides=overrides,
                    thresholds=t, mode={"fixtures": "fixed-seed synthetic (humanai.eval.fixtures, seed "
                                                    f"{_seed()})", "embeddings": f"real local {s.embedding.active}",
                                        "stores": "app-owned native Neo4j + embedded LanceDB",
                                        "model_calls": "live providers" if live else "none (provider-independent)",
                                        "suites": suite_summary, "work_dir": str(work)},
                    started=started, live=live_names)
    text = SC.dumps(card)
    dest = Path(out) if out else work / "scorecard.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    keep = load(source_root)[1].data / "eval"  # the source installation's last result (doctor's "gate" check)
    keep.mkdir(parents=True, exist_ok=True)
    (keep / "last_scorecard.json").write_text(text, encoding="utf-8")
    say(SC.table(card))
    say(f"scorecard: {dest}")
    if own_work and card["gate"]["passed"]:
        shutil.rmtree(root, ignore_errors=True)  # the isolated install (its processes are already off)
    return (0 if card["gate"]["passed"] else 1), card


def _seed() -> int:
    from humanai.eval.fixtures import retrieval as fx
    return fx.SEED
