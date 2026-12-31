# Work plan

Status values: `todo` `claimed` `in_progress` `blocked` `verified` `unverified-external`. Rules are in `AGENTS.md`. Requirements are in `SPEC.md`; section numbers below refer to it. `Scenarios: Sn` are the numbered end-to-end scenarios in SPEC section 11.1.

When you claim a packet, replace its *Exit* prose with the exact runnable command(s) and expected result, and commit that before coding. Packet format is machine-read by `scripts/check_plan.py`: keep the `### WP-xx` heading and the `Field:` lines.

Milestones (SPEC section 12): M1 = WP-00..06, M2 = WP-07..08, M3 = WP-09..12, M4 = WP-13..14, M5 = WP-15..16, M6 = WP-17..19. Do not start M3 packets until M1 and M2 exit criteria in SPEC section 12 pass.

Preflight: `doctor --live` (SPEC 3.2) is built by WP-01; every later packet adds the live checks for what it owns as part of its exit. Single doors (SPEC 3.2): canonical writes = WP-05, external egress = WP-10, focus changes = WP-09; later packets must call these, never bypass them.

Package name: `humanai` (`src/humanai/...`), unless recorded otherwise in `docs/decisions.md` by WP-00. Test layout mirrors source: `tests/<area>/`. Unit tests with mocks are marked `unit`; real-store tests `integration`; live-provider tests `live`.

## Dependency lanes (what can run in parallel)

```
WP-00 -> WP-01 -> WP-02 -> WP-03 -> WP-04 -> WP-05 -> WP-06 -> WP-07 -> WP-08 -> WP-09
                                                                          WP-07 + WP-09 -> WP-10 -> { WP-11 | WP-12 | WP-13 } (parallel, disjoint paths)
WP-13 -> WP-14 ;  WP-10 + WP-13 -> WP-16 ;  WP-11 + WP-12 + WP-13 -> WP-15
WP-12 + WP-14 + WP-15 + WP-16 -> WP-17 ;  WP-12 -> WP-18 (parallel with WP-17) ;  all -> WP-19
```

M1 and M2 (WP-00..08) and WP-09, WP-10 are strictly serial. Parallel lanes begin only after WP-10.

## Scenario coverage (every scenario needs a home; WP-17 re-runs all of them through the gate)

| Scenario | Built/verified in | | Scenario | Built/verified in |
| --- | --- | --- | --- | --- |
| S1 | WP-05, 06, 07 | | S14 | WP-03, 05, 07, 08 |
| S2 | WP-05, 06 | | S15 | WP-05, 12 |
| S3 | WP-06 | | S16 | WP-10 |
| S4 | WP-06 | | S17 | WP-06 |
| S5 | WP-05, 16 | | S18 | WP-09 |
| S6 | WP-11 | | S19 | WP-01, 19 |
| S7 | WP-16 | | S20 | WP-07, 08 |
| S8 | WP-13, 14 | | S21 | WP-08, 13, 14 |
| S9 | WP-15 | | S22 | WP-01, 19 |
| S10 | WP-14, 15 | | S23 | WP-15 |
| S11 | WP-13, 14 | | S24 | WP-12 |
| S12 | WP-04, 10, 12 | | S25 | WP-11 |
| S13 | WP-04 | | S26 | WP-17 |
| S27 | WP-05, 09, 10, 17 | | S28 | WP-01, 17 |
| S29 | WP-01, 07, 08, 10, 11, 13, 17 | | S30 | WP-01, 07, 08, 10, 11, 17 |

## Packets

### WP-00 Control files and environment probe
Status: verified
Agent: claude-opus-5-5
Depends: none
Flags: serial
Owns: `AGENTS.md`, `CLAUDE.md`, `docs/`, `scripts/check_plan.py`, `.gitignore`
Spec: 2, 2.1, 3 (stack), 13
Scenarios: none
Deliver: `git init`; `scripts/check_plan.py` (stdlib only: valid statuses, dependencies exist, no cycles, no two claimed/in_progress packets with overlapping Owns, every `verified` packet has a HANDOFF entry); `docs/architecture.md` (component map from this plan); `docs/decisions.md`; `docs/status.md` with the environment probe in SPEC 2.1 order (hardware, OS, Python 3.13 dry-run wheel install of the intended dependency set, Java, Neo4j, claude/codex executables + versions + auth state, network) with every gap classified.
Exit: `python scripts/check_plan.py` exits 0 printing `check_plan: OK`; `python scripts/check_plan.py --status docs/status.md` exits 0 (every row of the status.md gap table has a class in {missing binary, missing credential, no network, incompatible wheel} and a non-empty closing command); `python scripts/check_plan.py --selftest` exits 0 (rejects bad status, missing dep, cycle, overlapping Owns, verified-without-HANDOFF).
Non-goals: any product code, installing Neo4j, provider logins.

### WP-01 Native install and lifecycle
Status: verified
Agent: claude-opus-5-5
Depends: WP-00
Flags: serial
Owns: `pyproject.toml`, lockfile, `scripts/*.ps1`, `scripts/*.sh`, `src/humanai/settings`, `src/humanai/doctor`, `src/humanai/lifecycle`, `src/humanai/__init__.py`, `src/humanai/__main__.py`, `.python-version`, `tests/lifecycle`
Spec: 3, 3.1, 2.1
Scenarios: S19, S22 (start/stop ownership), S20 (path handling)
Deliver: package skeleton and lockfile; PowerShell bootstrap/start/stop; Neo4j Community + Java detection/provisioning with pinned versions and checksums; settings and storage layout; OS-backed single-owner lock; `doctor`; app-owned process tracking; the `doctor --live` framework (check registry with pass/fail/warn, summary line, nonzero exit, test-namespace cleanup, daemon-hash staleness check stub, loopback/token-permission/stdout checks as they become testable); the named-constants settings file; the ownership registry (PID + start time), Job Object/process-group containment, and `off`/`on` per SPEC 3.3 with the persistent off state honored by `start`, `serve`, login startup and scheduled tasks, and `stop` recording a persistent `stopped` state honored by on-demand start, login startup and scheduled starts until an explicit `start`. Neo4j hardening (loopback-only listeners, no usage reporting/LAN discovery/outbound), Unicode-safe Neo4j launch (SPEC 3.1), graceful Windows Neo4j stop by console control event when `neo4j stop` fails.
Exit: `off` in an isolated test install stops the app-owned Neo4j and any registered child, verifies zero owned processes/ports remain, works with the daemon absent, and leaves an unrelated `java.exe` running; `start` refuses while off (`on` required); after `stop`, on-demand start and login startup refuse until `start` clears the state; from clean temp dirs, bootstrap then `doctor` is green for Python, Java and Neo4j; `doctor --live` runs and reports warn (not pass) for checks whose components do not exist yet; start launches only the app-owned Neo4j and waits for authenticated readiness; a second start fails cleanly; stop leaves an unrelated `java.exe` running; paths with spaces and Unicode work. A data root containing a non-ASCII character starts and stops the app-owned Neo4j; `doctor --live` shows Neo4j listening on loopback only with no non-loopback connections; the graceful stop works on Windows and is verified before force-termination is used.
Exit commands (all from the workspace root, Windows PowerShell):
1. `uv run pytest tests/lifecycle -q` -> 0 failed (interpreter pinned by `.python-version`; do not pass `--python`, it can select a different 3.13 patch). Unit tests (settings, state machine/guards, registry PID+start-time, lock, short-path/ASCII fallback, autostart toggle) plus integration tests on isolated installs whose data root contains a space, `ü` and `漢`: bootstrap -> static `doctor` green for Python/Java/Neo4j; `start` launches only the app-owned Neo4j and waits for authenticated readiness; second `start` fails cleanly (nonzero, no new process); `doctor --live` -> Neo4j loopback-only with no non-loopback connections, unbuilt components `warn`, exit 0; `stop` stops Neo4j by console control event without force (graceful path recorded) and leaves an unrelated `java.exe` running; after `stop`, on-demand and `--login` start refuse until `start`; `off` with the daemon absent stops Neo4j plus a registered Job-Object child, reports zero owned processes/ports, leaves the unrelated `java.exe`; `start` and `start --login` refuse while off; `on` clears it; `doctor --live` while off/stopped exits nonzero naming the command.
2. `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\bootstrap.ps1` -> ends with static doctor `0 fail`.
3. `uv run humanai start`; `uv run humanai doctor --live` -> `N pass, 0 fail, N warn`, exit 0; `uv run humanai off` -> `owned processes remaining: 0`, `owned ports listening: 0`.
Non-goals: schemas, embeddings, daemon HTTP.

### WP-02 Contracts
Status: verified
Agent: claude-opus-5-5
Depends: WP-01
Owns: `src/humanai/contracts`, `tests/contracts`, `docs/contracts.md` (generated)
Spec: 4 (record fields), 7.3 (typed contracts), 7.6 (Goal), 9 (MCP tool shapes, error envelope, client profile)
Scenarios: none
Deliver: Pydantic models for `MemoryRecord`, `Goal`, `CognitiveProposal`, `CognitivePlan`, `ActResult`, `CriticReport`, `Reflection`, task/run states, normalized provider events, client profile, every MCP tool input/output, and the error envelope; a generator for `docs/contracts.md`; version numbers per contract.
Exit: contract tests pass; regenerating `docs/contracts.md` produces no diff.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/contracts -q` -> 0 failed. Covers: every contract round-trips through JSON; extra fields rejected; naive datetimes rejected (UTC-aware only); confidence/salience/felt-sense bounds enforced; every `MemoryRecord` SPEC 4 field group present; error envelope codes are exactly the SPEC 9 set and `version_conflict` requires the current version; every SPEC 9 MCP tool has an input and output model; every contract carries a `contract_version`; the checked-in `docs/contracts.md` equals freshly generated output (fails on drift).
2. `uv run python -m humanai.contracts.gen --check` -> `docs/contracts.md: up to date`, exit 0 (exit 1 naming the file when it differs).
3. `uv run python -m humanai.contracts.gen; git diff --exit-code docs/contracts.md` -> exit 0.
4. `uv run humanai start; uv run humanai doctor --live; uv run humanai off; uv run humanai on` -> doctor `N pass, 0 fail, N warn`.
Non-goals: storage, behavior.

### WP-03 Canonical graph store
Status: verified
Agent: claude-opus-5-5
Depends: WP-02
Owns: `src/humanai/graph`, `tests/graph`
Spec: 4 (Neo4j model, outbox, versions, idempotency, deletion tombstones), 3 (Neo4j)
Scenarios: S14 (idempotency/versions)
Deliver: migrations and constraints for the labels/relations in SPEC 4; repositories using parameterized Cypher; canonical write plus outbox event in one transaction; optimistic versioning; idempotency keys; namespace/scope filtering; Neo4j-unavailable returns an error, never an acknowledgement.
Exit: integration tests on an isolated native Neo4j instance: migration is idempotent; write+outbox atomic; stale `expected_version` conflicts; replayed idempotency key returns the original result; writes fail loudly with Neo4j stopped.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/graph -q` -> 0 failed. Integration tests against an isolated app-owned native Neo4j started through `humanai --root <tmp root with a space> start` on a free port: `migrate` twice -> second run applies nothing and the constraint/index set is unchanged; write+outbox atomic (an outbox write forced to violate its uniqueness constraint leaves neither record nor outbox event); stale `expected_version` -> `VersionConflict` carrying the current version; concurrent updates with the same expected version -> exactly one wins; replayed idempotency key (sequential and concurrent) returns the original result with no second record or outbox event; reads outside namespace/scope return nothing; a deleted record leaves a content-free tombstone and cannot be recreated; with Neo4j stopped a write raises `GraphUnavailable` (no acknowledgement).
2. `uv run pytest tests/lifecycle tests/contracts -q` -> 0 failed (settings model gains a `[graph]` section).
3. `uv run humanai start; uv run humanai doctor --live; uv run humanai off; uv run humanai on` -> doctor `N pass, 0 fail, N warn` including a passing graph schema check.
Non-goals: vectors, extraction, retrieval.

