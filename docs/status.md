# Environment status

Probe run 2026-11-27 by WP-00 (claude-opus-5-5), in SPEC 2.1 order. Re-probe after any environment change. No secrets were printed or private token files read; auth state comes from each CLI's own status command.

## Probe results

| # | Item | Result |
| --- | --- | --- |
| 0 | Hardware | Intel Core i7-12700 (12 cores / 20 threads, AVX2+FMA3, no AVX-512), 63.7 GB RAM, NVIDIA RTX 3060 (not required, not used), C: 123.7 GB free of 932 GB |
| 0 | OS | Windows 11 Pro 10.0.26300 x64, Windows PowerShell 5.1.26100; git 2.41.0; uv 0.7.2; Node (for `codex` npm shim) present |
| 1 | Python | CPython 3.13.5 (GIL build) at `C:\Python313\python.exe`. Note: `py` launcher default is 3.14; scripts must select 3.13 explicitly (`uv ... --python 3.13`). 3.12 and 3.10 also installed, unused |
| 1 | Wheels (3.13, win_amd64, `--only-binary :all:`) | Dry-run resolved 68 packages, then a real install into a scratch venv: all imported. pydantic 2.14.4, pydantic-settings 2.16.3, fastapi 0.165.0, uvicorn 0.54.0, httpx 0.29.0, neo4j 6.4.1, lancedb 0.41.0, pyarrow 26.0.1, numpy 2.5.5, onnxruntime 1.32.0, tokenizers 0.23.3, huggingface-hub 2.5.0, mcp 2.3.0, claude-agent-sdk 0.2.189, openai-codex 0.172.0, psutil 7.2.2, pywin32 312, pytest 9.2.0 |
| 1 | Native function checks | LanceDB: 2048x384 table in a path with a space and `ü`, IVF_PQ index built, prefiltered ANN search correct. ONNX Runtime CPU provider available. pywin32 Job Object created. Result `failures=0` |
| 2 | Java | Eclipse Temurin OpenJDK 21.0.12.1 LTS, `JAVA_HOME` set. Major version matches Neo4j 2026.10 (21/25); see risk R1 |
| 3 | Neo4j | Not installed (no `neo4j` on PATH, no `NEO4J_HOME`). Latest Community: 2026.10.2, `https://dist.neo4j.org/neo4j-community-2026.10.2-windows.zip` (246,302,174 bytes), published SHA-256 `f12f4b32e3db816faae8e833e2d53a7f23393b286e3170c8ee5cfab6893d1d9c` |
| 4 | Embedding model | `sentence-transformers/all-MiniLM-L6-v2` revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`, license apache-2.0, ships `onnx/model.onnx`; Hub API reachable. Not downloaded (WP-04 provisions it) |
| 5 | `claude` | `C:\Users\<user>\.local\bin\claude.exe`, Claude Code 2.1.332; `claude auth status` -> loggedIn true (first-party) |
| 5 | `codex` | npm shim `%APPDATA%\npm\codex.ps1`, codex-cli 0.167.0; `codex login status` -> logged in (ChatGPT); see risk R2 |
| 6 | Network | Reachable: pypi.org, files.pythonhosted.org, huggingface.co, dist.neo4j.org, neo4j.com, api.anthropic.com, chatgpt.com, registry.npmjs.org (15 s timeouts, one attempt each) |

## Gaps

Every probed gap, classified per SPEC 2.1, with the command that closes it. `check_plan.py --status` validates this table.

| Item | Class | Affects | Closing command |
| --- | --- | --- | --- |

Closed 2026-11-28 (WP-04): embedding models provisioned by `uv run python -m humanai.embedding provision --all` (also run by `scripts\bootstrap.ps1`) into `%LOCALAPPDATA%\HumanAILocal\models\` (SHA-256 verified); `doctor --live` embedding + vector check passes.

Closed 2026-11-27 (WP-01): Neo4j Community 2026.10.2 installed by `scripts\bootstrap.ps1` into `%LOCALAPPDATA%\HumanAILocal\neo4j\` (SHA-256 verified); static doctor `9 pass, 0 fail, 0 warn`.

## Risks (not gaps; must be settled by the named packet)

| ID | Risk | Owner | How to settle |
| --- | --- | --- | --- |
| R1 | RESOLVED 2026-11-27 (WP-01): Neo4j's Windows 11 JDK list names Oracle/Zulu, but Neo4j 2026.10.2 starts, authenticates and stops cleanly on the installed Temurin 21.0.12 (integration test + real install). Vendor caveat stays; re-verify on Java or Neo4j upgrades. | WP-01 | done |
| R4 | Neo4j's own Windows wrapper and bootloader fail on non-ASCII paths; the workaround depends on 8.3 short names (decisions.md #10, #11). The ASCII-fallback branch is unit-tested only, because 8.3 names are enabled here. | WP-01 | On a volume with 8.3 disabled: `uv run pytest tests/lifecycle -q` exercises the fallback end to end. |
| R2 | `openai-codex` 0.172.0 depends on `openai-codex-cli-bin==0.172.0` (bundled CLI), while the user's authenticated CLI is 0.167.0. | WP-14 | Decide whether the adapter drives the bundled binary or the user's CLI, and verify auth is shared; record in `decisions.md`. |
| R3 | RESOLVED 2026-11-28 (WP-04): the index is built with `create_index("vector", config=IvfPq(...))` (column first); the legacy metric-first call is not used. | WP-04 | done |
| R5 | Lexical retrieval uses `db.index.fulltext.queryNodes`, deprecated in Neo4j 2026.10 in favor of `SEARCH` (decisions.md #22); works on the pinned 2026.10.2. Removal would make lexical retrieval raise (never silently empty). | WP-19 / any Neo4j upgrade | After changing `[neo4j] version`: `uv run pytest tests/retrieval -q`; if the procedure is gone, move to `SEARCH` with a view-aware over-fetch. |

## Unverified

| Item | Why | Command that would verify |
| --- | --- | --- |
| Native Linux compatibility (WP-01: `bin/neo4j console` launch, SIGTERM-to-group stop, fcntl lock, 0600 secrets, XDG autostart) | No Linux workstation in this environment (VMs/WSL forbidden). Code paths exist, untested. | On a native Linux host with CPython 3.13 and Java 21: `sh scripts/bootstrap.sh && uv run pytest tests/lifecycle -q` (the integration test calls `bootstrap.ps1` and needs a Linux branch first). |
| Reuse of a user-managed Neo4j (`neo4j.mode = "external"`) | Implemented minimally (no launch, never stopped, auth check), not exercised; identity/namespace validation is WP-03. | Set `[neo4j] mode="external"`, `external_uri=...` and the password in `config/secrets.json`, then `uv run humanai start` and `uv run humanai doctor --live`. |
| Interrupted ANN index maintenance (SPEC 4) | Projection kill points are tested; a process killed during `VectorIndex.maintain()` (index build/optimize) is not. LanceDB commits are atomic, so the expected result is the previous index state. | Kill a subprocess running `maintain()` on a >= `ann_min_rows` table, reopen, assert `health().healthy` and correct top-1 (to add in WP-06 or WP-07). |
| Cross-process write serialization in capture | WP-07 makes the daemon the only writer process in normal operation (CLI/MCP are HTTP clients; doctor probes go through the API). The per-key lock is still in-process; a two-process race on one key was not tested (only `start --neo4j-only` component tests open stores in-process). | Two `humanai --root <r> serve --spawned` cannot coexist (daemon lock, tested); a concurrent-correction race through the API is tested in `tests/daemon` (one winner, others `version_conflict`). |
| Unstructured extraction with a reasoner; reversible entity merges (SPEC 5) | WP-05 builds the pipeline without a reasoner (`extraction_pending`) and never merges entities (exact subject keys). Stale-marking of derivatives on correction/delete is built (WP-12, decisions.md #30) and tested with fixture-written summaries; no production path writes derived summaries/chapters yet. | WP-15/WP-16: extraction through the reasoner lands in `remember`; derived records set `provenance.source_memory_ids` so staleness reaches them; regeneration/revalidation clears the `stale` tags. |
| Retention redundancy input and episode reinterpretation (SPEC 5.1, WP-12) | Archive priority uses event time, last useful access, importance, goal relevance (protection) and pinning; redundancy among low-value episodes is not an input. Reinterpreting an episode uses `memory_correct` (supersession, history kept) rather than a separate interpretation record. | WP-15/WP-16 with a reasoner: duplicate-episode clustering feeding `decide`; an interpretation record DERIVED_FROM the episode. |
| In-place switch to a restored root; restore of client profiles (WP-12) | Restore is verified into a clean isolated root (`tests/retention/test_backup_stack.py`); switching the live install to it is the operator's step, and client profiles/tokens are not part of a backup (credentials). | `humanai --root <new> restore <backup>`, then point `HUMANAI_HOME` at `<new>`, `humanai start`, `humanai register claude_code` / `codex`. |

| Idle shutdown under a controlled clock inside the detached daemon | The decision (`IdleTracker`, holds, drain) is unit-tested with a controlled clock; the subprocess daemon is tested with a short real window. WP-10 registered the ledger holds ("ledger tasks", "maintenance batch"; shown in `status` holds through the real daemon in `tests/cognition`); WP-11 registered "commitments" (shown in `status` holds through the real daemon in `tests/goals` and doctor). An idle stop held by a due commitment under a controlled clock is not tested end to end. | S30 in WP-17. |
| On-demand start initiated by a client whose own job forbids breakaway (real Claude Code / Codex job flags) | Verified with test-made kill-on-close jobs (with and without breakaway) and with a real `claude -p` that started the stack and exited; Claude Code's and Codex's actual job-object flags on Windows were not inspected. A nested job that forbids breakaway is detected by a probe process and answered `unavailable` with `humanai start`. | Run a client that sets a job without breakaway, then a tool call with the stack down: expect `unavailable` naming `humanai start` (covered by `tests/mcp/test_bridge_stack.py::test_job_without_breakaway_reports_start_command`). |
| S18 end to end: working-self state changing a real response/plan (WP-09) | WP-09 ships the state, the pure decision/scoring/attention functions, the focus door and the context-packet projection; their effects and ablations are unit-tested and the projection/persistence run through the real daemon. Since WP-10 the controller observes requests/outcomes/conflicts/questions and measured load, picks the default act with `next_act`, background tasks with `rank`, and the foreground working set with `attend` + `request_focus` (unit: clarify chosen under uncertainty, load measured). A response changed by the state needs a reasoner (WP-13/14). | WP-17 re-runs S18 with the components ablated once a provider is configured: `uv run pytest tests/selfstate -q; uv run pytest tests/cognition -q`. |
| Model-dependent cognition with a real reasoner (WP-10: respond, consolidate, reflect_on_outcome, repair turns, background model gate) | Since WP-13 the daemon attaches `ClaudeReasoner` when `[providers] enabled = ["claude"]` and the CLI is logged in; the reasoner itself is live-tested through the egress door (`tests/providers/claude/test_claude_live.py`). The controller's respond/consolidate/reflect handlers have not yet been run end to end with the real reasoner, and the operator's install does not enable a provider (an operator decision: it sends content to Anthropic). | Enable `[providers] enabled = ["claude"]`, restart, then a live `cognition_request` returning a claim-checked reply; WP-17 re-runs S18/S29 with it. |
| Scheduled authorized check compared with past episodes (SPEC 8.1 example 4, WP-11) | A goal with `due_at` runs its check once when due (late after downtime) and reports it once; the comparison with earlier episodes needs a reasoner or a defined comparison and is not built. | With WP-13/14: a reflect_on_outcome step after the check run; assert the notification cites prior episode ids. |
| Tool executor on Linux (WP-10: process-group kill on timeout/cancel) | Windows Job Object path tested; the `os.killpg` path is untested (no native Linux host). | On native Linux: `uv run pytest tests/cognition -q -k tool_executor`. |
| Registration into the operator's real Claude Code / Codex configs | Tested only in isolated `CLAUDE_CONFIG_DIR` / `CODEX_HOME` with the real CLIs; the operator's own configs were deliberately not modified. | `uv run humanai register claude_code; uv run humanai register codex; uv run humanai diagnose claude_code; uv run humanai diagnose codex` |

## Checkpoint: Milestone 1 exit (2026-11-28, WP-06, claude-opus-5-5)

SPEC 12 M1 exit met, by commands run in this session (Windows PowerShell, workspace root):
- `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\bootstrap.ps1 -SkipSync` -> `9 pass, 0 fail, 0 warn`, exit 0.
- `uv run humanai start` -> Neo4j ready; `uv run humanai doctor --live` -> `17 pass, 0 fail, 6 warn` (warnings are components of later packets: daemon, providers, tokens, MCP, egress door, projection lag until the daemon projects).
- Store -> restart -> retrieve -> correct -> delete: `tests/retrieval/test_m1_exit.py` on an isolated native install (CLI `doctor`, CLI `stop`/`start`, fresh objects, real Neo4j + LanceDB + MiniLM; gone from retrieval in every mode, vector rows 0, packet cache evicted, tombstones kept).
- Outbox crash/duplicate/out-of-order: `uv run pytest tests/contracts tests/graph tests/vector tests/lifecycle -q` -> 86 passed (WP-04 projector tests included).
- Retrieval quality: held-out hybrid recall@5 0.931, nDCG@10 0.835, scope leaks 0 (decisions.md #21).
Unverified at M1: native Linux (above), external Neo4j reuse (above), interrupted ANN maintenance (above). M2 (WP-07, WP-08) is next.

## Checkpoint: Milestone 2 exit (2026-11-30, WP-08, claude-opus-5-5)

SPEC 12 M2 exit met, by commands run in this session (Windows PowerShell, workspace root):
- Two MCP clients from different working directories (one with a space and `ü 漢`) reach one daemon; `context_get`, `memory_search`, `experience_record`, `memory_correct` end to end through real bridge processes on an isolated native install: `uv run pytest tests/mcp -q -m "not live"` -> 22 passed (also: `disabled` while stopped/off, ten simultaneous calls after an idle stop -> one start, CLI on-demand start, job without breakaway -> `unavailable`, daemon survives the client's job being closed).
- With each installed client: `uv run pytest tests/mcp -q -m live` -> 2 passed: real Claude Code 2.1.332 recorded a fact through the bridge (`source_type mcp:claude_code`), real Codex CLI 0.167.0 recalled it with `context_get` through the same daemon; a real `claude -p` started the stack on demand, exited, and the daemon kept running.
- Registration/unregistration for each installed client without touching unrelated config: `tests/mcp/test_register.py` with the real `claude` / `codex` CLIs in isolated config homes (unrelated servers and keys unchanged, foreign same-name entry refused and kept, unregister removes only ours).
- Regression: daemon 19, lifecycle 30, contracts+graph+vector 56, capture 12, retrieval 10 passed; `doctor --live` 22 pass, 0 fail, 2 warn (provider adapters WP-13/14, egress door WP-10).
Unverified at M2: registration into the operator's own client configs (not modified by design; command above), real clients' job-object flags (above), plus the M1 items. M3 (WP-09) is next.
| Claude auth method (WP-13 re-probe 2026-12-03) | `claude auth status` now reports `authMethod: api_key` (an `ANTHROPIC_API_KEY` in the environment takes precedence over the claude.ai login, per the CLI's own warning); WP-00 recorded a first-party login. Both work with the SDK; live WP-13 runs used the API key. | `claude auth status` |
| Delegated execution reachable from outside the service (WP-13) | Orchestrator delegation (`execute_authorized_task` with `provider`) is built, live-tested through the controller, and its approval surfaces are tested against a real daemon; no client-facing API submits a delegated step yet (goal steps carry `argv` only). | A later packet (WP-15/16/17) that delegates calls it through the controller; WP-17 S8/S11. |
| Model behaviour with non-ASCII working directories (WP-13) | Live: haiku dropped the `ü` of its cwd and wrote to a sibling path; the gate sent it to approval (fail-closed) and the check step failed the task. Live tests use an ASCII-with-space repo path. | Re-run `tests/providers/claude/test_claude_live.py` with a non-ASCII `work` path and a stronger model when needed. |
| Linux provider process ownership (WP-13) | On Linux `ChildJob.adopt` registers the SDK's CLI child but cannot move it into a process group after spawn; `off` stops it by registry PID, its tool children only via the CLI. | `uv run pytest tests/providers/claude -q -m live` on native Linux. |
