"""`doctor` and `doctor --live` (SPEC 3.1, 3.2).

Each check returns pass/fail/warn. Later packets register their own checks with `@check(...)`.
`--live` checks run against the running installation in a dedicated namespace; anything they create
is removed through `ctx.cleanup(...)` and verified gone through `ctx.residue(...)`.
Components that do not exist yet report `warn`, never `pass`.
"""
from __future__ import annotations

import hashlib
import importlib
import json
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
        return FAIL, f"Neo4j {ctx.s.neo4j.version} not installed at {p.home} (found {v}); run {neo4j.BOOTSTRAP}"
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
        return FAIL, f"{conf} missing; run {neo4j.BOOTSTRAP}"
    lines = set(conf.read_text(encoding="utf-8").splitlines())
    missing = [f"{k}={v}" for k, v in neo4j.hardening(ctx.s, p).items() if f"{k}={v}" not in lines]
    return (FAIL, f"not applied: {missing}") if missing else (PASS, "loopback-only, HTTP/HTTPS/routing off, no usage report/fleet/discovery, query log off")


@check("secrets file permissions")
def _secrets(ctx: Ctx) -> Result:
    f = ctx.layout.secrets_file
    if not f.exists():
        return (WARN if ctx.s.neo4j.mode == "external" else FAIL), f"{f} missing; run {neo4j.BOOTSTRAP}"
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


@check("daemon log", live=True)
def _live_log(ctx: Ctx) -> Result:
    """WP-29: a daemon launched by `start` writes to logs/daemon.log (it was always empty before)."""
    from humanai.daemon.client import ApiCallError, DaemonDown, call
    try:
        st = call(ctx.layout, "GET", "/v1/status", timeout=ctx.s.daemon.client_timeout_seconds)
    except (DaemonDown, ApiCallError) as e:
        return FAIL, f"{e}; run `humanai start`"
    if not st.get("log_to_file"):
        return PASS, "foreground `serve`: the log goes to its terminal"
    f = ctx.layout.logs / "daemon.log"
    text = f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""
    if f"ready: pid {st['pid']}," not in text:
        return FAIL, f"{f} has no entry from the running daemon (pid {st['pid']}): background errors would be lost"
    return PASS, f"{f}: {sum(' ERROR ' in x for x in text.splitlines())} error(s) logged since this start"


@check("daemon up, source hash matches", live=True)
def _live_daemon(ctx: Ctx) -> Result:
    from humanai.daemon.client import ApiCallError, DaemonDown, call
    try:
        st = call(ctx.layout, "GET", "/v1/status", timeout=ctx.s.daemon.client_timeout_seconds)
    except (DaemonDown, ApiCallError) as e:
        return FAIL, f"{e}; run `humanai start`"
    disk = source_hash()
    if st["source_hash"] != disk:
        return FAIL, (f"stale daemon pid {st['pid']} runs source {st['source_hash']}, disk has {disk}; "
                      "run `humanai stop` then `humanai start`")
    return PASS, f"pid {st['pid']} on {ctx.s.daemon.host}:{st['port']}, source {disk}, vector owner pid {st['vector_owner_pid']}"


def _api(ctx: Ctx, method: str, path: str, body: dict | None = None):
    """Call the daemon as doctor's temporary probe profile (namespace = ctx.namespace, removed at cleanup)."""
    from humanai.auth import ProfileStore
    from humanai.contracts import ClientKind, Scope
    from humanai.daemon.client import call
    if not hasattr(ctx, "probe"):
        store = ProfileStore(ctx.s, ctx.layout)
        p, _ = store.create(ClientKind.cli, ctx.namespace, list(Scope), ["operator"], label="doctor-probe")
        ctx.probe = (str(p.profile_id), store.read_token(str(p.profile_id)))
        ctx.cleanup(lambda: store.remove(ctx.probe[0]))
        ctx.residue(lambda: ["doctor probe profile left"] if store.get(ctx.probe[0]) else [])
    return call(ctx.layout, method, path, body, token=ctx.probe[1], timeout=ctx.s.daemon.client_timeout_seconds)


def _err(fn) -> dict:
    from humanai.daemon.client import ApiCallError
    try:
        return {"ok": fn()}
    except ApiCallError as e:
        return e.body