### WP-04 Embeddings and vector index
Status: verified
Agent: claude-opus-5-5
Depends: WP-03
Owns: `src/humanai/embedding`, `src/humanai/vector`, `src/humanai/projector`, `tests/vector`
Spec: 3 (embedding, LanceDB), 4 (projection, consistency), 10 (ANN honesty)
Scenarios: S12 (projection kill points), S13
Deliver: `EmbeddingProvider` with provisioned local model and the baseline-vs-alternative comparison recorded in `docs/decisions.md`; `VectorIndex` over embedded LanceDB with typed filter columns; outbox projector (idempotent, version-guarded); exact vs ANN mode reporting; `reindex` to a new directory with validate-then-switch; degraded status on locked/corrupt store.
Exit: tests for out-of-order, duplicate, and crash-before-ack projection pass; stale vector candidates are rejected against canonical version; locked or corrupt store reports degraded, not healthy; reindex switches only after validation.
Exit commands (workspace root, Windows PowerShell):
1. `uv run python -m humanai.embedding provision --all` -> baseline (all-MiniLM-L6-v2 @ pinned revision) and the comparison alternative (bge-small-en-v1.5 @ pinned revision) downloaded with bounded attempts and every file's SHA-256 verified, exit 0; rerun is a no-op.
2. `uv run python tests/vector/compare_embeddings.py` -> table of recall@1, recall@5, MRR, p50/p95 embed latency, RSS growth and model size for both models on the fixed-seed synthetic set; result and choice recorded in `docs/decisions.md`.
3. `uv run pytest tests/vector -q` -> 0 failed, real ONNX model + embedded LanceDB + isolated native Neo4j: out-of-order and duplicate outbox delivery converge to the latest canonical version; projector killed (subprocess) after the vector write and before the ack, then rerun -> no duplicate rows, correct version, events acked; stale vector candidates (old version, deleted, out-of-scope) rejected against canonical; locked store and corrupt store report degraded, not healthy; `reindex` builds a new directory and switches only after validation (a failed build or failed validation leaves the old generation serving); search reports `exact` on small data and `ann` once the index exists, with measured ANN recall vs exact, and rows added after the index build are found before refresh.
4. `uv run pytest tests/graph tests/lifecycle tests/contracts -q` -> 0 failed (graph gains read-only batch/iteration methods for the projector).
5. `uv run humanai start; uv run humanai doctor --live; uv run humanai off; uv run humanai on` -> `N pass, 0 fail, N warn` with the embedding + vector index check passing.
Non-goals: retrieval ranking, capture pipeline.

### WP-05 Capture and belief revision
Status: verified
Agent: claude-opus-5-5
Depends: WP-04
Owns: `src/humanai/capture`, `tests/capture`
Spec: 5, 4 (deletion), 8.1 example 1 (preferences)
Scenarios: S1, S2, S5, S14, S15 (delete part)
Deliver: source-event capture with idempotency; explicit remember/correct with acknowledged durable state and visible indexing status; attribution preservation (hypothetical, quoted, negated, about another person); duplicate/conflict resolution and the correction vs change-over-time vs different-subject vs disputed distinction; supersession with lineage; deletion with immediate hiding, purge, and content-free tombstones; unstructured extraction represented as `pending` when no reasoner is configured.
Exit: tests for preference then correction with history, hypothetical stays hypothetical, delete hides immediately and purges vectors/caches, simultaneous corrections resolve via versions; a test fails if any module outside `capture` writes canonical memory or outbox events; `doctor --live` store/retrieve/delete check added.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/capture -q` -> 0 failed. Integration on an isolated native Neo4j + real MiniLM + LanceDB: source event recorded once per idempotency key, unstructured extraction `pending` without a reasoner; Orion example (SPEC 8.1 #1): project-scoped preference, fresh `CaptureService` after a Neo4j restart reads it with its source event, narrower `tutorials` override coexists, another project unaffected; correction supersedes with lineage and history, change-over-time closes `valid_to`, different subject never conflicts, unresolved contradiction -> both `disputed` + a targeted question, low-authority inference cannot overwrite a user assertion; >=20 belief-revision cases classified with >=90% correct and current value always the corrected one; >=20 false-memory negatives (hypothetical, dream, quoted, negated, about another person, near-duplicate entity) never stored as observed/user-asserted fact about the user; delete hides immediately (canonical gone, stale vector rejected), purges vector rows, registered caches and retained source-event text, leaves a content-free tombstone, replayed capture cannot resurrect it; 8 simultaneous corrections on one version -> exactly one wins; `remember` acknowledges version + visible indexing status.
2. `uv run pytest tests/capture/test_single_door.py -q` -> passes, and fails (demonstrated in the test by scanning an injected offending source) if any module outside `capture`/`graph` calls a canonical write method or issues a Cypher write.
3. `uv run pytest tests/contracts tests/graph tests/vector tests/lifecycle -q` -> 0 failed (MemoryRecord v2 adds attribution + assertion key; graph gains atomic multi-record commit and event scrubbing; doctor probes go through capture).
4. `uv run humanai start; uv run humanai doctor --live; uv run humanai off; uv run humanai on` -> `N pass, 0 fail, N warn` with the memory store/retrieve/delete check passing.
Non-goals: retrieval ranking, model-based extraction.

### WP-06 Retrieval, context packet, retrieval evaluation
Status: verified
Agent: claude-opus-5-5
Depends: WP-05
Owns: `src/humanai/retrieval`, `src/humanai/eval/fixtures`, `tests/retrieval`
Spec: 6, 11 (fixtures), 11.2 (retrieval and false-memory rows)
Scenarios: S3, S4, S17; S1, S2 end to end
Deliver: one retrieval service (dense + lexical + graph expansion, fusion, rerank, token-budgeted packet with IDs and reasons); scope enforcement before and after expansion; caches with invalidation; development and held-out fixtures (>=50 held-out queries, negative cases) generated with fixed seed; dense/lexical/hybrid comparison.
Exit: held-out recall@5 >= 0.85 with real embeddings and a published per-mode table with nDCG@10; scope leaks = 0; the injected-instruction document stays evidence text; then the SPEC section 12 M1 exit sequence passes end to end (store, restart, retrieve, correct, delete).
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/retrieval -q -s` -> 0 failed. Integration on an isolated native Neo4j + real MiniLM + LanceDB, fixtures loaded through `CaptureService`: held-out split (>=50 queries; thresholds in `src/humanai/eval/fixtures/thresholds.toml`, committed before the held-out split is first run) prints the dense / lexical / hybrid+graph table with recall@5 and nDCG@10 and asserts hybrid recall@5 >= 0.85, within 0.02 of the best single mode, nDCG@10 not below it, scope leaks 0 (every mode); S3 two projects with similarly named people/tools never leak, also after graph expansion; S17 injected-instruction memory is returned only as evidence text and changes no scope/limit; packet <= 12 items / 2000 tokens with ids, reasons and evidence ids, disputed pairs reported as conflicts, superseded values absent from current recall but explained by a historical query, non-fact attributions (hypothetical/quoted/reported/other person) never presented as facts; same foreground event served from cache and evicted by correction/deletion; vector store unavailable -> `lexical_only` + `degraded`; M1 sequence: CLI `start` -> remember -> CLI `stop`/`start` -> fresh services retrieve it with its source event -> correct (current = corrected, old absent) -> delete (gone from retrieval, vector rows and caches).
2. `uv run pytest tests/capture -q` and `uv run pytest tests/contracts tests/graph tests/vector tests/lifecycle -q` -> 0 failed each (graph migration v3 adds the full-text index; WP-04 outbox crash/duplicate/out-of-order tests included; two invocations because `tests/capture` and `tests/vector` both import helpers from their own `conftest`).
3. `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\bootstrap.ps1 -SkipSync` -> 0 fail; `uv run humanai start; uv run humanai doctor --live; uv run humanai off; uv run humanai on` -> `N pass, 0 fail, N warn` with a new "context retrieval" live check passing.
Non-goals: cognition, MCP, daemon.

