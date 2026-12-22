"""Native process helpers: hidden-console launch, console control events, Job Object containment,
ASCII-safe paths for Java (SPEC 3.1, 3.3). Every argv is a list; nothing is built as a shell string.
"""
from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil

from humanai.lifecycle import registry
from humanai.settings import Layout

WIN = sys.platform == "win32"
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
ERROR_ACCESS_DENIED = 5
ZOMBIE_POLL_SECONDS = 0.2                # Linux: how often wait_exit looks for exited, unreaped processes

# Runs in a throwaway helper so our own process never receives the Ctrl-C:
# detach from our console, attach to the target's private console, ignore the event ourselves, send it.
_CTRL_C_HELPER = (
    "import ctypes,sys\n"
    "k=ctypes.windll.kernel32\n"
    "k.FreeConsole()\n"
    "if not k.AttachConsole(int(sys.argv[1])): sys.exit(2)\n"
    "k.SetConsoleCtrlHandler(None,1)\n"
    "sys.exit(0 if k.GenerateConsoleCtrlEvent(0,0) else 3)\n"
)


def is_ascii(p: Path | str) -> bool:
    return str(p).isascii()


def short_path(p: Path) -> Path:
    """Windows 8.3 short form of an existing path (ASCII when 8.3 names are enabled), else `p`."""
    if not WIN:
        return p
    buf = ctypes.create_unicode_buffer(32768)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(p), buf, len(buf))
    return Path(buf.value) if 0 < n < len(buf) else p


def java_safe_path(p: Path) -> Path | None:
    """A form of existing path `p` that Neo4j's JVM bootloader can parse (ASCII), or None."""
    if is_ascii(p):
        return p
    s = short_path(p)
    return s if is_ascii(s) else None


