"""Outbox projector (SPEC 4): canonical Neo4j changes -> derived LanceDB rows.

Each pass reads pending outbox events, collapses them per record, and applies the LATEST canonical
state (absent -> delete rows; newer than indexed -> embed + upsert; otherwise nothing). That makes
duplicate, out-of-order and replayed events converge, and an old event can never overwrite a newer
indexed version. A pass's vector changes are committed first, then its events are acked; a crash in
between re-delivers them and the version guard turns the replay into a no-op.
"""
from __future__ import annotations

import logging
import threading
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from humanai.contracts import Scope
from humanai.embedding import chunks
from humanai.graph import GraphStore
from humanai.settings import Settings
from humanai.vector import VectorIndex, rows_for

log = logging.getLogger(__name__)
PROJECTION_LOCK = threading.Lock()  # one projection pass or reindex at a time per process
ALL_SCOPES = [x.value for x in Scope]


@dataclass
class PassStats:
    events: int = 0
    written: int = 0
    deleted_rows: int = 0
    unchanged: int = 0
    ignored: int = 0  # non-memory events (goals are not indexed)
    acked: int = 0
    truncated: int = 0  # records whose content exceeded max_chunks
    failed: dict[str, str] = field(default_factory=dict)  # record_id -> error; left unacked, retried next pass


def _parts(s: Settings, rec) -> tuple[list[str], bool]:
    text = rec.content if rec.content.strip() else (rec.summary or "")
    return chunks(text, s.embedding.chunk_chars, s.embedding.chunk_overlap_chars, s.embedding.max_chunks)


def build_rows(s: Settings, rec, embedder) -> list[dict]:
    parts, _ = _parts(s, rec)
    return rows_for(rec, embedder.embed(parts), parts, embedder.version)


def project_once(s: Settings, store: GraphStore, index: VectorIndex, embedder,
                 after_vector_write: Callable[[], None] | None = None) -> PassStats:
    """One bounded pass over at most `projector.batch_size` events. GraphUnavailable propagates unacked."""
    st = PassStats()
    with PROJECTION_LOCK:
        events = store.pending_outbox(s.projector.batch_size)
        st.events = len(events)
        by_record: dict[tuple[str, str, str], list[int]] = defaultdict(list)
        for e in events:
            by_record[(e.record_type, e.namespace, e.record_id)].append(e.seq)
        ack: list[int] = []
        by_ns: dict[str, list[str]] = defaultdict(list)
        for (rtype, ns, rid), seqs in by_record.items():
            if rtype == "memory":
                by_ns[ns].append(rid)
            else:
                st.ignored += len(seqs)
                ack += seqs
        upserts, deletes, done = [], [], []
        for ns, rids in by_ns.items():
            canon = store.get_memories(ns, ALL_SCOPES, rids)  # latest canonical state, whatever the event said
            # foreground captures index at once: do not embed again what is already indexed at this version
            have = index.indexed_versions([r for r in rids if r in canon])
            for rid in rids:
                rec = canon.get(rid)
                try:
                    if rec is None:
                        deletes.append(rid)
                    elif have.get(str(rec.id), 0) >= rec.record_version:
                        st.unchanged += 1
                    else:
                        parts, cut = _parts(s, rec)
                        upserts.append((rid, rec.record_version, rows_for(rec, embedder.embed(parts), parts,
                                                                          embedder.version)))
                        st.truncated += cut
                    done.append((ns, rid))
                except Exception as e:  # ponytail: no attempt counter; a poison record retries every pass
                    log.exception("projection: memory %s could not be embedded; retried next pass", rid)
                    st.failed[rid] = f"{type(e).__name__}: {e}"
        try:
            st.deleted_rows = index.delete_many(deletes)
            result = index.upsert_many(upserts)
        except Exception as e:  # nothing acked: the whole pass is retried
            log.exception("projection: vector write failed for %d records; retried next pass", len(done))
            for _, rid in done:
                st.failed[rid] = f"vector write failed: {type(e).__name__}: {e}"
            done = []
            result = {}
        st.written = sum(v == "written" for v in result.values())
        st.unchanged += sum(v == "stale" for v in result.values())
        if after_vector_write:
            after_vector_write()
        for ns, rid in done:
            ack += by_record[("memory", ns, rid)]
        if ack:
            st.acked = store.ack_outbox(ack)
    return st
