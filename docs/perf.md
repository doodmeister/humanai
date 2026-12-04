# Performance report (SPEC 10, WP-19)

Measured 2026-12-04 on the reference machine below by `scripts/perf.py`. Raw results:
- `docs/perf.json` (10,000 and 100,000 memories, plus the ANN-vs-exact comparison);
- `docs/perf-10k-remember.json` (10,000 memories written one by one through `remember`, before the incident fixes
  below).

Commands (Windows PowerShell, workspace root):

```powershell
uv run python scripts/perf.py --memories 10000 100000 --import-above 117 --out docs/perf.json
uv run python scripts/perf.py --out docs/perf.json --ann-vs-exact "<work dir>\gate root ü"   # same queries, ANN vs exact
uv run python scripts/perf.py --memories 10000 --out docs/perf-10k-remember.json             # per-record write path
```

## What was measured, and how

- **Install.** An isolated install made exactly like the gate's: this machine's configuration and the normal
  `install` + `start` path, with only paths, ports and the download cache overridden. Shipping defaults
  everywhere: semantic memory, graph expansion, provenance, cognitive controller.
- **Data.** The labeled fixture corpus (117 memories, 3 namespaces) plus synthetic project facts placed in the
  same namespaces and scopes, so the labeled queries are answered among them. The synthetic facts come from 12
  templates with unique entity names and a varied filler sentence (lengths 35-436 characters, median 128), embedded
  at 384 dimensions with MiniLM. All are written through the capture door:
  - in the main run, the 117 fixture memories by `remember`, the rest by `CaptureService.import_namespace` (the
    import door, batches of 1,000);
  - in the second file, all 10,000 by `remember` with 8 writer threads.

  Each memory is one vector row.
- **Queries.** 260 per mode, all labeled, after one warmup pass:
  - 52 dev and 58 held-out fixture queries (paraphrase, negation, temporal, similar entities, scope);
  - 150 synthetic paraphrase queries (for example "which port serves the X health check?").
- **Measurements.**
  - Search per mode, with the query embedding cached, so search time excludes embedding.
  - Query embedding alone.
  - Context assembly with the embedding cache cleared before every call, so it includes embedding, graph
    expansion and packet building.
  - Concurrency 1 and 4.
  - The real daemon after a cold `stop` -> `start`:
    - idle for 30 s;
    - 200 `context_get` calls through the authenticated HTTP API;
    - 3 goals with a real `pytest` tool step (the goal-execution path).

  CPU is in % of one core, sampled every second; RSS covers the process and its children.

## Machine

| | |
| --- | --- |
| CPU | 12th Gen Intel Core i7-12700, 12 cores / 20 threads (AVX2, no AVX-512) |
| RAM (machine capacity) | 63.7 GB (40.8 GB available at start) |
| OS | Windows 11 Pro 10.0.26300 x64 |
| Python | CPython 3.13.5 |
| Java / Neo4j | Temurin 21.0.12.1 / Neo4j Community 2026.10.2, heap 512m/512m, page cache 512m |
| Embedding | sentence-transformers/all-MiniLM-L6-v2 @1110a243, ONNX Runtime CPU, 384 dim, 4 intra-op threads, batch 32, one shared instance |
| Retrieval | 4 worker threads; dense k 30, lexical k 30, 2 graph hops, 12 items / 2,000 tokens |
| Vector index | exact scan below 20,000 rows, IVF_PQ above (`nprobes` 8, refine factor 5) |
| Token budgets | no model calls in this report (no provider enabled); background caps 8,000/cycle, 32,000/day |

## Results against the SPEC 10 targets

| Target | 10,000 memories | 100,000 memories | Verdict |
| --- | --- | --- | --- |
| Retrieval p95, warm, excl. embedding: <= 250 ms at 10k, <= 500 ms at 100k | hybrid **27.4 ms** (p50 25.2) | hybrid **62.5 ms** (p50 59.0) | met |
| Query embedding (reported separately) | p50 2.4 ms, p95 2.6 ms | p50 2.4 ms, p95 2.6 ms | - |
| Context assembly p95, warm, incl. embedding and graph expansion: <= 750 ms at 10k | **33.2 ms** (p50 30.4, about 570 tokens) | 69.9 ms | met |
| ANN/indexed lookup at the larger size | exact scan (10,000 rows < 20,000), reported as `exact` | `ann` (IVF_PQ), reported as `ann` | met |
| Errors | 0 of 1,040 timed calls | 0 of 1,040 | - |

