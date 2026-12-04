# Architecture

Component map derived from `docs/PLAN.md` and SPEC sections 1–3. Native only: no containers, WSL or VMs (SPEC 1). Each packet that builds a component refines its section here.

## Processes

```
 Claude Code / Codex ──stdio──> humanai mcp (bridge, WP-08) ──┐
 humanai CLI (WP-07) ─────────────────────────────────────────┼─ loopback HTTP/SSE + token ─> humanai daemon (WP-07)
 inspection UI (WP-18, served by daemon) ─────────────────────┘        │ owns: worker loop, scheduler,
                                                                        │ vector handles, embedding model
                                     ┌──────────────────────────────────┼────────────────────────┐
                              Neo4j Community (Bolt, loopback)    LanceDB dir (embedded)    SQLite ledger
                              canonical memory/graph (WP-03)      derived vectors (WP-04)   ops only (WP-10)
                                                                        │
                                               provider adapters (WP-13/14) ─> Claude / Codex (egress door)
```

- Exactly one daemon owns the runtime; CLI, MCP bridges and UI are clients and never schedule work themselves (SPEC 3).
- Neo4j, the daemon and every child process the app starts are recorded in the ownership registry (PID + start time), so `off` and `stop` terminate only what the app owns. Short-lived children (provider runs, tool subprocesses) run in a Job Object or process group; Neo4j is not in one and stops gracefully by console Ctrl-C, forced only after a timeout (SPEC 3.3, decisions.md #10, WP-01).
- All ports bind to loopback; the daemon endpoint is token-authenticated (SPEC 3, WP-07).
- Persistent user data lives in a per-user app data directory outside the source tree (SPEC intro, WP-01 settings).

## Single doors (SPEC 3.2)

| Door | Owner | Rule |
| --- | --- | --- |
| Canonical memory writes + outbox events | `humanai.capture` (WP-05) | No other module writes canonical memory; a test enforces it |
| External egress (any provider send) | `humanai.cognition` egress (WP-10) | Budget reservation, send audit, `no_egress`; a test enforces it |
| Focus / working-set changes | `humanai.selfstate` (WP-09) | A test enforces it |

## Components

| Module (`src/humanai/...`) | Packet | Responsibility | Verified by |
| --- | --- | --- | --- |
| `settings`, `doctor`, `lifecycle` | WP-01 | Named-constants settings file, storage layout, single-owner lock, Neo4j/Java provisioning, ownership registry, `start/stop/off/on`, `doctor --live` framework | WP-01 exit; S19, S20, S22 |
| `contracts` | WP-02 | Versioned Pydantic models (MemoryRecord, Goal, plans, provider events, MCP tool I/O, error envelope); generates `docs/contracts.md` | contract tests, no-diff regen |
| `graph` | WP-03 | Neo4j migrations, parameterized repositories, write+outbox in one transaction, optimistic versions, idempotency keys, namespaces | integration tests on isolated Neo4j; S14 |
| `embedding`, `vector`, `projector` | WP-04 | ONNX CPU `EmbeddingProvider`, LanceDB `VectorIndex`, idempotent version-guarded outbox projector, reindex with validate-then-switch | S12, S13 |
| `capture` | WP-05 | Capture, remember/correct, attribution, belief revision, supersession, deletion with tombstones (canonical-write door) | S1, S2, S5, S14, S15 |
| `retrieval`, `eval/fixtures` | WP-06 | Hybrid retrieval, fusion/rerank, token-budgeted context packet, scope enforcement, fixtures | S1–S4, S17; M1 exit |
| `daemon`, `api`, `cli`, `auth` | WP-07 | Daemon, HTTP/SSE API, thin CLI, client profiles/tokens, idle tracking and auto-shutdown | S1, S14, S20 |
| `mcp` | WP-08 | stdio MCP bridge, client registration, on-demand start, off-state behavior | S14, S20, S21; M2 exit |
| `selfstate` | WP-09 | Identity, working self, drives/appraisal/attention, focus-change door | S18 |
| `ledger`, `scheduler`, `cognition` | WP-10 | SQLite ledger, scheduler, controller, handlers, critic, egress door, local tool executor, claim-vs-receipt check | S12, S16 |
| `goals` | WP-11 | Goals, dependencies, commitments, replanning | S6, S25 |
| `retention`, `backup` | WP-12 | Activation decay, archive with reasons and commit-time protection, raw-trace expiry, durable cursor (decisions.md #30); offline `neo4j-admin` dump backup with staging + atomic manifest + deletion ledger, isolated restore + vector rebuild | S12, S15, S24 |
| `providers/base`, `providers/claude` | WP-13 | Adapter protocol, Claude Agent SDK adapter, approvals | S8, S11, S21 |
| `providers/codex` | WP-14 | Codex adapter: official SDK's App Server client, grant applied to server requests, operator MCP servers disabled, approvals | S8, S10, S11, S21 |
| `providers/codex` | WP-14 | Codex SDK adapter | S8, S10, S11, S21 |
| `learning` | WP-15 | Verified outcomes -> capability estimates (Beta(1,1)), repair-learned scoped procedures with lifecycle/versions, pattern hypotheses, grounded chapters, held-out policy gate with rollback, trait-proposal refusal (decisions.md #33) | S9, S10, S23 |
| `reflection` | WP-16 | Idle pass inside the scheduler's eligibility check picks one bounded unit (repeated-failure issue or dream) as a background task; issue reflection grounded in ledger receipts or the question is preserved; dream hypotheses from lived episodes only; hypotheses labeled hypothetical/candidate and supported only by later tool-verified evidence (decisions.md #34) | S5, S7, S16 |
| `eval` | WP-17 | `humanai eval --fail-on-gate`: fresh isolated install via the normal CLI path, core categories on the production composition + the real daemon (longitudinal, 2 restarts, doctor --live, off), every packet's suite per directory mapped to scenarios; versioned scorecard (statuses passed/degraded/failed/not_run) | S26–S30, re-runs S1–S25 |
| `importexport` | WP-18 | Versioned JSON export of one namespace (memories in every lifecycle, events, goals + versions, content-free tombstones); import = dry-run plan first, then idempotent version-ruled writes through the capture door into the chosen namespace; `humanai demo` imports fixed synthetic data into its own namespace (decisions.md #38) | none (SPEC 12) |
| `ui` | WP-18 | `humanai ui`: loopback, server-rendered pages, only a client of the daemon API (ui profile, operator role): health/budgets/pause, approvals, conversation, memory search + provenance + correct/delete, goals and jobs, task traces, reflection/outcome history (decisions.md #38) | none (SPEC 10) |
| `ui`, `importexport` | WP-18 | Server-rendered inspection UI, JSON export/import, demo | — |
| `README.md`, `docs/perf.md` | WP-19 | Performance report, final audit | S19, S22 replay |

## Data stores

| Store | Role | Authority |
| --- | --- | --- |
| Neo4j Community 2026.10.x | Memory (incl. self-model memories), beliefs, goals, procedures, outbox | Authoritative |
| `data/selfstate.json` | Application identity (UUID, versioned values/traits) and the working self (appraisal, drives, attention, trace), with timestamps; daemon is the only writer (decisions.md #27) | Authoritative for identity/working self; WP-12 backs it up |
| LanceDB (embedded dir) | Vectors projected from the outbox | Derived; rebuildable via `reindex` |
| `data/notifications.jsonl` | Local notifications: delivered commitments and scheduled goal-check reports, one line per delivery task id (decisions.md #29) | Delivery artifact; the ledger task + receipt is the durable once-only record |
| `data/deletions.jsonl` | Content-free deletion ledger (id, namespace, kind, version, time), appended after each canonical delete, reconciled with graph tombstones at backup (decisions.md #30) | Reapplied on every restore so an older backup cannot resurrect a deletion |
| `data/learning.sqlite3` | Learning evidence: run observations, procedure applications, capability counts, pattern/chapter bookkeeping, policy versions (decisions.md #33) | Operational; the procedures/patterns/chapters themselves are canonical memory in Neo4j |
| `data/retention.json` | Retention run cursor, phase, counts, last run (decisions.md #30) | Operational only |
| `backups/<id>/` | `neo4j/neo4j.dump`, `operations.sqlite3`, data files, settings, `manifest.json` (written last); `.staging-*` is never valid | Point-in-time copies; vectors rebuilt on restore |
| SQLite `data/operations.sqlite3` | Tasks, leases, heartbeats, retries, budget reservations, act results, receipts, egress audit, publication state (decisions.md #28); provider runs (session ids, state, usage) and pending approval/input requests (#31) | Operational only; never a belief store |
