"""WP-08 registration with the real installed `claude` and `codex` CLIs, each pointed at an isolated config
home (CLAUDE_CONFIG_DIR / CODEX_HOME), so the user's own client configuration is never touched."""
import json
import sys
import tomllib
from pathlib import Path

import pytest

from humanai.auth import ProfileStore
from humanai.mcp import register as reg
from humanai.settings import load

pytestmark = pytest.mark.integration

FOREIGN = ["node", "foreign-server.js"]


def config_text(client, home) -> str:
    return (home / (".claude.json" if client == "claude_code" else "config.toml")).read_text(encoding="utf-8")


def servers(client, home) -> dict:
    t = config_text(client, home)
    return json.loads(t).get("mcpServers", {}) if client == "claude_code" else tomllib.loads(t).get("mcp_servers", {})


def others(client, home) -> dict:
    """Everything in the client config except our entry (Codex: whole file; Claude: its MCP servers,
    since Claude Code keeps its own bookkeeping keys in the same file)."""
    if client == "claude_code":
        return {k: v for k, v in servers(client, home).items() if k != "humanai"}
    d = tomllib.loads(config_text(client, home))
    d.get("mcp_servers", {}).pop("humanai", None)
    return d


def add_raw(s, client, exe, name, argv):
    r = reg._add(s.model_copy(update={"mcp": s.mcp.model_copy(update={"server_name": name})}), client, exe, argv)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("client", ["claude_code", "codex"])
def test_register_merge_idempotent_foreign_and_unregister(client, tmp_path, monkeypatch):
    home = tmp_path / f"{client} home ü"
    home.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR" if client == "claude_code" else "CODEX_HOME", str(home))
    s, layout = load(tmp_path / "reg root ü 漢")
    exe = reg.client_exe(s, client)
    if not exe:
        pytest.skip(f"{client} not installed: unverified-external (`humanai register {client}`)")
    if client == "claude_code":  # the isolated home trusts nothing; Claude Code skips health checks in untrusted
        # folders, so trust the working folder here, as the user's own config does (decisions.md #53)
        (home / ".claude.json").write_text(json.dumps({"projects": {Path.cwd().as_posix(): {
            "hasTrustDialogAccepted": True}}}), encoding="utf-8")
    if client == "codex":  # unrelated settings and a comment the client must keep
        (home / "config.toml").write_text('# user comment\n[history]\npersistence = "none"\n\n', encoding="utf-8")
    add_raw(s, client, exe, "other-tool", ["node", "other tool.js", "--flag"])
    before = others(client, home)
    out: list[str] = []

    assert reg.register(s, layout, client, say=out.append) == 0, out
    store = ProfileStore(s, layout)
    (p, label), = [(p, lab) for p, lab in store.list() if lab == f"mcp:{client}"]
    entry = servers(client, home)["humanai"]
    assert entry["command"] == sys.executable
    assert entry["args"] == ["-m", "humanai", "--root", str(layout.root), "mcp", "--profile", str(p.profile_id)]
    assert store.read_token(str(p.profile_id)) not in config_text(client, home)  # token never in client config
    assert others(client, home) == before, "unrelated client configuration changed"
    if client == "claude_code":  # the real client's own health check connects to our bridge (no stack needed)
        assert "Connected" in reg.get_entry(s, client, exe)["status"], reg.get_entry(s, client, exe)

    out.clear()
    assert reg.register(s, layout, client, say=out.append) == 0 and "already registered" in out[0], out
    assert [lab for _, lab in store.list()].count(f"mcp:{client}") == 1

    out.clear()
    assert reg.diagnose(s, layout, client, say=out.append) == 0, out
    assert any("ours, matches this install" in x for x in out) and any("bridge handshake: ok" in x for x in out), out

    out.clear()
    assert reg.unregister(s, layout, client, say=out.append) == 0, out
    assert "humanai" not in servers(client, home) and others(client, home) == before
    assert store.get(str(p.profile_id)).revoked_at is not None

    # a foreign server that happens to use our name is never replaced or removed
    add_raw(s, client, exe, "humanai", FOREIGN)
    out.clear()
    assert reg.register(s, layout, client, say=out.append) == 1 and "not this application's" in out[0], out
    assert reg.unregister(s, layout, client, say=out.append) == 1
    foreign = servers(client, home)["humanai"]
    assert [foreign["command"], *foreign["args"]] == FOREIGN
    assert others(client, home) == before


def test_missing_client_is_reported_not_faked(tmp_path):
    s, layout = load(tmp_path / "root")
    s = s.model_copy(update={"mcp": s.mcp.model_copy(update={"codex_exe": str(tmp_path / "nope.exe")})})
    out: list[str] = []
    assert reg.register(s, layout, "codex", say=out.append) == reg.EXIT_MISSING and "not found" in out[0]
    assert reg.diagnose(s, layout, "codex", say=out.append) == reg.EXIT_MISSING
