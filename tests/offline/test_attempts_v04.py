"""v0.4 regression tests: a caller must only ever accept results produced by its own attempt.

Before v0.4 the CLI polled ``runs/<run_id>/status.json`` and downloaded ``report.json`` for the run id. If that run id
had finished before, a runner that never started (or crashed early) still left a COMPLETE status behind, and the CLI
printed the old report as if it were the result of the current execution.

These tests drive the real ``execute`` (runner), ``run_remote`` (CLI) and ``accept_report`` on the moto emulator, with
a fake Lambda service. Not real Lambda.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from backstep.attempt import (
    AttemptTimeout,
    accept_report,
    attempt_key,
    doc_digest,
    new_attempt_id,
    record_attempt,
    validate_attempt_id,
    wait_for_attempt,
)
from backstep.cases import load_cases
from backstep.cli import _download, run_remote
from backstep.errors import BackstepError, StaleRunError
from backstep.lock import DynamoLease
from backstep.manifest import build_manifest
from backstep.preflight import preflight
from backstep.runner import execute
from backstep.sink import S3Sink
from tests.conftest import APPS, REGION, ROOT, Env
from tests.lambda_fake import FakeLambdaService

RUN = "attempt-run-01"
CASES = load_cases(ROOT / "cases/orders", {"c01_attribute_dropped", "c10_no_effect", "c02_unknown_enum_overwritten"})


@pytest.fixture
def moto(env: Env) -> Env:
    if env.kind != "moto":
        pytest.skip("needs the emulator's S3 and conditional writes")
    env.s3.put_object(Bucket="results", Key=f"inputs/{RUN}/cases.json", Body=json.dumps([c.raw for c in CASES]).encode())
    return env


def sink_of(env: Env) -> S3Sink:
    return S3Sink(env.s3, "results", expected_owner="123456789012")


def run_execute(env: Env, event: dict, lam: Any = None, **kw: Any) -> dict[str, Any]:
    return execute(event, settings=env.settings, ddb=env.client, lam=lam or FakeLambdaService(env.client, env.table, APPS), s3=env.s3,
                   account="123456789012", region=REGION, environment="emulator", sleep=lambda _s: None, **kw)


class RunnerLambda:
    """Stands in for the runner function. ``mode`` decides what an accepted async invocation actually does."""

    def __init__(self, env: Env, mode: str = "run", **execute_kw: Any) -> None:
        self.env, self.mode, self.execute_kw = env, mode, execute_kw
        self.events: list[dict] = []
        self.errors: list[BaseException] = []

    def invoke(self, FunctionName: str, InvocationType: str, Payload: bytes) -> dict[str, Any]:
        assert InvocationType == "Event"
        event = json.loads(Payload)
        self.events.append(event)
        if self.mode == "run":  # async delivery, simulated synchronously
            try:
                run_execute(self.env, event, **self.execute_kw)
            except BaseException as exc:  # noqa: BLE001 - an async invocation's failure is not visible to the caller
                self.errors.append(exc)
        return {"StatusCode": 202}


class Clock:
    """Deterministic time: every sleep advances it, nothing really waits."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def expected_digest(env: Env, old: str = "1", new: str = "3") -> str:
    """What the caller computes for itself, from the real version metadata (not from anything the runner wrote)."""
    o, n, _ = preflight(FakeLambdaService(env.client, env.table, APPS), env.settings, old, new)
    return build_manifest(env.settings, RUN, o, n, CASES).digest


def remote(env: Env, lam: Any, clock: Clock | None = None, **kw: Any) -> tuple[dict, dict]:
    clock = clock or Clock()
    manifest = type("M", (), {"digest": expected_digest(env)})
    params: dict[str, Any] = dict(
        sink=sink_of(env), lam=lam, runner_name="runner", run_id=RUN, old="1", new="3", baseline_runs=env.settings.baseline_runs,
        manifest_digest=manifest.digest, wait=60, poll=1.0, stalled_after=30, sleep=clock.sleep, clock=clock,
    )
    params.update(kw)
    return run_remote(**params)


def bodies(env: Env, *keys: str) -> dict[str, bytes]:
    return {k: env.s3.get_object(Bucket="results", Key=k)["Body"].read() for k in keys}


FINISHED = (f"runs/{RUN}/report.json", f"runs/{RUN}/status.json", f"runs/{RUN}/summary.json")


