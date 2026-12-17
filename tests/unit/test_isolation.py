"""Run isolation: one run at a time per scratch table; a run that loses the lease stops and touches nothing."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from backstep.cases import load_cases, parse_case
from backstep.config import Settings
from backstep.errors import InvalidValueError, LockHeldError, LockLostError, ResetError, SafetyError
from backstep.lock import LOCK_KEY, DynamoLease
from backstep.runner import run_check
from backstep.sink import LocalSink
from backstep.state import wipe_scratch_table
from backstep.typed import item_from_plain
from tests.conftest import ROOT, Env, version

IDS = {"c01_attribute_dropped", "c02_unknown_enum_overwritten", "c10_no_effect"}


def go(env: Env, tmp_path: Path, run_id: str, invoker=None, cases=None):
    return run_check(
        settings=env.settings, store=env.store, invoker=invoker or env.invoker(), lease=env.lease(run_id),
        cases=cases or load_cases(ROOT / "cases/orders", IDS), old=version("1"), new=version("3"), run_id=run_id,
        sink=LocalSink(tmp_path), environment=env.environment, sleep=lambda _s: None,
    )


# ---- the lease itself (moto: real conditional writes)
@pytest.fixture
def moto_env(env: Env) -> Env:
    if env.kind != "moto":
        pytest.skip("needs real conditional-write semantics")
    return env


def lease(env: Env, run_id: str, now: float) -> DynamoLease:
    return DynamoLease(env.client, env.settings, run_id, clock=lambda: now)


def test_second_run_is_refused_while_the_first_holds_the_lease(moto_env: Env) -> None:
    a = lease(moto_env, "run-a", 1000)
    a.acquire()
    with pytest.raises(LockHeldError, match="run-a"):
        lease(moto_env, "run-b", 1001).acquire()
    assert a.release() is True
    lease(moto_env, "run-b", 1002).acquire()


def test_takeover_only_after_expiry_plus_skew(moto_env: Env) -> None:
    s = moto_env.settings
    a = lease(moto_env, "run-a", 1000)
    a.acquire()
    expiry = 1000 + s.lease_seconds
    with pytest.raises(LockHeldError):
        lease(moto_env, "run-b", expiry + s.lease_skew_seconds - 1).acquire()
    b = lease(moto_env, "run-b", expiry + s.lease_skew_seconds + 1)
    b.acquire()
    with pytest.raises(LockLostError):
        a.renew()  # the old owner finds out
    assert a.release() is False and moto_env.items()[LOCK_KEY]["owner"]["S"] == "run-b", "a stale owner must not delete the new owner's lease"


def test_renew_extends_the_lease(moto_env: Env) -> None:
    s = moto_env.settings
    a = lease(moto_env, "run-a", 1000)
    a.acquire()
    DynamoLease(moto_env.client, s, "run-a")  # unused handle: renew uses the token of `a`
    a._clock = lambda: 1000 + s.lease_seconds - 5  # type: ignore[method-assign]
    a.renew()
    with pytest.raises(LockHeldError):
        lease(moto_env, "run-b", 1000 + s.lease_seconds + 20).acquire()


def test_lease_item_is_invisible_to_the_stray_guard_and_cannot_be_written_as_state(moto_env: Env) -> None:
    lease(moto_env, "run-a", 1000).acquire()
    assert moto_env.store.leftovers() == []
    with pytest.raises(ResetError):
        moto_env.store.reset({LOCK_KEY: item_from_plain({"pk": LOCK_KEY})})
    with pytest.raises(InvalidValueError, match="reserved"):
        parse_case({"id": "x", "seeds": [{"pk": "__backstep_lock__"}], "new_event": {"a": 1}, "old_event": {"a": 1}})


def test_wipe_refuses_a_live_lease_unless_forced(moto_env: Env) -> None:
    lease(moto_env, "run-a", 1000).acquire()
    with pytest.raises(SafetyError, match="holds the table lease"):
        wipe_scratch_table(moto_env.client, moto_env.settings, now=1001)
    assert wipe_scratch_table(moto_env.client, moto_env.settings, now=1001, force_lease=True) == 1
    lease(moto_env, "run-a", 1000).acquire()
    assert wipe_scratch_table(moto_env.client, moto_env.settings, now=10**6) == 1  # expired lease: safe to wipe


def test_lease_must_outlive_the_function_timeout() -> None:
    with pytest.raises(SafetyError, match="lease_seconds"):
        Settings("t", "scratch", "arn:aws:dynamodb:us-east-1:1:table/scratch", "b", lease_seconds=20)


# ---- whole runs
def test_two_simultaneous_runs_cannot_both_use_the_table(env: Env, tmp_path: Path) -> None:
    for round_number in range(5):
        barrier = threading.Barrier(2)
        outcomes: dict[str, object] = {}

        def worker(name: str, barrier=barrier, outcomes=outcomes, round_number=round_number) -> None:
            barrier.wait()
            try:
                outcomes[name] = go(env, tmp_path / f"{round_number}-{name}", f"race-{round_number}-{name}")
            except LockHeldError as exc:
                outcomes[name] = exc

        threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        winners = [v for v in outcomes.values() if isinstance(v, dict)]
        losers = [v for v in outcomes.values() if isinstance(v, LockHeldError)]
        # a run that finishes before the other starts is legal; what is never legal is two overlapping runs
        assert len(winners) >= 1 and len(winners) + len(losers) == 2
        for report in winners:
            assert report["state"] == "COMPLETE" and report["gate"]["decision"] == "FAIL"
            assert [d["result"]["verdict"] for d in report["cases"]] == ["POTENTIAL_DROP", "POTENTIAL_OVERWRITE", "INCONCLUSIVE"]
        assert env.items() == {}


class LoseLeaseAfter:
    """Delegates to a real invoker; after N calls another owner takes the lease and writes its own data."""

    def __init__(self, env: Env, inner, after: int) -> None:
        self.env, self.inner, self.left = env, inner, after
        self.log = inner.log

    def invoke(self, v, event):
        result = self.inner.invoke(v, event)
        self.left -= 1
        if self.left == 0:
            self.env.steal()
            self.env.store.reset({"OTHER#1": item_from_plain({"pk": "OTHER#1", "owner": "thief"})})
        return result


def test_a_run_that_loses_the_lease_stops_and_leaves_the_other_runs_data_alone(env: Env, tmp_path: Path) -> None:
    inv = LoseLeaseAfter(env, env.invoker(), after=3)
    with pytest.raises(LockLostError):
        go(env, tmp_path, "lost-run-01", invoker=inv)
    assert "OTHER#1" in env.items(), "the run must not clean up or reset after losing the lease"
    assert not (tmp_path / "runs/lost-run-01/report.json").exists(), "no report may be published for a run that lost the lease"
    assert env.items()[LOCK_KEY]["owner"]["S"] == "thief" if env.kind == "moto" else True
    assert len(inv.log) == 3, "no further invocations after the lease is lost"


def test_lease_is_released_when_a_run_fails(env: Env, tmp_path: Path) -> None:
    class Boom:
        log: list = []

        def invoke(self, v, e):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        go(env, tmp_path, "boom-run-01", invoker=Boom())
    env.store.reset({k: None for k in env.store.leftovers()})
    go(env, tmp_path, "boom-run-02")  # would raise LockHeldError if the lease had leaked


def test_overlap_is_forced_second_run_is_refused_and_first_finishes_unharmed(env: Env, tmp_path: Path) -> None:
    """Deterministic version of the race: run A is paused inside an invocation while run B starts."""
    inside, release = threading.Event(), threading.Event()
    inner = env.invoker()

    class Pausing:
        log = inner.log

        def __init__(self) -> None:
            self.first = True

        def invoke(self, v, event):
            if self.first:
                self.first = False
                inside.set()
                assert release.wait(30)
            return inner.invoke(v, event)

    result: dict[str, object] = {}

    def run_a() -> None:
        result["a"] = go(env, tmp_path / "a", "overlap-run-a", invoker=Pausing())

    thread = threading.Thread(target=run_a)
    thread.start()
    assert inside.wait(30)
    inv_b = env.invoker()
    with pytest.raises(LockHeldError, match="overlap-run-a"):
        go(env, tmp_path / "b", "overlap-run-b", invoker=inv_b)
    assert inv_b.log == [], "the refused run must not have invoked anything"
    release.set()
    thread.join(timeout=60)
    report = result["a"]
    assert isinstance(report, dict) and report["state"] == "COMPLETE"
    assert [d["result"]["verdict"] for d in report["cases"]] == ["POTENTIAL_DROP", "POTENTIAL_OVERWRITE", "INCONCLUSIVE"]
    assert env.items() == {}