def launch_detached_console(argv: list[str], cwd: Path, env: dict, log_path: Path) -> tuple[subprocess.Popen, list[str]]:
    """Start a long-lived process in its own hidden console (Windows) / new session (Linux),
    detached from the caller's job where the OS allows it. Returns (process, warnings)."""
    warnings: list[str] = []
    log = open(log_path, "ab")
    try:
        kw: dict = dict(cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        if not WIN:
            return subprocess.Popen(argv, start_new_session=True, **kw), warnings
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE: no visible console window
        # No CREATE_NEW_PROCESS_GROUP: it disables Ctrl-C in the child, and Ctrl-C is the graceful stop.
        flags = subprocess.CREATE_NEW_CONSOLE
        try:
            return subprocess.Popen(argv, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, startupinfo=si, **kw), warnings
        except OSError as e:
            if getattr(e, "winerror", None) != ERROR_ACCESS_DENIED:
                raise
            warnings.append("caller's job object forbids breakaway; the process stops if this terminal's job is closed")
            return subprocess.Popen(argv, creationflags=flags, startupinfo=si, **kw), warnings
    finally:
        log.close()


def breakaway_blocked() -> str | None:
    """Why a process started from here would die with our caller's job object, or None (SPEC 3.3).
    Jobs nest (the venv python.exe redirector adds its own), and only the innermost one can be queried,
    so this asks the OS directly: a suspended probe is created with CREATE_BREAKAWAY_FROM_JOB and
    terminated before it ever runs; refused, or still inside a job, means breakaway is not possible."""
    if not WIN:
        return None
    import pywintypes
    import win32api
    import win32con
    import win32job
    import win32process
    if not win32job.IsProcessInJob(win32api.GetCurrentProcess(), None):
        return None
    why = ("the calling client runs this process in a job object that forbids breakaway, so a daemon "
           "started here would be killed with the client")
    try:
        hp, ht, _pid, _tid = win32process.CreateProcess(
            None, subprocess.list2cmdline([sys.executable, "-c", "pass"]), None, None, False,
            win32con.CREATE_SUSPENDED | CREATE_BREAKAWAY_FROM_JOB | win32process.CREATE_NO_WINDOW,
            None, None, win32process.STARTUPINFO())
    except pywintypes.error as e:
        if e.winerror == ERROR_ACCESS_DENIED:
            return why
        raise
    try:
        return why if win32job.IsProcessInJob(hp, None) else None
    finally:
        win32process.TerminateProcess(hp, 1)
        ht.Close()
        hp.Close()


def send_console_interrupt(pid: int, timeout: float) -> tuple[bool, str]:
    """Graceful stop request: Ctrl-C into the target's own console (Windows) or SIGTERM to its
    process group (Linux). Returns (delivered, detail)."""
    if not WIN:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
            return True, "SIGTERM to process group"
        except OSError as e:
            return False, f"SIGTERM failed: {e}"
    r = subprocess.run([sys.executable, "-I", "-c", _CTRL_C_HELPER, str(pid)],
                       creationflags=subprocess.CREATE_NO_WINDOW, timeout=timeout,
                       stdin=subprocess.DEVNULL, capture_output=True)
    return r.returncode == 0, f"console Ctrl-C helper exit {r.returncode}"


def wait_exit(procs: list[psutil.Process], timeout: float) -> list[psutil.Process]:
    """Wait for `procs` to exit; returns those still running. Unlike psutil.wait_procs, a Linux process that
    exited but was not reaped by its parent yet counts as exited."""
    if WIN:
        return psutil.wait_procs(procs, timeout=timeout)[1]
    deadline = time.monotonic() + timeout
    while procs:
        left = max(0.0, deadline - time.monotonic())
        _, procs = psutil.wait_procs(procs, timeout=min(ZOMBIE_POLL_SECONDS, left))
        procs = [p for p in procs if not registry.exited(p)]
        if not left:
            break
    return procs


def force_kill(entries: list[registry.Owned], timeout: float = 10.0) -> list[registry.Owned]:
    """Terminate only processes whose PID AND start time match the registry. Returns survivors."""
    procs = [p for e in entries if (p := e.process())]
    for p in procs:
        try:
            p.kill()
        except psutil.Error:
            pass
    left = {p.pid for p in wait_exit(procs, timeout)}
    return [e for e in entries if e.pid in left]


def rotate_log(path: Path, keep: int) -> None:
    """Keep `keep` previous copies: x.log -> x.log.1 -> ... (bounded diagnostic logs)."""
    for i in range(keep - 1, 0, -1):
        older = path.with_name(f"{path.name}.{i}")
        if older.exists():
            os.replace(older, path.with_name(f"{path.name}.{i + 1}"))
    if path.exists():
        os.replace(path, path.with_name(f"{path.name}.1"))


class ChildJob:
    """Kill-on-close Job Object (Windows) / process group (Linux) for short-lived children.
    Children die with the owning process; each one is also registered so `off` can stop it."""

    def __init__(self) -> None:
        self.handle = None
        if WIN:
            import win32job
            self.handle = win32job.CreateJobObject(None, "")
            info = win32job.QueryInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation)
            info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation, info)

    def adopt(self, layout: Layout, pid: int, role: str, argv0: str) -> None:
        """Put a process another library started (the Claude Agent SDK's CLI child) into this job and the registry."""
        if WIN:
            import win32api
            import win32con
            import win32job
            h = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
            try:
                win32job.AssignProcessToJobObject(self.handle, h)
            finally:
                win32api.CloseHandle(h)
        registry.add(layout, registry.owned_from(psutil.Process(pid), role, argv0=argv0))

    def close(self) -> None:
        """Kill-on-close: anything still in the job (a provider CLI's tool children) dies here."""
        if WIN and self.handle is not None:
            import win32api
            win32api.CloseHandle(self.handle)
            self.handle = None

    def spawn(self, layout: Layout, argv: list[str], role: str = "child", **popen) -> subprocess.Popen:
        if WIN:
            import win32api
            import win32con
            import win32job
            # ponytail: assign right after creation; a child that forks within microseconds could escape. Use CREATE_SUSPENDED + resume if that ever matters.
            p = subprocess.Popen(argv, creationflags=popen.pop("creationflags", 0) | subprocess.CREATE_NO_WINDOW, **popen)
            h = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, p.pid)
            try:
                win32job.AssignProcessToJobObject(self.handle, h)
            finally:
                win32api.CloseHandle(h)
        else:
            p = subprocess.Popen(argv, start_new_session=True, **popen)
        registry.add(layout, registry.owned_from(psutil.Process(p.pid), role, argv0=Path(argv[0]).name))
        return p