### Per mode, latency and quality together

| Size | Mode | p50 ms | p95 ms | held-out (58) recall@5 / nDCG@10 | all fixture (110) recall@5 | synthetic (150) recall@5 / nDCG@10 |
| --- | --- | --- | --- | --- | --- | --- |
| 117 (gate) | dense | - | - | 0.914 / 0.825 | - | - |
| 117 (gate) | lexical | - | - | 0.655 / 0.557 | - | - |
| 117 (gate) | hybrid+graph | 77.0* | 88.5* | 0.931 / 0.835 | - | - |
| 10k | dense | 22.4 | 24.4 | 0.690 / 0.645 | 0.782 | 0.960 / 0.893 |
| 10k | lexical | 2.5 | 3.1 | 0.638 / 0.539 | 0.609 | 0.993 / 0.910 |
| 10k | hybrid+graph | 25.2 | 27.4 | 0.741 / 0.668 | 0.818 | 0.987 / 0.967 |
| 100k | dense (ANN) | 55.8 | 59.1 | 0.690 / 0.639 | 0.755 | 0.813 / 0.737 |
| 100k | lexical | 2.7 | 3.9 | 0.638 / 0.533 | 0.609 | 0.993 / 0.907 |
| 100k | hybrid+graph | 59.0 | 62.5 | 0.690 / 0.645 | 0.764 | 0.907 / 0.872 |

\* The gate's 117-memory latency of 2026-12-03 was measured before the fragment fix below. A fragmented vector table
made each exact search slower than the 10k search after compaction. The gate of the clean-install replay after the
fix (2026-12-04, `docs/eval/scorecard.json`): retrieval p50 30.0 / p95 31.7 ms, context p50 32.3 / p95 34.8 ms.

Concurrency 4 (hybrid): 10k p50 70.5 ms / p95 84.4 ms at 57.7 queries/s; 100k p50 104.1 ms / p95 132.0 ms at
38.7 queries/s. Graph expansion added records for 9 (10k) and 7 (100k) of the 260 hybrid queries. The synthetic
facts share no entities with each other, so expansion rarely has anything to add here. The fixture tests assert
that expansion runs.

**ANN vs exact at 100,000 rows** (same queries, every namespace, 1,040 searches): the ANN top 10 contains 0.961 of
the exact top 10. ANN p50 60.3 / p95 69.2 ms vs exact p50 149.2 / p95 188.0 ms. The index has 19 partitions,
8 probed (42%).

### Quality at scale: diagnosis

