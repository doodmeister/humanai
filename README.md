# HumanAI: a local cognitive assistant with persistent memory

> 📖 **[Read the User Manual](docs/MANUAL.md)**: installation, concepts, every command and tool, configuration,
> troubleshooting.

A local service that gives Claude Code and Codex one shared, persistent memory and a small cognitive
controller: it remembers experiences with their sources, revises mistaken beliefs, keeps commitments and goals,
learns scoped procedures from verified outcomes, and does bounded background work when idle. It runs natively
on the workstation: no Docker, WSL, containers or virtual machines. Memory, identity and procedures belong to this
application, not to a provider session, so they survive switching between Claude and Codex.

Two modes (SPEC 1):
- **Companion**: you work in Claude Code or Codex; the client uses the memory through MCP tools.
- **Orchestrator**: the service runs an authorized goal itself (local tool steps, or a delegated Claude/Codex run),
  checks the actual result, and learns from it.

What it does not claim: it does not change model weights, it cannot force a host client to call its tools, and
"learning" means evidence-backed memory revision, procedures and evaluated policy parameters
(`docs/audit.md` maps every requirement to its evidence or a stated limitation).

## Requirements

| Program | Version verified | Where it comes from | License |
| --- | --- | --- | --- |
| Windows 11 x64, Windows PowerShell 5.1 | 10.0.26300 | - | - |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) (user-level install) | 0.7.2 | you install it | MIT / Apache-2.0 |
| CPython 3.13 | 3.13.5 | `uv` fetches it (pinned by `.python-version`) | PSF |
| Java 21 (e.g. Eclipse Temurin), `JAVA_HOME` set | Temurin 21.0.12 | you install it | GPLv2 + Classpath Exception |
| Neo4j Community | 2026.10.2 | `bootstrap` downloads it from dist.neo4j.org, SHA-256 checked, into the data root | GPLv3 |
| Embedding model `sentence-transformers/all-MiniLM-L6-v2` | rev `1110a243` | `bootstrap` downloads it from Hugging Face, SHA-256 checked | Apache-2.0 |
| git | 2.41 | you install it | GPLv2 |
| Optional: Claude Code (`claude`) and/or Codex CLI (`codex`), logged in | 2.1.332 / 0.167.0 | you install them | their own terms |

No GPU, no administrator rights, no second computer, and neither provider is required for local memory. The first
install needs network access (about 250 MB for Neo4j, 90 MB for the model, plus Python wheels); after that
the service makes no outbound connection unless you enable a provider. Python dependencies are locked in
`uv.lock`; native pins and checksums are in `src/humanai/settings/defaults.toml` (`[neo4j]`, `[embedding]`).

## Install (Windows, PowerShell)

```powershell
git clone <this repository> humanai
cd humanai
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\bootstrap.ps1
```

`bootstrap` runs, and you can run them by hand instead:

```powershell
uv sync --frozen                                  # .venv with CPython 3.13 and the locked dependencies
uv run humanai install                            # Neo4j download + checksum, hardened loopback-only config, password
uv run python -m humanai.embedding provision      # pinned embedding model (checksummed)
uv run humanai doctor                             # static checks; exit 0 = ready
```

Data lives outside the source tree, in `%LOCALAPPDATA%\HumanAILocal` (Linux: `$XDG_DATA_HOME/humanai`): `config\`
(settings, client profiles, tokens readable only by you), `data\` (Neo4j store, vector index, task ledger),
`models\`, `neo4j\`, `logs\`, `run\`. To use another location set `$env:HUMANAI_HOME` or pass `--root <dir>` (or
`-Root` to the scripts) on every command. Paths with spaces and non-ASCII characters work.

## Start and check

```powershell
uv run humanai start            # app-owned Neo4j, then the daemon, in the background
uv run humanai doctor --live    # real end-to-end checks; last line: "N pass, 0 fail, N warn"
uv run humanai status           # state, processes (CPU/RAM each), budgets, degraded capabilities
```

Warnings in `doctor --live` are optional capabilities you have not configured (for example no provider enabled);
any `fail` names the broken component.

## Use it

From the command line (the CLI is a client of the daemon; a call starts the stack on demand unless it is
stopped or off). In Windows PowerShell 5.1, write the double quotes inside the JSON as `\"`. In PowerShell 7.3+,
use plain `"`.

```powershell
uv run humanai tool experience_record '{\"event\": {\"content\": \"The build server for Orion is called Kestrel\", \"occurred_at\": \"2026-12-04T09:00:00Z\", \"source_actor\": \"user\", \"scope\": \"project\"}, \"idempotency_key\": \"readme-1\"}'
uv run humanai tool memory_search '{\"query\": \"what is the Orion build machine called?\"}'
uv run humanai tool context_get '{\"query\": \"set up a deploy for Orion\"}'
```

Each memory keeps its source, time, scope and epistemic status (user-asserted, observed, tool-verified, inferred,
hypothetical). `memory_correct` supersedes a value and keeps its history. A delete leaves only a content-free
tombstone. The tool contracts are in `docs/contracts.md`.

