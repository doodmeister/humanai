"""Numbers of a run. The rules were fixed before any result was seen (decisions.md #83)."""
from __future__ import annotations

import math
from statistics import mean, stdev

from harness import CONDITIONS, GIVEN, MEMORY_KINDS

MARGIN = 0.15              # the smallest advantage over a notes file that is worth HumanAI's upkeep
# two-sided 95% points of Student's t for 1..30 degrees of freedom
T95 = [12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228, 2.201, 2.179, 2.160, 2.145, 2.131, 2.120,
       2.110, 2.101, 2.093, 2.086, 2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042]


def rate(rows: list[dict], **want) -> float | None:
    hit = [r["passed"] for r in rows if all(r[k] == v for k, v in want.items())]
    return mean(hit) if hit else None


def difference(rows: list[dict], a: str = "humanai", b: str = "notes") -> tuple[float, float, float, int] | None:
    """Mean over projects of (pass rate of a - pass rate of b) on memory tasks, with its 95% interval. The project is
    the unit, because its tasks share one memory. Only tasks finished under both conditions count."""
    rows = [r for r in rows if r["step"] == "task" and r["kind"] in MEMORY_KINDS]
    ds = []
    for p in sorted({r["project"] for r in rows}):
        mine = [r for r in rows if r["project"] == p]
        both = ({r["task"] for r in mine if r["condition"] == a} & {r["task"] for r in mine if r["condition"] == b})
        if both:
            ds.append(mean(rate(mine, condition=a, task=t) - rate(mine, condition=b, task=t) for t in both))
    if len(ds) < 2:
        return None
    half = T95[min(len(ds) - 1, len(T95)) - 1] * stdev(ds) / math.sqrt(len(ds))
    return mean(ds), mean(ds) - half, mean(ds) + half, len(ds)


def verdict(low: float, high: float) -> str:
    if low > 0:
        return "HumanAI helps more than a notes file"
    if high < 0:
        return "HumanAI does worse than a notes file"
    if high < MARGIN:
        return f"any advantage is under {MARGIN:.0%}: too small to justify HumanAI's upkeep"
    return "the test cannot tell"


def report(rows: list[dict]) -> str:
    tasks = [r for r in rows if r["step"] == "task"]
    mem = [r for r in tasks if r["kind"] in MEMORY_KINDS]
    conds = [c for c in (*CONDITIONS, GIVEN) if any(r["condition"] == c for r in tasks)]
    out = [f"spent ${sum(r['usd'] for r in rows):.2f} on {len(tasks)} tasks and "
           f"{sum(r['step'] == 'session' for r in rows)} past sessions (Claude Code's estimate)", "",
           f"{'condition':<10}{'memory tasks':>14}{'not needed':>12}{'never said':>12}{'$ per task':>12}{'turns':>7}"]
    for c in conds:
        mine = [r for r in tasks if r["condition"] == c]
        m = [r["passed"] for r in mem if r["condition"] == c]
        pct = [f"{x:.0%}" if x is not None else "-" for x in (rate(mine, kind="control"), rate(mine, kind="unknown"))]
        out.append(f"{c:<10}{f'{sum(m)}/{len(m)}':>14}{pct[0]:>12}{pct[1]:>12}"
                   f"{mean(r['usd'] for r in mine):>12.3f}{mean(r['turns'] for r in mine):>7.1f}")
    out += ["", "where memory tasks failed: never saved / saved, not found / found, not used"]
    saved = {(r["project"], r["condition"]): r["saved"] for r in rows if r["step"] == "history"}
    for c in [c for c in conds if c not in ("none", GIVEN)]:
        n = [0, 0, 0]
        for r in mem:
            if r["condition"] == c and not r["passed"]:
                n[2 if r["found"] else 1 if saved.get((r["project"], c), {}).get(r["task"]) else 0] += 1
        out.append(f"{c:<10}{n[0]} / {n[1]} / {n[2]}")
    if given := [r for r in mem if r["condition"] == GIVEN]:
        none = {(r["project"], r["task"]) for r in mem if r["condition"] == "none" and r["passed"]}
        out += ["", "tasks to fix or drop",
                "  fail even with the fact given: " + (", ".join(f"{r['project']}/{r['task']}" for r in given
                                                                  if not r["passed"]) or "none"),
                "  pass without any memory: " + (", ".join(sorted("/".join(x) for x in none)) or "none")]
    if d := difference(rows):
        out += ["", f"HumanAI minus notes file: {d[0]:+.0%} (95% interval {d[1]:+.0%} to {d[2]:+.0%}, {d[3]} projects)",
                f"by the rule: {verdict(d[1], d[2])}"]
        if d[3] < 12:
            out.append("practice run: too few projects to conclude anything; these results are never counted")
    return "\n".join(out)
