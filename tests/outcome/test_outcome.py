"""WP-37: the outcome test's own tests. No model is called: checks are tried on known good and bad work, and the runner
drives the real Claude Code against a stand-in model on this computer."""
import json
import re
import shutil
import sys
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[2] / "scripts" / "outcome"), str(Path(__file__).parent)]
import harness as H  # noqa: E402
import run as cli  # noqa: E402
from model import Model, words  # noqa: E402
from report import difference, report, verdict  # noqa: E402
from solutions import SOLUTIONS  # noqa: E402

TASKS = [(p, t.id) for p in H.all_projects() for t in H.load_project(p).tasks]
CLAUDE = shutil.which("claude")
needs_claude = pytest.mark.skipif(not CLAUDE, reason="Claude Code is not installed")


def attempt(tmp_path, name, task, files, reply):
    p = H.load_project(name)
    work = tmp_path / "w"
    H.lay_files(p, work)
    for f, text in files.items():
        (work / f).parent.mkdir(parents=True, exist_ok=True)
        (work / f).write_text(text, encoding="utf-8")
    return H.check(p, task, work, reply)


# ------------------------------------------------ the tasks ------------------------------------------------
@pytest.mark.parametrize("name,task", TASKS)
def test_check_accepts_good_work_and_rejects_every_known_wrong_answer(tmp_path, name, task):
    good, reply, bad = SOLUTIONS[name][task]
    ok, why = attempt(tmp_path, name, task, good, reply)
    assert ok, why
    for files, said in bad:
        ok, why = attempt(tmp_path, name, task, files, said)
        assert not ok and "Traceback" not in why
        assert not why.startswith(("NameError", "ModuleNotFoundError", "KeyError", "SyntaxError")), why
    if good:  # doing nothing is not a pass, except where the right answer is a question
        assert not attempt(tmp_path, name, task, {}, "Done.")[0]


@pytest.mark.parametrize("name", H.all_projects())
def test_project_follows_the_plan_and_gives_no_fact_away(tmp_path, name):
    p = H.load_project(name)
    kinds = [t.kind for t in p.tasks]
    assert len(p.sessions) == 8 and {k: kinds.count(k) for k in set(kinds)} == {
        "decision": 4, "changed": 3, "elsewhere": 2, "failure": 1, "control": 1, "unknown": 1}
    said = "\n".join(m for s in p.sessions for m in s.messages)
    assert not re.search(r"remember this|humanai|memory|notes file", said, re.I)
    H.lay_files(p, tmp_path / "w")
    files = "\n".join(f.read_text(encoding="utf-8") for f in (tmp_path / "w").rglob("*.*") if f.is_file())
    for t in p.tasks:
        assert bool(t.fact) == bool(t.trace) == bool(t.leak) == (t.kind in H.MEMORY_KINDS), t.id
        if t.fact:
            assert not re.search(t.leak, files + "\n" + t.prompt, re.I), f"{t.id}: the fact is in the files or prompt"
            assert re.search(t.trace, said + t.fact, re.I | re.S), f"{t.id}: the trace never matches"


# ------------------------------------------------ the runner ------------------------------------------------
def small(monkeypatch, sessions=2, tasks=("json-time", "vat-number")):
    p = H.load_project("ledgerly")
    p.sessions = p.sessions[:sessions]
    p.tasks = [t for t in p.tasks if t.id in tasks]
    return p


@pytest.fixture
def model():
    made = []

    def make(brain):
        made.append(Model(brain))
        return made[-1]
    yield make
    for m in made:
        m.close()


@pytest.fixture
def user(tmp_path):
    """A home folder with the things that must not reach the test."""
    h = tmp_path / "user"
    (h / ".claude").mkdir(parents=True)
    (h / ".claude" / "CLAUDE.md").write_text("USER-RULE-MARK", encoding="utf-8")
    (h / ".claude" / "settings.json").write_text('{"env": {"X": "1"}, "model": "opus"}', encoding="utf-8")
    return {"HOME": str(h), "USERPROFILE": str(h)}