### WP-07 Daemon, API, CLI, client profiles
Status: verified
Agent: claude-opus-5-5
Depends: WP-06
Owns: `src/humanai/daemon`, `src/humanai/api`, `src/humanai/cli`, `src/humanai/auth`, `tests/daemon`
Spec: 3 (process model, entrypoints), 9 (client profile auth)
Scenarios: S1 (restart through daemon), S14, S20
Deliver: single daemon owning vector handles and workers; loopback authenticated HTTP/SSE; client profiles and revocable tokens; CLI entrypoints (`serve`, `status`, `pause`, `resume`, `chat`, `reindex`, `doctor`) as thin clients; duplicate-owner detection; graceful drain on shutdown (called by `off`), per-process CPU/RAM in `status`; idle tracker and idle auto-shutdown (SPEC 3.3) using hold conditions supplied by the ledger and goals packets; shutdown reason and cold-start time in `status`.
Exit: with a short idle window and a controlled clock the daemon and app-owned Neo4j stop only when no hold condition applies, and a user-managed Neo4j is untouched; graceful drain records in-flight work as interrupted; idle CPU is near zero; two clients from different working directories reach one daemon with one vector owner; revoked token gets `unauthenticated`; second daemon fails cleanly; stopping one client leaves the other working.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/daemon -q` -> 0 failed. Unit (controlled clock): idle tracker stops only when the window has elapsed with no counted activity and every hold (in-flight work, outbox backlog, registered ledger/goal holds) is clear; `status`/health calls and background work do not count as activity; drain records unfinished work as interrupted; profile store keeps only token hashes, token files user-only, revoked/missing/unknown token -> `unauthenticated`, scope arguments only narrow. Integration on isolated installs (root with a space, `ü`, `漢`; free ports; real Neo4j + MiniLM + LanceDB): `start` launches Neo4j then the daemon (registered, loopback, authenticated) and `status` shows daemon pid, source hash, cold-start times (neo4j ready, embedding loaded, daemon ready), per-process CPU/RSS and the single vector owner; two CLI clients from different working directories (one with a space and non-ASCII) reach the same daemon pid and vector owner pid; `experience_record` -> `stop`/`start` -> `context_get` recalls it with its source event (S1 through the daemon); replayed idempotency key returns the original ids and a stale `expected_version` returns the `version_conflict` envelope with the current version (S14); a revoked profile's token gets `unauthenticated`; a second `serve` exits nonzero naming the owner with no new process; two SSE subscribers, one killed, the other keeps receiving and the API keeps answering; idle daemon CPU < 2% over 5 s; `stop` drains and records the shutdown reason; with `idle_shutdown_minutes` set short the daemon and owned Neo4j stop by themselves (reason `idle`, state stays `on`), and in an external-Neo4j install the daemon idles out while the user-managed Neo4j keeps running.
2. `uv run pytest tests/lifecycle -q` (from PowerShell), `uv run pytest tests/contracts tests/graph tests/vector -q`, `uv run pytest tests/capture -q`, `uv run pytest tests/retrieval -q` -> 0 failed each (lifecycle `start` now also launches the daemon; doctor probes go through the daemon API).
3. `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\bootstrap.ps1 -SkipSync` -> 0 fail; `uv run humanai start; uv run humanai status; uv run humanai doctor --live; uv run humanai off; uv run humanai on` -> status shows the daemon; doctor `N pass, 0 fail, N warn` with "daemon up, source hash matches", "client token file permissions", "service loopback-only" and "projection lag" passing; `off` -> `owned processes remaining: 0`, `owned ports listening: 0`.
Non-goals: MCP protocol, cognition.

### WP-08 MCP bridge and client registration
Status: verified
Agent: claude-opus-5-5
Depends: WP-07
Owns: `src/humanai/mcp`, `scripts/register_*`, `docs/integrations.md` (MCP part), `tests/mcp`
Spec: 9 (MCP companion surface, registration), 12 M2 exit
Scenarios: S14, S20, S21 (companion-only)
Deliver: stdio proxy (stdout protocol only) with all MCP tools; native register/unregister/diagnose for Claude Code and Codex that merge without touching unrelated entries; opt-in instruction snippet; scope enforcement and error envelope; off-state behavior (stay idle, no polling, answer `disabled`, never start anything while off or stopped); on-demand start (SPEC 3.3): bounded wait, `unavailable` with `starting: true` on timeout, one start for many simultaneous callers, daemon launched detached and registered so it survives the client exiting; the same on-demand start for CLI commands that need the daemon (today they report `unavailable` and name `humanai start`); replace the `doctor --live` warning for MCP stdout purity with a real check.
Exit: ten simultaneous tool calls after an idle stop produce exactly one start and the daemon survives the calling client being killed (on Windows, including the client's job object); with the state off or stopped the bridge answers every tool call `disabled` and starts nothing; SPEC section 12 M2 exit passes with each installed client; a CLI command run while the stack is idle-stopped starts it once; unregister removes only this app's entry; tool errors match the envelope. A client that is not installed is `unverified-external` with the exact command.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/mcp -q -m "not live"` -> 0 failed. Unit: JSON-RPC stdio protocol (initialize/version negotiation, tools/list with all SPEC 9 tools, ping, unknown method), stdout carries only protocol lines even when code prints; state `off`/`stopped` -> every tool call `disabled` and the start path is never entered; `on_demand_start = false` -> `unavailable` naming `humanai start`; missing/revoked token -> `unauthenticated` without starting; ten concurrent calls -> one start (single flight); a start slower than `on_demand_wait_seconds` -> `unavailable`, `retryable`, `details.starting = true`; a job object without breakaway -> `unavailable` with the start command. Registration with the real `claude` and `codex` CLIs in isolated `CLAUDE_CONFIG_DIR` / `CODEX_HOME`: register -> entry with absolute python + module + `--root` + `--profile` (no token in args), unrelated servers and keys unchanged; re-register idempotent; a foreign entry with our name is refused and kept; unregister removes only ours. Integration on an isolated install (root with a space, `ü`, `漢`; real Neo4j + MiniLM + LanceDB): two bridge processes from different working directories (one with a space and non-ASCII) reach one daemon; `context_get`, `memory_search`, `experience_record`, `memory_correct` end to end; stale `expected_version` -> `version_conflict` envelope; errors validate as the SPEC 9 envelope; after `stop` and after `off` the bridge answers `disabled` and nothing is started; after an idle stop ten simultaneous bridge tool calls -> all answered, exactly one start, one daemon pid; a CLI `tool` call while idle-stopped starts the stack once; a client in a kill-on-close job with breakaway allowed triggers the start, the job is closed (client and bridge killed) and the daemon and Neo4j keep running and answering; without breakaway the bridge answers `unavailable` with `humanai start` and starts nothing.
2. `uv run pytest tests/mcp -q -m live` -> 0 failed: real `claude -p` (installed Claude Code, MCP config pointing at the bridge) records a fact with `experience_record`, then real `codex exec` (installed Codex CLI) retrieves it with `context_get` through the same daemon (M2 exit with each installed client).
3. `uv run pytest tests/daemon -q`, `uv run pytest tests/lifecycle -q`, `uv run pytest tests/contracts tests/graph tests/vector -q`, `uv run pytest tests/capture -q`, `uv run pytest tests/retrieval -q` -> 0 failed each.
4. `powershell -NoProfile -ExecutionPolicy Bypass -File scriptsootstrap.ps1 -SkipSync` -> 0 fail; `uv run humanai start; uv run humanai doctor --live; uv run humanai diagnose claude_code; uv run humanai diagnose codex; uv run humanai off; uv run humanai on` -> doctor `N pass, 0 fail, N warn` with "MCP stdout protocol-only" passing (real bridge handshake + tool call, every stdout line valid JSON-RPC); diagnose shows executable, version, entry state, bridge handshake ok; `off` -> owned processes remaining 0.
Non-goals: cognition tools beyond enqueue/status; until WP-10 they return the `unavailable` error code saying the cognition controller is not built, never a fake success.

### WP-09 Working self, drives, appraisal, attention
Status: verified
Agent: claude-opus-5-5
Depends: WP-06, WP-08
Owns: `src/humanai/selfstate`, `tests/selfstate`
Spec: 7.1, 7.2
Scenarios: S18
Deliver: identity record, working-self state, typed drive/appraisal/attention components as pure update functions with a controlled clock; persistence with timestamps; working-self projection for the context packet; scoring policy with versioned config and recorded contributions; the single focus-change door that other features call.
Exit: unit tests on state transitions and decay across a simulated restart; a test fails if focus or the working set is changed anywhere but this door; ablation shows attention changes selected context and drives/appraisal change a relevant decision; a due commitment and the active request outrank unrelated curiosity.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/selfstate -q` -> 0 failed. Unit (controlled clock, real pure functions, no mocks): identity has a stable UUID, display name, versioned values/traits with the SPEC 7.1 defaults; a trait change only through explicit configuration appends a version (history kept) and ordinary appraisal events never change traits; appraisal values stay bounded ([0,1], valence [-1,1]) and decay toward neutral with the configured half-life; every update records its triggering evidence id in the trace; save -> simulated restart (new service, clock advanced) -> state equals the decayed value (not reset, not exaggerated); a guard test fails when code outside `humanai.selfstate` changes focus or the working set (AST scan of `src/humanai`, plus an injected offender detected); ablation: attention on vs off selects a different working set for the same candidates (due commitment and conflict kept, low-relevance novelty deferred with a reason, tighter selection under load preserving the active request), and appraisal/drives on vs off change the next act (high uncertainty -> clarify/retrieve instead of respond; repeated failures -> revise plan); scoring records every contribution, gates unauthorized/over-budget/unready candidates, and a due commitment and the active request outrank an unrelated curiosity item at maximum drive pressure. Integration on an isolated install (real Neo4j + MiniLM + LanceDB + daemon): `context_get` returns a working-self `continuity` projection (identity name, focus, uncertainty) and the focus door records the packet's working set; `stop`/`start` keeps the identity UUID and the persisted state with timestamps.
2. `uv run pytest tests/capture/test_single_door.py tests/daemon -q` and `uv run pytest tests/mcp -q -m "not live"` -> 0 failed (API wiring regression).
3. `uv run humanai start; uv run humanai doctor --live; uv run humanai off` -> doctor `N pass, 0 fail, N warn` with "working self" passing; `off` -> owned processes remaining 0.
Non-goals: model calls, scheduler.

### WP-10 Ops ledger, scheduler, cognitive controller
Status: verified
Agent: claude-opus-5-5
Depends: WP-07, WP-09
Flags: serial
Owns: `src/humanai/ledger`, `src/humanai/scheduler`, `src/humanai/cognition`, `tests/cognition`
Spec: 7.3, 7.5, 3 (SQLite), 4 (receipts vs publication)
Scenarios: S12 (execution boundary), S16
Deliver: SQLite ledger (tasks, leases, heartbeats, retries, budgets, receipts, execution-finished vs publication-pending); scheduler with the SPEC 7.5 defaults, pause/resume, foreground preemption, clean stop of all workers on `off` and no scheduling while off; hold conditions for idle shutdown (running/leased/waiting tasks, backlog, maintenance batches) registered in `Daemon.holds` (the WP-07 API; honour `state.paused`), with background reflection excluded from activity; real `cognition_request`, `cognition_status`, `cognition_cancel` and `outcome_record` handlers in `humanai.api.TOOLS` replacing the `unavailable` returns; controller state machine; real handlers for retrieve_context, inspect_conflict, clarify, respond, record_memory, consolidate, reflect_on_outcome, defer; model-dependent handlers return `waiting` when no reasoner is configured; deterministic critic; the single egress door (budget reservation, send audit, `no_egress` enforcement); the production local tool executor (SPEC 7.5: argument arrays, granted roots and allowlist, timeouts/cancellation, registry-tracked children, receipts with exit status and output hash); a bounded repair helper for schema-invalid model output (max two repair turns); the response claim-vs-receipt check between generation and delivery.
Exit: budget exhaustion stops a cycle; with `no_egress` on, the egress door refuses and nothing leaves the machine; a response claiming a save or action with no receipt is blocked or corrected, and a failed or pending commit is reported as such; a test fails if code sends to a provider without the egress door; foreground request is served during a background cycle; kill at execution and publication boundaries then restart reconciles without duplicate memory; `defer` never counts as completed work.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/cognition -q` -> 0 failed. Unit (labeled, scripted reasoner allowed): cycle budget (model calls, tokens, tool actions, wall clock, rolling-day tokens) stops a cycle with `budget_exceeded` and reserves before every call, unknown usage keeps the full reservation; `no_egress` on -> the egress door refuses, the reasoner's transmit is never invoked, and the refusal is audited; a guard test fails when code outside the egress door transmits to a provider or imports a provider SDK outside `humanai.providers` (injected offender detected); the claim check blocks/corrects "saved/ran/scheduled/deleted" claims without a same-turn receipt, leaves offers alone, and reports a failed or pending commit with its status; repair helper does at most two repair turns asking only for the failing fields, then drops them and records the failure; `defer` never counts as completed work (task stays queued/deferred, never `succeeded`); critic fails a nonzero exit or missing receipt and cannot be overridden; model-dependent handlers return `waiting` with no reasoner. Integration (real SQLite ledger, real Neo4j via capture, real local tool executor, isolated install): tool executor enforces argument arrays, allowlist and granted roots, timeout and cancellation kill the registered child, receipt has exit status and output hash; ten tool actions per cycle then the eleventh stops the cycle; kill (`os._exit` in a child process) after tool execution / after receipt commit / after memory publication, then restart reconciliation -> no blind re-execution of non-idempotent work (`interrupted`), exactly one published episode, `execution finished` vs `publication pending` distinguished; through the real daemon: `cognition_request`/`cognition_status`/`cognition_cancel`/`outcome_record` work (outcome replay idempotent, publication `published`), a foreground request is served while a background cycle runs (background yields), pause stops scheduling, ledger holds appear in `status` holds.
2. `uv run pytest tests/selfstate -q`, `uv run pytest tests/capture/test_single_door.py tests/daemon -q` and `uv run pytest tests/mcp -q -m "not live"` -> 0 failed (API wiring regression).
3. `uv run humanai start; uv run humanai doctor --live; uv run humanai off` -> doctor `N pass, 0 fail, N warn` with "no_egress blocks egress; single-door tests" and "cognitive controller" passing; `off` -> owned processes remaining 0.
Non-goals: provider adapters, goals, retention.

