"""WP-07 unit tests: idle decision and drain under a controlled clock; profiles, tokens and scope narrowing."""
import pytest

from humanai.auth import ProfileStore, ScopeDenied, narrow
from humanai.contracts import ClientKind, Scope
from humanai.daemon import IdleTracker, Work
from humanai.lifecycle import secrets
from humanai.settings import load

pytestmark = pytest.mark.unit


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


def test_idle_stops_only_after_window_with_every_hold_clear():
    clock = Clock()
    holds = {"task running": lambda: None, "approval waiting": lambda: None, "outbox backlog": lambda: None,
             "commitment due": lambda: None}
    idle = IdleTracker(60, clock)
    assert idle.decide(holds)[0] is False  # window not elapsed
    clock.t += 59
    assert idle.decide(holds)[0] is False
    clock.t += 2
    assert idle.decide(holds) == (True, [])
    idle.touch()  # an authenticated client request resets the window
    assert idle.decide(holds)[0] is False
    clock.t += 61
    for name in holds:  # each hold alone keeps the stack up, and is named
        held = dict(holds, **{name: lambda: "yes"})
        stop, why = idle.decide(held)
        assert stop is False and why == [f"{name}: yes"]
    broken = dict(holds, ledger=lambda: 1 / 0)  # an unevaluable hold holds
    stop, why = idle.decide(broken)
    assert stop is False and "ZeroDivisionError" in why[0]
    assert idle.decide(holds) == (True, [])
    assert IdleTracker(0, clock).decide({})[0] is False  # 0 = disabled


def test_background_work_is_not_activity():
    """Status calls and background passes never touch the tracker; only the in-flight hold sees them."""
    clock = Clock()
    idle, work = IdleTracker(10, clock), Work(clock, clock.sleep)
    holds = {"in-flight work": lambda: ", ".join(w.kind for w in work.active()) or None}
    clock.t += 11
    with work.track("background", "projection"):
        assert idle.decide(holds) == (False, ["in-flight work: background"])
    assert idle.decide(holds) == (True, [])  # finished background work did not reset the window


def test_drain_records_unfinished_work_as_interrupted():
    clock = Clock()
    work = Work(clock, clock.sleep)
    with work.track("experience_record", "fast"):
        pass
    cm = work.track("reindex", "slow")
    cm.__enter__()  # still running at shutdown
    left = work.drain(deadline=clock() + 5)
    assert [w.kind for w in left] == ["reindex"] and clock.t >= 1005
    assert work.completed == 1
    cm.__exit__(None, None, None)
    assert work.drain(deadline=clock() + 5) == []


@pytest.fixture
def store(tmp_path):
    s, layout = load(tmp_path / "root ü 漢")
    layout.ensure()
    return ProfileStore(s, layout)


def test_profiles_keep_only_token_hashes_and_user_only_files(store):
    p, path = store.create(ClientKind.codex, "proj-a", [Scope.project, Scope.session], ["companion"])
    token = store.read_token(str(p.profile_id))
    assert token and path.exists()
    assert token not in store.layout.profiles_file.read_text(encoding="utf-8")
    assert secrets.user_only(path)[0] and secrets.user_only(store.layout.profiles_file)[0]
    assert store.authenticate(token) == p


def test_revoked_missing_unknown_tokens_are_unauthenticated(store):
    p, _ = store.create(ClientKind.claude_code, "proj-a", [Scope.project], ["companion"])
    token = store.read_token(str(p.profile_id))
    other, _ = store.create(ClientKind.codex, "proj-b", [Scope.project], ["companion"])
    assert store.authenticate(None) is None and store.authenticate("") is None
    assert store.authenticate(token + "x") is None
    store.revoke(str(p.profile_id))
    assert store.authenticate(token) is None
    assert not store.token_file(p.profile_id).exists()
    assert store.authenticate(store.read_token(str(other.profile_id))).namespace == "proj-b"  # others unaffected


def test_scope_arguments_only_narrow(store):
    p, _ = store.create(ClientKind.codex, "proj-a", [Scope.project, Scope.session], ["companion"])
    assert narrow(p, None) == [Scope.project, Scope.session]
    assert narrow(p, Scope.session) == [Scope.session]
    with pytest.raises(ScopeDenied):
        narrow(p, Scope.user)


def test_cli_profile_is_created_once(store):
    a = store.cli_profile()
    assert store.cli_profile() == a
    assert "operator" in a.roles and set(a.allowed_scopes) == set(Scope)


