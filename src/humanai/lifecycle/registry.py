"""Ownership registry (PID + process start time) and the OS-backed lifecycle lock (SPEC 3.1, 3.3).

Only processes recorded here are ever stopped; a reused PID never matches because the
recorded start time must match too. Nothing is ever looked up by image name.
"""
from __future__ import annotations

import os
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field

import psutil

from humanai.lifecycle.state import read_json, write_json_atomic
from humanai.settings import Layout

CREATE_TIME_TOLERANCE = 0.01  # seconds; psutil create_time is float-exact per process, allow rounding in JSON


@dataclass
class Owned:
    role: str                    # neo4j | neo4j-jvm | daemon | child
    pid: int
    create_time: float
    stop: str = "terminate"      # console_ctrl (graceful via console event) | terminate
    ports: list[int] = field(default_factory=list)
    argv0: str = ""
    started_at: float = field(default_factory=time.time)

    def process(self) -> psutil.Process | None:
        """The live process if it is still the one we started, else None."""
        try:
            p = psutil.Process(self.pid)
            if abs(p.create_time() - self.create_time) <= CREATE_TIME_TOLERANCE and not exited(p):
                return p
        except psutil.Error:
            pass
        return None


def exited(p: psutil.Process) -> bool:
    """A Linux zombie has exited; only its parent, which may be another program, can clear the PID."""
    try:
        return sys.platform != "win32" and p.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def owned_from(proc: psutil.Process, role: str, **kw) -> Owned:
    return Owned(role=role, pid=proc.pid, create_time=proc.create_time(), **kw)


def load(layout: Layout) -> list[Owned]:
    return [Owned(**e) for e in read_json(layout.registry_file).get("owned", [])]


def save(layout: Layout, entries: list[Owned]) -> None:
    write_json_atomic(layout.registry_file, {"owned": [asdict(e) for e in entries]})


def add(layout: Layout, *entries: Owned) -> None:
    save(layout, load(layout) + list(entries))


def prune(layout: Layout) -> list[Owned]:
    """Drop entries whose process is gone (stale metadata after a crash). Returns the live ones."""
    live = [e for e in load(layout) if e.process()]
    save(layout, live)
    return live


def alive(layout: Layout, role_prefix: str = "") -> list[Owned]:
    return [e for e in load(layout) if e.role.startswith(role_prefix) and e.process()]


class LockBusy(Exception):
    pass


@contextmanager
def lifecycle_lock(layout: Layout, wait_seconds: float = 0.0):
    """OS-backed exclusive lock (msvcrt/fcntl). Released by the OS if the holder dies."""
    layout.run.mkdir(parents=True, exist_ok=True)
    fd = os.open(layout.lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + wait_seconds
    try:
        while True:
            try:
                _lock(fd)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockBusy(f"another lifecycle operation holds {layout.lock_file}") from None
                time.sleep(0.2)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        yield
    finally:
        try:
            _unlock(fd)
        except OSError:
            pass
        os.close(fd)


if sys.platform == "win32":
    import msvcrt

    def _lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)
