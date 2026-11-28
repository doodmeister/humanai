"""`doctor` and `doctor --live` (SPEC 3.1, 3.2).

Each check returns pass/fail/warn. Later packets register their own checks with `@check(...)`.
`--live` checks run against the running installation in a dedicated namespace; anything they create
is removed through `ctx.cleanup(...)` and verified gone through `ctx.residue(...)`.
Components that do not exist yet report `warn`, never `pass`.
"""
from __future__ import annotations

import hashlib
import importlib
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import humanai
from humanai.lifecycle import neo4j, registry, secrets
from humanai.lifecycle.state import Mode, read_state
from humanai.settings import SETTINGS_VERSION, Layout, Settings

PASS, FAIL, WARN = "pass", "fail", "warn"
MARK = {PASS: "✓", FAIL: "✗", WARN: "!"}


@dataclass
class Ctx:
    s: Settings
    layout: Layout
    live: bool
    namespace: str = field(default_factory=lambda: f"doctor-live-{uuid.uuid4().hex[:12]}")
    cleanups: list[Callable[[], None]] = field(default_factory=list)
    residues: list[Callable[[], list[str]]] = field(default_factory=list)

    def cleanup(self, fn: Callable[[], None]) -> None:
        self.cleanups.append(fn)

    def residue(self, fn: Callable[[], list[str]]) -> None:
        """fn returns descriptions of anything left behind in ctx.namespace (tombstones excluded)."""
        self.residues.append(fn)


Result = tuple[str, str]  # (status, detail)
CHECKS: list[tuple[str, Callable[[Ctx], Result], bool]] = []


def check(name: str, live: bool = False):
    def deco(fn: Callable[[Ctx], Result]):
        CHECKS.append((name, fn, live))
        return fn
    return deco


