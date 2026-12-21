"""Native offline backup and isolated restore (SPEC 4).

Consistent boundary: the daemon is stopped through its normal drain (in-flight work, scheduler and projection stop,
receipts are committed, ledger/graph/vector handles close), the deletion ledger is reconciled with the graph's
tombstones, then the app-owned Neo4j is stopped and dumped with the release's own `neo4j-admin database dump`. The
SQLite ledger is copied with SQLite's backup API, small data files (working self, notifications, deletion ledger,
retention cursor) and settings are copied, and the stack is returned to the state it was in. Everything is written
to `<backups>/.staging-<id>` and only becomes a backup when `manifest.json` (written last, atomically, with
checksums) is in place and the directory is renamed; an interrupted backup is never listed as valid. Vectors are
derived and are rebuilt on restore; credentials (Neo4j password, client tokens) are never copied.

Restore goes into a separate, freshly installed root (isolated native location): load the dump, copy the data
files, reapply the deletion ledger (the backup's own + the newer one from the source install), then rebuild and
validate the vector index before reporting ready. A user-managed (external) Neo4j is diagnosed, not dumped.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from humanai.lifecycle import control, neo4j, procs, registry
from humanai.lifecycle.state import StartKind, read_state, update_state
from humanai.settings import SETTINGS_VERSION, Layout, Settings

FORMAT = 1
MANIFEST = "manifest.json"
DUMP_DIR = "neo4j"
LEDGER_DB = "operations.sqlite3"
DELETIONS = "deletions.jsonl"
STAGING = ".staging-"
TRANSFER = "admin-transfer"  # under the ASCII fallback root (Linux, non-ASCII backup paths)
SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


class BackupError(Exception):
    pass


def backups_dir(s: Settings, layout: Layout) -> Path:
    return Path(s.backup.dir) if s.backup.dir else layout.root / "backups"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------- validity ----------

def verify(path: Path) -> list[str]:
    """Problems with a backup directory; empty = complete and intact."""
    m = path / MANIFEST
    if path.name.startswith(STAGING):
        return ["incomplete: staging directory of an interrupted backup"]
    if not m.exists():
        return ["incomplete: no manifest.json (interrupted or not a backup)"]
    try:
        man = json.loads(m.read_text(encoding="utf-8"))
    except ValueError as e:
        return [f"manifest unreadable: {e}"]
    if man.get("format") != FORMAT:
        return [f"unsupported backup format {man.get('format')} (this build reads {FORMAT})"]
    probs = []
    for rel, meta in man["files"].items():
        f = path / rel
        if not f.exists():
            probs.append(f"missing {rel}")
        elif f.stat().st_size != meta["bytes"] or _sha256(f) != meta["sha256"]:
            probs.append(f"checksum mismatch: {rel}")
    if f"{DUMP_DIR}/{neo4j_dump_name(man)}" not in man["files"]:
        probs.append("manifest lists no Neo4j dump")
    return probs


def neo4j_dump_name(man: dict) -> str:
    return f"{man['neo4j']['database']}.dump"


def list_backups(s: Settings, layout: Layout) -> list[dict]:
    d = backups_dir(s, layout)
    out = []
    for p in sorted(d.iterdir()) if d.exists() else []:
        if p.is_dir():
            probs = verify(p)
            man = json.loads((p / MANIFEST).read_text(encoding="utf-8")) if not probs else {}
            out.append({"path": str(p), "valid": not probs, "problems": probs, "created_at": man.get("created_at"),
                        "deletions": man.get("deletions")})
    return out


# ---------- deletion ledger ----------

def read_ledger(path: Path | None) -> list[dict]:
    if not path or not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def merge_ledgers(*ledgers: list[dict]) -> list[dict]:
    by_id: dict[str, dict] = {}
    for led in ledgers:
        for e in led:
            by_id.setdefault(e["id"], {k: e.get(k) for k in ("id", "namespace", "record_type", "kind",
                                                             "last_version", "deleted_at")})
    return [by_id[k] for k in sorted(by_id)]


def write_ledger(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(json.dumps(e, sort_keys=True) + "\n" for e in entries), encoding="utf-8")
    os.replace(tmp, path)


def reconcile_ledger(s: Settings, layout: Layout) -> int:
    """Union the ledger file with the graph's tombstones (covers a crash between a delete commit and its append).
    Call only with writers quiesced. Returns the number of entries."""
    from humanai.graph import GraphStore
    with GraphStore.open(s, layout) as g:
        graph = [t for t in g.tombstones() if t.get("record_type", "memory") == "memory"]
    entries = merge_ledgers(read_ledger(layout.deletions_file), graph)
    write_ledger(layout.deletions_file, entries)
    return len(entries)


# ---------- neo4j-admin ----------

def run_admin(s: Settings, layout: Layout, *args: str) -> str:
    """`neo4j-admin <args>` against this root's (stopped) app-owned instance; synchronous, bounded by a timeout."""
    java = neo4j.find_java(s)
    if not java:
        raise BackupError("no Java found; neo4j-admin needs it")
    p = neo4j.resolve_paths(s, layout)
    neo4j.write_config(s, p)
    argv = (neo4j.jvm_argv(java, neo4j.ADMIN_MAIN, *args) if neo4j.WIN
            else [str(p.home / "bin" / "neo4j-admin"), *args])
    try:
        r = subprocess.run(argv, cwd=str(p.home), env=neo4j.jvm_env(java, p), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=s.backup.admin_timeout_seconds,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise BackupError(f"neo4j-admin {' '.join(args[:2])} timed out after {s.backup.admin_timeout_seconds}s")
    if r.returncode != 0:
        raise BackupError(f"neo4j-admin {' '.join(args[:2])} failed ({r.returncode}): {(r.stdout + r.stderr).strip()[-800:]}")
    return (r.stdout + r.stderr).strip()


@contextmanager
def _admin_dir(s: Settings, layout: Layout, p: Path, *, load: bool):
    """The ASCII path neo4j-admin uses for dump directory `p`. Linux has no 8.3 names, so there a non-ASCII `p` goes
    through a user-only transfer directory under the ASCII fallback root: `p`'s files are copied in before a load,
    the dump is moved into `p` after a successful dump, and the transfer directory is always removed."""
    safe = procs.java_safe_path(p)
    if safe is not None:
        yield safe
        return
    if procs.WIN:
        raise BackupError(f"{p} has no ASCII (8.3) form for neo4j-admin; set backup.dir to an ASCII path")
    try:
        tmp = neo4j.ascii_fallback_dir(s, layout) / TRANSFER
    except neo4j.Neo4jError as e:
        raise BackupError(str(e)) from None
    shutil.rmtree(tmp, ignore_errors=True)  # left by a killed run
    tmp.mkdir()
    try:
        if load:
            shutil.copytree(p, tmp, dirs_exist_ok=True)
        yield tmp
        if not load:
            for f in tmp.iterdir():
                shutil.move(f, p / f.name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- backup ----------

def _running(layout: Layout) -> tuple[list[registry.Owned], list[registry.Owned]]:
    live = registry.prune(layout)
    return [e for e in live if e.role.startswith("daemon")], [e for e in live if e.role.startswith("neo4j")]


def _stop(s: Settings, layout: Layout, keep: list[registry.Owned], say) -> None:
    r = control.shutdown(s, layout, s.lifecycle.stop_timeout_seconds, say, exclude_pids={e.pid for e in keep})
    if r["remaining"]:
        raise BackupError(f"could not stop {r['remaining']}; nothing was dumped")


def create(s: Settings, layout: Layout, say=print) -> Path:
    """Offline backup at a quiesced boundary; returns the completed backup directory."""
    if s.neo4j.mode != "owned":
        raise BackupError("neo4j.mode is external (a user-managed graph this application must not stop): use the "
                          "operator's own Neo4j backup for that DBMS; this command only dumps the app-owned instance")
    layout.ensure()
    bdir = backups_dir(s, layout)
    bid = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    staging = bdir / f"{STAGING}{bid}"
    for old in bdir.glob(f"{STAGING}*") if bdir.exists() else []:
        shutil.rmtree(old, ignore_errors=True)  # an earlier interrupted backup: never valid, never kept
    (staging / DUMP_DIR).mkdir(parents=True)
    t0 = time.monotonic()
    before: dict = {}
    try:
        with registry.lifecycle_lock(layout, s.lifecycle.lock_wait_seconds):
            st = read_state(layout)
            daemons, neos = _running(layout)
            before = {"mode": st["mode"], "daemon": bool(daemons), "neo4j": bool(neos)}
            update_state(layout, last_shutdown_reason="backup", last_shutdown_at=time.time())
            if daemons:
                say("backup: quiescing (daemon drains in-flight work, stops scheduling/projection, closes handles)")
                _stop(s, layout, neos, say)
            reconciled = False
            if neos:
                n = reconcile_ledger(s, layout)
                reconciled = True
                say(f"backup: deletion ledger reconciled with graph tombstones ({n} entries)")
                say("backup: stopping the app-owned Neo4j for an offline dump")
                _stop(s, layout, [], say)
            with _admin_dir(s, layout, staging / DUMP_DIR, load=False) as to:
                out = run_admin(s, layout, "database", "dump", s.neo4j.database,
                                f"--to-path={to}", "--overwrite-destination=true")
            say(f"backup: neo4j-admin dump done ({out.splitlines()[-1] if out else 'ok'})")
            if layout.ledger.exists():
                src = sqlite3.connect(str(layout.ledger))
                dst = sqlite3.connect(str(staging / LEDGER_DB))
                try:
                    with dst:
                        src.backup(dst)
                finally:
                    src.close()
                    dst.close()
            data = staging / "data"
            data.mkdir()
            for f in layout.data.iterdir():
                if f.is_file() and f.name != layout.ledger.name and not f.name.endswith(SQLITE_SIDECARS) \
                        and not f.name.endswith(".tmp"):
                    shutil.copy2(f, data / f.name)
            if layout.settings_file.exists():
                (staging / "config").mkdir()
                shutil.copy2(layout.settings_file, staging / "config" / layout.settings_file.name)
        files = {p.relative_to(staging).as_posix(): {"sha256": _sha256(p), "bytes": p.stat().st_size}
                 for p in sorted(staging.rglob("*")) if p.is_file()}
        man = {"format": FORMAT, "id": bid, "created_at": datetime.now(timezone.utc).isoformat(),
               "source_root": str(layout.root), "settings_version": SETTINGS_VERSION,
               "neo4j": {"version": s.neo4j.version, "database": s.neo4j.database},
               "boundary": "daemon drained and stopped; deletion ledger reconciled; app-owned Neo4j stopped; "
                           "offline neo4j-admin dump; SQLite backup API",
               "stack_before": before, "ledger_reconciled": reconciled,
               "deletions": len(read_ledger(data / DELETIONS)), "files": files,
               "excluded": ["config/secrets.json and client tokens (credentials)", "data/vector (derived; rebuilt "
                            "on restore)", "logs"], "seconds": round(time.monotonic() - t0, 1)}
        tmp = staging / (MANIFEST + ".tmp")
        tmp.write_text(json.dumps(man, indent=1), encoding="utf-8")
        os.replace(tmp, staging / MANIFEST)
        final = bdir / bid
        os.replace(staging, final)
        say(f"backup: complete {final} ({len(files)} files, {man['deletions']} deletion ledger entries)")
        return final
    except registry.LockBusy as e:
        raise BackupError(f"lifecycle busy ({e}); try again") from None
    finally:
        _return_to(s, layout, before, say)


def _return_to(s: Settings, layout: Layout, before: dict, say) -> None:
    """Restart only what was running (a stopped/off stack stays as it was)."""
    if not before or not (before.get("daemon") or before.get("neo4j")):
        return
    daemons, neos = _running(layout)
    if (before["daemon"] and daemons) or (not before["daemon"] and neos):
        return
    rc = control.start(s, layout, StartKind.EXPLICIT, say, daemon_too=before["daemon"])
    say(f"backup: stack returned to its previous state ({'daemon + ' if before['daemon'] else ''}neo4j)"
        if rc == 0 else f"backup: could not restart the stack (exit {rc}); run `humanai start`")


# ---------- restore ----------

def restore(s: Settings, layout: Layout, src: Path, deletions: Path | None = None, say=print) -> dict:
    """Restore `src` into this (separate, installed, not running) root, reapply deletions, rebuild vectors."""
    from humanai.capture import CaptureService
    from humanai.embedding import shared
    from humanai.graph import GraphStore
    from humanai.vector import reindex

    src = Path(src)
    if probs := verify(src):
        raise BackupError(f"{src} is not a valid backup: {'; '.join(probs)}")
    man = json.loads((src / MANIFEST).read_text(encoding="utf-8"))
    if Path(man["source_root"]).resolve() == layout.root.resolve():
        raise BackupError("restore goes into a separate root first (isolated location); point --root at a new, "
                          "installed root and switch to it after validation")
    if s.neo4j.mode != "owned":
        raise BackupError("restore loads into an app-owned Neo4j; neo4j.mode is external")
    if neo4j.installed_version(neo4j.resolve_paths(s, layout).home) != man["neo4j"]["version"]:
        raise BackupError(f"target Neo4j is not {man['neo4j']['version']}; run `humanai --root {layout.root} install`")
    if registry.prune(layout):
        raise BackupError(f"processes are running for {layout.root}; run `humanai --root {layout.root} stop` first")
    newer = deletions if deletions is not None else Path(man["source_root"]) / "data" / DELETIONS
    ledger = merge_ledgers(read_ledger(src / "data" / DELETIONS), read_ledger(newer))
    t0 = time.monotonic()
    with registry.lifecycle_lock(layout, s.lifecycle.lock_wait_seconds):
        with _admin_dir(s, layout, src / DUMP_DIR, load=True) as frm:
            out = run_admin(s, layout, "database", "load", man["neo4j"]["database"],
                            f"--from-path={frm}", "--overwrite-destination=true")
        say(f"restore: neo4j-admin load done ({out.splitlines()[-1] if out else 'ok'})")
        layout.ensure()
        for f in (src / "data").iterdir():
            shutil.copy2(f, layout.data / f.name)
        if (src / LEDGER_DB).exists():
            for side in SQLITE_SIDECARS:
                Path(str(layout.ledger) + side).unlink(missing_ok=True)
            shutil.copy2(src / LEDGER_DB, layout.ledger)
        write_ledger(layout.deletions_file, ledger)
    if control.start(s, layout, StartKind.EXPLICIT, say, daemon_too=False) != 0:
        raise BackupError("restored Neo4j did not start; see the console log under logs/")
    try:
        with GraphStore.open(s, layout) as g:
            applied = CaptureService(s, g).apply_deletions(ledger)  # no index attached: the rebuild below is canonical
            say(f"restore: deletion ledger reapplied ({len(ledger)} entries: {applied})")
            try:
                emb = shared(s, layout)
            except Exception as e:
                raise BackupError(f"embedding model unavailable in {layout.root} ({e}); provision it "
                                  f"(`python -m humanai.embedding --root {layout.root} provision`) and re-run restore") from None
            gen = reindex(s, layout, g, emb, say=lambda m: say(f"restore: {m}"))
            count = g.memory_count()
    finally:
        with registry.lifecycle_lock(layout, s.lifecycle.lock_wait_seconds):
            control.shutdown(s, layout, s.lifecycle.stop_timeout_seconds, say)
    report = {"backup": str(src), "backup_id": man["id"], "memories": count, "deletions": applied,
              "vector_generation": gen, "seconds": round(time.monotonic() - t0, 1),
              "ready": True, "next": f"humanai --root {layout.root} start"}
    say(f"restore: ready ({count} memories, vectors rebuilt and validated in {gen}); start with `{report['next']}`")
    return report
