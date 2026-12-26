"""Operational ledger in SQLite (SPEC 3, 4, 7.5): tasks, leases, heartbeats, retries, budget reservations,
execution receipts, act results and the egress audit. Not a belief store: canonical memory lives in Neo4j.

A task that finishes commits its receipt and final state in ONE local transaction; publishing its episode to
Neo4j happens after that and is tracked separately (`publication`), so "execution finished" and "memory
publication pending" are distinct and a restart can finish the publication idempotently.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from humanai.contracts import ActResult, PublicationState, Receipt, TaskState

ACTIVE = (TaskState.leased, TaskState.running)
WAITING = (TaskState.waiting, TaskState.waiting_for_approval, TaskState.waiting_for_input)
TERMINAL = (TaskState.succeeded, TaskState.failed, TaskState.cancelled, TaskState.interrupted)
DAY = 86400.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, dedup_key TEXT UNIQUE, namespace TEXT NOT NULL, origin TEXT NOT NULL,
  stimulus TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL, publication TEXT NOT NULL,
  publish TEXT, episode_id TEXT, idempotent INTEGER NOT NULL, lease_owner TEXT, lease_expires REAL,
  attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL, not_before REAL NOT NULL DEFAULT 0,
  cancel_requested INTEGER NOT NULL DEFAULT 0, summary TEXT, selection TEXT, created_at REAL NOT NULL,
  updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state, origin, not_before);
CREATE TABLE IF NOT EXISTS acts(id TEXT PRIMARY KEY, task_id TEXT NOT NULL, act TEXT NOT NULL, status TEXT NOT NULL,
  body TEXT NOT NULL, critic TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS receipts(id TEXT PRIMARY KEY, task_id TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL,
  exit_status INTEGER, output_hash TEXT, body TEXT NOT NULL, recorded_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reservations(id TEXT PRIMARY KEY, task_id TEXT, origin TEXT NOT NULL, purpose TEXT NOT NULL,
  tokens INTEGER NOT NULL, actual INTEGER, state TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS egress(id TEXT PRIMARY KEY, at REAL NOT NULL, task_id TEXT, origin TEXT NOT NULL,
  provider TEXT NOT NULL, model TEXT NOT NULL, purpose TEXT NOT NULL, memory_ids TEXT NOT NULL,
  source_ids TEXT NOT NULL, tokens INTEGER NOT NULL, outcome TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS extraction_previews(event_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, task_id TEXT,
  dropped TEXT NOT NULL, stored_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS extraction_candidates(id TEXT PRIMARY KEY, event_id TEXT NOT NULL, namespace TEXT NOT NULL,
  n INTEGER NOT NULL, body TEXT, disposition TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS extraction_candidates_event ON extraction_candidates(event_id, n);
"""


class LedgerError(Exception):
    pass


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for k in ("stimulus", "payload", "publish", "selection"):
        if d.get(k):
            d[k] = json.loads(d[k])
    return d


