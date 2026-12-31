# Outcome test: HumanAI against a plain notes file

Does an assistant finish more work correctly with HumanAI than with a plain notes file? The reasons and the rules are in `docs/decisions.md` #83.

Claude Code works through the past sessions of an invented project, in which a scripted user mentions decisions along the way. It then does new tasks that need them, each in a fresh session that starts from the same copy of its memory. Hidden checks (`checks.py`) score the files and the reply. Nothing but memory differs between the conditions:

| Condition | Memory |
| --- | --- |
| `none` | none |
| `notes` | one text file for all projects, with instructions modelled on HumanAI's own |
| `builtin` | Claude Code's automatic memory, one folder per project |
| `humanai` | HumanAI with its shipped settings and `src/humanai/mcp/snippet.md` |
| `given` | none, but the needed fact is in the prompt; pilot only, to find tasks that cannot be done |

## Commands

```powershell
uv run python scripts/outcome/run.py list          # free: projects, tasks, number of sessions
uv run pytest tests/outcome -q                     # free: checks and runner, with a stand-in model on this computer
uv run python scripts/outcome/run.py report --out D:\outcome-pilot      # free: results so far
```

The pilot is **paid** (or uses up plan limits). It needs the operator's approval, an ordinary terminal (not one inside Claude Code) and a HumanAI folder of its own:

```powershell
uv run humanai --root D:\outcome-root install
uv run python -m humanai.embedding --root D:\outcome-root provision
uv run python scripts/outcome/run.py pilot --out D:\outcome-pilot --humanai-root D:\outcome-root --cap-usd 40 --paid
```

Give the new folder its own `[neo4j] bolt_port` in `config/settings.toml` before `install` when another HumanAI runs on the same computer. A stopped run goes on where it was when the same command is given again.

## Safeguards

- The assistant has file tools only: no shell, no web. It can write only in its project folder and its memory.
- The user's own settings, CLAUDE.md, plugins, hooks and MCP servers are not loaded; only their sign-in is used.
- The runner refuses a HumanAI folder that has been used before.
- One message costs at most $1, and the run stops before the total could pass `--cap-usd`. The amounts are Claude Code's own estimates, not a bill.
- A failed service or sign-in stops the run and is never scored as a wrong answer.

## Adding a project

`projects/<name>/`: `main/` and `other/` (starting files of two projects of the same user), `steps/` (what the user kept of a session's work), `project.toml` (sessions, tasks) and `checks.py`. Every task needs known good and wrong answers in `tests/outcome/solutions.py`. Everything is invented: this repository is public, so never use real notes.
