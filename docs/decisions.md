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
