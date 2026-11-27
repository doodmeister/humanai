# Handoff log

Append-only. Newest entry last. Format is in `AGENTS.md`.

## 2026-11-27 claude-opus-5-5 WP-00 verified
Did: `git init` (branch main); `.gitignore`; `scripts/check_plan.py` (stdlib: statuses, agent on active packets, deps exist, cycles, overlapping Owns, serial exclusivity, verified needs HANDOFF; `--status` gap-table check; `--selftest`); `docs/architecture.md`, `docs/decisions.md` (#1-#8), `docs/status.md` (probe in SPEC 2.1 order). Exit prose in PLAN.md replaced with exact commands.
Evidence: `python scripts/check_plan.py` -> `check_plan: OK` exit 0; `python scripts/check_plan.py --status docs/status.md` -> `check_plan: OK` exit 0 (corrupted copy -> `class 'bogus' not in [...]`, exit 1); `python scripts/check_plan.py --selftest` -> `check_plan selftest: OK` exit 0. Wheel probe: uv wheel-only install of 18 packages on CPython 3.13.5 win_amd64 + import/native probe -> `python 3.13.5 failures=0` (LanceDB IVF_PQ+prefilter on space/Unicode path OK). doctor --live: not yet built (WP-01).
Decided: CPython 3.13 stays (no fallback); Codex SDK = `openai-codex`; Neo4j Community 2026.10.2 + published SHA-256; MiniLM baseline revision pinned; ONNX Runtime, no torch. See decisions.md #1-#8.
Open: gaps = Neo4j not installed, embedding model not provisioned (both missing binary, closing commands in status.md). Risks R1 (Temurin 21 not on Neo4j's Windows vendor list), R2 (openai-codex bundled CLI 0.172.0 vs user CLI 0.167.0), R3 (lancedb create_index API deprecation). Linux unverified. `py` launcher defaults to 3.14: always pass `--python 3.13`.
Needs: none
Next: WP-01 - claim, replace its Exit prose with exact commands, build package skeleton + lockfile with `uv --python 3.13`, then Neo4j/Java provisioning (settle R1 first).
