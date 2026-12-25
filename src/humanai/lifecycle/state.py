"""Persistent run state (SPEC 3.3): `on`, `stopped`, `off`, and the start guard every starter calls."""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path

from humanai.settings import Layout


class Mode(StrEnum):
    ON = "on"
    STOPPED = "stopped"
    OFF = "off"


class StartKind(StrEnum):
    EXPLICIT = "explicit"      # `start`
    SERVE = "serve"            # `serve` (WP-07)
    LOGIN = "login"            # login-startup entry
    ON_DEMAND = "on_demand"    # client request (WP-08)
    SCHEDULED = "scheduled"    # scheduled task (WP-10)


class Refused(Exception):
    """A start was refused by the persistent state. `code` is the MCP error code to surface."""

    def __init__(self, message: str, command: str):
        super().__init__(message)
        self.code = "disabled"
        self.command = command


# Windows refuses to replace a file another process briefly holds open (antivirus, search indexer), and to open one
# that is being replaced or held: retry for up to ~1 s, then raise. ponytail: fixed budget; a settings key if a
# machine ever needs more.
RETRY_ATTEMPTS = 20
RETRY_PAUSE_SECONDS = 0.05


def _retrying[T](op: Callable[[], T]) -> T:
    for attempt in range(RETRY_ATTEMPTS):
        try:
            return op()
        except PermissionError:
            if attempt == RETRY_ATTEMPTS - 1:
                raise
            time.sleep(RETRY_PAUSE_SECONDS)
    raise AssertionError("unreachable: the last attempt returns or raises")


def replace_retrying(src: Path, dst: Path) -> None:
    _retrying(lambda: os.replace(src, dst))


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    replace_retrying(tmp, path)


def read_json(path: Path) -> dict:
    try:
        return json.loads(_retrying(lambda: path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}


def read_state(layout: Layout) -> dict:
    st = read_json(layout.state_file)
    st.setdefault("mode", Mode.ON.value)
    return st


def update_state(layout: Layout, **changes) -> dict:
    st = read_state(layout)
    st.update(changes, changed_at=time.time())
    write_json_atomic(layout.state_file, st)
    return st


def mode(layout: Layout) -> Mode:
    return Mode(read_state(layout)["mode"])


def guard(layout: Layout, kind: StartKind) -> None:
    """Raise Refused unless `kind` may start the stack in the current persistent state."""
    m = mode(layout)
    if m is Mode.OFF:
        raise Refused("HumanAI is off; nothing may start. Run `humanai on` (or `humanai on --start`).", "humanai on")
    if m is Mode.STOPPED and kind not in (StartKind.EXPLICIT, StartKind.SERVE):
        raise Refused(f"HumanAI was stopped; {kind.value} start is disabled. Run `humanai start`.", "humanai start")
