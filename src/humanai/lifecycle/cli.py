"""Lifecycle CLI (WP-01). WP-07 adds serve/chat/pause/resume/reindex and owns the full CLI."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from humanai import doctor
from humanai.lifecycle import autostart, control, neo4j
from humanai.lifecycle.state import StartKind
from humanai.settings import load


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="humanai")
    ap.add_argument("--root", type=Path, help="data root (default: %%LOCALAPPDATA%%\\HumanAILocal or $HUMANAI_HOME)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("install", help="provision Neo4j (pinned, checksummed), config, credentials")
    st = sub.add_parser("start", help="start the stack in the background")
    g = st.add_mutually_exclusive_group()
    g.add_argument("--login", action="store_true", help="invoked by the login-startup entry")
    g.add_argument("--on-demand", action="store_true", help="invoked by a client request")
    g.add_argument("--scheduled", action="store_true", help="invoked by a scheduled task")
    sub.add_parser("stop", help="graceful stop; persistent `stopped` state")
    sub.add_parser("off", help="kill switch; persistent `off` state")
    o = sub.add_parser("on", help="clear `off`")
    o.add_argument("--start", action="store_true")
    sub.add_parser("status")
    d = sub.add_parser("doctor")
    d.add_argument("--live", action="store_true")
    a = sub.add_parser("autostart", help="opt-in login startup (user-level)")
    a.add_argument("action", choices=["enable", "disable", "status", "remove"])
    args = ap.parse_args(argv)

    s, layout = load(args.root)
    if args.cmd == "install":
        layout.ensure()
        try:
            neo4j.install(s, layout)
        except neo4j.Neo4jError as e:
            print(f"install failed: {e}")
            return 1
        print("install: done")
        return 0
    if args.cmd == "start":
        kind = (StartKind.LOGIN if args.login else StartKind.ON_DEMAND if args.on_demand
                else StartKind.SCHEDULED if args.scheduled else StartKind.EXPLICIT)
        return control.start(s, layout, kind)
    if args.cmd == "stop":
        return control.stop(s, layout)
    if args.cmd == "off":
        return control.off(s, layout)
    if args.cmd == "on":
        return control.on(s, layout, args.start)
    if args.cmd == "status":
        return control.status(s, layout)
    if args.cmd == "doctor":
        return doctor.run(s, layout, args.live)
    if args.cmd == "autostart":
        name = autostart.entry_name(s, layout)
        if args.action == "enable":
            if autostart.status(name) == "absent":
                autostart.install(name, autostart.command(layout))
            else:
                autostart.enable(name)
        elif args.action == "disable" and autostart.status(name) != "absent":
            autostart.disable(name)
        elif args.action == "remove":
            autostart.remove(name)
        print(f"autostart {name}: {autostart.status(name)}")
        return 0
    return 2