### Extract memories from a note (reviewed)

Submit a UTF-8 text file you select. The daemon stores it and returns a receipt at once. A background job then
asks the enabled reasoner for candidates. Nothing becomes memory until you accept a candidate. Extraction needs
a provider in `[providers] enabled` and egress allowed. Otherwise `status` stays `pending` and says why, and
nothing is sent.

```powershell
uv run humanai extract submit .\note.txt --source user-note --scope project   # user-note = your own words; default excerpt
uv run humanai extract status <event-id>     # pending (+ reason) | running | preview_ready | failed | source_unavailable
uv run humanai extract accept <event-id> <candidate-id>   # one memory, linked to the note, with the quote as evidence
uv run humanai extract accept <event-id> <candidate-id> --as change   # or --as correction: replace the belief it conflicts with
uv run humanai extract reject <event-id> <candidate-id>   # nothing is written
```

Each candidate shows its statement, the exact quoted span, who said it and any stated uncertainty. Commitments and
anything flagged (uncertain, or a first-person excerpt) are review-only:
you can reject them but not accept them here. Resubmitting the same file, or
reusing the same `--idempotency-key`, returns the original receipt; reusing a key for different text is refused.
When the note's text expires or is deleted, its candidates' copied text is removed and they can no longer be accepted.

A direct fact or preference can carry a key (for example `user / lives_in / Austin`), checked on your machine against
its statement; a key that disagrees is dropped and the candidate stays approvable without it. `status` then shows what
the key meets in your memory: `same` (accepting writes nothing new) or `conflicts` (the competing values). A plain
accept marks both sides disputed and asks which is current; `--as change` or `--as correction` replaces the old belief
and keeps its history. The model never decides that. So that keys reuse the names you already have, the request to
the model lists up to `[extraction] key_vocabulary_max` existing key names (for example `user / lives_in`), never
their values or any memory text; the egress log names those memories.

### Two names for one subject (entity matching)

Subjects compare case- and spacing-insensitively (`Person:Sam` is `person:sam`); nothing else is matched for you. When
two names mean one person or thing, merge them yourself. Every merge shows a dry run first and can be undone:

```powershell
uv run humanai entity suggest                                  # pairs that may be one subject ("sam" / "sam lee"); never merged for you
uv run humanai entity merge "person:sam" "person:sam lee"      # dry run: memories under each name, values that would compete
uv run humanai entity merge "person:sam" "person:sam lee" --apply   # competing values become disputed, with a question
uv run humanai entity list                                     # merges, active and revoked
uv run humanai entity unmerge <alias-id> --apply               # restore what the merge changed
```

A merge never rewrites a memory and never picks a winner: you settle a dispute with a correction. Unmerging returns
each record the merge changed to its earlier state, unless something else changed it since (then it is listed for you
to review). Merges stay inside one namespace and scope, are made only with the operator profile (no MCP tool can
merge), and send nothing to a model. Extraction review shows `possibly_same` names for a candidate's subject.

### Connect Claude Code and Codex (companion mode)

```powershell
uv run humanai register claude_code     # and/or: codex
uv run humanai diagnose claude_code     # executable, version, MCP entry, profile, bridge handshake
uv run humanai unregister claude_code   # removes only this application's entry
```

Registration adds one MCP server entry through the client's own `mcp add` command and leaves your other servers
and settings alone. Both clients share the namespace `default`, so what one records the other can recall.
All your projects share that memory too: a note saved in one project can be recalled in the others.
MCP availability does not make a client call the tools: paste `src/humanai/mcp/snippet.md` into your
`CLAUDE.md` / `AGENTS.md`. Client-specific notes (headless approval settings) are in `docs/integrations.md`.

### Let the service run tasks and think (orchestrator mode, optional)

The service makes model calls only after you enable a provider. Those calls send content to Anthropic or OpenAI;
every send is audited, and `[egress] no_egress = true` blocks all of them. Add to
`%LOCALAPPDATA%\HumanAILocal\config\settings.toml`:

```toml
[providers]
enabled = ["claude"]            # or ["codex"], or both; uses the CLI's own login

[egress]
autonomous_model_calls = true   # also allow background reflection (budgeted: 8,000 tokens per cycle, 32,000 per day)
```

Then `uv run humanai stop; uv run humanai start`. Goals with local tool steps (`goal_upsert`) run without any
provider, but only inside directories and executables you grant (both empty by default = no local execution):

```toml
[tools]
allowed_roots = ['C:\Users\me\projects']                   # runs may be granted these directories
allowlist = ['C:\dev\humanai\.venv\Scripts\python.exe']    # and these executables
```

When a provider run asks for approval and nobody is attached, it waits:
`uv run humanai status --pending`, `uv run humanai approve <id>`, `uv run humanai reject <id> --reason "..."`.
Requests expire as rejections after 15 minutes.

### Inspection UI, demo data, export and import