# ============================================================ the defect: stale results from an earlier attempt
def test_a_runner_that_never_starts_cannot_hand_back_an_earlier_attempts_report(moto: Env) -> None:
    remote(moto, RunnerLambda(moto))  # a complete, valid run exists under this run id
    with pytest.raises(AttemptTimeout):
        remote(moto, RunnerLambda(moto, mode="never-runs"), accept_existing=True)  # even opting in does not help: nothing ran or answered


def test_an_earlier_attempts_failed_status_is_not_blamed_on_the_current_attempt(moto: Env) -> None:
    sink_of(moto).put_json(f"runs/{RUN}/status.json", {"run_id": RUN, "state": "FAILED", "error": "old failure", "attempt_id": "attempt-old-0001"})
    with pytest.raises(AttemptTimeout):  # old code returned "run failed: old failure" instantly
        remote(moto, RunnerLambda(moto, mode="never-runs"))


def test_a_started_but_silent_runner_is_reported_as_stalled_not_as_finished(moto: Env) -> None:
    sink = sink_of(moto)
    record_attempt(sink, RUN, "attempt-silent-1", "STARTED")
    clock = Clock()
    with pytest.raises(AttemptTimeout, match="not progressed"):
        wait_for_attempt(sink, RUN, "attempt-silent-1", timeout=1000, poll=5, stalled_after=60, sleep=clock.sleep, clock=clock)


def test_progress_resets_the_stall_timer(moto: Env) -> None:
    sink = sink_of(moto)
    record_attempt(sink, RUN, "attempt-slow-001", "STARTED")
    clock, ticks = Clock(), []

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        ticks.append(clock.now)
        sink.put_json(f"runs/{RUN}/status.json", {"attempt_id": "attempt-slow-001", "state": "RUNNING", "current_case": f"c{len(ticks)}", "updated_at": str(len(ticks))})
        if len(ticks) == 30:
            record_attempt(sink, RUN, "attempt-slow-001", "COMPLETE", report_digest="x")

    out = wait_for_attempt(sink, RUN, "attempt-slow-001", timeout=1000, poll=10, stalled_after=25, sleep=sleep, clock=clock)
    assert out["state"] == "COMPLETE" and clock.now == 300, "steady progress for 300 s must not trip a 25 s stall timer"


def test_a_normal_run_returns_the_report_of_this_attempt(moto: Env) -> None:
    lam = RunnerLambda(moto)
    record, report = remote(moto, lam)
    assert lam.errors == [] and lam.events[0]["attempt_id"] == record["attempt_id"]
    assert record["state"] == "COMPLETE" == report["state"] and report["integrity"]["attempt_id"] == record["attempt_id"]
    assert set(report["integrity"]["case_attempts"].values()) == {record["attempt_id"]}
    assert all(d["attempt_id"] == record["attempt_id"] for d in report["cases"])
    assert record["report_digest"] == doc_digest(report) and moto.items() == {}


def test_every_start_uses_a_fresh_attempt_id(moto: Env) -> None:
    ids = {new_attempt_id() for _ in range(200)}
    assert len(ids) == 200 and all(validate_attempt_id(i) for i in ids)
    lam = RunnerLambda(moto)
    first, _ = remote(moto, lam)
    with pytest.raises(StaleRunError):
        remote(moto, lam)
    assert len({e["attempt_id"] for e in lam.events}) == 2 and lam.events[0]["attempt_id"] == first["attempt_id"]


def test_starting_a_finished_run_again_is_refused_by_default(moto: Env) -> None:
    lam = RunnerLambda(moto)
    first, _ = remote(moto, lam)
    before = bodies(moto, *FINISHED)
    with pytest.raises(StaleRunError, match="did not execute the run"):
        remote(moto, lam)
    assert bodies(moto, *FINISHED) == before, "the refused attempt must not have changed the finished run"
    assert moto.items() == {} and first["state"] == "COMPLETE"


def test_accept_existing_shows_the_earlier_results_and_says_whose_they_are(moto: Env) -> None:
    lam = RunnerLambda(moto)
    first, first_report = remote(moto, lam)
    second, report = remote(moto, lam, accept_existing=True)
    assert second["state"] == "DUPLICATE_COMPLETE" and second["reused_attempt"] == first["attempt_id"]
    assert report == first_report and report["integrity"]["attempt_id"] == first["attempt_id"] != second["attempt_id"]