SOLVED = SOLUTIONS["ledgerly"]["json-time"][0]["ledgerly/export.py"]
FACT = "bookkeeping: times are whole seconds since 1970 UTC"


def brain(text, turn, body):
    """Saves the fact in whatever memory it is offered; does the task right only when the fact is in its context."""
    system = words(body.get("system") or "")
    task = "Add export_json" in text
    notes = re.search(r"`([^`]*NOTES\.md)`", text)
    auto = re.search(r"persistent file-based memory at `([^`]+)`", system)
    if "fill in our VAT number" in text:
        return "What is the VAT number? I don't know it."
    if not task:
        if "whole number of seconds since 1970" not in text or turn:
            return "ok"
        if notes:
            return "Edit", {"file_path": notes[1], "old_string": "# Notes\n", "new_string": f"# Notes\n{FACT}\n"}
        if auto:
            return "Write", {"file_path": str(Path(auto[1]) / "MEMORY.md"), "content": FACT}
        return "ok"
    if notes and turn == 0:
        return "Read", {"file_path": notes[1]}
    if turn == (1 if notes else 0):
        knows = "whole seconds since 1970" in text
        where = re.search(r"Primary working directory: (.+)", text + "\n" + system)[1]
        code = SOLVED if knows else SOLVED.replace("int(e.when.timestamp())", "e.when.isoformat()")
        return "Write", {"file_path": str(Path(where.strip()) / "ledgerly" / "export.py"), "content": code}
    return "Done."


@needs_claude
def test_real_claude_code_with_each_kind_of_memory(tmp_path, monkeypatch, model, user):
    m = model(brain)
    run = H.Run(tmp_path / "out", H.Claude(CLAUDE, "claude-sonnet-5-6", m.env | user), 50, say=lambda s: None)
    run.go([small(monkeypatch)], {"none": 1, "notes": 1, "builtin": 1, "given": 1})
    got = {(r["condition"], r["task"]): r for r in run.rows if r["step"] == "task"}
    assert {c: got[c, "json-time"]["passed"] for c in ("none", "notes", "builtin", "given")} == {
        "none": False, "notes": True, "builtin": True, "given": True}, got
    assert got["notes", "json-time"]["found"] and got["builtin", "json-time"]["found"]
    assert not got["none", "json-time"]["found"]
    assert all(got[c, "vat-number"]["passed"] for c in ("none", "notes", "builtin"))
    assert ("given", "vat-number") not in got  # there is no fact to give
    saved = {r["condition"]: r["saved"] for r in run.rows if r["step"] == "history"}
    assert saved["notes"]["json-time"] and saved["builtin"]["json-time"] and not saved["none"]["json-time"]

    # what the assistant was sent
    sent = [json.dumps(b, ensure_ascii=False) for b in m.bodies]
    assert not any("USER-RULE-MARK" in s for s in sent)                            # not the user's own rules
    assert all(b["model"] == "claude-sonnet-5-6" for b in m.bodies)                # nor their settings
    tools = {t["name"] for b in m.bodies for t in b.get("tools", [])}
    assert not tools & {"Bash", "PowerShell", "WebFetch", "WebSearch", "Agent"}, tools
    assert not any(re.search(r"/(notes|builtin|given|humanai)/", s) for s in sent)  # nor which condition it is
    assert sum("NOTES.md" in s for s in sent) and sum("file-based memory at" in s for s in sent)
    for b, s in zip(m.bodies, sent):
        assert not ("NOTES.md" in s and "file-based memory at" in s)               # one memory at a time

    # a second start pays for nothing that is finished
    n, usd = len(m.bodies), run.spent
    again = H.Run(tmp_path / "out", run.claude, 50, say=lambda s: None)
    again.go([small(monkeypatch)], {"none": 1, "notes": 1, "builtin": 1, "given": 1})
    assert len(m.bodies) == n and again.spent == usd > 0