# ---------- diagnostic log (WP-29) ----------

NOTE = "zebra-note: the user's bank PIN hint is a blue bicycle"


@pytest.fixture
def dlog():
    """The daemon's log setup on a string stream, with everything it changes put back."""
    import io
    import logging
    import sys
    import threading

    from humanai.daemon import logs
    names = [None, *logs.OWN]
    before = [(logging.getLogger(n), logging.getLogger(n).level, list(logging.getLogger(n).handlers)) for n in names]
    hooks, clock, out = (sys.excepthook, threading.excepthook), Clock(), io.StringIO()
    logs.setup(60, stream=out, clock=clock)
    yield out, clock
    sys.excepthook, threading.excepthook = hooks
    for lg, level, handlers in before:
        lg.setLevel(level)
        lg.handlers[:] = handlers


def _fail(e: Exception, cause: Exception | None = None, text: str = "work failed"):
    import logging
    try:
        raise e from cause
    except Exception:
        logging.getLogger("humanai.test").exception(text)


def test_log_names_the_error_and_where_it_happened_without_note_text(dlog):
    out, _ = dlog
    _fail(ValueError(f"cannot embed {NOTE!r}"), cause=RuntimeError(NOTE))
    got = out.getvalue()
    assert "work failed" in got and "ValueError" in got and "RuntimeError" in got and "in _fail" in got, got
    assert "zebra" not in got and "message withheld" in got, got


@pytest.mark.parametrize("e", [PermissionError(13, "Access is denied", "C:/data/vector"),
                               AttributeError("'NoneType' object has no attribute 'embed'")])
def test_log_keeps_messages_that_cannot_hold_note_text(dlog, e):
    _fail(e)
    assert str(e) in dlog[0].getvalue()


def test_log_withholds_other_libraries_text(dlog):
    import logging
    logging.getLogger("some_sdk.client").warning("sending prompt: %s", NOTE)
    got = dlog[0].getvalue()
    assert "some_sdk.client" in got and "zebra" not in got, got


def test_a_repeating_error_is_written_once_per_window_with_its_count(dlog):
    out, clock = dlog
    for _ in range(5):
        _fail(ValueError("x"))
        clock.t += 10
    assert out.getvalue().count("work failed") == 1
    _fail(KeyError("y"))  # another error is not a repeat
    assert out.getvalue().count("work failed") == 2
    clock.t += 60
    _fail(ValueError("x"))
    assert out.getvalue().count("work failed") == 3 and "repeated 4 times" in out.getvalue(), out.getvalue()


def test_an_error_that_ends_a_worker_thread_is_logged(dlog):
    import threading

    def work():
        raise ValueError(NOTE)
    th = threading.Thread(target=work, name="bg-1234")
    th.start()
    th.join()
    got = dlog[0].getvalue()
    assert "bg-1234" in got and "ValueError" in got and "in work" in got and "zebra" not in got, got


@pytest.mark.parametrize("part", ["background_pass", "purge_pass", "goals", "provider_tick", "scheduler"])
def test_every_background_step_that_fails_reaches_the_log(dlog, tmp_path, monkeypatch, part):
    import asyncio
    from types import SimpleNamespace

    from humanai.daemon import Daemon
    s, layout = load(tmp_path / "root")
    d = Daemon(s.model_copy(update={"daemon": s.daemon.model_copy(update={"tick_seconds": 0})}), layout)

    def boom(*a):
        raise ValueError(NOTE)

    def fine(*a):
        return None
    d.goals, d.scheduler = SimpleNamespace(tick=fine, last={}), SimpleNamespace(tick=fine, last_check={})
    d.retention = SimpleNamespace(state=dict)
    monkeypatch.setattr(d, "background_pass", boom if part == "background_pass" else fine)
    monkeypatch.setattr(d, "purge_pass", boom if part == "purge_pass" else fine)
    monkeypatch.setattr(d, "provider_tick", boom if part == "provider_tick" else fine)
    if part in ("goals", "scheduler"):
        getattr(d, part).tick = boom
    monkeypatch.setattr(d.idle, "decide", lambda holds: (True, []))  # one round, then stop
    asyncio.run(d.background_loop())
    got = dlog[0].getvalue()
    assert "ValueError" in got and "in boom" in got and "zebra" not in got, got


# ---------- WP-33: clearing deleted text ----------

