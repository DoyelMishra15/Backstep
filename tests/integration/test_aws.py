"""Real-AWS acceptance tests. Skipped unless run with: pytest -m aws

Needs a deployed stack (bash scripts/deploy.sh) and AWS credentials for the same account and region.
These tests (and `backstep verify-aws`) are the ONLY source of real-AWS evidence; offline and
emulator results are not. Set BACKSTEP_STACK to use a stack other than 'backstep'.
"""

import json
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.aws
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def env():
    from backstep.cli import _clients, _stack_settings

    versions = json.loads((ROOT / ".backstep-versions.json").read_text())
    settings, runner, session = _stack_settings(os.environ.get("BACKSTEP_STACK", "backstep"), os.environ.get("AWS_REGION"))
    return {"settings": settings, "runner": runner, "session": session, "clients": _clients(settings, session),
            "versions": {"unsafe_old": versions["unsafe_old"], "corrected_old": versions["corrected_old"], "new": versions["new"]}}


@pytest.fixture(scope="module")
def evidence(env):
    from backstep.cases import load_cases
    from backstep.verify import run_verification

    c = env["clients"]
    result = run_verification(
        settings=env["settings"], ddb=c["ddb"], lam=c["lam"], s3=c["s3"], sts=c["sts"], versions=env["versions"],
        cases=load_cases(ROOT / "cases/orders"), environment="aws", region=env["session"].region_name,
    )
    out = ROOT / "reports" / "aws-evidence-pytest.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2, sort_keys=True))
    return result


@pytest.mark.parametrize("name", [
    "identity", "scratch_table", "published_versions", "explicit_invocation", "dynamodb_types", "lease",
    "s3_reports", "unsafe_pair", "corrected_pair", "stale_rejection", "final_cleanup",
])
def test_check(evidence, name) -> None:
    check = next(c for c in evidence["checks"] if c["name"] == name)
    assert check["status"] == "PASS", check.get("reason")


def test_twenty_runs_give_identical_verdicts_for_stable_cases(env, tmp_path) -> None:
    from backstep.cases import load_cases
    from backstep.invoker import LambdaInvoker
    from backstep.lock import DynamoLease
    from backstep.preflight import preflight
    from backstep.runner import run_check
    from backstep.sink import LocalSink
    from backstep.state import DynamoStateStore

    c, s = env["clients"], env["settings"]
    old, new, warnings = preflight(c["lam"], s, env["versions"]["unsafe_old"], env["versions"]["new"])
    cases = load_cases(ROOT / "cases/orders", {"c01_attribute_dropped", "c02_unknown_enum_overwritten", "c10_no_effect"})
    seen = set()
    for index in range(20):
        run_id = f"itest-rep-{index:03d}"
        report = run_check(settings=s, store=DynamoStateStore(c["ddb"], s), invoker=LambdaInvoker(c["lam"], s.target_function),
                           lease=DynamoLease(c["ddb"], s, run_id), cases=cases, old=old, new=new, run_id=run_id, sink=LocalSink(tmp_path),
                           warnings=warnings)
        seen.add(tuple((d["case"]["id"], d["result"]["verdict"]) for d in report["cases"]))
    assert len(seen) == 1, seen
