"""v0.4: S3 verification must never report PASS when its probe object could not be removed or its removal is unproven.

Before v0.4, a failed ``delete_object`` was swallowed into an evidence note and the check still said PASS.
Runs on the moto emulator with a wrapper that injects the failures. Not real S3.
"""

from __future__ import annotations

from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from backstep.cases import load_cases
from backstep.teardown import TeardownError, empty_bucket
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


def denied(op: str) -> ClientError:
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, op)


class FlakyS3:
    """Delegates to a real (emulated) client; ``overrides`` replace individual operations."""

    def __init__(self, inner: Any, **overrides: Any) -> None:
        self._inner, self._overrides = inner, overrides

    def __getattr__(self, name: str) -> Any:
        return self._overrides.get(name) or getattr(self._inner, name)


def verify(env: Env, s3: Any, environment: str = "emulator") -> dict[str, Any]:
    return run_verification(
        settings=env.settings, ddb=env.client, lam=FakeLambdaService(env.client, env.table, APPS), s3=s3,
        sts=boto3.client("sts", region_name=REGION), versions=VERSIONS, cases=CASES, environment=environment, region=REGION,
        runner_check=lambda: {"stub": True}, sleep=lambda _s: None,
    )


def s3_check(evidence: dict[str, Any]) -> dict[str, Any]:
    return next(c for c in evidence["checks"] if c["name"] == "s3_reports")


def keys(env: Env, prefix: str = "verify/") -> list[str]:
    return [o["Key"] for o in env.s3.list_objects_v2(Bucket="results", Prefix=prefix).get("Contents", [])]


def assert_not_passed(evidence: dict[str, Any], reason_part: str) -> None:
    check = s3_check(evidence)
    assert check["status"] == "FAIL" and reason_part in check["reason"], check
    assert evidence["outcome"] == "FAILED" and not evidence["all_passed"], evidence["outcome"]
    assert evidence["summary"]["FAIL"] >= 1


# ----------------------------------------------------------------------------------------------- unversioned bucket
def test_clean_probe_passes_and_leaves_nothing(moto: Env) -> None:
    evidence = verify(moto, moto.s3)
    check = s3_check(evidence)
    assert check["status"] == "PASS" and check["evidence"]["probe_removed"] is True and keys(moto) == []
    assert evidence["outcome"] == "EMULATOR_ONLY"


def test_probe_keys_are_unique_per_call(moto: Env) -> None:
    first, second = (s3_check(verify(moto, moto.s3))["evidence"]["key"] for _ in range(2))
    assert first != second and first.startswith("verify/") and keys(moto) == []


def test_a_denied_delete_is_a_failure_not_a_pass_and_keeps_the_partial_evidence(moto: Env) -> None:
    def deny(**_: Any) -> Any:
        raise denied("DeleteObject")

    evidence = verify(moto, FlakyS3(moto.s3, delete_object=deny))
    assert_not_passed(evidence, "was not removed")
    check = s3_check(evidence)
    assert check["evidence"]["encryption"] == "AES256" and check["evidence"]["probe_removed"].startswith("NO:")  # what worked is still on record
    assert len(keys(moto)) == 1, "the residue really is in the bucket, and the check says so"
    assert check["evidence"]["key"] in keys(moto)


def test_a_delete_that_reports_success_but_removes_nothing_is_a_failure(moto: Env) -> None:
    evidence = verify(moto, FlakyS3(moto.s3, delete_object=lambda **_: {"ResponseMetadata": {"HTTPStatusCode": 204}}))
    assert_not_passed(evidence, "still exists")
    assert len(keys(moto)) == 1