@check("memory store/retrieve/delete", live=True)
def _live_memory(ctx: Ctx) -> Result:
    """Through the daemon API (single write door = capture): remember, replay, retrieve, stale correction, delete."""
    now = "2026-01-01T00:00:00Z"
    ctx.residue(lambda: [f"{n} graph memory node(s) left" for n in [g_count(ctx)] if n])
    rec = {"event": {"content": "doctor probe: the preflight prefers green checkmarks", "occurred_at": now,
                     "source_actor": "system", "scope": "session",
                     "assertion": {"subject": "doctor", "predicate": "prefers", "value": "green checkmarks"}},
           "idempotency_key": "doctor-probe"}
    a = _api(ctx, "POST", "/v1/tools/experience_record", rec)
    if len(a["memory_ids"]) != 1 or a["indexing_status"] != "indexed":
        return FAIL, f"capture not acknowledged as committed+indexed: {a}"
    mid = a["memory_ids"][0]
    again = _api(ctx, "POST", "/v1/tools/experience_record", rec)
    if not again["replayed"] or again["memory_ids"] != [mid]:
        return FAIL, f"replayed capture was not idempotent: {again}"
    other = {**rec, "event": {**rec["event"], "content": "doctor probe: other text under the same key"}}
    reused = _err(lambda: _api(ctx, "POST", "/v1/tools/experience_record", other))
    if not ((reused.get("error") or {}).get("details") or {}).get("idempotency_key_reused"):  # WP-27
        return FAIL, f"a reused idempotency key silently dropped different text: {reused}"
    hits = _api(ctx, "POST", "/v1/tools/memory_search", {"query": "what does the preflight prefer?", "scope": "session"})
    if mid not in [h["record"]["id"] for h in hits["hits"]]:
        return FAIL, "stored memory not retrieved by a paraphrased query"
    stale = _err(lambda: _api(ctx, "POST", "/v1/tools/memory_correct",
                              {"memory_id": mid, "correction": "stale", "expected_version": 6}))
    if stale.get("error", {}).get("code") != "version_conflict" or stale["error"]["details"].get("current_version") != 1:
        return FAIL, f"correction at a stale version was not refused with version_conflict: {stale}"
    rival = _api(ctx, "POST", "/v1/tools/experience_record", {"idempotency_key": "doctor-probe-rival", "event": {  # WP-32
        **rec["event"], "content": "doctor probe: the preflight prefers blue checkmarks",
        "assertion": {**rec["event"]["assertion"], "value": "blue checkmarks"}}})
    rid = rival["memory_ids"][0]
    fixed = _api(ctx, "POST", "/v1/tools/memory_correct", {
        "memory_id": rid, "correction": "doctor probe: the preflight prefers green ticks", "expected_version": 1,
        "value": "green checkmarks"})
    both = {r["id"]: (r["lifecycle"], r["assertion"]["value"]) for r in _api(
        ctx, "POST", "/v1/tools/memory_get", {"ids": [mid, fixed["memory_id"]]})["records"]}
    for x in (rid, fixed["memory_id"]):
        _api(ctx, "POST", "/v1/memory/delete", {"memory_id": x})
    if rival["disputed_with"] != [mid] or set(both.values()) != {("active", "green checkmarks")}:
        return FAIL, f"a conflict was not reported or not settled by a correction: {rival['disputed_with']}, {both}"
    d = _api(ctx, "POST", "/v1/memory/delete", {"memory_id": mid, "idempotency_key": "doctor-probe"})
    got = _api(ctx, "POST", "/v1/tools/memory_get", {"ids": [mid]})
    hits = _api(ctx, "POST", "/v1/tools/memory_search", {"query": "what does the preflight prefer?", "scope": "session"})
    if d["indexing_status"] != "purged" or got["records"] or mid in [h["record"]["id"] for h in hits["hits"]]:
        return FAIL, f"delete did not hide+purge: {d}"
    if _api(ctx, "POST", "/v1/tools/experience_record", rec)["memory_ids"]:
        return FAIL, "replayed capture resurrected a deleted memory"
    return PASS, ("remember (indexed) -> replay -> reused key refused -> paraphrase retrieval -> "
                  "stale correction refused -> conflict reported, then settled by a correction -> delete purged")


@check("entity merge preview", live=True)
def _live_entity(ctx: Ctx) -> Result:
    """WP-24 through the daemon, no egress: two names holding competing values -> the merge dry run shows the conflict
    and the pair is suggested, and nothing is written (no alias, both memories still active). Probe memories are
    deleted; a dry run leaves no alias behind."""
    ctx.residue(lambda: [f"{n} graph memory node(s) left" for n in [g_count(ctx)] if n])
    made: list[str] = []
    ctx.cleanup(lambda: [_err(lambda i=i: _api(ctx, "POST", "/v1/memory/delete", {"memory_id": i})) for i in made])
    for subject, value in (("doctor:entity", "alpha"), ("doctor:entity probe", "beta")):
        ev = {"content": f"doctor entity probe: {subject} is {value}", "occurred_at": "2026-01-01T00:00:00Z",
              "source_actor": "system", "scope": "session",
              "assertion": {"subject": subject, "predicate": "entity_probe", "value": value}}
        made += _api(ctx, "POST", "/v1/tools/experience_record", {"event": ev, "idempotency_key": f"doctor-{subject}"})[
            "memory_ids"]
    if len(made) != 2:
        return FAIL, f"probe memories not recorded: {made}"
    pv = _api(ctx, "POST", "/v1/entity/merge", {"alias": "doctor:entity", "canonical": "doctor:entity probe",
                                                "scope": "session"})
    [c] = pv["conflicts"] or [None]
    if pv["applied"] or c is None or sorted(c["memory_ids"]) != sorted(made) or c["values"] != ["alpha", "beta"]:
        return FAIL, f"merge dry run did not show the competing values: {pv}"
    sug = _api(ctx, "GET", "/v1/entity/suggest?scope=session")["suggestions"]
    if not any({x["name"], x["possibly_same_as"]} == {"doctor:entity", "doctor:entity_probe"} for x in sug):
        return FAIL, f"the word-prefix pair was not suggested: {sug}"
    if any(a["alias"] == "doctor:entity" for a in _api(ctx, "GET", "/v1/entity/aliases?scope=session")["aliases"]):
        return FAIL, "a dry run wrote an alias"
    got = _api(ctx, "POST", "/v1/tools/memory_get", {"ids": made})["records"]
    if sorted(r["lifecycle"] for r in got) != ["active", "active"]:
        return FAIL, f"a dry run changed the memories: {[r['lifecycle'] for r in got]}"
    return PASS, "merge dry run shows the conflict, the pair is suggested, nothing written"


