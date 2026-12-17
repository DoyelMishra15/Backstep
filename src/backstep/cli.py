"""Command line interface.

backstep run --old 1 --new 3      check a rollback on the deployed stack
backstep preflight --old 1 --new 3  verify versions, table and inputs; run nothing
backstep verify-aws               end-to-end checks on the deployed stack; writes an evidence file
backstep demo                     the same engine against in-memory fakes (OFFLINE, not AWS)
backstep cases validate           check case files without touching AWS
backstep versions                 list published versions of the target function
backstep report RUN_ID            download a finished run
backstep render report.json out.html
backstep reset-table              empty the (tag-checked) scratch table

Exit codes: 0 pass, 1 fail, 2 needs acknowledgement, 3 error, partial, incomplete or stale run.
Output layout (local and downloaded): <out>/runs/<run_id>/{manifest,status,summary,report}.json, report.html, cases/*.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional, Sequence

from backstep.attempt import accept_report, doc_digest, new_attempt_id, wait_for_attempt
from backstep.cases import Case, load_cases
from backstep.config import Settings
from backstep.errors import BackstepError, StaleRunError
from backstep.report_html import render_html
from backstep.runner import check_resume, run_check, validate_run_id
from backstep.sink import LocalSink, S3Sink

EXIT = {"PASS": 0, "FAIL": 1, "NEEDS_ACKNOWLEDGEMENT": 2, "INCOMPLETE": 3}
DEFAULT_STACK = "backstep"


# ---------------------------------------------------------------- helpers

def _new_run_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:6]}"


def _stack_settings(stack: str, region: Optional[str]) -> tuple[Settings, str, Any]:
    import boto3

    session = boto3.session.Session(region_name=region)
    if session.region_name is None:
        raise BackstepError("no AWS region: set AWS_REGION or pass --region")
    cfn = session.client("cloudformation")
    try:
        outputs = {o["OutputKey"]: o["OutputValue"] for o in cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Outputs", [])}
    except Exception as exc:
        raise BackstepError(f"cannot read stack {stack!r} in {session.region_name}: {exc}. Is it deployed (bash scripts/deploy.sh)?") from exc
    needed = ("TableName", "TableArn", "ResultsBucket", "TargetFunctionName", "RunnerFunctionName")
    missing = [name for name in needed if name not in outputs]
    if missing:
        raise BackstepError(f"stack {stack!r} is missing outputs {missing}; is it a Backstep stack?")
    settings = Settings(
        target_function=outputs["TargetFunctionName"], table_name=outputs["TableName"],
        table_arn=outputs["TableArn"], bucket=outputs["ResultsBucket"],
    )
    return settings, outputs["RunnerFunctionName"], session


def _print_summary(report: dict[str, Any], out_dir: Path, as_json: bool = False) -> int:
    gate = report["gate"]
    code = EXIT.get(gate["decision"], 3) if report["state"] == "COMPLETE" else 3
    if as_json:
        print(json.dumps({
            "run_id": report["run_id"], "attempt_id": report["integrity"].get("attempt_id"), "state": report["state"], "gate": gate["decision"], "exit_code": code,
            "environment": report["environment"], "counts": {k: v for k, v in report["counts"].items() if v},
            "reasons": gate["reasons"], "report": str(out_dir / "report.html"),
            "manifest_digest": (report["integrity"]["manifest"] or {}).get("digest"),
        }, indent=2))
        return code
    print(f"\nAttempt: {report['integrity'].get('attempt_id')}")
    print(f"Gate: {gate['decision']}   state: {report['state']}   environment: {report['environment']}")
    for reason in gate["reasons"]:
        print(f"  - {reason}")
    counts = ", ".join(f"{name}={count}" for name, count in report["counts"].items() if count)
    print(f"Verdicts: {counts}")
    for error in report["integrity"]["errors"]:
        print(f"INTEGRITY: {error}")
    print(f"Report:   {out_dir / 'report.html'}")
    return code


def _load(args: argparse.Namespace) -> list[Case]:
    only = set(args.only.split(",")) if getattr(args, "only", None) else None
    return load_cases(Path(args.cases), only)


def _clients(settings: Settings, session: Any) -> dict[str, Any]:
    from backstep.invoker import lambda_client_config

    return {
        "ddb": session.client("dynamodb"),
        "lam": session.client("lambda", config=lambda_client_config(settings.invoke_timeout_seconds)),
        "s3": session.client("s3"),
        "sts": session.client("sts"),
    }


# ---------------------------------------------------------------- commands

def cmd_validate(args: argparse.Namespace) -> int:
    cases = _load(args)
    for case in cases:
        print(f"ok  {case.id}  ({len(case.seeds)} seed item(s), {len(case.declarations_raw['volatile'])} volatile, {len(case.declarations_raw['derived'])} derived)")
    print(f"{len(cases)} case file(s) are valid")
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    Path(args.out).write_text(render_html(report), encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


def cmd_versions(args: argparse.Namespace) -> int:
    settings, _runner, session = _stack_settings(args.stack, args.region)
    client = session.client("lambda")
    versions: list[dict[str, Any]] = []
    for page in client.get_paginator("list_versions_by_function").paginate(FunctionName=settings.target_function):
        versions.extend(v for v in page["Versions"] if v["Version"] != "$LATEST")
    if args.json:
        print(json.dumps([{"version": v["Version"], "code_sha256": v["CodeSha256"], "last_modified": v["LastModified"],
                           "label": v.get("Environment", {}).get("Variables", {}).get("APP_LABEL", "")} for v in versions], indent=2))
        return 0
    for entry in versions:
        label = entry.get("Environment", {}).get("Variables", {}).get("APP_LABEL", "")
        print(f"version {entry['Version']:>3}  {entry['CodeSha256'][:16]}…  {entry['LastModified']}  {label}")
    if not versions:
        print("no published versions yet; run scripts/deploy.sh")
    return 0


def _prepare(args: argparse.Namespace) -> tuple[Settings, str, Any, list[Case], Any, Any, list[str], dict[str, Any]]:
    from backstep.preflight import preflight
    from backstep.state import verify_scratch_table

    cases = _load(args)
    settings, runner_name, session = _stack_settings(args.stack, args.region)
    baseline = getattr(args, "baseline_runs", settings.baseline_runs)
    if baseline != settings.baseline_runs:
        settings = replace(settings, baseline_runs=baseline)
    clients = _clients(settings, session)
    table = verify_scratch_table(clients["ddb"], settings)
    old, new, warnings = preflight(clients["lam"], settings, args.old, args.new)
    return settings, runner_name, session, cases, old, new, warnings, table


def cmd_preflight(args: argparse.Namespace) -> int:
    settings, _runner, session, cases, old, new, warnings, table = _prepare(args)
    info = {
        "function": settings.target_function, "region": session.region_name, "table": table["name"], "tag_verified": table["tag_verified"],
        "old": {"version": old.number, "code_sha256": old.code_sha256, "label": old.app_label},
        "new": {"version": new.number, "code_sha256": new.code_sha256, "label": new.app_label},
        "cases": len(cases), "warnings": warnings,
    }
    print(json.dumps(info, indent=2) if args.json else "\n".join(f"{k}: {v}" for k, v in info.items()))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from backstep.manifest import build_manifest

    settings, runner_name, session, cases, old, new, warnings, table = _prepare(args)
    run_id = validate_run_id(args.run_id or _new_run_id())
    out_root = Path(args.out)
    out_dir = out_root / "runs" / run_id
    if not args.json:
        print(f"Run {run_id}: versions {args.old} (old, {old.code_sha256[:12]}) vs {args.new} (new, {new.code_sha256[:12]}), "
              f"{len(cases)} case(s), function {settings.target_function}, table {settings.table_name}")
    if not args.yes and not args.json and sys.stdin.isatty():
        if input(f"This writes to and clears scratch table {settings.table_name!r} only. Continue? [y/N] ").strip().lower() != "y":
            print("cancelled")
            return 3
    clients = _clients(settings, session)

    if args.local:
        from backstep.invoker import LambdaInvoker
        from backstep.lock import DynamoLease
        from backstep.state import DynamoStateStore

        report = run_check(
            settings=settings, store=DynamoStateStore(clients["ddb"], settings), lease=DynamoLease(clients["ddb"], settings, run_id),
            invoker=LambdaInvoker(clients["lam"], settings.target_function, settings.require_executed_version),
            cases=cases, old=old, new=new, run_id=run_id, sink=LocalSink(out_root), warnings=warnings,
            table_info=table, region=session.region_name,
        )
        return _print_summary(report, out_dir, args.json)

    account = clients["sts"].get_caller_identity()["Account"]
    sink = S3Sink(clients["s3"], settings.bucket, expected_owner=account)
    check_resume(sink, run_id, build_manifest(settings, run_id, old, new, cases), cases)  # refuse stale run ids before launching
    sink.put_json(f"inputs/{run_id}/cases.json", [case.raw for case in cases])
    if not args.json:
        print("Starting the runner; waiting for this attempt's result (Ctrl-C stops waiting, not the run)...")
    last = ""

    def progress(info: dict[str, Any]) -> None:
        nonlocal last
        line = f"{info['state']} {info.get('cases_done') or ''}/{info.get('cases_total') or ''} {info.get('current_case') or ''}"
        if line != last and not args.json:
            print(" ", line)
            last = line

    record, report = run_remote(
        sink=sink, lam=clients["lam"], runner_name=runner_name, run_id=run_id, old=args.old, new=args.new, baseline_runs=settings.baseline_runs,
        manifest_digest=build_manifest(settings, run_id, old, new, cases).digest, wait=args.wait, accept_existing=args.accept_existing,
        stalled_after=settings.lease_seconds + settings.lease_skew_seconds + 60, on_progress=progress,
    )
    if record["state"] == "DUPLICATE_COMPLETE" and not args.json:
        print(f"NOTE: nothing was executed. These are the stored results of earlier attempt {record.get('reused_attempt')} (--accept-existing).")
    return _download(sink, run_id, out_root, args.json, report=report)


def run_remote(
    *, sink: Any, lam: Any, runner_name: str, run_id: str, old: str, new: str, baseline_runs: int, manifest_digest: Optional[str],
    wait: float, accept_existing: bool = False, stalled_after: float = 600.0, on_progress: Any = None, poll: float = 5.0,
    sleep: Any = time.sleep, clock: Any = time.monotonic,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Start the runner with a fresh attempt id and return (attempt record, report) for *that* attempt only."""
    attempt_id = new_attempt_id()
    payload = json.dumps({"run_id": run_id, "attempt_id": attempt_id, "old_version": old, "new_version": new, "baseline_runs": baseline_runs}).encode()
    accepted = lam.invoke(FunctionName=runner_name, InvocationType="Event", Payload=payload)
    if accepted.get("StatusCode") != 202:
        raise BackstepError(f"the runner was not started (status {accepted.get('StatusCode')}); nothing was run")
    record = wait_for_attempt(sink, run_id, attempt_id, timeout=wait, poll=poll, stalled_after=stalled_after, on_progress=on_progress, sleep=sleep, clock=clock)
    state = record["state"]
    if state in ("FAILED", "REJECTED"):
        raise BackstepError(f"the run was not executed ({state}): {record.get('error')}")
    if state == "DUPLICATE_IGNORED":
        raise BackstepError("this run id is already being executed by another delivery; wait for it, then use 'backstep report'")
    return record, accept_report(sink, record, expected_manifest_digest=manifest_digest, allow_reused=accept_existing)


