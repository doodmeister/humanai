"""Selective forgetting and reconsolidation (SPEC 5.1).

Three operations stay distinct: activation (a retrieval-ranking quantity that decays and that recall refreshes),
archive (out of ordinary recall, history kept, still inspectable by id) and deletion (explicit, via capture.delete).
Policy is pure (`activation`, `decide`) and visible in settings `[retention]` before ingestion. Work runs in bounded
batches over memories, then raw-trace events, with a durable cursor in `data/retention.json`, so an interrupted run
resumes where it stopped; every commit goes through the capture door with an idempotency key and rechecks protection
in its own transaction. Derivative staleness on correction/deletion happens inside those canonical transactions
(graph store `_mark_stale`), not here.
"""
from __future__ import annotations

import json
import os
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from humanai.contracts import Lifecycle, MemoryKind, MemoryRecord
from humanai.settings import Layout, Settings

PHASES = ("memories", "events", "housekeeping")


def _last_useful(r: MemoryRecord) -> datetime:
    return max(r.event_time, r.recorded_time, r.access.last_access or r.event_time)


def activation(r: MemoryRecord, now: datetime, half_life_days: float) -> float:
    """0.5 ** (days since the latest of event time, recording time and last useful access / half-life). Recall
    refreshes it, and a backdated note does not start out old; it never changes confidence or truth
    (a low activation does not make an assertion false)."""
    anchor = _last_useful(r)
    return 0.5 ** (max(0.0, (now - anchor).total_seconds() / 86400) / half_life_days)


@dataclass
class Decision:
    id: str
    namespace: str
    kind: str
    action: str  # archive | keep | expire
    reason: str
    version: int | None = None
    activation: float | None = None


def decide(s: Settings, r: MemoryRecord, now: datetime, protections: list[str]) -> Decision:
    """The archive rule with its reason. Protections are reported first; explicit deletion is not decided here."""
    p = s.retention
    act = round(activation(r, now, p.episode_half_life_days), 4)

    def d(action: str, why: str) -> Decision:
        return Decision(str(r.id), r.namespace, r.kind.value, action, why, r.record_version, act)
    if protections:
        return d("keep", "protected: " + "; ".join(protections))
    if r.lifecycle != Lifecycle.active:
        return d("keep", f"lifecycle {r.lifecycle.value}: not in ordinary recall")
    if r.kind.value not in p.archive_kinds:
        return d("keep", f"{r.kind.value}: no age-based archive for this kind")
    if r.importance >= p.significant_importance:
        return d("keep", f"significant (importance {r.importance} >= {p.significant_importance})")
    if (r.kind != MemoryKind.working and r.importance >= p.saved_importance
            and r.provenance.source_type.startswith(tuple(p.saved_sources))):
        return d("keep", f"saved on purpose ({r.provenance.source_type}) and not rated low "
                         f"(importance {r.importance} >= {p.saved_importance})")
    if act >= p.archive_activation:
        return d("keep", f"activation {act} >= {p.archive_activation}")
    last = _last_useful(r).date().isoformat()
    return d("archive", f"activation {act} < {p.archive_activation} (last useful {last}, importance {r.importance}); "
                        "unpinned and unprotected")


