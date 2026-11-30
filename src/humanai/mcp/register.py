"""Native MCP registration for Claude Code and Codex (SPEC 9): `register`, `unregister`, `diagnose`.

Uses each installed client's own MCP commands (`claude mcp add-json/get/remove -s user`,
`codex mcp add/get --json/remove`), so unrelated servers, instructions and hooks are merged by the
client, never rewritten by us. The entry is an argument array: absolute Python, `-m humanai`, `--root`,
`mcp --profile <id>`; the token stays in its user-only file. Unregister removes only an entry whose
command line is this application's bridge, and revokes the profile registration created.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from humanai.contracts import MCP_TOOLS, ClientKind, Scope
from humanai.settings import Layout, Settings

WIN = sys.platform == "win32"
EXE = {"claude_code": "claude", "codex": "codex"}
CMD_UNSAFE = set('%^&|<>!"\r\n')  # cmd.exe metacharacters: refused when the client is a .cmd/.bat shim
EXIT_OK, EXIT_FAIL, EXIT_MISSING = 0, 1, 2


class ClientError(Exception):
    pass


def bridge_argv(layout: Layout, profile_id: str) -> list[str]:
    return [sys.executable, "-m", "humanai", "--root", str(layout.root), "mcp", "--profile", str(profile_id)]


def client_exe(s: Settings, client: str, override: str | None = None) -> str | None:
    cfg = override or getattr(s.mcp, f"{client}_exe")
    if cfg:
        return cfg if Path(cfg).is_file() else None
    for ext in ((".exe", ".cmd") if WIN else ("",)):
        if found := shutil.which(EXE[client] + ext):
            return found
    return None


def _run(s: Settings, exe: str, args: list[str]) -> subprocess.CompletedProcess:
    if exe.lower().endswith((".cmd", ".bat")) and any(c in CMD_UNSAFE for a in args for c in a):
        raise ClientError(f"{exe} is a cmd.exe shim and an argument contains a cmd metacharacter; "
                          f"pass the native executable with --exe")
    return subprocess.run([exe, *args], capture_output=True, encoding="utf-8", errors="replace",
                          timeout=s.mcp.client_cli_timeout_seconds, stdin=subprocess.DEVNULL)


def get_entry(s: Settings, client: str, exe: str) -> dict | None:
    """{"command", "args"} of the client's entry named `server_name`, or None. `args` is a list for
    Codex and the client's space-joined display string for Claude Code."""
    name = s.mcp.server_name
    if client == "codex":
        r = _run(s, exe, ["mcp", "get", name, "--json"])
        if r.returncode != 0:
            return None
        t = json.loads(r.stdout).get("transport", {})
        return {"command": t.get("command"), "args": t.get("args") or []}
    r = _run(s, exe, ["mcp", "get", name])
    if r.returncode != 0:
        return None
    fields = {k.strip(): v.strip() for k, _, v in (ln.partition(":") for ln in r.stdout.splitlines()) if _}
    return {"command": fields.get("Command"), "args": fields.get("Args", ""), "status": fields.get("Status", "")}


def _same(entry: dict, argv: list[str]) -> bool:
    want = argv[1:] if isinstance(entry["args"], list) else " ".join(argv[1:])  # Claude shows args space-joined
    return entry["command"] == argv[0] and entry["args"] == want


def is_ours(entry: dict) -> bool:
    args = entry["args"] if isinstance(entry["args"], list) else entry["args"].split(" ")
    return (args[:2] == ["-m", "humanai"] and "mcp" in args and "--profile" in args
            and args.index("mcp") < args.index("--profile"))


def _profile(s: Settings, layout: Layout, client: str, create: bool):
    from humanai.auth import COMPANION_ROLES, ProfileStore
    store = ProfileStore(s, layout)
    label = f"mcp:{client}"
    for p, lab in store.list():
        if lab == label and p.revoked_at is None and store.token_file(p.profile_id).exists():
            return p
    if not create:
        return None
    layout.ensure()
    p, _ = store.create(ClientKind(client), s.auth.default_namespace, [Scope.user, Scope.project, Scope.session],
                        list(COMPANION_ROLES), label=label)
    return p