def source_hash() -> str:
    """Hash of the package source on disk; the daemon (WP-07) reports the hash it was started with."""
    root = Path(humanai.__file__).parent
    h = hashlib.sha256()
    for f in sorted(root.rglob("*.py")):
        h.update(f.relative_to(root).as_posix().encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


# ---------------- static checks ----------------

@check("python")
def _python(ctx: Ctx) -> Result:
    v = sys.version_info
    ok = (v.major, v.minor) == (3, 13)
    return (PASS if ok else FAIL), f"CPython {sys.version.split()[0]} at {sys.executable}" + ("" if ok else " (need 3.13)")


@check("python packages")
def _packages(ctx: Ctx) -> Result:
    mods = ["pydantic", "psutil", "neo4j"] + (["win32job", "win32security"] if sys.platform == "win32" else [])
    missing = []
    for m in mods:
        try:
            importlib.import_module(m)
        except ImportError:
            missing.append(m)
    return (FAIL, f"missing: {missing}; run `uv sync`") if missing else (PASS, ", ".join(mods))


@check("settings")
def _settings(ctx: Ctx) -> Result:
    f = ctx.layout.settings_file
    return PASS, f"version {SETTINGS_VERSION}; overrides: {f if f.exists() else 'none'}"


@check("storage paths")
def _storage(ctx: Ctx) -> Result:
    ctx.layout.ensure()
    probe = ctx.layout.run / "doctor probe ü 漢.tmp"  # exercise space + non-ASCII on the Python side
    try:
        probe.write_text("ok", encoding="utf-8")
        ok = probe.read_text(encoding="utf-8") == "ok"
    finally:
        probe.unlink(missing_ok=True)
    kind = "ASCII" if str(ctx.layout.root).isascii() else "non-ASCII"
    return (PASS if ok else FAIL), f"root {ctx.layout.root} ({kind}) writable, Unicode filename round-trip OK"


@check("java")
def _java(ctx: Ctx) -> Result:
    java = neo4j.find_java(ctx.s)
    if not java:
        return FAIL, "no Java found; install Java 21/25 or set java.home"
    major, raw = neo4j.java_major(java, ctx.s.java.probe_timeout_seconds)
    ok = major in ctx.s.java.supported_majors
    return (PASS if ok else FAIL), f"{raw} at {java}" + ("" if ok else f" (need {ctx.s.java.supported_majors})")


@check("neo4j install")
def _neo4j_install(ctx: Ctx) -> Result:
    if ctx.s.neo4j.mode == "external":
        return WARN, f"external user-managed Neo4j at {ctx.s.neo4j.external_uri}; not owned, never stopped"
    p = neo4j.resolve_paths(ctx.s, ctx.layout)
    v = neo4j.installed_version(p.home)
    if v != ctx.s.neo4j.version:
        return FAIL, f"Neo4j {ctx.s.neo4j.version} not installed at {p.home} (found {v}); run scripts\\bootstrap.ps1"
    if v != ctx.s.neo4j.verified_launch_release:
        return FAIL, (f"direct-JVM launch verified for {ctx.s.neo4j.verified_launch_release}, installed {v}: "
                      "re-verify the launch command and update decisions.md before use")
    return PASS, f"Community {v} at {p.home}; {p.note}"


@check("neo4j config hardened")
def _neo4j_conf(ctx: Ctx) -> Result:
    if ctx.s.neo4j.mode == "external":
        return WARN, "external instance: hardening is the operator's responsibility"
    p = neo4j.resolve_paths(ctx.s, ctx.layout)
    conf = p.conf / "neo4j.conf"
    if not conf.exists():
        return FAIL, f"{conf} missing; run scripts\\bootstrap.ps1"
    lines = set(conf.read_text(encoding="utf-8").splitlines())
    missing = [f"{k}={v}" for k, v in neo4j.hardening(ctx.s, p).items() if f"{k}={v}" not in lines]
    return (FAIL, f"not applied: {missing}") if missing else (PASS, "loopback-only, HTTP/HTTPS/routing off, no usage report/fleet/discovery, query log off")


@check("secrets file permissions")
def _secrets(ctx: Ctx) -> Result:
    f = ctx.layout.secrets_file
    if not f.exists():
        return (WARN if ctx.s.neo4j.mode == "external" else FAIL), f"{f} missing; run scripts\\bootstrap.ps1"
    ok, detail = secrets.user_only(f)
    return (PASS if ok else FAIL), f"{f}: {detail}"


@check("state and ownership")
def _state(ctx: Ctx) -> Result:
    st = read_state(ctx.layout)
    live = registry.prune(ctx.layout)
    if st["mode"] == Mode.OFF.value and live:
        return FAIL, f"state is off but owned processes are alive: {[f'{e.role}:{e.pid}' for e in live]}; run `humanai off`"
    return PASS, f"state {st['mode']}; owned processes: {len(live)}"


# ---------------- live checks ----------------

@check("stack state", live=True)
def _live_state(ctx: Ctx) -> Result:
    m = read_state(ctx.layout)["mode"]
    if m == Mode.OFF.value:
        return FAIL, "state is off; run `humanai on --start`"
    if m == Mode.STOPPED.value:
        return FAIL, "state is stopped; run `humanai start`"
    return PASS, "on"


@check("neo4j authenticated", live=True)
def _live_neo4j(ctx: Ctx) -> Result:
    ok, detail = neo4j.check_auth(ctx.s, ctx.layout)
    return (PASS if ok else FAIL), detail if ok else f"{detail}; run `humanai start`"


@check("neo4j local-only network", live=True)
def _live_net(ctx: Ctx) -> Result:
    if ctx.s.neo4j.mode == "external":
        return WARN, "external instance not owned; network not inspected"
    owned = registry.alive(ctx.layout, "neo4j")
    if not owned:
        return FAIL, "no owned Neo4j process in the registry"
    listening, bad = neo4j.network_report(owned)
    if bad:
        return FAIL, "; ".join(bad)
    if f"{ctx.s.neo4j.host}:{ctx.s.neo4j.bolt_port}" not in listening:
        return FAIL, f"Bolt not listening on {ctx.s.neo4j.host}:{ctx.s.neo4j.bolt_port}; listening: {listening}"
    return PASS, f"listening only on {sorted(set(listening))}; no non-loopback connections"


@check("graph schema", live=True)
def _live_graph(ctx: Ctx) -> Result:
    from humanai.graph import LATEST, GraphStore, schema_report

    with GraphStore.open(ctx.s, ctx.layout) as g:
        v, miss_c, miss_i = schema_report(g.driver, g.database)
    if v != LATEST or miss_c or miss_i:
        return FAIL, f"schema v{v} (want {LATEST}); missing constraints {sorted(miss_c)}, indexes {sorted(miss_i)}"
    return PASS, f"schema v{v}: all constraints and indexes present"


@check("memory store/retrieve/delete", live=True)
def _live_memory(ctx: Ctx) -> Result:
    """Through the single write door (capture): remember, replay, retrieve, stale correction, delete."""
    from datetime import datetime, timezone

    from humanai.capture import CaptureService, Statement
    from humanai.contracts import AssertionKey
    from humanai.embedding import EmbeddingUnavailable, shared
    from humanai.graph import GraphStore, VersionConflict
    from humanai.vector import VectorIndex, reject_stale

    try:
        emb = shared(ctx.s, ctx.layout)
    except EmbeddingUnavailable as e:
        return FAIL, f"embeddings unavailable: {e}"
    with GraphStore.open(ctx.s, ctx.layout) as g:
        idx = VectorIndex.open_current(ctx.s, ctx.layout, emb.version, emb.dim)
        cap = CaptureService(ctx.s, g, idx, emb)
        ctx.residue(lambda: [f"{n} graph memory node(s) left" for n in [g_count(ctx)] if n])
        ctx.residue(lambda: [f"{n} vector row(s) left" for n in
                             [idx._t().count_rows(f"namespace = '{ctx.namespace}'")] if n])
        st = Statement(content="doctor probe: the preflight prefers green checkmarks", scope="session",
                       occurred_at=datetime.now(timezone.utc), source_actor="system", source_type="doctor",
                       assertion=AssertionKey(subject="doctor", predicate="prefers", value="green checkmarks"))
        a = cap.remember(ctx.namespace, st, "doctor-probe")
        if not a.committed or a.indexing != "indexed":
            return FAIL, f"remember not acknowledged as committed+indexed: {a}"
        if cap.remember(ctx.namespace, st, "doctor-probe").memory_id != a.memory_id:
            return FAIL, "replayed capture created a second record"
        q = emb.embed(["what does the preflight prefer?"], query=True)[0]
        hits = reject_stale(g, ctx.namespace, ["session"], idx.search(q, ctx.namespace, ["session"], 3).candidates)
        if a.memory_id not in [str(c.record_id) for c, _ in hits.accepted]:
            return FAIL, "stored memory not retrieved by a paraphrased query"
        try:
            cap.correct(ctx.namespace, ["session"], a.memory_id, "stale", expected_version=a.version + 5,
                        idempotency_key="doctor-stale", source_actor="system")
            return FAIL, "correction at a stale version was accepted"
        except VersionConflict:
            pass
        d = cap.delete(ctx.namespace, a.memory_id, "doctor-probe")
        gone = (g.get_memory(ctx.namespace, ["session"], a.memory_id) is None and g.is_tombstoned(a.memory_id)
                and a.memory_id not in [c.record_id for c in idx.search(q, ctx.namespace, ["session"], 3).candidates])
        if not gone or d.indexing != "purged":
            return FAIL, f"delete did not hide+purge: {d}"
        if cap.remember(ctx.namespace, st, "doctor-probe").resolution != "deleted":
            return FAIL, "replayed capture resurrected a deleted memory"
    return PASS, "remember (indexed) -> replay -> paraphrase retrieval -> stale correction refused -> delete purged"

@check("context retrieval", live=True)
def _live_retrieval(ctx: Ctx) -> Result:
    """Hybrid packet through the shared retrieval service: scope isolation, cache, eviction on delete."""
    from datetime import datetime, timezone

    from humanai.capture import CaptureService, Statement
    from humanai.embedding import EmbeddingUnavailable, shared
    from humanai.graph import GraphStore
    from humanai.retrieval import Query, RetrievalService, View
    from humanai.vector import VectorIndex

    try:
        emb = shared(ctx.s, ctx.layout)
    except EmbeddingUnavailable as e:
        return FAIL, f"embeddings unavailable: {e}"
    with GraphStore.open(ctx.s, ctx.layout) as g:
        idx = VectorIndex.open_current(ctx.s, ctx.layout, emb.version, emb.dim)
        cap = CaptureService(ctx.s, g, idx, emb)
        svc = RetrievalService(ctx.s, g, idx, emb, capture=cap)
        ctx.residue(lambda: [f"{n} graph memory node(s) left" for n in [g_count(ctx)] if n])
        try:
            now = datetime.now(timezone.utc)
            vis = cap.remember(ctx.namespace, Statement(content="doctor probe: the retrieval check uses a teal mug",
                                                        scope="project", occurred_at=now, source_actor="system",
                                                        source_type="doctor"), "doctor-retrieval-visible")
            hid = cap.remember(ctx.namespace, Statement(content="doctor probe: the session scope hides a teal mug",
                                                        scope="session", occurred_at=now, source_actor="system",
                                                        source_type="doctor"), "doctor-retrieval-hidden")
            q = Query("what colour is the retrieval check's mug?", View(ctx.namespace, ("project",)),
                      event_id="doctor-retrieval")
            pkt = svc.context(q)
            got = [str(i.memory_id) for i in pkt.items]
            if pkt.degraded:
                return FAIL, f"retrieval degraded: {pkt.degraded}"
            if vis.memory_id not in got or vis.event_id not in pkt.evidence_ids or not pkt.items[0].reason:
                return FAIL, f"probe memory not in packet with evidence and reason: {pkt}"
            if hid.memory_id in got:
                return FAIL, "session-scoped memory leaked into a project-scoped packet"
            if svc.context(q) is not pkt:
                return FAIL, "same foreground event was not served from the packet cache"
            for a in (vis, hid):
                cap.delete(ctx.namespace, a.memory_id, f"doctor-retrieval-{a.memory_id}")
            if svc.context(q).items:
                return FAIL, "deleted memory still served (cache not evicted)"
            mode = svc.search(Query("teal mug", View(ctx.namespace, ("project",)))).mode
        finally:
            svc.close()
    return PASS, f"hybrid packet ({mode} dense + full-text + graph), scope isolation, cache, delete eviction"


def g_count(ctx: Ctx) -> int:
    from humanai.graph import GraphStore
    with GraphStore.open(ctx.s, ctx.layout) as g:
        return g.driver.execute_query("MATCH (m:Memory {namespace: $n}) RETURN count(m)", {"n": ctx.namespace},
                                      database_=g.database).records[0][0]


def _not_built(what: str, packet: str) -> Callable[[Ctx], Result]:
    return lambda ctx: (WARN, f"{what}: not built yet ({packet})")


check("daemon up, source hash matches", live=True)(
    lambda ctx: (WARN, f"daemon not built yet (WP-07); source hash on disk {source_hash()}"))
@check("embedding + vector index health", live=True)
def _live_vector(ctx: Ctx) -> Result:
    from humanai.embedding import EmbeddingUnavailable, shared
    from humanai.vector import VectorIndex

    try:
        emb = shared(ctx.s, ctx.layout)
        v = emb.embed(["doctor embedding probe"], query=True)
    except EmbeddingUnavailable as e:
        return FAIL, f"embeddings unavailable: {e}"
    if v.shape != (1, emb.dim) or abs(float((v ** 2).sum()) - 1) > 1e-4:
        return FAIL, f"embedding probe returned shape {v.shape}, norm^2 {float((v ** 2).sum()):.4f}"
    h = VectorIndex.open_current(ctx.s, ctx.layout, emb.version, emb.dim).health()
    if not h.healthy:
        return FAIL, f"vector index degraded ({h.generation}): {h.detail}"
    return PASS, f"{emb.version} dim {emb.dim}; vector {h.generation}: {h.detail}"


@check("projection lag", live=True)
def _live_lag(ctx: Ctx) -> Result:
    from humanai.graph import GraphStore
    with GraphStore.open(ctx.s, ctx.layout) as g:
        lag = g.outbox_pending_count()
    if lag:
        return WARN, f"{lag} outbox events not yet projected (the daemon runs the projector, WP-07)"
    return PASS, "0 outbox events pending"

check("providers reachable by model id", live=True)(_not_built("provider adapters", "WP-13/WP-14"))
check("client token file permissions", live=True)(_not_built("client tokens", "WP-07"))
check("service loopback + MCP stdout protocol-only", live=True)(_not_built("daemon/MCP bridge", "WP-07/WP-08"))
check("no_egress blocks egress; single-door tests", live=True)(_not_built("egress door", "WP-10"))


# ---------------- runner ----------------

def run(s: Settings, layout: Layout, live: bool, say=print) -> int:
    ctx = Ctx(s, layout, live)
    counts = {PASS: 0, FAIL: 0, WARN: 0}

    def emit(name: str, status: str, detail: str) -> None:
        counts[status] += 1
        say(f"{MARK[status]} {name}: {detail}")

    stack_down = False
    for name, fn, is_live in CHECKS:
        if is_live and not live:
            continue
        if is_live and stack_down:
            say(f"- {name}: skipped (stack not on)")
            continue
        try:
            status, detail = fn(ctx)
        except Exception as e:  # a crashing check is a failure, never a silent pass
            status, detail = FAIL, f"check crashed: {type(e).__name__}: {e}"
        emit(name, status, detail)
        if name == "stack state" and status == FAIL:
            stack_down = True
    if live:
        errors = []
        for fn in reversed(ctx.cleanups):
            try:
                fn()
            except Exception as e:
                errors.append(f"cleanup failed: {e}")
        for fn in ctx.residues:
            errors += fn()
        emit(f"test namespace {ctx.namespace} cleaned", FAIL if errors else PASS,
             "; ".join(errors) or f"{len(ctx.cleanups)} cleanups, nothing left behind")
    say(f"{counts[PASS]} pass, {counts[FAIL]} fail, {counts[WARN]} warn")
    return 1 if counts[FAIL] else 0
