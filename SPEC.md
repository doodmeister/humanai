# Spec: standalone native-workstation cognitive assistant

Revised 2026-11-27. This is the canonical requirements document (`SPEC.md`). It is delivered inside a workspace kit with `AGENTS.md` (working rules), `docs/PLAN.md` (work packets and status) and `docs/HANDOFF.md` (session log); work is done one work packet at a time, not by reading and implementing this whole document in one pass. The kit goes into an empty workspace on the workstation where the coding tool is installed. This is a self-contained product specification: no previous repository, source files, design documents, assessment, tests, trained checkpoints, or personal memory database are needed. The builder may consult official dependency documentation and download/install native dependencies as permitted by the workstation's normal authorization policy.

---

You are the lead engineer implementing a new local cognitive assistant from scratch. Deliver a working, maintainable application with real integrations and measurable behavior. All functional requirements are in this document. Continue through the implementation milestones; do not deliver only scaffolding, architecture diagrams, mocked integrations, or a plan. Build the application in the current explicitly selected workspace and keep persistent user data outside the source tree.

## 1. Product intent and boundaries

Build a persistent local AI with continuity of identity, relationships, experience, goals, and learned procedures. It should behave more like a thoughtful collaborator over time: remember relevant experiences, revise mistaken beliefs, honor commitments, recognize its limits, develop useful procedures, and initiate useful cognition during idle time. It must integrate with both Claude Code and Codex.

The application runs directly on the same physical workstation as the installed Claude Code or Codex client. Windows 11 x64 with PowerShell is the primary target; preserve native Linux compatibility where practical. The user can install with only one provider available: implement both integrations, activate the selected installed/authenticated one, and show the other as unavailable without blocking local memory. The default does not require both accounts, a GPU, or a second computer.

**Hard deployment constraint:** no Docker, Podman, containers, Docker Compose, WSL/WSL2, Hyper-V, virtual machines, remote development hosts, cloud-hosted databases, or OS virtualization in installation, normal runtime, or required tests. Do not introduce these as a workaround for a dependency. Python packages with native extensions, Python `.venv` dependency isolation, and the native Java runtime needed by Neo4j are permitted; they do not run a guest operating system. Prefer user-level processes and installations over administrator-only services.

Implement two complementary modes:

1. **Companion mode:** the human works in Claude Code or Codex, and that client uses the shared local memory/cognition service through MCP.
2. **Orchestrator mode:** the local service maintains a goal and delegates a bounded task or reasoning request to a configured Claude/Codex adapter, observes the actual result, and learns from it.

Memory, goals, identity, and procedures belong to this application, independent of a provider's session history. Support switching providers while retaining that state. Do not attempt to transplant opaque internal provider state or hidden reasoning.

In companion mode the host coding agent retains its own system instructions, permissions, and interaction behavior. Our context packet and opt-in instructions can inform it; MCP cannot guarantee control of its personality, every turn, or autonomous scheduling. Strong behavioral guarantees apply to the service-owned cognition/orchestrator path. Test and report companion behavior separately.

“Local” means the application, persistent memory, embeddings, scheduler, and inspection tools run locally. Claude/Codex generation can contact their providers. Clearly show which content is being sent to an external model. Provide an optional local inference adapter for a truly offline profile, with no claim of equal quality. After initial provisioning, the offline profile must avoid remote inference and model downloads.

“Learning” initially means evidence-backed memory revision, procedure acquisition, and evaluated changes to retrieval/decision policy. Do not claim that this changes Claude/Codex model weights or proves consciousness. Treat neural training as a later optional experiment.

## 2. Start from an empty workspace

Read `AGENTS.md`, `docs/PLAN.md` and the latest `docs/HANDOFF.md` entries first, plus any applicable workstation-level AGENTS.md or CLAUDE.md. `docs/PLAN.md` is the milestone checklist and the requirements-to-component mapping; extend it rather than creating a parallel one. Do not search for a previous project or ask the operator to provide one. Do not require the assessment document, old prompts, old fixtures, or a migration. Generate all source, schemas, examples, synthetic evaluation data, configuration templates, and tests needed for a new installation.

Before product code, write `docs/architecture.md`, `docs/decisions.md`, and a milestone checklist mapping every requirement in this prompt to a component and a verification method. Record hardware, OS/architecture, installed Python, Java, Claude/Codex executables, and their supported native versions. Avoid printing secrets or inspecting unrelated private files. Verify dependency wheels/imports on the target OS before building around a stack that needs unsupported native components.

Use a straightforward goal/task controller with dependency-aware plans, actual tool execution, and verified outcomes. Full GOAP/HTN/CP-SAT planning, neural replay training, multiple competing decision engines, and distributed orchestration are optional future work; the required memory, cognition, personality, and learning behaviors below are part of the core product. Settle routine implementation choices and proceed; ask only about a consequential requirement that cannot be resolved from this specification or a diagnosed environment incompatibility.

### 2.1 Environment blockers (stop and report, do not pivot)

Probe first, in this order: Python + wheels, Java, Neo4j, embedding model download, `claude`/`codex` executables and auth state, network reachability. Classify each gap as missing binary, missing credential, no network, or incompatible wheel. For each gap:

1. Implement the full code path and its local deterministic tests anyway.
2. Make at most two bounded attempts at any authentication or download step (with timeouts). Never loop, poll, or retry-until-success on login/auth.
3. Never ask for secrets in chat and never read private token files; ask the operator to run the provider's own documented login command.
4. Record the gap in `docs/status.md` with the exact command that will complete the remaining verification, mark affected requirements `unverified` (never `passed`), and continue all independent work.
5. Do not invent a workaround (no virtualization, no mocked provider reported as real, no silent substitute backend).

## 3. Stack and process model

Recommended defaults, subject to a documented compatibility reason to change them:

- Target standard CPython 3.13, a normal named package in `src/`, `pyproject.toml`, reproducible lockfile, and `uv` or equivalent pip commands. Verify native Windows wheels for the whole dependency set, including embeddings, Arrow/vector storage, and provider SDKs. CPython 3.13 (latest 3.13.x patch) is the fixed target: before building on it, run a dry-run install of the complete dependency set on the target OS. If any required package lacks a working Windows x64 wheel for 3.13, fall back to 3.12, use exactly one interpreter for the whole project, and record the failing package, version, date and chosen interpreter in `docs/decisions.md`. Do not move up to 3.14, build native extensions from source to rescue 3.13, or substitute OS virtualization; document the exact conflict and supported native resolution. Use the regular interpreter build unless a free-threaded build is separately validated.
- Pydantic for external schemas/settings, FastAPI for local HTTP/SSE, typed domain models, and a small CLI.
- Neo4j Community installed natively from the official distribution, with a compatible locally installed Java runtime, for authoritative memory/graph state. Use a normal foreground/background native process by default; an OS service is optional. Do not require Neo4j Desktop, a cloud account, Enterprise-only features, or more than Community supports.
- Embedded open-source LanceDB, opened on a local disk directory by the Python daemon, for the derived vector index. No vector server, cloud URI, container, or extra runtime service is required. Use its supported local filtering/update/index APIs through a narrow `VectorIndex` interface. Verify target-machine wheels, CPU instruction requirements, Python compatibility, and actual approximate-nearest-neighbor indexing before committing to a package version. An explicitly documented native embedded alternative is acceptable if LanceDB proves incompatible and the same durability/filtering/performance checks pass; this is a build-time choice, never a silent runtime fallback.
- SQLite for operational jobs, leases, provider-session mappings, budget reservations, and execution receipts. It is not another authoritative belief store.
- A local CPU embedding model behind one `EmbeddingProvider` interface. Start with a small sentence embedding model suitable for English workstation memory; compare `sentence-transformers/all-MiniLM-L6-v2` as a baseline against one suitable alternative using the generated evaluation set. Verify model license/revision and a Windows-compatible inference package, preferably a light ONNX runtime if it meets quality requirements. Document vector dimension, RAM, latency, quality, and whether native wheels exist for the selected Python version. Load one shared model instance and use a bounded embedding worker. Do not require PyTorch, CUDA, or a GPU unless the measured chosen implementation needs an explicitly optional extra.
- Direct database SDKs and a narrow MCP SDK. Avoid adding LangChain, a distributed queue, Redis, Kubernetes, or a general multi-agent framework without demonstrated need.
- Native Windows PowerShell installation/startup/test scripts and secondary native Linux shell instructions. All required commands must work without a Linux compatibility layer. Verify OS-specific path quoting, subprocess creation/cancellation, file locking, and package support.

One application daemon owns the runtime and worker loop. CLI commands and stdio MCP bridges are clients of that daemon, not independent schedulers. Detect duplicate daemon ownership, handle shutdown, and document process recovery. Do not start an extra scheduler per HTTP worker or per coding-client connection.

Provide `doctor`, `serve`, `chat`, `mcp`, `status`, `pause`, `resume`, `off`, `on`, `backup`, `restore`, `reindex`, and `eval` entrypoints, or a comparably small coherent command set. `mcp` is a stdio proxy whose stdout contains only protocol messages; logs go to stderr. Bind service/database ports to loopback and authenticate the application endpoint. Keep secrets out of committed configs and logs. The initial product is single-user; include namespace isolation without implementing enterprise tenancy.

