"""Regenerate the recorded App Server streams in `streams/` from the real Codex runtime (costs a few cents).

    uv run python tests/providers/codex/record.py

Each run goes through the real adapter; the runtime's stdout lines are saved as they arrived, except: the operator's
home directory is replaced by a placeholder, the `config/read` answer (the operator's whole configuration) is replaced
by a minimal one naming one MCP server (the server status list likewise), and moderation, account, rate-limit and remote-control notifications
(bulky, or naming the machine/account; unused) are dropped.
"""
import json
import re
import sys
import tempfile
from pathlib import Path

from humanai.providers.base import RunSpec, Store
from humanai.providers.codex import CodexAdapter, diagnose
from humanai.settings import load

OUT = Path(__file__).with_name("streams")
HOME = str(Path.home())
CONFIG = {"config": {"mcp_servers": {"operator_server": {"command": "operator-tool"}}}, "origins": {}}
DROP = {"turn/moderationMetadata", "remoteControl/status/changed", "account/updated", "account/rateLimits/updated"}


class Tee:
    def __init__(self, f, lines):
        self.f, self.lines = f, lines

    def readline(self):
        line = self.f.readline()
        if line:
            self.lines.append(line)
        return line

    def __iter__(self):
        return iter(self.f)

    def close(self):
        self.f.close()


class Recording(CodexAdapter):
    lines: list[str]

    def _client(self, spec, cwd, handler, job):
        c = super()._client(spec, cwd, handler, job)
        start_reader, rec = c._start_reader_thread, self

        def tee_then_read():  # before the reader thread takes its first line (the initialize answer)
            c._proc.stdout = Tee(c._proc.stdout, rec.lines)
            start_reader()
        c._start_reader_thread = tee_then_read
        return c


def clean(lines: list[str]) -> str:
    out = []
    for line in lines:
        d = json.loads(line)
        if d.get("method") in DROP:
            continue
        if "result" in d and isinstance(d["result"], dict) and "origins" in d["result"]:
            d["result"] = CONFIG
        if "result" in d and isinstance(d["result"], dict) and isinstance(d["result"].get("data"), list):
            d["result"]["data"] = [{**x, "name": "operator_server"} for x in d["result"]["data"][:1]]  # as CONFIG
        s = json.dumps(d, ensure_ascii=False)
        for form in (json.dumps(HOME)[1:-1], HOME, HOME.replace("\\", "/")):
            s = s.replace(form, json.dumps("C:\\Users\\user")[1:-1] if form != HOME.replace("\\", "/") else
                          "C:/Users/user")
        out.append(s + "\n")
    return "".join(out)


def record(name: str, spec: RunSpec, s, layout) -> None:
    store = Store(":memory:")
    ad = Recording(s, layout, store)
    ad.lines = []
    r = ad.run(spec)
    print(name, r.state.value, r.error, repr(r.text[:80]), r.usage, [e.type.value for e in r.events][-4:])
    (OUT / f"{name}.jsonl").write_text(clean(ad.lines), encoding="utf-8")


def main():
    s, _ = load()
    dg = diagnose(s)
    if not dg.available:
        sys.exit(f"codex unavailable: {dg.detail}")
    OUT.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="codex-record-"))
    s, layout = load(root / "root")
    record("reasoning", RunSpec(kind="reasoning", prompt="Reply with the single word OK."), s, layout)
    work = root / "work"
    work.mkdir()
    record("execution", RunSpec(kind="execution", prompt="Create a file named hello.txt in the current directory "
                                "containing exactly the text: hello codex. Do not run any commands.", cwd=str(work),
                                roots=(str(work),), allowed_tools=("read", "edit"), task_id="t"), s, layout)
    record("approval", RunSpec(kind="execution", prompt="Run the shell command `python -c \"print(12345)\"` and tell "
                               "me its output.", cwd=str(work), roots=(str(work),), allowed_tools=("read", "edit"),
                               task_id="t"), s, layout)
    assert not re.search(re.escape(Path.home().name), "".join(p.read_text(encoding="utf-8") for p in
                                                             OUT.glob("*.jsonl")), re.I), "home path left in streams"


if __name__ == "__main__":
    main()
