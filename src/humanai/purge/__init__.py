"""Clearing deleted text from the disk (WP-33, SPEC 4 deletion, decisions.md #78).

A delete hides a record at once, but every store underneath only marks it as gone: LanceDB keeps the old file and
versions, Neo4j its freed space, its full-text index and its transaction log, SQLite its write-ahead log. `Purge`
rewrites those files soon after. The graph itself says when that is due: text was removed after the last purge
started. Nothing here changes a canonical record. Backups are the operator's own files and are never touched.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from datetime import datetime, timezone

from humanai.lifecycle import neo4j as neo4j_proc
from humanai.settings import Layout, Settings

log = logging.getLogger(__name__)
TEXT_STORE = ("databases", "{database}", "neostore.propertystore.db.strings")  # Neo4j's file of long texts

METHOD = 2  # raise it when a purge clears more than before: stores then get one more purge (2: WP-34)


class Purge:
    def __init__(self, s: Settings, layout: Layout, store, ledger, index: Callable[[], object]):
        self.s, self.layout, self.store, self.ledger, self.index = s, layout, store, ledger, index
        self.error: str | None = None

    def last(self) -> str | None:
        """Start time of the last purge that finished with the present method."""
        f = self.layout.purge_file
        st = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        return st["started_at"] if st.get("method", 1) == METHOD and st else None

    def pending_since(self) -> str | None:
        """When text was last removed, if no purge has started since; else None."""
        at = self.store.last_text_removal()
        return at if at and at > (self.last() or "") else None

    def status(self) -> dict:
        return {"last": self.last(), "pending_since": self.pending_since(), "error": self.error}

    def filler_bytes(self) -> int:
        """Enough to take over all free space of a small store. Capped, so the store cannot grow with every purge."""
        lo, hi = self.s.purge.filler_min_mb * 2**20, self.s.purge.filler_max_mb * 2**20
        f = neo4j_proc.resolve_paths(self.s, self.layout).data.joinpath(
            *(p.format(database=self.s.neo4j.database) for p in TEXT_STORE))
        return min(hi, max(lo, f.stat().st_size)) if f.exists() else hi

    def run(self) -> dict | None:
        """One purge if it is due. A failure is kept for `status` and raised; the next check tries again."""
        if not self.pending_since():
            return None
        from humanai.projector import PROJECTION_LOCK
        from humanai.vector import drop_old_generations
        started, t0 = datetime.now(timezone.utc).isoformat(), time.monotonic()
        try:
            with PROJECTION_LOCK:  # no index write in between
                self.index().purge()
                old = drop_old_generations(self.layout)
            self.ledger.drop_wal()
            if self.s.neo4j.mode == "owned":  # a user-managed Neo4j keeps its own files and log policy
                self.store.scrub(self.filler_bytes(), self.s.purge.settle_seconds)
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            raise
        self.error = None
        out = {"method": METHOD, "started_at": started, "seconds": round(time.monotonic() - t0, 2), "old_generations": len(old)}
        f = self.layout.purge_file
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
        os.replace(tmp, f)
        log.info("deleted text cleared from the stores in %.1f s", out["seconds"])
        return out
