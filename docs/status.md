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
| Neo4j Community 2026.10.2 | missing binary | WP-01 exit, WP-03 onward | `powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1` (built by WP-01: downloads the zip above, verifies the SHA-256, unpacks under the app data dir). Interim manual equivalent: `$z="$env:TEMP\neo4j-community-2026.10.2-windows.zip"; Invoke-WebRequest https://dist.neo4j.org/neo4j-community-2026.10.2-windows.zip -OutFile $z -TimeoutSec 600; if((Get-FileHash $z -Algorithm SHA256).Hash -ne 'F12F4B32E3DB816FAAE8E833E2D53A7F23393B286E3170C8EE5CFAB6893D1D9C'){throw 'checksum'}; Expand-Archive $z "$env:LOCALAPPDATA\humanai\neo4j"` |
| Embedding model files (all-MiniLM-L6-v2 ONNX + tokenizer) | missing binary | WP-04 onward | `humanai models provision` (built by WP-04; downloads pinned revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41` with bounded timeout and hash check) |

## Risks (not gaps; must be settled by the named packet)

| ID | Risk | Owner | How to settle |
| --- | --- | --- | --- |
| R1 | Neo4j's official Windows 11 JDK list is Oracle JDK / Zulu 21 or 25; installed JDK is Temurin 21 (listed for Linux, not Windows). | WP-01 | Run the pinned Neo4j on Temurin 21 under `doctor`; if it fails, provision a pinned, checksummed user-level Zulu 21 under the app data dir (no admin). Record the outcome in `decisions.md`. |
| R2 | `openai-codex` 0.172.0 depends on `openai-codex-cli-bin==0.172.0` (bundled CLI), while the user's authenticated CLI is 0.167.0. | WP-14 | Decide whether the adapter drives the bundled binary or the user's CLI, and verify auth is shared; record in `decisions.md`. |
| R3 | `lancedb` 0.41 deprecates `create_index(metric=..., num_partitions=...)`. | WP-04 | Use the `config=IvfPq(...)` API. |

## Unverified

| Item | Why | Command that would verify |
| --- | --- | --- |
| Native Linux compatibility | No Linux workstation in this environment (VMs/WSL forbidden). | On a native Linux host: `uv sync --python 3.13 && uv run pytest -m "not live"` (after WP-01). |