@check("import/export", live=True)
def _live_importexport(ctx: Ctx) -> Result:
    """WP-18 through the daemon: remember, correct, delete in the probe namespace -> versioned export keeps the
    superseded chain and a content-free tombstone -> a dry-run re-import and a real one both write nothing."""
    from humanai.importexport import FORMAT, FORMAT_VERSION
    ctx.residue(lambda: [f"{n} graph memory node(s) left" for n in [g_count(ctx)] if n])
    made: list[str] = []
    ctx.cleanup(lambda: [_err(lambda i=i: _api(ctx, "POST", "/v1/memory/delete", {"memory_id": i})) for i in made])

    def remember(text: str, key: str) -> str:
        ev = {"content": text, "occurred_at": "2026-01-01T00:00:00Z", "source_actor": "system", "scope": "session",
              "assertion": {"subject": "doctor", "predicate": "export_probe", "value": key}}
        made.append(_api(ctx, "POST", "/v1/tools/experience_record", {"event": ev, "idempotency_key": key})
                    ["memory_ids"][0])
        return made[-1]
    first = remember("doctor export probe: first value", "doctor-export-a")
    new = _api(ctx, "POST", "/v1/tools/memory_correct", {"memory_id": first, "expected_version": 1,
                                                         "correction": "doctor export probe: corrected value"})["memory_id"]
    made.append(new)
    secret = "doctor export probe: deleted text zq7"
    gone = remember(secret, "doctor-export-gone")
    _api(ctx, "POST", "/v1/memory/delete", {"memory_id": gone})
    made.remove(gone)
    doc = _api(ctx, "GET", "/v1/export")
    by = {m["id"]: m for m in doc["memories"]}
    if (doc["format"], doc["format_version"]) != (FORMAT, FORMAT_VERSION):
        return FAIL, f"export format {doc['format']} v{doc['format_version']}"
    if by.get(first, {}).get("revision", {}).get("superseded_by") != new or by.get(new, {}).get("revision", {}).get(
            "supersedes") != [first]:
        return FAIL, "export lost the revision chain (supersedes / superseded_by)"
    origin = by[new]["provenance"]["source_type"]
    if origin != "correction:cli":  # WP-30: doctor calls with the operator's CLI profile
        return FAIL, f"a correction does not name the client that made it: source type {origin!r}"
    if gone in by or gone not in {t["id"] for t in doc["tombstones"]} or "zq7" in json.dumps(doc):
        return FAIL, "deleted record missing from tombstones, or its content was exported"
    dry = _api(ctx, "POST", "/v1/import", {"document": doc, "dry_run": True})
    real = _api(ctx, "POST", "/v1/import", {"document": doc, "dry_run": False})
    if set(dry["counts"].get("memory", {})) != {"unchanged"} or any(real["written"].values()):
        return FAIL, f"re-import was not a no-op: dry run {dry['counts']}, written {real['written']}"
    return PASS, (f"export {FORMAT} v{FORMAT_VERSION}: {len(doc['memories'])} memories (superseded chain and correcting client kept), "
                  f"{len(doc['tombstones'])} content-free tombstone(s), {len(doc['events'])} events; dry-run and real "
                  "re-import: all unchanged, nothing written")


@check("context retrieval", live=True)
def _live_retrieval(ctx: Ctx) -> Result:
    """Hybrid packet through the daemon: scope narrowing, evidence and reasons, eviction on delete."""
    now = "2026-01-01T00:00:00Z"
    ctx.residue(lambda: [f"{n} graph memory node(s) left" for n in [g_count(ctx)] if n])
    ids, asked = [], "What does the diagnostic pour its coffee into?"  # shares no word with the probe (WP-36)
    try:
        for scope, text in (("project", "doctor probe: the retrieval check uses a teal mug"),
                            ("session", "doctor probe: the session scope hides a teal mug")):
            a = _api(ctx, "POST", "/v1/tools/experience_record",
                     {"event": {"content": text, "occurred_at": now, "source_actor": "system", "scope": scope,
                                "questions": [asked] if scope == "project" else []},
                      "idempotency_key": f"doctor-retrieval-{scope}"})
            ids.append((a["memory_ids"][0], a["event_id"]))
        (vis, vis_ev), (hid, _) = ids
        q = {"query": "what colour is the retrieval check's mug?", "scope": "project"}
        pkt = _api(ctx, "POST", "/v1/tools/context_get", q)
        got = [i["memory_id"] for i in pkt["items"]]
        if pkt["degraded"]:
            return FAIL, f"retrieval degraded: {pkt['degraded']}"
        if vis not in got or vis_ev not in pkt["evidence_ids"] or not pkt["items"][0]["reason"]:
            return FAIL, f"probe memory not in packet with evidence and reason: {pkt}"
        if hid in got:
            return FAIL, "session-scoped memory leaked into a project-scoped packet"
        hits = _api(ctx, "POST", "/v1/tools/memory_search", {"query": asked, "scope": "project"})["hits"]
        if not hits or hits[0]["record"]["id"] != vis or "question #1" not in hits[0]["reason"]:
            return FAIL, f"probe memory not found by its saved question: {hits[:1]}"
    finally:
        for mid, _ in ids:
            _api(ctx, "POST", "/v1/memory/delete", {"memory_id": mid})
    if _api(ctx, "POST", "/v1/tools/context_get", q)["items"]:
        return FAIL, "deleted memory still served"
    mode = _api(ctx, "POST", "/v1/tools/memory_search", {"query": "teal mug", "scope": "project"})["mode"]
    return PASS, f"hybrid packet ({mode} dense + full-text + graph) via daemon, scope narrowing, saved question, delete eviction"


@check("working self", live=True)
def _live_self(ctx: Ctx) -> Result:
    """WP-09: the daemon owns one persisted identity; the context packet carries its working-self projection."""
    import json as _json
    st = _api(ctx, "GET", "/v1/status").get("self")
    if not st:
        return FAIL, "daemon reports no working self"
    disk = _json.loads(ctx.layout.selfstate_file.read_text(encoding="utf-8"))
    if disk["identity"]["id"] != st["identity_id"] or not disk.get("updated_at"):
        return FAIL, f"persisted identity {disk['identity']['id']} != daemon {st['identity_id']} or no timestamp"
    cont = _api(ctx, "POST", "/v1/tools/context_get", {"query": "doctor probe: who is answering?"})["continuity"]
    if st["identity_id"] not in cont or st["display_name"] not in cont:
        return FAIL, f"context packet continuity lacks the identity: {cont!r}"
    return PASS, f"{st['display_name']} {st['identity_id']} v{st['identity_version']}, persisted, projected into context"


