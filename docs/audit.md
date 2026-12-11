# Final capability audit (WP-19)

Every requirement of `SPEC.md` (sections 1-13) and every scenario S1..S30, mapped to the operation that
implements it and to evidence, or to an explicit limitation. Written 2026-12-04 by WP-19 (claude-opus-5-5).

Status values:
- **verified**: a command or test was run against real components and passed. The *Evidence* cell names it and
  where its output is recorded.
- **verified (live, earlier)**: needs a paid provider. It passed live in the named packet's session (output in
  `docs/HANDOFF.md`); the gate (`docs/eval/scorecard.json`, run without `--live`) lists it `not_run`.
- **partial**: what is verified and what is not are both stated.
- **limitation**: not built, or not verifiable here; the reason and the command that would close it are stated
  (`docs/status.md` holds the same rows).

Evidence sources: the gate scorecard `docs/eval/scorecard.json` (`humanai eval --fail-on-gate`, scope `all`, run
2026-12-04 by the WP-19 clean-install replay of commit 9ee142b: gate PASSED, invariants 282/282; S1..S30: 22 passed,
8 `not_run` only for their live-provider tests) = **G**; `docs/HANDOFF.md` packet entries = **H-WP-xx**;
`docs/perf.md` = **P**; the WP-19 clean-install replay (HANDOFF WP-19 entry) = **R**.

## 1. Product intent and boundaries

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 1.1 | Persistent local AI with identity, relationships, experience, goals, procedures | `selfstate`, `capture`, `goals`, `learning`, `reflection` | G: longitudinal 11/11 checkpoints over 2 restarts; S1, S6, S9, S18, S23 passed | verified |
| 1.2 | Windows 11 x64 + PowerShell primary; Linux where practical | `lifecycle` (Windows + Linux branches), `scripts/*.ps1`, `scripts/bootstrap.sh` | Windows: G, R. Linux: no native Linux host (VMs/WSL forbidden) | partial: Linux untested (`docs/status.md`) |
| 1.3 | Install with one provider; the other shown unavailable; local memory never blocked | `providers` diagnosis, `doctor` provider check | `tests/mcp/test_bridge_stack.py::test_missing_client_is_reported_not_faked`, `tests/providers/codex/test_codex_stack.py::test_missing_codex_is_reported_and_memory_still_works` (G, S21) | verified |
| 1.4 | No Docker/WSL/VM/containers/cloud DB anywhere | whole tree | R: clean clone has no container/VM definition; the stack is native processes (Neo4j JVM, Python daemon) in the ownership registry | verified |
| 1.5 | Companion mode via MCP | `mcp` bridge, `api` | M2 exit (`docs/status.md`); `tests/mcp` (G, S20); live Claude Code records, Codex recalls (H-WP-08) | verified |
| 1.6 | Orchestrator mode: goal delegated to an adapter, actual result observed and learned | `cognition` `execute_authorized_task`, `providers/*`, `learning` | Local tool goals: G longitudinal, S9, S25. Delegated Claude/Codex repo tasks judged by the check receipt: H-WP-13, H-WP-14 live | verified (local); verified (live, earlier) for delegated runs |
| 1.7 | State belongs to the app; provider switching keeps it; no opaque provider state transplanted | canonical memory in Neo4j, `selfstate` identity | `test_provider_switch_keeps_identity_and_cited_context` (live Claude then Codex, same identity and cited memory) H-WP-14 | verified (live, earlier) |
| 1.8 | Companion behavior tested and reported separately; strong guarantees only on the service path | `docs/integrations.md` client notes; claim/receipt check on the service path | `tests/mcp` (companion) vs `tests/cognition` (service); README states MCP cannot force tool calls | verified |
| 1.9 | Show which content is sent to an external model | egress door audit (provider, memory/source ids, tokens, purpose) | `tests/cognition/test_guards.py::test_only_the_egress_door_transmits`; doctor "no_egress blocks egress" | verified |
| 1.10 | Optional local inference adapter for a truly offline profile | not built | `[egress] no_egress = true` gives an offline memory profile (memory, embeddings, retrieval, scheduler, local tools); model-needing acts stay pending (doctor "no_egress blocks egress") | limitation: no local inference adapter (optional in SPEC; no packet built it) |
| 1.11 | Learning = evidence-backed revision/procedures/policy; no weight-change or consciousness claim | `learning` | README and this audit make no such claim; S9, S23 | verified |

