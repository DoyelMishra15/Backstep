"""Run manifest: what a run's results are bound to.

Results are only valid for the exact function versions, code hashes, configuration, test inputs,
settings and engine that produced them. On resume, a stored manifest that differs from the current
one means the stored results are stale and the run is rejected (fail closed).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from backstep.cases import Case
from backstep.config import ENGINE_VERSION, SCHEMA_VERSION, Settings
from backstep.errors import StaleRunError
from backstep.preflight import VersionInfo


def _digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def case_hash(case: Case) -> str:
    """Hash of everything that can change a case's observations or verdict (not title, notes or expectations)."""
    raw = case.raw
    return _digest({
        "id": case.id, "seeds": raw.get("seeds"), "new_event": raw.get("new_event"), "old_event": raw.get("old_event"),
        "declarations": case.declarations_raw,
    })


@dataclass(frozen=True)
class RunManifest:
    data: dict[str, Any]
    digest: str

    def to_dict(self) -> dict[str, Any]:
        return {"data": self.data, "digest": self.digest}

    @staticmethod
    def from_dict(raw: Mapping[str, Any]) -> RunManifest:
        data = dict(raw["data"])
        if _digest(data) != raw.get("digest"):
            raise StaleRunError("stored manifest is corrupt (digest mismatch)")
        return RunManifest(data, str(raw["digest"]))


def _version_binding(info: VersionInfo) -> dict[str, str]:
    return {
        "number": info.number, "code_sha256": info.code_sha256, "config_fingerprint": info.config_fingerprint,
        "function_arn": info.function_arn, "revision_id": info.revision_id, "timeout_s": str(info.timeout_s),
    }


def build_manifest(settings: Settings, run_id: str, old: VersionInfo, new: VersionInfo, cases: Sequence[Case]) -> RunManifest:
    data = {
        "engine_version": ENGINE_VERSION,
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "function": settings.target_function,
        "table_arn": settings.table_arn,
        "key_attribute": settings.key_attribute,
        "baseline_runs": settings.baseline_runs,
        "invoke_timeout_seconds": settings.invoke_timeout_seconds,
        "require_executed_version": settings.require_executed_version,
        "case_order": [case.id for case in cases],
        "old": _version_binding(old),
        "new": _version_binding(new),
        "cases": {case.id: case_hash(case) for case in cases},
    }
    return RunManifest(data, _digest(data))


def diff_manifests(stored: RunManifest, current: RunManifest) -> list[str]:
    """Human-readable differences that make stored results stale. Empty when they match."""
    problems: list[str] = []
    for key in ("engine_version", "schema_version", "function", "table_arn", "key_attribute", "baseline_runs",
                "invoke_timeout_seconds", "require_executed_version", "case_order"):
        if stored.data.get(key) != current.data.get(key):
            problems.append(f"{key}: stored {stored.data.get(key)!r}, now {current.data.get(key)!r}")
    for side in ("old", "new"):
        for field_name in ("number", "code_sha256", "config_fingerprint", "function_arn", "revision_id", "timeout_s"):
            before, after = stored.data[side].get(field_name), current.data[side].get(field_name)
            if before != after:
                problems.append(f"{side} version {field_name}: stored {str(before)[:16]!r}, now {str(after)[:16]!r}")
    stored_cases, now_cases = stored.data["cases"], current.data["cases"]
    for cid in sorted(set(stored_cases) | set(now_cases)):
        if stored_cases.get(cid) != now_cases.get(cid):
            state = "added" if cid not in stored_cases else "removed" if cid not in now_cases else "changed"
            problems.append(f"case {cid}: {state}")
    return problems


def require_fresh(stored: Optional[Mapping[str, Any]], current: RunManifest, run_id: str) -> None:
    """Raise StaleRunError unless the stored manifest (if any) matches the current one exactly."""
    if stored is None:
        return
    problems = diff_manifests(RunManifest.from_dict(stored), current)
    if problems:
        raise StaleRunError(
            f"run {run_id!r} already has results bound to different inputs; use a new run id. " + "; ".join(problems)
        )
