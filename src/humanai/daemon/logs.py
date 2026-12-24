"""The daemon's diagnostic log (SPEC 10: bounded, no sensitive content). `start` sends stderr to `logs/daemon.log`.

An exception's message can quote the text it failed on, so only messages of types that cannot are written; every
other error is logged as its type and stack, which name the failing line. A repeating error is written once per
window with a count, so a failure that returns every tick cannot fill the disk.
"""
from __future__ import annotations

import logging
import sqlite3
import sys
import threading
import time
import traceback
from collections.abc import Callable

from neo4j.exceptions import DriverError, Neo4jError

OWN = ("humanai", "uvicorn")  # loggers whose text is ours or fixed; any other library's text is withheld
WITHHELD = "(message withheld: it can contain note text)"


def _message(e: BaseException) -> str:
    from humanai.embedding import EmbeddingUnavailable
    from humanai.graph import GraphUnavailable
    from humanai.vector import VectorUnavailable
    if isinstance(e, Neo4jError):  # the server's message can quote a property value; its code cannot
        return f"{e.code} {WITHHELD}"
    if isinstance(e, (OSError, sqlite3.Error, DriverError, AttributeError, NameError, ImportError,
                      GraphUnavailable, EmbeddingUnavailable, VectorUnavailable)):
        return str(e)
    return WITHHELD


def _chain(e: BaseException) -> list[BaseException]:
    """The exception and what caused it, first cause first."""
    out: list[BaseException] = []
    cur: BaseException | None = e
    while cur is not None and cur not in out:
        out.insert(0, cur)
        cur = cur.__cause__ or (None if cur.__suppress_context__ else cur.__context__)
    return out


class SafeFormatter(logging.Formatter):
    converter = time.gmtime

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%SZ")

    def format(self, record: logging.LogRecord) -> str:
        own = record.name.split(".")[0] in OWN
        text = record.getMessage() if own else f"{WITHHELD} at {record.pathname}:{record.lineno}"
        if n := getattr(record, "repeated", 0):
            text += f" (repeated {n} times since it was last logged)"
        out = logging.makeLogRecord({**record.__dict__, "msg": text, "args": None, "exc_text": None, "stack_info": None})
        return super().format(out)

    def formatException(self, ei) -> str:
        parts = []
        for e in _chain(ei[1]):
            frames = "".join(traceback.format_tb(e.__traceback__))
            parts.append(f"Traceback (most recent call last):\n{frames}{type(e).__qualname__}: {_message(e)}")
        return "\n\n".join(parts)


class OncePerWindow(logging.Filter):
    """Drops a warning or error already written within `window` seconds and counts it for the next one."""

    def __init__(self, window: float, clock: Callable[[], float]):
        super().__init__()
        self.window, self.clock = window, clock
        self._seen: dict[tuple, list] = {}  # key -> [written at, dropped since]; keys are code places, so few

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.WARNING:
            return True
        key: tuple = (record.name, record.lineno, record.msg)
        if record.exc_info and record.exc_info[1] is not None:
            key += tuple((type(e), *[(f.f_code, n) for f, n in list(traceback.walk_tb(e.__traceback__))[-1:]])
                         for e in _chain(record.exc_info[1]))
        now = self.clock()
        last = self._seen.get(key)
        if last is not None and now - last[0] < self.window:
            last[1] += 1
            return False
        record.repeated = last[1] if last else 0
        self._seen[key] = [now, 0]
        return True


def setup(repeat_seconds: float, stream=None, clock: Callable[[], float] = time.monotonic) -> None:
    """Send this process's log, and errors that end a thread or the process, to stderr."""
    h = logging.StreamHandler(stream or sys.stderr)
    h.setFormatter(SafeFormatter())
    h.addFilter(OncePerWindow(repeat_seconds, clock))
    logging.getLogger().handlers[:] = [h]
    for name in OWN:  # one handler, on the root
        logging.getLogger(name).handlers.clear()
    logging.getLogger("humanai").setLevel(logging.INFO)
    log = logging.getLogger("humanai.daemon")

    def thread_hook(a) -> None:
        if a.exc_type is not SystemExit:
            log.error("thread %s ended by an error", a.thread.name if a.thread else "?",
                      exc_info=(a.exc_type, a.exc_value, a.exc_traceback))

    def process_hook(t, e, tb) -> None:
        if issubclass(t, KeyboardInterrupt):
            return sys.__excepthook__(t, e, tb)
        log.critical("daemon ended by an error", exc_info=(t, e, tb))
    threading.excepthook, sys.excepthook = thread_hook, process_hook