def _add(s: Settings, client: str, exe: str, argv: list[str]) -> subprocess.CompletedProcess:
    name = s.mcp.server_name
    if client == "codex":
        return _run(s, exe, ["mcp", "add", name, "--", *argv])
    spec = json.dumps({"type": "stdio", "command": argv[0], "args": argv[1:], "env": {}}, ensure_ascii=False)
    return _run(s, exe, ["mcp", "add-json", "-s", "user", name, spec])


def _remove(s: Settings, client: str, exe: str) -> subprocess.CompletedProcess:
    name = s.mcp.server_name
    return _run(s, exe, ["mcp", "remove", name] + (["-s", "user"] if client == "claude_code" else []))


def register(s: Settings, layout: Layout, client: str, exe: str | None = None, say=print) -> int:
    path = client_exe(s, client, exe)
    if not path:
        say(f"register {client}: `{EXE[client]}` not found; install it, or pass --exe / set [mcp] {client}_exe")
        return EXIT_MISSING
    try:
        cur = get_entry(s, client, path)
        if cur and not is_ours(cur):
            say(f"register {client}: an MCP server named {s.mcp.server_name!r} exists and is not this application's "
                f"bridge ({cur['command']}); left untouched. Remove it yourself or change [mcp] server_name.")
            return EXIT_FAIL
        p = _profile(s, layout, client, create=True)
        argv = bridge_argv(layout, str(p.profile_id))
        if cur and _same(cur, argv):
            say(f"register {client}: already registered as {s.mcp.server_name!r} (profile {p.profile_id})")
            return EXIT_OK
        if cur:  # ours but stale (other root/profile/python): replace only our entry
            _remove(s, client, path)
        r = _add(s, client, path, argv)
        now = get_entry(s, client, path)
    except (ClientError, OSError, subprocess.TimeoutExpired, ValueError) as e:
        say(f"register {client}: {e}")
        return EXIT_FAIL
    if r.returncode != 0 or not now or not _same(now, argv):
        say(f"register {client}: the client did not record the entry (exit {r.returncode}): "
            f"{(r.stdout + r.stderr).strip()}")
        return EXIT_FAIL
    say(f"register {client}: {s.mcp.server_name!r} -> {argv[0]} {' '.join(argv[1:])}")
    say(f"  profile {p.profile_id} ({p.namespace}, scopes {[x.value for x in p.allowed_scopes]}); "
        f"token stays in its user-only file, not in the client config")
    say(f"  optional: paste {Path(__file__).with_name('snippet.md')} into CLAUDE.md / AGENTS.md to encourage "
        f"retrieval at task start and outcome capture at task end (MCP alone does not guarantee tool use)")
    return EXIT_OK


def unregister(s: Settings, layout: Layout, client: str, exe: str | None = None, say=print) -> int:
    path = client_exe(s, client, exe)
    if not path:
        say(f"unregister {client}: `{EXE[client]}` not found; pass --exe")
        return EXIT_MISSING
    try:
        cur = get_entry(s, client, path)
        if cur and not is_ours(cur):
            say(f"unregister {client}: {s.mcp.server_name!r} is not this application's entry; left untouched")
            return EXIT_FAIL
        if cur:
            r = _remove(s, client, path)
            if get_entry(s, client, path):
                say(f"unregister {client}: removal failed (exit {r.returncode}): {(r.stdout + r.stderr).strip()}")
                return EXIT_FAIL
    except (ClientError, OSError, subprocess.TimeoutExpired, ValueError) as e:
        say(f"unregister {client}: {e}")
        return EXIT_FAIL
    from humanai.auth import ProfileStore
    store = ProfileStore(s, layout)
    revoked = [str(store.revoke(str(p.profile_id)).profile_id) for p, lab in store.list()
               if lab == f"mcp:{client}" and p.revoked_at is None]
    say(f"unregister {client}: {'entry removed' if cur else 'no entry was registered'}; "
        f"profiles revoked: {', '.join(revoked) or 'none'}; the daemon and memory are untouched")
    return EXIT_OK