```powershell
uv run humanai ui                          # loopback, server-rendered: conversation, memory search with
                                           # provenance, correct/delete, goals and jobs, history, budgets, pause/resume
uv run humanai demo --dry-run              # what the synthetic demo would write (namespace "demo"), nothing written
uv run humanai demo                        # explicit only; a new install starts empty
uv run humanai export my.json              # versioned JSON: ids, provenance, timestamps, scope, revisions, tombstones
uv run humanai import my.json --dry-run    # validation report; writes nothing
uv run humanai import my.json              # idempotent; deleted records stay deleted
```

## Stop, pause, kill switch, login startup

| Command | Effect |
| --- | --- |
| `humanai pause` / `resume` | stop / resume scheduled cognition; memory keeps serving |
| `humanai stop` | graceful stop of everything the app started; stays stopped (no on-demand or login start) until `start` |
| `humanai off` | kill switch: stops every owned process (forced after 30 s), disables the login entry, verifies 0 owned processes and ports; persistent |
| `humanai on [--start]` | clear `off` |
| `humanai autostart enable` | opt-in login startup (HKCU Run key, no elevation); `disable` / `status` / `remove` |

The app stops only processes in its ownership registry, never by image name. Optional idle shutdown:
`[lifecycle] idle_shutdown_minutes`.

## Backup, restore, recovery

```powershell
uv run humanai backup                    # offline: quiesces, stops only the app-owned Neo4j, neo4j-admin dump + ledger + manifest, restores the previous state
uv run humanai backup list
uv run humanai --root D:\restore-test restore <backup dir>   # into a separate installed root; vectors are rebuilt; deletions re-applied
uv run humanai reindex                   # rebuild the vector index into a new directory; switches only after validation
uv run humanai retention dry-run         # what selective forgetting would archive/expire, with a reason each
```

After a crash, `start` reconciles: interrupted tasks are marked, pending outcome publications are completed, and
the outbox re-projects. `doctor` shows ports, paths, process ownership and what to do. More detail on
lifecycle, Unicode paths and the Neo4j launch: `docs/decisions.md` #10-#14; backup and retention: #30.

## Upgrade and uninstall

Memory lives in the data root, never in the source tree or `.venv`, so these keep it:

```powershell
uv run humanai stop
git pull                                  # or replace the source tree
Remove-Item -Recurse -Force .venv         # optional: a clean reinstall of the Python application
uv sync --frozen
uv run humanai start                      # migrations apply on start; memory is still there
```

Uninstall: `uv run humanai unregister claude_code` (and `codex`), `uv run humanai autostart remove`,
`uv run humanai off`, then delete the source tree. Delete `%LOCALAPPDATA%\HumanAILocal` only if you also want
the memory, the Neo4j copy and the model gone.

## Regression gate and performance

```powershell
uv run humanai eval --fail-on-gate                 # full gate: fresh isolated install + every scenario suite (~40 min)
uv run humanai eval --fail-on-gate --scope core    # core categories only (~7 min)
uv run humanai eval --fail-on-gate --live          # also the live-provider checks (paid; needs an enabled, logged-in provider)
uv run python scripts/perf.py --memories 10000 --out perf.json   # performance report harness
uv run pytest -m "not integration and not live"   # fast unit suite (pytest is in the default dev group)
```

The gate writes a versioned JSON scorecard (statuses `passed`, `degraded`, `failed`, `not_run`) and exits nonzero
on a required failure. Results from this machine are in `docs/eval/scorecard.json` and `docs/perf.md`.

Retrieval is measured twice: on the 117-memory labeled corpus (`retrieval`), and again with that corpus inside
10,000 memories of synthetic hard negatives (`retrieval_scale`, about 90 s more). The second has the same
thresholds. For now, a quality miss there is reported as `degraded` and does not fail the gate. A scope leak always
fails it (decisions.md #52). A search whose date window was too wide to prefilter returns
`time_filter_after_cap` in `degraded` (from `memory_search` and `context_get`), because in-range results may be
missing.

## Linux (secondary)

The install, lifecycle, daemon and MCP bridge were verified on Ubuntu 24.04 in December 2026 (`docs/status.md`, WP-26).
Provider runs (Claude, Codex) and the UI in a browser were not. The commands are the same with
`sh scripts/bootstrap.sh` in place of the PowerShell script.

## Documentation

| File | Contents |
| --- | --- |
| [`docs/MANUAL.md`](docs/MANUAL.md) | **user manual**: install, concepts, commands, tools, configuration, troubleshooting |
| `SPEC.md` | requirements |
| `docs/architecture.md` | processes, single doors, components |
| `docs/decisions.md` | choices and their reasons |
| `docs/contracts.md` | generated JSON schemas of every tool and record |
| `docs/integrations.md` | Claude Code / Codex MCP and adapter details |
| `docs/status.md` | environment probe, unverified items with the command that would verify each |
| `docs/perf.md` | performance report |
| `docs/audit.md` | every requirement and scenario with its evidence or limitation |
| `docs/demo.md` | demo transcript with evidence ids |
| `docs/PLAN.md`, `docs/HANDOFF.md`, `AGENTS.md` | how this was built, packet by packet |
