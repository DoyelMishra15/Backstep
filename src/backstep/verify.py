"""End-to-end verification of a deployed stack. Produces an evidence document.

Non-destructive by construction: before anything is written the scratch table must be empty and the
verification must hold the table lease (the probe checks use direct put/get/delete on one reserved-looking
probe key and never the stray-deleting reset). If the table is not empty or in use, the mutating checks are
SKIPPED and the outcome is REFUSED. The outcome is VERIFIED only when nothing failed AND nothing was skipped
AND the environment is a real AWS account; emulator evidence is labelled EMULATOR_ONLY and is never "verified".

Every check records what was observed (request ids, hashes, versions, counts). The document says
which environment produced it. Backstep never claims a check passed that did not run: a check that
cannot run is SKIPPED with a reason. Only an evidence file produced by `backstep verify-aws` against
a real account counts as AWS evidence.
"""

from __future__ import annotations

import contextlib
import tempfile
import time
import traceback
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from backstep.cases import Case
from backstep.config import ENGINE_VERSION, Settings
from backstep.errors import LockHeldError, StaleRunError
from backstep.invoker import LambdaInvoker
from backstep.lock import DynamoLease
from backstep.manifest import build_manifest
from backstep.preflight import describe_version, preflight
from backstep.runner import check_resume, run_check
from backstep.sink import LocalSink, ResultSink
from backstep.state import DynamoStateStore, verify_scratch_table
from backstep.typed import equal, item_from_plain, validate_item