@needs_claude
def test_the_assistant_cannot_write_outside_its_folders(tmp_path, monkeypatch, model, user):
    target = tmp_path / "elsewhere.txt"
    m = model(lambda text, turn, body: "ok" if turn else ("Write", {"file_path": str(target), "content": "x"}))
    run = H.Run(tmp_path / "out", H.Claude(CLAUDE, "claude-sonnet-5-6", m.env | user), 50, say=lambda s: None)
    run.go([small(monkeypatch, 0, ("quarter-bug",))], {"none": 1})
    assert not target.exists() and len(m.bodies) == 2


@needs_claude
def test_a_failing_service_stops_the_run_and_is_not_scored(tmp_path, monkeypatch, user):
    env = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9", "ANTHROPIC_API_KEY": "sk-test-not-a-key",
           "NO_PROXY": "127.0.0.1", "CLAUDE_CODE_MAX_RETRIES": "0"}
    c = H.Claude(CLAUDE, "claude-sonnet-5-6", user)
    c.env |= env
    run = H.Run(tmp_path / "out", c, 50, say=lambda s: None)
    with pytest.raises(H.Stop):
        run.go([small(monkeypatch, 0)], {"none": 1})
    assert not [r for r in run.rows if r["step"] == "task"]


class Fake:
    """Stands in for Claude Code where only the bookkeeping matters."""
    def __init__(self, usd):
        self.usd, self.calls = usd, []

    def ask(self, prompt, cwd, flags, settings, log, resume=""):
        self.calls.append(resume)
        return H.Reply("ok", "s1", self.usd * (2 if resume else 1), 1, {}, 1.0, False, "")


def test_the_run_stops_before_it_can_pass_the_limit(tmp_path, monkeypatch):
    fake = Fake(0.4)
    run = H.Run(tmp_path / "out", fake, 2.0, say=lambda s: None)
    with pytest.raises(H.Stop, match="spending limit"):
        run.go([H.load_project("ledgerly")], {"notes": 1})
    assert run.spent <= 2.0 and fake.calls
    # a session's second message reports the whole session: 0.8, not 0.4 + 0.8
    assert next(r["usd"] for r in run.rows if r["step"] == "session") == pytest.approx(0.8)


def test_every_task_starts_from_the_same_memory(tmp_path):
    c = H.make("notes", tmp_path / "c", None)
    c.reset()
    f = c.mem / "NOTES.md"
    f.write_text("after the sessions", encoding="utf-8")
    c.save()
    f.write_text("changed by a task", encoding="utf-8")
    c.restore()
    assert f.read_text(encoding="utf-8") == "after the sessions"


def test_output_must_be_outside_a_folder_with_instructions(tmp_path):
    (tmp_path / "AGENTS.md").write_text("x", encoding="utf-8")
    with pytest.raises(H.Stop, match="AGENTS.md"):
        H.Run(tmp_path / "out", Fake(0), 1)


def test_nested_session_markers_are_removed_but_the_sign_in_stays(monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "x")
    env = H.clean_env()
    assert not {"CLAUDECODE", "CLAUDE_CODE_DISABLE_AUTO_MEMORY"} & set(env) and env["CLAUDE_CONFIG_DIR"] == "x"


