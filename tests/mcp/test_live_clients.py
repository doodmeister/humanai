"""WP-08 live (SPEC 12 M2 exit with each installed client): the installed Claude Code records a fact through
the bridge, then the installed Codex CLI retrieves it through the same daemon, each from its own working
directory (one with a space and non-ASCII). The clients' user configs are not modified: Claude gets
`--mcp-config ... --strict-mcp-config`, Codex gets `-c mcp_servers.humanai...` overrides. Real model calls."""
import json
import os
import subprocess

import pytest

from humanai.mcp.register import bridge_argv, client_exe
from humanai.settings import load
from mcp_helpers import cli, make_root

pytestmark = pytest.mark.live
FACT = "The Orion release codename is BLUE-HERON-7"
CLEAN_ENV = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDECODE", "CLAUDE_CODE_"))}  # not nested


def toml_lit(v: str) -> str:
    assert "'" not in v
    return f"'{v}'"


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    base = tmp_path_factory.getbasetemp()
    root = make_root(base, "live root ü 漢")
    cwd1, cwd2 = base / "claude cwd", base / "codex cwd ü 漢"
    cwd1.mkdir()
    cwd2.mkdir()
    rc, out = cli(root, "install", timeout=900)
    assert rc == 0, out
    try:
        rc, out = cli(root, "start")
        assert rc == 0, out
        ids = {}
        for kind in ("claude_code", "codex"):
            rc, out = cli(root, "profile", "create", "--kind", kind, "--roles", "companion", "--label", f"live-{kind}")
            assert rc == 0, out
            ids[kind] = json.loads(out)["profile_id"]
        yield root, load(root)[1], ids, cwd1, cwd2
    finally:
        rc, out = cli(root, "off", timeout=180)
        assert "owned processes remaining: 0" in out, out


def test_claude_records_codex_recalls(stack):
    root, layout, ids, cwd1, cwd2 = stack
    s = load(root)[0]
    claude, codex = client_exe(s, "claude_code"), client_exe(s, "codex")
    if not claude or not codex:
        pytest.skip("both clients needed: unverified-external (`uv run pytest tests/mcp -q -m live`)")

    argv = bridge_argv(layout, ids["claude_code"])
    cfg = cwd1 / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {"humanai": {"type": "stdio", "command": argv[0], "args": argv[1:]}}}),
                   encoding="utf-8")
    prompt = (f"Call the humanai experience_record tool exactly once with event.content '{FACT}', "
              "event.occurred_at '2026-11-30T12:00:00Z', event.source_actor 'user', idempotency_key 'live-claude-1'. "
              "Then reply with only the event_id it returned.")
    r = subprocess.run([claude, "-p", prompt, "--mcp-config", str(cfg), "--strict-mcp-config",
                        "--allowedTools", "mcp__humanai__experience_record", "--model", "haiku"],
                       capture_output=True, encoding="utf-8", errors="replace", cwd=cwd1, env=CLEAN_ENV, timeout=300,
                       stdin=subprocess.DEVNULL)
    print("claude:", r.returncode, r.stdout[-500:], r.stderr[-500:])
    assert r.returncode == 0, r.stdout + r.stderr
    rc, out = cli(root, "tool", "memory_search", json.dumps({"query": "Orion release codename"}))
    hits = json.JSONDecoder().raw_decode(out, out.index("{"))[0]["hits"]
    mine = [h["record"] for h in hits if "BLUE-HERON-7" in h["record"]["content"]]
    assert mine and mine[0]["provenance"]["source_type"] == "mcp:claude_code", hits  # written by Claude Code
    assert mine[0]["provenance"]["source_event_ids"][0] in r.stdout, (mine[0]["provenance"], r.stdout)

    argv = bridge_argv(layout, ids["codex"])
    over = [f"mcp_servers.humanai.command={toml_lit(argv[0])}",
            "mcp_servers.humanai.args=[" + ", ".join(toml_lit(a) for a in argv[1:]) + "]",
            "mcp_servers.humanai.default_tools_approval_mode='approve'"]  # headless exec: pre-approve ours only
    prompt = ("Call the humanai context_get tool with query 'Orion release codename'. "
              "Reply with only the release codename found in the returned items.")
    r = subprocess.run([codex, "exec", "--skip-git-repo-check", "--ephemeral", "-C", str(cwd2),
                        *[x for o in over for x in ("-c", o)], prompt],
                       capture_output=True, encoding="utf-8", errors="replace", cwd=cwd2, env=CLEAN_ENV, timeout=300,
                       stdin=subprocess.DEVNULL)
    print("codex:", r.returncode, r.stdout[-800:], r.stderr[-800:])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "BLUE-HERON-7" in r.stdout, r.stdout + r.stderr  # recalled through the same daemon by the other client
    assert "humanai" in r.stderr + r.stdout and "context_get" in r.stderr + r.stdout  # it really called the tool


def test_real_client_starts_stack_on_demand_and_daemon_outlives_it(stack):
    """SPEC 3.3 with a real client: the stack is down (state `on`), Claude Code's tool call starts it through
    the bridge, Claude Code exits (its process tree and job go away), the daemon and Neo4j keep running."""
    from humanai.lifecycle import registry
    root, layout, ids, cwd1, _ = stack
    s = load(root)[0]
    claude = client_exe(s, "claude_code")
    if not claude:
        pytest.skip("claude not installed: unverified-external")
    for cmd in ("off", "on"):  # nothing running, state back to `on` (the mode before `off`)
        rc, out = cli(root, cmd, timeout=180)
        assert rc == 0, out
    assert not registry.alive(layout)
    argv = bridge_argv(layout, ids["claude_code"])
    cfg = cwd1 / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {"humanai": {"type": "stdio", "command": argv[0], "args": argv[1:]}}}),
                   encoding="utf-8")
    r = subprocess.run([claude, "-p", "Call the humanai memory_search tool with query 'Orion release codename' and "
                        "reply with only the codename it found.", "--mcp-config", str(cfg), "--strict-mcp-config",
                        "--allowedTools", "mcp__humanai__memory_search", "--model", "haiku"],
                       capture_output=True, encoding="utf-8", errors="replace", cwd=cwd1, env=CLEAN_ENV, timeout=300,
                       stdin=subprocess.DEVNULL)
    print("claude:", r.returncode, r.stdout[-300:], r.stderr[-300:])
    assert r.returncode == 0 and "BLUE-HERON-7" in r.stdout, r.stdout + r.stderr
    import time
    time.sleep(3)  # Claude Code has exited; its bridge is gone
    alive = registry.alive(layout)
    assert any(e.role == "daemon" for e in alive) and any(e.role.startswith("neo4j") for e in alive), alive
    from humanai.lifecycle.state import read_state
    assert read_state(layout)["last_start"]["kind"] == "on_demand"
    rc, out = cli(root, "tool", "memory_search", json.dumps({"query": "Orion"}))
    assert rc == 0 and "on-demand start" not in out, out  # the same daemon answers, nothing restarted