def g_count(ctx: Ctx) -> int:
    from humanai.graph import GraphStore
    with GraphStore.open(ctx.s, ctx.layout) as g:
        return g.driver.execute_query("MATCH (m:Memory {namespace: $n}) RETURN count(m)", {"n": ctx.namespace},
                                      database_=g.database).records[0][0]


@check("embedding + vector index health", live=True)
def _live_vector(ctx: Ctx) -> Result:
    h = _api(ctx, "GET", "/v1/health/vector")
    if not h["embedding_ok"]:
        return FAIL, f"embedding probe failed: {h['embedding_detail']}"
    if not h["healthy"]:
        return FAIL, f"vector index degraded ({h['generation']}): {h['detail']}"
    if (h.get("fragments") or 0) > ctx.s.vector.fragments_warn:  # incident #39: compaction not keeping up
        return WARN, (f"vector {h['detail']}: more than {ctx.s.vector.fragments_warn} fragments slow every search; "
                      "maintenance runs every [daemon] maintain_interval_seconds (or restart the daemon)")
    return PASS, f"{h['embedding_version']} dim {h['dim']}; vector {h['generation']}: {h['detail']} (daemon-owned)"


@check("projection lag", live=True)
def _live_lag(ctx: Ctx) -> Result:
    from humanai.graph import GraphStore
    import time
    deadline = time.monotonic() + 2 * ctx.s.daemon.tick_seconds  # the checks above just wrote outbox events
    with GraphStore.open(ctx.s, ctx.layout) as g:
        while (lag := g.outbox_pending_count()) and time.monotonic() < deadline:
            time.sleep(1)
    if lag:
        return WARN, f"{lag} outbox events still pending after {2 * ctx.s.daemon.tick_seconds:g}s (see `humanai status`)"
    return PASS, "0 outbox events pending"


@check("deleted text cleared from disk", live=True)
def _live_purge(ctx: Ctx) -> Result:  # WP-33
    from datetime import datetime, timezone
    st = _api(ctx, "GET", "/v1/status")["purge"]
    if st["error"]:
        return FAIL, f"clearing deleted text failed: {st['error']} (tried again every {ctx.s.purge.check_seconds:g}s)"
    if st["pending_since"]:
        wait = (datetime.now(timezone.utc) - datetime.fromisoformat(st["pending_since"])).total_seconds()
        if wait > ctx.s.purge.late_after_seconds:
            return FAIL, f"deleted text has waited {wait:.0f}s to be cleared from the data files; see daemon.log"
        return PASS, f"deleted {wait:.0f}s ago, cleared at the next check (every {ctx.s.purge.check_seconds:g}s)"
    if not st["complete"]:
        return WARN, (f"the last purge ({st['last']}) met more free space in Neo4j's text store than [purge] "
                      f"filler_max_mb = {ctx.s.purge.filler_max_mb}; some deleted text may be left in it")
    return PASS, f"nothing waiting; last cleared {st['last'] or 'never (nothing was ever deleted)'}"


@check("client token file permissions", live=True)
def _live_tokens(ctx: Ctx) -> Result:
    from humanai.auth import ProfileStore
    store = ProfileStore(ctx.s, ctx.layout)
    files = [ctx.layout.profiles_file] + [store.token_file(p.profile_id) for p, _ in store.list()
                                          if p.revoked_at is None and store.token_file(p.profile_id).exists()]
    if not ctx.layout.profiles_file.exists():
        return FAIL, f"{ctx.layout.profiles_file} missing; run `humanai install`"
    bad = [f"{f.name}: {detail}" for f in files for ok, detail in [secrets.user_only(f)] if not ok]
    return (FAIL, "; ".join(bad)) if bad else (PASS, f"{len(files)} file(s) (profiles + active tokens) readable only by the current user")


@check("service loopback-only", live=True)
def _live_loopback(ctx: Ctx) -> Result:
    import psutil

    from humanai.daemon import LOOPBACK
    from humanai.daemon.client import DaemonDown, call, endpoint
    try:
        meta = endpoint(ctx.layout)
    except DaemonDown as e:
        return FAIL, str(e)
    loop = set(LOOPBACK) | {"::ffff:127.0.0.1"}
    conns = psutil.Process(meta["pid"]).net_connections(kind="inet")
    listen = sorted({f"{c.laddr.ip}:{c.laddr.port}" for c in conns if c.status == psutil.CONN_LISTEN})
    bad = [f"listening on {c.laddr.ip}:{c.laddr.port}" for c in conns if c.status == psutil.CONN_LISTEN and c.laddr.ip not in loop]
    bad += [f"connection to {c.raddr.ip}:{c.raddr.port}" for c in conns if c.raddr and c.raddr.ip not in loop]
    if bad:
        return FAIL, "; ".join(bad)
    unauth = _err(lambda: call(ctx.layout, "GET", "/v1/status", token="not-a-token", timeout=5))
    if unauth.get("error", {}).get("code") != "unauthenticated":
        return FAIL, f"daemon answered an unauthenticated request: {unauth}"
    return PASS, f"daemon listening only on {listen}, no non-loopback connections, bad token -> unauthenticated"


@check("MCP stdout protocol-only", live=True)
def _live_mcp(ctx: Ctx) -> Result:
    """Real bridge process as the probe profile: initialize, tools/list, one tool call through the daemon;
    every stdout line must be JSON-RPC (logs go to stderr)."""
    from humanai.mcp.register import bridge_argv, handshake
    _api(ctx, "GET", "/v1/status")  # creates the probe profile
    h = handshake(ctx.s, bridge_argv(ctx.layout, ctx.probe[0]),
                  [("memory_search", {"query": "doctor probe mcp bridge"})])
    if not h["ok"]:
        return FAIL, f"bridge exit {h['rc']}: {'; '.join(h['problems'])}; stderr: {h['stderr'][-300:]}"
    res = h["responses"][2].get("result", {})
    if res.get("isError"):
        return FAIL, f"memory_search through the bridge failed: {res.get('structuredContent')}"
    n = len(h["responses"][1]["result"]["tools"])
    return PASS, (f"bridge handshake (protocol {h['protocol']}), {n} tools, memory_search via daemon, "
                  f"{len(h['responses'])} stdout lines all JSON-RPC")


