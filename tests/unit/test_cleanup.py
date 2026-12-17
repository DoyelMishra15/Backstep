"""Cleanup is verified, and any doubt about it fails closed."""

from __future__ import annotations

from pathlib import Path

import pytest

from backstep.cases import load_cases
from backstep.errors import ResetError, SafetyError
from backstep.runner import run_check
from backstep.sink import LocalSink
from backstep.typed import item_from_plain
from tests.conftest import ROOT, Env, version

IDS = {"c01_attribute_dropped", "c02_unknown_enum_overwritten", "c10_no_effect"}


def go(env: Env, tmp_path: Path, invoker=None, store=None, cases=None, run_id="clean-run-01"):
    return run_check(
        settings=env.settings, store=store or env.store, invoker=invoker or env.invoker(), lease=env.lease(run_id),
        cases=cases or load_cases(ROOT / "cases/orders", IDS), old=version("1"), new=version("3"), run_id=run_id,
        sink=LocalSink(tmp_path), environment=env.environment, sleep=lambda _s: None,
    )


def test_a_successful_run_proves_the_table_is_empty(env: Env, tmp_path: Path) -> None:
    report = go(env, tmp_path)
    assert env.items() == {}
    assert all(c["cleanup"]["verified_empty"] for c in report["cases"])
    assert report["integrity"]["errors"] == [] and report["state"] == "COMPLETE"


def test_table_must_be_clean_before_a_run_starts(env: Env, tmp_path: Path) -> None:
    env.store.reset({"LEFTOVER#1": item_from_plain({"pk": "LEFTOVER#1"})})
    inv = env.invoker()
    with pytest.raises(SafetyError, match="not clean"):
        go(env, tmp_path, invoker=inv)
    assert inv.log == []
    assert "LEFTOVER#1" in env.items(), "Backstep must not delete data it did not create"


def writes_strays(count: int):
    """A 'new version' that also writes many unexpected items, as a buggy function might."""
    def handler(event, table):
        table.put_item(Item={"pk": "ORDER#1001", "status": "paid", "gift_note": "x"})
        for index in range(count):
            table.put_item(Item={"pk": f"STRAY#{index:03d}"})
        return {"ok": True}
    return handler


def old_noop(event, table):
    return {"ok": True}


def test_a_few_stray_items_are_removed_and_reported_clean(env: Env, tmp_path: Path) -> None:
    inv = env.invoker({"1": old_noop, "3": writes_strays(3)})
    report = go(env, tmp_path, invoker=inv, cases=load_cases(ROOT / "cases/orders", {"c01_attribute_dropped"}))
    assert env.items() == {} and report["state"] == "COMPLETE"


def test_too_many_stray_items_fail_closed_and_stop_the_run(env: Env, tmp_path: Path) -> None:
    inv = env.invoker({"1": old_noop, "3": writes_strays(env.settings.max_stray_items + 10)})
    report = go(env, tmp_path, invoker=inv, cases=load_cases(ROOT / "cases/orders", {"c01_attribute_dropped", "c10_no_effect"}))
    assert report["state"] == "CLEANUP_FAILED"
    assert report["gate"]["decision"] in ("FAIL", "INCOMPLETE")
    assert report["gate"]["decision"] != "PASS"
    assert report["not_run"] == ["c10_no_effect"], "the run must stop after the failed cleanup"
    assert report["integrity"]["errors"] and "cleanup failed" in report["integrity"]["errors"][0]
    first = report["cases"][0]
    assert first["cleanup"]["ok"] is False and first["cleanup"]["verified_empty"] is False
    assert first["result"]["verdict"] != "PRESERVED"
    # the lease is released even though cleanup failed, and a re-run refuses the dirty table
    with pytest.raises(SafetyError, match="not clean"):
        go(env, tmp_path / "again", invoker=env.invoker(), run_id="clean-run-02")


class FlakyDeleteStore:
    """Wraps a real store; deleting fails (as a throttled or denied DynamoDB would)."""

    def __init__(self, inner) -> None:
        self.inner = inner

    def reset(self, target):
        if target and all(v is None for v in target.values()):
            raise ResetError("simulated: delete failed")
        return self.inner.reset(target)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_failed_delete_fails_closed_and_a_clean_looking_case_is_not_a_pass(env: Env, tmp_path: Path) -> None:
    cases = load_cases(ROOT / "cases/orders", {"c10_no_effect", "c01_attribute_dropped"})
    ordered = sorted(cases, key=lambda c: c.id != "c10_no_effect")  # the benign case first
    report = go(env, tmp_path, store=FlakyDeleteStore(env.store), cases=ordered)
    assert report["state"] == "CLEANUP_FAILED"
    assert report["gate"]["decision"] != "PASS"
    assert len(report["cases"]) == 1 and report["not_run"]


def test_preserved_case_with_dirty_cleanup_is_downgraded() -> None:
    import dataclasses

    from backstep.compare import CaseResult, Verdict

    result = CaseResult("c", Verdict.PRESERVED, None, [])
    downgraded = dataclasses.replace(result, verdict=Verdict.INCONCLUSIVE, cause="CLEANUP_FAILED")
    from backstep.gate import decide_gate

    assert decide_gate([downgraded], {}, integrity_errors=["cleanup failed"]).decision == "INCOMPLETE"
    assert decide_gate([result], {}, integrity_errors=["cleanup failed"]).decision == "INCOMPLETE"
    assert decide_gate([result], {}).decision == "PASS"