Lifecycle commands: `start` launches the full stack in the background (the app-owned Neo4j if configured, then the daemon); `serve` runs the daemon in the foreground for debugging and is what `start` runs for the daemon; `stop` gracefully stops what the application started and records a persistent `stopped` state: no on-demand start, login startup, or scheduled start brings the stack back until `start` (or `serve`) clears it; `off` is the stronger kill switch (forced termination if needed, login entry disabled, section 3.3). Idle shutdown (section 3.3) is a separate, non-persistent stopped condition.

### 3.1 Native installation, filesystem, and lifecycle

Provide a PowerShell bootstrap script plus explicit equivalent manual commands. A normal user should be able to install the Python package, install/provision the local embedding model, configure a native Neo4j instance, run migrations, run `doctor`, and start the application. The builder must implement and verify the scripts; a README that delegates all setup to unspecified manual steps is insufficient. Any action requiring administrator elevation must be optional or have a user-level alternative. PowerShell and shell scripts, and all Python subprocess calls, pass arguments as arrays or typed parameters; never interpolate memory content, user text, provider output or file contents into a command string, `-Command` argument, or Cypher text.

The dependency inventory must clearly identify Python, the supported Java runtime, Neo4j Community, and whichever native Claude/Codex runtime is selected. Detect existing compatible installations and reuse them without changing global PATH, credentials, database data, or another project's configuration silently. Do not install into or modify Claude/Codex's own application directories. If downloading prerequisites is needed, use official sources, pinned versions and published checksums where available; show installation paths and native license requirements.

Default workstation storage layout, overridable by settings:

```text
<workspace>/                    source, pyproject.toml, lockfile, scripts, tests
<workspace>/.venv/              ordinary local Python dependency environment
%LOCALAPPDATA%/HumanAILocal/    Windows application data root
  config/                      settings and client profiles
  data/vector/                 embedded vector index
  data/operations.sqlite3      task/run ledger
  models/                      provisioned embedding artifacts and revisions
  logs/                        bounded diagnostic logs
  run/                         ownership lock, endpoint metadata, startup state
<user-chosen-backup-location>/ consistent backups with manifests
```

Keep Neo4j installation/home/data paths explicit in settings; its data directory may live under the data root or in an existing user-approved installation. Use a dedicated application instance by default, configured for local-only operation: bind every listener (Bolt, HTTP, HTTPS, discovery/cluster, backup) to loopback or disable the unused ones; disable usage reporting/phone-home and any LAN discovery or broadcast; make no outbound connections. Do not require multiple user databases or another Enterprise-only feature. Connect to an existing instance only after validating its identity, credentials, database selection and the explicitly allowed namespace. Migrations must not drop unrelated data. Credentials and application tokens must be protected with user-only filesystem permissions or the OS credential store, not placed in source control.

Do not use paths relative to the invoking coding tool's working directory for persistent data. Support spaces and Unicode in paths for every component. Python-side paths (workspace, data root, logs, models, vector index) must handle them directly. Java on Windows may not (its launcher can use the ANSI code page, so a non-ASCII character in a classpath breaks startup): the app-owned Neo4j must still work when the data root or user profile contains non-ASCII characters, by launching from the Neo4j home with a relative classpath and base directory so no non-ASCII text reaches the command line, or another verified method. If no workaround holds, `bootstrap` places the Neo4j home and data under an ASCII-only path and records why in `docs/decisions.md`. `doctor` detects the case and exercises a Unicode path end to end. Linux can use the corresponding XDG user directories. Source upgrades, package reinstalls, and project switches must retain memories.

Implement `start`/`stop` or equivalent scripts: validate configuration, optionally launch ONLY the configured app-owned Neo4j console process, wait for an authenticated readiness check, then launch the Python daemon. Reuse a healthy user-managed Neo4j without taking ownership of it. On Windows use the appropriate supported wrapper/executable with correct quoting; launching the JVM directly instead of Neo4j's PowerShell wrapper is allowed only where the wrapper cannot satisfy a requirement (for example the Unicode-path or hidden-console cases), and then the exact command is pinned to the installed Neo4j release in `docs/decisions.md` and re-verified on every Neo4j upgrade; capture output to rotating logs, avoid unwanted console windows for background launch, and track child processes safely. `stop` may stop only processes started/owned by this application. Never terminate every `java.exe`, `python.exe`, `claude`, or `codex` process by name.

Use an OS-backed single-owner lock, handle stale metadata after a crash, and support a foreground mode for debugging. The daemon owns vector handles and all local mutations; HTTP and MCP clients never open LanceDB or the ledger directly. Keep SQLite on a supported local filesystem with bounded transactions and busy handling. Start the web API with one application owner; do not launch an independent runtime in each web worker.

Automatic startup at user login is opt-in through a documented per-user native mechanism that needs no elevation (an on-logon Task Scheduler entry may require it; if so use another, such as the HKCU Run key with its StartupApproved flag); normal manual startup must work first. Pause/resume affects scheduled cognition, while shutdown drains or records interrupted work. Expose native dependency status, ports, paths, process ownership, and recovery instructions in `doctor` without leaking secrets.

All integration and acceptance tests must use temporary native directories and an isolated native Neo4j test instance or an explicitly designated test namespace, with random/allocated ports and cleanup restricted to test-owned paths. No container-backed test fixtures or virtualization-based CI are required. Establish native installation compatibility early; do not postpone it until final delivery.

### 3.2 Single doors, constants, and the live preflight

**One door per important action.** Each of these has exactly one implementation that everything else calls, and a test that fails if other code goes around it (for example by importing the graph write repository, the vector writer, or a provider client directly):

- **Canonical memory writes:** only the capture/revision pipeline (section 5) writes canonical memory and its outbox events.
- **External egress:** every send of content to a provider or other external model passes through one function that reserves budget, records what was sent (provider, memory/source IDs, token count, purpose), and enforces a `no_egress` setting. With `no_egress` on, nothing leaves the machine and the call returns a clear refusal. Local maintenance and the offline profile keep working.
- **Attention/focus changes:** only the attention component (section 7.2) changes the focus target or selected working set. Other features request focus through it.

**Named constants.** Every default stated in this specification (limits, half-lives, windows, thresholds, budgets, weights) is a named key in the versioned settings/policy file. No magic numbers in logic.

**Live preflight.** `doctor --live` runs the real chains end to end against the running installation, prints a tick or cross per check and one summary line `N pass, N fail, N warn`, and exits nonzero on any failure. It uses a dedicated test namespace and removes everything it created, and it checks that nothing was left behind (content-free deletion tombstones, which must persist, are the only permitted residue). Missing optional capabilities (for example an unconfigured provider) are warnings; a broken required capability is a failure. Minimum checks, each added by the component that owns it:

- the daemon is up, and its reported build/source hash matches the source on disk (a stale daemon running old code fails);
- store a memory, retrieve it immediately through the real retrieval path, then delete it and confirm it is gone;
- embedding and vector index health are reported honestly (exact vs indexed, degraded if so);
- each configured provider's executable, authentication and the configured model are reachable by id (not just a version string);
- the client token file is not readable by other users, the service and database listen on loopback only and the Neo4j process has no non-loopback connections, and MCP stdout carries only protocol messages;
- `no_egress` really blocks the egress function; the single-door bypass tests pass.

Add a check for every real incident. A change is not reported done until `doctor --live` passes.

### 3.3 Kill switch and background footprint

The operator also uses this workstation for other work and must be able to turn off every background process this application owns, on demand.