# ============================================================ tampering and wrong-run results
def finished(moto: Env) -> tuple[dict, dict]:
    return remote(moto, RunnerLambda(moto))


def test_a_report_replaced_after_the_attempt_finished_is_rejected(moto: Env) -> None:
    record, report = finished(moto)
    report["gate"]["decision"] = "PASS"
    sink_of(moto).put_json(f"runs/{RUN}/report.json", report)
    with pytest.raises(StaleRunError, match="digest"):
        accept_report(sink_of(moto), record, expected_manifest_digest=None)


def test_a_valid_report_from_a_different_attempt_is_rejected_even_with_a_matching_digest(moto: Env) -> None:
    record, report = finished(moto)
    other = {**record, "attempt_id": "attempt-other-01", "state": "COMPLETE"}  # claims the report as its own
    with pytest.raises(StaleRunError, match="produced by attempt"):
        accept_report(sink_of(moto), other, expected_manifest_digest=None)


def test_a_report_bound_to_different_versions_is_rejected(moto: Env) -> None:
    record, _ = finished(moto)
    other_manifest = expected_digest(moto, "2", "3")
    with pytest.raises(StaleRunError, match="different Lambda versions or inputs"):
        accept_report(sink_of(moto), record, expected_manifest_digest=other_manifest)


def test_a_missing_report_is_rejected(moto: Env) -> None:
    record, _ = finished(moto)
    moto.s3.delete_object(Bucket="results", Key=f"runs/{RUN}/report.json")
    with pytest.raises(StaleRunError, match="missing"):
        accept_report(sink_of(moto), record, expected_manifest_digest=None)


def test_a_reused_report_must_come_from_the_attempt_the_runner_named(moto: Env) -> None:
    record, _ = finished(moto)
    second, _ = remote(moto, RunnerLambda(moto), accept_existing=True)
    forged = {**second, "reused_attempt": "attempt-forged-01"}
    with pytest.raises(StaleRunError, match="reused"):
        accept_report(sink_of(moto), forged, expected_manifest_digest=None, allow_reused=True)
    assert record["attempt_id"] != "attempt-forged-01"


@pytest.mark.parametrize("state", ["FAILED", "REJECTED", "DUPLICATE_IGNORED", "STARTED"])
def test_non_executed_states_never_yield_a_report(moto: Env, state: str) -> None:
    finished(moto)
    record = {"run_id": RUN, "attempt_id": "attempt-xxxx-01", "state": state, "report_digest": None, "manifest_digest": None}
    with pytest.raises(StaleRunError):
        accept_report(sink_of(moto), record, expected_manifest_digest=None, allow_reused=True)


def test_backstep_report_refuses_a_report_that_does_not_match_the_status_digest(moto: Env, tmp_path: Any) -> None:
    finished(moto)
    report = json.loads(bodies(moto, f"runs/{RUN}/report.json")[f"runs/{RUN}/report.json"])
    report["counts"]["PRESERVED"] = 99
    sink_of(moto).put_json(f"runs/{RUN}/report.json", report)
    with pytest.raises(StaleRunError, match="not showing it"):
        _download(sink_of(moto), RUN, tmp_path)
    assert not (tmp_path / "runs").exists()


# ============================================================ attempt ids are inputs from the network: validate them
@pytest.mark.parametrize("bad", [None, "", 12345, "short", "UPPERCASE-ATTEMPT", "../../etc/passwd", "a/b/c/d/e/f/g/h", "attempt id with spaces", "x" * 65,
                                 "-leading-dash-1", "a\nb" * 4, "attempt-0001\n"])
def test_malformed_attempt_ids_are_refused_before_anything_is_written(moto: Env, bad: Any) -> None:
    before = sorted(o["Key"] for o in moto.s3.list_objects_v2(Bucket="results").get("Contents", []))
    with pytest.raises(BackstepError, match="attempt_id"):
        run_execute(moto, {"run_id": RUN, "attempt_id": bad, "old_version": "1", "new_version": "3"})
    assert sorted(o["Key"] for o in moto.s3.list_objects_v2(Bucket="results").get("Contents", [])) == before


def test_attempt_keys_cannot_escape_the_run_prefix() -> None:
    assert attempt_key("run-0001", "attempt-0001") == "runs/run-0001/attempts/attempt-0001.json"
    for bad in ("../x" * 4, "a/../../b" * 2):
        with pytest.raises(BackstepError):
            attempt_key("run-0001", bad)


