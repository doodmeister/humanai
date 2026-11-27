# Decisions

Append-only. Each entry: number, date, packet, decision, reason. Proposed SPEC changes are marked `PROPOSED` and need a human.

## 1. 2026-11-27 WP-00: package name and layout
Package `humanai` under `src/humanai/`, tests under `tests/<area>/`, pytest markers `unit`, `integration`, `live`. Reason: PLAN.md default, nothing argues against it.

## 2. 2026-11-27 WP-00: interpreter is CPython 3.13 (no fallback)
CPython 3.13.5 x64, regular GIL build. A wheel-only (`--only-binary :all:`) install of the full intended set succeeded on win_amd64 and every import plus the native checks passed (see `status.md`), so the SPEC 3 fallback to 3.12 is not triggered. The `py` launcher defaults to 3.14 on this machine, so every script must select 3.13 explicitly (`uv ... --python 3.13`); never rely on `python`/`py` defaults.

## 3. 2026-11-27 WP-00: intended dependency set (versions observed, pinned later by WP-01 lockfile)
Runtime: pydantic 2.14.4, pydantic-settings 2.16.3, fastapi 0.165.0, uvicorn 0.54.0, httpx 0.29.0, neo4j 6.4.1 (official driver), lancedb 0.41.0, pyarrow 26.0.1, numpy 2.5.5, onnxruntime 1.32.0, tokenizers 0.23.3, huggingface-hub 2.5.0 (model download only), mcp 2.3.0, claude-agent-sdk 0.2.189, openai-codex 0.172.0, psutil 7.2.2, pywin32 312 (Windows only, Job Objects). Dev: pytest 9.2.0.
Not included: PyTorch/sentence-transformers (ONNX Runtime + tokenizers covers CPU embedding without torch, per SPEC 3), LangChain, Redis, any queue/framework. Lexical search: decide in WP-06 between LanceDB's built-in FTS and a stdlib/BM25 implementation; no package added now.

## 4. 2026-11-27 WP-00: Codex Python SDK is `openai-codex`
`openai-codex` (author OpenAI, repository github.com/openai/codex, `sdk/python`) is the official SDK. `openai-codex-sdk` has no project URLs and `codex-sdk` is Cleanlab's unrelated package; neither is used. Open item for WP-14: its CLI-binary pin vs the user's installed CLI (status.md R2).

## 5. 2026-11-27 WP-00: Neo4j target version
Neo4j Community 2026.10.2 Windows zip from `dist.neo4j.org`, verified against the published SHA-256 `f12f4b32e3db816faae8e833e2d53a7f23393b286e3170c8ee5cfab6893d1d9c`, unpacked under the per-user app data dir (outside the source tree), run as a user-level process. Java: Neo4j 2026.10 needs 21 or 25. The installed Temurin 21 is the right major version but not on Neo4j's Windows vendor list; WP-01 settles this (status.md R1).

## 6. 2026-11-27 WP-00: embedding baseline
Baseline `sentence-transformers/all-MiniLM-L6-v2` at revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41` (Apache-2.0, 384-dim, official ONNX export in repo) run through ONNX Runtime CPU. WP-04 compares it against one alternative and records the result here.

## 7. 2026-11-27 WP-00: plan and status checks
`scripts/check_plan.py` (stdlib) enforces: valid statuses, active packets have an agent, dependencies exist, no cycles, no two active packets with overlapping Owns, a `serial` packet is never active alongside another, every `verified` packet has a HANDOFF heading `## <date> <agent> WP-xx verified`. `--status docs/status.md` requires a `## Gaps` table whose `Class` is one of the four SPEC 2.1 classes and whose `Closing command` is non-empty. Risks and unverified items live in separate tables in `status.md`, so a risk is never mislabeled as a gap. `--selftest` proves each rule rejects a bad input.

## 8. 2026-11-27 WP-00: requirements checklist lives in PLAN.md
SPEC 2 asks for a milestone checklist mapping requirements to components and verification. `docs/PLAN.md` (packets with Spec sections, Scenarios, Exit) is that checklist, and `docs/architecture.md` maps packets to components. No parallel checklist is created; WP-19 produces the final requirement-by-requirement audit.

## 9. 2026-11-27 WP-01: interpreter pinned by `.python-version` = 3.13.5
`uv` otherwise picked a uv-managed CPython 3.13.3 for `--python 3.13`. `.python-version` pins the probed system 3.13.5 so the venv, lockfile and tests use exactly one interpreter. Never pass `--python` to `uv run`/`uv sync` in this repo.