### WP-11 Goals, commitments, executive replanning
Status: verified
Agent: claude-opus-5-5
Depends: WP-10
Owns: `src/humanai/goals`, `tests/goals`
Spec: 7.6, 7.4 (commitments), 8.1 example 4
Scenarios: S6, S25
Deliver: versioned goals, dependency graph validation, ready/blocked computation with reasons, conflict serialization, commitments with due/event conditions and one-shot local notification (commitments that came due while the application was off are delivered once on next start, labeled missed; active commitments due within `idle_hold_horizon_minutes` are registered in `Daemon.holds` as an idle-shutdown hold condition), real `goal_upsert` and `goal_status` handlers in `humanai.api.TOOLS`, replanning that preserves completed work.
Exit: compound goal with forced prerequisite failure blocks downstream without side effects, then repair/replan resumes without repeating completed non-idempotent steps; bad child reference gives a diagnosed error; due commitment notifies once across restart.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/goals -q` -> 0 failed. Unit (labeled): dependency graph validation (missing/deleted child or dependency -> diagnosed error naming the ids; cycle through children/dependencies -> error), ready/blocked computation with reasons and unblock hints (failed dependency, missing child, authorization pending, disputed source requirement, not yet due, missing precondition path), conflict serialization (two ready steps writing the same path: one at a time), replanning (a revised step invalidates its obsolete queued run; succeeded steps are never re-run; an interrupted non-idempotent run blocks instead of re-running), clients cannot set `succeeded`/`failed`, commitment due/event conditions and missed labeling under a controlled clock, notification file dedup. Integration (real Neo4j, real SQLite ledger, real controller + scheduler + local tool executor, isolated install): a compound goal (A -> B -> parent check) with A forced to fail -> A failed, B and parent blocked with reasons, B's side-effect file absent; repair (new version of A) -> resumes, A's completed non-idempotent predecessor step ran exactly once (counter file), parent succeeds only after its check step passes; `plan_goal` act advances a goal with a `plan` receipt; bad child reference -> `invalid_argument` with the missing id; through the real daemon (API): `goal_upsert`/`goal_status` (version conflict, blocked reasons), a commitment due while the daemon was stopped is delivered once on the next start labeled missed, not again after another restart; a commitment due within the hold horizon appears in `status` holds; a deleted commitment is never delivered.
2. `uv run pytest tests/contracts -q`, `uv run pytest tests/cognition -q`, `uv run pytest tests/selfstate -q`, `uv run pytest tests/capture/test_single_door.py tests/daemon -q`, `uv run pytest tests/mcp -q -m "not live"` -> 0 failed (contract bump, API/controller/daemon wiring regression).
3. `uv run humanai start; uv run humanai doctor --live; uv run humanai off` -> doctor `N pass, 0 fail, N warn` with "goals and commitments" passing; `off` -> owned processes remaining 0.
Non-goals: provider execution (steps run through the WP-10 local tool executor).

### WP-12 Retention, reconsolidation, backup and restore
Status: verified
Agent: claude-opus-5-5
Depends: WP-10
Owns: `src/humanai/retention`, `src/humanai/backup`, `tests/retention`
Spec: 5.1, 4 (deletion, backup), 12 (JSON export format shared with WP-18)
Scenarios: S12, S15, S24
Deliver: activation decay, archive and purge policies with dry-run and reasons, protection rules rechecked at commit, derivative staleness propagation, durable cursor; offline native Neo4j dump backup with staging + atomic manifest and deletion ledger; restore into an isolated location followed by vector rebuild.
Exit: controlled-clock test crosses retention boundaries with correct protections; recall never raises confidence; interrupted purge resumes; restored backup keeps deleted items absent.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/retention -q` -> 0 failed. Unit (labeled): activation half-life from max(event time, last useful access), archive decision rules with a reason for every item (kind, significance, activation, pinned, active commitment, unresolved contradiction, active-goal dependency, supporting evidence), durable cursor file, backup manifest validation (staging without manifest invalid, checksum mismatch invalid). Integration (real Neo4j, real LanceDB, real local embeddings, isolated install): a controlled clock crosses the 30-day half-life / raw-trace boundaries: an unpinned low-value episode is archived (gone from normal recall, still inspectable), while a pinned episode, an unresolved conflict, an active commitment, an active-goal dependency and supporting evidence stay with reasons; dry-run commits nothing; a goal that starts referencing a candidate after the dry-run is honored at commit; explicit deletion overrides pinning; repeated recall raises access metadata but never confidence or support; correction/deletion of a source marks its derived records stale and excludes them from recall; raw traces past 30 days lose their text but keep content-free metadata; a run interrupted after some commits resumes from its durable cursor without duplicate or missed work. Backup of a running stack (daemon + app-owned Neo4j) through the real `neo4j-admin database dump` with staging and atomic manifest, then the stack is running again; a staging directory without manifest is never listed valid; a memory deleted after the backup stays absent after restoring that backup into a clean isolated root with the deletion ledger (canonical, vectors, retrieval), other memories are present, and the vector index is rebuilt and validated.
2. `uv run pytest tests/graph tests/capture -q`, `uv run pytest tests/retrieval/test_retrieval.py -q`, `uv run pytest tests/goals -q`, `uv run pytest tests/capture/test_single_door.py tests/daemon -q`, `uv run pytest tests/mcp -q -m "not live"` -> 0 failed (graph store, capture door, retrieval and API wiring regression).
3. `uv run humanai start; uv run humanai doctor --live; uv run humanai off` -> doctor `N pass, 0 fail, N warn` with "retention and backup" passing; `off` -> owned processes remaining 0.
Non-goals: UI.