@check("providers reachable by model id", live=True)
def _live_providers(ctx: Ctx) -> Result:
    """WP-13/14: per provider, the runtime (path, version, auth from its own diagnostics), the SDK version, whether
    the daemon attached it, and one real reasoning call through the egress door with a fixed probe text (no memory
    content), which proves the model id answers. One provider missing is reported, not a failure (SPEC 1); a
    provider that is available but does not answer fails."""
    from humanai.cognition.egress import Budget, EgressRefused, ProviderFailed, send
    from humanai.ledger import Ledger
    from humanai.providers.base import Store
    from humanai.providers.claude import SDK_VERSION as CLAUDE_SDK
    from humanai.providers.claude import ClaudeAdapter
    from humanai.providers.codex import SDK_VERSION as CODEX_SDK
    from humanai.providers.codex import CodexAdapter
    st = (_api(ctx, "GET", "/v1/status").get("providers") or {})
    parts, failed, reached = [], False, 0
    for name, adapter, sdk in (("claude", ClaudeAdapter, CLAUDE_SDK), ("codex", CodexAdapter, CODEX_SDK)):
        attached = "attached to the daemon" if name in (st.get("enabled") or []) and             (st.get("diagnosis", {}).get(name) or {}).get("available") else             f"not enabled for service-owned runs ([providers] enabled = [\"{name}\"])"
        with _closing(Store(":memory:")) as store, _closing(Ledger(":memory:")) as led:
            ad = adapter(ctx.s, ctx.layout, store)
            dg = ad.diagnose()
            if not dg.available:
                parts.append(f"{name} unavailable: {dg.detail}; {dg.action}")
                continue
            head = f"{name} {dg.version} at {dg.exe} (auth {dg.auth.get('authMethod')}, SDK {sdk})"
            try:
                reply = send(ad.reasoner(), "Reply with the single word OK.", s=ctx.s,
                             budget=Budget(ctx.s, led, None, "foreground"), purpose="doctor:reachability",
                             max_tokens=16)
            except EgressRefused as e:
                parts.append(f"{head}; reachability not checked: {e}")
                continue
            except ProviderFailed as e:
                failed = True
                parts.append(f"{head}: model {ad.reasoner().model!r} did not answer: {e}")
                continue
            r = reply.run
            reached += 1
            parts.append(f"{head}; model {r.meta.get('model')} answered {reply.text.strip()[:20]!r} (session "
                         f"{str(r.session_id)[:8]}, {r.usage.input_tokens}+{r.usage.output_tokens} tokens, probe text "
                         f"only, via the egress door); {attached}")
    msg = " | ".join(parts) + (f"; reasoner: {st.get('reasoner')}" if st.get("reasoner") else "") +         ("" if reached else "; local memory unaffected")
    return (FAIL if failed else PASS if reached else WARN), msg


@check("cognitive controller", live=True)
def _live_cognition(ctx: Ctx) -> Result:
    """WP-10 through the daemon: a foreground cycle (ledger task, retrieval act with receipt, model act `waiting`
    without a reasoner), status/cancel, and outcome_record (receipt first, then idempotent publication)."""
    from humanai.ledger import Ledger

    def purge():
        with _closing(Ledger(ctx.layout.ledger)) as led:
            led.purge_namespace(ctx.namespace)

    def left() -> list[str]:
        with _closing(Ledger(ctx.layout.ledger)) as led:
            return [f"{n} ledger task(s) left" for n in [led.namespace_rows(ctx.namespace)] if n]
    ctx.cleanup(purge)
    ctx.residue(left)
    ctx.residue(lambda: [f"{n} graph memory node(s) left" for n in [g_count(ctx)] if n])
    r = _api(ctx, "POST", "/v1/tools/cognition_request",
             {"objective": "doctor probe: what does the preflight check?", "scope": "session"})
    st = _api(ctx, "POST", "/v1/tools/cognition_status", {"task_id": r["task_id"]})
    if st["state"] not in ("waiting", "succeeded") or not st["act_result_ids"]:
        return FAIL, f"foreground cycle did not run to a stable state: {st}"
    no_reasoner = st["state"] == "waiting" and "no reasoner" in (st["summary"] or "")
    c = _api(ctx, "POST", "/v1/tools/cognition_cancel", {"task_id": r["task_id"]})
    want = "cancelled" if st["state"] == "waiting" else st["state"]  # a finished task keeps its state
    if c["state"] != want:
        return FAIL, f"cancel of a {st['state']} task gave {c['state']}, expected {want}"
    body = {"run_id": "doctor-probe-run", "result": {"outcome": "success", "summary": "doctor probe outcome",
                                                     "exit_status": 0}, "idempotency_key": "doctor-probe"}
    o1 = _api(ctx, "POST", "/v1/tools/outcome_record", body)
    o2 = _api(ctx, "POST", "/v1/tools/outcome_record", body)
    try:
        if o1["publication"] != "published" or not o1["episode_id"] or not o2["replayed"] or \
                o2["episode_id"] != o1["episode_id"]:
            return FAIL, f"outcome not published once and replayed idempotently: {o1} / {o2}"
    finally:
        if o1.get("episode_id"):
            _api(ctx, "POST", "/v1/memory/delete", {"memory_id": o1["episode_id"]})
    return PASS, (f"cycle -> {st['state']} with {len(st['act_result_ids'])} act(s)"
                  f"{' (no reasoner: model acts wait)' if no_reasoner else ''}; cancel -> {c['state']}; "
                  "outcome receipt -> published once, replay idempotent")


