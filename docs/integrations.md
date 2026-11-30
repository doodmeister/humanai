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