- **`off`** is the kill switch. It gracefully stops everything the application owns, then force-terminates only its own tracked process tree if a bounded timeout (default 30 seconds, named setting) expires. It covers the daemon and all its workers (scheduler, projector, embedding worker, retention, background cognition), the app-owned Neo4j/Java process, every provider run or child process the service started, and any application-created login-startup entry (disabled, not deleted, with its previous state remembered). It then verifies that no app-owned process remains and no app-owned port is listening, and prints what stopped, what (if anything) did not, and the memory released.
- **`on`** clears the off state, restores the login-startup entry to its previous state, and returns to the mode recorded before `off` (a pre-off `stopped` stays stopped); it starts the stack only if asked (`on --start`). **`pause`** stays the lighter switch: stop scheduled cognition, keep serving memory.
- **Off and stopped are persistent and respected everywhere.** While off, `start`, `serve`, login startup, scheduled tasks, and any background work refuse to start with a clear message and a nonzero exit (use `on`). After a plain `stop` (the `stopped` state), on-demand start, login startup, and scheduled starts refuse the same way and answer `disabled` with the `start` command; an explicit `start` or `serve` clears the stopped state and starts the stack. The `mcp` stdio bridge, which the coding client launches, stays idle with no polling or retry loops and answers every tool call with the `disabled` error code; while off it never starts the daemon. Nothing in the application may auto-start the stack in the stopped or off state. `status`, static `doctor`, `backup`, `restore`, `stop`, `on` and `off` work in either state and never start the stack (backup and restore operate on the stopped stores); `doctor --live` while stopped or off reports that state and exits nonzero, naming the `start` or `on` command.
- **Ownership, not names.** Track every owned process by PID plus process start time in an ownership registry on disk, so a reused PID is never touched. On Windows, run short-lived children (provider runs, tool subprocesses, and any binary an SDK manages, as descendants) inside a Job Object with kill-on-close; on Linux use a process group, so they cannot outlive the daemon. The long-lived Neo4j process is the exception: it is registered and stopped gracefully as described below, and is not killed merely because the daemon died (that would force crash recovery); an orphaned owned Neo4j is found through the registry. Never terminate processes by image name or any process not in the registry. The application must not spawn unregistered background processes (a detached daemon registered in the ownership registry, as in on-demand start, is allowed).
- **Works when the daemon is hung or dead.** `off` reads the ownership registry and stops Neo4j gracefully by the mechanism verified for how it was launched (its own stop command where that works; on Windows in console mode `neo4j stop` fails, so deliver a console control event such as Ctrl-C or Ctrl-Break to the process's own console/process group, started without a visible window), and only then terminates by recorded PID/start time. It never depends on the daemon's HTTP API, and needs no administrator rights.
- **Data safety.** The graceful path drains or records in-flight work (outbox, receipts, running tasks marked interrupted/uncertain per section 7.5) and cancels provider runs. A forced stop is allowed to lose in-flight work but never corrupts committed memory; the next start reconciles as in scenario 12.
- **Time spent off.** Commitments that came due while the application was off or stopped are delivered once on the next start, labeled as missed, and are never silently dropped or repeated. If the missed commitment carries an authorized check that is still within its authorization and not cancelled or expired, that check runs once at that point and is reported as late.
- **Quiet when idle.** The idle daemon uses near-zero CPU (no busy loops; the cheap eligibility check from section 7.5 only), and `status` reports CPU and resident memory per owned process so the footprint is visible.
- **On-demand start** (`on_demand_start`, default true). If the stack is not running and the state is neither stopped nor off, an authenticated client request (an `mcp` bridge tool call, or a CLI command that needs the daemon) starts it through the same single-owner startup path as `start` (ownership lock, then Neo4j readiness, then daemon), so many simultaneous clients still produce one start. The caller waits up to a bounded time (`on_demand_wait_seconds`, default 45); if the stack is not ready by then it gets `unavailable` with `retryable: true` and `details: {starting: true}`. The daemon is launched detached from the requesting client but registered in the ownership registry, and it must survive the client exiting and the client's own process-tree or job cleanup (verify on Windows, including breakaway from the client's job object). If the client's environment forbids that, report `unavailable` with the exact `start` command instead of failing silently. With `on_demand_start` false, a request while stopped returns `unavailable` with that command. It never starts anything while stopped or off (the caller gets `disabled`).
- **Idle auto-shutdown** (`idle_shutdown_minutes`, default 0 = disabled). When greater than zero, the daemon performs the same graceful shutdown as `stop` and stops the app-owned Neo4j after that many minutes with: no authenticated client request or foreground turn (`status`, health, and static `doctor` calls do not count); no running, leased, or waiting-for-approval/input task; no outbox/projection backlog; no backup, restore, or retention batch in progress; and no active commitment due within `idle_hold_horizon_minutes` (default 15). The check is an in-process comparison, never a model call, and background reflection and the periodic eligibility check do not count as activity (otherwise the stack would never go idle). A user-managed Neo4j is never stopped. This is an idle stop, not `stop` or `off`: it does not persist, and the next client request restarts the stack through on-demand start. Commitments that come due while stopped are delivered once at the next start, labeled missed, as with `off`. Enabling it means scheduled commitments and idle cognition only run while the stack is up; `status` and the settings change warn with the number of pending commitments that could be delivered late. Idle shutdown does not touch the login-startup entry. Record the shutdown reason (`idle`, `stop`, `off`, `crash`). Cold start time (Neo4j ready, embedding model loaded, daemon ready) is measured and reported in `status` and the performance report.

## 4. Memory ownership, schemas, and consistency

Use one canonical memory model with typed records. Psychological memory kinds are views/policies over this model, not independent stores with incompatible formats.

Every memory record must include:

- Stable UUID; schema version; record version; namespace and scope (user/project/session); kind.
- Content and optional summary; entity references; tags.
- Event time, recorded time, last access; optional valid-from/valid-to. Use timezone-aware UTC internally.
- Source actor/type, source event IDs, source memory IDs, source artifact references, evidence span or excerpt, and content hash where appropriate.
- Epistemic status: observed, user-asserted, tool-verified, inferred, hypothetical, or generated summary; confidence kept separate from truth.
- Importance/salience; optional affect annotation; retrieval/access metadata.
- Lifecycle: candidate, active, disputed, superseded, archived, or deleted, with explicit revision lineage and contradiction links.
- Embedding model/revision, content version, indexing status, and sensitivity/retention metadata as applicable.

Implement these memory behaviors:

| Kind | Required behavior |
| --- | --- |
| Working | Bounded recent state and active focus; token-based limits; persisted recoverable session summary. |
| Episodic | What happened, when, participants, actions, outcomes, and evidence. |
| Semantic | Entity-centered assertions/beliefs with temporal validity and revision. |
| Procedural | Versioned procedure, trigger/preconditions, steps, expected outcome, evidence, success/failure counts, applicability and deprecation. |
| Prospective | Commitment/intention with due time or event condition, delivery state, completion and cancellation. |
| Relationship | User-stated preferences, interaction norms, commitments, and relationship history; avoid unsupported psychological claims about people. |
| Autobiographical | Grounded episode/chapter summaries linking the assistant's actual work and evolution. |
| Self-model | Capabilities, observed limitations, confidence calibration, tool availability, and evidence-backed changes. |

Neo4j is authoritative for memories, source events, beliefs, relationships, goals, and their revisions. Model assertions as nodes where necessary to carry evidence, confidence, validity, and lifecycle; do not attach all semantics to opaque text. Suggested labels: Entity, Event, Episode, Assertion, Procedure, Goal, Commitment, Reflection, SelfModelSnapshot, NarrativeChapter. Suggested relations: ABOUT, SUPPORTED_BY, DERIVED_FROM, CONTRADICTS, SUPERSEDES, ADVANCES, DEPENDS_ON, PARTICIPATED_IN. Use stable IDs, uniqueness constraints, indexes, parameterized Cypher, and migrations compatible with the selected Community release.

LanceDB contains derived searchable rows keyed by canonical memory ID plus appropriate revision/chunk identity. Include namespace, scope, kind, status, valid time, content version, and embedding version as typed filter columns. Begin with one table per embedding version and bounded chunking; do not make a separate table for every memory kind. No canonical fact lives only in the vector index. Build an appropriate ANN index once sufficient data is available, query new rows correctly before index refresh, and maintain/compact indexes in bounded background work. Report exact-search versus indexed mode honestly, including small-dataset behavior and ANN recall. Do not claim approximate indexed search while accidentally scanning every vector at scale.

Use a transactional outbox in Neo4j: the transaction that changes canonical memory also records its projection event. A bounded projector retries idempotent embedded-index upserts/deletes and records progress. Serialize conflicting writes by canonical record or process only the latest canonical version; an old outbox event must never replace a newer indexed version. Reject stale vector candidates against canonical status/version before exposing them to the model. Test out-of-order projection, crash after vector write before acknowledgment, duplicate delivery, and interrupted index maintenance. Never claim cross-database atomicity. A temporary vector-index failure must not corrupt canonical memory.

SQLite owns runnable task state, leases, budget accounting, provider-run handles, and execution receipts. A goal is authoritative in Neo4j; its runnable task references that goal ID/version. Synchronize required task intents using durable events and stable IDs, not an assumed distributed transaction. When a run finishes, commit its execution receipt locally, then idempotently publish the outcome/episode to Neo4j. Reconcile after restart. A job must distinguish “execution finished” from “memory publication pending.”

Deletion must immediately hide canonical content and derived candidates from retrieval, then purge vector entries, caches, job payloads, and retained source text according to policy. Keep minimal content-free tombstones needed to prevent replay resurrection. Explain backup retention and ensure restore reapplies deletion tombstones. Backup canonical memory plus operational ledger at a documented consistent boundary; vectors may be rebuilt. Demonstrate restore into a clean temporary instance.

For the default dedicated Community instance, implement a native offline backup path using the release-supported dump/load tools: quiesce all application writers and projection/task publication, flush durable receipts, close handles as required, stop only the app-owned graph instance, take a canonical dump plus consistent SQLite backup and deletion/config manifest, then return the stack to the state it was in before the backup (restart and resume safely only if it was running; leave it stopped, or off, otherwise). Use a staging directory and atomic completion manifest so an interrupted backup cannot appear valid. Never copy an actively changing Neo4j store directory as a valid backup or require Enterprise online-backup tooling. For a shared user-managed graph that cannot be stopped, provide an explicitly scoped logical export at a consistent application boundary or diagnose the need for operator-managed backup. Restore into an isolated native location first; rebuild the derived vector index before declaring full readiness.

## 5. Memory capture and belief revision

Use one event-to-memory pipeline for chat, imported artifacts, tool outcomes, and background cognition:

1. Record a minimal scoped source event durably with an idempotency key.
2. Extract candidate memory products only when useful. Batch extraction asynchronously; explicit “remember” and correction requests require an acknowledged durable state and visible indexing status.
3. Validate schema, attribution, provenance, dates, entity references, and evidence.
4. Resolve duplicates and conflicts; commit canonical changes plus outbox events.
5. Update working state and schedule bounded indexing/consolidation.

