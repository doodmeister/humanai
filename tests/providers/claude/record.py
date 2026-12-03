"""Records real Claude Code streams for the replay tests (live: needs the installed, authenticated `claude`).

    uv run python tests/providers/claude/record.py

Each fixture is the CLI's NDJSON stdout as the SDK read it, one message per line, minus the CLI's answers to the
SDK's own control requests (the replay synthesizes the `initialize` answer). The user's home directory is replaced
by a placeholder; nothing else is changed.
"""
import json
import sys
import tempfile
from pathlib import Path

from humanai.providers.base import RunSpec, Store
from humanai.providers.claude import ClaudeAdapter, _Transport
from humanai.settings import load

OUT = Path(__file__).with_name("streams")
HOME = str(Path.home())


def sanitize(line: str) -> str:
    for h in (json.dumps(HOME)[1:-1], HOME, HOME.replace("\\", "/")):
        line = line.replace(h, "C:\\\\Users\\\\user" if "\\\\" in h else "C:/Users/user")
    return line.replace(Path.home().name, "user")  # also inside Claude Code's encoded project directory names


def record(name: str, spec: RunSpec) -> None:
    lines: list[str] = []

    class Rec(_Transport):
        async def _read_messages_impl(self):
            async for d in super()._read_messages_impl():
                if d.get("type") != "control_response":
                    lines.append(sanitize(json.dumps(d, ensure_ascii=False)))
                yield d

    root = Path(tempfile.mkdtemp())
    s, layout = load(root)
    ad = ClaudeAdapter(s, layout, Store(":memory:"))
    ad.transport_factory = lambda **kw: Rec(layout=layout, job=_job(), **kw)
    work = root / "repo"
    work.mkdir()
    spec.cwd, spec.roots = (str(work), (str(work),)) if spec.kind == "execution" else (None, ())
    r = ad.run(spec)
    OUT.mkdir(exist_ok=True)
    (OUT / f"{name}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(name, r.state.value, len(lines), "lines", r.error or "")


def _job():
    from humanai.lifecycle.procs import ChildJob
    return ChildJob()


if __name__ == "__main__":
    which = set(sys.argv[1:])
    jobs = {
        "reasoning": RunSpec(kind="reasoning", prompt="What is 2+3? Reply with the digit only."),
        "execution": RunSpec(kind="execution", prompt="Create a file named hello.txt containing the word hi, then "
                             "read it back with your Read tool. Do not run shell commands.",
                             allowed_tools=("Write", "Read"), model="haiku"),
        "approval": RunSpec(kind="execution", prompt="Run the shell command `dir` once with your shell tool.",
                            allowed_tools=("Read",), model="haiku", task_id="t"),
        "max_turns": RunSpec(kind="execution", prompt="Use your Write tool to create a.txt, then (in a separate later step) "
                             "use it again to create b.txt; each contains x. Never use a shell.",
                             allowed_tools=("Write",), model="haiku", max_turns=1),
    }
    for n, sp in jobs.items():
        if not which or n in which:
            record(n, sp)