Held-out hybrid recall@5 falls from 0.931 at the gate's 117 memories to 0.741 at 10k and 0.690 at 100k. We do
not hide this:
- **Cause: competition, not lost data.** In 13 of the 15 held-out hybrid misses at 10k, 4-5 of the top 5 are
  synthetic facts. The missed queries carry no entity ("what do we store our app data in?", "which problem are we
  fixing today?"). Thousands of same-namespace facts like "X stores its records in DynamoDB" then answer them about
  as well as the labeled target. Paraphrases with an entity hold up: synthetic queries keep 0.987 at 10k.
- **ANN is a small share of the 100k drop.** ANN keeps 0.961 of exact's top 10. Dense synthetic recall falls from
  0.960 to 0.813 mostly because ten times more same-template facts compete.
- **Lexical holds** for entity-bearing queries (0.993) and does not help entity-less paraphrases (0.638).
- **What this means.** These synthetic facts are deliberately dense hard negatives inside the user's own project
  namespaces. Real memory is more varied, but this is the honest worst case. No setting was retuned to improve it
  (SPEC 11.2). The likely next steps would be entity/time constraints from the query and the working-self focus
  (task text) as a second dense list, which hybrid already supports through `task`, and they would need the
  dev split.

## Daemon footprint (real daemon process, cold start)

| | 10,000 | 100,000 |
| --- | --- | --- |
| Cold start (`stop` -> `start`): Neo4j ready / daemon ready incl. model load / wall | 6.7 s / 3.3 s / 10.4 s | 6.7 s / 2.9 s / 9.9 s |
| Services open in-process (graph, model load, vector, ledger, ...) | 2.4 s | 0.3 s (same harness process: the shared model instance was already loaded) |
| Idle 30 s, daemon: CPU mean / max, RSS steady | 1.0% / 9% of one core, 380 MB | 0.9% / 10.5%, 383 MB |
| Idle 30 s, Neo4j: CPU mean / max, RSS steady | 13.9% / 177%, 852 MB | 13.5% / 263%, 881 MB |
| 200 `context_get` through HTTP: p50 / p95 / max | 63.1 / 89.8 / 788.5 ms | 82.3 / 115.9 / 738.4 ms |
| ... daemon CPU mean / max, RSS peak | 387% / 471%, 414 MB | 461% / 531%, 436 MB |
| ... Neo4j CPU mean / max, RSS peak | 112% / 318%, 935 MB | 93% / 328%, 1,018 MB |
| Goal execution (goal_upsert -> scheduler -> tool executor running pytest -> verified outcome) | 32.5, 60.3, 60.6 s wall; tasks 22.7, 50.8, 51.0 s from creation to done | 28.4, 60.8, 60.6 s; tasks 19.3, 51.1, 51.3 s |
| ... daemon / Neo4j CPU mean while goals ran | 6.3% / 6.5% | 11.1% / 7.7% |
| Disk: data directory growth since install (Neo4j / vector) | 93.5 MB (74.0 / 19.3) | 1,204.6 MB (616.6 / 587.8) |

How to read it:
- **Idle.** The daemon idles near zero: about 1% of one core from the cheap 10 s tick, the 60 s eligibility check
  and the executive/commitment pass. Neo4j's own short bursts (checkpointing, about 14% mean) are its housekeeping.
- **HTTP calls.** The API `context_get` adds HTTP, auth and the daemon's thread pool to the in-process numbers. The
  ~750 ms maximum is the first call of each new query text, which embeds once.
- **Goal execution.** The time is dominated by scheduling cadence, not work: a goal step is a background task
  picked up by the scheduler's eligibility check every 60 s (`[scheduler] eligibility_check_seconds`, SPEC 7.5).
  The pytest run itself takes about 1-2 s. The first goal of a run starts early because the check happened to be
  due.
- **Memory.** Process RSS (daemon about 0.4 GB, Neo4j about 0.9-1.0 GB with its 512m heap and 512m page cache) is
  separate from machine capacity (63.7 GB). No provider children ran: no provider is enabled in this measurement.
- **Write throughput.**
  - Batched import: 136 memories/s.
  - Per-record `remember` with 8 concurrent writers: 6.6 memories/s at 10k. Each write embeds, commits to Neo4j
    with its outbox event and merges into LanceDB under one projection lock, and the merge cost grows with the
    fragments left since the last maintenance. Measured with maintenance every 2,000 writes; the daemon runs it
    every 600 s.
  - Ordinary interactive capture is one write at a time and was not throughput-limited.

## Incidents found and fixed by this measurement (decisions.md #39)

1. **Vector fragments never compacted below the ANN threshold.** Each capture appended a LanceDB fragment, and
   `maintain()` did nothing in the exact regime. At 604 rows / 599 fragments a dense search took 32 ms; after
   compaction, 5 ms. Fix: `maintain()` compacts when fragments exceed `[vector] compact_min_fragments` (32).
2. **The projector re-embedded every record a foreground capture had already indexed.** The idle daemon burst to
   3-4 cores every 10 s while it drained the backlog (first 10k run: idle mean 52.6% of one core, max 369%). Fix:
   records already indexed at their canonical version are skipped before embedding. After the fix, idle is 1.0%.

## Limits of this report

- One reference machine; Linux not measured.
- Synthetic content only (no personal data). Its templates make quality at scale a pessimistic case (see the
  diagnosis).
- The IVF index is built once when the table reaches 20,000 rows (19 partitions here). Later maintenance folds new
  rows in (`optimize`) but does not re-partition, so at 100k each partition holds about 5k rows instead of the
  ~1k the settings comment intends. Rebuilding with `humanai reindex` re-partitions. LanceDB logs warnings during
  those `optimize` calls ("partition index is N but the number of partitions is 1"), apparently about its delta
  index; search results stayed correct (ANN vs exact above).
- No model calls: provider latency and the token cost of model-assisted cognition are not part of this report.
