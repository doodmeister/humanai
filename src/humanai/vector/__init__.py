"""Derived vector index over embedded LanceDB (SPEC 4, 10). Never authoritative: rebuildable from Neo4j.

Layout: `<root>/data/vector/CURRENT` names the serving generation directory (`gen-0001`, ...); inside it
one table per embedding version. Rows are keyed `<record_id>:<chunk>` with typed filter columns. Chunks 0, 1, ... are
the text; -1, -2, ... are the questions saved with the record (WP-36), which only `search(questions=True)` compares.
An upsert is one LanceDB commit (`merge_insert` that also deletes the record's surplus chunks) and is
version-guarded: an older record_version never replaces a newer indexed one.
Search reports `exact` (flat scan) until an IVF_PQ index exists, then `ann`; rows written after the
index build are still found (LanceDB scans unindexed rows) and counted as `unindexed_rows`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import time
import uuid
import warnings
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import pyarrow as pa

from humanai.settings import Layout, Settings

log = logging.getLogger(__name__)
TIE = 1e-5  # cosine scores this close are equal (float32 rounding)
GEN_RE = re.compile(r"^gen-(\d{4,})$")


class VectorUnavailable(Exception):
    """Index unreadable (locked, corrupt, missing): maps to `degraded` (missing capability: semantic search)."""


@dataclass(frozen=True)
class Candidate:
    record_id: str
    record_version: int
    content_version: int
    chunk: int
    score: float  # cosine similarity
    namespace: str


@dataclass(frozen=True)
class SearchResult:
    candidates: list[Candidate]
    mode: str  # exact | ann
    unindexed_rows: int
    probed_fraction: float  # share of IVF partitions searched; 1.0 for exact (every vector compared)


@dataclass
class Health:
    healthy: bool
    detail: str
    rows: int = 0
    mode: str = "exact"
    unindexed_rows: int = 0
    generation: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def status(self) -> str:
        return "healthy" if self.healthy else "degraded"


def _lit(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _uuid(v) -> str:
    return str(uuid.UUID(str(v)))  # rejects anything that is not a UUID before it reaches a filter string


def schema(dim: int) -> pa.Schema:
    ts = pa.timestamp("us", tz="UTC")
    return pa.schema([
        ("row_id", pa.string()), ("record_id", pa.string()), ("chunk", pa.int32()),
        ("record_version", pa.int64()), ("content_version", pa.int64()), ("namespace", pa.string()),
        ("scope", pa.string()), ("kind", pa.string()), ("lifecycle", pa.string()),
        ("valid_from", ts), ("valid_to", ts), ("embedding_version", pa.string()), ("text", pa.string()),
        ("vector", pa.list_(pa.float32(), dim)),
    ])


def base_dir(layout: Layout) -> Path:
    return layout.vector


def current_generation(layout: Layout) -> str:
    p = base_dir(layout) / "CURRENT"
    return p.read_text(encoding="utf-8").strip() if p.exists() else "gen-0001"


def switch_generation(layout: Layout, gen: str) -> None:
    """Atomic pointer swap: readers see either the old or the new generation, never a mix."""
    p = base_dir(layout) / "CURRENT"
    tmp = p.with_name("CURRENT.tmp")
    tmp.write_text(gen, encoding="utf-8")
    os.replace(tmp, p)


def table_name(embedding_version: str) -> str:
    return "mem_" + hashlib.sha1(embedding_version.encode()).hexdigest()[:12]


class VectorIndex:
    def __init__(self, s: Settings, path: Path, embedding_version: str, dim: int, generation: str = ""):
        import lancedb

        self.s, self.path, self.embedding_version, self.dim = s, path, embedding_version, dim
        self.generation = generation or path.name
        self.name = table_name(embedding_version)
        self.error: str | None = None
        self.table = None
        try:
            path.mkdir(parents=True, exist_ok=True)
            db = lancedb.connect(path)
            try:
                self.table = db.open_table(self.name)
            except (FileNotFoundError, ValueError):
                self.table = db.create_table(self.name, schema=schema(dim), exist_ok=True)
            got = self.table.schema.field("vector").type
            if getattr(got, "list_size", dim) != dim:
                raise VectorUnavailable(f"table dim {got.list_size} != embedding dim {dim}")
        except Exception as e:  # locked, corrupt or unreadable: reported as degraded, never as healthy
            log.exception("vector index %s could not be opened", self.name)
            self.error = f"{type(e).__name__}: {e}"

    @classmethod
    def open_current(cls, s: Settings, layout: Layout, embedding_version: str, dim: int) -> VectorIndex:
        gen = current_generation(layout)
        return cls(s, base_dir(layout) / gen, embedding_version, dim, gen)

    def _t(self):
        if self.table is None:
            raise VectorUnavailable(self.error or "vector table not open")
        return self.table

    # ---------- writes (called by the projector / reindex only) ----------

    def indexed_versions(self, record_ids: Collection[str]) -> dict[str, int]:
        ids = [_uuid(r) for r in record_ids]
        if not ids:
            return {}
        rows = (self._t().search().where(f"record_id IN ({', '.join(map(_lit, ids))})")
                .select(["record_id", "record_version"]).limit(None).to_list())
        out: dict[str, int] = {}
        for r in rows:
            out[r["record_id"]] = max(out.get(r["record_id"], 0), r["record_version"])
        return out

    def upsert_many(self, items: list[tuple[str, int, list[dict]]]) -> dict[str, str]:
        """Replace all chunks of each (record_id, record_version, rows) in ONE commit.

        Version guard per record: returns record_id -> `written` | `stale` (indexed version >= given).
        """
        items = [(_uuid(r), v, rows) for r, v, rows in items]
        cur = self.indexed_versions([r for r, _, _ in items])
        out = {r: "stale" if cur.get(r) is not None and cur[r] >= v else "written" for r, v, _ in items}
        fresh = [(r, rows) for r, _, rows in items if out[r] == "written"]
        if fresh:
            data = pa.Table.from_pylist([row for _, rows in fresh for row in rows], schema=schema(self.dim))
            ids = ", ".join(_lit(r) for r, _ in fresh)
            (self._t().merge_insert("row_id").when_matched_update_all().when_not_matched_insert_all()
             .when_not_matched_by_source_delete(f"record_id IN ({ids})").execute(data))
        return out

    def upsert(self, record_id: str, record_version: int, rows: list[dict]) -> str:
        return self.upsert_many([(record_id, record_version, rows)])[_uuid(record_id)]

    def delete_many(self, record_ids: Collection[str]) -> int:
        ids = [_uuid(r) for r in record_ids]
        if not ids:
            return 0
        where = f"record_id IN ({', '.join(map(_lit, ids))})"
        n = self._t().count_rows(where)
        if n:
            self._t().delete(where)
        return n

    def delete(self, record_id: str) -> int:
        return self.delete_many([record_id])

    # ---------- reads ----------

    def _index_state(self) -> tuple[bool, int]:
        idx = [i for i in self._t().list_indices() if "vector" in i.columns]
        if not idx:
            return False, 0
        st = self._t().index_stats(idx[0].name)
        return True, int(getattr(st, "num_unindexed_rows", 0) or 0)

    def search(self, vector, namespace: str, scopes: Collection[str], limit: int,
               kinds: Collection[str] | None = None, lifecycles: Collection[str] | None = None,
               exact: bool = False, ids: Collection[str] | None = None, questions: bool = False) -> SearchResult:
        """Prefiltered cosine search, deduplicated to the best chunk per record. `ids` restricts it to those records;
        `questions` compares the saved questions instead of the text."""
        if ids is not None and not ids:
            return SearchResult([], "exact", 0, 1.0)
        where = [f"namespace = {_lit(namespace)}", f"scope IN ({', '.join(_lit(x) for x in scopes)})",
                 "chunk < 0" if questions else "chunk >= 0"]
        if ids is not None:
            where.append(f"record_id IN ({', '.join(_lit(_uuid(i)) for i in ids)})")
        if kinds:
            where.append(f"kind IN ({', '.join(_lit(k) for k in kinds)})")
        if lifecycles:
            where.append(f"lifecycle IN ({', '.join(_lit(k) for k in lifecycles)})")
        has_index, unindexed = self._index_state()
        q = (self._t().search(list(map(float, vector)), vector_column_name="vector").distance_type("cosine")
             .where(" AND ".join(where), prefilter=True).limit(limit * self.s.vector.overfetch)
             .select(["record_id", "record_version", "content_version", "chunk", "namespace", "_distance"]))
        ann = has_index and not exact and ids is None  # an id subset is small: compare all of it, miss none
        probes = min(self.s.vector.nprobes, self.ann_partitions() or self.s.vector.nprobes)
        if ann:
            q = q.nprobes(probes).refine_factor(self.s.vector.refine_factor)
        else:
            q = q.bypass_vector_index()
        best: dict[str, Candidate] = {}
        for r in q.to_list():
            c = Candidate(r["record_id"], r["record_version"], r["content_version"], r["chunk"],
                          1.0 - float(r["_distance"]), r["namespace"])
            if c.record_id not in best or c.score > best[c.record_id].score:
                best[c.record_id] = c
        ranked = sorted(best.values(), key=lambda c: -c.score)[:limit]
        frac = probes / self.ann_partitions() if ann and self.ann_partitions() else 1.0
        return SearchResult(ranked, "ann" if ann else "exact", unindexed if has_index else 0, frac)

    def _ann_meta(self) -> Path:
        return self.path / f"{self.name}.ann.json"

    def ann_partitions(self) -> int:
        """IVF partitions requested at build (LanceDB does not expose the trained count)."""
        if not hasattr(self, "_parts"):
            p = self._ann_meta()
            self._parts = json.loads(p.read_text(encoding="utf-8"))["partitions"] if p.exists() else 0
        return self._parts

    # ---------- maintenance ----------

    def maintain(self) -> str:
        """Bounded maintenance step: build the ANN index once there is enough data, else fold new rows in."""
        t = self._t()
        rows = t.count_rows()
        has_index, unindexed = self._index_state()
        if not has_index:
            if rows < self.s.vector.ann_min_rows:
                msg = f"exact: {rows} rows < ann_min_rows {self.s.vector.ann_min_rows}"
                if (frags := self.fragments()) > self.s.vector.compact_min_fragments:
                    t.optimize()  # every write appends a fragment; a flat scan pays per fragment
                    msg += f"; compacted {frags} fragments"
                return msg
            from lancedb.index import IvfPq
            parts = max(1, rows // self.s.vector.ann_rows_per_partition)
            t.create_index("vector", replace=True,  # new API: column first, then config (status.md R3)
                           config=IvfPq(distance_type="cosine", num_partitions=parts,
                                        num_sub_vectors=self.s.vector.ann_num_sub_vectors))
            self._ann_meta().write_text(json.dumps({"partitions": parts, "rows_at_build": rows}), encoding="utf-8")
            self._parts = parts
            return f"ann index built: IVF_PQ cosine, {parts} partitions over {rows} rows"
        if unindexed:
            t.optimize()
            return f"optimized: {unindexed} unindexed rows folded in"
        return "ann index current"

    def purge(self) -> None:
        """Rewrite the files without deleted rows and drop every older version (WP-33). A LanceDB delete only marks
        rows, and its routine clean-up keeps a file in which few rows are deleted. Call it under PROJECTION_LOCK
        (it removes files no version refers to, which must not be a write in progress)."""
        t = self._t()
        t.optimize(compaction_options={"materialize_deletions": True, "materialize_deletions_threshold": 0.0})
        time.sleep(self.s.vector.purge_drain_seconds)  # searches that began on the old files finish first
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="optimize\\(cleanup_older_than=0\\)")  # what the drain is for
            t.optimize(cleanup_older_than=timedelta(0), delete_unverified=True,
                       compaction_options={"materialize_deletions": True, "materialize_deletions_threshold": 0.0})

    def fragments(self) -> int:
        return int(self._t().stats()["fragment_stats"]["num_fragments"])

    def health(self) -> Health:
        if self.table is None:
            return Health(False, f"vector store unreadable: {self.error}", generation=self.generation)
        try:
            t = self.table
            rows = t.count_rows()
            # touch real data, not just the manifest: a flat probe query reads vectors from disk
            t.search([0.0] * self.dim, vector_column_name="vector").bypass_vector_index().limit(1).to_list()
            if rows:
                t.search().select(["record_id", "vector"]).limit(rows).to_arrow()
            has_index, unindexed = self._index_state()
            mode = "ann" if has_index else "exact"
            frags = self.fragments()
            return Health(True, f"{rows} rows, {mode} search" + (f", {unindexed} unindexed rows" if has_index else "")
                          + f", {frags} fragments", rows, mode, unindexed, self.generation, {"fragments": frags})
        except Exception as e:
            return Health(False, f"vector store unreadable: {type(e).__name__}: {e}", generation=self.generation)


# ---------- rows from canonical records ----------

def rows_for(rec, vectors, texts: list[str], embedding_version: str, questions: int = 0) -> list[dict]:
    """One row per text: the content's chunks, the last `questions` of them being the record's questions."""
    first = len(texts) - questions
    return [{"row_id": f"{rec.id}:{n}", "record_id": str(rec.id), "chunk": n, "record_version": rec.record_version,
             "content_version": rec.indexing.content_version, "namespace": rec.namespace, "scope": rec.scope.value,
             "kind": rec.kind.value, "lifecycle": rec.lifecycle.value, "valid_from": rec.valid_from,
             "valid_to": rec.valid_to, "embedding_version": embedding_version, "text": text,
             "vector": v.tolist()} for i, (text, v) in enumerate(zip(texts, vectors))
            for n in [i if i < first else first - 1 - i]]


# ---------- stale-candidate rejection (SPEC 4) ----------

@dataclass(frozen=True)
class Verified:
    accepted: list  # list[tuple[Candidate, MemoryRecord]]
    rejected: list  # list[tuple[Candidate, str]]


def reject_stale(store, namespace: str, scopes: Collection[str], candidates: Iterable[Candidate],
                 lifecycles: Collection[str] | None = None) -> Verified:
    """Expose a vector candidate only if canonical memory still has it, in scope, at the same version."""
    cands = list(candidates)
    canon = store.get_memories(namespace, scopes, [c.record_id for c in cands])
    ok, bad = [], []
    for c in cands:
        rec = canon.get(c.record_id)
        if rec is None:
            bad.append((c, "absent from canonical store or out of scope"))
        elif rec.record_version != c.record_version or rec.indexing.content_version != c.content_version:
            bad.append((c, f"stale: indexed v{c.record_version}, canonical v{rec.record_version}"))
        elif lifecycles is not None and rec.lifecycle.value not in lifecycles:
            bad.append((c, f"lifecycle {rec.lifecycle.value} not allowed"))
        else:
            ok.append((c, rec))
    return Verified(ok, bad)


# ---------- reindex: build a new generation, validate, then switch ----------

class ReindexFailed(Exception):
    pass


def next_generation(layout: Layout) -> str:
    nums = [int(m[1]) for p in base_dir(layout).glob("gen-*") if (m := GEN_RE.match(p.name))]
    return f"gen-{max(nums + [int(GEN_RE.match(current_generation(layout))[1])]) + 1:04d}"


def validate(index: VectorIndex, expected: dict[str, tuple[int, str]], embedder, samples: list) -> list[str]:
    """expected: record_id -> (record_version, namespace); samples: canonical records to self-retrieve."""
    problems = []
    h = index.health()
    if not h.healthy:
        return [h.detail]
    got = index.indexed_versions(expected) if expected else {}
    missing = [r for r in expected if r not in got]
    wrong = [r for r, (v, _) in expected.items() if r in got and got[r] != v]
    indexed = {r["record_id"] for r in index._t().search().select(["record_id"]).limit(None).to_list()}
    extra = indexed - set(expected)
    if missing:
        problems.append(f"{len(missing)} canonical records missing from the new index")
    if wrong:
        problems.append(f"{len(wrong)} records at the wrong version")
    if extra:
        problems.append(f"{len(extra)} rows for records absent from canonical memory")
    for rec in samples:
        vec = embedder.embed([rec.content[:index.s.embedding.chunk_chars]])[0]
        top = index.search(vec, rec.namespace, [rec.scope.value], 1, exact=True).candidates
        own = index.search(vec, rec.namespace, [rec.scope.value], 1, exact=True, ids=[str(rec.id)]).candidates
        if not own or own[0].score < top[0].score - TIE:  # another memory with the same text may come first
            problems.append(f"self-retrieval failed for {rec.id}")
    return problems


def drop_old_generations(layout: Layout) -> list[str]:
    """Remove every generation but the one served: a reindex keeps the previous one, deleted text included (WP-33)."""
    cur, gone = current_generation(layout), []
    for p in sorted(base_dir(layout).glob("gen-*")):
        if p.name != cur:
            shutil.rmtree(p)
            gone.append(p.name)
    return gone


def reindex(s: Settings, layout: Layout, store, embedder, say=print) -> str:
    """Rebuild from canonical memory into a new directory; switch only after validation passes.

    Run it under PROJECTION_LOCK (the projector holds it per pass) so no outbox event is acked against
    the old generation while the new one is built; unacked events are applied to the new one after.
    """
    from humanai.projector import PROJECTION_LOCK, build_rows

    with PROJECTION_LOCK:
        old = current_generation(layout)
        gen = next_generation(layout)
        path = base_dir(layout) / gen
        say(f"reindex: building {gen} (serving {old})")
        try:
            idx = VectorIndex(s, path, embedder.version, embedder.dim, gen)
            if idx.error:
                raise ReindexFailed(idx.error)
            expected: dict[str, tuple[int, str]] = {}
            samples, batch = [], []
            for rec in store.iter_memories(s.projector.batch_size):
                batch.append((str(rec.id), rec.record_version, build_rows(s, rec, embedder)))
                expected[str(rec.id)] = (rec.record_version, rec.namespace)
                if len(samples) < s.vector.validate_samples:
                    samples.append(rec)
                if len(batch) >= s.projector.batch_size:
                    idx.upsert_many(batch)
                    batch = []
            idx.upsert_many(batch)
            say(f"reindex: {len(expected)} records; {idx.maintain()}")
            problems = validate(idx, expected, embedder, samples)
            if problems:
                raise ReindexFailed("; ".join(problems))
        except Exception as e:
            shutil.rmtree(path, ignore_errors=True)
            raise ReindexFailed(f"{gen} discarded, still serving {old}: {e}") from None
        switch_generation(layout, gen)
        keep = {gen, old} if s.vector.keep_generations >= 2 else {gen}
        for p in base_dir(layout).glob("gen-*"):
            if p.name not in keep:
                shutil.rmtree(p, ignore_errors=True)
        say(f"reindex: switched to {gen}")
        return gen
