"""Machine-readable report assembly."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Optional, Sequence

from backstep.compare import SEVERITY_ORDER, CaseResult, Verdict
from backstep.config import ENGINE_VERSION, SCHEMA_VERSION
from backstep.gate import Acknowledgement, GateDecision, decide_gate

BOUNDS_STATEMENT = (
    "For the stated versions, seed items and events, one old-version operation after one new-version write "
    "produced the results below. This is not proof of rollback safety. Untested events, longer histories, "
    "concurrent writes, other tables and external side effects are not covered."
)

LIMITATIONS = [
    "Results cover only the supplied versions, seeds and events, and one old operation after one new write.",
    "Events and seeds are written by the developer; Backstep cannot discover events.",
    "A new write equal to the seed value is invisible; a case where the new event changes nothing is reported as INCONCLUSIVE.",
    "Intent cannot be inferred. REVIEW_REQUIRED results need a human decision.",
    "Derived values can look like loss; declare them so they are capped at REVIEW_REQUIRED.",
    "Lists and sets are compared as whole values.",
    "No concurrent writers, no multi-table cases, no streams or TTL, no external side effects.",
    "A function outside a VPC can reach the internet; keep dependencies stubbed and data synthetic.",
    "Warm execution environments may carry state between steps; handlers under test should be stateless.",
    "A small, self-written case set cannot support a false-positive rate.",
    "The table lease uses wall-clock time; large clock differences between the machine running the CLI and the runner can shorten or lengthen a takeover window.",
]


def cases_hash(case_raws: Sequence[Mapping[str, Any]]) -> str:
    text = json.dumps(sorted(case_raws, key=lambda raw: raw["id"]), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_report(
    *,
    run_id: str,
    state: str,
    started_at: str,
    finished_at: Optional[str],
    function_name: str,
    region: Optional[str],
    old_version: Mapping[str, Any],
    new_version: Mapping[str, Any],
    table: Mapping[str, Any],
    warnings: Sequence[str],
    case_docs: Sequence[Mapping[str, Any]],
    acknowledgements: Mapping[str, Sequence[Acknowledgement]],
    not_run: Sequence[str],
    pair_label: Optional[str] = None,
    manifest: Optional[Mapping[str, Any]] = None,
    environment: str = "aws",
    integrity_errors: Sequence[str] = (),
    resumed: Sequence[str] = (),
    lease: Optional[Mapping[str, Any]] = None,
    attempt_id: Optional[str] = None,
) -> dict[str, Any]:
    results = [CaseResult.from_dict(doc["result"]) for doc in case_docs]
    gate: GateDecision = decide_gate(results, acknowledgements, not_run, integrity_errors)
    counts = {verdict.value: 0 for verdict in SEVERITY_ORDER}
    for result in results:
        counts[result.verdict.value] += 1
    return {
        "schema_version": SCHEMA_VERSION,
        "engine_version": ENGINE_VERSION,
        "run_id": run_id,
        "state": state,
        "pair_label": pair_label,
        "started_at": started_at,
        "finished_at": finished_at,
        "function": {"name": function_name, "region": region},
        "versions": {"old": dict(old_version), "new": dict(new_version)},
        "table": dict(table),
        "warnings": list(warnings),
        "gate": gate.to_dict(),
        "counts": counts,
        "cases": [dict(doc) for doc in case_docs],
        "not_run": list(not_run),
        "environment": environment,  # aws | emulator | offline-simulation
        "integrity": {
            "manifest": dict(manifest) if manifest else None,
            "attempt_id": attempt_id,
            "case_attempts": {doc["case"]["id"]: doc.get("attempt_id") for doc in case_docs},
            "resumed_cases": list(resumed),
            "errors": list(integrity_errors),
            "lease": dict(lease) if lease else None,
            "cleanup": {doc["case"]["id"]: doc.get("cleanup") for doc in case_docs},
        },
        "cases_hash": cases_hash([doc["case"] for doc in case_docs]),
        "bounds": BOUNDS_STATEMENT,
        "limitations": LIMITATIONS,
        "verdict_legend": {
            Verdict.PRESERVED.value: "The value survived the old version's operation, or the old version treats it as it normally does.",
            Verdict.POTENTIAL_DROP.value: "A value the new version wrote is gone after the old version ran.",
            Verdict.POTENTIAL_REVERT.value: "A value the new version changed is back to its original value.",
            Verdict.POTENTIAL_OVERWRITE.value: "A value the new version changed now holds a different value.",
            Verdict.REVIEW_REQUIRED.value: "A difference exists that cannot be attributed to loss. A person must decide.",
            Verdict.INCONCLUSIVE.value: "The evidence cannot support a verdict. This is never evidence of safety.",
            Verdict.ROLLBACK_CRASH.value: "The old version fails on the new version's data but succeeds on the original data.",
        },
    }
