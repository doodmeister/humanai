"""Validate docs/PLAN.md (and optionally docs/status.md). Stdlib only.

Usage:
  python scripts/check_plan.py                 # check PLAN.md against HANDOFF.md
  python scripts/check_plan.py --status FILE   # also check the status.md gap table
  python scripts/check_plan.py --selftest      # prove each rule rejects a bad plan
"""
from __future__ import annotations

import argparse
import fnmatch
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATUSES = {"todo", "claimed", "in_progress", "blocked", "verified", "unverified-external"}
ACTIVE = {"claimed", "in_progress"}
GAP_CLASSES = {"missing binary", "missing credential", "no network", "incompatible wheel"}
HEAD = re.compile(r"^### (WP-\d\d)\b", re.M)
FIELD = re.compile(r"^(\w+): ?(.*)$", re.M)


def parse_plan(text: str) -> dict[str, dict[str, str]]:
    packets: dict[str, dict[str, str]] = {}
    heads = list(HEAD.finditer(text))
    for i, h in enumerate(heads):
        body = text[h.end(): heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        packets[h.group(1)] = {k: v.strip() for k, v in FIELD.findall(body)}
    return packets


def owns_paths(value: str) -> list[str]:
    ticked = re.findall(r"`([^`]+)`", value)
    rest = re.sub(r"`[^`]+`|\([^)]*\)", "", value)
    bare = [p.strip() for p in rest.split(",") if p.strip()]
    return [p.rstrip("/") for p in ticked + bare]


def paths_overlap(a: str, b: str) -> bool:
    return (a == b or a.startswith(b + "/") or b.startswith(a + "/")
            or fnmatch.fnmatch(a, b) or fnmatch.fnmatch(b, a))


def deps_of(pid: str, value: str, all_ids: list[str]) -> list[str]:
    if value.lower() == "none":
        return []
    if value.lower().startswith("all"):
        return [p for p in all_ids if p != pid]
    return [d.strip() for d in value.split(",") if d.strip()]


def check_plan(plan: str, handoff: str) -> list[str]:
    errs: list[str] = []
    packets = parse_plan(plan)
    if not packets:
        return ["no `### WP-xx` packets found"]
    ids = list(packets)
    graph: dict[str, list[str]] = {}
    for pid, f in packets.items():
        for key in ("Status", "Depends", "Owns", "Exit"):
            if key not in f:
                errs.append(f"{pid}: missing field {key}:")
        st = f.get("Status", "")
        if st and st not in STATUSES:
            errs.append(f"{pid}: invalid status {st!r}")
        if st in ACTIVE and f.get("Agent", "-") in ("", "-"):
            errs.append(f"{pid}: status {st} but no Agent")
        graph[pid] = deps_of(pid, f.get("Depends", "none"), ids)
        for d in graph[pid]:
            if d not in packets:
                errs.append(f"{pid}: depends on unknown packet {d}")
        if st == "verified" and not re.search(rf"^## .*\b{pid}\b.*\bverified\b", handoff, re.M):
            errs.append(f"{pid}: verified but no HANDOFF entry '## <date> <agent> {pid} verified'")

    # cycles (iterative-safe DFS; plan is tiny)
    state: dict[str, int] = {}

    def visit(n: str, stack: list[str]) -> None:
        state[n] = 1
        for d in graph.get(n, []):
            if d not in graph:
                continue
            if state.get(d) == 1:
                errs.append("dependency cycle: " + " -> ".join(stack[stack.index(d):] + [d]))
            elif d not in state:
                visit(d, stack + [d])
        state[n] = 2

    for n in graph:
        if n not in state:
            visit(n, [n])

    active = [p for p in ids if packets[p].get("Status") in ACTIVE]
    for i, a in enumerate(active):
        for b in active[i + 1:]:
            hits = [(x, y) for x in owns_paths(packets[a].get("Owns", ""))
                    for y in owns_paths(packets[b].get("Owns", "")) if paths_overlap(x, y)]
            if hits:
                errs.append(f"{a} and {b} both active with overlapping Owns: {hits[0][0]} ~ {hits[0][1]}")
            for p in (a, b):
                if "serial" in packets[p].get("Flags", ""):
                    errs.append(f"{p} is serial but {b if p == a else a} is also active")
    return errs


def check_status(text: str) -> list[str]:
    m = re.search(r"^## Gaps\b.*?$(.*?)(?=^## |\Z)", text, re.M | re.S)
    if not m:
        return ["status: no '## Gaps' section"]
    rows = [r for r in m.group(1).splitlines() if r.strip().startswith("|")]
    if len(rows) < 2:
        return ["status: '## Gaps' has no table"]
    header = [c.strip().lower() for c in rows[0].strip("|").split("|")]
    try:
        ci, mi = header.index("class"), header.index("closing command")
    except ValueError:
        return ["status: gap table needs 'Class' and 'Closing command' columns"]
    errs = []
    for r in rows[2:]:
        cells = [c.strip() for c in r.strip().strip("|").split("|")]
        if len(cells) != len(header):
            errs.append(f"status: malformed row: {r}")
            continue
        if cells[ci].lower() not in GAP_CLASSES:
            errs.append(f"status: row {cells[0]!r} class {cells[ci]!r} not in {sorted(GAP_CLASSES)}")
        if cells[mi].strip("` ") in ("", "-", "tbd", "TBD"):
            errs.append(f"status: row {cells[0]!r} has no closing command")
    return errs


def selftest() -> None:
    ok = """### WP-00 A
Status: verified
Agent: x
Depends: none
Owns: `docs/`
Exit: e
### WP-01 B
Status: claimed
Agent: x
Depends: WP-00
Owns: `src/a`, lockfile
Exit: e
### WP-02 C
Status: todo
Depends: all other packets
Owns: `README.md`
Exit: e
"""
    ho = "## 2026-01-01 x WP-00 verified\n"
    assert check_plan(ok, ho) == [], check_plan(ok, ho)
    cases = {
        "invalid status": ok.replace("Status: todo", "Status: done"),
        "unknown packet": ok.replace("Depends: WP-00", "Depends: WP-09"),
        "dependency cycle": ok.replace("Depends: none", "Depends: WP-01"),
        "overlapping Owns": ok.replace("Status: todo", "Status: in_progress\nAgent: y").replace("`README.md`", "`src/a/b`"),
        "no HANDOFF entry": ok.replace("Status: claimed", "Status: verified"),
        "no Agent": ok.replace("Status: claimed\nAgent: x", "Status: claimed\nAgent: -"),
        "is serial": ok.replace("Status: todo", "Status: claimed\nAgent: y\nFlags: serial"),
    }
    for needle, bad in cases.items():
        errs = check_plan(bad, ho)
        assert any(needle in e for e in errs), (needle, errs)
    good_status = "## Gaps\n| Item | Class | Closing command |\n| --- | --- | --- |\n| neo4j | missing binary | `x` |\n"
    assert check_status(good_status) == []
    assert check_status(good_status.replace("missing binary", "weird"))
    assert check_status(good_status.replace("`x`", "-"))
    assert check_status("# nothing")
    print("check_plan selftest: OK")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", type=Path)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return 0
    errs = check_plan((ROOT / "docs/PLAN.md").read_text(encoding="utf-8"),
                      (ROOT / "docs/HANDOFF.md").read_text(encoding="utf-8"))
    if a.status:
        errs += check_status(a.status.read_text(encoding="utf-8"))
    for e in errs:
        print("ERROR", e)
    print("check_plan: OK" if not errs else f"check_plan: {len(errs)} error(s)")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