@check("goals and commitments", live=True)
def _live_goals(ctx: Ctx) -> Result:
    """WP-11 through the daemon, writing no goal: a bad child reference is a diagnosed error (nothing written),
    an unknown goal is not found, the executive pass runs without error, and a commitment due within the hold
    horizon holds idle shutdown until it is closed (it never comes due, so no notification is produced)."""
    import re
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    ghost, gid = str(uuid.uuid4()), str(uuid.uuid4())
    goal = {"id": gid, "version": 1, "description": "doctor probe goal", "owner": "doctor", "namespace": "x",
            "scope": "session", "authorization": "not_required", "priority": 0.1, "child_ids": [ghost],
            "success_criteria": ["never written"], "status": "active", "created_at": now.isoformat(),
            "updated_at": now.isoformat()}
    bad = _err(lambda: _api(ctx, "POST", "/v1/tools/goal_upsert", {"goal": goal})).get("error") or {}
    if bad.get("code") != "invalid_argument" or (bad.get("details") or {}).get("missing_child_ids") != [ghost]:
        return FAIL, f"bad child reference not diagnosed: {bad}"
    if (_err(lambda: _api(ctx, "POST", "/v1/tools/goal_status", {"goal_id": gid})).get("error") or {}).get(
            "code") != "not_found":
        return FAIL, "the rejected goal exists (something was written)"
    st = _api(ctx, "GET", "/v1/status")
    last = (st.get("goals") or {}).get("last_pass") or {}
    if "error" in last or not last.get("at"):
        return FAIL, f"executive pass not running cleanly: {last}"

    def held() -> int:
        h = [x for x in _api(ctx, "GET", "/v1/status")["holds"] if x.startswith("commitments:")]
        return int(re.search(r"(\d+) commitment", h[0]).group(1)) if h else 0
    before = held()
    rec = _api(ctx, "POST", "/v1/tools/experience_record", {"event": {
        "content": "doctor probe commitment", "occurred_at": now.isoformat(), "source_actor": "user",
        "kind_hint": "prospective", "scope": "session", "due_at": (now + timedelta(minutes=5)).isoformat()},
        "idempotency_key": f"doctor-commitment-{gid}"})
    mid = (rec.get("memory_ids") or [None])[0]
    made = [mid] if mid else []
    try:
        if mid is None:
            return FAIL, f"commitment not committed: {rec}"
        during = held()
        made.append(_api(ctx, "POST", "/v1/tools/memory_correct", {  # WP-27: a client can complete it
            "memory_id": mid, "correction": "doctor probe commitment is done", "expected_version": 1,
            "close": "completed"})["memory_id"])
        after = held()
    finally:
        for m in made:
            _api(ctx, "POST", "/v1/memory/delete", {"memory_id": m})
    if during != before + 1 or after != before:
        return FAIL, f"commitment hold count {before} -> {during} -> {after} (expected +1 then back)"
    return PASS, (f"bad child -> invalid_argument (nothing written); executive pass ok; commitment hold "
                  f"{before} -> {during} -> {after} after completing it")


@check("reviewable extraction", live=True)
def _live_extraction(ctx: Ctx) -> Result:
    """WP-20 through the daemon. Refusals always: an unknown source type writes nothing, an unknown note is not
    found, an accept resolution other than change/correction is refused (WP-23). The submit path only when no model
    call can follow (no reasoner, or no_egress): doctor never transmits."""
    import uuid as _uuid

    from humanai.ledger import Ledger

    def purge():
        with _closing(Ledger(ctx.layout.ledger)) as led:
            led.purge_namespace(ctx.namespace)
    ctx.cleanup(purge)
    ctx.residue(lambda: [f"{n} graph memory node(s) left" for n in [g_count(ctx)] if n])
    bad = _err(lambda: _api(ctx, "POST", "/v1/extract", {"text": "doctor probe", "source_type": "chat"}))
    if (bad.get("error") or {}).get("code") != "invalid_argument":
        return FAIL, f"unknown source type not refused: {bad}"
    gone = _err(lambda: _api(ctx, "GET", f"/v1/extract/{_uuid.uuid4()}"))
    if (gone.get("error") or {}).get("code") != "not_found":
        return FAIL, f"unknown note not reported not_found: {gone}"
    # WP-23: approval never takes "latest wins"; only the reviewer's change/correction may supersede
    lw = _err(lambda: _api(ctx, "POST", f"/v1/extract/{_uuid.uuid4()}/{_uuid.uuid4()}/accept?resolve=latest_wins"))
    if (lw.get("error") or {}).get("code") != "invalid_argument":
        return FAIL, f"an unknown accept resolution was not refused (stale daemon?): {lw}"
    reasoner = _api(ctx, "GET", "/v1/status")["providers"]["reasoner"]
    if reasoner and not ctx.s.egress.no_egress:
        return PASS, (f"refusals ok; submit path skipped: reasoner {reasoner} is enabled and a probe would transmit "
                      "(covered by `pytest tests/extraction -m live`)")
    body = {"text": "doctor probe note: the preflight prefers green checkmarks", "scope": "session",
            "idempotency_key": "doctor-extract-probe"}
    before = g_count(ctx)  # earlier checks' probe memories are removed at cleanup, not before this one
    a = _api(ctx, "POST", "/v1/extract", body)
    b = _api(ctx, "POST", "/v1/extract", body)
    if a["state"] != "pending" or not a["reason"] or not b["replayed"] or b["task_id"] != a["task_id"]:
        return FAIL, f"submit not a durable pending receipt with a reason, or replay not idempotent: {a} / {b}"
    if g_count(ctx) != before:
        return FAIL, "a submitted note created memory before review"
    return PASS, f"refusals ok; submit -> pending ({a['reason']}) -> replay same job; no memory before review"