PROBE_KEY = "VERIFY#probe"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class CheckFailed(AssertionError):
    """A failed check that keeps what was observed before it failed (a plain assert would discard it)."""

    def __init__(self, message: str, evidence: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.evidence = evidence or {}


class _Recorder:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []

    def run(self, name: str, claim: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        started = time.monotonic()
        entry: dict[str, Any] = {"name": name, "claim": claim}
        try:
            evidence = fn()
            if evidence.pop("_skipped", None):
                entry.update(status="SKIPPED", reason=evidence.pop("reason", ""), evidence=evidence)
            else:
                entry.update(status="PASS", evidence=evidence)
        except AssertionError as exc:
            entry.update(status="FAIL", reason=str(exc) or "assertion failed", evidence=getattr(exc, "evidence", {}))
        except Exception as exc:  # any error is a failed check, with the type recorded
            entry.update(status="FAIL", reason=f"{type(exc).__name__}: {exc}", evidence={"trace": traceback.format_exc(limit=3)[-600:]})
        entry["seconds"] = round(time.monotonic() - started, 2)
        self.checks.append(entry)
        return entry


def _remove_probe(s3: Any, bucket: str, key: str, version_id: Optional[str]) -> Optional[str]:
    """Delete the probe and confirm it is gone. Returns None when proven gone, otherwise a description of what is left or unknown."""
    try:
        s3.delete_object(Bucket=bucket, Key=key, **({"VersionId": version_id} if version_id else {}))
    except Exception as exc:  # noqa: BLE001 - any failure to delete is the answer
        return f"delete failed ({type(exc).__name__})"
    try:
        s3.head_object(Bucket=bucket, Key=key)
        return "the object still exists after delete"
    except Exception as exc:  # noqa: BLE001
        code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
        if code not in ("404", "NoSuchKey", "NotFound"):
            return f"could not confirm removal ({type(exc).__name__}: {code or 'unknown error'})"
    if version_id:  # a versioned bucket can keep versions and delete markers after a 404 on HEAD
        try:
            listing = s3.list_object_versions(Bucket=bucket, Prefix=key)
        except Exception as exc:  # noqa: BLE001
            return f"versioned bucket: could not list leftover versions ({type(exc).__name__})"
        left = [v for v in (*listing.get("Versions", []), *listing.get("DeleteMarkers", [])) if v.get("Key") == key]
        if left:
            return f"versioned bucket: {len(left)} version(s) or delete marker(s) remain"
    return None


def mask_account(account: str) -> str:
    return "*" * max(len(account) - 4, 0) + account[-4:]


def run_verification(
    *,
    settings: Settings,
    ddb: Any,
    lam: Any,
    s3: Any,
    sts: Any,
    versions: dict[str, str],
    cases: Sequence[Case],
    environment: str,
    region: Optional[str],
    report_sink: Optional[ResultSink] = None,
    runner_check: Optional[Callable[[], dict[str, Any]]] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """versions: {'unsafe_old': '1', 'corrected_old': '2', 'new': '3'}"""
    rec = _Recorder()
    started = _now()
    store = DynamoStateStore(ddb, settings)
    invoker = LambdaInvoker(lam, settings.target_function, settings.require_executed_version)
    state: dict[str, Any] = {"mutating_ok": True, "refusal": ""}

    @contextlib.contextmanager
    def probe_lease() -> Any:
        """Hold the table lease for a probe check so a concurrent run cannot be disturbed."""
        held = DynamoLease(ddb, settings, "verify-probe")
        held.acquire()
        try:
            yield held
        finally:
            held.release()

    def guarded(fn: Callable[[], dict[str, Any]]) -> Callable[[], dict[str, Any]]:
        def run() -> dict[str, Any]:
            if not state["mutating_ok"]:
                return {"_skipped": True, "reason": state["refusal"]}
            return fn()
        return run

    def identity() -> dict[str, Any]:
        who = sts.get_caller_identity()
        state["account"] = who["Account"]
        return {"account": mask_account(who["Account"]), "arn_type": str(who["Arn"]).split(":")[2], "region": region}

    def table() -> dict[str, Any]:
        info = verify_scratch_table(ddb, settings)
        assert info["tag_verified"], "scratch tag not verified"
        present = store.leftovers()
        if present:
            state["mutating_ok"] = False
            state["refusal"] = (f"the scratch table is not empty ({len(present)} item(s)); verification refuses to modify it. "
                                "Inspect it and run 'backstep reset-table' if it is safe to clear")
            raise AssertionError(state["refusal"])
        return {"table": info["name"], "arn_matches": True, "items_at_start": info["items_at_start"], "empty_at_start": True}

    def published_versions() -> dict[str, Any]:
        seen = {}
        for label, number in versions.items():
            info = describe_version(lam, settings, number)
            seen[label] = {"number": info.number, "code_sha256": info.code_sha256, "app_label": info.app_label, "table_env": info.table_name}
        old, new, _ = preflight(lam, settings, versions["unsafe_old"], versions["new"])
        assert old.code_sha256 != new.code_sha256, "old and new have identical code"
        return {"versions": seen}

    def explicit_invocation() -> dict[str, Any]:
        out = {}
        with probe_lease() as held:
            for label, number in versions.items():
                held.renew()
                result = invoker.invoke(number, {"op": "delete_order", "pk": PROBE_KEY})  # deletes a key that does not exist
                assert result.ok, f"version {number} failed: {result.error_message}"
                assert result.executed_version == number, f"asked for {number}, Lambda executed {result.executed_version}"
                out[label] = {"qualifier": number, "executed_version": result.executed_version, "request_id": result.request_id}
            assert not store.leftovers(), "the probe invocations left items in the scratch table"
        return {"invocations": out}

    def dynamodb_types() -> dict[str, Any]:
        plain = {
            "pk": "VERIFY#types", "s": "text", "empty": "", "zero": 0, "false": False, "null": None,
            "big": {"$n": "12345678901234567890123456789012345678"}, "dec": {"$n": "-0.000000000000000000000000000000000001"},
            "map": {"nested": {"deep": [1, {"x": "y"}]}}, "list": ["a", 1, True, None], "ss": {"$ss": ["b", "a"]},
            "ns": {"$ns": ["1", "2.5"]}, "bin": {"$b": "AAEC/w=="}, "bs": {"$bs": ["AQ==", "Ag=="]},
        }
        item = item_from_plain(plain)
        validate_item(item)
        key = {settings.key_attribute: {"S": "VERIFY#types"}}
        with probe_lease() as held:
            held.renew()
            try:
                ddb.put_item(TableName=settings.table_name, Item=item)
                raw = ddb.get_item(TableName=settings.table_name, Key=key, ConsistentRead=True)["Item"]
                assert equal({"M": raw}, {"M": item}), "stored item differs from what was written"
                assert set(raw) == set(item), "attribute set changed in DynamoDB"
            finally:
                ddb.delete_item(TableName=settings.table_name, Key=key)
            assert not store.leftovers(), "item remained after delete"
        return {"types_round_tripped": sorted({next(iter(v)) for v in item.values()}), "attributes": len(item)}

    def lease() -> dict[str, Any]:
        first, second = DynamoLease(ddb, settings, "verify-lease-a"), DynamoLease(ddb, settings, "verify-lease-b")
        first.acquire()
        try:
            try:
                second.acquire()
            except LockHeldError as exc:
                blocked = str(exc)
            else:
                raise AssertionError("a second run acquired the lease while the first held it")
            first.renew()
        finally:
            assert first.release(), "owner could not release its own lease"
        second.acquire()
        assert second.release()
        assert not store.leftovers()
        return {"second_run_blocked": True, "message": blocked}

    def s3_reports() -> dict[str, Any]:
        """Write, read back and encryption-check a probe object, then remove it and PROVE it is gone.

        A probe that cannot be removed or whose removal cannot be confirmed is a FAIL: it leaves residue in the
        bucket and the claim "removed" is false. It is never reported as a pass with a footnote.
        """
        key = f"verify/{int(time.time())}-{uuid.uuid4().hex[:8]}/probe.json"
        body = b'{"probe": true}'
        put = s3.put_object(Bucket=settings.bucket, Key=key, Body=body, ContentType="application/json", ServerSideEncryption="AES256")
        version_id = put.get("VersionId")  # only versioned buckets return one; its delete must name it
        evidence: dict[str, Any] = {"key": key, "version_id": version_id}
        removed = False
        try:
            got = s3.get_object(Bucket=settings.bucket, Key=key)
            assert got["Body"].read() == body, "S3 object body differs"
            head = s3.head_object(Bucket=settings.bucket, Key=key)
            assert head.get("ServerSideEncryption") == "AES256", f"unexpected encryption {head.get('ServerSideEncryption')}"
            evidence["encryption"] = head["ServerSideEncryption"]
        finally:
            problem = _remove_probe(s3, settings.bucket, key, version_id)
            removed = problem is None
            evidence["probe_removed"] = removed if removed else f"NO: {problem}"
        if not removed:
            raise CheckFailed(f"the probe object s3://{settings.bucket}/{key} was not removed or its removal could not be confirmed: {problem}", evidence)
        return evidence

    def s3_public_access() -> dict[str, Any]:
        try:
            block = s3.get_public_access_block(Bucket=settings.bucket)["PublicAccessBlockConfiguration"]
        except Exception as exc:
            return {"_skipped": True, "reason": f"could not read the public access block ({type(exc).__name__}); not verified"}
        names = ("BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets")
        assert all(block.get(name) for name in names), f"public access block incomplete: {block}"
        return {"public_access_block": "all four settings enabled"}

    def pair_check(label: str, old_key: str) -> Callable[[], dict[str, Any]]:
        def check() -> dict[str, Any]:
            old, new, warnings = preflight(lam, settings, versions[old_key], versions["new"])
            with tempfile.TemporaryDirectory() as tmp:
                run_id = f"verify-{label}-{int(time.time())}"
                sink: ResultSink = report_sink or LocalSink(Path(tmp))
                report = run_check(
                    settings=settings, store=store, invoker=invoker, lease=DynamoLease(ddb, settings, run_id), cases=cases, old=old, new=new,
                    run_id=run_id, sink=sink, warnings=warnings, region=region, pair_label=label, environment=environment, sleep=sleep,
                )
            assert report["state"] == "COMPLETE", f"run state {report['state']}: {report['integrity']['errors']}"
            expected = {case.id: case.expected[label]["verdict"] for case in cases if label in case.expected}
            assert expected, f"no hand-written expectations for the {label!r} pair; a run without expectations proves nothing"
            got = {doc["case"]["id"]: doc["result"]["verdict"] for doc in report["cases"]}
            wrong = {cid: {"expected": expected[cid], "got": got.get(cid)} for cid in expected if got.get(cid) != expected[cid]}
            assert not wrong, f"verdicts differ from the hand-written expectations: {wrong}"
            invs = [i for doc in report["cases"] for i in doc["invocations"]]
            assert all(i["executed_version"] == i["version"] for i in invs), "an invocation executed a different version"
            return {
                "run_id": run_id, "gate": report["gate"]["decision"], "counts": {k: v for k, v in report["counts"].items() if v},
                "cases": len(got), "expectations_checked": len(expected), "invocations": len(invs), "executed_version_checked": len(invs),
                "code_sha256": {"old": old.code_sha256[:16], "new": new.code_sha256[:16]}, "manifest_digest": report["integrity"]["manifest"]["digest"][:16],
            }
        return check

    def stale_rejection() -> dict[str, Any]:
        old, new, _ = preflight(lam, settings, versions["unsafe_old"], versions["new"])
        one = list(cases[:1])
        with tempfile.TemporaryDirectory() as tmp:
            sink = LocalSink(Path(tmp))
            run_id = f"verify-stale-{int(time.time())}"
            run_check(settings=settings, store=store, invoker=invoker, lease=DynamoLease(ddb, settings, run_id), cases=one, old=old, new=new,
                      run_id=run_id, sink=sink, environment=environment, sleep=sleep)
            other = Settings(**{**settings.__dict__, "baseline_runs": settings.baseline_runs + 1})
            changed = build_manifest(other, run_id, old, new, one)
            try:
                check_resume(sink, run_id, changed, one)
            except StaleRunError as exc:
                return {"rejected": True, "reason": str(exc)[:200]}
            raise AssertionError("stale results were accepted")

    def cleanup() -> dict[str, Any]:
        left = store.leftovers()
        assert not left, f"scratch table not empty: {left[:5]}"
        count = ddb.scan(TableName=settings.table_name, Select="COUNT", ConsistentRead=True)["Count"]
        assert count == 0, f"{count} item(s) in the table (lease should be released)"
        return {"items_in_table": count}

    rec.run("identity", "AWS credentials work; account and region are known", identity)
    rec.run("scratch_table", "the configured table is the tagged scratch table", table)
    rec.run("published_versions", "numeric published versions exist, differ in code, and point at the scratch table", published_versions)
    rec.run("explicit_invocation", "each version is invoked by number and ExecutedVersion equals the qualifier", guarded(explicit_invocation))
    rec.run("dynamodb_types", "all DynamoDB types round-trip exactly through DynamoDB", guarded(dynamodb_types))
    rec.run("lease", "a second run cannot take the table while a run holds it", guarded(lease))
    rec.run("s3_reports", "reports can be written to, read from and removed from S3 with server-side encryption", s3_reports)
    rec.run("s3_public_access", "the results bucket blocks all public access", s3_public_access)
    rec.run("unsafe_pair", "planted incompatibilities are detected and verdicts match the hand-written expectations", guarded(pair_check("unsafe", "unsafe_old")))
    rec.run("corrected_pair", "the corrected old version shows no loss and matches expectations", guarded(pair_check("corrected", "corrected_old")))
    rec.run("stale_rejection", "results bound to different inputs are rejected on resume", guarded(stale_rejection))
    if runner_check is not None:
        rec.run("runner_lambda", "the runner Lambda completes a run and publishes the report to S3", runner_check)
    else:
        rec.checks.append({"name": "runner_lambda", "claim": "the runner Lambda completes a run and publishes the report to S3",
                           "status": "SKIPPED", "reason": "not requested (use --with-runner)", "evidence": {}, "seconds": 0})
    rec.run("final_cleanup", "the scratch table is empty and the lease released", cleanup)

    counts = {status: sum(1 for c in rec.checks if c["status"] == status) for status in ("PASS", "FAIL", "SKIPPED")}
    if counts["FAIL"]:
        outcome = "REFUSED" if not state["mutating_ok"] else "FAILED"
    elif counts["SKIPPED"]:
        outcome = "PARTIAL"
    elif environment != "aws":
        outcome = "EMULATOR_ONLY"
    else:
        outcome = "VERIFIED"
    return {
        "schema": 1, "engine_version": ENGINE_VERSION, "environment": environment, "started_at": started, "finished_at": _now(),
        "region": region, "account": mask_account(state.get("account", "")) if state.get("account") else None,
        "versions": versions, "checks": rec.checks, "summary": counts, "outcome": outcome,
        "all_passed": outcome in ("VERIFIED", "EMULATOR_ONLY"),  # nothing failed and nothing was skipped; EMULATOR_ONLY is not AWS evidence
    }