def handshake(s: Settings, argv: list[str], calls: list[tuple[str, dict]] = (), cwd: Path | None = None) -> dict:
    """Run the bridge once: initialize, tools/list, then `calls`, then close stdin. Every stdout line must
    be a JSON-RPC 2.0 message; returns {"ok", "problems", "responses" (by id), "stderr"}."""
    msgs = [{"jsonrpc": "2.0", "id": 0, "method": "initialize",
             "params": {"protocolVersion": s.mcp.protocol_versions[0], "capabilities": {},
                        "clientInfo": {"name": "humanai-diagnose", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]
    msgs += [{"jsonrpc": "2.0", "id": 2 + i, "method": "tools/call", "params": {"name": n, "arguments": a}}
             for i, (n, a) in enumerate(calls)]
    r = subprocess.run(argv, input="".join(json.dumps(m) + "\n" for m in msgs).encode(), capture_output=True,
                       timeout=s.mcp.handshake_timeout_seconds, cwd=cwd)
    problems, responses = [], {}
    for ln in r.stdout.decode("utf-8", "replace").splitlines():
        try:
            m = json.loads(ln)
            assert isinstance(m, dict) and m.get("jsonrpc") == "2.0"
        except (ValueError, AssertionError):
            problems.append(f"non-protocol stdout line: {ln[:120]!r}")
            continue
        responses[m.get("id")] = m
    for i in range(2 + len(calls)):
        if i not in responses:
            problems.append(f"no response to request {i}")
    tools = {t["name"] for t in responses.get(1, {}).get("result", {}).get("tools", [])}
    if responses.get(1) and tools != set(MCP_TOOLS):
        problems.append(f"tools/list mismatch: {sorted(set(MCP_TOOLS) ^ tools)}")
    return {"ok": not problems and r.returncode == 0, "problems": problems, "responses": responses,
            "rc": r.returncode, "stderr": r.stderr.decode("utf-8", "replace"),
            "protocol": responses.get(0, {}).get("result", {}).get("protocolVersion")}


def diagnose(s: Settings, layout: Layout, client: str, exe: str | None = None, say=print) -> int:
    from humanai.daemon.client import DaemonDown, endpoint
    path = client_exe(s, client, exe)
    if not path:
        say(f"{client}: executable not found (`{EXE[client]}` on PATH, [mcp] {client}_exe or --exe); unavailable")
        return EXIT_MISSING
    try:
        v = _run(s, path, ["--version"])
        say(f"{client}: {path}, version {(v.stdout or v.stderr).strip()}")
        cur = get_entry(s, client, path)
    except (ClientError, OSError, subprocess.TimeoutExpired, ValueError) as e:
        say(f"{client}: {e}")
        return EXIT_FAIL
    p = _profile(s, layout, client, create=False)
    want = bridge_argv(layout, str(p.profile_id)) if p else None
    if cur is None:
        say(f"  entry {s.mcp.server_name!r}: not registered (run `humanai register {client}`)")
    elif not is_ours(cur):
        say(f"  entry {s.mcp.server_name!r}: present but NOT this application's bridge ({cur['command']})")
    else:
        say(f"  entry {s.mcp.server_name!r}: ours, " + ("matches this install" if want and _same(cur, want)
                                                     else "STALE (other root, profile or python); re-run register")
            + (f"; client health check: {cur['status']}" if cur.get("status") else ""))
    say(f"  profile: {p.profile_id if p else 'none (created by register)'}")
    try:
        endpoint(layout)
        say("  daemon: running")
    except DaemonDown:
        say("  daemon: not running (the bridge starts it on demand unless stopped/off)")
    h = handshake(s, want or bridge_argv(layout, "diagnose-no-profile"))
    say(f"  bridge handshake: {'ok' if h['ok'] else 'FAILED'} (protocol {h['protocol']}, "
        f"{len(h['responses'].get(1, {}).get('result', {}).get('tools', []))} tools, stdout protocol-only "
        f"{'yes' if not any('non-protocol' in x for x in h['problems']) else 'NO'})"
        + (f": {'; '.join(h['problems'])}" if h["problems"] else ""))
    return EXIT_OK if h["ok"] else EXIT_FAIL