class Ledger:
    """One connection, serialized by a lock (the daemon is the only writer process; doctor may purge its own
    namespace). WAL keeps readers from blocking the writer."""

    def __init__(self, path: Path | str, clock=time.time):
        self.clock = clock
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")  # a committed receipt survives power loss
        self.db.execute("PRAGMA secure_delete=ON")  # WP-33: cleared previews are overwritten, not left in free pages
        self.db.executescript(SCHEMA)
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def drop_wal(self) -> None:
        """WP-33: move the write-ahead log into the database and empty it; it repeats rows changed since."""
        with self._lock:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    @contextmanager
    def tx(self):
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def _q(self, sql: str, *a) -> list[sqlite3.Row]:
        with self._lock:
            return self.db.execute(sql, a).fetchall()

    # ---------- tasks ----------

    def submit(self, namespace: str, origin: str, stimulus: dict, payload: dict, *, dedup_key: str | None = None,
               idempotent: bool = True, max_attempts: int = 1, state: TaskState = TaskState.queued,
               task_id: str | None = None, not_before: float = 0.0) -> tuple[dict, bool]:
        """Stable ids + deduplication: the same dedup_key returns the existing task (created=False)."""
        now = self.clock()
        with self.tx() as db:
            if dedup_key and (old := db.execute("SELECT * FROM tasks WHERE dedup_key=?", (dedup_key,)).fetchone()):
                return _row(old), False
            tid = task_id or str(uuid.uuid4())
            db.execute("INSERT INTO tasks(id,dedup_key,namespace,origin,stimulus,payload,state,publication,idempotent,"
                       "max_attempts,not_before,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (tid, dedup_key, namespace, origin, json.dumps(stimulus), json.dumps(payload), state.value,
                        PublicationState.not_applicable.value, int(idempotent), max_attempts, not_before, now, now))
            return _row(db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()), True

    def record_outcome(self, namespace: str, stimulus: dict, state: TaskState, summary: str, rc: Receipt,
                       publish: dict, dedup_key: str) -> tuple[dict, bool]:
        """An externally finished run (outcome_record): task, receipt and publication intent in one transaction;
        the same idempotency key returns the original (created=False)."""
        now = self.clock()
        with self.tx() as db:
            if old := db.execute("SELECT * FROM tasks WHERE dedup_key=?", (dedup_key,)).fetchone():
                return _row(old), False
            tid = str(uuid.uuid4())
            db.execute("INSERT INTO tasks(id,dedup_key,namespace,origin,stimulus,payload,state,publication,publish,"
                       "idempotent,max_attempts,summary,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (tid, dedup_key, namespace, "outcome", json.dumps(stimulus), "{}", state.value,
                        PublicationState.pending.value, json.dumps(publish), 1, 1, summary, now, now))
            self._insert_receipt(db, tid, rc, {"reported": True})
            return _row(db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()), True

    def get(self, task_id: str) -> dict | None:
        r = self._q("SELECT * FROM tasks WHERE id=?", task_id)
        return _row(r[0]) if r else None

    def find(self, dedup_key: str) -> dict | None:
        r = self._q("SELECT * FROM tasks WHERE dedup_key=?", dedup_key)
        return _row(r[0]) if r else None

    def queued(self, origin: str, limit: int = 50) -> list[dict]:
        return [_row(r) for r in self._q(
            "SELECT * FROM tasks WHERE state='queued' AND origin=? AND not_before<=? AND cancel_requested=0 "
            "ORDER BY created_at LIMIT ?", origin, self.clock(), limit)]

    def lease(self, task_id: str, owner: str, lease_seconds: float, selection: dict | None = None) -> dict | None:
        """queued -> leased, one attempt consumed. None if not leasable (taken, cancelled, not due).
        `selection` records why it was chosen (scoring contributions, policy version)."""
        now = self.clock()
        with self.tx() as db:
            n = db.execute("UPDATE tasks SET state='leased', lease_owner=?, lease_expires=?, attempts=attempts+1, "
                           "selection=COALESCE(?, selection), updated_at=? WHERE id=? AND state='queued' AND "
                           "cancel_requested=0 AND not_before<=?",
                           (owner, now + lease_seconds, json.dumps(selection) if selection else None, now, task_id,
                            now)).rowcount
            return _row(db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()) if n else None

    def heartbeat(self, task_id: str, owner: str, lease_seconds: float, state: TaskState = TaskState.running) -> bool:
        now = self.clock()
        with self.tx() as db:
            return bool(db.execute("UPDATE tasks SET state=?, lease_expires=?, updated_at=? WHERE id=? AND lease_owner=? "
                                   "AND state IN ('leased','running')",
                                   (state.value, now + lease_seconds, now, task_id, owner)).rowcount)

    def _release(self, task_id: str, owner: str, sets: str, args: tuple) -> bool:
        with self.tx() as db:
            return bool(db.execute(f"UPDATE tasks SET {sets}, lease_owner=NULL, lease_expires=NULL, updated_at=? "
                                   "WHERE id=? AND lease_owner=? AND state IN ('leased','running')",
                                   (*args, self.clock(), task_id, owner)).rowcount)

    def complete(self, task_id: str, owner: str, state: TaskState, summary: str, receipt: Receipt | None = None,
                 publish: dict | None = None) -> bool:
        """Final state + receipt + publication intent in one local transaction."""
        if state not in (*TERMINAL, *WAITING):
            raise LedgerError(f"complete() needs a terminal or waiting state, not {state}")
        now = self.clock()
        with self.tx() as db:
            if publish:
                db.execute("UPDATE tasks SET publication='pending', publish=? WHERE id=?", (json.dumps(publish), task_id))
            n = db.execute("UPDATE tasks SET state=?, summary=?, lease_owner=NULL, lease_expires=NULL, updated_at=? "
                           "WHERE id=? AND lease_owner=? AND state IN ('leased','running')",
                           (state.value, summary, now, task_id, owner)).rowcount
            if n and receipt is not None:
                self._insert_receipt(db, task_id, receipt, {})
            return bool(n)

    def requeue(self, task_id: str, owner: str, not_before: float, summary: str, refund_attempt: bool) -> bool:
        """Back to queued: a retry with backoff, a deferral or a preemption (the last two refund the attempt)."""
        return self._release(task_id, owner, "state='queued', not_before=?, summary=?" +
                             (", attempts=attempts-1" if refund_attempt else ""), (not_before, summary))

    def request_cancel(self, task_id: str) -> TaskState | None:
        """Queued/waiting -> cancelled now; leased/running -> flagged (the cycle stops at its next boundary).
        Terminal tasks keep their state: cancellation never erases completed side effects."""
        now = self.clock()
        with self.tx() as db:
            r = db.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()
            if r is None:
                return None
            st = TaskState(r["state"])
            if st == TaskState.queued or st in WAITING:
                db.execute("UPDATE tasks SET state='cancelled', cancel_requested=1, summary='cancelled before it ran', "
                           "updated_at=? WHERE id=?", (now, task_id))
                return TaskState.cancelled
            if st in ACTIVE:
                db.execute("UPDATE tasks SET cancel_requested=1, updated_at=? WHERE id=?", (now, task_id))
            return st

    def wake(self, task_id: str) -> bool:
        """A waiting task whose blocker was resolved (a human decision, an expiry) goes back to the queue."""
        with self.tx() as db:
            n = db.execute("UPDATE tasks SET state='queued', not_before=?, updated_at=? WHERE id=? AND state IN "
                           "(?,?,?)", (self.clock(), self.clock(), task_id, *[w.value for w in WAITING])).rowcount
        return n == 1

    def cancel_requested(self, task_id: str) -> bool:
        r = self._q("SELECT cancel_requested FROM tasks WHERE id=?", task_id)
        return bool(r and r[0][0])

    def reconcile_after_restart(self, owner: str) -> list[dict]:
        """Tasks leased by a previous process (or an expired lease) were cut off mid-cycle. Their side effects are
        unknown: idempotent ones go back to the queue, non-idempotent ones become `interrupted` (uncertain) and are
        never blindly re-run. A task that committed its receipt is already terminal and is not touched here."""
        now = self.clock()
        out = []
        with self.tx() as db:
            rows = db.execute("SELECT * FROM tasks WHERE state IN ('leased','running') AND "
                              "(lease_owner IS NULL OR lease_owner<>? OR lease_expires<?)", (owner, now)).fetchall()
            for r in rows:
                done = db.execute("SELECT group_concat(id) FROM receipts WHERE task_id=? AND kind IN "
                                  "('tool_run','provider_run')", (r["id"],)).fetchone()[0]
                retry = (r["idempotent"] and r["attempts"] < r["max_attempts"] and not r["cancel_requested"]
                         and not done)
                st, why = ((TaskState.queued, "requeued after restart: idempotent, lease orphaned") if retry else
                           (TaskState.interrupted, f"execution finished (receipt {done}) but the cycle was cut off "
                            "before it completed; not re-run" + ("; publication pending" if r["publication"] ==
                                                                 "pending" else "")) if done else
                           (TaskState.cancelled, "cancelled; the cycle was cut off before finishing")
                           if r["cancel_requested"] else
                           (TaskState.interrupted, "interrupted/uncertain: cut off before its receipt was committed; "
                            "side effects unknown, not re-run (reconcile before retrying)"))
                db.execute("UPDATE tasks SET state=?, summary=?, lease_owner=NULL, lease_expires=NULL, updated_at=? "
                           "WHERE id=?", (st.value, why, now, r["id"]))
                out.append({"task_id": r["id"], "from": r["state"], "to": st.value, "why": why})
        return out

    def pending_publications(self, limit: int = 50) -> list[dict]:
        return [_row(r) for r in self._q("SELECT * FROM tasks WHERE publication='pending' ORDER BY updated_at LIMIT ?",
                                         limit)]

    def mark_published(self, task_id: str, episode_id: str | None, ok: bool = True, detail: str | None = None) -> None:
        with self.tx() as db:
            db.execute("UPDATE tasks SET publication=?, episode_id=?, summary=COALESCE(?, summary), updated_at=? "
                       "WHERE id=? AND publication='pending'",
                       ((PublicationState.published if ok else PublicationState.failed).value, episode_id, detail,
                        self.clock(), task_id))

    def published(self, per_scope: int) -> dict[tuple[str, str], tuple[int, list[str]]]:
        """WP-16: published outcome episodes per (namespace, scope): (count, newest `per_scope` episode ids)."""
        out = {}
        for ns, sc, n in self._q("SELECT namespace, json_extract(publish, '$.scope'), count(*) FROM tasks WHERE "
                                 "publication='published' AND episode_id IS NOT NULL GROUP BY 1, 2"):
            ids = [r[0] for r in self._q("SELECT episode_id FROM tasks WHERE publication='published' AND episode_id IS "
                                         "NOT NULL AND namespace=? AND json_extract(publish, '$.scope')=? ORDER BY "
                                         "updated_at DESC LIMIT ?", ns, sc, per_scope)]
            out[(ns, sc)] = (n, ids)
        return out

    TASK_FILTERS = {"all": "1=1", "conversation": "json_extract(stimulus, '$.kind') = 'user_turn'",
                    "reflection": "json_extract(payload, '$.idle_unit') IS NOT NULL", "outcome": "origin = 'outcome'",
                    "open": "state NOT IN ('succeeded','failed','cancelled','interrupted')"}

    def recent(self, namespace: str, which: str, limit: int) -> list[dict]:
        """Inspection (WP-18): one namespace's most recently updated tasks, filtered by a named view."""
        return [_row(r) for r in self._q(f"SELECT * FROM tasks WHERE namespace=? AND {self.TASK_FILTERS[which]} "
                                         "ORDER BY updated_at DESC, rowid DESC LIMIT ?", namespace, limit)]

    def counts(self) -> dict[str, int]:
        c = {r[0]: r[1] for r in self._q("SELECT state, count(*) FROM tasks GROUP BY state")}
        c["publication_pending"] = self._q("SELECT count(*) FROM tasks WHERE publication='pending'")[0][0]
        c["queued_due"] = self._q("SELECT count(*) FROM tasks WHERE state='queued' AND not_before<=? AND "
                                  "cancel_requested=0", self.clock())[0][0]
        return c

    def recent_outcomes(self, n: int) -> tuple[int, int]:
        """(not succeeded, total) over the n most recently finished tasks: the measured error rate."""
        rows = self._q("SELECT state FROM tasks WHERE state IN ('succeeded','failed','interrupted') "
                       "ORDER BY updated_at DESC LIMIT ?", n)
        return sum(r[0] != "succeeded" for r in rows), len(rows)

    # ---------- acts and receipts ----------

    def add_act(self, task_id: str, r: ActResult, critic: dict | None = None, publish: dict | None = None) -> None:
        """The act, its receipt and (for a side effect) the publication intent commit together: after this, a crash
        can no longer lose the fact that execution finished, and the episode is published on restart."""
        with self.tx() as db:
            db.execute("INSERT INTO acts(id,task_id,act,status,body,critic,created_at) VALUES(?,?,?,?,?,?,?)",
                       (str(r.id), task_id, r.act.value, r.status.value, r.model_dump_json(),
                        json.dumps(critic) if critic else None, self.clock()))
            if r.receipt is not None:
                self._insert_receipt(db, task_id, r.receipt, {"act_result_id": str(r.id)})
            if publish:
                db.execute("UPDATE tasks SET publication='pending', publish=?, updated_at=? WHERE id=?",
                           (json.dumps(publish), self.clock(), task_id))

    def acts(self, task_id: str) -> list[dict]:
        return [{"result": ActResult.model_validate_json(r["body"]), "critic": json.loads(r["critic"] or "null")}
                for r in self._q("SELECT body, critic FROM acts WHERE task_id=? ORDER BY created_at, rowid", task_id)]

    def _insert_receipt(self, db, task_id: str, rc: Receipt, body: dict) -> None:
        db.execute("INSERT OR IGNORE INTO receipts(id,task_id,kind,ref,exit_status,output_hash,body,recorded_at) "
                   "VALUES(?,?,?,?,?,?,?,?)", (rc.id, task_id, rc.kind.value, rc.ref, rc.exit_status, rc.output_hash,
                                               json.dumps({**body, "receipt": rc.model_dump(mode="json")}),
                                               self.clock()))

    def receipts(self, task_id: str) -> list[Receipt]:
        return [Receipt.model_validate(json.loads(r[0])["receipt"])
                for r in self._q("SELECT body FROM receipts WHERE task_id=? ORDER BY recorded_at, rowid", task_id)]

    # ---------- budget reservations and the egress audit ----------

    def reserve(self, task_id: str | None, origin: str, purpose: str, tokens: int) -> str:
        rid = str(uuid.uuid4())
        with self.tx() as db:
            db.execute("INSERT INTO reservations(id,task_id,origin,purpose,tokens,state,at) VALUES(?,?,?,?,?,?,?)",
                       (rid, task_id, origin, purpose, tokens, "reserved", self.clock()))
        return rid

    def settle(self, rid: str, actual: int | None) -> None:
        """Reconcile actual use; unknown usage (None) keeps the full reservation (conservative)."""
        with self.tx() as db:
            db.execute("UPDATE reservations SET actual=?, state=? WHERE id=?",
                       (actual, "reconciled" if actual is not None else "unknown_usage", rid))

    def tokens_used(self, origin: str, window: float = DAY) -> int:
        return self._q("SELECT COALESCE(SUM(COALESCE(actual, tokens)), 0) FROM reservations WHERE origin=? AND at>?",
                       origin, self.clock() - window)[0][0]

    def audit_egress(self, *, task_id: str | None, origin: str, provider: str, model: str, purpose: str,
                     memory_ids: list[str], source_ids: list[str], tokens: int, outcome: str) -> str:
        eid = str(uuid.uuid4())
        with self.tx() as db:
            db.execute("INSERT INTO egress(id,at,task_id,origin,provider,model,purpose,memory_ids,source_ids,tokens,"
                       "outcome) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (eid, self.clock(), task_id, origin, provider, model, purpose, json.dumps(memory_ids),
                        json.dumps(source_ids), tokens, outcome))
        return eid

    def egress_log(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM egress ORDER BY at DESC, rowid DESC LIMIT ?", limit)]

    def last_egress(self, origin: str) -> float | None:
        return self._q("SELECT MAX(at) FROM egress WHERE origin=? AND outcome='sent'", origin)[0][0]

    # ---------- WP-20 extraction previews (review state; candidate text is copied note text) ----------

    def store_preview(self, namespace: str, event_id: str, task_id: str | None, candidates: list[dict],
                      dropped: list[dict]) -> bool:
        """Preview and its candidates in one transaction; the first stored preview wins (False = one existed)."""
        now = self.clock()
        with self.tx() as db:
            if db.execute("SELECT 1 FROM extraction_previews WHERE event_id=?", (event_id,)).fetchone():
                return False
            db.execute("INSERT INTO extraction_previews(event_id,namespace,task_id,dropped,stored_at) VALUES(?,?,?,?,?)",
                       (event_id, namespace, task_id, json.dumps(dropped), now))
            db.executemany("INSERT INTO extraction_candidates(id,event_id,namespace,n,body,disposition,updated_at) "
                           "VALUES(?,?,?,?,?,?,?)", [(c["id"], event_id, namespace, c["n"], json.dumps(c),
                                                      c["disposition"], now) for c in candidates])
        return True

    def preview(self, namespace: str, event_id: str) -> dict | None:
        p = self._q("SELECT * FROM extraction_previews WHERE event_id=? AND namespace=?", event_id, namespace)
        if not p:
            return None
        rows = self._q("SELECT * FROM extraction_candidates WHERE event_id=? ORDER BY n", event_id)
        return {"event_id": event_id, "task_id": p[0]["task_id"], "stored_at": p[0]["stored_at"],
                "dropped": json.loads(p[0]["dropped"]),
                "candidates": [{**json.loads(r["body"]), "disposition": r["disposition"]} if r["body"] else
                               {"id": r["id"], "n": r["n"], "disposition": r["disposition"]} for r in rows]}

    def set_disposition(self, namespace: str, candidate_id: str, disposition: str,
                        memory_id: str | None = None) -> None:
        with self.tx() as db:
            r = db.execute("SELECT body FROM extraction_candidates WHERE id=? AND namespace=?",
                           (candidate_id, namespace)).fetchone()
            body = {**json.loads(r["body"]), "disposition": disposition, "memory_id": memory_id}
            db.execute("UPDATE extraction_candidates SET disposition=?, body=?, updated_at=? WHERE id=?",
                       (disposition, json.dumps(body), self.clock(), candidate_id))

    def scrub_preview(self, namespace: str, event_id: str) -> int:
        """The source is gone: replace candidate bodies with content-free ones (ids, disposition, memory id kept for
        audit). Returns how many bodies still held text."""
        with self.tx() as db:
            rows = db.execute("SELECT id, n, body FROM extraction_candidates WHERE event_id=? AND namespace=? "
                              "AND body LIKE '%\"statement\"%'", (event_id, namespace)).fetchall()
            db.executemany("UPDATE extraction_candidates SET body=?, updated_at=? WHERE id=?", [
                (json.dumps({"id": r["id"], "event_id": event_id, "n": r["n"],
                             "memory_id": json.loads(r["body"]).get("memory_id"), "source_unavailable": True}),
                 self.clock(), r["id"]) for r in rows])
        return len(rows)

    def previews_with_text(self, limit: int) -> list[dict]:
        """(namespace, event_id) of previews whose candidates still hold copied note text (retention sweep)."""
        return [dict(r) for r in self._q("SELECT DISTINCT namespace, event_id FROM extraction_candidates "
                                         "WHERE body LIKE '%\"statement\"%' LIMIT ?", limit)]

    # ---------- doctor ----------

    def purge_namespace(self, namespace: str) -> int:
        with self.tx() as db:
            ids = [r[0] for r in db.execute("SELECT id FROM tasks WHERE namespace=?", (namespace,))]
            for t in ("acts", "receipts", "reservations", "egress"):
                db.executemany(f"DELETE FROM {t} WHERE task_id=?", [(i,) for i in ids])
            db.execute("DELETE FROM tasks WHERE namespace=?", (namespace,))
            db.execute("DELETE FROM extraction_candidates WHERE namespace=?", (namespace,))
            db.execute("DELETE FROM extraction_previews WHERE namespace=?", (namespace,))
        return len(ids)

    def namespace_rows(self, namespace: str) -> int:
        return self._q("SELECT count(*) FROM tasks WHERE namespace=?", namespace)[0][0]
