"""The runner Lambda's logic (runner.execute) on the moto emulator with a fake Lambda service. Not real Lambda."""

from __future__ import annotations

import json

import pytest

from backstep.cases import load_cases
from backstep.errors import BackstepError, LockHeldError, SafetyError, StaleRunError
from backstep.runner import execute
from tests.conftest import APPS, REGION, ROOT, Env
from tests.lambda_fake import FakeLambdaService

CASES = load_cases(ROOT / "cases/orders", {"c01_attribute_dropped", "c10_no_effect"})


@pytest.fixture
def moto(env: Env) -> Env:
    if env.kind != "moto":
        pytest.skip("emulator only")
    env.s3.put_object(Bucket="results", Key="inputs/runner-run-01/cases.json", Body=json.dumps([c.raw for c in CASES]).encode())
    return env


def call(env: Env, event: dict, lam=None):
    return execute(event, settings=env.settings, ddb=env.client, lam=lam or FakeLambdaService(env.client, env.table, APPS), s3=env.s3,
                   account="123456789012", region=REGION, environment="emulator", sleep=lambda _s: None)


ATTEMPT = "attempt-0001"
EVENT = {"run_id": "runner-run-01", "attempt_id": ATTEMPT, "old_version": "1", "new_version": "3"}


def again(n: int = 2, **over: object) -> dict:
    """The same request started again: a new attempt of the same run."""
    return {**EVENT, "attempt_id": f"attempt-{n:04d}", **over}


def s3_json(env: Env, key: str):
    return json.loads(env.s3.get_object(Bucket="results", Key=key)["Body"].read())


def test_successful_run_publishes_encrypted_reports_bound_to_a_manifest(moto: Env) -> None:
    out = call(moto, EVENT)
    assert out == {"run_id": "runner-run-01", "attempt_id": ATTEMPT, "state": "COMPLETE", "gate": "FAIL", "duplicate": False}
    report = s3_json(moto, "runs/runner-run-01/report.json")
    manifest = s3_json(moto, "runs/runner-run-01/manifest.json")
    assert report["integrity"]["manifest"]["digest"] == manifest["digest"] and report["environment"] == "emulator"
    for key in ("report.json", "report.html", "manifest.json", "summary.json", "status.json", "cases/c01_attribute_dropped.json"):
        head = moto.s3.head_object(Bucket="results", Key=f"runs/runner-run-01/{key}")
        assert head["ServerSideEncryption"] == "AES256", key
    assert moto.s3.head_object(Bucket="results", Key="runs/runner-run-01/report.html")["ContentType"].startswith("text/html")
    assert moto.items() == {}


def test_duplicate_delivery_of_the_same_event_does_not_run_anything_twice(moto: Env) -> None:
    """Lambda async invoke is at-least-once. A second delivery of a finished run is a no-op: nothing invoked, nothing rewritten."""
    call(moto, EVENT)
    before = {k: moto.s3.get_object(Bucket="results", Key=k)["Body"].read() for k in ("runs/runner-run-01/report.json", "runs/runner-run-01/status.json")}
    lam = FakeLambdaService(moto.client, moto.table, APPS)
    out = call(moto, EVENT, lam)
    assert out["state"] == "COMPLETE" and out["duplicate"] is True
    assert lam.invocations == []
    after = {k: moto.s3.get_object(Bucket="results", Key=k)["Body"].read() for k in before}
    assert after == before, "a duplicate delivery must not rewrite results or status"


def test_event_with_different_versions_for_an_existing_run_is_rejected_and_results_kept(moto: Env) -> None:
    call(moto, EVENT)
    before = moto.s3.get_object(Bucket="results", Key="runs/runner-run-01/report.json")["Body"].read()
    with pytest.raises(StaleRunError):
        call(moto, again(old_version="2"))
    assert moto.s3.get_object(Bucket="results", Key="runs/runner-run-01/report.json")["Body"].read() == before
    assert s3_json(moto, "runs/runner-run-01/status.json")["state"] == "COMPLETE", "a rejected request must not overwrite the status"
    rejections = moto.s3.list_objects_v2(Bucket="results", Prefix="rejections/")["Contents"]
    assert len(rejections) == 1


def test_run_refused_while_another_run_holds_the_table(moto: Env) -> None:
    moto.steal()
    with pytest.raises(LockHeldError):
        call(moto, EVENT)
    assert "runs/runner-run-01/report.json" not in [o["Key"] for o in moto.s3.list_objects_v2(Bucket="results", Prefix="runs/").get("Contents", [])]


@pytest.mark.parametrize("bad", [
    {"run_id": "x", "attempt_id": ATTEMPT}, {**EVENT, "table": "prod"}, {**EVENT, "old_version": "live"}, {**EVENT, "new_version": "$LATEST"},
    {**EVENT, "old_version": "1", "new_version": "1"}, {"run_id": "no-such-inputs-1", "attempt_id": ATTEMPT, "old_version": "1", "new_version": "3"},
])
def test_bad_events_are_refused_before_touching_the_table(moto: Env, bad: dict) -> None:
    lam = FakeLambdaService(moto.client, moto.table, APPS)
    with pytest.raises(BackstepError):
        call(moto, bad, lam)
    assert lam.invocations == [] and moto.items() == {}


def test_event_cannot_redirect_the_table_or_function(moto: Env) -> None:
    with pytest.raises(SafetyError, match="unexpected event fields"):
        call(moto, {**EVENT, "function_name": "other", "table_name": "other"})


def test_duplicate_event_while_the_same_run_is_executing_is_ignored_without_side_effects(moto: Env) -> None:
    from backstep.lock import DynamoLease

    DynamoLease(moto.client, moto.settings, "runner-run-01").acquire()  # the first delivery is still running
    lam = FakeLambdaService(moto.client, moto.table, APPS)
    out = call(moto, EVENT, lam)
    assert out == {"run_id": "runner-run-01", "attempt_id": ATTEMPT, "state": "DUPLICATE_IGNORED", "gate": None, "duplicate": True}
    assert lam.invocations == []
    keys = [o["Key"] for o in moto.s3.list_objects_v2(Bucket="results").get("Contents", [])]
    assert keys == ["inputs/runner-run-01/cases.json", "runs/runner-run-01/attempts/attempt-0001.json"], keys  # only this attempt's own record
    assert moto.items()["__backstep_lock__"]["owner"]["S"] == "runner-run-01", "the running run keeps its lease"


def test_a_different_run_hitting_a_held_lease_is_rejected_and_recorded(moto: Env) -> None:
    from backstep.lock import DynamoLease

    DynamoLease(moto.client, moto.settings, "someone-elses-run").acquire()
    with pytest.raises(LockHeldError):
        call(moto, EVENT)
    assert len(moto.s3.list_objects_v2(Bucket="results", Prefix="rejections/")["Contents"]) == 1
