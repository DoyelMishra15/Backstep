"""Attempts: every start of a run carries a unique attempt id, and a caller only accepts results of *its* attempt.

A run id names the experiment (versions + inputs). It can be started more than once: a retry after a crash, a
duplicate async delivery, a second operator. Reading ``runs/<run_id>/status.json`` or ``report.json`` after
starting a run is therefore not enough, because those files may belong to an earlier attempt. Instead:

* the caller generates a fresh attempt id and sends it in the event;
* the runner writes ``runs/<run_id>/attempts/<attempt_id>.json`` (STARTED, then one terminal state);
* the caller waits for *that* record and only then fetches the report, which must carry the same attempt id,
  match the digest recorded in the attempt record, and be bound to the manifest the caller expects.

A run that was already finished is reported as ``DUPLICATE_COMPLETE``: no new execution happened, and the caller
must opt in (``--accept-existing``) before showing the earlier attempt's results.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any, Callable, Mapping, Optional

from backstep.errors import BackstepError, StaleRunError

ATTEMPT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{7,63}$")

EXECUTED_STATES = ("COMPLETE", "PARTIAL", "CLEANUP_FAILED")  # this attempt ran the cases and published a report
TERMINAL_STATES = (*EXECUTED_STATES, "FAILED", "REJECTED", "DUPLICATE_IGNORED", "DUPLICATE_COMPLETE")


def new_attempt_id() -> str:
    return uuid.uuid4().hex


def validate_attempt_id(value: object) -> str:
    if not isinstance(value, str) or not ATTEMPT_ID_RE.fullmatch(value):
        raise BackstepError("attempt_id must be 8-64 characters of lowercase letters, digits and '-'")
    return value


def attempt_key(run_id: str, attempt_id: str) -> str:
    return f"runs/{run_id}/attempts/{validate_attempt_id(attempt_id)}.json"


def doc_digest(doc: Mapping[str, Any]) -> str:
    """SHA-256 over the canonical JSON of a document, excluding its own ``doc_digest`` field."""
    body = {key: value for key, value in doc.items() if key != "doc_digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def record_attempt(sink: Any, run_id: str, attempt_id: str, state: str, **fields: Any) -> dict[str, Any]:
    """Write (or advance) this attempt's record. Terminal records are never overwritten by a later delivery."""
    key = attempt_key(run_id, attempt_id)
    existing = sink.get_json(key)
    if isinstance(existing, dict) and existing.get("state") in TERMINAL_STATES:
        return existing
    record = {
        "run_id": run_id, "attempt_id": attempt_id, "state": state, "started_at": (existing or {}).get("started_at", _now()),
        "updated_at": _now(), "manifest_digest": None, "report_digest": None, "error": None, "reused_attempt": None,
        **{k: v for k, v in (existing or {}).items() if k in ("manifest_digest",) and v},
        **fields,
    }
    sink.put_json(key, record)
    return record


class AttemptTimeout(BackstepError):
    """The runner did not report a terminal state for this attempt in time."""


def wait_for_attempt(
    sink: Any, run_id: str, attempt_id: str, *, timeout: float, poll: float = 5.0, stalled_after: float = 600.0,
    on_progress: Optional[Callable[[dict[str, Any]], None]] = None, sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Block until *this attempt's* record is terminal. Records and status of other attempts are ignored."""
    deadline = clock() + timeout
    last_change = clock()
    last_seen = ""
    while clock() < deadline:
        record = sink.get_json(attempt_key(run_id, attempt_id))
        status = sink.get_json(f"runs/{run_id}/status.json")
        if isinstance(record, dict) and record.get("attempt_id") == attempt_id:
            if record.get("state") in TERMINAL_STATES:
                return record
            progress = status if isinstance(status, dict) and status.get("attempt_id") == attempt_id else {}
            marker = json.dumps([record.get("state"), progress.get("current_case"), progress.get("updated_at")])
            if marker != last_seen:
                last_seen, last_change = marker, clock()
                if on_progress:
                    on_progress({**record, **{k: progress.get(k) for k in ("cases_done", "cases_total", "current_case")}})
            elif clock() - last_change > stalled_after:
                raise AttemptTimeout(
                    f"the runner has not progressed for {int(stalled_after)}s (it may have been killed). After the table lease expires, inspect the "
                    "scratch table, run 'backstep reset-table', then start again with a new run id."
                )
        sleep(poll)
    raise AttemptTimeout(f"no result for attempt {attempt_id} yet; check later with: backstep report {run_id}")


def accept_report(
    sink: Any, record: Mapping[str, Any], *, expected_manifest_digest: Optional[str], allow_reused: bool = False,
) -> dict[str, Any]:
    """Fetch the report for a terminal attempt and prove it belongs to that attempt (or is an explicitly accepted reuse)."""
    run_id, attempt_id, state = str(record["run_id"]), str(record["attempt_id"]), record.get("state")
    reused = state == "DUPLICATE_COMPLETE"
    if state not in EXECUTED_STATES and not (reused and allow_reused):
        raise StaleRunError(
            f"attempt {attempt_id} did not execute the run (state {state}); the stored results belong to an earlier attempt "
            "and are not accepted. Use a new run id, or --accept-existing to look at the earlier results."
        )
    report = sink.get_json(f"runs/{run_id}/report.json")
    if not isinstance(report, dict):
        raise StaleRunError(f"attempt {attempt_id} reports {state} but runs/{run_id}/report.json is missing")
    if record.get("report_digest") != doc_digest(report):
        raise StaleRunError("the stored report does not match the digest the runner recorded for this attempt (replaced or altered)")
    integrity = report.get("integrity", {})
    produced_by = integrity.get("attempt_id")
    if reused:
        if produced_by != record.get("reused_attempt"):
            raise StaleRunError("the stored report was not produced by the attempt the runner says it reused")
    elif produced_by != attempt_id:
        raise StaleRunError(f"the stored report was produced by attempt {produced_by}, not by this attempt ({attempt_id})")
    digest = (integrity.get("manifest") or {}).get("digest")
    if expected_manifest_digest is not None and digest != expected_manifest_digest:
        raise StaleRunError("the stored report is bound to different Lambda versions or inputs than this request")
    if digest != record.get("manifest_digest"):
        raise StaleRunError("the stored report's manifest differs from the one recorded for this attempt")
    return report
