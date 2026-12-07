# Enhancement proposal: a retrieval gate at 10,000 memories

**Implementation packet** [WP-21](../PLAN.md#wp-21-retrieval-gate-at-scale). **Decision needed first:** [decisions.md #51](../decisions.md) (PROPOSED).

The SPEC 11.2 retrieval gate runs on the 117-memory labeled corpus. There, held-out hybrid recall@5 is 0.931. The WP-19 performance run put the same 58 held-out queries inside 10,000 memories and got 0.741, and 0.690 at 100,000 ([perf.md, "Quality at scale"](../perf.md#quality-at-scale-diagnosis)). The gate cannot see that drop. A change that made it worse would still pass. This packet makes the gate measure retrieval at the SPEC 10 size, so the drop is visible on every `humanai eval` run and later fixes have a fixed target.

The packet measures and reports. It does not try to raise recall. Fixing recall at scale is a follow-up packet that tunes against this gate (see "Follow-up" below).

## What the gate adds

A new scorecard category, `retrieval_scale`, run by `humanai eval` next to the existing `retrieval` category on the same isolated install and the same production composition (`Daemon.open_services`).

1. **Corpus.** The 117 labeled memories through `remember` (as today), then synthetic project facts through `CaptureService.import_namespace` up to 10,000 memories in total. The synthetic facts are the WP-19 generator: 12 templates, unique entity names, filler sentences, fixed seed, spread over the fixture namespaces and scopes so they compete with the labeled targets. These are the deliberately hard negatives the perf report describes. Move the generator (`TEMPLATES`, `synth`, its word lists) from `scripts/perf.py` into `src/humanai/eval/fixtures/scale.py` and have `perf.py` import it, so the gate and the perf report use the same corpus.
2. **Queries.** Every mode (dense, lexical, hybrid+graph) runs on:
   - the dev and held-out fixture splits, unchanged;
   - 150 synthetic paraphrase queries (as in perf.md);
   - a new wide-window set (see 3).

   Reported per mode: recall@5, nDCG@10, scope leaks, the held-out misses with their category, and how often the top 5 of a miss is all synthetic. That last number is the competition diagnosis from perf.md, kept as a metric.
3. **Wide date windows.** Above `[retrieval] time_prefilter_max_ids` (2,000) eligible ids, dense search filters by date after its candidate cap (`time_filter = "after_cap"`). The 2026-12-05 Codex recheck showed that this can starve in-range results, and that `memory_search` does not tell the client. To cover it:
   - Spread the synthetic memories' `event_time` over the generator's year. Today `perf.py` gives them timestamps one second apart.
   - Add a small labeled set of episodic queries, built from the generator's dated template ("why did the X tests break on <date>?"). Each query gets a `time_range` that contains its target and more than 2,000 other ids in its view.
   - Report recall@5 for this set separately, along with the count of `after_cap` searches.
   - Write the set before its first run, like any held-out split.
4. **Tell the client.** When a search used the after-cap date filter, add `time_filter_after_cap` to `MemorySearchOut.degraded` and to the context packet's degraded list. Both fields already exist, so no contract version changes.
5. **Thresholds.** Add a `[retrieval_scale]` table to `src/humanai/eval/fixtures/thresholds.toml` (bump `thresholds_version` to 3). Commit it before the scale run counts. Proposed values are the SPEC 11.2 retrieval values unchanged:
   - `corpus_memories = 10000`;
   - held-out hybrid recall@5 >= 0.85;
   - scope leaks 0 in every mode;
   - hybrid within 0.02 of the best single mode;
   - hybrid nDCG@10 not below the best single mode.

   The wide-window set gets the same recall@5 bar. Its result is reported, not gated, until decision #51 says otherwise.

100,000 memories stays in the perf report, not the gate. Importing 100k takes over 12 minutes on the reference machine. Importing 10k takes about 75 s.

## Pass or fail today

At the WP-19 numbers, the new category misses: 0.741 against 0.85. #51 asks the operator to choose how the miss counts.

- **(A, recommended) Reported now, required later.** A miss is `degraded`: it shows in the scorecard and in `eval` output, but does not fail `--fail-on-gate`. The follow-up fix packet switches it to `failed` as part of its exit, once it passes. The gate keeps passing on main meanwhile, so WP-17's verified exit stays reproducible.
- **(B) Required now.** A miss is `failed`, so `eval --fail-on-gate` exits nonzero on main until recall is fixed. This is the most honest option, but it leaves every gate run red until then, and anyone running WP-17's exit command gets a failure for a reason they did not cause.
- **(C) A lower bar at scale** (for example 0.70). This is not recommended. SPEC 11.2 does not tie the threshold to corpus size, so a lower value is a weaker gate chosen after seeing the result. That is the pattern SPEC 11.2 forbids.

## Held-out hygiene

The 58 held-out queries have already been run once at 10k (perf.md). Nothing was tuned on them. From here on:
- Tuning uses the dev split at 10k only.
- Every held-out run at scale is logged in `docs/decisions.md` with its result, so it is visible how many times the held-out set has been looked at.
- The wide-window set is new, so its first run happens in this packet's exit.

## Acceptance tests

| Scenario | Evidence required |
| --- | --- |
| Gate reports scale | `humanai eval` on a healthy default install shows `retrieval_scale` with corpus size, per-mode recall@5/nDCG@10, scope leaks, misses, the all-synthetic-top-5 count, wide-window recall and the `after_cap` count, plus denominators. |
| Same corpus as perf | `scripts/perf.py --memories 10000` imports the generator from `eval/fixtures/scale.py` and still runs. HANDOFF records its held-out hybrid recall@5 next to the gate's and next to the WP-19 figure of 0.741. If the spread event times move the number, the HANDOFF entry says so. |
| Status algebra | Unit test: a miss is `degraded` under (A) or `failed` under (B); a met threshold is `passed`; a scale run that did not happen is `not_run` and never counts as passed. |
| Breaking it is seen | A corrupted embedding model fails `retrieval` and makes `retrieval_scale` fail or `not_run` with the diagnosis naming `embedding`, as the existing gate does. |
| Fallback surfaced | Integration: a `memory_search` over a window above the cap returns `time_filter_after_cap` in `degraded`, and a narrow window does not. The same applies to `context_get`. |
| No leaks | Scope leaks 0 in every mode at 10k, including the wide-window queries. |

## Follow-up (not this packet): raise recall at scale

perf.md names the likely levers:
- constraints taken from the query (an entity named in the query, a date phrase becoming a `time_range`);
- the working-self focus (task text) as a second dense list, which hybrid already supports through `Query.task`.

A fix packet tunes on the dev split at 10k, logs each held-out run, and finishes when `retrieval_scale` passes and has been switched to required. Writing that packet is a separate decision.

## Claude Code pickup

Claim WP-21 after #51 is decided. Start with the failing unit test for the status algebra. Then:
1. Move the generator and confirm `perf.py` still runs.
2. Add the category to `gate.core_metrics` using the same `Daemon` composition.
3. Add the wide-window set and the `degraded` flag.

Record the gate's runtime. If 10k makes `humanai eval` too slow for its users, say so in HANDOFF instead of shrinking the corpus.
