"""Production local tool executor (SPEC 7.5), separate from provider adapters.

Argument arrays only (never a shell string), the executable must be on the run's allowlist and the working
directory inside one of its granted roots; a run's grant can only narrow the user's policy (`[tools]`). Each
command runs in its own kill-on-close Job Object (Windows) / process group (Linux), registered in the ownership
registry so `off` can stop it, with a timeout and cancellation. The receipt carries the exit status and a
SHA-256 of the full output.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from humanai.lifecycle import registry
from humanai.lifecycle.procs import ChildJob
from humanai.settings import Layout, Settings

WIN = sys.platform == "win32"
POLL = 0.05  # seconds between exit/cancel checks while a command runs


class ToolDenied(Exception):
    """The command is outside the run's granted capabilities; nothing was started."""


@dataclass(frozen=True)
class Grant:
    roots: tuple[str, ...] = ()
    allowlist: tuple[str, ...] = ()


@dataclass
class ToolRun:
    argv: list[str]
    cwd: str
    status: str  # exited | timeout | cancelled
    exit_status: int | None
    output_hash: str
    stdout: str
    stderr: str
    seconds: float
    pid: int = 0
    notes: list[str] = field(default_factory=list)


def _norm(p: str | Path) -> Path:
    return Path(os.path.normcase(os.path.realpath(p)))


def _within(p: Path, roots: tuple[str, ...]) -> bool:
    return any(p == _norm(r) or p.is_relative_to(_norm(r)) for r in roots)


def _exe_names(entry: str) -> set[str]:
    n = os.path.normcase(entry)
    return {n, n.removesuffix(".exe")} if WIN else {n}


def authorize(s: Settings, grant: Grant) -> Grant:
    """A run's grant may only narrow the user's policy; anything wider is refused, never silently widened."""
    wide = [r for r in grant.roots if not _within(_norm(r), tuple(s.tools.allowed_roots))]
    allowed = set().union(*(_exe_names(a) for a in s.tools.allowlist)) if s.tools.allowlist else set()
    extra = [a for a in grant.allowlist if not (_exe_names(a) & allowed)]
    if wide or extra:
        raise ToolDenied(f"grant exceeds the tools policy: roots {wide} / executables {extra} are not allowed")
    return grant


def resolve(argv: list[str], cwd: str | Path, grant: Grant) -> tuple[list[str], Path]:
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise ToolDenied("argv must be a non-empty list of strings (argument arrays only, no shell)")
    wd = _norm(cwd)
    if not wd.is_dir() or not _within(wd, grant.roots):
        raise ToolDenied(f"working directory {cwd} is not inside the granted roots")
    exe = shutil.which(argv[0])
    if exe is None:
        raise ToolDenied(f"executable {argv[0]!r} not found")
    names = set().union(*(_exe_names(a) for a in grant.allowlist)) if grant.allowlist else set()
    full = os.path.normcase(os.path.realpath(exe))
    if not ({os.path.normcase(argv[0]), full, *_exe_names(Path(exe).name)} & names):
        raise ToolDenied(f"executable {argv[0]!r} is not on the run's allowlist")
    return [exe, *argv[1:]], wd


def _kill(job: ChildJob, p: subprocess.Popen) -> None:
    if WIN:
        import win32job
        win32job.TerminateJobObject(job.handle, 1)  # the whole tree
    else:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run(s: Settings, layout: Layout, argv: list[str], cwd: str | Path, grant: Grant, *,
        timeout: float | None = None, cancel: threading.Event | None = None, env: dict | None = None) -> ToolRun:
    authorize(s, grant)
    full, wd = resolve(argv, cwd, grant)
    timeout = timeout or s.tools.timeout_seconds
    job = ChildJob()
    t0 = time.monotonic()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        # stdin is never the daemon's own stdin (decisions #26)
        p = job.spawn(layout, full, role="tool", cwd=str(wd), stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                      env=env)
        status = "exited"
        try:
            while p.poll() is None:
                if cancel is not None and cancel.is_set():
                    status = "cancelled"
                elif time.monotonic() - t0 >= timeout:
                    status = "timeout"
                if status != "exited":
                    _kill(job, p)
                    p.wait()
                    break
                time.sleep(POLL)
        finally:
            if p.poll() is None:  # an exception while waiting: never leave the child behind
                _kill(job, p)
                p.wait()
            if WIN:
                import win32api
                win32api.CloseHandle(job.handle)
            registry.prune(layout)  # the finished child leaves the ownership registry
        out.seek(0)
        err.seek(0)
        o, e = out.read(), err.read()
    cap = s.tools.max_output_bytes
    return ToolRun(argv=argv, cwd=str(wd), status=status, exit_status=p.returncode if status == "exited" else None,
                   output_hash=hashlib.sha256(o + b"\0" + e).hexdigest(),
                   stdout=o[-cap:].decode("utf-8", "replace"), stderr=e[-cap:].decode("utf-8", "replace"),
                   seconds=round(time.monotonic() - t0, 3), pid=p.pid)
