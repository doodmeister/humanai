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