def test_a_missing_attempt_id_is_refused(moto: Env) -> None:
    with pytest.raises(BackstepError, match="attempt_id"):
        run_execute(moto, {"run_id": RUN, "old_version": "1", "new_version": "3"})


# ============================================================ concurrency
def test_two_attempts_at_once_one_runs_and_the_other_is_told_so_without_disturbing_it(moto: Env) -> None:
    results: dict[str, Any] = {}

    class Nested(FakeLambdaService):
        def invoke(self, **kw: Any) -> dict[str, Any]:
            if "second" not in results:  # while attempt one is mid-flight, a second start of the same run arrives
                results["second"] = run_execute(moto, {"run_id": RUN, "attempt_id": "attempt-second-01", "old_version": "1", "new_version": "3"})
            return super().invoke(**kw)

    first = run_execute(moto, {"run_id": RUN, "attempt_id": "attempt-first-001", "old_version": "1", "new_version": "3"}, lam=Nested(moto.client, moto.table, APPS))
    assert results["second"]["state"] == "DUPLICATE_IGNORED" and first["state"] == "COMPLETE"
    sink = sink_of(moto)
    assert sink.get_json(attempt_key(RUN, "attempt-second-01"))["state"] == "DUPLICATE_IGNORED"
    report = sink.get_json(f"runs/{RUN}/report.json")
    assert report["integrity"]["attempt_id"] == "attempt-first-001", "the running attempt's results are the only results"
    with pytest.raises(StaleRunError):  # and the ignored attempt's caller cannot pick them up as its own
        accept_report(sink, sink.get_json(attempt_key(RUN, "attempt-second-01")), expected_manifest_digest=None)
    assert moto.items() == {}


def test_a_caller_whose_attempt_was_ignored_gets_a_clear_error(moto: Env) -> None:
    DynamoLease(moto.client, moto.settings, RUN).acquire()  # another delivery of this run holds the table
    with pytest.raises(BackstepError, match="already being executed"):
        remote(moto, RunnerLambda(moto))
    assert sink_of(moto).get_json(f"runs/{RUN}/report.json") is None


def test_an_attempt_on_a_table_held_by_another_run_is_rejected_and_recorded(moto: Env) -> None:
    DynamoLease(moto.client, moto.settings, "someone-elses-run").acquire()
    lam = RunnerLambda(moto)
    with pytest.raises(BackstepError, match="REJECTED"):
        remote(moto, lam)
    attempt = lam.events[0]["attempt_id"]
    assert sink_of(moto).get_json(attempt_key(RUN, attempt))["state"] == "REJECTED"
    assert sink_of(moto).exists(f"rejections/{RUN}-{attempt}.json") and not sink_of(moto).exists(f"runs/{RUN}/report.json")


def test_redelivery_of_the_same_attempt_is_idempotent(moto: Env) -> None:
    event = {"run_id": RUN, "attempt_id": "attempt-once-0001", "old_version": "1", "new_version": "3"}
    run_execute(moto, event)
    before = bodies(moto, *FINISHED, attempt_key(RUN, "attempt-once-0001"))
    lam = FakeLambdaService(moto.client, moto.table, APPS)
    out = run_execute(moto, event, lam=lam)
    assert out["duplicate"] is True and out["state"] == "COMPLETE" and lam.invocations == []
    assert bodies(moto, *FINISHED, attempt_key(RUN, "attempt-once-0001")) == before


def test_a_terminal_attempt_record_is_never_overwritten(moto: Env) -> None:
    sink = sink_of(moto)
    done = record_attempt(sink, RUN, "attempt-term-0001", "COMPLETE", report_digest="d")
    assert record_attempt(sink, RUN, "attempt-term-0001", "FAILED", error="late") == done
    assert sink.get_json(attempt_key(RUN, "attempt-term-0001"))["state"] == "COMPLETE"


# ============================================================ failure recovery
@pytest.mark.parametrize("event_change, expected_state", [
    ({"old_version": "99"}, "REJECTED"),  # not the inputs this run id was started with
    ({"table_name": "prod"}, "FAILED"),  # malformed request
])
def test_a_bad_attempt_never_overwrites_a_finished_runs_status(moto: Env, event_change: dict, expected_state: str) -> None:
    first, _ = finished(moto)
    before = bodies(moto, *FINISHED)
    with pytest.raises(BackstepError):
        run_execute(moto, {"run_id": RUN, "attempt_id": "attempt-bad-0001", "old_version": "1", "new_version": "3", **event_change})
    assert bodies(moto, *FINISHED) == before
    assert sink_of(moto).get_json(f"runs/{RUN}/status.json")["attempt_id"] == first["attempt_id"]
    assert sink_of(moto).get_json(attempt_key(RUN, "attempt-bad-0001"))["state"] == expected_state


