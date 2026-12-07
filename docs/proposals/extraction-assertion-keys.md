# Enhancement proposal: assertion keys for extracted memories

**Implementation packet** [WP-23](../PLAN.md#wp-23-assertion-keys-for-extracted-memories). **Decision needed first:** [decisions.md #59](../decisions.md) (PROPOSED).

## The gap

WP-20 lets the operator submit a note, review the candidates a model extracts, and approve them one by one. An approved candidate gets **no assertion key** (decisions.md #48). Belief revision (SPEC 5) only compares memories that share a key, so an extracted statement takes the non-assertive path. It coexists with every prior belief and can never supersede, dispute or duplicate one.

Example: the operator told HumanAI "I live in Denver" (key `user / lives_in / Denver`). Later they submit a note and approve "I moved to Austin." Both memories stay active and nothing asks which is current. SPEC 5 requires the opposite: "distinguish a correction, a change over time, two different subjects, and a genuinely unresolved contradiction", and "handle ambiguity with a targeted question or a disputed status".

## Design

1. **The model proposes a key.** `ProposedCandidate` gains an optional `assertion` (`subject`, `predicate`, `value`, `negated`, `qualifier`; the existing `AssertionKey`). The prompt asks for one only for direct facts and preferences, in snake_case, with `subject` `user` for the author.
2. **The key is checked locally before it is stored.** A proposed key is kept only if all hold:
   - the candidate is a direct `fact` or `preference` (never `reported`, `commitment`, or an excerpt's review-only first person);
   - `subject` is `user` exactly when `attribution.about` is the author, otherwise it matches `attribution.about` (case-folded);
   - `value` appears in the statement (case-folded);
   - `negated` agrees with the existing negation guard on the statement.

   Otherwise the key is dropped and the candidate stays approvable as today, with a review note "no usable key". The predicate and subject are normalized (case-fold, spaces to `_`). A bad key can make a candidate keyless; it can never make it wrong.
3. **Conflicts are shown at review.** Each stored candidate lists what its key meets among open direct memories in the same namespace and scope: `same` (a memory with the same value: approval is a no-write `duplicate`) or `conflicts` (memory ids and their values). This is recomputed when the preview is shown and again at approval, so it is never stale.
4. **Approval goes through belief revision, never through "latest wins".**
   - Plain `accept` on a conflicting candidate commits through the existing `_resolve_and_commit`. Both sides become `disputed`, and the receipt carries the targeted question ("is it 'Austin' now, or still 'Denver'?").
   - The reviewer may resolve it in the same step: `accept --as change` (change over time) or `accept --as correction` supersedes the old memory and keeps its history. The model's wording ("moved") never chooses this; the person does.
   - Same id, write key, source guard and replay rules as WP-20. The source-text guard (`source_sha256`) must also cover the multi-record commit (`commit_memories`).
5. **Contracts.** `ExtractionOutput` and `ExtractionCandidate` go to `contract_version` 2. Stored v1 previews still load and are treated as keyless. `docs/contracts.md` is regenerated.

## Decision for the operator (#59): what the model sees to pick a key

Keys only collide when the model chooses the **same** subject and predicate names as the stored memory (`lives_in`, not `home_city`). The model sees only the note, so it cannot know the names already in use.

- **(A, recommended) Send the names of existing keys, never their values.** The prompt lists up to `[extraction] key_vocabulary_max` (default 200, most recently used) distinct `subject / predicate` pairs from that namespace and scope, e.g. `user / lives_in`, `orion / release_cadence`. No values, no memory text.
  - It goes through the single egress door like the note itself: recorded in the egress record (purpose `memory_extraction`, the memory ids whose keys were sent), budgeted, refused under `no_egress`.
  - Cost: a few hundred extra tokens per extraction.
  - Trade-off: the names of topics in your memory ("lives_in", "salary", "doctor") reach the provider along with the note.
- **(B) Send nothing extra.** The model invents names, and only local normalization makes them match. Conflicts surface only when its wording happens to match. No added egress, but the gap mostly stays.
- **(C) B plus a local near-match.** At review, also show open memories with the same subject and a similar predicate (word overlap), labeled "possibly related", without disputing anything automatically. No egress, but it is a heuristic: it misses synonyms and flags false matches.

## Acceptance tests

Scripted reasoner (real stores) unless marked live:

| Scenario | Evidence required |
| --- | --- |
| Change over time | Stored "I live in Denver"; note "I moved to Austin" → the candidate shows the conflict. Plain accept: both `disputed` and a question. `accept --as change`: Denver `superseded`, history keeps it, `current` returns Austin. |
| Correction | `accept --as correction` supersedes with kind `correction`. |
| Duplicate | Same value → shown as `same`; accept is `duplicate`, no new memory. |
| Different subject / qualifier | No conflict shown; both stay active (existing semantics). |
| Bad keys are dropped | Value not in the statement, subject not matching attribution, negation mismatch, a key on a reported or commitment candidate → no key, review note, still approvable as before. |
| Authority | A key from an excerpt never supersedes a user assertion (excerpt first person stays review-only). |
| Replay and deletion | Approval retried after commit → original receipt; deleted memory not recreated; source guard refuses when the note's text is gone, also on a conflicting (multi-record) commit. |
| Egress (A only) | The egress record lists the key-vocabulary memory ids; values and content never appear in the prompt; `no_egress` refuses. |
| Old previews | A stored v1 preview loads and approves keyless. |
| Live | `pytest tests/extraction -m live` (about one cent): the real model proposes `lives_in`-style keys that match a seeded memory. Run with the operator's permission. |
| No regression | WP-20 exit, belief-revision and false-memory gate categories unchanged. |

## Not in scope

Entity resolution and merging ("Sam" vs "Sam Lee"); keys for commitments; changing how typed `remember` derives keys; automatic supersession from model wording.

## Claude Code pickup

Claim WP-23 after #59 is decided. Contracts first (v2 and regenerated docs), then the local key validator with its unit tests, then review conflicts and `accept --as`, then the prompt (with the vocabulary if A).