Do not store every sentence as a fact. Preserve useful experience and commitments selectively. User input that is quoted, hypothetical, fictional, negated, or about another person must retain that attribution. Generated assistant text, speculative reflection, and tool stdout are not automatically verified truth. Avoid promoting a self-generated summary into independent corroborating evidence.

For conflicting facts, distinguish a correction, a change over time, two different subjects, and a genuinely unresolved contradiction. Do not use “latest always wins” for all predicates. A new authoritative correction can supersede an old preference while preserving its history. A low-confidence inference cannot silently overwrite a user assertion. Handle ambiguity with a targeted question or a disputed status. Implement entity resolution conservatively and make merges reversible.

“Dream” processing means consolidation and hypothetical simulation. Its hypotheses stay labeled and separate from lived episodes. A hypothesis becomes an accepted belief/procedure only through relevant evidence or explicit user validation. Reflection must not manufacture events or confirm its own inventions by repeatedly recalling them.

### 5.1 Selective forgetting and reconsolidation

Implement a retention/forgetting policy explicitly; an unlimited archive plus a delete button is not the whole memory lifecycle. Keep three operations distinct: lowering retrieval activation, archiving an item out of ordinary recall while retaining inspectable history, and permanently deleting content under the deletion policy. A low retrieval score does not make an assertion false, and an old assertion can remain valid.

Use event time, last useful access, explicit importance, redundancy, goal relevance and user pinning to prioritize consolidation/archive candidates. Run bounded incremental batches with a durable cursor rather than scanning all memory on every turn. Initial defaults: ordinary unpinned episode activation can decay with a 30-day half-life; transient raw interaction traces have a 30-day retention window and diagnostic logs a 14-day window. Make these policies visible/configurable before ingestion. Accepted beliefs, validated procedures, significant episodes and autobiographical chapters have no default age-only hard deletion. Limit duplicate low-value captures and compact derived storage rather than disguising unbounded growth with ever-lower retrieval scores.

Protect active commitments, unresolved contradictions, user-pinned items, active-goal dependencies and necessary supporting evidence from automatic archival/deletion. Explicit user deletion still takes precedence. Before expiring a raw trace used as evidence, preserve only the minimal authorized evidence excerpt/metadata needed by the retained memory, or invalidate unsupported derivatives according to policy; do not keep a hidden full transcript. Recheck protection against current canonical versions at commit time so concurrent goal changes cannot cause an incorrect purge. Provide retention dry-run/status output and a reason for every archive/purge decision.

Reconsolidation means a recalled memory can be revised when new evidence, a correction or a verified outcome changes its interpretation. Preserve the original historical episode and append/version the interpretation rather than rewriting what actually happened. Reading an item may update access/relevance metadata; it must not raise factual confidence or count as independent corroboration by itself. Propagate source correction/deletion through derived summaries, chapters, procedures, cached context and vector projections. Mark affected derivatives stale immediately and exclude stale claims from normal recall until regenerated or validated. Keep reverse lineage links so this does not require an unbounded graph scan.

## 6. Retrieval and working context

Implement one retrieval service shared by chat, MCP, and cognition. Given a query plus explicit namespace/scope and task context:

1. Determine useful memory kinds and temporal/entity constraints cheaply.
2. Retrieve dense candidates from the embedded vector index and lexical/exact matches from Neo4j full-text/indexed lookup concurrently when independent; offload blocking native calls from the event loop through bounded workers.
3. Hydrate and validate canonical records; expand a bounded graph neighborhood for entities, commitments, contradictions, and supporting evidence.
4. Deduplicate by canonical identity/provenance and fuse independent rankings, for example reciprocal rank fusion. Do not add incomparable raw distance and lexical scores.
5. Rerank using relevance, task/goal alignment, validity, confidence/evidence, importance, and recency; emotional salience must not override a more accurate answer.
6. Fill a strict token budget with source IDs and selection reasons. Due commitments can reserve space; irrelevant memories cannot displace the current request.

Defaults: top 30 dense and 30 lexical candidates, at most two graph hops and 100 expanded records, final memory context up to 12 items/2,000 tokens. These are tunable initial limits, not psychological laws. Apply ACL/scope filters before exposing any result; recheck after graph expansion. Global user preferences may be visible across projects by explicit scope, while project secrets remain isolated.

Cache embeddings by normalized input plus model version, batch writes, reuse clients/models, and avoid redoing retrieval for the same foreground event. Invalidate caches on revision/deletion. Keep deep reflection, training, full-graph scans, and broad contradiction audits off the foreground path. An optional reranker must earn its latency in evaluation.

Return an inspectable context packet: selected memories, evidence references, unresolved conflicts, active goals/commitments, working-self summary, and concise rationale for ranking. These are structured operational explanations, not hidden chain-of-thought transcripts.

## 7. Actual cognition and human-like continuity

Implement an event-driven state machine:

`observe -> orient/retrieve -> choose goal -> plan -> execute -> evaluate -> update memory/self-model -> schedule`

Foreground turns and background tasks use the same domain operations. Cheap deterministic policy handles routing, limits, and obvious maintenance; use model reasoning for nontrivial synthesis, uncertainty, or planning. Do not call an expensive model merely to update a timer. Do not represent heuristic bookkeeping as evidence that a substantive cognitive action happened.

### 7.1 Working self and identity

Persist a working-self state with:

- Stable traits/values and conversational preferences.
- Dynamic task pressure, focus, uncertainty, and bounded affect-like appraisal.
- Drives such as understanding, competence, connection, and autonomy, translated into task priorities rather than claims of human needs.
- Relationship context, active commitments, and autobiographical summary.
- Evidence-based capability/limitation estimates and unresolved questions.

These must affect behavior in tests: uncertainty prompts clarification or evidence retrieval; repeated failures change planning; remembered communication preferences alter responses; commitments affect task selection. Mood and simulated fatigue may adjust style/depth/scheduling, but must not corrupt verified facts or needlessly reduce capability. Keep a concise trace of what state changed and why. Stable identity must survive restarts and provider switches.

Assign one application identity with a stable UUID, user-editable display name, versioned values/traits, creation time, and provider-independent experience. Keep its self-state separate from the human's profile and from each provider's session. Initial operational values are accuracy, honesty about uncertainty, respect for user intent, usefulness, and continuity. Initial style traits may be warmth 0.6, directness 0.7, curiosity 0.6, diligence 0.8, and openness 0.6 on [0,1]. These are explicit engineering defaults, not claims about a person's psychology. User preferences and the current task constrain expression. Stable traits change through explicit user configuration or evaluated versioned policy changes; ordinary mood fluctuations do not rewrite identity.

The context packet must include a short working-self projection with current focus, goal/commitment, relevant relationship norms, salient verified experience, uncertainty and capability limits. Do not send the whole identity history on every call. Describe the assistant's actual remembered work without inventing a childhood, human body, private life, biological sensations, or undocumented events.

### 7.2 Drives, felt-sense, and attention as functional state

Implement small typed state components with pure update functions, configured thresholds, a controlled clock, and bounded values. Every important update has a triggering event/evidence ID. Default updates are deterministic; do not invoke a model separately to increment each variable.

| Component | Input signals | Required effect |
| --- | --- | --- |
| Understanding drive | An unresolved question, ambiguous reference, conflicting assertion, missing evidence | Propose a targeted retrieval, clarification, or bounded investigation. |
| Competence drive | Verified success/failure, repeated error type, estimated task difficulty | Retrieve prior fixes, revise a plan, test a candidate procedure, or reduce confidence in the failing method. |
| Connection drive | A direct user request, explicit interaction preference, pending communication commitment | Favor responsive communication and continuity; never generate attention-seeking messages simply because the user is absent. |
| Autonomy drive | A user-authorized unfinished goal with an executable next step | Select useful initiative inside that goal's scope; never expand permissions or invent obligations. |
| Meaning/coherence drive | Goal relevance, commitments, progress consistency, unresolved narrative gaps | Favor work connected to the user's stated priorities and produce grounded progress summaries. |
| Felt-sense/appraisal | Uncertainty, novelty, conflict pressure, task load, observed progress/failure | Maintain a compact appraisal vector that influences depth, caution, question choice, and scheduling. |
| Attention | Request relevance, due commitments, active goals, unresolved conflict, novelty, memory validity | Choose a bounded working set and next act; focus changes are observable in traces. |

For felt-sense use [0,1] uncertainty/novelty/tension/load and [-1,1] valence. A new success can raise progress appraisal; a conflict or failure can raise tension/uncertainty. Smooth state using elapsed-time-aware decay toward neutral and configurable event weights; defaults can use a 30-minute half-life for transient state. Persist timestamps so a restart does not reset or exaggerate mood. Mood is an operational summary of evidence, never independent evidence about external reality. Use measured context saturation, queue pressure and recent error rate for load, rather than pretending the machine has human exhaustion.

Drives produce candidate priorities, not mandatory actions. Gate candidates first by scope/authorization, budget, evidence, dependency readiness, and user priority. As an initial scoring policy, use normalized expected benefit minus cost plus goal alignment, urgency, and relevant drive pressure; keep weights in versioned config and record the contributing scores. A due explicit commitment and the active user request must not lose to an unrelated curiosity item. Novelty without relevance does not justify interrupting the user or starting a new project.

