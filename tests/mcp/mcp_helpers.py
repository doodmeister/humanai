"""Helpers for WP-08 tests: an interactive stdio MCP client and isolated native installs."""
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from humanai.embedding import model_dir
from humanai.settings import load

ENV = dict(os.environ, PYTHONIOENCODING="utf-8")


class McpClient:
    """Speaks MCP to a real `humanai mcp` bridge process over stdio (what Claude Code / Codex do)."""

    def __init__(self, root: Path, profile_id: str, cwd: Path | None = None, popen_kw: dict | None = None):
        argv = [sys.executable, "-m", "humanai", "--root", str(root), "mcp", "--profile", profile_id]
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  cwd=cwd, env=ENV, **(popen_kw or {}))
        self.lines: list[str] = []  # every stdout line, to assert protocol purity
        self.stderr: list[str] = []
        self._next = 100
        self._resp: dict[int, dict] = {}
        self._cv = threading.Condition()
        threading.Thread(target=self._read_out, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _read_out(self):
        for raw in self.p.stdout:
            line = raw.decode("utf-8").rstrip("\n")
            self.lines.append(line)
            m = json.loads(line)  # a non-JSON line fails the reader; the purity assert catches it
            with self._cv:
                self._resp[m.get("id")] = m
                self._cv.notify_all()

    def _read_err(self):
        for raw in self.p.stderr:
            self.stderr.append(raw.decode("utf-8", "replace").rstrip())

    def send(self, method: str, params: dict | None = None, notify: bool = False) -> int | None:
        msg = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
        mid = None
        if not notify:
            mid = self._next
            self._next += 1
            msg["id"] = mid
        self.p.stdin.write((json.dumps(msg) + "\n").encode())
        self.p.stdin.flush()
        return mid

    def wait(self, mid: int, timeout: float = 120) -> dict:
        with self._cv:
            if not self._cv.wait_for(lambda: mid in self._resp, timeout):
                raise AssertionError(f"no response to {mid}; stderr: {self.stderr[-10:]}")
            return self._resp[mid]

    def initialize(self) -> dict:
        r = self.wait(self.send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                               "clientInfo": {"name": "wp08-test", "version": "1"}}))
        self.send("notifications/initialized", notify=True)
        return r["result"]

    def tool(self, name: str, args: dict, timeout: float = 120) -> tuple[bool, dict]:
        """(is_error, structured result)."""
        r = self.wait(self.send("tools/call", {"name": name, "arguments": args}), timeout)["result"]
        assert json.loads(r["content"][0]["text"]) == r["structuredContent"]
        return r["isError"], r["structuredContent"]

    def close(self, timeout: float = 60) -> int:
        try:
            self.p.stdin.close()
        except OSError:
            pass
        return self.p.wait(timeout)

    def assert_pure(self):
        for ln in self.lines:
            m = json.loads(ln)
            assert m["jsonrpc"] == "2.0", ln


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_settings(root: Path, extra: str = "") -> None:
    base = (root / "config" / "base.toml").read_text(encoding="utf-8")
    (root / "config" / "settings.toml").write_text(base + extra, encoding="utf-8")


def make_root(base: Path, name: str) -> Path:
    r = base / name
    (r / "config").mkdir(parents=True)
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    lines = ["[neo4j]", f"bolt_port = {free_port()}"]
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    (r / "config" / "base.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    write_settings(r, "[daemon]\ntick_seconds = 1\n")
    s, layout = load(r)
    m = s.embedding.models[s.embedding.active]
    shutil.copytree(model_dir(load()[1], m), model_dir(layout, m))  # pinned model, SHA-256 re-verified on load
    return r


def cli(root: Path, *args: str, cwd: Path | None = None, timeout: float = 300) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True, cwd=cwd,
                       timeout=timeout, encoding="utf-8", errors="replace", env=ENV)
    return r.returncode, r.stdout + r.stderr


def wait_until(pred, timeout: float, what: str):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if v := pred():
            return v
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}")


def spawn_in_job(argv: list[str], breakaway: bool, cwd: Path | None = None):
    """Start `argv` suspended inside a new kill-on-close job object, then resume it, as a coding client
    runs its MCP servers (suspended so the venv python.exe redirector cannot spawn the real interpreter
    before the assignment). Returns (job handle, psutil.Process); closing the handle kills the job."""
    import psutil
    import win32con
    import win32job
    import win32process
    job = win32job.CreateJobObject(None, "")
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    flags = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if breakaway:
        flags |= win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK
    info["BasicLimitInformation"]["LimitFlags"] = flags
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
    hp, ht, pid, _tid = win32process.CreateProcess(
        None, subprocess.list2cmdline(argv), None, None, False,
        win32con.CREATE_SUSPENDED | win32process.CREATE_NO_WINDOW | win32process.CREATE_UNICODE_ENVIRONMENT,
        ENV, str(cwd) if cwd else None, win32process.STARTUPINFO())
    win32job.AssignProcessToJobObject(job, hp)
    win32process.ResumeThread(ht)
    proc = psutil.Process(pid)
    ht.Close()
    hp.Close()
    return job, proc