def test_the_caller_sees_its_own_failure_and_not_a_report(moto: Env) -> None:
    moto.s3.delete_object(Bucket="results", Key=f"inputs/{RUN}/cases.json")
    lam = RunnerLambda(moto)
    with pytest.raises(BackstepError, match="FAILED"):
        remote(moto, lam)
    assert len(lam.errors) == 1


def test_a_partial_run_is_resumed_by_a_new_attempt_and_credits_both(moto: Env) -> None:
    budget = iter([10_000.0, 10_000.0])
    first = run_execute(moto, {"run_id": RUN, "attempt_id": "attempt-part-0001", "old_version": "1", "new_version": "3"}, seconds_left=lambda: next(budget, 0.0))
    assert first["state"] == "PARTIAL"
    lam = RunnerLambda(moto)
    record, report = remote(moto, lam)
    attempts = report["integrity"]["case_attempts"]
    assert record["state"] == "COMPLETE" and report["integrity"]["attempt_id"] == record["attempt_id"]
    assert sorted(set(attempts.values())) == sorted({"attempt-part-0001", record["attempt_id"]})
    assert sorted(report["integrity"]["resumed_cases"]) == sorted(c for c, a in attempts.items() if a == "attempt-part-0001") and moto.items() == {}


def test_a_partial_attempt_is_a_result_of_that_attempt_and_is_flagged_as_partial(moto: Env) -> None:
    lam = RunnerLambda(moto, seconds_left=lambda: 0.0)
    record, report = remote(moto, lam)
    assert record["state"] == "PARTIAL" and report["state"] == "PARTIAL" and report["gate"]["decision"] != "PASS"


def test_a_record_stored_under_this_attempts_key_but_naming_another_attempt_is_ignored(moto: Env) -> None:
    sink = sink_of(moto)
    sink.put_json(attempt_key(RUN, "attempt-mine-0001"), {"run_id": RUN, "attempt_id": "attempt-theirs-01", "state": "COMPLETE", "report_digest": "x"})
    clock = Clock()
    with pytest.raises(AttemptTimeout):
        wait_for_attempt(sink, RUN, "attempt-mine-0001", timeout=30, poll=5, sleep=clock.sleep, clock=clock)


def test_redelivery_of_a_failed_attempt_is_not_run_again(moto: Env) -> None:
    event = {"run_id": RUN, "attempt_id": "attempt-fail-0001", "old_version": "1", "new_version": "3"}
    moto.s3.delete_object(Bucket="results", Key=f"inputs/{RUN}/cases.json")
    with pytest.raises(BackstepError):
        run_execute(moto, event)
    moto.s3.put_object(Bucket="results", Key=f"inputs/{RUN}/cases.json", Body=json.dumps([c.raw for c in CASES]).encode())  # the cause is gone
    lam = FakeLambdaService(moto.client, moto.table, APPS)
    out = run_execute(moto, event, lam=lam)  # the same delivery again: the attempt already has an outcome
    assert out["state"] == "FAILED" and out["duplicate"] is True and lam.invocations == []
    assert not sink_of(moto).exists(f"runs/{RUN}/report.json"), "a redelivered, already-failed attempt must not quietly run later"


def test_report_and_cli_summary_name_the_attempt_and_reused_cases(moto: Env, capsys: Any, tmp_path: Any) -> None:
    from backstep.cli import _print_summary
    from backstep.report_html import render_html

    budget = iter([10_000.0, 10_000.0])
    run_execute(moto, {"run_id": RUN, "attempt_id": "attempt-part-0001", "old_version": "1", "new_version": "3"}, seconds_left=lambda: next(budget, 0.0))
    record, report = remote(moto, RunnerLambda(moto))
    html = render_html(report)
    assert record["attempt_id"] in html and "reused from earlier attempt" in html
    _print_summary(report, tmp_path)
    assert f"Attempt: {record['attempt_id']}" in capsys.readouterr().out
    _print_summary(report, tmp_path, as_json=True)
    assert json.loads(capsys.readouterr().out)["attempt_id"] == record["attempt_id"]