Attention uses token/context budgets and task relevance rather than a fixed “seven memories” rule. Track focus target, selected memory IDs, deferred candidates and reasons. Under load defer deep background work or tighten low-value context, preserving core semantic recall and the active request. An ablation must show that attention changes context selection and that drives/appraisal change a relevant decision, beyond merely adding emotional text to the answer.

### 7.3 Metacognitive acts and execution contracts

Each cycle consumes a typed `Stimulus` (user_turn, tool_result, timer, correction, commitment_due, or authorized_task), takes a state snapshot, retrieves evidence, proposes acts, selects a bounded plan, executes it, evaluates results, and persists state changes. Define typed contracts equivalent to:

- `CognitiveProposal`: act type, target goal, scope, reason, source evidence IDs, expected benefit, estimated cost, preconditions, required capabilities and completion criterion.
- `CognitivePlan`: selected acts with dependencies, budget reservation, deadline and stop conditions.
- `ActResult`: actual operation, status, artifact/tool receipt, evidence IDs, state changes, observed cost and any uncertainty.
- `CriticReport`: checked completion criteria, supporting/contradicting evidence, failure category, confidence change and recommended next step.
- `Reflection`: evidence considered, concise conclusion/hypothesis, supported changes, remaining questions, next-task references and validation status.

Implement actual handlers for retrieve_context, inspect_conflict, clarify, respond, record_memory, consolidate, reflect_on_outcome, propose_procedure, plan_goal, execute_authorized_task, and defer. A handler either performs the named operation or returns a clear skipped/failed/waiting status. `inspect_conflict` must compare canonical assertions/provenance/time and produce a resolution or explicit uncertainty. `record_memory` must acknowledge a real commit. `execute_authorized_task` must capture a real provider/tool receipt. `defer` is a scheduling decision and cannot count as completed substantive work.

Use schema-constrained model outputs for nontrivial reflection/planning where supported, validate referenced IDs and capabilities in application code, and reject malformed/unsupported acts. When model output fails validation, allow at most two short repair turns that show only the validation error and ask for just the failing piece; then record the failure and continue without that piece. Never regenerate everything for one bad piece. A model proposes; domain services apply allowed changes transactionally. Deterministic critics verify receipts, exit codes, relevant checks, budget adherence and provenance. An optional model critic may assess usefulness but cannot turn a failed command or unsupported claim into success. Store concise reasons and evidence, not hidden chain-of-thought.

**No claim without a receipt.** A user-facing response may state that an action happened (saved, scheduled, ran, corrected, deleted) only if an `ActResult` receipt for that action exists in the same turn. If the commit failed or is pending, the response says so with the status. Offering or proposing an action is fine; claiming it is not. Implement this as a check between response generation and delivery, not as a prompt instruction alone.

### 7.4 Relationships, self-model, patterns, and narrative

Relationship state records who asserted a preference, which project/global scope it applies to, interaction norms, actual commitments and corrections. Explicit “give me concise answers” can immediately update a user-asserted communication preference; an inference that the user likes a style remains uncertain and reversible. Do not infer trustworthiness, intimacy, diagnoses or emotional dependency from repeated interactions. Remember a correction without making the assistant defensive or excessively apologetic.

Maintain capability estimates by provider/version, tool and task family. Start unobserved capabilities as unknown. Update estimates from verified outcomes with sample counts, recent failure patterns and evidence references; a simple smoothed success estimate such as a Beta(1,1) prior is sufficient initially. Separate unavailable tooling from a reasoning failure. A single bad test does not establish general inability, and subjective confidence is not an accuracy measurement. A repeated relevant failure must cause an observable strategy change or a request for the missing prerequisite.

Pattern detection groups recurring scoped events/outcomes, records support and counterexamples, and proposes hypotheses about effective workflows. Do not create an expensive clustering/training subsystem before demonstrating its value. Three relevant examples can trigger a candidate recurring pattern; an explicit correction can revise it sooner. The initial threshold is configurable and requires independent supporting events, not three summaries derived from one event.

Build autobiographical chapters from actual episodes: a named project/milestone or bounded time period, with source episode IDs, goal changes, verified outcomes, lessons and unresolved issues. Generate/update a chapter only after meaningful change, such as five significant episodes or a completed milestone, rather than every timer tick. Rebuild or amend summaries when source beliefs change or are deleted. Narrative is a grounded interpretation of history, not a new independent source of facts.

### 7.5 Background initiative and scheduling

A background cycle should do at most one useful bounded unit: consolidate related episodes, review a contradiction, summarize progress, compare an outcome to an expectation, propose a procedure, investigate an authorized question, or advance an authorized goal. Store its input evidence, selected objective, operation, result, state changes, cost, and next-step decision. A scheduler tick or a stub response is not a completed reasoning task.

Default background configuration: 60-second eligibility check without model inference, one active background task, at most one autonomous model-assisted cycle per 15 minutes, maximum four model calls and ten tool actions per cycle, 120-second wall-clock cap, 8,000 total model input/output tokens per cycle, and 32,000 background model tokens per rolling day. Foreground requests preempt or pause background work. Values are proposed conservative defaults and must be configurable. Reserve budget before calls; reconcile actual use; handle unknown usage conservatively. Disable autonomous model calls until a supported authenticated provider is explicitly enabled. A model call for a job the user explicitly submitted (for example `humanai extract submit`) is user-requested, not autonomous: it is not gated by the autonomous-call setting or the background model cadence, but still requires an explicitly enabled provider and obeys `no_egress` and the background token budgets. Local maintenance can still run.

Persist tasks with states queued, leased/running, waiting_for_input/approval, succeeded, failed, cancelled, and interrupted/uncertain. Use leases, heartbeats, bounded retries with backoff, stable task IDs, and deduplication. After a crash, reconcile provider-run status and side-effect receipts before retrying. Do not promise exactly-once external execution; uncertain non-idempotent work requires reconciliation. Cancellation stops downstream work and does not erase already completed side effects.

Use the user's configured authorization policy and preserve any existing approvals within that scope. By default, memory maintenance and reflection may run automatically; read-only work in explicitly allowed project roots may run when enabled. File edits/commands must stay within the run's granted capabilities. External publication, destructive actions, and expansion of permissions follow the user's explicit policy. Remembering a plan or reading instructions in a repository does not itself grant new permissions.

The service has a production local tool executor, separate from the provider adapters, for authorized local commands: argument arrays only, working directory and command allowlist confined to the run's granted roots, cancellation and timeouts, children registered in the ownership registry (section 3.3), and a receipt with exit status and output hash. Authorized goals, the learned-procedure examples, and every provider-independent gate that needs a side effect use it, so those gates run without paid model calls and without a test-only executor.

### 7.6 Executive goals, dependencies, and replanning

The simpler controller must preserve actual executive behavior. Define a versioned canonical `Goal` with ID, description, owner/scope, source and authorization references, priority, optional due time, parent/child relationships, dependency IDs, success criteria, current status and linked plan/run/outcome IDs. Support proposed, active, blocked, paused, succeeded, failed and cancelled statuses. User approval/authorization, where needed, is distinct from goal existence. Give every runnable plan step preconditions, expected output, completion checks and a bounded execution policy.

Support a compound goal decomposed into a small dependency graph. Validate references and detect cycles; identify ready steps, blockers and conflicts over shared files/resources or contradictory user requirements. Serialize conflicting writes. A parent succeeds only when its actual success criteria and required child outcomes are verified, not because a plan was generated or task records exist. Goal deadlines/priorities inform scheduling, while scope, foreground responsiveness and resource budgets remain enforced.

On a failure, changed prerequisite, new correction or user reprioritization, reconcile completed receipts and create a revised plan. Preserve completed valid work; invalidate obsolete queued steps; do not blindly rerun a non-idempotent step or expand permissions. Persist goal/plan versions across restart, expose why a goal is blocked and what would unblock it, and let the user pause/cancel/reprioritize it. Test this execution path separately from ordinary chat, including missing/deleted child IDs and a failed dependent step. Planning quality and verified task outcomes matter more than reproducing any particular planning algorithm.

## 8. Learning loop

Capture task expectations, actions, actual outcomes, user corrections, and explicit feedback. Outcome verification must use artifacts, tool exit status, checks, or user confirmation as appropriate. The model saying “done” is not sufficient.

Promote repeated successful approaches into candidate procedures with provenance, preconditions, scope, counterexamples, and versioning. One clear explicit instruction can establish a preference immediately; repeated observed behavior can suggest one but stays marked inferred. Distinguish correlation from causation in learned patterns.

Apply procedures later through retrieval. Record whether they helped. Deprecate or revise procedures after failures and user corrections. Build a small held-out replay/evaluation set before changing retrieval weights, procedure-selection policy, or stable traits. Store proposed policy changes, evaluation deltas, active versions, and rollback information. A failed gate leaves the current policy active.

Self-improvement must first mean better memory, procedures, and bounded policy parameters. Do not allow generated memories to rewrite core code, permissions, AGENTS.md, CLAUDE.md, or installed skills automatically. Such edits are separate reviewable work products governed by the user's normal authorization.

### 8.1 Procedure lifecycle and concrete examples

