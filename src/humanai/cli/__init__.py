"""The `humanai` CLI (SPEC 3). Lifecycle commands work from the registry and state files alone;
everything else is a thin authenticated HTTP client of the daemon (no store handles here)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from humanai import doctor
from humanai.lifecycle import autostart, control, neo4j
from humanai.lifecycle.state import StartKind
from humanai.settings import load


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="humanai")
    default = r"%%LOCALAPPDATA%%\HumanAILocal" if sys.platform == "win32" else "$XDG_DATA_HOME/humanai"
    ap.add_argument("--root", type=Path, help=f"data root (default: {default} or $HUMANAI_HOME)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("install", help="provision Neo4j (pinned, checksummed), config, credentials")
    st = sub.add_parser("start", help="start the stack in the background (Neo4j, then the daemon)")
    g = st.add_mutually_exclusive_group()
    g.add_argument("--login", action="store_true", help="invoked by the login-startup entry")
    g.add_argument("--on-demand", action="store_true", help="invoked by a client request")
    g.add_argument("--scheduled", action="store_true", help="invoked by a scheduled task")
    st.add_argument("--neo4j-only", action="store_true", help="start only Neo4j (store maintenance, component tests)")
    sv = sub.add_parser("serve", help="run the daemon in the foreground (clears `stopped`)")
    sv.add_argument("--spawned", action="store_true", help=argparse.SUPPRESS)  # launched by `start`
    sub.add_parser("stop", help="graceful stop; persistent `stopped` state")
    sub.add_parser("off", help="kill switch; persistent `off` state")
    o = sub.add_parser("on", help="clear `off`")
    o.add_argument("--start", action="store_true")
    stp = sub.add_parser("status")
    stp.add_argument("--pending", action="store_true", help="provider approval/input requests waiting for you")
    for name, hlp in (("approve", "approve a pending provider request (or answer an input request with --reason)"),
                      ("reject", "reject a pending provider request; the run continues without the action")):
        ar = sub.add_parser(name, help=hlp)
        ar.add_argument("request_id")
        ar.add_argument("--reason", help="rejection reason, or the answer to an input request")
    d = sub.add_parser("doctor")
    d.add_argument("--live", action="store_true")
    a = sub.add_parser("autostart", help="opt-in login startup (user-level)")
    a.add_argument("action", choices=["enable", "disable", "status", "remove"])
    sub.add_parser("pause", help="pause scheduled cognition (memory keeps serving)")
    sub.add_parser("resume", help="resume scheduled cognition")
    sub.add_parser("reindex", help="rebuild the vector index into a new directory; switch after validation")
    rt = sub.add_parser("retention", help="selective forgetting: policy/status, dry run with reasons, run now, or list archived")
    rt.add_argument("action", choices=["status", "dry-run", "run", "archived"])
    rt.add_argument("--limit", type=int, default=None, help="dry-run, archived: at most this many rows")
    rt.add_argument("--days", type=float, default=0, help="dry-run: forecast for this many days from now")
    pn = sub.add_parser("pin", help="pin a memory (protected from automatic archive/expiry; deletion still wins)")
    pn.add_argument("memory_id")
    pn.add_argument("--version", type=int, required=True, help="the record version you are pinning")
    pn.add_argument("--off", action="store_true", help="unpin")
    qs = sub.add_parser("questions", help="questions saved with memories help search find them: list what lacks one, or set")
    qx = qs.add_subparsers(dest="action", required=True)
    qm = qx.add_parser("missing", help="memories without a question, newest first, with id, version and text")
    qm.add_argument("--limit", type=int, default=50)
    qa = qx.add_parser("set", help="replace a memory's questions (up to three, in the words someone would ask with)")
    qa.add_argument("memory_id")
    qa.add_argument("questions", nargs="+")
    qa.add_argument("--version", type=int, required=True, help="the record version you are changing")
    ua = sub.add_parser("unarchive", help="bring an archived memory back into recall (`retention archived` lists them)")
    ua.add_argument("memory_id")
    ua.add_argument("--version", type=int, required=True, help="the record version you are bringing back")
    bk = sub.add_parser("backup", help="offline native backup (quiesce, neo4j-admin dump, ledger, manifest)")
    bk.add_argument("action", choices=["create", "list", "verify"], nargs="?", default="create")
    bk.add_argument("path", nargs="?", type=Path, help="verify: the backup directory")
    rs = sub.add_parser("restore", help="restore a backup into this (separate, installed) root; rebuild vectors")
    rs.add_argument("backup", type=Path)
    rs.add_argument("--deletions", type=Path, help="newer deletion ledger (default: the source root's)")
    c = sub.add_parser("chat", help="foreground turns against the daemon (one message, or stdin lines)")
    c.add_argument("message", nargs="?")
    t = sub.add_parser("tool", help="call an MCP companion tool as this CLI's profile")
    t.add_argument("name")
    t.add_argument("json", help="tool input as JSON")
    pr = sub.add_parser("profile", help="client profiles and revocable tokens")
    prs = pr.add_subparsers(dest="action", required=True)
    pc = prs.add_parser("create")
    pc.add_argument("--kind", required=True, choices=["claude_code", "codex", "cli", "ui"])
    pc.add_argument("--namespace", default=None)
    pc.add_argument("--scopes", default="user,project,session")
    pc.add_argument("--roles", default="companion")
    pc.add_argument("--label", default="")
    prs.add_parser("list")
    prv = prs.add_parser("revoke")
    prv.add_argument("profile_id")
    m = sub.add_parser("mcp", help="stdio MCP bridge (launched by Claude Code / Codex; stdout is protocol only)")
    m.add_argument("--profile", required=True, help="client profile id; its token is read from config/tokens/")
    for name, hlp in (("register", "register the MCP bridge with an installed coding client (native config)"),
                      ("unregister", "remove only this application's MCP entry and revoke its profile"),
                      ("diagnose", "client executable, version, MCP entry, profile and a bridge handshake")):
        r = sub.add_parser(name, help=hlp)
        r.add_argument("client", choices=["claude_code", "codex"])
        r.add_argument("--exe", help="path override for the client executable")
    ex = sub.add_parser("export", help="versioned JSON export of one namespace (ids, provenance, revisions, tombstones)")
    ex.add_argument("path", type=Path, help="output file")
    ex.add_argument("--namespace", help="default: the CLI profile's namespace")
    im = sub.add_parser("import", help="import an export file: dry-run report first, then idempotent writes")
    im.add_argument("path", type=Path, help="the export file to import (explicitly selected; nothing else is read)")
    im.add_argument("--namespace", help="target namespace (default: the CLI profile's)")
    im.add_argument("--dry-run", action="store_true", help="report what would happen; write nothing")
    dm = sub.add_parser("demo", help="import synthetic demonstration data into its own namespace (explicit only)")
    dm.add_argument("--namespace", help="default: [importexport] demo_namespace")
    dm.add_argument("--dry-run", action="store_true")
    ui = sub.add_parser("ui", help="local inspection UI: a server-rendered client of the daemon API (Ctrl-C stops it)")
    ui.add_argument("--namespace", help="namespace to inspect (default: the CLI profile's)")
    ui.add_argument("--port", type=int, help="default: [ui] port (0 = free port)")
    ui.add_argument("--no-browser", action="store_true", help="print the login URL instead of opening a browser")
    xp = sub.add_parser("extract", help="reviewable memory extraction from a note you select (nothing is remembered "
                        "until you accept a candidate)")
    xps = xp.add_subparsers(dest="action", required=True)
    xs = xps.add_parser("submit", help="submit one UTF-8 text file; returns a receipt before any model call")
    xs.add_argument("path", type=Path, help="the note (explicitly selected; nothing else is read)")
    xs.add_argument("--scope", choices=["user", "project", "session"], help="default: project (within your grants)")
    xs.add_argument("--source", choices=["excerpt", "user-note"], default="excerpt",
                    help="user-note = your own words (first person is you); excerpt = pasted or imported text")
    xs.add_argument("--idempotency-key", help="default: derived from source, scope and text")
    xst = xps.add_parser("status", help="job state (pending + reason, running, preview_ready, failed, "
                         "source_unavailable) and the candidates with their source spans")
    xst.add_argument("event_id")
    for name, hlp in (("accept", "promote one candidate to memory, against the original note"),
                      ("reject", "dismiss one candidate; nothing is written")):
        xr = xps.add_parser(name, help=hlp)
        xr.add_argument("event_id")
        xr.add_argument("candidate_id")
        if name == "accept":
            xr.add_argument("--as", dest="resolve", choices=["change", "correction"],
                            help="supersede the belief this candidate conflicts with (keeps its history); "
                                 "default: a conflict is marked disputed with a question")
    en = sub.add_parser("entity", help="entity matching: merge two names for one subject (reversible; dry run unless "
                        "--apply)")
    ens = en.add_subparsers(dest="action", required=True)
    for name, hlp in (("list", "merges (aliases), active and revoked"),
                      ("suggest", "name pairs that may be one subject (never merged automatically)")):
        x = ens.add_parser(name, help=hlp)
        x.add_argument("--scope", choices=["user", "project", "session"])
    em = ens.add_parser("merge", help="merge ALIAS into CANONICAL: competing values become disputed with a question")
    em.add_argument("alias")
    em.add_argument("canonical")
    em.add_argument("--scope", choices=["user", "project", "session"], help="default: project (within your grants)")
    em.add_argument("--reason")
    em.add_argument("--apply", action="store_true", help="write it; without this, a dry run that writes nothing")
    eu = ens.add_parser("unmerge", help="revoke a merge and restore what it changed")
    eu.add_argument("alias_id")
    eu.add_argument("--apply", action="store_true", help="write it; without this, a dry run that writes nothing")
    ev = sub.add_parser("eval", help="shipping-configuration regression gate and scorecard (SPEC 11.1)")
    ev.add_argument("--fail-on-gate", action="store_true", help="exit nonzero when a required category fails or did not run")
    ev.add_argument("--live", action="store_true", help="also run live-provider checks (paid; needs an authenticated provider)")
    ev.add_argument("--scope", choices=["all", "core", "suites"], default="all")
    ev.add_argument("--out", type=Path, help="scorecard JSON path (default: <work>/scorecard.json)")
    ev.add_argument("--work", type=Path, help="work directory for the isolated install (default: a new temp dir)")
    args = ap.parse_args(argv)

    if args.cmd == "eval":  # builds its own isolated install from this root's configuration
        from humanai.eval.gate import run as gate
        code, _ = gate(args.root, scope=args.scope, live=args.live, out=args.out, work=args.work)
        return code if args.fail_on_gate else 0
    s, layout = load(args.root)
    if args.cmd == "install":
        layout.ensure()
        try:
            neo4j.install(s, layout)
        except neo4j.Neo4jError as e:
            print(f"install failed: {e}")
            return 1
        from humanai.auth import ProfileStore
        p = ProfileStore(s, layout).cli_profile()
        print(f"install: CLI client profile {p.profile_id} (token file user-only)")
        print("install: done")
        return 0
    if args.cmd == "start":
        kind = (StartKind.LOGIN if args.login else StartKind.ON_DEMAND if args.on_demand
                else StartKind.SCHEDULED if args.scheduled else StartKind.EXPLICIT)
        return control.start(s, layout, kind, daemon_too=not args.neo4j_only)
    if args.cmd == "serve":
        return _serve(s, layout, args.spawned)
    if args.cmd == "stop":
        return control.stop(s, layout)
    if args.cmd == "off":
        return control.off(s, layout)
    if args.cmd == "on":
        return control.on(s, layout, args.start)
    if args.cmd == "status" and args.pending:
        return _pending(s, layout)
    if args.cmd in ("approve", "reject"):
        return _client(s, layout, "POST", f"/v1/requests/{args.request_id}/{args.cmd}", {"reason": args.reason})
    if args.cmd == "status":
        rc = control.status(s, layout)
        _daemon_status(s, layout)
        return rc
    if args.cmd == "doctor":
        return doctor.run(s, layout, args.live)
    if args.cmd == "autostart":
        name = autostart.entry_name(s, layout)
        if args.action == "enable":
            if autostart.status(name) == "absent":
                autostart.install(name, autostart.command(layout))
            else:
                autostart.enable(name)
        elif args.action == "disable" and autostart.status(name) != "absent":
            autostart.disable(name)
        elif args.action == "remove":
            autostart.remove(name)
        print(f"autostart {name}: {autostart.status(name)}")
        return 0
    if args.cmd == "mcp":
        from humanai import mcp
        return mcp.main(s, layout, args.profile)
    if args.cmd in ("register", "unregister", "diagnose"):
        from humanai.mcp import register
        return getattr(register, args.cmd)(s, layout, args.client, args.exe)
    if args.cmd == "profile":
        return _profile(s, layout, args)
    if args.cmd == "pause":
        return _client(s, layout, "POST", "/v1/pause")
    if args.cmd == "resume":
        return _client(s, layout, "POST", "/v1/resume")
    if args.cmd == "reindex":
        return _client(s, layout, "POST", "/v1/reindex", timeout=s.daemon.reindex_timeout_seconds)
    if args.cmd == "retention":
        return _client(s, layout, "POST", "/v1/retention", {"action": args.action.replace("-", "_"), "limit": args.limit,
                                                              "days_ahead": args.days},
                       timeout=s.daemon.reindex_timeout_seconds)
    if args.cmd == "extract":
        if args.action == "submit":
            try:
                text = args.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                print(f"extract: cannot read {args.path} as UTF-8 text: {e}", file=sys.stderr)
                return 2
            return _client(s, layout, "POST", "/v1/extract", {"text": text, "scope": args.scope,
                                                              "source_type": args.source,
                                                              "idempotency_key": args.idempotency_key})
        if args.action == "status":
            return _client(s, layout, "GET", f"/v1/extract/{args.event_id}")
        q = f"?resolve={args.resolve}" if getattr(args, "resolve", None) else ""
        return _client(s, layout, "POST", f"/v1/extract/{args.event_id}/{args.candidate_id}/{args.action}{q}")
    if args.cmd == "entity":
        if args.action in ("list", "suggest"):
            q = f"?scope={args.scope}" if args.scope else ""
            return _client(s, layout, "GET", f"/v1/entity/{'aliases' if args.action == 'list' else 'suggest'}{q}")
        if args.action == "merge":
            import uuid
            return _client(s, layout, "POST", "/v1/entity/merge", {
                "alias": args.alias, "canonical": args.canonical, "scope": args.scope, "reason": args.reason,
                "apply": args.apply, "idempotency_key": uuid.uuid4().hex if args.apply else None})
        return _client(s, layout, "POST", "/v1/entity/unmerge", {"alias_id": args.alias_id, "apply": args.apply})
    if args.cmd == "pin":
        return _client(s, layout, "POST", "/v1/memory/pin", {"memory_id": args.memory_id,
                                                             "expected_version": args.version, "pinned": not args.off})
    if args.cmd == "questions":
        if args.action == "missing":
            return _client(s, layout, "GET", f"/v1/memory/questions?limit={args.limit}")
        return _client(s, layout, "POST", "/v1/memory/questions", {"memory_id": args.memory_id, "questions": args.questions,
                                                                   "expected_version": args.version})
    if args.cmd == "unarchive":
        return _client(s, layout, "POST", "/v1/memory/unarchive", {"memory_id": args.memory_id,
                                                                   "expected_version": args.version})
    if args.cmd in ("export", "import", "demo"):
        return _importexport(s, layout, args)
    if args.cmd == "ui":
        from humanai import ui
        return ui.main(s, layout, args.namespace, args.port, not args.no_browser)
    if args.cmd in ("backup", "restore"):
        return _backup(s, layout, args)
    if args.cmd == "tool":
        try:
            body = json.loads(args.json)
        except ValueError as e:
            print(f"invalid JSON: {e}", file=sys.stderr)
            return 2
        return _client(s, layout, "POST", f"/v1/tools/{args.name}", body)
    if args.cmd == "chat":
        msgs = [args.message] if args.message else (line.strip() for line in sys.stdin)
        rc = 0
        for m in msgs:
            if m:
                rc = _client(s, layout, "POST", "/v1/chat", {"message": m},
                             s.daemon.chat_wait_seconds + s.daemon.client_timeout_seconds) or rc
        return rc
    return 2


def _client(s, layout, method: str, path: str, body: dict | None = None, timeout: float | None = None) -> int:
    from humanai.daemon.client import ApiCallError, DaemonDown, StartRefused, call_starting, cli_token
    try:  # starts the stack on demand when it is not running (never while stopped/off)
        out = call_starting(s, layout, method, path, body, cli_token(s, layout),
                            timeout or s.daemon.client_timeout_seconds, say=lambda m: print(m, file=sys.stderr))
    except StartRefused as e:
        print(f"{e.code}: {e.message}", file=sys.stderr)
        return 3
    except DaemonDown as e:
        print(f"unavailable: {e}", file=sys.stderr)
        return 3
    except ApiCallError as e:
        print(json.dumps(e.body, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _importexport(s, layout, args) -> int:
    """export / import / demo through the daemon API (operator profile): the CLI reads or writes only the file
    named on the command line; import always shows the dry-run report before anything is written."""
    import urllib.parse

    from humanai.daemon.client import ApiCallError, DaemonDown, StartRefused, call_starting, cli_token
    timeout = s.daemon.reindex_timeout_seconds

    def api(method: str, path: str, body: dict | None = None) -> dict:
        return call_starting(s, layout, method, path, body, cli_token(s, layout), timeout,
                             say=lambda m: print(m, file=sys.stderr))

    def show(rep: dict) -> None:
        print(json.dumps({k: rep.get(k) for k in ("dry_run", "namespace", "source_namespace", "valid", "counts",
                                                  "errors", "warnings", "items", "items_not_shown", "written", "deletions",
                                                  "indexing", "detail")
                          if k in rep}, ensure_ascii=False, indent=2))
    try:
        if args.cmd == "export":
            q = f"?namespace={urllib.parse.quote(args.namespace)}" if args.namespace else ""
            doc = api("GET", "/v1/export" + q)
            args.path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"export: namespace {doc['source_namespace']} -> {args.path}: {len(doc['memories'])} memories, "
                  f"{len(doc['events'])} events, {len(doc['goals'])} goals (+{len(doc['goal_versions'])} earlier "
                  f"versions), {len(doc['tombstones'])} tombstones; format {doc['format']} v{doc['format_version']}")
            return 0
        if args.cmd == "import":
            try:
                doc = json.loads(args.path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                print(f"import: cannot read {args.path}: {e}", file=sys.stderr)
                return 2
            ns = args.namespace
        else:
            from humanai.importexport import demo_bundle
            doc, ns = demo_bundle(), args.namespace or s.importexport.demo_namespace
        body = {"document": doc, "namespace": ns}
        show(api("POST", "/v1/import", {**body, "dry_run": True}))
        if args.dry_run:
            return 0
        rep = api("POST", "/v1/import", {**body, "dry_run": False})
        show(rep)
        if args.cmd == "demo":
            print(f"demo: synthetic data in namespace {rep['namespace']!r}; evidence ids:")
            for m in doc["memories"]:
                print(f"  memory {m['id']}  {m['lifecycle']:10} {m['content'][:70]}")
            for t in doc["tombstones"]:
                print(f"  tombstone {t['id']}  (deleted record: content-free)")
            print(f"browse it: humanai ui --namespace {rep['namespace']}")
        return 0
    except StartRefused as e:
        print(f"{e.code}: {e.message}", file=sys.stderr)
        return 3
    except DaemonDown as e:
        print(f"unavailable: {e}", file=sys.stderr)
        return 3
    except ApiCallError as e:
        err = e.body.get("error", {})
        if isinstance(err.get("details"), dict) and "valid" in err["details"]:
            show(err["details"])
        else:
            print(json.dumps(e.body, ensure_ascii=False))
        return 1


def _pending(s, layout) -> int:
    """Never starts the stack (like `status`): a stopped daemon has nothing executing."""
    from humanai.daemon.client import ApiCallError, DaemonDown, call, cli_token
    try:
        out = call(layout, "GET", "/v1/requests", token=cli_token(s, layout), timeout=s.daemon.client_timeout_seconds)
    except (DaemonDown, ApiCallError) as e:
        print(f"daemon: {e}")
        return 3
    for r in out["pending"]:
        print(f"{r['id']}  {r['kind']:8} {r['target']}  task {r['task_id']}  expires {r['expires_at']}")
    print(f"{len(out['pending'])} pending; `humanai approve <id>` / `humanai reject <id> [--reason ...]`")
    return 0


def _daemon_status(s, layout) -> None:
    from humanai.daemon.client import ApiCallError, DaemonDown, call
    try:
        st = call(layout, "GET", "/v1/status", timeout=s.daemon.client_timeout_seconds)
    except (DaemonDown, ApiCallError) as e:
        print(f"daemon: {e}")
        return
    stale = "" if st["source_hash"] == st["source_hash_on_disk"] else f" STALE (disk {st['source_hash_on_disk']})"
    print(f"daemon: pid {st['pid']} on {s.daemon.host}:{st['port']}, source {st['source_hash']}{stale}, "
          f"up {st['uptime_seconds']}s, paused {st['paused']}")
    print(f"  cold start: {st['cold_start']}")
    print(f"  vector owner: pid {st['vector_owner_pid']} ({st['vector_generation']}); projection lag {st['projection_lag']}")
    idle = st["idle_shutdown_minutes"]
    print(f"  idle: {st['idle_seconds']}s since last client request; idle shutdown "
          + (f"after {idle} min" if idle else "disabled") + f"; holds: {st['holds'] or 'none'}")
    print(f"  in flight: {st['in_flight'] or 'nothing'}; SSE subscribers {st['subscribers']}")
    print("  " + json.dumps({"status_json": st}, ensure_ascii=False))


def _serve(s, layout, spawned: bool) -> int:
    from humanai.daemon import Daemon, DaemonBusy
    if not spawned:  # foreground debugging run: same guard and Neo4j startup as `start`, then run here
        rc = control.start(s, layout, StartKind.SERVE)
        if rc:
            return rc
    try:
        return Daemon(s, layout).run()
    except DaemonBusy as e:
        print(f"serve: {e}", file=sys.stderr)
        return control.EXIT_FAIL


def _backup(s, layout, args) -> int:
    from humanai import backup
    try:
        if args.cmd == "restore":
            print(json.dumps(backup.restore(s, layout, args.backup, args.deletions), indent=2, ensure_ascii=False))
        elif args.action == "list":
            print(json.dumps(backup.list_backups(s, layout), indent=2, ensure_ascii=False))
        elif args.action == "verify":
            probs = backup.verify(args.path) if args.path else ["give the backup directory"]
            print("valid" if not probs else "INVALID: " + "; ".join(probs))
            return 0 if not probs else 1
        else:
            print(backup.create(s, layout))
    except backup.BackupError as e:
        print(f"{args.cmd} failed: {e}", file=sys.stderr)
        return 1
    return 0


def _profile(s, layout, args) -> int:
    from humanai.auth import ProfileStore
    from humanai.contracts import ClientKind, Scope
    store = ProfileStore(s, layout)
    if args.action == "create":
        layout.ensure()
        p, path = store.create(ClientKind(args.kind), args.namespace or s.auth.default_namespace,
                               [Scope(x) for x in args.scopes.split(",") if x], [r for r in args.roles.split(",") if r],
                               label=args.label)
        print(json.dumps({"profile_id": str(p.profile_id), "token_file": str(path), "namespace": p.namespace,
                          "allowed_scopes": [x.value for x in p.allowed_scopes], "roles": p.roles}, ensure_ascii=False))
        return 0
    if args.action == "list":
        for p, label in store.list():
            print(f"{p.profile_id} {p.client_kind.value:12} ns={p.namespace} scopes={[x.value for x in p.allowed_scopes]} "
                  f"roles={p.roles} label={label or '-'} {'REVOKED ' + p.revoked_at.isoformat() if p.revoked_at else 'active'}")
        return 0
    try:
        p = store.revoke(args.profile_id)
    except KeyError:
        print(f"no such profile {args.profile_id}", file=sys.stderr)
        return 1
    print(f"revoked {p.profile_id} at {p.revoked_at.isoformat()}; its token file was deleted")
    return 0