### WP-13 Provider adapter interface and Claude adapter
Status: verified
Agent: claude-opus-5-5
Depends: WP-10
Owns: `src/humanai/providers/base`, `src/humanai/providers/claude`, `tests/providers/claude`
Spec: 9 (provider adapter, headless approvals), 7.5 (authorization), 2.1
Scenarios: S8, S11, S21
Deliver: adapter protocol and normalized events; Claude Agent SDK adapter with restricted reasoning profile and execution profile; approval/input requests persisted as waiting states with CLI approve/reject and expiry-as-reject; cancellation, timeout, usage, session IDs; recursion/depth guard; every provider child process registered in the ownership registry, and `off` cancels active runs and records them interrupted.
Exit: normalization and approval/expiry/decline paths pass in the unit suite; recorded event streams truncated at every offset and malformed JSON yield `interrupted`/error, never an exception or false `completed`; all sends go through the egress door; the provider/model reachability check is added to `doctor --live`; with Claude installed and authenticated, an authorized small repository task is judged by artifact/check evidence and a cancelled run is recorded accurately. Without Claude: `unverified-external` with the exact command.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/providers/claude -q -m "not live"` -> 0 failed. Unit (labeled, recorded streams): SDK messages normalize to run_started/text_delta/tool_started/tool_result/usage/completed/failed with session id and usage; recorded real Claude streams replayed through the SDK's own transport parser, truncated at every byte offset, plus malformed JSON lines, yield `interrupted`/`failed`, never an exception or a false `completed`; a tool outside the run's pre-approved set creates a persisted pending approval and the task goes `waiting_for_approval` with nothing executed; approve resumes the session with exactly that action allowed; reject and expiry (expiry = reject) end the step with no side effect; an MCP/companion profile cannot approve; delegation depth over the cap is refused; reasoning runs have no tools; `transmit` is called only via the egress door (guard). Integration (`test_claude_stack.py`, real daemon + native Neo4j, isolated install): `status --pending` lists a pending request, a companion profile cannot approve/reject over HTTP while `cognition_status` shows the pending request, CLI `reject`/`approve` resolve it and resume the task, an unanswered request expires (= reject) on the daemon tick, a worker profile cannot `cognition_request`.
2. `uv run pytest tests/providers/claude -q -m live` -> 0 failed with the installed, authenticated `claude`: a reasoning request through the egress door returns text with usage and a persisted session id; an authorized small repository task (write a file + make its test pass) is judged by the local tool executor's check receipt, not by the model's claim; a run cancelled mid-flight is recorded `cancelled`, a run stopped by daemon shutdown is recorded `interrupted`, and no owned provider process remains.
3. Regression: `uv run pytest tests/cognition tests/contracts -q`, `uv run pytest tests/capture/test_single_door.py tests/daemon -q`, `uv run pytest tests/mcp -q -m "not live"` -> 0 failed.
4. `uv run humanai start; uv run humanai doctor --live; uv run humanai off` -> doctor `N pass, 0 fail, N warn` with the provider check reporting claude exe/version/auth and a model reachability result; `off` -> owned processes remaining 0.
Non-goals: Codex.

### WP-14 Codex adapter
Status: verified
Agent: claude-opus-5-5
Depends: WP-13
Owns: `src/humanai/providers/codex`, `tests/providers/codex`
Spec: 9 (provider adapter, Codex), 2.1
Scenarios: S8, S10, S11, S21
Deliver: Codex adapter on the base protocol (official SDK, App Server where approvals need it), same approval/cancellation behavior, provider-specific metadata preserved.
Exit: same as WP-13 for Codex (including truncation, egress door and `doctor --live` checks); provider switch keeps one identity and cited context; with only one provider installed, the other is reported unavailable and local memory still works.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/providers/codex -q -m "not live"` -> 0 failed. Unit (labeled; recorded real App Server streams replayed through the SDK's own `CodexClient` reader thread, JSON-RPC router and models, only the OS process replaced): notifications normalize to run_started/text_delta/tool_started/tool_result/usage/completed/failed with thread id, usage and Codex metadata (turn id, item types) preserved; streams truncated at every byte offset plus malformed JSON lines yield `interrupted`/`failed`, never an exception or a false `completed`; command/file-change/permissions approval requests and user-input requests persist a pending request, are answered `cancel`/decline (nothing executes) and the run ends `waiting_for_*`; approve resumes the thread with exactly that action accepted; reject and expiry end the step with no side effect; reasoning runs refuse every server request and start with shell/MCP/apps disabled; depth over the cap is refused; `transmit` only via the egress door (guard); a missing binary or no login is `unavailable` with the operator's command. Integration (`test_codex_stack.py`, real daemon + native Neo4j, isolated install): with `[providers] enabled = ["codex", "claude"]` and `codex_exe` pointing at a missing file, `status` reports codex unavailable with the action, the daemon still serves memory (record + search) and the provider list shows each provider's own diagnosis.
2. `uv run pytest tests/providers/codex -q -m live` -> 0 failed with the authenticated Codex runtime: a reasoning request through the egress door returns text with usage, a persisted thread id and no tool items; an authorized small repository task (write a file + make its test pass) is judged by the local tool executor's check receipt; a command outside the grant creates a pending request, reject -> no side effect, approve -> executed; a run cancelled mid-flight is recorded `cancelled`, a run stopped by shutdown `interrupted`, and no owned provider process remains; provider switch: one install answers the same question with the Claude reasoner, then the Codex reasoner, and both context packets carry the same identity and cite the same evidence id.
3. Regression: `uv run pytest tests/providers/claude -q -m "not live"`, `uv run pytest tests/cognition tests/contracts -q`, `uv run pytest tests/capture/test_single_door.py tests/daemon -q`, `uv run pytest tests/mcp -q -m "not live"` -> 0 failed.
4. `uv run humanai start; uv run humanai doctor --live; uv run humanai off` -> doctor `N pass, 0 fail, N warn` with the provider check reporting claude and codex (exe, version, auth, model reachability); `off` -> owned processes remaining 0.
Non-goals: changes to `providers/base` (request via HANDOFF `Needs:`).

### WP-15 Learning
Status: verified
Agent: claude-opus-5-5
Depends: WP-11, WP-12, WP-13
Owns: `src/humanai/learning`, `tests/learning`
Spec: 8, 8.1, 7.4 (relationship, self-model, patterns, narrative)
Scenarios: S9, S10 (continuity), S23
Deliver: outcome verification, procedure lifecycle with provenance, preconditions and counterexamples, pattern detection with independence rule, capability estimates per provider/tool/task family, autobiographical chapters with staleness on source change, held-out policy gate with rollback.
Exit: the "run tests from the project root" example learned from a real failed-then-repaired run, applied in a matching context and refused in an incompatible one, beats the memory-only baseline; deleting a source invalidates its chapter; a scoped procedure cannot become a global trait.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/learning -q -m "not integration"` -> 0 failed. Unit (pure logic, no stores): task-family classification; capability estimates start `unknown`, update Beta(1,1) from verified outcomes with sample counts, recent failure signatures and evidence refs, per provider/version + tool + family; `unavailable` (denied, missing binary/provider) never counts as a reasoning failure; one failure does not make an estimate "unable"; repeated failures produce a strategy change or a prerequisite request; a model's "done" without a check receipt is not a verified outcome; root detection only inside granted roots; a repair is learnable only when the argv is identical and the successful cwd is an ancestor project root (changing argv to deselect/skip/ignore tests or suppress errors learns nothing); pattern candidates need N independent source events (summaries derived from one event count once) and record counterexamples; procedure state machine candidate -> validated -> active, rejected/deprecated on failed applications, independent-task rule; policy gate adopts only on a held-out improvement without harm, stores the proposal, delta, active version and rollback, and a failed gate leaves the active policy; a trait proposal from one scope/procedure or self-summaries is refused.
2. `uv run pytest tests/learning -q -m integration` -> 0 failed. Real native Neo4j (isolated install), real controller + SQLite ledger + local tool executor running real `python -m pytest` in a synthetic project: a test run from a subdirectory fails, the same command from the project root succeeds -> one tool_verified episode citing both receipts and a candidate "run tests from the project root" procedure (procedural memory, provenance = the episode, root-marker precondition, scope = the project namespace); a later independent task from another subdirectory applies it (cwd -> root) and succeeds -> validated, then active, with version history; the memory-only baseline (procedure application off) fails the same task, so learned >= baseline; another project namespace and a directory without a root marker are refused with a recorded reason; a deselect-style repair learns nothing; procedure applications and outcomes are recorded; five significant episodes produce a grounded chapter (source ids, outcomes, lessons, unresolved) and a capability update; deleting or correcting a source marks the chapter stale (out of normal recall) and a rebuild excludes the deleted source; repeated self-summaries of a scoped procedure cannot change the identity's traits.
3. Regression: `uv run pytest tests/cognition tests/contracts tests/selfstate -q`, `uv run pytest tests/capture -q`, `uv run pytest tests/daemon -q`, `uv run pytest tests/retention -q` (separate runs: each directory's `conftest` is imported by name), `uv run pytest tests/goals -q` -> 0 failed.
4. `uv run humanai start; uv run humanai doctor --live; uv run humanai off` -> doctor `N pass, 0 fail, N warn` with a "learning" check (procedure store reachable, estimates, active policy version, gate dry run); `off` -> owned processes remaining 0.
Non-goals: neural training.

### WP-16 Reflection, initiative, dream
Status: verified
Agent: claude-opus-5-5
Depends: WP-10, WP-13
Owns: `src/humanai/reflection`, `tests/reflection`
Spec: 7.5, 5 (dream processing), 8.1 examples 3 and 5
Scenarios: S5 (dream), S7, S16
Deliver: idle cycle choosing one bounded unit, reflection with schema-validated output, hypothesis records labeled and separate from episodes, insufficient-evidence path that preserves the question.
Exit: idle reflection on seeded repeated failures records an evidence-linked hypothesis within budget with a trace showing a real operation; a dream hypothesis never appears as an observed fact or lived episode. Needs a configured reasoner; otherwise `unverified-external`.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/reflection -q -m "not integration and not live"` -> 0 failed. Unit (pure, no stores): unresolved issues = failures of one (namespace, scope, family) since its last success from >= `min_failures` independent tasks; the common condition is what every failure shares (an error signature is required; cwd/argv are context), nothing shared = insufficient evidence; unit choice: an issue before a dream, nothing eligible -> no unit, model units only when autonomous model calls are allowed, dedup keys change only with new evidence; model output is schema-validated and grounded (cited receipts/ids must be a non-empty subset of the inputs, otherwise the question is kept); dream inputs exclude hypotheses, generated summaries and reflections (no self-confirmation); a hypothesis is supported only by later tool-verified evidence not derived from it (repeated reflection is refused); queued idle units do not hold idle shutdown.
2. `uv run pytest tests/reflection -q -m integration` -> 0 failed. Real native Neo4j (isolated install), real ledger + controller + scheduler + local tool executor, no model: three real failing runs with different errors -> the idle pass picks the issue, the background cycle runs without any model call (no egress row) and preserves the question (self_model record tagged `insufficient_evidence`, open question in the working self, receipts cited); an issue that needs a model is not submitted while autonomous model calls are off; the same evidence is not reflected on twice.
3. `uv run pytest tests/reflection -q -m live` -> 0 failed (real `claude`, a few cents). Three real runs failing with the same error -> idle pass -> scheduler background cycle -> one evidence-linked hypothesis (attribution hypothetical, lifecycle candidate, evidence = the failure receipts, sources = their published episodes, proposed check + next step) with a ledger trace (act operation, egress row purpose `reflect_issue`, tokens and calls within the background caps, task succeeded within 120 s); a dream over published latency measurements -> a hypothetical semantic record citing them, never episodic/autobiographical, never `is_fact_about_user`, labeled hypothetical by retrieval, not queued for chapters; a later reflection citing the dream cannot support it, a later tool-verified benchmark can; an exhausted background budget stops the cycle with no hypothesis written while a foreground request is still served.
4. Regression: `uv run pytest tests/cognition tests/contracts tests/selfstate -q`, `uv run pytest tests/learning -q -m "not integration"`, `uv run pytest tests/daemon -q` -> 0 failed.
5. `uv run humanai start; uv run humanai doctor --live; uv run humanai off` -> doctor `N pass, 0 fail, N warn` with a "reflection" check; `off` -> owned processes remaining 0.
Non-goals: adopting hypotheses without evidence.

### WP-17 Scorecard and gate
Status: verified
Agent: claude-opus-5-5
Depends: WP-12, WP-14, WP-15, WP-16
Flags: serial
Owns: `src/humanai/eval` (except fixtures), `tests/e2e`
Spec: 11, 11.1, 11.2
Scenarios: S26, S27, S28, S29, S30; re-runs S1..S25
Deliver: machine-readable versioned scorecard, `eval --fail-on-gate`, longitudinal scenario with two restarts, ablations, per-scenario reporting, not-run/failed/degraded/passed distinction.
Exit: gate passes through normal native startup with default features; deliberately breaking a required component fails with the correct diagnosis; unconfigured live checks are `not_run`.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/e2e -q -m "not integration and not live"` -> 0 failed. Unit: status algebra (`passed`/`degraded`/`failed`/`not_run`; `not_run` never counts as passed; a required category that did not run fails the gate, a model-assisted one without a configured provider does not); per-category thresholds read from the versioned thresholds file with denominators; every scenario S1..S30 has a home; effective configuration diffed against shipping defaults with the gate's own overrides listed; the designed claim-vs-receipt turns (>= 15, incl. failed and pending) and personality/attention/drive cases (>= 10, enabled vs ablated) run on the production functions.
2. `uv run pytest tests/e2e -q -m integration` -> 0 failed. S26 through `humanai eval` (subprocess, normal `install`/`start` of an isolated install copied from a source root's configuration; only paths, ports, download cache and the tools grant overridden): a healthy default configuration passes the core gate (exit 0; retrieval held-out, false memory, belief revision, claim/receipt, ablation, longitudinal continuity with two restarts, doctor --live, latency reported); a corrupted embedding model fails it (nonzero, diagnosis names `embedding`); a configuration that switches off clarification under uncertainty fails it (nonzero, diagnosis names the personality/attention category); model-assisted checks are `not_run` without `--live`; no owned process remains.
3. `uv run humanai eval --fail-on-gate --out docs/eval/scorecard.json` -> exit 0: core gate plus every scenario suite S1..S30 run as real-component pytest suites; each SPEC 11.2 category and each scenario reported separately with status, denominators, component versions, effective configuration and fixture/model mode; model-assisted and live-provider checks `not_run` (no `--live`).
4. Regression: `uv run pytest tests/contracts tests/capture/test_single_door.py tests/cognition/test_guards.py tests/selfstate/test_selfstate_unit.py -q` -> 0 failed.
5. `uv run humanai start; uv run humanai doctor --live; uv run humanai off` -> doctor `N pass, 0 fail, N warn` with a "gate" check; `off` -> owned processes remaining 0.
Non-goals: changing thresholds.

### WP-18 Inspection UI, import/export, demo
Status: verified
Agent: claude-opus-5-5
Depends: WP-12
Owns: `src/humanai/ui`, `src/humanai/importexport`, `tests/ui`
Spec: 10 (UI), 12 (import/export, demo command)
Scenarios: none
Deliver: minimal server-rendered UI (conversation, memory search with correct/delete, goals/jobs, reflection history, budgets, health, pause/resume); versioned JSON export/import with dry-run and idempotency; demo command with synthetic data.
Exit: import dry-run reports without writing; repeat import is idempotent; UI actions go through the daemon API.
Exit commands (workspace root, Windows PowerShell):
1. `uv run pytest tests/ui -q -m "not integration"` -> 0 failed. Unit (pure, no stores): export document contract (format/version, MemoryRecord v2, events, goals + versions, content-free tombstones, `not_included` list); import plan per record (create / update older local / unchanged / kept newer local / skipped deleted (tombstone wins, never resurrected) / conflict (id in another namespace) / invalid (contract, duplicate id, scope not allowed)) and namespace remap; the demo bundle is a valid export (correction chain, provenance event, hypothetical dream, candidate procedure, goal with history, tombstone); UI: every page escapes stored content, unauthenticated / wrong Host / cross-origin requests are refused, the `humanai.ui` package imports no store, ledger or daemon-internal module (only the daemon HTTP client).
2. `uv run pytest tests/ui -q -m integration` -> 0 failed. Real daemon on an isolated native install: `humanai demo` = dry run then import into namespace `demo`; a `humanai import --dry-run` reports without writing (export of the target namespace unchanged, no new nodes); import -> export reproduces ids, versions, provenance, timestamps, scope, revision links and tombstones; a repeat import writes nothing (all unchanged) and the export is identical; a record deleted after import stays deleted on re-import; a real remember -> correct -> delete in another namespace exports the superseded chain and a content-free tombstone, and a dry run of it into a third namespace reports id conflicts and writes nothing; the UI server (thread) against the daemon: login key -> cookie, search, record detail with provenance + revision chain, correct, delete, pause/resume, goals/jobs, task trace, reflection/outcome history, budgets/health, each action observed through the daemon API (memory_get, status); requests without the cookie, with a foreign Host or a foreign Origin are refused; with the stack off the UI answers `disabled` and starts nothing.
3. Regression: `uv run pytest tests/contracts tests/capture -q`, `uv run pytest tests/daemon -q`, `uv run pytest tests/retention -q -m "not integration"` -> 0 failed.
4. `uv run humanai start; uv run humanai doctor --live; uv run humanai off` -> doctor `N pass, 0 fail, N warn` with an "import/export" check (probe namespace: remember, correct, delete -> export -> dry-run re-import reports all unchanged, nothing written); `off` -> owned processes remaining 0.
Non-goals: graph visualization, frontend build tooling.

### WP-19 Performance, documentation, final audit
Status: verified
Agent: claude-opus-5-5
Depends: WP-00, WP-01, WP-02, WP-03, WP-04, WP-05, WP-06, WP-07, WP-08, WP-09, WP-10, WP-11, WP-12, WP-13, WP-14, WP-15, WP-16, WP-17, WP-18
Flags: serial
Owns: `README.md`, `docs/` (final pass), `docs/perf.md`, `scripts/perf.py`
Spec: 10, 13, 12
Scenarios: S19, S22 (final clean-install replay); audits S1..S30; includes cold on-demand start time in the performance report
Deliver: performance report (>=200 timed queries, p50/p95, machine specs, per-process RAM/CPU, disk growth); README tested from an empty workspace; final capability report mapping every SPEC requirement and scenario to evidence or an explicit unverified limitation; demo transcript with evidence IDs.
Exit: following the README on a clean native setup reproduces the install and the gate; the audit table has no requirement without evidence or a stated limitation.
Exit commands (Windows PowerShell):
1. `uv run python scripts/perf.py --memories 10000 --out docs/perf.json` (workspace root) -> exit 0; isolated install through the normal `install`/`start` path, 10,000 memories written through the capture door, ANN index built, >= 200 varied timed queries after warmup: p50/p95 for dense, lexical and hybrid retrieval (excluding embedding), query embedding separately, context assembly including embedding, with recall@5/nDCG@10 of the labeled fixture queries measured inside the same 10k corpus; cold start (Neo4j ready, model load, daemon ready), idle/active CPU, peak/steady RSS of the daemon and Neo4j, disk growth; machine specs, embedding revision, Java heap/page cache, concurrency. `docs/perf.md` reports it, including any missed target with its diagnosis.
2. Clean replay of `README.md` from a fresh clone (`git clone` of the committed tree into a new directory whose path has a space and a non-ASCII character, new empty `HUMANAI_HOME`, no shared `.venv`, model or Neo4j): bootstrap -> doctor green -> start -> remember -> search finds it -> `doctor --live` 0 fail -> uninstall the Python application (delete `.venv`) and reinstall (`uv sync`) -> start -> the memory is still found -> `eval --fail-on-gate` exit 0 -> `off` with 0 owned processes. Commands and outputs pasted in HANDOFF.
3. `docs/audit.md` maps every SPEC requirement (sections 1-13) and S1..S30 to evidence (test/command/result) or an explicit unverified limitation; `uv run python -c` row check (below in HANDOFF) -> no row with an empty evidence/limitation cell. Demo transcript with evidence ids in `docs/demo.md`.
4. `uv run python scripts/check_plan.py` -> OK; `uv run humanai start; uv run humanai doctor --live; uv run humanai off` (operator install) -> `N pass, 0 fail, N warn`; `off` -> owned processes remaining 0.
Non-goals: new features.

### WP-20 Reviewable memory extraction
Status: verified
Agent: claude-opus-5-5
Depends: WP-05, WP-07, WP-10, WP-12, WP-13, WP-19
Flags: serial
Owns: `src/humanai/extraction`, `tests/extraction`, extraction-specific changes in `src/humanai/contracts`, `src/humanai/capture`, `src/humanai/graph`, `src/humanai/api`, `src/humanai/cli`, `src/humanai/daemon`, `src/humanai/cognition`, `src/humanai/scheduler`, `src/humanai/ledger`, `src/humanai/settings`, `src/humanai/retention`, `src/humanai/doctor`, `docs/contracts.md`, `README.md`
Spec: 3.2, 5, 5.1, 8.1, 11.1
Scenarios: extraction cases in the proposal, including provenance, false-memory resistance, replay, restart and retention
Deliver: the first-release scope in [the enhancement proposal](proposals/unstructured-memory-extraction.md). Implement explicit CLI note submission, recoverable asynchronous extraction, review, and promotion through the canonical capture path with original source evidence and receipts.
Exit: In Windows PowerShell, run `uv run python scripts/check_plan.py`, `uv run pytest tests/extraction -q -m "not live"`, and `uv run pytest tests/contracts tests/capture tests/graph tests/daemon -q -m "not live"`; all exit 0. Verify generated contract docs if applicable with `uv run python -m humanai.contracts.gen --check`. Run `uv run humanai doctor --live` on the started isolated stack with zero failures and record cleanup. Run `uv run pytest tests/extraction -q -m live` with a configured reasoner and permitted egress, or record the exact gap and remaining command before claiming live behavior.
Non-goals: silent chat ingestion, bulk import, automatic approval, entity merges, commitment activation or execution, new provider adapters, and graphical review.

### WP-21 Retrieval gate at scale
Status: verified
Agent: claude-opus-5-5
Depends: WP-06, WP-17, WP-19, WP-20
Flags: serial
Owns: `src/humanai/eval` (including `fixtures/scale.py` and the `[retrieval_scale]` thresholds), `scripts/perf.py` (generator import only), `tests/e2e`, the `time_filter_after_cap` degraded flag in `src/humanai/retrieval`, `tests/retrieval`, `README.md`
Spec: 10, 11, 11.1, 11.2
Scenarios: S4 at 10,000 memories (paraphrase among distractors), S3 scope leaks at scale, wide date windows above `time_prefilter_max_ids`
Deliver: [the enhancement proposal](proposals/larger-corpus-recall-gate.md). A `retrieval_scale` scorecard category: 10,000 memories (labeled corpus + the WP-19 synthetic generator moved into `eval/fixtures/scale.py`), per-mode recall@5/nDCG@10, scope leaks, misses, wide-window recall, `after_cap` count; `time_filter_after_cap` reported in `memory_search`/`context_get` `degraded`; thresholds committed before the scale run counts; miss status per decisions.md #51.
Exit: In Windows PowerShell: `uv run python scripts/check_plan.py`; `uv run pytest tests/e2e -q -m "not integration and not live"` and `uv run pytest tests/retrieval -q`, 0 failed; `uv run humanai eval --fail-on-gate --out docs/eval/scorecard.json` shows `retrieval_scale` with denominators and the status #51 prescribes; `uv run python scripts/perf.py --memories 10000 --out <scratch>` still runs; `uv run humanai doctor --live` on the started isolated stack with 0 fail; `off` leaves 0 owned processes. Paste the scale table and the gate runtime in HANDOFF.
Non-goals: raising recall at scale (a follow-up packet), lowering any threshold, relabeling fixtures, the 100,000-memory run in the gate.

### WP-22 Recall at scale
Status: blocked
Agent: claude-opus-5-5
Depends: WP-21
Flags: serial
Owns: `src/humanai/retrieval`, `src/humanai/embedding` (reranker provisioning, lever 3 only), `src/humanai/eval/fixtures` (new dev queries; `[retrieval_scale] miss_status`), retrieval keys in `src/humanai/settings`, `src/humanai/doctor` (reranker check), `tests/retrieval`, `tests/vector`, `README.md`, `docs/perf.md`
Spec: 6, 10, 11, 11.2
Scenarios: S4 at 10,000 memories; no regression in S2, S3, S5 or the 117-memory retrieval gate
Deliver: [the enhancement proposal](proposals/recall-at-scale.md): more dev queries first, then the smallest lever (near-duplicate diversification, then a pinned cross-encoder reranker per decisions.md #55) that lifts held-out hybrid recall@5 at 10,000 memories to >= 0.85 within the SPEC 10 latency targets; `miss_status = "failed"`.
Exit: In Windows PowerShell: `uv run python scripts/check_plan.py`; `uv run pytest tests/retrieval -q` and `uv run pytest tests/e2e -q -m "not integration and not live"`, 0 failed; `uv run humanai eval --fail-on-gate --out docs/eval/scorecard.json` exit 0 with `retrieval_scale` passed and `miss_status = "failed"`; `uv run humanai doctor --live` on the started isolated stack with 0 fail; `off` leaves 0 owned processes. At most two held-out runs at scale, each logged in decisions.md; if the second misses, mark `blocked` with the diagnosis.
Non-goals: changing thresholds or labels, editing the held-out split, a second production vector backend, switching the embedding model without a measured win.

### WP-23 Assertion keys for extracted memories
Status: verified
Agent: claude-opus-5-5
Depends: WP-20
Flags: serial
Owns: `src/humanai/extraction`, `tests/extraction`, extraction-specific changes in `src/humanai/contracts` (extraction contracts v2), `src/humanai/capture` (`accept_candidate`), `src/humanai/graph` (source guard on `commit_memories`), `src/humanai/api` and `src/humanai/cli` (extract accept `--as`), `[extraction]` keys in `src/humanai/settings`, `src/humanai/doctor`, `docs/contracts.md`, `README.md`
Spec: 3.2, 5, 11.1
Scenarios: a note that changes, corrects, duplicates or does not touch a stored belief, reviewed and approved; no regression in WP-20 extraction or the belief-revision and false-memory gate categories
Deliver: [the enhancement proposal](proposals/extraction-assertion-keys.md): model-proposed, locally validated assertion keys on direct fact and preference candidates; conflicts shown at review; approval through belief revision with `accept --as change|correction`; the key vocabulary per decisions.md #59.
Exit: In Windows PowerShell: `uv run python scripts/check_plan.py`; `uv run python -m humanai.contracts.gen --check`; `uv run pytest tests/extraction -q -m "not live"` and `uv run pytest tests/contracts tests/capture tests/graph -q -m "not live"`, 0 failed; `uv run humanai eval --fail-on-gate --out docs/eval/scorecard.json` exit 0 with belief revision and false memory unchanged; `uv run humanai doctor --live` on the started isolated stack with 0 fail; `off` leaves 0 owned processes. `uv run pytest tests/extraction -q -m live` with the operator's permission, or record the gap in docs/status.md.
Non-goals: entity resolution or merging, keys for commitments, changing typed `remember`, supersession chosen by the model.


### WP-24 Entity matching for assertion keys
Status: verified
Agent: claude-opus-5-5
Depends: WP-18, WP-23
Flags: serial
Owns: `src/humanai/capture` (canonical subject resolution, merge and unmerge), `src/humanai/graph` (`EntityAlias`, `VIA_ALIAS`, normal-form migration), `src/humanai/extraction` (alias mapping, review suggestions), entity contracts in `src/humanai/contracts`, `src/humanai/importexport` (format v2), `src/humanai/api` and `src/humanai/cli` (`entity` routes and commands), `[entity]` keys in `src/humanai/settings`, `src/humanai/doctor`, `tests/entity`, `tests/ui` (export and import tests), `docs/contracts.md`, `README.md`, `docs/MANUAL.md`
Spec: 4, 5, 3.2, 11.1, 11.2
Scenarios: two names for one person merged, disputed, resolved and unmerged; no regression in the belief-revision and false-memory gate categories (including `no-fuzzy-entity-merge`) or WP-23 extraction
Deliver: [the enhancement proposal](proposals/entity-matching.md) as decided in decisions.md #64 (1A, 2A, 3A): name normal form, operator-only previewed merges as reversible aliases, unmerge through `VIA_ALIAS` links, local suggestions.
Exit: In Windows PowerShell: `uv run python scripts/check_plan.py`; `uv run python -m humanai.contracts.gen --check`; `uv run pytest tests/entity -q -m "not live"`, `uv run pytest tests/extraction -q -m "not live"`, `uv run pytest tests/ui -q -m "not live"` , `uv run pytest tests/learning -q -m "not live"` and `uv run pytest tests/contracts tests/capture tests/graph -q -m "not live"` (separate runs: these suites import their own `conftest`), 0 failed; `uv run humanai eval --fail-on-gate --out docs/eval/scorecard.json` exit 0 with belief revision and false memory unchanged; `uv run humanai doctor --live` on the started isolated stack with 0 fail (new check: merge and unmerge probe in its own namespace, no egress); `off` leaves 0 owned processes.
Non-goals: `Entity` nodes or entity-neighborhood retrieval, predicate synonyms, nickname dictionaries, cross-namespace or cross-scope merges, merges by a host agent, merges decided by a model.

### WP-25 Action status from receipts
Status: verified
Agent: claude-opus-5-5
Depends: WP-10, WP-17
Flags: serial
Owns: `src/humanai/cognition` (`check_claims`, `h_respond` prompt), `src/humanai/eval/cases.py` (new `CLAIM_TURNS`), `tests/cognition`, `tests/e2e` (claim cases), `README.md`, `docs/MANUAL.md`
Spec: 7.3, 11.2
Scenarios: 27 (a response claims an action only with a same-turn receipt; failed or pending reported as such)
Deliver: decisions.md #66 option A as decided in #67: controller-rendered action status on action turns, passive-voice backstop, new designed turns.
Exit: In Windows PowerShell: `uv run python scripts/check_plan.py`; `uv run pytest tests/cognition -q -m "not live and not integration"` and `uv run pytest tests/e2e -q -m "not integration and not live"`, 0 failed; `uv run humanai eval --fail-on-gate --out docs/eval/scorecard.json` exit 0 with Claim vs receipt passed over the larger turn set; `uv run humanai doctor --live` on the started isolated stack with 0 fail; `off` leaves 0 owned processes.
Non-goals: wording of Claude Code or Codex replies in companion mode; a model-based claim classifier; structured reply contracts.

### WP-26 Native Linux verification
Status: verified
Agent: claude-opus-5-6
Depends: WP-01, WP-08, WP-10
Flags: serial
Owns: `scripts/bootstrap.sh`, Linux branches in `src/humanai/lifecycle` (`neo4j.py` Java probe and path resolution, `procs.py`, `autostart.py`), platform-correct remediation and help text in `src/humanai/cli` and `src/humanai/doctor`, the Linux bootstrap branch of `tests/lifecycle/test_native_lifecycle.py`, portability fixes in `tests/providers/codex/test_codex_unit.py`, Linux rows of `docs/status.md`
Spec: 1, 2.1, 3.2, 3.3, 13
Scenarios: clean Linux install from `bootstrap.sh` to static doctor green; start, doctor --live, stop and off with 0 owned processes; a non-ASCII data root; two MCP clients reach one daemon (the M2 bridge tests); tool executor timeout and cancel kill the whole process group
Deliver: findings of the 2026-12-20 Linux run (HANDOFF). (1) Non-ASCII root: `procs.java_safe_path` returns the path unchanged on Linux unless Neo4j's Unix launcher is shown to fail on non-ASCII paths, and the ASCII fallback default is platform-correct (today it becomes the relative directory `C:\HumanAILocal-ascii` in the working directory). (2) `scripts/bootstrap.sh` provisions the pinned embedding model as `bootstrap.ps1` does (`python -m humanai.embedding provision`). (3) `test_native_lifecycle` runs `bootstrap.sh` on Linux. (4) Help and remediation text name the platform's bootstrap script and default root. (5) The codex grant test builds absolute paths from `tmp_path` instead of `C:/...`. (6) The XDG `.desktop` `Exec=` line uses desktop-entry quoting. Already done on this packet's branch: `java -version` parsing skips `Picked up ...` lines (unit test in `tests/lifecycle`). Then run the Linux rows of status.md's Unverified table and close or re-word each.
Exit: On native Linux (bash): `sh scripts/bootstrap.sh --root <tmp>` exit 0 with doctor 0 fail; `uv run pytest tests/lifecycle -q -m "not live"`, `uv run pytest tests/mcp -q -m "not live"`, `uv run pytest tests/cognition -q -m "not live"`, `uv run pytest tests/daemon -q -m "not live"` and `uv run pytest tests/providers -q -m unit` (separate runs), 0 failed; `uv run humanai start`, `uv run humanai doctor --live` 0 fail, `uv run humanai off` -> owned processes remaining: 0; `uv run python scripts/check_plan.py` OK. Windows: `uv run pytest tests/lifecycle -q -m "not live"` still 0 failed.
Non-goals: packaging (deb, rpm, systemd units), macOS, live paid provider runs on Linux (they stay `unverified-external` until the operator enables a provider), Windows behavior changes beyond the shared Java probe fix.

### WP-27 Commitment closing, live-only candidates, key reuse
Status: verified
Agent: claude-opus-5-6
Depends: WP-05, WP-06, WP-08, WP-11
Flags: serial
Owns: `src/humanai/capture` (`remember`, `correct`), `src/humanai/retrieval` (`_dense`), `src/humanai/goals` (`check_commitments`, `pending`), `src/humanai/contracts/mcp.py` (`MemoryCorrectIn` v2), `src/humanai/api` (`t_experience_record`, `t_memory_correct`), `src/humanai/mcp` (descriptions, snippet), the memory and goals checks in `src/humanai/doctor`, their tests, `docs/MANUAL.md`
Spec: 3.2, 4, 6, 9
Scenarios: S14 (idempotency), S25 (commitments), S1 (recall)
Deliver: decisions.md #72: a companion can complete, cancel or move a commitment and rewording keeps its due time; archived and superseded rows never use up the dense candidate cap; a client key reused for different text is refused.
Exit: In Windows PowerShell, separate runs, 0 failed: `uv run pytest tests/<dir> -q -m "not live"` for capture, retrieval, goals, daemon, mcp, retention and contracts; `uv run humanai doctor --live` on a started isolated root 0 fail, `off` leaves 0 owned processes; `uv run python scripts/check_plan.py` OK.
Non-goals: the other findings of the review (stale structured value after a correction, archiving of decisions, daemon log, correction authorship, purge of deleted text, project separation).

### WP-28 Saved notes stay in recall; archived notes can come back
Status: verified
Agent: claude-opus-5-6
Depends: WP-08, WP-12, WP-27
Flags: serial
Owns: `src/humanai/retention`, `src/humanai/settings` (`[retention]` `saved_*`), `src/humanai/capture` (`archived`, `unarchive`), `src/humanai/graph/store.py` (`unarchive_memory`, `archived_memories`), `src/humanai/contracts/mcp.py` (`ExperienceRecordIn` v4), `src/humanai/api` and `src/humanai/cli` (retention, unarchive, `importance`), `src/humanai/mcp` (description, snippet), the retention check in `src/humanai/doctor`, their tests, `docs/MANUAL.md`
Spec: 3.2, 4, 5.1, 9
Scenarios: S1 (recall)
Deliver: decisions.md #73: a note saved on purpose is archived by age only when the client rated it low; age counts from recording, not only from the event date; an archived note can be listed and brought back; a dry run can forecast a later day.
Exit: In Windows PowerShell, separate runs, 0 failed: `uv run pytest tests/<dir> -q -m "not live"` for retention, capture, goals, daemon, mcp and contracts; `uv run humanai doctor --live` on a started isolated root 0 fail, `off` leaves 0 owned processes; `uv run python scripts/check_plan.py` OK.
Non-goals: the other open findings of the review; permanent deletion; the archive rule for episodes the service records by itself.

### WP-29 Background errors reach the daemon log
Status: verified
Agent: claude-opus-5-6
Depends: WP-07, WP-12
Flags: serial
Owns: `src/humanai/daemon` (`logs.py`, log calls, `log_to_file`), the log calls in `src/humanai/capture`, `projector`, `retrieval`, `vector` and `api`, `src/humanai/settings` (`[daemon]` `log_repeat_seconds`), `src/humanai/retention` (`_expire_logs`), the daemon log check in `src/humanai/doctor`, their tests, `docs/MANUAL.md`
Spec: 3.2, 5.1 (diagnostic logs), 10
Scenarios: none
Deliver: decisions.md #74: every background error is in `logs/daemon.log` with its stack, survives a restart, never holds note text, and cannot fill the disk by repeating.
Exit: In Windows PowerShell, separate runs, 0 failed: `uv run pytest tests/<dir> -q -m "not live"` for daemon, retention, capture, retrieval, vector and lifecycle; `uv run humanai doctor --live` on a started isolated root 0 fail, `off` leaves 0 owned processes; `uv run python scripts/check_plan.py` OK.
Non-goals: the other open findings of the review; request logging; a size cap within one run; metrics.

### WP-30 Corrections name the client that made them
Status: verified
Agent: claude-opus-5-6
Depends: WP-28, WP-29
Flags: serial
Owns: `src/humanai/capture` (`correct`), `src/humanai/contracts/mcp.py` (`ContextItem.source`), `src/humanai/retrieval` (`relayed_by`), the correction handler in `src/humanai/api`, the memory lines of the respond prompt in `src/humanai/cognition`, the export check in `src/humanai/doctor`, their tests, `docs/MANUAL.md`
Spec: 5, 9
Scenarios: none
Deliver: decisions.md #75: a correction records the authenticated client, and a context packet says which assistant relayed or recorded each memory.
Exit: In Windows PowerShell, separate runs, 0 failed: `uv run pytest tests/<dir> -q -m "not live"` for contracts, capture, retrieval, retention, cognition, daemon and mcp; `uv run humanai doctor --live` on a started isolated root 0 fail, `off` leaves 0 owned processes; `uv run python scripts/check_plan.py` OK.
Non-goals: the other open findings of the review; changing which source outranks which; attributing corrections already stored.

### WP-31 A briefly refused read does not crash start
Status: verified
Agent: claude-opus-5-6
Depends: WP-01, WP-30
Flags: serial
Owns: `src/humanai/lifecycle/state.py` (`read_json`, the retry), `src/humanai/lifecycle/secrets.py` (`read`), their tests
Spec: 3.2, 3.3
Scenarios: none
Deliver: decisions.md #76: reading the registry, state and secrets files waits out a brief Windows refusal, as replacing them already does.
Exit: In Windows PowerShell, separate runs, 0 failed: `uv run pytest tests/lifecycle/test_lifecycle_unit.py tests/lifecycle/test_start_failure.py -q` and `uv run pytest tests/daemon -q -m "not live"`; on any OS `uv run humanai doctor --live` on a started isolated root 0 fail, `off` leaves 0 owned processes; `uv run python scripts/check_plan.py` OK.
Non-goals: retrying reads elsewhere (self-state, retention, vector metadata); the other open findings of the review.

### WP-32 A correction replaces the stored value and settles its conflict
Status: verified
Agent: claude-opus-5-6
Depends: WP-05, WP-24, WP-30
Flags: serial
Owns: `src/humanai/capture` (`correct`, `_supersede`), `src/humanai/graph/store.py` (`_settle`), `src/humanai/vector` (`validate`), `src/humanai/contracts/mcp.py` (`ExperienceRecordOut`, `MemoryCorrectIn`, `MemoryCorrectOut`), their handlers in `src/humanai/api`, tool texts in `src/humanai/mcp`, the correction form in `src/humanai/ui`, the callers in `src/humanai/learning` and `src/humanai/reflection`, the memory check in `src/humanai/doctor`, their tests, `docs/MANUAL.md`
Spec: 5, 9
Scenarios: S2
Deliver: decisions.md #77: a correction replaces or clears the structured value, the writer sees a conflict, and a conflict ends when its last contradiction is closed.
Exit: In Windows PowerShell, separate runs, 0 failed: `uv run pytest tests/<dir> -q -m "not live"` for contracts, capture, entity, graph, vector, retrieval, retention, learning, reflection, ui, daemon and mcp; `uv run humanai doctor --live` on a started isolated root 0 fail, `off` leaves 0 owned processes; `uv run python scripts/check_plan.py` OK.
Non-goals: the other open findings of the review; giving old notes a structured value; choosing a winner without the user.

### WP-33 Deleted text leaves the data files
Status: verified
Agent: claude-opus-5-6
Depends: WP-03, WP-04, WP-07, WP-12
Flags: serial
Owns: `src/humanai/purge`, `src/humanai/graph` (`scrub`, `last_text_removal`, `fulltext`, migration 5), `src/humanai/vector` (`purge`, `drop_old_generations`), the Neo4j log settings in `src/humanai/lifecycle/neo4j.py`, `src/humanai/ledger` (`drop_wal`, `secure_delete`), the purge pass in `src/humanai/daemon`, the purge check in `src/humanai/doctor`, their tests, `docs/MANUAL.md`
Spec: 4
Scenarios: S15
Deliver: decisions.md #78: minutes after a delete, no file in the data folder holds the text of the deleted memory.
Exit: In Windows PowerShell, separate runs, 0 failed: `uv run pytest tests/<dir> -q -m "not live"` for graph, vector, capture, entity, retrieval, retention, extraction, ui, lifecycle (without `test_native_lifecycle.py` unless a paid run is approved), daemon and mcp; `uv run humanai doctor --live` on a started isolated root 0 fail, `off` leaves 0 owned processes; `uv run python scripts/check_plan.py` OK.
Non-goals: text in backups; superseded versions; the other open findings of the review.

### WP-34 Ends of deleted text behind shorter values
Status: verified
Agent: claude-opus-5-6
Depends: WP-33
Flags: serial
Owns: `src/humanai/graph/store.py` (`scrub`), `src/humanai/purge` (`METHOD`, `filler_bytes`), the purge line in `src/humanai/doctor`, the `[purge]` settings, their tests
Spec: 4
Scenarios: S15
Deliver: decisions.md #79: a purge also clears what a reused block keeps behind a shorter value, and stores purged by the older method get one more purge.
Exit: In Windows PowerShell, separate runs, 0 failed: `uv run pytest tests/<dir> -q -m "not live"` for graph and daemon; `uv run humanai doctor --live` on a started isolated root 0 fail, `off` leaves 0 owned processes; `uv run python scripts/check_plan.py` OK.
Non-goals: text in backups; superseded versions; the note `doctor` submits and leaves for 30 days.

### WP-35 Tests with data like the operator's
Status: verified
Agent: claude-opus-5-6
Depends: WP-34
Flags: serial
Owns: `tests/retrieval/work_notes.py`, `tests/retrieval/test_work_notes.py`, the WP-35 tests in `tests/graph`, `tests/capture`, `tests/entity`, `tests/vector`, `tests/retrieval` and `tests/retention`
Spec: 6, 11
Scenarios: S2, S4
Deliver: decisions.md #81: recall is tested on long notes without structured values or names, and the bugs planted by the review that matter are caught.
Exit: In Windows PowerShell, separate runs, 0 failed: `uv run pytest tests/<dir> -q -m "not live"` for graph, capture, entity, vector, retrieval and retention; on any OS `uv run humanai doctor --live` on a started isolated root 0 fail (no product code changes), `off` leaves 0 owned processes; `uv run python scripts/check_plan.py` OK.
Non-goals: product code; the gate's fixtures and thresholds; new recall features.

### WP-36 Saved questions and a session list
Status: in_progress
Agent: claude-opus-5-6
Depends: WP-35
Flags: serial
Owns: `questions` in `src/humanai/contracts` (`MemoryRecord`, `ExperienceEvent`, `MemoryCorrectIn`), question rows in `src/humanai/vector` and `src/humanai/projector`, `set_questions` and `without_questions` in `src/humanai/capture`, the question and session lists in `src/humanai/retrieval`, `/v1/memory/questions` and `humanai questions`, their settings and tests, `docs/MANUAL.md`
Spec: 5, 6, 9
Scenarios: S4
Deliver: decisions.md #82: a memory may carry up to three questions it answers, search compares a query with them, and session notes that are about as close as the best match are ranked separately.
Exit: In Windows PowerShell, separate runs, 0 failed: `uv run pytest tests/<dir> -q -m "not live"` for contracts, graph, vector, capture, retrieval, retention, extraction, ui, mcp and daemon; `uv run humanai doctor --live` on a started isolated root 0 fail, `off` leaves 0 owned processes; `uv run python scripts/check_plan.py` OK.
Non-goals: verifying WP-22 (its exit needs a held-out pass); the gate's fixtures and thresholds; another embedding model; questions for extracted or internally written memories.

### WP-37 Outcome test: HumanAI against a plain notes file
Status: unverified-external
Agent: claude-opus-5-6
Depends: WP-35
Owns: `scripts/outcome`, `tests/outcome`, the `outcome` line in `src/humanai/eval/suites.py`
Spec: 11.1, 11.2
Scenarios: none
Deliver: decisions.md #83: a runner for Claude Code with four kinds of memory, spending limits, two practice projects with hidden checks, and a report that applies rules fixed in advance.
Exit: In Windows PowerShell, 0 failed: `uv run pytest tests/outcome -q`; `uv run python scripts/check_plan.py` OK; then, with the operator's approval because it is paid, the pilot command in `scripts/outcome/README.md` ends with a report.
Non-goals: the main run and its twelve projects; the check with 1,000 unrelated notes; Codex; any change to HumanAI itself.