## 10. 2026-11-27 WP-01: Neo4j launched by its JVM bootloader directly on Windows; graceful stop by console Ctrl-C
SPEC 3.1 allows this only where the wrapper cannot satisfy a requirement. Two did: (a) `bin\neo4j.bat`/`neo4j.ps1` fails on a non-ASCII home (`Failed to parse value for basedir ... ü`); (b) in console mode `neo4j stop` answers "Neo4j is not running" (it only manages the Windows service), so there is no own stop command.
Pinned command, verified for Neo4j Community **2026.10.2** with Temurin 21.0.12 (`neo4j.verified_launch_release`; `doctor` fails if the installed release differs):
`<java> -cp lib/* -Dbasedir=. org.neo4j.server.startup.Neo4jCommand console` with cwd = ASCII-safe home, env `NEO4J_HOME`, `NEO4J_CONF`, `JAVA_HOME`; same pattern with `Neo4jAdminCommand dbms set-initial-password` for the password. Copied from the wrapper's own `Invoke-Neo4jUtility.ps1` (`-cp "<home>/lib/*" -Dbasedir="<home>" <StartingClass>`). The bootloader spawns the server JVM; both are registered (PID + start time).
Launch: `CREATE_NEW_CONSOLE` with a hidden window (no `CREATE_NEW_PROCESS_GROUP`, which disables Ctrl-C), plus `CREATE_BREAKAWAY_FROM_JOB` (falls back with a warning if the caller's job forbids it). Stop: a short-lived helper detaches from its console, attaches to Neo4j's, ignores the event itself and sends Ctrl-C; Neo4j logs "shutdown initiated by request" and exits in about 10 s. Force-termination by registry PID+start time happens only after `stop_timeout_seconds`/`off_timeout_seconds`. Linux: `bin/neo4j console` in a new session, SIGTERM to the group (unverified, no Linux host).
Re-verify on every Neo4j upgrade: run `uv run pytest tests/lifecycle -q`, then bump `verified_launch_release`.

## 11. 2026-11-27 WP-01: Unicode paths for Java via 8.3 short names, ASCII fallback otherwise
A relative classpath/basedir alone is not enough: the bootloader canonicalizes home, config and `server.directories.*` paths and fails on any non-ASCII character in them. Every path given to the JVM (home, conf, data, logs, run) is used in its 8.3 short form, which is ASCII when short names are enabled (verified on a root containing a space, `ü` and `漢`). If a short name is unavailable or still non-ASCII, `resolve_paths` places the Neo4j home and data under `paths.ascii_fallback_root` (default `%SystemDrive%\HumanAILocal-ascii\<hash of root>`) with a current-user-only inheritable DACL, and `doctor` reports it. Python-side paths use the real Unicode paths.

## 12. 2026-11-27 WP-01: login startup = HKCU Run + StartupApproved flag (user-level)
`schtasks /Create /SC ONLOGON` returns "Access is denied" without elevation on this machine, and SPEC 3.1 requires a user-level path. The entry is an `HKCU\...\Run` value running `pythonw -m humanai --root <root> start --login`. Disable/enable uses the `Explorer\StartupApproved\Run` flag (the Task Manager Startup switch), so `off` disables without deleting and `on` restores the remembered state. Opt-in only: `humanai autostart enable`. Linux: XDG autostart `.desktop` with `Hidden=true` when disabled (unverified).

## 13. 2026-11-27 WP-01: Neo4j local-only configuration
The managed block in `<root>/config/neo4j/neo4j.conf` sets loopback listen/advertise addresses and a non-default Bolt port (7697) and disables HTTP, HTTPS and routing. It also disables `dbms.usage_report`, `dbms.fleet_manager`, `server.fleet_discovery` (otherwise LAN broadcasts) and Bolt telemetry, turns query logging off (memory content would reach logs), enables auth, and sets heap and pagecache to 512m. Verified: settings shown by `SHOW SETTINGS`, no "Usage Data"/"Fleet" lines in the console log, and `doctor --live` sees only `127.0.0.1:7697` listening with no non-loopback connections.

## 14. 2026-11-27 WP-01: lifecycle CLI location and exit codes
`humanai` console script → `humanai.lifecycle.cli:main` (install/start/stop/off/on/status/doctor/autostart) until WP-07 builds `humanai.cli`, which takes over the entry point and imports these functions. Exit codes: 0 ok, 1 failure, 3 refused by persistent state (MCP code `disabled`), 4 lifecycle lock busy. `on` restores exactly the mode recorded before `off`; a pre-off `stopped` stays stopped.

## 15. 2026-11-27 WP-02: contract conventions
Pydantic v2 models in `src/humanai/contracts` (`core.py`: MemoryRecord, Goal, ClientProfile, ErrorEnvelope; `cognition.py`: Stimulus, CognitiveProposal, CognitivePlan/PlanStep, ActResult, CriticReport, Reflection, TaskState/RunState/PublicationState, PendingRequest, ProviderEvent; `mcp.py`: one In/Out pair per SPEC 9 tool in `MCP_TOOLS`, plus `cognition_cancel` for "cancellation"). Rules: every top-level contract carries `contract_version: Literal[n]` (a mismatched version is rejected); `extra="forbid"`; datetimes must be timezone-aware and are normalized to UTC; namespace is never an MCP tool argument (bound to the client profile), `scope` only narrows; `None` limits mean "settings default" so no SPEC default is duplicated in contracts. Invariants enforced in the model, not by convention: `ActResult` `succeeded` requires a receipt, `defer` can only be `deferred`/`failed`, non-success statuses need a `detail`; `CriticReport` cannot pass with a failed criterion; `CognitivePlan` rejects duplicate/unknown step IDs and cycles (stdlib `graphlib`); `version_conflict` requires `details.current_version`, `degraded` requires `details.missing_capability`. `docs/contracts.md` is generated (`uv run python -m humanai.contracts.gen`, `--check` for drift) and a test compares it to the code. No `doctor --live` check added: contracts have no runtime component; drift is caught by the test and `--check`.