@check("retention and backup", live=True)
def _live_retention(ctx: Ctx) -> Result:
    """WP-12 through the daemon: the policy is visible; a dry run over the probe namespace gives a reason for each
    item (three half-lives on: a low-value episode -> archive; the same, pinned -> protected; an unrated note a
    client saved -> keep) and commits nothing; every completed backup under
    the backup directory is intact (an interrupted staging directory is never counted as one)."""
    from humanai import backup
    pol = _api(ctx, "POST", "/v1/retention", {"action": "status"})["policy"]
    if pol != ctx.s.retention.model_dump():
        return FAIL, f"daemon retention policy {pol} differs from settings"
    ctx.residue(lambda: [f"{n} graph memory node(s) left" for n in [g_count(ctx)] if n])
    ids: list[str] = []
    ahead = 3 * pol["episode_half_life_days"]  # age counts from recording: look past the archive age
    try:
        for key, rated in (("old", {"importance": 0.1}), ("pinned", {"importance": 0.1}), ("saved", {})):
            a = _api(ctx, "POST", "/v1/tools/experience_record", {"idempotency_key": f"doctor-retention-{key}", "event": {
                "content": f"doctor probe: an old low-value episode ({key})", "occurred_at": "2020-01-01T00:00:00Z",
                "source_actor": "system", "scope": "session", **rated}})
            ids += a["memory_ids"]
        _api(ctx, "POST", "/v1/memory/pin", {"memory_id": ids[1], "expected_version": 1})
        by = {d["id"]: d for d in _api(ctx, "POST", "/v1/retention", {"action": "dry_run", "namespace_only": True,
                                                                        "days_ahead": ahead})["decisions"]}
        old, pinned, saved = (by.get(i, {}) for i in ids)
        if old.get("action") != "archive" or pinned.get("reason") != "protected: user-pinned" \
                or saved.get("action") != "keep":
            return FAIL, f"dry run decisions wrong: old={old} pinned={pinned} saved={saved}"
        recs = _api(ctx, "POST", "/v1/tools/memory_get", {"ids": ids})["records"]
        if sorted((r["lifecycle"], r["record_version"]) for r in recs) != [("active", 1), ("active", 1), ("active", 2)]:
            return FAIL, f"the dry run changed records: {[(r['lifecycle'], r['record_version']) for r in recs]}"
    finally:
        for mid in ids:
            _api(ctx, "POST", "/v1/memory/delete", {"memory_id": mid})
    listed = backup.list_backups(ctx.s, ctx.layout)
    bad = [b for b in listed if not b["valid"] and not Path(b["path"]).name.startswith(backup.STAGING)]
    if bad:
        return FAIL, f"corrupt backup(s): {[(b['path'], b['problems']) for b in bad]}"
    valid = [b for b in listed if b["valid"]]
    last = f"{len(valid)} intact, latest {Path(valid[-1]['path']).name}" if valid else "none yet (`humanai backup`)"
    return PASS, (f"half-life {pol['episode_half_life_days']:g}d, raw traces {pol['raw_trace_days']:g}d, logs "
                  f"{pol['diagnostic_log_days']:g}d; dry run {ahead:g}d ahead: low-value episode -> archive "
                  f"({old['reason'][:40]}...), pinned "
                  f"-> protected, saved note -> keep, nothing committed; backups: {last}")


@check("learning", live=True)
def _live_learning(ctx: Ctx) -> Result:
    """WP-15: the daemon has the learning service attached (procedures by state, capability estimates, active
    selection-policy version, matching settings); the held-out gate runs as a dry run over the recorded procedure
    applications, read-only (the daemon is the only writer), and reports its decision without changing anything."""
    import sqlite3

    from humanai import learning as L
    st = (_api(ctx, "GET", "/v1/status") or {}).get("learning")
    if not st:
        return FAIL, "the daemon has no learning service attached"
    pol = st["selection_policy"]
    db = sqlite3.connect(f"file:{ctx.layout.learning_db.as_posix()}?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        cases = [dict(r) for r in db.execute("SELECT id, estimate, outcome FROM applications WHERE decision='applied' "
                                             "AND outcome IN ('success', 'failure')")]
        active = db.execute("SELECT version, params FROM policy WHERE name=? AND status='active'", (L.SELECTION,)).fetchall()
    finally:
        db.close()
    if len(active) != 1 or active[0]["version"] != pol["version"]:
        return FAIL, f"active selection policy mismatch: store {[tuple(r) for r in active]} vs daemon {pol}"
    held = [c for c in cases if L.heldout(c["id"], ctx.s.learning.heldout_fraction)]
    cur = {k: v for k, v in pol.items() if k != "version"}
    probe = {**cur, "min_apply_estimate": min(1.0, cur["min_apply_estimate"] + 0.1)}
    ok, why = L.gate_decision(L.selection_replay(cur, held), L.selection_replay(probe, held), ctx.s.learning.gate_min_cases)
    return PASS, (f"procedures {st['procedures'] or 'none yet'}, {st['capabilities']} capability estimate(s), "
                  f"{st['observations']} verified run(s), {st['chapters']} chapter(s); selection policy v{pol['version']} "
                  f"(min_apply_estimate {cur['min_apply_estimate']}); gate dry run on {len(held)} held-out case(s): "
                  f"{'would adopt' if ok else 'keeps current'} ({why}); nothing written")


