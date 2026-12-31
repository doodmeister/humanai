"""Run the outcome test (docs: scripts/outcome/README.md).

  uv run python scripts/outcome/run.py list
  uv run python scripts/outcome/run.py pilot --out DIR --humanai-root DIR --cap-usd 40 --paid
  uv run python scripts/outcome/run.py report --out DIR
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as H  # noqa: E402
from report import report  # noqa: E402

PILOT = {c: 1 for c in (*H.CONDITIONS, H.GIVEN)}


def sessions(projects: list[H.Project], reps: dict[str, int]) -> tuple[int, int]:
    past = sum(len(p.sessions) for p in projects) * sum(c not in ("none", H.GIVEN) for c in reps)
    tasks = sum(n * sum(c != H.GIVEN or bool(t.fact) for t in p.tasks) for p in projects for c, n in reps.items())
    return past, tasks


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="projects, tasks and the number of sessions of a pilot; calls nothing")
    r = sub.add_parser("report", help="results of a run; calls nothing")
    r.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("pilot", help="practice projects, every condition, one run each. PAID model calls")
    p.add_argument("--out", type=Path, required=True, help="folder for this run, outside any project")
    p.add_argument("--humanai-root", type=Path, required=True, help="a separate, freshly installed HumanAI folder")
    p.add_argument("--cap-usd", type=float, required=True, help="stop before the total can pass this")
    p.add_argument("--model", default="claude-sonnet-5-6")
    p.add_argument("--claude", default=shutil.which("claude"), help="path of the claude executable")
    p.add_argument("--projects", nargs="*", default=H.all_projects())
    p.add_argument("--paid", action="store_true", help="confirm that the runs cost money or plan usage")
    a = ap.parse_args(argv)

    if a.cmd == "report":
        print(report([json.loads(x) for x in (a.out / "results.jsonl").read_text(encoding="utf-8").splitlines()]))
        return 0
    projects = [H.load_project(n) for n in (a.projects if a.cmd == "pilot" else H.all_projects())]
    past, tasks = sessions(projects, PILOT)
    if a.cmd == "list":
        for q in projects:
            print(f"{q.name}: {len(q.sessions)} past sessions")
            for t in q.tasks:
                print(f"  {t.id:<24}{t.kind:<11}{t.prompt.splitlines()[0][:90]}")
        print(f"pilot: {past} past sessions + {tasks} tasks = {past + tasks} sessions")
        return 0
    if not a.paid:
        print(f"This would run {past + tasks} paid Claude sessions (at most ${a.cap_usd:.2f}). Add --paid to start.")
        return 2
    if not a.claude:
        print("claude was not found; pass --claude PATH")
        return 2
    try:
        run = H.Run(a.out.resolve(), H.Claude(a.claude, a.model), a.cap_usd, a.humanai_root.resolve())
        run.go(projects, PILOT)
    except H.Stop as e:
        print(f"stopped: {e}\nFinished steps are kept; the same command goes on from here.")
        return 1
    print(report(run.rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
