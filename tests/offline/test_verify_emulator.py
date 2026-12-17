"""`backstep verify-aws` logic, run against the moto emulator with a fake Lambda service.

This proves the verification code works and fails when it should. It is NOT evidence about real AWS:
the evidence document produced here says environment 'emulator'.
"""

from __future__ import annotations

import boto3
import pytest

from backstep.cases import load_cases
from backstep.verify import run_verification
from tests.conftest import APPS, REGION, ROOT, Env
from tests.lambda_fake import FakeLambdaService

CASES = load_cases(ROOT / "cases/orders")
VERSIONS = {"unsafe_old": "1", "corrected_old": "2", "new": "3"}


@pytest.fixture
def moto(env: Env) -> Env:
    if env.kind != "moto":
        pytest.skip("emulator only")
    env.s3.put_public_access_block(Bucket="results", PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    return env


def verify(env: Env, lam=None):
    return run_verification(
        settings=env.settings, ddb=env.client, lam=lam or FakeLambdaService(env.client, env.table, APPS), s3=env.s3,
        sts=boto3.client("sts", region_name=REGION), versions=VERSIONS, cases=CASES, environment="emulator", region=REGION,
        sleep=lambda _s: None,
    )


def test_all_checks_pass_on_the_emulator_and_the_runner_check_is_honestly_skipped(moto: Env) -> None:
    evidence = verify(moto)
    by_name = {c["name"]: c for c in evidence["checks"]}
    failed = {n: c.get("reason") for n, c in by_name.items() if c["status"] == "FAIL"}
    assert not failed, failed
    assert by_name["runner_lambda"]["status"] == "SKIPPED"
    assert evidence["environment"] == "emulator" and evidence["summary"]["PASS"] == 12 and evidence["summary"]["SKIPPED"] == 1
    # a skipped check means the evidence is partial: never "all passed", never "verified"
    assert evidence["outcome"] == "PARTIAL" and not evidence["all_passed"]
    assert by_name["explicit_invocation"]["evidence"]["invocations"]["new"]["executed_version"] == "3"
    assert by_name["unsafe_pair"]["evidence"]["gate"] == "FAIL" and by_name["corrected_pair"]["evidence"]["gate"] == "NEEDS_ACKNOWLEDGEMENT"
    assert set(by_name["dynamodb_types"]["evidence"]["types_round_tripped"]) >= {"S", "N", "BOOL", "NULL", "M", "L", "SS", "NS", "B", "BS"}
    assert by_name["lease"]["evidence"]["second_run_blocked"] is True
    assert "*" in evidence["account"] and evidence["account"][-4:].isdigit(), "account id must be masked"
    assert moto.items() == {}


def test_wrong_executed_version_fails_the_evidence(moto: Env) -> None:
    class Wrong(FakeLambdaService):
        def invoke(self, **kw):
            response = super().invoke(**kw)
            response["ExecutedVersion"] = "999"
            return response

    evidence = verify(moto, Wrong(moto.client, moto.table, APPS))
    by_name = {c["name"]: c for c in evidence["checks"]}
    assert by_name["explicit_invocation"]["status"] == "FAIL" and not evidence["all_passed"]


def test_untagged_table_fails_the_evidence(moto: Env) -> None:
    moto.client.untag_resource(ResourceArn=moto.settings.table_arn, TagKeys=["backstep-scratch"])
    evidence = verify(moto)
    assert {c["name"]: c["status"] for c in evidence["checks"]}["scratch_table"] == "FAIL" and not evidence["all_passed"]


def test_missing_public_access_block_is_reported_not_hidden(env: Env) -> None:
    if env.kind != "moto":
        pytest.skip("emulator only")
    evidence = verify(env)
    by_name = {c["name"]: c for c in evidence["checks"]}
    assert by_name["s3_reports"]["status"] == "PASS"
    assert by_name["s3_public_access"]["status"] == "SKIPPED" and "not verified" in by_name["s3_public_access"]["reason"]
    assert evidence["outcome"] == "PARTIAL" and not evidence["all_passed"]


# ---- v0.3: verification is non-destructive and its statuses are not misleading
def by_name(evidence):
    return {c["name"]: c for c in evidence["checks"]}


MUTATING = ["explicit_invocation", "dynamodb_types", "lease", "unsafe_pair", "corrected_pair", "stale_rejection"]


def test_verification_refuses_to_touch_a_table_that_holds_data(moto: Env) -> None:
    from backstep.typed import item_from_plain

    moto.store.reset({"KEEP#1": item_from_plain({"pk": "KEEP#1", "important": "data"})})
    lam = FakeLambdaService(moto.client, moto.table, APPS)
    evidence = verify(moto, lam)
    checks = by_name(evidence)
    assert evidence["outcome"] == "REFUSED" and not evidence["all_passed"]
    assert checks["scratch_table"]["status"] == "FAIL" and "refuses to modify" in checks["scratch_table"]["reason"]
    assert all(checks[name]["status"] == "SKIPPED" for name in MUTATING), {n: checks[n]["status"] for n in MUTATING}
    assert lam.invocations == [], "no function may be invoked against a table that holds data"
    assert set(moto.items()) == {"KEEP#1"} and moto.items()["KEEP#1"]["important"]["S"] == "data"


def test_verification_does_not_disturb_a_run_that_holds_the_lease(moto: Env) -> None:
    from backstep.lock import DynamoLease

    DynamoLease(moto.client, moto.settings, "someone-elses-run").acquire()
    lam = FakeLambdaService(moto.client, moto.table, APPS)
    evidence = verify(moto, lam)
    checks = by_name(evidence)
    for name in ("explicit_invocation", "dynamodb_types", "lease", "unsafe_pair"):
        assert checks[name]["status"] == "FAIL", name
    assert evidence["outcome"] == "FAILED"
    assert lam.invocations == [], "no probe invocation may run while another run owns the table"
    assert moto.items()["__backstep_lock__"]["owner"]["S"] == "someone-elses-run"
    assert set(moto.items()) == {"__backstep_lock__"}


def test_emulator_evidence_is_never_called_verified(moto: Env) -> None:
    evidence = run_verification(
        settings=moto.settings, ddb=moto.client, lam=FakeLambdaService(moto.client, moto.table, APPS), s3=moto.s3,
        sts=boto3.client("sts", region_name=REGION), versions=VERSIONS, cases=CASES, environment="emulator", region=REGION,
        runner_check=lambda: {"stub": True}, sleep=lambda _s: None,
    )
    assert evidence["summary"]["SKIPPED"] == 0 and evidence["summary"]["FAIL"] == 0
    assert evidence["outcome"] == "EMULATOR_ONLY" and evidence["environment"] == "emulator"


def test_only_a_complete_run_in_an_aws_environment_can_be_verified(moto: Env) -> None:
    """Status logic: the same clean run is VERIFIED only when labelled 'aws' and nothing was skipped."""
    kwargs = dict(settings=moto.settings, ddb=moto.client, s3=moto.s3, sts=boto3.client("sts", region_name=REGION), versions=VERSIONS,
                  cases=CASES, region=REGION, sleep=lambda _s: None)
    full = run_verification(lam=FakeLambdaService(moto.client, moto.table, APPS), environment="aws", runner_check=lambda: {"stub": True}, **kwargs)
    assert full["outcome"] == "VERIFIED"
    partial = run_verification(lam=FakeLambdaService(moto.client, moto.table, APPS), environment="aws", **kwargs)  # runner check skipped
    assert partial["outcome"] == "PARTIAL" and not partial["all_passed"]


def test_a_pair_without_hand_written_expectations_proves_nothing(moto: Env) -> None:
    import copy

    from backstep.cases import parse_case

    bare = []
    for case in CASES[:3]:
        raw = copy.deepcopy(case.raw)
        raw.pop("expected", None)
        bare.append(parse_case(raw))
    evidence = run_verification(
        settings=moto.settings, ddb=moto.client, lam=FakeLambdaService(moto.client, moto.table, APPS), s3=moto.s3,
        sts=boto3.client("sts", region_name=REGION), versions=VERSIONS, cases=bare, environment="emulator", region=REGION, sleep=lambda _s: None,
    )
    checks = by_name(evidence)
    assert checks["unsafe_pair"]["status"] == "FAIL" and "no hand-written expectations" in checks["unsafe_pair"]["reason"]
    assert evidence["outcome"] == "FAILED"


def test_probe_checks_leave_the_table_exactly_as_found(moto: Env) -> None:
    verify(moto)
    assert moto.items() == {}