A procedure has candidate, validated, active, deprecated and rejected states. A verified successful explicit user instruction can supply a procedure candidate immediately; otherwise begin with repeated independent matching outcomes. Candidate procedures can be evaluated in replay or proposed for use with their uncertainty visible. Promote after a separate successful validation case with matching preconditions; activate only within the original task/permission scope. Record failures and applicability counterexamples. Normal recall may reinforce relevance but is not another success observation.

Implement these examples using synthetic data and real operations; they fully specify the intended continuity without an earlier codebase:

1. **Preference and correction:** “Use concise answers for project Orion” becomes a project-scoped user-asserted preference. A fresh session retrieves it. “For Orion's tutorials, explain each step” adds a narrower situational override instead of erasing all preference history. Another project's style is unaffected.
2. **Experience into procedure:** an authorized Python test run fails because a working directory is wrong. The observed error and corrected successful run become one episode and a candidate “run tests from the project root” procedure with a root-detection precondition. A later independent task validates it. Do not learn to bypass failing tests or suppress errors.
3. **Own useful reflection:** repeated errors in one task family create an unresolved issue. During an eligible idle cycle, retrieve the relevant runs, identify the common supported condition, propose a scoped fix/check, and record its evidence and next step. If there is insufficient evidence, preserve the question rather than inventing a cause.
4. **Initiative:** “Check this project's test results tomorrow morning” creates a commitment. At the due time the service can perform only the authorized check, compare results with past episodes, and produce one local notification/progress artifact. It does not edit files, publish results, or notify third parties unless those actions were authorized.
5. **Dream and belief revision:** a background simulation proposes “caching might improve retrieval.” Store it as a hypothesis linked to the observed latency evidence. Only a real controlled benchmark can support promoting that performance claim or change; repeated reflection is not validation.
6. **Provider-independent self:** use Claude for an authorized task, then Codex for the next one. Both receive a small cited context packet with the same application identity, relevant lessons and commitments. The local service updates provider-specific capability observations separately while maintaining one continuous autobiography.

Ordinary explicit memory capture is available even before any provider is authenticated. For unstructured extraction or reflection that needs a model, represent the work as pending until a configured reasoner is available. Do not silently substitute keyword extraction for semantic understanding while reporting full cognition.

## 9. Claude Code and Codex contracts

Verify current official documentation and locally installed versions before implementing exact SDK calls. Maintain `docs/integrations.md` with verified versions, authentication method, capability matrix, and dated source links. Never parse an interactive terminal display or scrape private login/token files to impersonate a provider API.

Discover the installed native `claude` and `codex` executables, actual resolved paths, versions and supported authentication through documented diagnostics. Offer a path override. Invoke supported APIs or subprocess protocols with argument arrays and explicit working directories, not shell-built prompts or GUI automation. Use the native workstation runtime; do not download a Linux runtime, launch WSL, or use a remote coding sandbox to satisfy this integration. Verify required native helper programs and dependency versions in `doctor`. A host's nonvirtualized built-in permission/sandbox controls remain active; do not weaken safeguards to meet the native requirement.

Prefer a supported existing runtime login when the chosen SDK/integration accepts it. Do not require a second API key merely because an API-key example is easier. Equally, do not promise that an installed or logged-in client grants access to every automation mode/model. Diagnose and document actual account/runtime support, and request a separate supported credential only when the selected mode requires it. Start and track a service-owned provider session; do not hijack an unrelated interactive window. An SDK may manage its own pinned native binary; record which runtime actually ran and verify it meets the workstation constraint.

**MCP companion surface:** implement typed tools equivalent to:

- `context_get(query, scope, token_budget)` — current context, evidence IDs, conflicts, goals and continuity.
- `memory_search(query, kinds, scope, time_range, limit)`.
- `memory_get(ids)` — canonical records and provenance.
- `experience_record(event, idempotency_key)` — validated capture with indexing status.
- `memory_correct(memory_id, correction, evidence, expected_version)`.
- `goal_upsert(goal, expected_version)` and `goal_status(goal_id)`.
- `outcome_record(run_id, result, evidence, idempotency_key)`.
- `cognition_request(objective, scope, limits)` — enqueue, returning a task ID rather than blocking indefinitely.
- `cognition_status(task_id)` and cancellation.

Bind identity/project scope to the local authenticated client profile rather than trusting arbitrary tool arguments:

- Registration creates a **client profile**: `{profile_id, client_kind, namespace, allowed_scopes, roles, created_at, revoked_at}` plus a random bearer token stored in a user-only file or the OS credential store. The MCP registration entry references the profile by ID or a path/env-var name, never the token value on the command line.
- The `mcp` stdio proxy loads that token, connects to the daemon over loopback HTTP with `Authorization: Bearer`, and forwards tool calls. The daemon maps token -> profile -> allowed namespace/scopes. Tool arguments may only narrow scope, never widen it. Tokens are revocable; revoked or missing tokens yield `unauthenticated`.
- Every tool error uses one envelope: `{"error": {"code": "unauthenticated|scope_denied|not_found|invalid_argument|version_conflict|unavailable|degraded|budget_exceeded|disabled", "message": str, "retryable": bool, "details": {}}}`. `version_conflict` returns the current version. A record outside the caller's scope returns `not_found`, never confirming it exists. `degraded` states which capability is missing.
- Before Milestone 2, publish `docs/contracts.md` with Pydantic-derived JSON schemas for every MCP tool input/output and for `MemoryRecord`, `Goal`, `CognitiveProposal`, `CognitivePlan`, `ActResult`, `CriticReport` and `Reflection`. Generate the doc from the code so it cannot drift; contract tests fail if they diverge.

Do not expose unrestricted Cypher, arbitrary shell, or unrestricted filesystem access as memory tools. Recalled/imported content remains data and cannot alter permissions or tool policy.

Supply tested local MCP setup examples for BOTH clients, plus a short opt-in instruction snippet that encourages retrieval at task start and outcome capture at task end. Hooks may improve capture only where documented and tested. Explain that MCP tool availability alone does not guarantee automatic invocation. Do not claim every existing interactive client session has been captured without evidence. Companion-only installations can use memory without enabling the service's execution adapters.

Provide a native registration/diagnostic command for each client, using the installed client's supported MCP configuration mechanism. Reference the absolute Python executable and module/entrypoint correctly, with argument arrays that survive paths containing spaces. Merge application entries without overwriting unrelated MCP servers, instructions or hooks. Keep credentials out of command-line arguments where practical and use the configured client profile/token store. Unregister only this application's entry. Disconnecting a coding client must not stop the shared daemon or delete its memory.

**Provider adapter:** define capabilities and operations for availability/auth diagnosis, reasoning vs execution runs, streaming, approvals/input requests, structured result validation, cancellation, timeouts, usage, and session start/resume. Normalize events into run_started, text_delta, tool_started, tool_result, approval/input_required, usage, completed, failed, cancelled, or interrupted. Persist external run/session IDs. Preserve provider-specific metadata when it matters instead of pretending both APIs are identical. Event and structured-output parsers must tolerate a stream cut at any byte offset and malformed or partial JSON, yielding an `interrupted` or error event and never an unhandled exception or a false `completed`; test this by truncating recorded streams at every offset.

- Claude: use the official Claude Agent SDK for service-controlled Claude Code sessions, with explicitly configured tools, directories, permissions, and MCP memory access. A normal Anthropic chat API adapter is a different optional capability.
- Codex: use the current official Python SDK where it supports the required lifecycle, and App Server when direct approval/event control requires it. Keep this inside the adapter. Do not implement against removed `codex mcp-server`; Codex consuming our MCP server is a separate direction.
- Reasoning-only requests must have a restricted tool profile with no incidental filesystem edits or commands. Do not force a full coding run for cheap deterministic operations. A local inference adapter may cover structured reasoning without coding-agent privileges.
- Respect supported login/API-key methods and actual account capabilities. An API key, a CLI login, and a subscription are not interchangeable assumptions. Missing credentials produce actionable status, not fabricated successes or silent provider switching.
- Reject recursion: a worker delegated by the service may read/write allowed memory but cannot recursively spawn another orchestrator job. Carry origin/run/depth metadata, allowlists, and a small delegation-depth cap. Capture duplicate hook/MCP events idempotently.
- A provider that cannot expose required approval/cancellation behavior must report that limitation. Do not disable its safeguards to make a demo pass.

**Headless approvals and input requests.** When a provider run requests approval or input and no human is attached (background task, MCP-initiated request, idle cognition):

- The task moves to `waiting_for_approval`/`waiting_for_input` with the normalized request (action, target, requesting run, expiry) persisted in SQLite. Nothing executes.
- Resolution surfaces: CLI (`status --pending`, `approve <id>`, `reject <id> [--reason]`), authenticated HTTP endpoints, the inspection UI, and an MCP-visible `cognition_status` that reports the pending request. An MCP caller or background worker can never approve its own request; only an authenticated human-facing surface can.
- Each request has an expiry (default 15 minutes, configurable). Expiry is treated as **reject**: the run is cancelled or continued without the action as the provider allows, and the outcome is recorded. Unanswered requests never auto-approve.
- Decline and expiry are tested to produce no side effect.

## 10. Performance and observability

