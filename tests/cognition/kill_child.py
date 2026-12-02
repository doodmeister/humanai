"""Crash-test child (WP-10, scenario 12): runs one task through the real controller and dies with `os._exit` at a
named boundary, or (boundary "none") starts like the daemon does: reconcile, publish pending, run what is queued.

usage: kill_child.py <root> <ledger file> <boundary|none> [task_id]
"""
import json
import os
import sys

from humanai.capture import CaptureService
from humanai.cognition import Controller
from humanai.graph import GraphStore
from humanai.ledger import Ledger
from humanai.scheduler import Scheduler
from humanai.settings import load


def main() -> None:
    root, ledger_file, boundary = sys.argv[1:4]
    task_id = sys.argv[4] if len(sys.argv) > 4 else None
    s, layout = load(root)

    def hook(name: str, tid: str) -> None:
        if name == boundary:
            os._exit(9)  # no cleanup, no flush beyond what was committed: a real kill at this point

    with GraphStore.open(s, layout) as g:
        led = Ledger(ledger_file)
        ctl = Controller(s, layout, led, capture=CaptureService(s, g), boundary=hook)
        sch = Scheduler(s, led, ctl, hold_reason=lambda: None)
        start = sch.startup()
        ran = None
        if task_id and (t := led.lease(task_id, sch.owner, s.scheduler.lease_seconds)):
            ran = ctl.run(t, sch.owner).value
        print(json.dumps({"startup": start, "ran": ran}))


if __name__ == "__main__":
    main()