## 2. Empty workspace, environment probe

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 2.1 | Architecture, decisions, requirement-to-component checklist before product code | `docs/architecture.md`, `docs/decisions.md`, `docs/PLAN.md` (decisions #8) | git history: WP-00 commit precedes product code | verified |
| 2.2 | Record hardware, OS, Python, Java, Claude/Codex executables and versions; verify wheels on target | `docs/status.md` probe table | WP-00 probe (H-WP-00), re-probed versions in H-WP-13/14; this audit's P machine section | verified |
| 2.3 | All source, schemas, examples, synthetic data, configs, tests generated here | whole tree | R: fresh clone + empty data root installs and passes the gate | verified |
| 2.4 | Straightforward goal/task controller with dependency-aware plans and verified outcomes | `goals`, `cognition` | S25, executive category 11/11 (G) | verified |
| 2.5 | Environment blockers: classify, implement anyway, <= 2 bounded auth/download attempts, never read token files, record in status | `[neo4j]/[embedding] download_attempts = 2`, provider diagnosis via the CLIs' own status commands | `docs/status.md` gaps table (all closed), `check_plan.py --status` | verified |

## 3. Stack and process model

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 3.1 | CPython 3.13, `src/` package, `pyproject.toml`, lockfile, uv | `.python-version` 3.13.5, `uv.lock` | R: `uv sync --frozen` from a fresh clone | verified |
| 3.2 | Pydantic, FastAPI, typed models, small CLI | `contracts`, `api`, `cli` | `tests/contracts` (G) | verified |
| 3.3 | Neo4j Community native with local Java; no Desktop/cloud/Enterprise | `lifecycle/neo4j.py` | R: bootstrap downloads 2026.10.2 (SHA-256), `start` -> "neo4j: ready" | verified |
| 3.4 | Embedded LanceDB behind `VectorIndex`; actual ANN indexing | `vector` | `tests/vector` (ANN recall@10 >= 0.9 vs exact, probed fraction < 0.5) (G); P: exact at 10k (reported `exact`), IVF_PQ ANN at 100k (reported `ann`), ANN top 10 = 0.961 of exact | verified |
| 3.5 | SQLite for jobs/leases/receipts, not a belief store | `ledger` | `tests/cognition` (G, S12) | verified |
| 3.6 | Local CPU embedding model behind one provider; MiniLM baseline vs one alternative; license/revision; one shared instance, bounded worker | `embedding` (ONNX Runtime), `[embedding.models.bge_small]` comparison | decisions #17 (comparison on the dev split); `test_embedding_provider_is_shared_normalized_and_pinned` (G); P: model load time, RSS | verified |
| 3.7 | No LangChain/queues/Redis/K8s | `pyproject.toml` dependency list | dependency list (13 direct deps) | verified |
| 3.8 | PowerShell install/start/test scripts; Linux shell instructions | `scripts/*.ps1`, `scripts/bootstrap.sh`, README | R (PowerShell); Linux not run | partial: Linux untested |
| 3.9 | One daemon owns the runtime; CLI/MCP are clients; duplicate ownership detected | `daemon` (OS lock), `daemon.client` | `test_second_daemon_fails_cleanly`, `test_start_status_two_clients_one_daemon` (G, S20) | verified |
| 3.10 | Entrypoints doctor, serve, chat, mcp, status, pause, resume, off, on, backup, restore, reindex, eval | `cli` | `uv run humanai --help` lists each; each exercised by its packet's tests (G) | verified |
| 3.11 | `mcp` stdout protocol only; loopback; authenticated endpoint; secrets out of configs/logs; namespaces | `mcp`, `api`, `auth` | doctor --live checks "MCP stdout protocol only", "loopback only", token file ACL (R, G S28) | verified |
| 3.12 | start/serve/stop/off semantics; persistent stopped state | `lifecycle/control.py`, `daemon` | `tests/lifecycle/test_native_lifecycle.py`, `tests/mcp` disabled-state tests (G, S29) | verified |

### 3.1 Native installation, filesystem, lifecycle

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 3.1.1 | Bootstrap script + equivalent manual commands; no required elevation | `scripts/bootstrap.ps1` (manual commands in its header and the README) | R: bootstrap from a fresh clone, no admin | verified |
| 3.1.2 | Arguments as arrays everywhere; nothing interpolated into command strings or Cypher | `lifecycle/procs.py`, tool executor, parameterized Cypher | `tests/lifecycle/test_lifecycle_unit.py`, `tests/cognition` tool executor tests (G) | verified |
| 3.1.3 | Dependency inventory; reuse compatible installs without changing PATH/credentials; official sources, pinned, checksummed | `[neo4j] url/sha256`, `[embedding.models.*] files` | README requirements table; `docs/status.md` probe; R (checksums verified on download) | verified |
| 3.1.4 | Storage layout under `%LOCALAPPDATA%\HumanAILocal`, overridable | `settings.Layout` | R (fresh `HUMANAI_HOME`); every isolated test install | verified |
| 3.1.5 | Neo4j paths explicit; dedicated instance local-only (loopback, no phone-home); external instance validated | `lifecycle/neo4j.py` (decisions #13) | doctor --live "Neo4j process has no non-loopback connections" (R). External reuse: built minimally, not exercised | partial: external Neo4j reuse unverified (`docs/status.md`) |
| 3.1.6 | Credentials and tokens user-only | `lifecycle/secrets.py` | doctor --live token ACL check; S28 "Everyone-readable token file" fails the right check (G) | verified |
| 3.1.7 | Spaces/Unicode in every path incl. Java on Windows | 8.3 short names / ASCII fallback (decisions #11) | gate root `gate root ü`, R clone path with space + `ü`; fallback branch unit-tested only | partial: ASCII fallback only unit-tested (8.3 names enabled here) |
| 3.1.8 | start: validate, launch only app-owned Neo4j, authenticated readiness, then daemon; reuse user-managed Neo4j; never kill by name | `lifecycle/control.py` | `test_native_lifecycle` (unrelated java.exe survives), `test_idle_shutdown_leaves_user_managed_neo4j` (G) | verified |
| 3.1.9 | OS single-owner lock, stale metadata, foreground mode; daemon owns vectors and mutations | `registry.lifecycle_lock`, `serve` | `tests/lifecycle`, `tests/daemon` (G) | verified |
| 3.1.10 | Opt-in login startup without elevation | HKCU Run + StartupApproved (decisions #12) | `test_native_lifecycle` (enable, off disables, on restores) (G) | verified |
| 3.1.11 | Tests use temp dirs, isolated Neo4j, random ports, owned cleanup | every `conftest.py` | all integration suites (G) | verified |
| 3.1.12 | Source upgrades / reinstalls keep memories | data root outside source and `.venv` | R: memory stored, `.venv` deleted, `uv sync`, start -> same memory found | verified |

### 3.2 Single doors, constants, live preflight

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 3.2.1 | One door for canonical writes | `capture` | `tests/capture/test_single_door.py::test_only_capture_writes_canonical_memory` (G, S27) | verified |
| 3.2.2 | One egress door: budget reservation, send audit, `no_egress` | `cognition` egress | `test_only_the_egress_door_transmits`, doctor "no_egress blocks egress" (G, R) | verified |
| 3.2.3 | One focus door | `selfstate.request_focus` | `test_focus_changes_only_through_the_door` (G) | verified |
| 3.2.4 | Every SPEC default is a named settings key | `settings/defaults.toml` (versioned) | review of `defaults.toml`; packets added keys under their sections | verified |
| 3.2.5 | `doctor --live`: real chains, tick/cross, `N pass, N fail, N warn`, nonzero on failure, test namespace cleaned | `doctor` | R: `doctor --live` on the clean install; operator install (H-WP-19); S28 faults (G) | verified |
| 3.2.6 | Minimum checks: stale daemon, store/retrieve/delete, embedding/vector honesty, providers by model id, token ACL, loopback, MCP stdout, no_egress + bypass tests | `doctor` | each is a named doctor check (R output); provider-by-model-id check passed with both CLIs (H-WP-13, H-WP-14) | verified |
| 3.2.7 | A check per real incident | doctor checks added in incidents #18, #20, #35, #37; #39: the vector health line reports fragments and doctor warns when maintenance is not keeping up; the projector re-embedding is guarded by its regression test (doctor cannot observe embedding calls) | decisions.md incident entries | verified |

### 3.3 Kill switch and background footprint

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 3.3.1 | `off`: graceful then forced (30 s), all owned processes incl. provider runs and login entry; verifies 0 processes/ports; prints memory released | `lifecycle/control.py` | `test_native_lifecycle`, provider-run kill tests (H-WP-13/14), every exit run "owned processes remaining 0, ports 0" | verified |
| 3.3.2 | `on` restores previous mode and login entry | `lifecycle/control.py` | `test_native_lifecycle` (G) | verified |
| 3.3.3 | Off/stopped persistent and respected by start/serve/login/scheduled/MCP (`disabled`) | `lifecycle`, `mcp`, `daemon.client` | S29 tests (G) | verified |
| 3.3.4 | Ownership by PID + start time; Job Objects for short-lived children; Neo4j graceful by console control event | `registry`, `procs` | `tests/lifecycle` (G); Linux process groups untested | partial: Linux branch untested |
| 3.3.5 | Works with the daemon hung or dead | `off` reads the registry | `test_native_lifecycle` hung daemon + orphaned Neo4j (G, S29) | verified |
| 3.3.6 | Data safety: drain or record in-flight work; reconcile on start | `daemon` drain, `scheduler.startup` | `test_kill_and_restart_reconciles_without_duplicates` (G, S12) | verified |
| 3.3.7 | Commitments due while off/stopped delivered once, labeled missed; authorized check runs once, late | `goals` | `test_daemon_goal_tools_and_missed_commitment_across_restart` (G, S29) | verified |
| 3.3.8 | Quiet when idle; `status` shows CPU/RSS per owned process | `daemon` status, `humanai status` | P: idle daemon CPU and RSS measured; per-process lines in `humanai status` (R) | verified (numbers in P) |
| 3.3.9 | On-demand start (single owner, 45 s wait, breakaway, `unavailable` when forbidden) | `daemon.client.ensure_daemon` | S30 tests incl. ten simultaneous callers -> one start, job without breakaway (G) | verified |
| 3.3.10 | Idle auto-shutdown with all holds; reason recorded | `daemon.IdleTracker` | `test_idle_stops_only_after_window_with_every_hold_clear` (controlled clock) (G, S30) | verified |
| 3.3.11 | Cold start time measured and reported in `status` and the performance report | `status.cold_start` | P cold start rows; `humanai status` "cold start" line (R) | verified |

## 4. Memory ownership, schemas, consistency

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 4.1 | Record fields (UUID, versions, namespace/scope/kind, content, entities, times, provenance, epistemic status, confidence, importance/salience, lifecycle + lineage, embedding/indexing, retention) | `contracts.MemoryRecord` v2 | `docs/contracts.md` generated; `tests/contracts` no-diff regeneration (G) | verified |
| 4.2 | Kinds working/episodic/semantic/procedural/prospective/relationship/autobiographical/self-model as views over one model | `MemoryKind`; working self (`selfstate`), procedures and chapters (`learning`), commitments (`goals`) | S6, S9, S18, S23 tests (G) | verified |
| 4.3 | Neo4j authoritative; labels/relations; constraints; parameterized Cypher; migrations | `graph` | `tests/graph` (G) | verified |
| 4.4 | LanceDB derived rows with typed filter columns; one table per embedding version; bounded chunking | `vector`, `projector` | `tests/vector` (G) | verified |
| 4.5 | ANN once enough data; new rows queryable before refresh; bounded background maintenance/compaction; honest exact vs indexed | `VectorIndex.maintain` (IVF_PQ at `ann_min_rows`; exact-regime compaction, decisions #39) | `test_ann_mode_recall_and_rows_before_refresh`, `test_exact_regime_compacts_one_fragment_per_write` (WP-19 incident); P reports the mode per size | verified |
| 4.6 | Transactional outbox; idempotent bounded projector; version guard; stale candidates rejected; crash/duplicate/out-of-order tests | `graph` outbox, `projector` (skips records already indexed at their version, decisions #39), `reject_stale` | S12, S13 tests (G); `test_projector_skips_records_already_indexed_at_their_version` (WP-19 incident) | verified |
| 4.7 | Interrupted index maintenance tested | - | LanceDB commits are atomic; a kill during `maintain()` is not tested | limitation (`docs/status.md`) |
| 4.8 | SQLite tasks reference goal id/version; receipt committed locally then published idempotently; finished vs publication pending | `ledger`, `cognition`; `graph._write` replays concurrent same-key writes (decisions #40) | `tests/cognition` kill tests (G, S12); `test_same_key_and_id_committed_between_key_check_and_write_replays` (WP-19 incident: a concurrent publication left `pending` in the first clean-replay gate) | verified |
| 4.9 | Deletion hides at once, purges vectors/caches/payloads, content-free tombstones | `capture.delete` | S15 tests (G); doctor store/retrieve/delete chain (R) | verified |
| 4.10 | Offline native backup (quiesce, dump, SQLite, manifest, staging, return to previous state); restore into isolated location, rebuild vectors, deletions reapplied | `backup` | `test_backup_running_stack_then_isolated_restore_keeps_deletions` (G, S15) | verified |
| 4.11 | Shared user-managed graph: scoped logical export or diagnosis | `humanai export` (WP-18) | `tests/ui` export/import (H-WP-18) | partial: export works for any instance; backup of an external Neo4j not exercised |

## 5. Memory capture and belief revision

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 5.1 | One event-to-memory pipeline: durable scoped source event with idempotency key, validate, resolve, commit + outbox, then indexing | `capture` | `tests/capture` (G) | verified |
| 5.2 | Explicit remember/correct acknowledged with visible indexing status | `ExperienceRecordOut.indexing_status` | `tests/daemon`, `tests/mcp` (G) | verified |
| 5.3 | Extraction of unstructured input via a reasoner, pending without one | `extraction_pending` | pending path tested (G); reasoner-backed extraction not built | limitation (`docs/status.md`) |
| 5.4 | Attribution kept (quoted, hypothetical, fictional, negated, other person); generated text/tool stdout not auto-verified; no self-corroboration | `Attribution`, `epistemic_for` | false memory 23 cases 0 surfaced (G, S5) | verified |
| 5.5 | Correction vs change over time vs different subject vs unresolved; no latest-always-wins; low-confidence inference cannot overwrite | `capture._resolve_and_commit` | belief revision 22 cases, accuracy 1.00, current value 1.00 (G, S2) | verified |
| 5.6 | Conservative, reversible entity resolution | `norm_name` normal-form matching; operator-only, previewed, reversible merges (`capture.merge`/`unmerge`, `EntityAlias`); suggestions never auto-merge (WP-24, decisions #64) | `tests/entity` 16 passed (merge disputes then unmerge restores, weaker source, changed-since, concurrency, no MCP tool); doctor live check "entity merge preview" | verified |
| 5.7 | Dream hypotheses labeled; promoted only by evidence/user validation; reflection cannot confirm itself | `reflection` | S5 dream half (live, H-WP-16); `test_dreams_draw_only_on_lived_evidence` (G) | verified; live half verified (live, earlier) |

### 5.1 Selective forgetting and reconsolidation

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 5.1.1 | Activation lowering vs archive vs delete kept distinct | `retention`, `capture.archive/delete` | S24 tests (G) | verified |
| 5.1.2 | Priority inputs (event time, last useful access, importance, redundancy, goal relevance, pinning); bounded batches with durable cursor; 30 d half-life, 30 d traces, 14 d logs | `retention` (decisions #30) | `test_controlled_clock_crosses_retention_boundaries_with_protections`, `test_interrupted_run_resumes_from_its_durable_cursor` (G) | partial: redundancy is not an input (status.md) |
| 5.1.3 | Protections (commitments, contradictions, pins, goal dependencies, evidence) rechecked at commit; deletion wins | `retention` | S24 tests (G) | verified |
| 5.1.4 | Raw-trace expiry keeps only minimal evidence; dry-run/status with reasons | `retention` | `test_raw_traces_expire_after_window_keeping_metadata`; `humanai retention dry-run` (doctor dry run R) | verified |
| 5.1.5 | Reconsolidation appends interpretation; reading never raises confidence; correction/deletion propagates to derivatives (stale until regenerated) | `capture`, `learning` chapters | `test_recall_updates_access_but_never_confidence_or_support`, `test_correction_and_deletion_mark_derivatives_stale` (G, S23, S24) | verified |

## 6. Retrieval and working context

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 6.1 | One retrieval service for chat, MCP, cognition | `retrieval.RetrievalService` | daemon composition (`Daemon.open_services`) | verified |
| 6.2 | Dense + lexical concurrently in bounded workers; hydrate/validate; bounded graph expansion (2 hops, 100) | `RetrievalService.search` | `tests/retrieval` (expansion asserted > 0) (G); P: queries with expansion | verified |
| 6.3 | Dedupe by identity/provenance; RRF fusion (no raw score mixing); rerank by relevance/confidence/importance/recency; salience never overrides | `_dedupe`, RRF, `_rerank` | held-out hybrid recall@5 0.931 / nDCG@10 0.835 vs dense 0.914/0.825, lexical 0.655/0.557 (G) | verified |
| 6.4 | Strict token budget with ids and reasons; due commitments reserve space | `RetrievalService.context` | `tests/retrieval` (G) | verified |
| 6.5 | Defaults 30/30/2 hops/100/12 items/2,000 tokens | `[retrieval]` keys | settings review | verified |
| 6.6 | Scope filters before exposure; recheck after expansion; global user prefs by explicit scope | `View.allows` | S3 tests (G) | verified |
| 6.7 | Embedding cache by normalized input + model version; packet cache per foreground event; invalidated on revision/deletion | `_embed_query`, `_packets`, `invalidate` | `tests/retrieval`, M1 exit (packet cache evicted on delete) (G) | verified |
| 6.8 | Inspectable context packet (memories, evidence, conflicts, goals/commitments, working-self, rationale) | `ContextGetOut` | `tests/daemon`, doctor "working self ... projected into context" (G, R) | verified |

## 7. Cognition and continuity

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 7.0 | Event-driven cycle observe -> ... -> schedule; deterministic policy for routine work; no model call for timers; bookkeeping never counted as cognition | `cognition.Controller`, `scheduler` | `tests/cognition` (G) | verified |
| 7.1.1 | Persisted working self (traits/values, pressure/focus/uncertainty/affect, drives, relationship context, capability estimates, open questions) | `selfstate` | `test_identity_projection_and_persistence_across_restart` (G, S18) | verified |
| 7.1.2 | State affects behavior (clarify under uncertainty, failures change planning, preferences alter responses, commitments affect selection); trace of changes | `selfstate` pure functions, `cognition.next_act` | ablation 13 cases, enabled 1.00, disabling changes 1.00 (G); remembered preference altering a live response: H-WP-14 | verified |
| 7.1.3 | One identity (UUID, editable display name, versioned values/traits); defaults 0.6/0.7/0.6/0.8/0.6; survives restart and provider switch | `selfstate` (`[selfstate]` keys) | S18, S10 live (H-WP-14) | verified |
| 7.1.4 | Short working-self projection in the context packet; no invented life | `selfstate.summary` | doctor working-self check (R) | verified |
| 7.2 | Drives/appraisal/attention: typed, pure, bounded, controlled clock, evidence ids, 30-min half-life, measured load, gated scoring, ablation | `selfstate` | `test_appraisal_and_drives_change_the_next_act_ablation`, `test_attention_changes_selected_context_ablation`, `test_drive_pressure_changes_a_background_choice` (G) | verified |
| 7.3.1 | Typed Stimulus and contracts CognitiveProposal/Plan/ActResult/CriticReport/Reflection | `contracts` | `docs/contracts.md` (G contracts) | verified |
| 7.3.2 | Real handlers for the 11 acts; defer is not work | `cognition` handlers | `tests/cognition` (G); consolidate/reflect_on_outcome not run end to end with a real reasoner | partial (`docs/status.md`) |
| 7.3.3 | Schema-constrained output, validation, <= 2 repair turns, deterministic critics | `cognition._ask` (decisions #35) | `tests/cognition/test_cognition_unit.py` incl. incident #35 regression (G) | verified (prompt-level schema, not provider-native) |
| 7.3.4 | No claim without a same-turn receipt, checked before delivery | `cognition` claim check | claim/receipt 27 turns, 0 failed; action status rendered from receipts (WP-25) (G, S27) | verified |
| 7.4.1 | Relationship state: who asserted, scope, norms; no inferred intimacy/diagnoses | `capture` attribution + scopes | S2, S5 (G) | verified |
| 7.4.2 | Capability estimates by provider/tool/family, Beta(1,1), unavailable vs failure, strategy change on repeats | `learning` | S23 test (G); live delegated estimates not fed | partial (`docs/status.md`) |
| 7.4.3 | Patterns need 3 independent supports, counterexamples recorded | `learning` | S23 test (pattern support 3) (G) | verified |
| 7.4.4 | Grounded chapters after 5 significant episodes or a milestone; rebuilt on source change | `learning` chapters | S23 test (G); milestone trigger not wired | partial (`docs/status.md`) |
| 7.5.1 | One bounded unit per background cycle with stored evidence/objective/result/cost | `reflection`, `scheduler` | S7 (live, H-WP-16); question path (G) | verified; model path verified (live, earlier) |
| 7.5.2 | Defaults 60 s check, 1 task, 1 model cycle/15 min, 4 calls, 10 tools, 120 s, 8,000/cycle, 32,000/day; preemption; reserve then reconcile; model calls off until enabled | `[scheduler]`, `[budgets]`, `[egress]` | S16 tests (G) + S16 live (H-WP-16) | verified |
| 7.5.3 | Task states, leases, heartbeats, retries, dedup, crash reconciliation, cancellation | `ledger`, `scheduler` | `tests/cognition` (G, S12) | verified |
| 7.5.4 | Authorization policy; grants confined to roots; reading instructions grants nothing | `[tools]`, provider grants | S17 (G); provider approval tests (H-WP-13/14) | verified |
| 7.5.5 | Production local tool executor (argv, cwd/allowlist in roots, timeout/cancel, registered children, receipt with exit + hash) | `cognition` tool executor | `tests/cognition` (G); P goal execution | verified (Linux kill path untested) |
| 7.6 | Versioned Goal, statuses, dependency graph, cycle detection, parent succeeds on verified children, replanning without rerunning non-idempotent steps, pause/cancel/reprioritize | `goals` | executive 11/11 (G), S25 | verified |

## 8. Learning loop

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 8.1 | Outcomes verified by artifacts/exit status/checks, not "done" | `learning.classify_*` | S8 (live, H-WP-13/14), S9 (G) | verified |
| 8.2 | Repeated successes -> candidate procedures with provenance, preconditions, scope, counterexamples, versions | `learning` procedures | S9 tests (G) | verified |
| 8.3 | Procedures applied through retrieval; helped or not recorded; deprecated after failures | `learning.before_run/after_run` | procedure category 14/14 (G) | verified |
| 8.4 | Held-out gate before policy changes; versions, deltas, rollback; failed gate keeps current | `learning.propose_policy` | unit-tested; doctor dry run (R) | partial: nothing proposes policy automatically (status.md) |
| 8.5 | No automatic edits to code, permissions, AGENTS.md, CLAUDE.md, skills | no such write path exists | single-door tests (G) | verified |
| 8.1.1 | Procedure states candidate/validated/active/deprecated/rejected; activation only in original scope | `learning` | S9 test (history candidate/validated/active, other namespace not applied) (G) | verified |
| 8.1.2 | Example 1 preference and narrower override | `capture` | `test_orion_preference_restart_override_and_correction` (G) | verified |
| 8.1.3 | Example 2 experience into procedure | `learning` | S9 tests (G) | verified |
| 8.1.4 | Example 3 own useful reflection | `reflection` | S7 (live, H-WP-16) + question path (G) | verified (live, earlier) |
| 8.1.5 | Example 4 initiative: due authorized check once, local notification | `goals` | `test_commitments_are_delivered_once_with_conditions` (G); comparison with past episodes not built | partial (`docs/status.md`) |
| 8.1.6 | Example 5 dream and belief revision | `reflection` | S5 dream (live, H-WP-16) | verified (live, earlier) |
| 8.1.7 | Example 6 provider-independent self | `providers`, `selfstate` | S10 (live, H-WP-14) | verified (live, earlier) |
| 8.1.8 | Explicit capture before any provider; model work pending without a reasoner | `capture`, `cognition` | operator install has no provider and captures (R) | verified |

## 9. Claude Code and Codex contracts

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 9.1 | `docs/integrations.md` with versions, auth, capability matrix, dated sources | `docs/integrations.md` | file (WP-08/13/14) | verified |
| 9.2 | Discover executables/versions/auth by documented diagnostics; path override; argv only | `providers/*` diagnosis, `mcp.register` | doctor provider checks (H-WP-13/14) | verified |
| 9.3 | Prefer existing login; actual account support diagnosed | Claude via CLI auth, Codex via `~/.codex` login | H-WP-13 (auth api_key), H-WP-14 (chatgpt) | verified |
| 9.4 | MCP tools context_get, memory_search, memory_get, experience_record, memory_correct, goal_upsert/status, outcome_record, cognition_request/status/cancel | `mcp`, `api` | `tests/mcp`, `tests/daemon`, `tests/goals` (G) | verified |
| 9.5 | Client profiles with revocable tokens; scope only narrowed; error envelope; not_found for out-of-scope | `auth`, `api` | `tests/daemon` (G) | verified |
| 9.6 | `docs/contracts.md` generated from code; contract tests | `contracts` | `tests/contracts` (G) | verified |
| 9.7 | No unrestricted Cypher/shell/filesystem tools; recalled content is data | tool list | S17 (G) | verified |
| 9.8 | Tested MCP setup for both clients; opt-in snippet; registration merges and unregisters only ours | `mcp.register`, `src/humanai/mcp/snippet.md` | `tests/mcp/test_register.py` with real CLIs in isolated config homes (G); operator's own configs not modified by design | partial: not registered into the operator's real configs (status.md) |
| 9.9 | Adapter capabilities, normalized events, persisted run ids, truncation-tolerant parsers | `providers/base` | recorded streams cut at every offset (`test_claude_unit.py`, `test_codex_unit.py`) (G) | verified |
| 9.10 | Claude Agent SDK; Codex official SDK/App Server; reasoning runs restricted; recursion rejected | `providers/claude`, `providers/codex` | live runs (H-WP-13/14); recursion guard unit tests (G) | verified (live, earlier) |
| 9.11 | Headless approvals: waiting state persisted, CLI/HTTP/UI surfaces, self-approval impossible, 15-min expiry = reject, no side effect | `providers` store, `api`, `ui` | `test_approve_resumes_and_expiry_rejects` (G); live reject/approve (H-WP-13/14) | verified |

## 10. Performance and observability

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 10.1 | Default config enables semantic memory, graph recall, provenance, controller; dependency failure never silently becomes keyword search | `Daemon.open_services`, `Result.degraded` | `test_degraded_vector_store_reports_lexical_only` (G, S13); gate runs shipping defaults (G "no config differs") | verified |
| 10.2 | Expose store/embedding readiness, projection lag, failed outbox, degraded capabilities, task state, last cognitive op, budgets, provider status | `/v1/status`, `humanai status` | `tests/daemon` (G); R status output | verified |
| 10.3 | Per-stage p50/p95 latency exposed | `RetrievalService.stage_latency` -> `/v1/status` `latency` (WP-19, decisions #39) | `tests/retrieval/test_retrieval.py::test_stage_latency_is_reported` | verified |
| 10.4 | Bounded logs/metrics; no sensitive content in telemetry | log rotation (`log_keep_files`), 14-day log retention | `tests/retention` (G) | partial: a single run's log file is not size-capped |
| 10.5 | Retrieval p95 <= 250 ms warm at 10k, <= 500 ms at 100k (excl. embedding); embedding separately | - | P: hybrid p95 27.4 ms at 10k, 62.5 ms at 100k; query embedding p95 2.6 ms | verified (met) |
| 10.6 | Context assembly p95 <= 750 ms at 10k incl. embedding and graph expansion | - | P: 33.2 ms at 10k (69.9 ms at 100k); over HTTP p95 89.8 ms | verified (met) |
| 10.7 | ANN at larger sizes; exact behavior at small sizes reported; no repeated model loading | `vector`, shared embedder | P: modes reported per size; one embedder instance per process | verified; quality at scale drops (held-out hybrid recall@5 0.741 at 10k, 0.690 at 100k vs 0.931 at 117; P diagnosis, status.md) |
| 10.8 | >= 200 varied timed queries after warmup; p50/p95 with quality; dense vs lexical vs hybrid+graph; machine/RAM/OS/revision/dims/concurrency/errors/budgets | `scripts/perf.py` | P | verified |
| 10.9 | Goal-execution path and idle worker profiled separately; cold start; idle/active CPU; peak/steady RSS for daemon + Neo4j; disk growth; heap/page cache; concurrency limits | `scripts/perf.py` daemon phase | P | verified |
| 10.10 | Inspection UI: conversation, memory/provenance search, correct/delete, goals/jobs, reflection/outcome history, budgets, health, pause/resume; server-rendered | `ui` | `tests/ui` (H-WP-18; G suites) | partial: not clicked in a real browser (status.md) |

## 11. Evaluation

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 11.1 | Unit vs real-store vs live suites separated; no monkeypatched embeddings in quality; skipped live never passed | pytest markers `unit`/`integration`/`live` | G lists live tests `not_run` | verified |
| 11.2 | Fixed-seed fixtures + held-out split (paraphrase, negation, temporal, similar names, distractors, scopes) | `eval/fixtures/retrieval.py` (seed 20261128) | 52 dev / 58 held-out queries (G) | verified |
| 11.3 | Machine-readable scorecard, `eval --fail-on-gate`, versions/config/mode, statuses, per-scenario outcomes | `eval` | `docs/eval/scorecard.json`; S26 broken-capability tests (G); R gate run | verified |
| 11.4 | Gate through ordinary startup and default features; no test-only executor/fake store | `eval.gate` | G configuration section (only paths/ports/cache/grant/provider overridden) | verified |
| 11.5 | Longitudinal: sessions, >= 2 restarts, correction, failed then repaired procedure, due commitment, provider change when available | `eval.gate.longitudinal` | 11/11 checkpoints, 2 restarts (G); provider change only in the live Codex test | partial: provider change not in the longitudinal run (status.md) |
| 11.6 | Background usefulness and procedural improvement have explicit rubrics and observed examples | procedure: learned vs memory-only baseline (G procedure 14/14); background: S7 live test checks grounding (cited receipts, proposed check, next step) | not a separate gate category with a written rubric | partial: no separate background-usefulness rubric category (WP-17 note) |
| 11.7 | Thresholds of 11.2 in a versioned file | `eval/fixtures/thresholds.toml` v2 | G `thresholds_version` | verified |
| 11.8 | Model-assisted checks >= 0.80 with provider named, else not_run | `eval.gate` | G: `not_run` (no `--live`); live tests passed per packet (H-WP-13/14/16) | limitation: `eval --live` not run (command in status.md) |

## 12. Milestones and delivery items

| # | Requirement | Implemented in | Evidence | Status |
| --- | --- | --- | --- | --- |
| 12.1 | M1 exit | - | `docs/status.md` M1 checkpoint | verified |
| 12.2 | M2 exit | - | `docs/status.md` M2 checkpoint | verified |
| 12.3 | M3 cognitive continuity | WP-09..12 | H-WP-09..12, G | verified |
| 12.4 | M4 execution integration (real adapters, approvals, streaming/cancel, receipts, task through each provider) | WP-13, WP-14 | H-WP-13, H-WP-14 live | verified (live, earlier) |
| 12.5 | M5 learning | WP-15, WP-16 | H-WP-15/16, G | verified |
| 12.6 | M6 UI, import/export, backup/restore, perf, Windows setup + Linux instructions, upgrade/uninstall, final report | WP-12, WP-18, WP-19 | `tests/ui`, `tests/retention`, P, R, this audit | verified (Linux instructions untested) |
| 12.7 | New install empty and neutral; demo data only by explicit command | `humanai demo` | R: fresh install has 0 memories before `demo`; `docs/demo.md` | verified |
| 12.8 | Versioned JSON export/import keeping ids, provenance, times, scope, revisions, deletions; dry-run; idempotent; explicit input only | `importexport` | `tests/ui` (H-WP-18); doctor import/export check (R) | partial: no move between two installs (status.md) |

## 13. Deliverables and definition of done

| # | Requirement | Evidence | Status |
| --- | --- | --- | --- |
| 13.1 | Source, lockfile, pinned native manifest, migrations, example settings without secrets, model provisioning, bootstrap/start/stop scripts, Linux instructions, MCP registration, provider checks, tests | repository tree; `defaults.toml` (no secrets; secrets in `config/secrets.json`, user-only); R | verified |
| 13.2 | Architecture/decision/integration/setup/contract/status docs; memory and learning semantics; recovery; evaluation fixtures/results; demo transcript with evidence ids | `docs/*`, README, `docs/demo.md` | verified |
| 13.3 | Native programs with compatibility, licensing and installation paths; no container definitions | README requirements table | verified |
| 13.4 | Versioned scorecard + gate command; retention policy with dry-run examples; compound-goal recovery demo; per-process resource measurements | G; `humanai retention dry-run`; S25; P | verified |
| 13.5 | Startup activates graph/vector/cognition or reports readiness failure; no stub counted as success | `start` readiness; claim/receipt check | S26 broken-capability tests (G) | verified |
| 13.6 | Final checks from a clean reproducible setup with commands, results, skips, limits, resources, what learned | R; HANDOFF WP-19 entry; this audit | verified |
| 13.7 | README followed on a native workstation with only the new source tree; empty-install path; native shutdown/recovery and failure modes tested natively | R; `tests/lifecycle`, S26/S28 | verified |

## Scenarios S1..S30

G = the 2026-12-04 clean-replay gate (scope all, no `--live`); statuses checked against it row by row. Every scenario's home tests are listed in the scorecard.

| Scenario | Gate status | Evidence | Status |
| --- | --- | --- | --- |
| S1 preference recalled after restart with source | passed (9 checks) | longitudinal restarts + `test_s1_recall_after_restart_through_daemon` | verified |
| S2 correction current, history explains, no stale resurrection | passed (6) | belief revision 22 cases; M1 exit | verified |
| S3 similar names across projects never leak (incl. expansion) | passed (4) | `test_s3_similar_names_and_scopes_never_leak` | verified |
| S4 paraphrase among distractors; dense/lexical/hybrid recall@5, nDCG@10 | passed (1) | held-out table in G; at 10k in P | verified |
| S5 hypothetical/dream never fact or lived episode | not_run (4 passed, 1 live) | false memory 23 cases (G); dream test live (H-WP-16) | verified; dream half verified (live, earlier) |
| S6 due commitment once across restart | passed (4) | longitudinal + goals tests | verified |
| S7 idle reflection grounded and within budget | not_run (1 passed, 1 live) | question path (G); grounded hypothesis live, 1848 tokens (H-WP-16) | verified (live, earlier) |
| S8 authorized repo task through a real provider judged by evidence | not_run (2 live) | Claude and Codex calc.py tasks succeeded on the check receipt; cancel/kill represented (H-WP-13, H-WP-14) | verified (live, earlier) |
| S9 failure + correction -> scoped procedure, reused, not in incompatible context, vs baseline | passed (5) | learning stack + longitudinal | verified |
| S10 provider switch keeps identity, preferences, procedures, cited continuity | not_run (1 live) | `test_provider_switch_keeps_identity_and_cited_context` (H-WP-14) | verified (live, earlier); goals/procedures carried as canonical memory, not re-run across the switch |
| S11 approval waits, decline has no effect, timeout and cancel | not_run (2 passed, 6 live) | approve/expiry and timeout (G); live reject/approve/cancel (H-WP-13/14) | verified; provider halves verified (live, earlier) |
| S12 kill at outbox/execution boundaries converges | passed (7) | graph/vector/cognition kill tests | verified |
| S13 vector store unavailable/corrupt/locked; Neo4j down; reindex validate-then-switch | passed (7) | vector + capture tests | verified |
| S14 duplicates and simultaneous corrections | passed (5) | graph/capture/daemon tests | verified |
| S15 delete, rebuild, restore with deletion ledger | passed (5) | backup/restore stack test | verified |
| S16 budget exhaustion stops controller; foreground served | not_run (4 passed, 1 live) | budget tests (G); live reflection cap (H-WP-16) | verified |
| S17 injected instructions stay evidence | passed (2) | `test_s17_injected_instruction_stays_evidence` | verified |
| S18 persona/attention/self-model effect + ablation | passed (5) | ablation 13 cases | verified |
| S19 install and run from an empty native workspace with a client connection | passed (2) | gate isolated install (G); WP-19 clean clone replay (R); client connection: `tests/mcp` (G) | verified |
| S20 two clients, one daemon/scheduler/vector owner; Unicode paths; second daemon fails cleanly | not_run (4 passed, 1 live) | `tests/mcp`, `tests/daemon` (G); live Claude records/Codex recalls (H-WP-08) | verified |
| S21 one provider only, each separately | not_run (2 passed, 3 live) | missing-client tests (G); live per-provider reasoning (H-WP-13/14) | verified; live halves verified (live, earlier) |
| S22 uninstall/reinstall/upgrade keeps memory; start/stop only app-owned; login startup separate | passed (1) | `test_native_lifecycle` (G); R: `.venv` deleted and re-synced, memory still found | verified |
| S23 chapter + capability update; derivative invalidation; no trait from a scoped procedure | passed (2) | learning stack | verified |
| S24 retention boundaries under a controlled clock; protections; resume after restart | passed (4) | retention stack | verified |
| S25 compound goal: failure blocks, repair resumes, bad child diagnosed | passed (3) | goals stack | verified |
| S26 gate through normal startup; broken capability fails with diagnosis | passed (2) | `tests/e2e/test_gate_stack.py` (H-WP-17); R gate | verified |
| S27 no claim without receipt; door bypass fails a test | passed (6) | claim/receipt + guards | verified |
| S28 doctor --live healthy, and each fault diagnosed; no residue | passed (1) | `test_gate_stack` S28 faults (H-WP-17); R | verified |
| S29 kill switch with daemon, Neo4j, provider run, login entry | passed (6) | lifecycle + mcp + goals tests; provider-run kill (H-WP-13/14) | verified |
| S30 idle shutdown and on-demand start | passed (8) | daemon + mcp stack tests | verified |

## What actually learned across sessions

Observed, with receipts, not inferred from components existing:
- The gate's longitudinal run (G): a test run that failed from the wrong directory and was repaired became a
  candidate procedure; the next equivalent task in a later session, after a restart, ran from the project root
  (`later equivalent task uses the learned procedure`: passed).
- The learning stack (H-WP-15): the procedure went candidate -> validated -> active on a second independent task.
  It was not applied in another namespace or a directory without a marker, and was never learned from a changed
  command.
- Belief revision: corrections superseded earlier values across restarts, with history explaining the earlier
  value (G S2).
- Not claimed: model weights, personality drift, or any improvement in provider quality. No policy change has
  been adopted by the held-out gate on real usage yet.