def test_removal_that_cannot_be_confirmed_is_a_failure(moto: Env) -> None:
    real_head = moto.s3.head_object
    calls = {"n": 0}

    def head(**kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:  # the encryption check before the delete
            return real_head(**kw)
        raise ClientError({"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadObject")

    evidence = verify(moto, FlakyS3(moto.s3, head_object=head))
    assert_not_passed(evidence, "could not confirm removal")


def test_a_failed_read_still_attempts_and_reports_cleanup(moto: Env) -> None:
    def broken_get(**_: Any) -> Any:
        raise denied("GetObject")

    evidence = verify(moto, FlakyS3(moto.s3, get_object=broken_get))
    check = s3_check(evidence)
    assert check["status"] == "FAIL" and "AccessDenied" in check["reason"]
    assert keys(moto) == [], "the probe must be removed even when an earlier step of the check failed"


def test_a_failed_cleanup_can_never_yield_verified_on_aws(moto: Env) -> None:
    def deny(**_: Any) -> Any:
        raise denied("DeleteObject")

    evidence = verify(moto, FlakyS3(moto.s3, delete_object=deny), environment="aws")
    assert evidence["outcome"] == "FAILED" and evidence["outcome"] != "VERIFIED" and not evidence["all_passed"]


# ----------------------------------------------------------------------------------------------- versioned bucket
@pytest.fixture
def versioned(moto: Env) -> Env:
    moto.s3.put_bucket_versioning(Bucket="results", VersioningConfiguration={"Status": "Enabled"})
    return moto


def versions_of(env: Env) -> list[str]:
    listing = env.s3.list_object_versions(Bucket="results", Prefix="verify/")
    return [v["Key"] for v in (*listing.get("Versions", []), *listing.get("DeleteMarkers", []))]


def test_versioned_bucket_probe_is_removed_with_its_version(versioned: Env) -> None:
    check = s3_check(verify(versioned, versioned.s3))
    assert check["status"] == "PASS" and check["evidence"]["version_id"] and versions_of(versioned) == []


def test_versioned_bucket_delete_without_the_version_id_leaves_a_failure_behind(versioned: Env) -> None:
    real = versioned.s3.delete_object
    evidence = verify(versioned, FlakyS3(versioned.s3, delete_object=lambda **kw: real(Bucket=kw["Bucket"], Key=kw["Key"])))  # makes a delete marker only
    assert_not_passed(evidence, "versioned bucket")
    assert versions_of(versioned), "the real version and a delete marker are still there"


def test_versioned_bucket_whose_leftovers_cannot_be_listed_is_a_failure(versioned: Env) -> None:
    def deny(**_: Any) -> Any:
        raise denied("ListObjectVersions")

    assert_not_passed(verify(versioned, FlakyS3(versioned.s3, list_object_versions=deny)), "could not list leftover versions")


# ----------------------------------------------------------------------------------------------- teardown helper
def put_versions(env: Env, key: str, n: int) -> None:
    for i in range(n):
        env.s3.put_object(Bucket="results", Key=key, Body=str(i).encode())


def everything(env: Env, prefix: str = "") -> list[tuple[str, str]]:
    listing = env.s3.list_object_versions(Bucket="results", Prefix=prefix)
    return [(v["Key"], v["VersionId"]) for v in (*listing.get("Versions", []), *listing.get("DeleteMarkers", []))]


def test_teardown_empties_every_version_and_delete_marker(versioned: Env) -> None:
    put_versions(versioned, "a/one.json", 3)
    put_versions(versioned, "b/two.json", 2)
    versioned.s3.delete_object(Bucket="results", Key="a/one.json")  # a delete marker on top
    assert len(everything(versioned)) == 3 + 2 + 1
    result = empty_bucket(versioned.s3, "results", whole_bucket=True, account="123456789012")
    assert result == {"deleted": 6, "remaining": 0} and everything(versioned) == []


def test_aws_s3_rm_semantics_would_have_left_old_versions_behind(versioned: Env) -> None:
    """Documents why the teardown helper exists: deleting only the current key leaves the older versions in a versioned bucket."""
    put_versions(versioned, "a/one.json", 3)
    versioned.s3.delete_object(Bucket="results", Key="a/one.json")
    assert len(everything(versioned)) == 4, "three versions and a delete marker survive a plain delete"


def test_teardown_with_a_prefix_leaves_everything_else(versioned: Env) -> None:
    put_versions(versioned, "mystack/artifact.zip", 2)
    put_versions(versioned, "other-project/artifact.zip", 2)
    empty_bucket(versioned.s3, "results", prefix="mystack/")
    assert [k for k, _ in everything(versioned)] == ["other-project/artifact.zip"] * 2


def test_teardown_refuses_to_empty_a_whole_bucket_by_accident(versioned: Env) -> None:
    put_versions(versioned, "x.json", 1)
    with pytest.raises(TeardownError, match="--whole-bucket"):
        empty_bucket(versioned.s3, "results")
    assert len(everything(versioned)) == 1


def test_teardown_works_on_an_unversioned_bucket_and_paginates(moto: Env) -> None:
    for i in range(25):
        moto.s3.put_object(Bucket="results", Key=f"k/{i}.json", Body=b"x")
    assert empty_bucket(moto.s3, "results", whole_bucket=True, batch=7)["deleted"] == 25 and everything(moto) == []


def test_teardown_reports_delete_errors_instead_of_pretending(moto: Env) -> None:
    moto.s3.put_object(Bucket="results", Key="k.json", Body=b"x")

    def failing(**kw: Any) -> Any:
        return {"Errors": [{"Key": "k.json", "Code": "AccessDenied", "Message": "denied"}]}

    with pytest.raises(TeardownError, match="could not be deleted"):
        empty_bucket(FlakyS3(moto.s3, delete_objects=failing), "results", whole_bucket=True)


def test_teardown_fails_if_objects_remain_afterwards(moto: Env) -> None:
    moto.s3.put_object(Bucket="results", Key="k.json", Body=b"x")
    with pytest.raises(TeardownError, match="remain"):
        empty_bucket(FlakyS3(moto.s3, delete_objects=lambda **kw: {}), "results", whole_bucket=True)


def test_teardown_script_names_both_buckets_and_defaults_to_the_safe_choice() -> None:
    text = (ROOT / "scripts/teardown.sh").read_text()
    assert "aws-sam-cli-managed-default" in text and '--prefix "$STACK_NAME/"' in text and "--delete-sam-artifact-bucket" in text
    assert 'read -r -p "Type the bucket name' in text, "deleting the shared bucket needs the bucket name typed"
    assert "aws s3 rm" not in text, "`s3 rm` leaves old versions behind"
    assert '--s3-prefix "$STACK_NAME"' in (ROOT / "scripts/deploy.sh").read_text(), "deploy must prefix artifacts so teardown can remove only ours"