class FakeStores:
    """Stands in for graph, index and ledger; `calls` is the order of work."""
    def __init__(self, removed: str | None):
        self.removed, self.calls, self.broken = removed, [], False

    def last_text_removal(self):
        return self.removed

    def purge(self):
        self.calls.append("index")

    def drop_wal(self):
        self.calls.append("ledger")

    def scrub(self, filler_bytes, settle_seconds):
        self.calls.append("graph")
        if self.broken:
            raise RuntimeError("disk full")


def test_a_purge_runs_once_per_removal_and_a_failed_one_stays_due(tmp_path):
    from humanai.purge import Purge
    s, layout = load(tmp_path / "root")
    layout.data.mkdir(parents=True, exist_ok=True)
    st = FakeStores(None)
    p = Purge(s, layout, st, st, lambda: st)
    assert p.run() is None and st.calls == [] and p.status() == {"last": None, "pending_since": None, "error": None, "complete": True}
    st.removed, st.broken = "2026-12-01T00:00:00+00:00", True
    with pytest.raises(RuntimeError):
        p.run()
    assert p.status() == {"last": None, "pending_since": st.removed, "error": "RuntimeError: disk full",
                          "complete": True}
    st.broken = False
    done = p.run()
    assert st.calls == ["index", "ledger", "graph"] * 2 and done["started_at"] > st.removed
    assert p.status() == {"last": done["started_at"], "pending_since": None, "error": None, "complete": True}
    assert p.run() is None
    f = layout.purge_file
    f.write_text(f.read_text(encoding="utf-8").replace('"method": 2', '"method": 1'), encoding="utf-8")
    assert p.run() is not None and p.run() is None  # WP-34: an older method cleared less, so once more
    f.write_text(f.read_text(encoding="utf-8").replace(p.last(), "2026-11-01T00:00:00+00:00"), encoding="utf-8")
    assert Purge(s, layout, st, st, lambda: st).run() is not None  # deleted since the last one, seen after a restart


def test_the_filler_covers_all_free_blocks_of_the_text_store(tmp_path):
    from humanai.lifecycle import neo4j
    from humanai.purge import Purge
    s, layout = load(tmp_path / "root")
    p = Purge(s, layout, None, None, lambda: None)
    mb, margin = 2**20, s.purge.filler_margin_kb * 2**10
    lo, hi = s.purge.filler_min_mb * mb, s.purge.filler_max_mb * mb
    assert p.filler_bytes() == (lo, True)  # no store yet: nothing in it
    f = neo4j.resolve_paths(s, layout).data / "databases" / "neo4j" / "neostore.propertystore.db.strings"
    f.parent.mkdir(parents=True)
    used, free = b"\x90" + b"x" * 127, b"\x80" + b"x" * 127  # only the in-use bit tells them apart
    f.write_bytes(used * 100 + free * 10)
    assert p.filler_bytes() == (lo, True)
    f.write_bytes((used + free) * (8 * mb // 128))
    assert p.filler_bytes() == (8 * mb + margin, True)
    with open(f, "wb") as out:
        out.truncate(hi + mb)  # more free space than one purge may fill: said, not hidden
    assert p.filler_bytes() == (hi, False)


def test_a_purge_waits_until_the_removal_is_in_the_store_files(tmp_path):
    """The free space is measured in the file, which a checkpoint brings up to date."""
    from datetime import datetime, timedelta, timezone

    from humanai.purge import Purge
    s, layout = load(tmp_path / "root")
    layout.data.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    st = FakeStores((now - timedelta(seconds=s.purge.min_age_seconds - 30)).isoformat())
    p = Purge(s, layout, st, st, lambda: st)
    assert p.run() is None and p.status()["pending_since"] == st.removed
    st.removed = (now - timedelta(seconds=s.purge.min_age_seconds + 30)).isoformat()
    assert p.run() is not None


def test_a_cleared_preview_leaves_the_ledger_files(tmp_path):
    from humanai.ledger import Ledger
    led = Ledger(tmp_path / "ops.sqlite3")
    mark = "ZEBRAMARK" * 40
    led.db.execute("CREATE TABLE probe(x TEXT)")
    led.db.execute("INSERT INTO probe VALUES(?)", (mark,))
    led.drop_wal()
    led.db.execute("UPDATE probe SET x = NULL")

    def left():
        return [f.name for f in tmp_path.iterdir() if b"ZEBRAMARK" in f.read_bytes()]
    assert left(), "the text is already gone: this test proves nothing"
    led.drop_wal()
    assert left() == []
    led.close()
