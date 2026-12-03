# Integrations

## MCP companion surface (WP-08)

Verified 2026-11-30 on Windows 11 (native), against the installed clients' own CLIs (`--help` and real runs):

| Client | Executable resolved | Version | MCP config mechanism used | Verified |
| --- | --- | --- | --- | --- |
| Claude Code | `%USERPROFILE%\.local\bin\claude.exe` | 2.1.332 | `claude mcp add-json -s user`, `claude mcp get`, `claude mcp remove -s user` | register/unregister in an isolated `CLAUDE_CONFIG_DIR`; Claude Code's own health check connects to the bridge; live `claude -p` called `experience_record` |
| Codex CLI | `%APPDATA%\npm\codex.cmd` (npm shim) | 0.167.0 | `codex mcp add`, `codex mcp get --json`, `codex mcp remove` | register/unregister in an isolated `CODEX_HOME`; live `codex exec` called `context_get` and recalled what Claude Code recorded |

Sources (rechecked against the installed versions above): [Claude Code MCP](https://code.claude.com/docs/en/mcp), [Codex MCP client](https://learn.chatgpt.com/docs/extend/mcp).

### Register

```powershell
uv run humanai register claude_code     # or: codex
uv run humanai diagnose claude_code     # executable, version, entry, profile, daemon, bridge handshake
uv run humanai unregister claude_code   # removes only this application's entry, revokes its profile
```

`register` creates a client profile (`client_kind`, namespace `default` shared by both clients so memory carries across providers, scopes `user,project,session`, role `companion`) whose bearer token lives only in `<root>\config\tokens\<profile_id>.token` (user-only). The client entry is an argument array, so paths with spaces or non-ASCII survive:

```
<absolute venv python.exe> -m humanai --root <data root> mcp --profile <profile_id>
```

The token is never on the command line or in the client's config. Claude Code is registered at user scope (all projects). The client merges the entry itself; unrelated servers, instructions and hooks are untouched. An existing entry with the same name that is not this bridge is reported and left alone (`register`/`unregister` exit 1). Re-running `register` is idempotent; a stale entry of ours (other root, profile or Python) is replaced. Path overrides: `--exe <path>` or `[mcp] claude_code_exe` / `codex_exe` in `settings.toml`. When the client is a `.cmd` shim, arguments containing cmd.exe metacharacters (`% ^ & | < > ! "`) are refused; pass the native executable with `--exe`.

### What the bridge does

- `humanai mcp` speaks newline-delimited JSON-RPC 2.0 on stdio (`initialize`, `ping`, `tools/list`, `tools/call`; protocol versions in `[mcp] protocol_versions`, the client's is echoed when listed). Stdout carries protocol lines only; logs go to stderr.
- Tools: `context_get`, `memory_search`, `memory_get`, `experience_record`, `memory_correct`, `goal_upsert`, `goal_status`, `outcome_record`, `cognition_request`, `cognition_status`, `cognition_cancel`. Goal, outcome and cognition tools answer `unavailable` until their packets (WP-10, WP-11) exist; never a fake success.
- Each call goes to the daemon over loopback HTTP with the profile's token; namespace and scopes come from the profile, and a `scope` argument can only narrow them. Errors are the SPEC 9 envelope in both `structuredContent` and the text content, with `isError: true`.
- While the state is `off` or `stopped`, every tool call answers `disabled` naming the command (`humanai on --start` / `humanai start`) and nothing starts. The bridge never polls.
- Otherwise, if no daemon is running, the first call starts the stack on demand (same single-owner path as `start`; ten simultaneous callers produce one start). A caller waits at most `[lifecycle] on_demand_wait_seconds` (45), then gets `unavailable`, `retryable: true`, `details.starting: true` while the start continues. CLI commands that need the daemon (`tool`, `chat`, `pause`, `resume`, `reindex`) start it the same way; `status` and `doctor` never do.
- The daemon and Neo4j are launched detached and registered in the ownership registry, breaking away from the client's job object, so they survive the client exiting or its job being closed. If the client's job forbids breakaway (checked by creating a suspended probe process with `CREATE_BREAKAWAY_FROM_JOB`), the call answers `unavailable` with the `humanai start` command instead of starting something that would die with the client.
- Disconnecting or unregistering a client never stops the shared daemon or deletes memory.

### Client notes

- **Codex `exec` (headless) asks for approval of every MCP tool call** and fails it under `approval_policy = never`. To let a headless Codex use these tools, pre-approve this server only: `[mcp_servers.humanai] default_tools_approval_mode = "approve"` in `~/.codex/config.toml` (or `-c mcp_servers.humanai.default_tools_approval_mode='approve'`). Registration does not set it; that is the user's choice. Interactive Codex prompts as usual.
- **Claude Code**: `claude mcp add-json -` (JSON on stdin) is refused when run inside a Claude Code session; registration passes the JSON as an argument. Headless `claude -p` needs `--allowedTools mcp__humanai__<tool>` (or an interactive approval).
- MCP availability does not make a client call the tools. Paste the opt-in snippet (`src/humanai/mcp/snippet.md`) into `CLAUDE.md` / `AGENTS.md` to encourage `context_get` at task start and outcome capture at task end. Companion behavior is the host agent's; no claim is made that every interactive session is captured.

## Provider adapter: Claude (WP-13)

Verified 2026-12-03 on Windows 11 (native) with the installed CLI:

| Item | Value |
| --- | --- |
| Executable | `%USERPROFILE%\.local\bin\claude.exe` (override: `[providers] claude_exe`) |
| CLI version | 2.1.335 (the SDK bundles 2.1.332; the adapter passes the native path, so the native CLI is what runs) |
| SDK | `claude-agent-sdk` 0.2.189 (Python, official), pinned by `uv.lock` |
| Auth | `claude auth status` -> `loggedIn: true`, `authMethod: api_key`, `apiProvider: firstParty` (only these fields are kept) |
| Diagnostics | `claude --version`, `claude auth status` (one bounded attempt each); never token files |

Sources: [Claude Agent SDK overview](https://code.claude.com/docs/en/agent-sdk/overview) (rechecked 2026-12-03 against the installed SDK's own types: `ClaudeAgentOptions`, `can_use_tool`, PreToolUse hooks, `resume`, `Transport`).

Capability matrix (`humanai.providers.claude.CAPABILITIES`):

| Capability | Claude | How |
| --- | --- | --- |
| Reasoning (restricted) | yes | `--tools ""`, 1 turn, own system prompt, no MCP, no settings, empty cwd |
| Execution | yes | cwd + granted roots, grantable tools only, worker MCP profile for memory |
| Streaming events | yes | SDK messages -> `run_started`, `text_delta`, `tool_started`, `tool_result`, `approval_required`/`input_required`, `usage`, `completed`/`failed`/`cancelled`/`interrupted` |
| Approvals / input | yes | PreToolUse gate + `can_use_tool`; request persisted, run stops, resumed after a human decision (`humanai status --pending`, `approve`, `reject`) |
| Cancellation / timeout | yes | watcher closes the client (kills the CLI tree); recorded `cancelled` / `interrupted` |
| Resume | yes | `resume=<session id>`; Claude Code reports a new session id for the resumed run (both persisted) |
| Usage | yes | input + cache-creation + output tokens and USD from the result; cache reads in run meta |
| Structured output | via controller | schema in the prompt + bounded repair turns (`parse_with_repair`) |

Enable for service-owned runs: `[providers] enabled = ["claude"]` in `<root>\config\settings.toml`, then restart the daemon. Background model calls additionally need `[egress] autonomous_model_calls = true`. Without Claude installed/logged in the adapter is reported unavailable with the command to run, and local memory works unchanged.

## Provider adapter: Codex (WP-14)

Verified 2026-12-03 on Windows 11 (native) with the pinned runtime:

| Item | Value |
| --- | --- |
| SDK | `openai-codex` 0.173.0 (Python, official, OpenAI), pinned by `uv.lock`; its low-level `CodexClient` drives `codex app-server --listen stdio://` |
| Runtime that runs | `openai-codex-cli-bin` 0.173.0: `<venv>\Lib\site-packages\codex_cli_bin\bin\codex.exe` (native Windows x64, installed with the SDK; override: `[providers] codex_exe`) |
| Operator's CLI | npm `codex` 0.167.0 (`%APPDATA%\npm\codex.cmd`, a `node` shim): reported by `diagnose`, not driven |
| Auth | `codex login status` from the runtime -> "Logged in using ChatGPT" (shared `~/.codex`; only the method is kept, never a key or token file) |
| Diagnostics | `<runtime> --version`, `<runtime> login status`, `codex --version` (one bounded attempt each) |

Sources: [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk), [Codex App Server](https://learn.chatgpt.com/docs/app-server) (rechecked 2026-12-03 against the installed SDK's types and the runtime's own `app-server generate-json-schema`: `thread/start`, `thread/resume`, `turn/start`, `config/read`, `mcpServerStatus/list`, server requests `item/commandExecution/requestApproval`, `item/fileChange/requestApproval`, `item/permissions/requestApproval`, `item/tool/requestUserInput`, `mcpServer/elicitation/request`).

Capability matrix (`humanai.providers.codex.CAPABILITIES`):

| Capability | Claude | Codex | Codex: how |
| --- | --- | --- | --- |
| Reasoning (restricted) | yes | yes | read-only sandbox, empty cwd, own base instructions, shell/exec/apps/plugins/multi-agent/web search off, operator MCP servers disabled; any server request refused and any tool item fails the run |
| Execution | yes | yes | cwd; `edit` grant -> `workspace-write` limited to the granted roots, else read-only; approval policy `untrusted`; worker MCP profile (memory tools only) |
| Streaming events | yes | yes | App Server notifications -> `run_started`, `text_delta`, `tool_started`, `tool_result`, `approval_required`/`input_required`, `usage`, `completed`/`failed`/`cancelled`/`interrupted`; item types, turn id, sandbox, model, rollout path kept in metadata |
| Approvals / input | yes | yes | server requests answered by the adapter: grant -> `accept`; otherwise request persisted, answered `cancel` (turn stops before the action), resumed after `humanai approve`/`reject`/expiry |
| Cancellation / timeout | yes | yes | watcher closes the client (kills the runtime; the job kills its children) |
| Resume | yes | yes | `thread/resume` with the thread id (same id kept); the resumed turn is told the stopped action never ran |
| Usage | tokens + USD | tokens only | `thread/tokenUsage/updated` totals minus the thread's prior total; cached input in run meta |
| Structured output | via controller | via controller | schema in the prompt + bounded repair turns |

Grants for a delegated Codex step (`grant.tools`, a subset of `[providers] codex_grantable_tools`): `read` (commands that Codex itself parses as reads/listings/searches inside the granted roots), `edit` (file changes inside the granted roots). Every other command, network or permission request needs a human.

Enable for service-owned runs: `[providers] enabled = ["codex"]` (or both; the first available one in the list is the controller's reasoner), then restart the daemon. Notes:

- Service-owned threads are written to the operator's Codex history (`~/.codex/sessions`), tagged `serviceName = humanai`; Codex also loads the operator's `~/.codex/AGENTS.md` (instructions, not permissions).
- The operator's own MCP servers are disabled per thread by name and verified before the turn starts; a server that stays active fails the run closed.
- Codex's Windows sandbox writes as a separate sandbox account and adds its ACEs to the workspace. A workspace whose ACL grants access only via OWNER RIGHTS (e.g. made by Python 3.13 `tempfile.mkdtemp`) ends up with files the operator cannot read; use normal directories.
- Without the runtime or a login, `diagnose` reports `unavailable` with the next step (`uv sync` / `codex login`), the daemon does not attach it, and local memory works unchanged (tested on a real daemon).