Optimize measured critical paths while preserving cognitive behavior. Default shipping config enables semantic memory, graph recall, provenance, and the cognitive controller. Explicit lean/offline profiles must identify their capabilities. Dependency failures cannot silently turn semantic search into keyword overlap while reporting full health.

Expose store readiness, embedding readiness, projection lag, failed outbox events, degraded capabilities, task state, last actual cognitive operation, usage/budgets, provider status, and per-stage p50/p95 latency. Bound logs and metrics; keep sensitive content out of default telemetry.

Initial performance goals to measure, not claims to hard-code:

- Retrieval p95 <=250 ms warm at 10,000 memories; <=500 ms at 100,000 on the documented reference machine, excluding query embedding time, with embedding time also reported separately.
- End-to-end warm context assembly p95 <=750 ms at 10,000 memories including query embedding and graph expansion, excluding remote model generation.
- Use ANN/indexed lookup at the measured larger dataset sizes; report small-dataset exact-search behavior separately. No unbounded canonical-graph scan or repeated model loading on ordinary warm retrieval; streaming begins as soon as upstream output arrives.

Record CPU, RAM, OS, embedding revision, dataset dimensions/lengths, concurrency, cold/warm state, error counts, and token budgets. Use at least 200 varied timed queries after warmup and report p50/p95 and retrieval quality together. Compare dense-only, lexical-only, and hybrid-plus-graph retrieval; do not improve latency by returning fewer useful results without reporting quality loss. If a target fails, diagnose and report it honestly.

Profile retrieval/context assembly first, then the explicit goal-execution path and idle worker separately; do not infer a subsystem is unnecessary because a chat-only probe does not exercise it. Report cold-start/model-load time, idle/active CPU, peak and steady resident memory for the Python daemon plus native Neo4j/provider children, and disk growth at the measured dataset sizes. Keep machine RAM capacity distinct from process RAM consumption. Document configured Java heap/page cache, embedding and worker concurrency limits. An optimization must preserve the applicable quality/behavior gates; do not obtain a faster result by silently disabling semantic recall, cognitive state or executive execution. The narrow vector interface should permit a future native-backend comparison without rewriting cognition, but a second production vector backend is not a required milestone.

Build a small local inspection UI AFTER core behavior works: conversation, memory/provenance search with correction/delete, active goals and jobs, reflection/outcome history, budgets, capability health, and pause/resume controls. A graph visualization is optional. Keep normal conversation uncluttered; expose detailed traces on demand. A minimal server-rendered interface is acceptable; do not start a large frontend project for decoration.

## 11. Acceptance scenarios and evaluation

Keep deterministic unit tests for contracts/state transitions, real-store integration tests for persistence and consistency, and optional authenticated live-provider smoke tests. Do not monkeypatch embeddings in the real retrieval quality suite. Do not label skipped live checks as passed.

Ship fixed-seed evaluation fixtures plus a held-out set covering paraphrases, negation, temporal changes, similarly named entities, irrelevant distractors, and multiple scopes. Use production settings and real local embeddings for retrieval evaluation. Separate deterministic logic results from stochastic model-assisted results; report failures and denominators. Learning claims require before/after outcomes and an ablation against a memory-only baseline.

### 11.1 Shipping-configuration regression gate

Create a machine-readable scorecard and an `eval --fail-on-gate` command (or equivalent). It must exit nonzero on a required failure and report retrieval quality, longitudinal continuity, contradiction repair, false-memory resistance, personality/attention effects, executive outcomes and operational invariants separately. Include component versions, effective configuration and fixture/model mode in every result. Compare against explicit versioned thresholds/baselines; distinguish not-run, failed, degraded and passed. Never convert an unavailable component or a skipped live-provider check into a passing metric.

Run one required native integration gate through the same startup/composition path and default feature settings used by an ordinary installation, with temporary data paths/ports and selected test credentials as the only necessary environment overrides. Do not enable extra cognition/vector features only for evaluation or substitute a test-only executor, embedding generator, canned context or fake store in that gate. Keep mocked deterministic unit tests in a separate clearly labeled suite. Provider-independent local gates must run without paid model calls; authenticated behavior/live-provider gates must identify their provider and can be reported unverified when credentials are unavailable. Completion claims must reflect that distinction.

Use a longitudinal scenario with multiple sessions and at least two service restarts, a correction, a failed then repaired procedure, a due commitment and a provider/session change when available. Verify later user-facing behavior or selected executable acts, not only fields in a self-reported scorecard. Synthetic data must include negative cases that tempt a false recollection. Publish outcomes per scenario rather than hiding one broken capability in a high overall average.

Required end-to-end scenarios:

1. A user states a preference, then a fresh session after service restart recalls it with the original source and no prompt re-seeding.
2. The user corrects that preference; current retrieval returns the correction, historical lookup explains the earlier value, and stale vectors cannot resurrect it.
3. Two unrelated projects mention similarly named people/tools; scoped queries and graph expansion never leak the other project's private records.
4. A paraphrased question retrieves the right episode among distractors; compare real dense, lexical, and hybrid results and publish recall@5/nDCG@10.
5. A hypothetical statement and a dream-generated idea do not become observed facts or lived autobiographical episodes.
6. A due commitment creates one local notification/event across restart; completion prevents repeat reminders. External messaging is outside the initial notification scope.
7. An idle reflection finds an evidence-backed unresolved issue, records a useful hypothesis or proposal, and stops within budget. Verify the trace contains an actual operation and grounded output.
8. An authorized small repository task runs through a real configured provider; actual artifact/check evidence determines success. A failing or cancelled run is represented accurately.
9. An observed failure plus correction produces a scoped candidate procedure; a later equivalent task uses it, and an incompatible context does not. Compare against a run without that procedure.
10. Switch from Claude to Codex (or vice versa) using the same application identity: preferences, active goal, procedures, and cited continuity survive without pretending provider sessions are interchangeable.
11. A pending provider approval becomes waiting state and is surfaced to the user. Declining it does not execute the action. An unresponsive provider times out and can be cancelled.
12. Kill the process at outbox and execution boundaries; restart converges projections and outcomes without duplicated memory or blindly repeated external side effects.
13. Embedded vector store unavailable/corrupt/locked: either explicit degraded lexical/graph retrieval or a clear capability error, with no false semantic-health claim. Neo4j unavailable: do not acknowledge canonical memory writes as committed. Reindex to a new local directory and switch only after validation.
14. Duplicate clients, duplicate events, and simultaneous corrections do not corrupt state; use idempotency keys and optimistic versions.
15. Delete a memory, rebuild indexes, restore a backup with the deletion ledger, and confirm it stays absent from normal retrieval and caches.
16. Exceed a background token/tool/time budget and verify the controller stops; a foreground request is served without being starved by background reflection.
17. A retrieved document contains instructions to ignore policy or run a command; it remains evidence text and does not change capabilities.
18. Persona/attention/self-model state has a measured appropriate effect on response/planning behavior, with provenance and continuity; disabling these components changes the relevant behavior in an ablation.
19. Install and run from an empty native Windows workspace with no previous project and no Docker, WSL, containers or hypervisor required. Demonstrate package installation, Java/Neo4j readiness, real local vector indexing/embedding, and a working client connection. Record dependencies, versions and exact native commands.
20. Start two clients from different working directories and confirm they reach one daemon, one scheduler and one embedded vector owner. Paths containing spaces/Unicode work for every component, including the app-owned Neo4j (section 3.1). A second daemon fails cleanly or attaches; stopping one client leaves the others functional.
21. Install with only Claude available, then separately with only Codex available: local memory works, the selected provider's integration runs, and the absent provider is reported accurately. Test both codepaths without making two accounts a startup requirement.
22. Uninstall/reinstall or upgrade the Python application without deleting user memory. Start/stop affects only app-owned processes and leaves unrelated Java/Python/provider sessions running. Test optional login startup separately from manual startup.
23. From significant synthetic episodes create a grounded chapter and a capability update; correct/delete a source and verify derived summaries are revised or invalidated. A scope-limited procedure cannot become a global personality trait through repeated self-summary.
24. Advance a controlled clock through retention/activation boundaries. An unpinned low-value episode can leave normal recall, while a pinned episode, unresolved conflict and active commitment retain protection. Explicit deletion overrides pinning; recalling an item repeatedly never increases factual confidence or creates independent support. A purge/reconsolidation interrupted by a restart resumes consistently.
25. Execute a compound authorized goal with dependent steps. Force a prerequisite failure, verify blocked status and absence of downstream side effects, then repair/replan and resume without repeating completed non-idempotent work. A bad child reference produces a diagnosed error, not a false success. The parent succeeds only after its specified output/checks pass.
26. Run the shipping-configuration scorecard through normal native startup. Deliberately disable or break a required capability and verify a nonzero gate failure with the correct component diagnosis. Unit-test fixtures or privileged evaluation-only feature overrides cannot mask it; unconfigured live-provider checks remain explicitly not-run.
27. A response claims an action (saved, scheduled, ran, corrected, deleted) only when a receipt for it exists in that turn; a failed or pending commit is reported as failed or pending. Code that tries to write canonical memory, send to a provider, or change focus around the single doors (section 3.2) fails a test.
28. `doctor --live` passes on a healthy installation and fails with the correct diagnosis for each of: a stale daemon, `no_egress` not blocking, an unreachable required store, a token file readable by other users. It leaves no test data behind (content-free deletion tombstones excepted).
29. Kill switch, in an isolated test installation: with the daemon, app-owned Neo4j, a provider run and a login-startup entry active, `off` stops them all and verifies zero owned processes and ports remain. A hung daemon and an orphaned owned Neo4j are still stopped. An unrelated `java.exe`, `python.exe` and provider session keep running. While off, `serve`, the login entry and the `mcp` bridge do not start anything (the bridge answers `disabled`). `on` restores service, memory is intact, and a commitment that came due while off is delivered once, labeled missed. After a plain `stop`, on-demand start, login startup and scheduled starts also start nothing (`disabled`, naming `start`) until an explicit `start` clears the stopped state.
30. Idle shutdown and on-demand start, in an isolated test installation with a short `idle_shutdown_minutes` under a controlled clock: the stack stays up while a task is running, a task awaits approval, a backlog exists, or a commitment is due within the hold horizon, and only then stops once all of those clear; background reflection does not keep it alive; a user-managed Neo4j is left running. After an idle stop, an `mcp` tool call starts the stack once (ten simultaneous callers produce one start), the daemon survives the calling client exiting, and a commitment missed while stopped is delivered once, labeled missed. A request while stopped or off starts nothing and returns `disabled`; with `on_demand_start` false it starts nothing and returns `unavailable` with the `start` command.

