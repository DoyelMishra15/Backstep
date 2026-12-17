"""Run a whole check: all cases for one (old, new) pair, with isolation, integrity and reports.

The same code runs inside the runner Lambda (S3 sink, real clients), on a developer machine
(local sink) and in tests (fakes). Guarantees:

* one run at a time per scratch table (lease), checked before every step;
* results are bound to versions, code hashes, inputs and engine by a manifest; stale results are rejected;
* the table must start clean and is verified clean after every case, else the run stops;
* results are written per case, so a timeout yields a PARTIAL run, never a silent success.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime
from typing import Any, Callable, Mapping, Optional, Sequence

from backstep.attempt import EXECUTED_STATES, doc_digest, new_attempt_id, record_attempt, validate_attempt_id  # noqa: F401 - doc_digest re-exported
from backstep.cases import Case, parse_case
from backstep.compare import CaseResult
from backstep.config import Settings
from backstep.errors import BackstepError, DuplicateEventError, LockHeldError, LockLostError, SafetyError, StaleRunError
from backstep.experiment import CaseRun, Experiment
from backstep.invoker import Invoker
from backstep.lock import Lease
from backstep.manifest import RunManifest, build_manifest, case_hash, require_fresh
from backstep.preflight import VersionInfo
from backstep.report_html import render_html
from backstep.report_json import build_report
from backstep.sink import ResultSink
from backstep.state import StateStore

LOG = logging.getLogger("backstep.runner")
_RUN_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")
MANIFEST_KEY = "manifest.json"


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        raise SafetyError("run_id must match ^[a-zA-Z0-9_-]{8,64}$")
    return run_id


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _case_doc(case: Case, run: CaseRun, manifest_digest: str, attempt_id: str = "") -> dict[str, Any]:
    case_raw = dict(case.raw)
    case_raw["title"] = case.title
    case_raw["declarations"] = case.declarations_raw
    doc: dict[str, Any] = {
        "case": case_raw,
        "case_hash": case_hash(case),
        "manifest_digest": manifest_digest,
        "attempt_id": attempt_id,
        "result": run.result.to_dict(),
        "states": run.states,
        "invocations": run.invocations,
        "duration_s": round(run.duration_s, 3),
        "cleanup": run.cleanup,
    }
    doc["doc_digest"] = doc_digest(doc)
    return doc


def validate_stored_case(doc: Mapping[str, Any], case: Case, manifest: RunManifest) -> bool:
    """Decide whether a stored case result can be reused on resume.

    Returns True to reuse it, False to discard it and run the case again (a case whose cleanup was not proven is
    never reused). Raises StaleRunError when the document is not bound to this run or has been altered.
    """
    cid = case.id
    if doc.get("manifest_digest") != manifest.digest or doc.get("case_hash") != case_hash(case):
        raise StaleRunError(f"stored result for case {cid!r} is not bound to this run's manifest; use a new run id")
    if doc.get("doc_digest") != doc_digest(doc):
        raise StaleRunError(f"stored result for case {cid!r} does not match its digest (altered or truncated); use a new run id")
    try:
        CaseResult.from_dict(doc["result"])
    except (KeyError, TypeError, ValueError) as exc:
        raise StaleRunError(f"stored result for case {cid!r} cannot be read: {exc}") from exc
    allowed = {manifest.data["old"]["number"], manifest.data["new"]["number"]}
    for invocation in doc.get("invocations", []):
        if invocation.get("version") not in allowed or invocation.get("executed_version") != invocation.get("version"):
            raise StaleRunError(f"stored result for case {cid!r} records an invocation of an unexpected version")
    cleanup = doc.get("cleanup") or {}
    return bool(cleanup.get("ok")) and bool(cleanup.get("verified_empty"))


def check_resume(sink: ResultSink, run_id: str, manifest: RunManifest, cases: Sequence[Case]) -> None:
    """Raise StaleRunError if results already stored under this run id do not belong to ``manifest``."""
    prefix = f"runs/{run_id}"
    stored = sink.get_json(f"{prefix}/{MANIFEST_KEY}")
    if stored is None:
        orphans = [case.id for case in cases if sink.exists(f"{prefix}/cases/{case.id}.json")]
        if orphans:
            raise StaleRunError(f"run {run_id!r} has case results but no manifest ({orphans}); they cannot be trusted. Use a new run id.")
        return
    require_fresh(stored, manifest, run_id)


def _completed_report(sink: ResultSink, prefix: str, manifest: RunManifest, cases: Sequence[Case]) -> Optional[dict[str, Any]]:
    """The stored report when this run id already finished (COMPLETE) with exactly this manifest, else None.

    The stored report and every stored case result are verified (digests, manifest binding, cleanup proof) before
    they are trusted; anything altered raises StaleRunError instead of being returned.
    """
    status = sink.get_json(f"{prefix}/status.json")
    if not isinstance(status, dict) or status.get("state") != "COMPLETE" or status.get("manifest_digest") != manifest.digest:
        return None
    report = sink.get_json(f"{prefix}/report.json")
    if not isinstance(report, dict) or report.get("integrity", {}).get("manifest", {}).get("digest") != manifest.digest:
        raise StaleRunError(f"run {manifest.data['run_id']!r} is marked COMPLETE but its report is missing or not bound to this manifest")
    if status.get("report_digest") != doc_digest(report):
        raise StaleRunError(f"the stored report of run {manifest.data['run_id']!r} does not match its recorded digest (altered); use a new run id")
    for case in cases:
        doc = sink.get_json(f"{prefix}/cases/{case.id}.json")
        if doc is None:
            raise StaleRunError(f"run {manifest.data['run_id']!r} is marked COMPLETE but the result for case {case.id!r} is missing")
        if not validate_stored_case(doc, case, manifest):
            raise StaleRunError(f"stored result for case {case.id!r} has no proven cleanup; use a new run id")
    return report


def run_check(
    *,
    settings: Settings,
    store: StateStore,
    invoker: Invoker,
    lease: Lease,
    cases: Sequence[Case],
    old: VersionInfo,
    new: VersionInfo,
    run_id: str,
    sink: ResultSink,
    warnings: Sequence[str] = (),
    table_info: Optional[Mapping[str, Any]] = None,
    region: Optional[str] = None,
    pair_label: Optional[str] = None,
    environment: str = "aws",
    seconds_left: Optional[Callable[[], float]] = None,
    sleep: Callable[[float], None] = time.sleep,
    attempt_id: Optional[str] = None,
) -> dict[str, Any]:
    """Run every case under the table lease, write results under runs/<run_id>/, return the report.

    ``attempt_id`` identifies this start of the run (generated when omitted); the report and every case result this
    attempt produces carry it, so a caller can tell its own results from an earlier attempt's.
    """
    validate_run_id(run_id)
    attempt_id = validate_attempt_id(attempt_id) if attempt_id else new_attempt_id()
    if len(cases) > settings.max_cases:
        raise SafetyError(f"{len(cases)} cases exceed the limit of {settings.max_cases}")
    if len({case.id for case in cases}) != len(cases):
        raise SafetyError("duplicate case ids")
    manifest = build_manifest(settings, run_id, old, new, cases)
    prefix = f"runs/{run_id}"

    check_resume(sink, run_id, manifest, cases)  # stale or untrusted stored results are rejected before anything else
    stored_report = _completed_report(sink, prefix, manifest, cases)
    if stored_report is not None:
        LOG.info("run %s already completed with this manifest; duplicate event ignored", run_id)
        return {**stored_report, "duplicate_event": True}

    try:
        lease.acquire()  # LockHeldError if another run owns the table
    except LockHeldError as exc:
        if getattr(exc, "owner", None) == run_id:
            raise DuplicateEventError(f"run {run_id!r} is already executing (duplicate delivery); ignoring this event", owner=run_id) from exc
        raise
    try:
        return _run_locked(
            settings, store, invoker, lease, cases, old, new, run_id, sink, manifest, prefix, list(warnings),
            dict(table_info or {"name": settings.table_name, "tag_verified": True}), region, pair_label, environment, seconds_left, sleep, attempt_id,
        )
    finally:
        released = lease.release()
        if not released:
            LOG.warning("the table lease was not ours at release time")


def _run_locked(
    settings: Settings, store: StateStore, invoker: Invoker, lease: Lease, cases: Sequence[Case], old: VersionInfo, new: VersionInfo,
    run_id: str, sink: ResultSink, manifest: RunManifest, prefix: str, warnings: list[str], table: dict[str, Any], region: Optional[str],
    pair_label: Optional[str], environment: str, seconds_left: Optional[Callable[[], float]], sleep: Callable[[float], None],
    attempt_id: str,
) -> dict[str, Any]:
    started = _now()
    check_resume(sink, run_id, manifest, cases)  # stale results are rejected before anything is touched
    sink.put_json(f"{prefix}/{MANIFEST_KEY}", manifest.to_dict())

    leftovers = store.leftovers()
    if leftovers:
        raise SafetyError(
            f"the scratch table is not clean at start ({len(leftovers)} item(s), e.g. {leftovers[:3]}); "
            "a previous run may have failed. Inspect it, then run 'backstep reset-table'."
        )

    ack_by_case = {case.id: list(case.acknowledged) for case in cases}
    docs: dict[str, dict[str, Any]] = {}
    resumed: list[str] = []
    integrity_errors: list[str] = []
    experiment = Experiment(settings, store, invoker, old.number, new.number, sleep=sleep, guard=lease.renew)

    def status(state: str, current: Optional[str] = None, error: Optional[str] = None, report_digest: Optional[str] = None) -> None:
        sink.put_json(f"{prefix}/status.json", {
            "run_id": run_id, "state": state, "current_case": current, "error": error, "manifest_digest": manifest.digest,
            "cases_total": len(cases), "cases_done": len(docs), "updated_at": _now(), "report_digest": report_digest,
            "attempt_id": attempt_id,
        })

    stopped_early = False
    cleanup_failed = False
    try:
        for case in cases:
            existing = sink.get_json(f"{prefix}/cases/{case.id}.json")
            if existing is not None:
                if validate_stored_case(existing, case, manifest):
                    docs[case.id] = existing
                    resumed.append(case.id)
                    continue
                LOG.warning("case %s was stored without a proven cleanup; running it again", case.id)
            if seconds_left is not None and seconds_left() < settings.start_reserve_seconds:
                stopped_early = True
                break
            status("RUNNING", case.id)
            run = experiment.run(case)
            doc = _case_doc(case, run, manifest.digest, attempt_id)
            docs[case.id] = doc
            sink.put_json(f"{prefix}/cases/{case.id}.json", doc)
            if not run.cleanup["ok"]:
                cleanup_failed = True
                integrity_errors.append(f"cleanup failed after case {case.id}: {run.cleanup['error']}")
                break
    except (LockLostError, StaleRunError):
        raise
    except BackstepError as exc:
        status("FAILED", error=str(exc))
        raise

    # final proof that the table is empty
    if not cleanup_failed:
        try:
            lease.renew()
            remaining = store.leftovers()
        except LockLostError:
            raise
        except BackstepError as exc:
            remaining, cleanup_failed = [], True
            integrity_errors.append(f"final cleanup check failed: {exc}")
        else:
            if remaining:
                cleanup_failed = True
                integrity_errors.append(f"scratch table not empty at end of run: {remaining[:5]}")

    not_run = [case.id for case in cases if case.id not in docs]
    state = "CLEANUP_FAILED" if cleanup_failed else ("COMPLETE" if not not_run else "PARTIAL")
    if stopped_early:
        warnings.append("stopped early: not enough time left")
    ordered = [docs[case.id] for case in cases if case.id in docs]
    report = build_report(
        run_id=run_id, state=state, started_at=started, finished_at=_now(),
        function_name=settings.target_function, region=region,
        old_version=old.to_dict(), new_version=new.to_dict(), table=table, warnings=warnings,
        case_docs=ordered, acknowledgements=ack_by_case, not_run=not_run, pair_label=pair_label,
        manifest=manifest.to_dict(), environment=environment, integrity_errors=integrity_errors, resumed=resumed, lease=lease.describe(), attempt_id=attempt_id,
    )
    sink.put_json(f"{prefix}/report.json", report)
    sink.put_text(f"{prefix}/report.html", render_html(report), "text/html; charset=utf-8")
    sink.put_json(f"{prefix}/summary.json", {
        "run_id": run_id, "state": state, "gate": report["gate"], "counts": report["counts"],
        "pair": [old.number, new.number], "not_run": not_run, "manifest_digest": manifest.digest,
    })
    status(state, report_digest=doc_digest(report))
    if cleanup_failed:
        LOG.error("run %s stopped: %s", run_id, "; ".join(integrity_errors))
    return report


def execute(
    event: dict[str, Any],
    *,
    settings: Settings,
    ddb: Any,
    lam: Any,
    s3: Any,
    account: str,
    region: Optional[str],
    seconds_left: Optional[Callable[[], float]] = None,
    sleep: Callable[[float], None] = time.sleep,
    environment: str = "aws",
) -> dict[str, Any]:
    """The runner's whole job, with injected clients so it can be tested without Lambda."""
    from dataclasses import replace

    from backstep.attempt import TERMINAL_STATES, attempt_key
    from backstep.invoker import LambdaInvoker
    from backstep.lock import DynamoLease
    from backstep.preflight import preflight
    from backstep.sink import S3Sink
    from backstep.state import DynamoStateStore, verify_scratch_table

    run_id = validate_run_id(event.get("run_id", ""))
    attempt_id = validate_attempt_id(event.get("attempt_id"))
    sink = S3Sink(s3, settings.bucket, expected_owner=account)

    prior = sink.get_json(attempt_key(run_id, attempt_id))
    if isinstance(prior, dict) and prior.get("state") in TERMINAL_STATES:
        LOG.info("attempt %s of run %s was already processed (%s); redelivery ignored", attempt_id, run_id, prior["state"])
        return {"run_id": run_id, "attempt_id": attempt_id, "state": prior["state"], "gate": None, "duplicate": True}
    record_attempt(sink, run_id, attempt_id, "STARTED")

    def finish(state: str, **fields: Any) -> None:
        try:
            record_attempt(sink, run_id, attempt_id, state, finished_at=_now(), **fields)
        except Exception:  # noqa: BLE001 - the original error matters more than a failure to record it
            LOG.exception("could not record the outcome of attempt %s", attempt_id)

    try:
        unknown = set(event) - {"run_id", "attempt_id", "old_version", "new_version", "baseline_runs", "pair_label"}
        if unknown:
            raise SafetyError(f"unexpected event fields: {sorted(unknown)}")
        raw_cases = sink.get_json(f"inputs/{run_id}/cases.json")
        if not isinstance(raw_cases, list) or not raw_cases:
            raise SafetyError("inputs/<run_id>/cases.json is missing or empty")
        cases = [parse_case(raw, f"case {index}") for index, raw in enumerate(raw_cases)]
        if "baseline_runs" in event:
            settings = replace(settings, baseline_runs=int(event["baseline_runs"]))
        table = verify_scratch_table(ddb, settings)
        old, new, warnings = preflight(lam, settings, str(event.get("old_version")), str(event.get("new_version")))
        report = run_check(
            settings=settings, store=DynamoStateStore(ddb, settings), lease=DynamoLease(ddb, settings, run_id),
            invoker=LambdaInvoker(lam, settings.target_function, settings.require_executed_version),
            cases=cases, old=old, new=new, run_id=run_id, sink=sink, warnings=warnings,
            table_info=table, region=region, pair_label=event.get("pair_label"), environment=environment,
            seconds_left=seconds_left, sleep=sleep, attempt_id=attempt_id,
        )
        duplicate = bool(report.get("duplicate_event"))
        stored = {k: v for k, v in report.items() if k != "duplicate_event"}
        finish(
            "DUPLICATE_COMPLETE" if duplicate else str(report["state"]),
            manifest_digest=report["integrity"]["manifest"]["digest"], report_digest=doc_digest(stored),
            reused_attempt=report["integrity"].get("attempt_id") if duplicate else None,
        )
        return {"run_id": run_id, "attempt_id": attempt_id, "state": report["state"], "gate": report["gate"]["decision"], "duplicate": duplicate}
    except DuplicateEventError as exc:
        LOG.warning("%s", exc)  # at-least-once delivery: leave the running run's status and results alone
        finish("DUPLICATE_IGNORED", error=str(exc))
        return {"run_id": run_id, "attempt_id": attempt_id, "state": "DUPLICATE_IGNORED", "gate": None, "duplicate": True}
    except (StaleRunError, LockHeldError) as exc:
        # never overwrite the status or results of the run that already exists
        LOG.error("rejected: %s", exc)
        message = f"{type(exc).__name__}: {exc}"
        sink.put_json(f"rejections/{run_id}-{attempt_id}.json", {"run_id": run_id, "attempt_id": attempt_id, "error": message, "at": _now()})
        finish("REJECTED", error=message)
        raise
    except Exception as exc:
        LOG.exception("run failed")
        message = f"{type(exc).__name__}: {exc}"
        status = sink.get_json(f"runs/{run_id}/status.json")
        if not isinstance(status, dict) or status.get("attempt_id") in (None, attempt_id) and status.get("state") != "COMPLETE":
            # only the attempt that owns the status may mark it failed; a finished run is never overwritten
            sink.put_json(f"runs/{run_id}/status.json", {"run_id": run_id, "attempt_id": attempt_id, "state": "FAILED", "error": message, "updated_at": _now()})
        finish("FAILED", error=message)
        raise


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:  # pragma: no cover - thin wrapper, needs AWS
    """Entry point of the runner function. Names come from the environment, not the event."""
    import boto3

    from backstep.invoker import lambda_client_config

    settings = Settings.from_env()
    return execute(
        event, settings=settings, ddb=boto3.client("dynamodb"), lam=boto3.client("lambda", config=lambda_client_config(settings.invoke_timeout_seconds)),
        s3=boto3.client("s3"), account=str(context.invoked_function_arn).split(":")[4], region=boto3.session.Session().region_name,
        seconds_left=lambda: context.get_remaining_time_in_millis() / 1000.0,
    )