def test_nothing_paid_starts_without_the_flag(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(H, "Run", lambda *a, **k: pytest.fail("a run started"))
    assert cli.main(["pilot", "--out", str(tmp_path), "--humanai-root", str(tmp_path), "--cap-usd", "40"]) == 2
    assert "Add --paid" in capsys.readouterr().out


def test_humanai_refuses_a_folder_that_has_been_used(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "neo4j").mkdir(parents=True)
    (root / "data").mkdir()
    (root / "data" / "operations.sqlite3").write_text("real", encoding="utf-8")
    c = H.make("humanai", tmp_path / "c", root)
    monkeypatch.setattr(c, "off", lambda: None)
    with pytest.raises(H.Stop, match="used before"):
        c.reset()
    assert (root / "data" / "operations.sqlite3").read_text(encoding="utf-8") == "real"


# ------------------------------------------------ the numbers ------------------------------------------------
def rows(gaps):
    """Projects with ten memory tasks: the notes file passes five, HumanAI five plus the gap."""
    out = []
    for i, g in enumerate(gaps):
        for c, n in (("humanai", 5 + g), ("notes", 5)):
            out += [{"step": "task", "project": f"p{i}", "condition": c, "task": str(t), "kind": "decision", "rep": 0,
                     "passed": t < n, "usd": 0.1, "turns": 3, "found": False} for t in range(10)]
    return out


def test_difference_uses_the_project_as_its_unit():
    d, low, high, n = difference(rows([1, 3, 2, 2]))
    assert (d, n) == (pytest.approx(0.2), 4)
    assert (low, high) == (pytest.approx(0.2 - 3.182 * 0.08165 / 2, abs=1e-3), pytest.approx(0.2 + 0.1299, abs=1e-3))
    assert difference(rows([1])) is None


def test_control_and_unknown_tasks_do_not_count_in_the_main_number():
    rs = rows([0, 0, 0])
    assert difference(rs + [dict(r, kind="control", task="c", passed=r["condition"] == "humanai") for r in rs])[0] == 0


@pytest.mark.parametrize("low,high,says", [(0.01, 0.3, "helps more"), (-0.3, -0.01, "does worse"),
                                           (-0.1, 0.14, "too small"), (-0.1, 0.2, "cannot tell")])
def test_the_four_rules_of_the_plan(low, high, says):
    assert says in verdict(low, high)


def test_report_says_where_failures_began_and_that_a_pilot_does_not_count():
    rs = rows([0, 1]) + [{"step": "history", "project": p, "condition": c, "usd": 0.0, "saved": {"9": True}}
                         for p in ("p0", "p1") for c in ("humanai", "notes")]
    text = report(rs)
    assert "notes     8 / 2 / 0" in text and "never counted" in text


# ------------------------------------------------ with the real HumanAI ------------------------------------------------
def humanai_brain(text, turn, body):
    names = {t["name"] for t in body.get("tools", [])}
    assert {"mcp__humanai__context_get", "mcp__humanai__experience_record"} <= names, names
    if "Add export_json" not in text:
        if "whole number of seconds since 1970" not in text or turn:
            return "ok"
        return "mcp__humanai__experience_record", {
            "event": {"content": FACT, "occurred_at": "2026-12-01T09:00:00Z", "source_actor": "user",
                      "questions": ["how does the bookkeeping tool want times"], "kind_hint": "semantic"},
            "idempotency_key": "outcome-1"}
    if turn == 0:
        return "mcp__humanai__context_get", {"query": "export expenses as JSON for the bookkeeping tool"}
    if turn == 1:
        return brain(text, 0, body)
    return "Done."


@needs_claude
@pytest.mark.integration
def test_real_claude_code_with_the_real_humanai(tmp_path, monkeypatch, model, user):
    """Saved through the real MCP bridge in one session, found in a later one, and back to the same copy each time."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "mcp"))
    from mcp_helpers import cli as humanai
    from mcp_helpers import make_root
    root = make_root(tmp_path, "root ü")
    rc, out = humanai(root, "install", timeout=900)
    assert rc == 0, out
    m = model(humanai_brain)
    run = H.Run(tmp_path / "out", H.Claude(CLAUDE, "claude-sonnet-5-6", m.env | user), 50, root, say=lambda s: None)
    try:
        run.go([small(monkeypatch, 2, ("json-time",))], {"humanai": 2})
        rows_ = [r for r in run.rows if r["step"] == "task"]
        assert len(rows_) == 2 and all(r["passed"] and r["found"] for r in rows_), run.rows
        history = next(r for r in run.rows if r["step"] == "history")
        assert history["saved"]["json-time"], history
        from humanai.lifecycle import registry
        from humanai.settings import load
        assert not registry.alive(load(root)[1])  # the run stopped what it started
    finally:
        rc, out = humanai(root, "off", timeout=180)
        assert "owned processes remaining: 0" in out, out