def _status_age_seconds(status: dict[str, Any]) -> float:
    try:
        stamp = datetime.strptime(str(status.get("updated_at")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return 0.0
    return (datetime.now(UTC) - stamp).total_seconds()


def _download(sink: S3Sink, run_id: str, out_root: Path, as_json: bool = False, report: Optional[dict[str, Any]] = None) -> int:
    status = sink.get_json(f"runs/{run_id}/status.json")
    if report is None:  # 'backstep report': no attempt to match, but the report must be the one the runner recorded
        report = sink.get_json(f"runs/{run_id}/report.json")
        if report is None:
            print("no report.json found for that run", file=sys.stderr)
            return 3
        if isinstance(status, dict) and status.get("report_digest") and status["report_digest"] != doc_digest(report):
            raise StaleRunError("report.json does not match the digest in status.json (replaced or altered); not showing it")
    local = LocalSink(out_root)
    for name in ("manifest.json", "status.json", "summary.json"):
        value = sink.get_json(f"runs/{run_id}/{name}")
        if value is not None:
            local.put_json(f"runs/{run_id}/{name}", value)
    local.put_json(f"runs/{run_id}/report.json", report)
    local.put_text(f"runs/{run_id}/report.html", render_html(report), "text/html")
    return _print_summary(report, out_root / "runs" / run_id, as_json)


def cmd_report(args: argparse.Namespace) -> int:
    settings, _runner, session = _stack_settings(args.stack, args.region)
    run_id = validate_run_id(args.run_id)
    account = session.client("sts").get_caller_identity()["Account"]
    return _download(S3Sink(session.client("s3"), settings.bucket, expected_owner=account), run_id, Path(args.out), args.json)


def cmd_reset_table(args: argparse.Namespace) -> int:
    from backstep.state import wipe_scratch_table

    settings, _runner, session = _stack_settings(args.stack, args.region)
    if not args.yes and input(f"Delete every item in scratch table {settings.table_name!r}? [y/N] ").strip().lower() != "y":
        print("cancelled")
        return 3
    print(f"deleted {wipe_scratch_table(session.client('dynamodb'), settings, force_lease=args.force_lease)} item(s)")
    return 0


def cmd_verify_aws(args: argparse.Namespace) -> int:
    from backstep.verify import run_verification

    cases = _load(args)
    settings, runner_name, session = _stack_settings(args.stack, args.region)
    clients = _clients(settings, session)
    versions_file = Path(args.versions)
    if not versions_file.exists():
        raise BackstepError(f"{versions_file} not found; run bash scripts/deploy.sh first")
    recorded = json.loads(versions_file.read_text(encoding="utf-8"))
    versions = {"unsafe_old": recorded["unsafe_old"], "corrected_old": recorded["corrected_old"], "new": recorded["new"]}
    runner_check = None
    if args.with_runner:
        def runner_check() -> dict[str, Any]:
            run_id = f"verify-runner-{int(time.time())}"
            sink = S3Sink(clients["s3"], settings.bucket, expected_owner=clients["sts"].get_caller_identity()["Account"])
            sink.put_json(f"inputs/{run_id}/cases.json", [case.raw for case in cases])
            account_sink = sink
            record, report = run_remote(
                sink=account_sink, lam=clients["lam"], runner_name=runner_name, run_id=run_id, old=versions["unsafe_old"], new=versions["new"],
                baseline_runs=settings.baseline_runs, manifest_digest=None, wait=args.wait,
            )
            assert report["state"] == "COMPLETE", f"runner state {report['state']}"
            assert sink.exists(f"runs/{run_id}/report.html"), "runner did not publish report.html"
            expected = {c.id: c.expected["unsafe"]["verdict"] for c in cases if "unsafe" in c.expected}
            got = {d["case"]["id"]: d["result"]["verdict"] for d in report["cases"]}
            assert expected and all(got.get(k) == v for k, v in expected.items()), "runner verdicts differ from expectations"
            # at-least-once delivery: a second attempt on the finished run executes nothing and changes nothing
            before = {n: sink.get_json(f"runs/{run_id}/{n}.json") for n in ("status", "report")}
            second, _ = run_remote(
                sink=account_sink, lam=clients["lam"], runner_name=runner_name, run_id=run_id, old=versions["unsafe_old"], new=versions["new"],
                baseline_runs=settings.baseline_runs, manifest_digest=None, wait=args.wait, accept_existing=True,
            )
            assert second["state"] == "DUPLICATE_COMPLETE" and second["reused_attempt"] == record["attempt_id"], f"second attempt state {second['state']}"
            after = {n: sink.get_json(f"runs/{run_id}/{n}.json") for n in ("status", "report")}
            assert before == after, "a second attempt changed the finished run"
            return {"run_id": run_id, "attempt_id": record["attempt_id"], "gate": report["gate"]["decision"], "second_attempt_state": second["state"],
                    "s3_keys": [f"runs/{run_id}/report.json", f"runs/{run_id}/report.html"]}

    evidence = run_verification(
        settings=settings, ddb=clients["ddb"], lam=clients["lam"], s3=clients["s3"], sts=clients["sts"], versions=versions, cases=cases,
        environment="aws", region=session.region_name, runner_check=runner_check,
    )
    out = Path(args.out) / f"aws-evidence-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(evidence, indent=2, sort_keys=True), encoding="utf-8")
    if args.json:
        print(json.dumps({"evidence_file": str(out), "summary": evidence["summary"], "outcome": evidence["outcome"]}, indent=2))
    else:
        for check in evidence["checks"]:
            print(f"{check['status']:<8} {check['name']:<20} {check.get('reason') or check['claim']}")
        print(f"\noutcome: {evidence['outcome']}   (only VERIFIED on a real account counts as AWS evidence)")
        print(f"evidence written to {out}")
        print("Copy the table from this file into docs/RESULTS.md; nothing else counts as AWS evidence.")
    return 0 if evidence["outcome"] == "VERIFIED" else 1


def cmd_demo(args: argparse.Namespace) -> int:
    """Run the real engine and the real sample handlers against in-memory fakes. NOT an AWS result."""
    from backstep.fakes import FakeDynamo, FakeInvoker
    from backstep.lock import InMemoryLease, LockTable
    from backstep.preflight import VersionInfo
    from backstep.state import DynamoStateStore

    root = Path(args.apps)
    apps = {"1": root / "v1" / "app.py", "2": root / "v1p" / "app.py", "3": root / "v2" / "app.py"}
    for path in apps.values():
        if not path.exists():
            raise BackstepError(f"sample app not found: {path} (run from the repository root or pass --apps)")
    old_number, new_number = {"unsafe": ("1", "3"), "corrected": ("2", "3")}[args.pair]
    cases = _load(args)
    backend = FakeDynamo()
    settings = Settings(target_function="offline-target", table_name="scratch", table_arn="arn:aws:dynamodb:us-east-1:000000000000:table/scratch", bucket="none")

    def version(number: str) -> VersionInfo:
        return VersionInfo(
            number, f"offline-code-{number}", f"offline-config-{number}", "python3.12", "app.handler",
            128, 10, "none", "scratch", "n/a", "", f"offline v{number}",
        )

    run_id = f"offline-{args.pair}"
    report = run_check(
        settings=settings, store=DynamoStateStore(backend, settings), lease=InMemoryLease(LockTable(), run_id), invoker=FakeInvoker(backend, apps),
        cases=cases, old=version(old_number), new=version(new_number), run_id=run_id, sink=LocalSink(Path(args.out)),
        warnings=["OFFLINE SIMULATION: in-memory fakes, not DynamoDB or Lambda. This is not evidence about real AWS."],
        table_info={"name": "in-memory fake", "tag_verified": False}, pair_label=f"OFFLINE {args.pair}", environment="offline-simulation",
        sleep=lambda _s: None,
    )
    if not args.json:
        print("OFFLINE SIMULATION - not an AWS result")
    return _print_summary(report, Path(args.out) / "runs" / run_id, args.json)


# ---------------------------------------------------------------- parser

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="backstep", description="Know what your rollback could destroy before it happens.")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--stack", default=DEFAULT_STACK, help="CloudFormation stack name (default: backstep)")
        p.add_argument("--region", default=None)
        p.add_argument("--json", action="store_true", help="machine-readable output")

    def case_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--cases", default="cases/orders", help="folder of case JSON files")
        p.add_argument("--only", default=None, help="comma-separated case ids")

    def pair_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--old", required=True, help="published version to roll back TO (a number)")
        p.add_argument("--new", required=True, help="published version being rolled back FROM (a number)")

    p = sub.add_parser("run", help="check a rollback on the deployed stack")
    common(p)
    case_args(p)
    pair_args(p)
    p.add_argument("--local", action="store_true", help="run the engine on this machine instead of the runner Lambda")
    p.add_argument("--out", default="reports")
    p.add_argument("--run-id", default=None, help="reuse an id to resume; refused if inputs, versions or code changed")
    p.add_argument("--baseline-runs", type=int, default=2)
    p.add_argument("--wait", type=int, default=1200, help="seconds to wait for the runner")
    p.add_argument("--accept-existing", action="store_true", help="if the run id already finished, show those earlier results instead of refusing")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("preflight", help="verify versions, table and inputs; run nothing")
    common(p)
    case_args(p)
    pair_args(p)
    p.set_defaults(func=cmd_preflight)

    p = sub.add_parser("verify-aws", help="end-to-end checks on the deployed stack; writes an evidence file")
    common(p)
    case_args(p)
    p.add_argument("--versions", default=".backstep-versions.json")
    p.add_argument("--with-runner", action="store_true", help="also run the runner Lambda and check the S3 report")
    p.add_argument("--wait", type=int, default=1200)
    p.add_argument("--out", default="reports")
    p.set_defaults(func=cmd_verify_aws)

    p = sub.add_parser("demo", help="OFFLINE: real engine and handlers against in-memory fakes")
    case_args(p)
    p.add_argument("--pair", choices=("unsafe", "corrected"), default="unsafe")
    p.add_argument("--apps", default="app")
    p.add_argument("--out", default="reports")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("cases", help="case file tools")
    cs = p.add_subparsers(dest="cases_command", required=True)
    v = cs.add_parser("validate")
    case_args(v)
    v.set_defaults(func=cmd_validate)

    p = sub.add_parser("versions", help="list published versions of the target function")
    common(p)
    p.set_defaults(func=cmd_versions)

    p = sub.add_parser("report", help="download a finished run")
    common(p)
    p.add_argument("run_id")
    p.add_argument("--out", default="reports")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("render", help="render a report.json to HTML")
    p.add_argument("report")
    p.add_argument("out")
    p.set_defaults(func=cmd_render)

    p = sub.add_parser("reset-table", help="empty the scratch table (tag-checked)")
    common(p)
    p.add_argument("--yes", action="store_true")
    p.add_argument("--force-lease", action="store_true", help="wipe even if a run holds the table lease (use only if that run is dead)")
    p.set_defaults(func=cmd_reset_table)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except BackstepError as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
