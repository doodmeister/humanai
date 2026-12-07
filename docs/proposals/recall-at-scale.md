# Enhancement proposal: raise retrieval recall at 10,000 memories

**Implementation packet** [WP-22](../PLAN.md#wp-22-recall-at-scale). **Decision needed first:** [decisions.md #55](../decisions.md) (PROPOSED).

WP-21 made the gate measure retrieval among 10,000 memories. Held-out hybrid recall@5 there is 0.724 against the SPEC 11.2 bar of 0.85. Per decisions.md #52, the miss is reported as `degraded` until a packet passes it. This is that packet. It is verified only when `retrieval_scale` passes on the held-out split and the packet sets `[retrieval_scale] miss_status = "failed"`.

## What fails, from the dev split only

The held-out queries stay unseen. This diagnosis uses the dev split (52 queries), built exactly as the gate builds its 10,000-memory corpus:

| | 117 memories | 10,000 memories |
| --- | --- | --- |
| dev recall@5, hybrid | 1.000 | 0.904 |
| dev recall@5, dense | 0.981 | 0.885 |
| dev recall@5, lexical | 0.615 | 0.577 |

All five hybrid misses have the same shape:
- The query is a paraphrase that names no entity ("why can't we produce the iPhone build right now?", "what software do we keep the books in?", "who do I report to?").
- The top 5 is a run of near-identical synthetic facts from one template ("Build X with `make build --target arm64`", "X stores its records in SQLite").
- The labeled answer sits at rank 17-27, or outside the candidate lists entirely.

Dense similarity matches surface vocabulary ("build", "books", "report") rather than what the question means. This is the case perf.md describes, and the case a reranker exists for.

## Levers, in the order to try them

Each lever is a versioned setting, so the shipping configuration records which one is on. Tuning uses the dev split at 10,000 memories only.

1. **Enlarge the dev split.** With five dev misses, the dev split is too thin to tune on. Add 50 or more dev queries over the existing corpus before any tuning:
   - entity-less paraphrases, negations and scope questions, in the style of the existing dev split;
   - labeled by the memory they ask about, never by what a lever returns.

   The held-out split is not touched.
2. **Near-duplicate diversification (no new dependency).** In the final ranking, demote a hit that is nearly identical to a higher hit, using maximal marginal relevance over the vectors already fetched. This is a few lines in `RetrievalService._rerank`.
   - Risk: it may only exploit the gate's templated distractors, which are more uniform than real memory.
   - It must not lower the 117-memory retrieval gate, belief revision (where correction chains are similar on purpose), or the context-packet tests.
3. **Cross-encoder reranker (new pinned model).** Score the top N fused candidates (N about 30) against the query with a small cross-encoder, for example `cross-encoder/ms-marco-MiniLM-L-6-v2` (Apache-2.0, about 90 MB, ONNX). Fuse its rank with the existing ranking by reciprocal rank fusion, never by adding raw scores (SPEC 6.4). This is the general fix for "surface words match, meaning does not".
   - Provisioning uses the existing embedding path: explicit `provision`, at most two bounded attempts, every file pinned by SHA-256, nothing downloaded at runtime.
   - Latency is measured at 10,000 memories in the gate. It must stay within SPEC 10 (retrieval p95 at most 250 ms warm, excluding query embedding). SPEC 6: "An optional reranker must earn its latency in evaluation."
4. **Not proposed:** switching to `bge_small`, which WP-04 measured as worse than MiniLM (decisions.md #17), and query entity constraints, since the dev misses name no entity.

Try lever 2 first, because it is cheap. Try lever 3 if lever 2 does not reach the bar on dev, or if lever 2 only helps on templated distractors. Ship the smallest lever that passes. Never stack levers that the dev split does not need.

## Held-out rules

- Tuning reads dev results only.
- At most **two** held-out runs at scale in this packet, each logged in `docs/decisions.md` with its numbers, as #54 does.
- If the second run still misses 0.85, stop. Record the dev and held-out results, leave `miss_status = "degraded"`, and mark the packet `blocked` with the diagnosis. Do not keep iterating against the held-out split, and do not change labels or thresholds.

## Acceptance tests

| Scenario | Evidence required |
| --- | --- |
| Dev split enlarged first | Commit with the new dev queries precedes any lever commit. Dev recall@5 at 10k with no lever is recorded as the baseline. |
| Lever earns its place | Dev recall@5 at 10k improves. The 117-memory `retrieval` gate, belief revision, false-memory and context-packet tests do not regress. |
| Latency | With the chosen lever, retrieval p95 at 10k (reported in `retrieval_scale` metrics) is at most 250 ms warm, excluding query embedding. Context p95 is at most 750 ms. |
| Reranker provisioning (lever 3 only) | Pinned hashes; a missing or corrupt reranker model reports `degraded` naming it, never a silent fallback that claims full health (SPEC 10). `doctor --live` checks it. |
| Gate passes at scale | `humanai eval --fail-on-gate`: `retrieval_scale` passed with `miss_status = "failed"`. The scope-leak and wide-window checks are unchanged. |
| Held-out hygiene | Each held-out run at scale is logged. No more than two. |

## Claude Code pickup

Claim WP-22 after #55 is decided. Write the new dev queries and commit them first. Then add a failing dev-at-scale measurement test (or a gate metric) that prints the baseline, and try lever 2.