@check("reflection", live=True)
def _live_reflection(ctx: Ctx) -> Result:
    """WP-16: idle reflection is attached to the daemon; a read-only dry run of the idle choice over the recorded
    runs reports unresolved issues, what would be reflected on next and whether model units are allowed.
    Nothing is submitted (the daemon is the only writer)."""
    import sqlite3

    from humanai import reflection as R
    from humanai.learning import Learning
    st = _api(ctx, "GET", "/v1/status") or {}
    if not st.get("reflection"):
        return FAIL, "the daemon has no reflection service attached"
    cg, e = st.get("cognition") or {}, ctx.s.egress
    model_ok = bool(e.autonomous_model_calls and not e.no_egress and cg.get("reasoner"))
    ro = lambda p: sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)  # noqa: E731
    db, led = ro(ctx.layout.learning_db), ro(ctx.layout.ledger)
    try:
        db.row_factory = sqlite3.Row
        obs = [Learning._obs(r) for r in db.execute("SELECT * FROM observations ORDER BY at DESC LIMIT ?",
                                                    (ctx.s.reflection.scan_observations,))]
        issues = R.find_issues(obs, ctx.s.reflection.min_failures)
        u, why = R.choose(issues, {}, model_ok, ctx.s.reflection,
                          lambda k: led.execute("SELECT 1 FROM tasks WHERE dedup_key=?", (k,)).fetchone() is not None)
    finally:
        db.close()
        led.close()
    last = st["reflection"]["last_idle"] or {"why": "no idle pass yet"}
    return PASS, (f"{len(issues)} unresolved issue(s); model units "
                  f"{'allowed' if model_ok else 'off (autonomous model calls disabled or no reasoner): question path only'}"
                  f"; next unit (dry run, dreams not evaluated): {u.description if u else why}; last idle pass: "
                  f"{last.get('why')}; nothing submitted")


@check("gate")
def _gate(ctx: Ctx) -> Result:
    """WP-17: the versioned thresholds cover every SPEC 11.2 category, the held-out split is large enough, and the
    last `humanai eval` result of this installation is reported (a missing or failed run warns; it is history)."""
    import json

    from humanai.eval import scorecard as SC
    from humanai.eval.fixtures import retrieval as fx
    from humanai.retrieval.evaluation import thresholds
    t = thresholds()
    if missing := sorted(set(SC.CATEGORIES) - set(t)):
        return FAIL, f"thresholds v{t.get('thresholds_version')} lack categories {missing}"
    n = len(fx.load("heldout"))
    if n < t["retrieval"]["min_heldout_queries"]:
        return FAIL, f"held-out split has {n} queries < {t['retrieval']['min_heldout_queries']}"
    head = f"thresholds v{t['thresholds_version']} ({len(SC.CATEGORIES)} categories), held-out {n} queries"
    f = ctx.layout.data / "eval" / "last_scorecard.json"
    if not f.exists():
        return WARN, f"{head}; no gate run recorded yet: run `humanai eval --fail-on-gate`"
    c = json.loads(f.read_text(encoding="utf-8"))
    g = c["gate"]
    when = f"last run {c['finished_at'][:19]}Z scope {c['scope']}"
    if not g["passed"]:
        return WARN, f"{head}; {when} FAILED: {'; '.join(g['reasons'])[:300]}"
    return PASS, f"{head}; {when} passed; not run: " + (", ".join(k for k, v in c["categories"].items()
                                                                 if v["status"] == "not_run") or "none")


@check("no_egress blocks egress; single-door tests", live=True)
def _live_egress(ctx: Ctx) -> Result:
    """The real egress door with no_egress on refuses before transmitting and audits the refusal; then the
    single-door bypass guard tests (canonical writes, egress, focus) run from the source tree."""
    import subprocess

    from humanai.cognition.egress import Budget, EgressRefused, Reply, send
    from humanai.ledger import Ledger

    class Probe:
        provider, model, sent = "probe", "probe-model", 0

        def transmit(self, prompt, *, max_tokens, schema=None):
            Probe.sent += 1
            return Reply("should never happen")
    s = ctx.s.model_copy(update={"egress": ctx.s.egress.model_copy(update={"no_egress": True})})
    with _closing(Ledger(":memory:")) as led:
        try:
            send(Probe(), "doctor egress probe", s=s, budget=Budget(s, led, None, "foreground"), purpose="doctor")
            return FAIL, "egress door sent with no_egress on"
        except EgressRefused:
            pass
        audit = led.egress_log()
    if Probe.sent or [a["outcome"] for a in audit] != ["refused: no_egress"]:
        return FAIL, f"transmit called {Probe.sent}x or refusal not audited: {audit}"
    real = (_api(ctx, "GET", "/v1/status").get("cognition") or {}).get("no_egress")
    tests = Path(humanai.__file__).resolve().parents[2] / "tests"
    guards = [tests / "capture" / "test_single_door.py", tests / "cognition" / "test_guards.py",
              tests / "selfstate" / "test_selfstate_unit.py"]
    if not all(g.exists() for g in guards):
        return WARN, "no_egress refusal verified; guard tests not present in this install (source tree only)"
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *map(str, guards), "-k",
                        "door or guard or egress or only_capture or bypass"], capture_output=True, text=True,
                       cwd=tests.parent, timeout=300, stdin=subprocess.DEVNULL)
    last = (r.stdout.strip().splitlines() or ["no output"])[-1]
    if r.returncode != 0:
        return FAIL, f"single-door guard tests failed: {last}"
    return PASS, f"no_egress -> refused before transmit, audited (daemon no_egress={real}); guards: {last}"


def _closing(x):
    from contextlib import closing
    return closing(x)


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
            try:  # a store that went down must still be diagnosed, not crash the report (WP-17 incident)
                errors += fn()
            except Exception as e:
                errors.append(f"residue check failed (nothing verified): {type(e).__name__}: {str(e)[:200]}")
        emit(f"test namespace {ctx.namespace} cleaned", FAIL if errors else PASS,
             "; ".join(errors) or f"{len(ctx.cleanups)} cleanups, nothing left behind")
    say(f"{counts[PASS]} pass, {counts[FAIL]} fail, {counts[WARN]} warn")
    return 1 if counts[FAIL] else 0