class RetentionService:
    def __init__(self, s: Settings, layout: Layout, capture, clock: Callable[[], datetime] | None = None,
                 after_commit: Callable[[Decision], None] | None = None):
        self.s, self.layout, self.capture, self.store = s, layout, capture, capture.store
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.after_commit = after_commit  # test hook: crash injection between commits

    # ---------- durable state ----------

    def state(self) -> dict:
        f: Path = self.layout.retention_file
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}

    def _save(self, st: dict) -> None:
        f: Path = self.layout.retention_file
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(json.dumps(st, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, f)

    def status(self) -> dict:
        st = self.state()
        return {"policy": self.s.retention.model_dump(), "run": st.get("run"), "last_run": st.get("last_run")}

    # ---------- dry run ----------

    def dry_run(self, limit: int | None = None, namespace: str | None = None, days_ahead: float = 0) -> list[Decision]:
        """Every decision the policy would make now (or `days_ahead` from now if nothing is recalled until then),
        with reasons (optionally for one namespace); commits nothing
        and leaves the cursor alone. Raw-trace decisions cover the first event batch only."""
        out, after = [], ""
        now = self.clock() + timedelta(days=days_ahead)
        while limit is None or len(out) < limit:
            page = self.store.memory_page(after, self.s.retention.batch_size)
            if not page:
                break
            out += self._decide_page([r for r in page if namespace in (None, r.namespace)], now)
            after = str(page[-1].id)
        out += [d for d in self._event_decisions(self.store.event_page("", self.s.retention.batch_size), now)
                if namespace in (None, d.namespace)]
        return out[:limit] if limit else out

    def _decide_page(self, page: list[MemoryRecord], now: datetime) -> list[Decision]:
        if not page:
            return []
        by_ns: dict[str, list[str]] = defaultdict(list)
        for r in page:
            by_ns[r.namespace].append(str(r.id))
        prot: dict[str, list[str]] = {}
        for ns, ids in by_ns.items():
            prot.update(self.store.protections(ns, ids))
        return [decide(self.s, r, now, prot.get(str(r.id), [])) for r in page]

    def _event_decisions(self, events: list[dict], now: datetime) -> list[Decision]:
        cutoff = now - timedelta(days=self.s.retention.raw_trace_days)
        return [Decision(e["id"], e["namespace"], "event", "expire",
                         f"raw trace older than {self.s.retention.raw_trace_days:g} days (recorded {e['recorded_at'][:10]})")
                for e in events if e["has_text"] and datetime.fromisoformat(e["recorded_at"]) < cutoff]

    # ---------- incremental run ----------

    def run_batch(self) -> dict:
        """One bounded batch of the current run (a new run starts when none is in progress). Returns what it did."""
        from humanai.graph import NotFound, Protected, VersionConflict
        st = self.state()
        run = st.get("run") or {"id": uuid.uuid4().hex[:12], "phase": PHASES[0], "cursor": "",
                                "started_at": self.clock().isoformat(), "counts": {}}
        counts = run["counts"]
        done: list[dict] = []

        def commit(dec: Decision, fn) -> None:
            try:
                fn()
            except Protected as e:
                dec.action, dec.reason = "keep", "protected at commit: " + "; ".join(e.rules)
            except (VersionConflict, NotFound) as e:
                dec.action, dec.reason = "keep", f"changed since planned ({type(e).__name__}); next run decides"
            else:
                if self.after_commit:
                    self.after_commit(dec)
            counts[dec.action] = counts.get(dec.action, 0) + 1
            done.append(asdict(dec))

        if run["phase"] == "memories":
            page = self.store.memory_page(run["cursor"], self.s.retention.batch_size)
            for dec in self._decide_page(page, self.clock()):
                if dec.action == "archive":
                    commit(dec, lambda d=dec: self.capture.archive(d.namespace, d.id, d.version, d.reason,
                                                                   f"{run['id']}:{d.id}"))
                else:
                    counts["keep"] = counts.get("keep", 0) + 1
            run["cursor"] = str(page[-1].id) if page else ""
            if len(page) < self.s.retention.batch_size:
                run["phase"], run["cursor"] = "events", ""
        elif run["phase"] == "events":
            events = self.store.event_page(run["cursor"], self.s.retention.batch_size)
            for dec in self._event_decisions(events, self.clock()):
                commit(dec, lambda d=dec: self.capture.expire_trace(d.namespace, d.id, d.reason, f"{run['id']}:{d.id}"))
            run["cursor"] = events[-1]["id"] if events else ""
            if len(events) < self.s.retention.batch_size:
                run["phase"], run["cursor"] = "housekeeping", ""
        else:
            now = self.clock()
            counts["outbox_compacted"] = self.capture.compact_projection_log(
                now - timedelta(days=self.s.retention.raw_trace_days), self.s.retention.batch_size)
            counts["logs_removed"] = self._expire_logs(now)
            st["last_run"] = {**run, "finished_at": now.isoformat()}
            st["run"] = None
            self._save(st)
            return {"run": run["id"], "phase": "done", "decisions": [], "counts": counts}
        st["run"] = run
        st["last_batch"] = done
        self._save(st)
        return {"run": run["id"], "phase": run["phase"], "decisions": done, "counts": counts}

    def run_to_end(self) -> dict:
        """Finish the current run (or a new one) batch by batch; each batch is durable."""
        out, decisions = {}, []
        while True:
            out = self.run_batch()
            decisions += out["decisions"]
            if out["phase"] == "done":
                return {**out, "decisions": decisions}

    def _expire_logs(self, now: datetime) -> int:
        """Rotated diagnostic logs past their window; a file still open (Windows) is skipped, retried next run.
        `*.log` is a process's live log: a quiet one can be older than the window and must stay."""
        cutoff = (now - timedelta(days=self.s.retention.diagnostic_log_days)).timestamp()
        n = 0
        for f in self.layout.logs.rglob("*"):
            try:
                if f.suffix != ".log" and f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
                    n += 1
            except OSError:
                pass
        return n
