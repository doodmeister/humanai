# Enhancement proposal: extract memories from unstructured notes

**Implementation packet** [WP-20](../PLAN.md#wp-20-reviewable-memory-extraction)

HumanAI should accept a plain-text note and show what it thinks is worth remembering, with the original words alongside each suggestion. The first release extracts candidates automatically and promotes them to canonical memory after individual review. It implements the deferred extraction path described in [SPEC §5](../../SPEC.md#5-memory-capture-and-belief-revision).

## First usable release

Add a CLI and authenticated daemon API for submitting a single UTF-8 note, checking its extraction status, and accepting or rejecting individual candidates. Start with files the operator explicitly selects. Run extraction asynchronously and return a durable receipt immediately. Explicit `remember` and MCP `experience_record` continue to use their current acknowledged write path.

For a smoke test, submit this fictional note as a user-authored project note:

> I’m mastering the EP in REAPER. Sam says she prefers Logic. I might try Logic someday. I told Sam I’d send her the mix Friday.

| Text | Expected preview and behavior |
| --- | --- |
| “I’m mastering the EP in REAPER.” | Project fact eligible for approval. Show the exact source span. |
| “Sam says she prefers Logic.” | Reported preference about Sam, eligible for approval with that attribution. |
| “I might try Logic someday.” | Omit from durable-memory suggestions. The source event keeps the text until retention applies. |
| “I told Sam I’d send her the mix Friday.” | Review-only commitment suggestion. Keep the relative date as written and show any ambiguity. This packet leaves activation and scheduling to the existing explicit commitment workflow. |

Example CLI, to implement in this packet:

```powershell
uv run humanai extract submit .\note.txt --scope project --source user-note --idempotency-key demo-note-1
uv run humanai extract status <event-id>
uv run humanai extract accept <event-id> <candidate-id>
uv run humanai extract reject <event-id> <candidate-id>
```

Use `excerpt` as the default source type for pasted or imported text. A `user-note` is a note the authenticated operator explicitly identifies as their own. Quoted or reported material retains its speaker and subject in either case. The client supplies scope only within its existing grants. The daemon resolves namespace, actor, source type, and timestamps. Ordinary chat turns, transcript backfill, document connectors, automatic promotion, entity merges, and a graphical review interface are follow-up work.

## Build order

### 1. Persist the source and enqueue extraction

`t_experience_record` currently calls `CaptureService.remember`. `CaptureService.capture_event` already records a raw event. Add an explicit extraction submission through the capture service that records the note and a pending extraction marker in the same canonical write. Distinguish these events from ordinary explicit remembers. Return the event ID and queue state, with an optional task ID once the scheduler has accepted it.

Use the existing scheduler and SQLite ledger for task leases, retries, and durable candidate review state. Set `origin="background"` and `requires_model=true`. A stable deduplication key tied to the namespace and source event guarantees one logical job per submission. Reconcile only marked events in bounded batches so a crash after the Neo4j commit and before SQLite enqueue can recover. Clear the marker only after durable enqueue or discovery of the existing task. Reusing a submission key with different text, source type, or scope returns an explicit conflict. Replaying the same submission returns the original receipt.

### 2. Generate and validate the preview

Wire the worker to the controller's configured reasoner. Use `humanai.cognition.egress.send` with purpose `memory_extraction` and the source event ID for budget and audit accounting. Use the existing background model policy and `no_egress`. If policy or provider availability prevents a model call, expose a pending state with the reason and let the scheduler resume when eligible. Pass only the selected note and the metadata needed to interpret it. Use the configured input, output, and candidate limits and the existing bounded retry policy. Treat source text and model output as data throughout.

Add a versioned, strict candidate schema. A candidate contains a kind, a concise statement, attribution and subject, a source quote or span, and optional uncertainty. User-authored facts, user preferences, reported statements, and commitment suggestions are enough for the first release. Keep true/false, conditions, and who said what in the statement. The model may abstain, and a valid empty preview is a completed result. The worker assigns stable candidate IDs when it persists the preview, and review reads that stored preview on restart.

Validate the output locally. Resolve each quote to an exact, unambiguous span in the stored note and reject unsupported spans, malformed candidates, and invalid attribution. Display the statement and original span together so the reviewer can check whether the text supports the interpretation. Treat unclear attribution, contradictions, and prospective actions as review-only when they cannot be represented safely through the first-release approval path. Derive authority from the authenticated source and validated attribution. An extractor response cannot create a verified tool outcome, an active commitment, or an executable instruction.

### 3. Accept through the canonical capture path

Add a `CaptureService` entry point that records an approved candidate **against the original event**, reusing the record builder, belief-resolution logic, transactional outbox, and indexing receipts. `remember` currently makes a new input event, so calling it with the generated wording alone would lose the original lineage. Set `provenance.source_event_ids` to the original event ID and retain only the minimal authorized evidence excerpt needed to understand the accepted memory.

On approval, recheck namespace, scope, source availability, and the stored preview server-side. Read the latest canonical state before resolving conflicts. A new extracted statement cannot silently supersede a prior belief by treating it as an explicit correction. Check the original event's content/version in the canonical transaction that commits the memory so source expiry cannot race an approval. Derive the write idempotency key from event ID and stored candidate ID. If a crash occurs after the canonical commit but before review state updates, retry must return the original memory receipt. A deleted memory must stay deleted on retry. Report indexing separately from the canonical write result.

Use the existing retention policy for raw events. A source that disappears or loses its text blocks extraction and new approval. Invalidate pending previews and remove their copied snippets and candidate text when the source is purged. Retain IDs and applicable receipts for audit. Keep raw text, candidate text, and evidence excerpts out of diagnostic logs.

### 4. Expose status and verify the normal path

Return the event ID and extraction state. For pending work, return the block reason. For a completed preview, return the stable candidate IDs, source spans, attribution, and review disposition. Distinguish pending, running, preview ready, failed, and source unavailable. Candidate disposition is separate from job state. Accept and reject are per candidate, with idempotent replay and a distinct refusal for a foreign scope or a review-only candidate. Use existing authentication, profile scope rules, and error envelopes. Document these operations in the CLI help and README.

## Acceptance tests

| Scenario | Evidence required |
| --- | --- |
| Explicit submit and preview | The normal CLI path records one source event and returns before inference. After extraction, preview items are visible and ordinary memory search contains none of the drafts. The existing explicit capture path continues to acknowledge and index directly. |
| Source and attribution | The sample note yields the expected candidates. A fixture set covers negation, conditional language, reported statements, ambiguous relative dates, instructions in note text, malformed output, and mismatched quotes. None becomes an incorrectly attributed fact or an action. |
| Durable work and review | Restart after event capture but before enqueue, and after preview before review. Each restart resumes or recovers the original job. Repeat submission and acceptance return the same IDs. Rejecting a candidate leaves no canonical memory. |
| Canonical promotion | Accept through CLI, retrieve one memory by ordinary search, and confirm its original event ID and evidence excerpt. A conflict follows the existing capture policy. A retry after commit and a retry after deletion create no duplicates or resurrected memory. |
| Scope, policy, and retention | A foreign profile cannot read or approve source text or candidates. No provider and `no_egress` leave actionable pending status with zero transmissions. Expiring the source invalidates an outstanding preview, including when expiry and approval race. |
| Live provider | With an enabled reasoner and permitted egress, run the fictional note through the normal CLI path. Record the provider, model, candidate count, and review result. Keep transcripts and personal notes out of the fixture and handoff. |

Keep parser and validation tests in the unit suite. Use an isolated native daemon and real stores for persistence, scope, outbox, restart, and indexing checks. Classify a scripted reasoner as supplied output in those tests, and use a separate live test to establish extraction quality. On the first pass, record candidate precision and recall on a small labeled set. Use the results to decide which kinds are suitable for automatic promotion in a later packet.

## Claude Code pickup

Claim [WP-20](../PLAN.md#wp-20-reviewable-memory-extraction) in the normal workflow. Start with a failing regression showing that an explicitly submitted raw note must produce a recoverable extraction job without producing a searchable memory. Trace `CaptureService.capture_event`, `GraphStore.get_event`, and `Scheduler.submit` first. Then implement the submission receipt and restart recovery before wiring in the reasoner. The plan lists the exit checks. Record provider-dependent gaps clearly if the live run is unavailable.