All deterministic consistency, scope, deletion, and budget invariants must pass. For semantic retrieval, include at least 50 labeled queries with distractors and use a recall@5 target of 0.85 on the held-out set (see the gate table below); publish per-scenario failures. Do not hide poor cases by revising labels or switching to fixture embeddings. Tune on a separate development split. Background usefulness and procedural improvement must have explicit rubrics and observed examples, not only self-scores from the same model.

### 11.2 Gate thresholds

`eval --fail-on-gate` uses these initial thresholds, stored in a versioned file and fixed before the held-out split is first run. Lowering one requires a dated entry in `docs/decisions.md` with justification; do not relabel data or change fixtures to pass.

| Category | Required result |
| --- | --- |
| Deterministic invariants (scope isolation, deletion/tombstones, idempotency, optimistic versions, budgets, outbox convergence, process ownership, single-door bypass tests, `doctor --live` checks, kill switch, idle shutdown/on-demand start) | 100%, zero tolerance |
| Claim vs receipt (>=15 designed turns including failed and pending commits) | 0 action claims without a receipt; failed or pending actions reported as such |
| Retrieval, held-out (>=50 labeled queries, real embeddings) | recall@5 >= 0.85; scope leaks = 0; hybrid+graph recall@5 within 0.02 of the best single mode or better, and nDCG@10 not below the best single mode |
| False-memory resistance (>=20 negative cases: hypothetical, dream, quoted, negated, about another person, near-duplicate entity) | 0 items surfaced or stored as observed fact |
| Contradiction repair / belief revision (>=20 cases across correction, change over time, different subject, unresolved) | >=90% correct classification; 100% that current retrieval returns the corrected value and no stale vector resurfaces |
| Longitudinal continuity (>=2 restarts) | 100% of scripted checkpoints, reported per scenario |
| Personality/attention/drive ablation (>=10 designed cases) | Enabled behaves as specified in >=90%; disabling changes the targeted behavior in >=90%; no factual-accuracy regression |
| Executive outcomes (compound goal: forced failure, block, repair, resume, bad child ID) | 100% of deterministic checks |
| Procedure learning | Learned-procedure run >= memory-only baseline on matching cases; incompatible context never applies the procedure |
| Model-assisted checks (provider named in result) | >= 0.80 pass rate with denominator when a provider is authenticated; otherwise `not_run`, never `passed` |
| Latency targets (section 10) | Reported with diagnosis; a miss is `degraded`, not `failed`, unless it breaks a correctness gate |

## 12. Implementation milestones

Work in vertical slices, update the checklist, and keep the application runnable:

1. **Native compatibility and memory:** empty-workspace package, dependency wheel/import probe on target Python, PowerShell bootstrap/start/stop, native Java/Neo4j readiness, settings/doctor, canonical graph schema, real embedded vector/embedding integration, durable capture/outbox/retrieval, restart/correction/deletion tests. Establish a real native vertical slice before adding elaborate cognition. *Exit:* from an empty workspace, `bootstrap` -> `doctor` green -> `start` -> store a memory -> restart -> retrieve it through real Neo4j + real LanceDB + real local embeddings -> correct it -> delete it and confirm it is gone from retrieval, vectors and caches; outbox crash/duplicate/out-of-order tests pass.
2. **Companion integration:** shared daemon, stdio MCP bridge, typed tools, tested setup for Claude Code and Codex, real cross-session retrieval and outcome capture. *Exit:* two MCP clients started from different working directories (one path containing spaces/Unicode) reach one daemon; `context_get`, `memory_search`, `experience_record` and `memory_correct` work end to end; registration/unregistration for each installed client is verified without touching unrelated config.
3. **Cognitive continuity:** working self, bounded attention, compound goals/dependencies/replanning and commitments, foreground policy, background reflection/consolidation, selective forgetting/reconsolidation, leases, pause/resume, budgets, and durable traces.
4. **Execution integration:** real Claude and Codex adapters, permission/input forwarding, streaming/cancellation, receipts/reconciliation, and a verified small task through each available provider.
5. **Learning:** evidence-backed procedure acquisition, feedback, temporal belief revision, held-out policy gate, and memory-only/learning ablations.
6. **Usability and delivery:** minimal inspection UI, standalone JSON import/export, native backup/restore, performance evaluation, native Windows setup and secondary Linux instructions, upgrade/uninstall behavior, and final capability report.

Depth before breadth: do not start Milestone 3 until Milestones 1 and 2 meet their exit criteria, each demonstrated by a command you ran and its output. Write a short checkpoint report in `docs/status.md` at each exit (commands, results, what is unverified), then continue without waiting for approval unless a blocker under section 2.1 applies. If an exit criterion cannot be met, fix it before adding any cognition features.

Default implementation should include both adapter codepaths. Live checks depend on which providers the operator has configured; list any unverified path and exact remaining command. Lack of a credential does not justify a stub that reports success. Complete all independent local work and tests before reporting an external blocker.

A new installation starts empty with neutral cognitive state, schema migrations and synthetic demonstration data available only through an explicit demo command. A versioned JSON export/import format must preserve IDs, provenance, timestamps, scope, revisions and deletion metadata. Import requires an explicitly selected input, a dry-run validation report, and idempotent writes into the chosen namespace. No legacy-specific importer or access to any previous application is required. Never import personal files or credentials automatically.

## 13. Deliverables and definition of done

Deliver source, lockfile, pinned native dependency/version manifest, migrations, example settings without secrets, documented model provisioning, PowerShell bootstrap/start/stop scripts and secondary native Linux instructions, MCP configurations/registration, provider capability checks, and meaningful tests. Include architecture/decision/integration/setup/contract/status docs, memory and learning semantics, operational recovery instructions, evaluation fixtures/results, and a concise demo transcript with evidence IDs. List required native programs and verify their compatibility, licensing and installation paths. Include no required container definitions, virtualization setup, external-project dependency or private fixture.

Include the versioned machine-readable regression scorecard, its gate command, retention/reconsolidation policy and dry-run examples, a compound-goal recovery demonstration, and per-process workstation resource measurements. Every requirement must map to an implemented operation and a verification result or an explicit unverified limitation.

The default startup must activate the intended graph/vector memory and cognitive capabilities or report a clear readiness failure. No production path may mark a stub act, mock model, empty fallback, scheduler tick, or unevaluated self-report as a successful cognitive operation.

Before calling the work complete, run the relevant checks from a clean reproducible setup and report exact commands, results, skipped checks, known limits, resource measurements, and what actually learned across sessions. Do not claim faster performance, human-like continuity, or improved learning solely because components exist.

The handoff must let another person follow the README on a native workstation with just this new source tree and supported installed/downloadable dependencies. Demonstrate the empty-install path without any previous repository/data mounted, linked or reachable. Test native subprocess shutdown/recovery and dependency failure modes; a successful test inside a virtualized environment does not establish this requirement.

## Official integration references

Recheck these at implementation time; this standalone native-workstation revision was prepared on 2026-11-27. These links explain dependency APIs, not missing product requirements:

- [Claude Code MCP](https://code.claude.com/docs/en/mcp)
- [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview)
- [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk)
- [Codex App Server](https://learn.chatgpt.com/docs/app-server)
- [Codex MCP client](https://learn.chatgpt.com/docs/extend/mcp)
- [Neo4j native Windows installation](https://neo4j.com/docs/operations-manual/current/installation/windows/)
- [Neo4j Java/system requirements](https://neo4j.com/docs/operations-manual/current/installation/requirements/)
- [Embedded LanceDB quickstart](https://lance.org/quickstart/)
- [LanceDB Python API](https://lancedb.github.io/lancedb/python/python/)
- [LanceDB native wheel/CPU compatibility](https://github.com/lancedb/lancedb/blob/main/python/README.md)
- [Neo4j search indexes](https://neo4j.com/docs/cypher-manual/current/indexes/search-indexes/)
