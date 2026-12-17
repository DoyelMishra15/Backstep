"""Gate decision: turn case results into PASS, FAIL, NEEDS_ACKNOWLEDGEMENT or INCOMPLETE.

The policy is deliberately conservative: potential loss and rollback crashes fail the gate;
review and inconclusive results need an explicit, recorded acknowledgement with a reason.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from backstep.compare import LOSS_VERDICTS, CaseResult, Verdict
from backstep.errors import InvalidValueError


@dataclass(frozen=True)
class Acknowledgement:
    verdict: Verdict
    reason: str
    path: Optional[str] = None
    cause: Optional[str] = None

    @staticmethod
    def from_dict(raw: Mapping[str, Any]) -> Acknowledgement:
        try:
            verdict = Verdict(raw["verdict"])
        except (KeyError, ValueError) as exc:
            raise InvalidValueError(f"acknowledgement needs a valid 'verdict': {raw!r}") from exc
        if verdict not in (Verdict.REVIEW_REQUIRED, Verdict.INCONCLUSIVE):
            raise InvalidValueError("only REVIEW_REQUIRED and INCONCLUSIVE results can be acknowledged")
        reason = raw.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidValueError(f"acknowledgement needs a non-empty reason: {raw!r}")
        return Acknowledgement(verdict, reason.strip(), raw.get("path"), raw.get("cause"))

    def matches(self, verdict: Verdict, path: Optional[str], cause: Optional[str]) -> bool:
        if verdict is not self.verdict:
            return False
        if self.path is not None and self.path != path:
            return False
        if self.cause is not None and self.cause != cause:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {"verdict": self.verdict.value, "reason": self.reason, "path": self.path, "cause": self.cause}


@dataclass
class GateDecision:
    decision: str  # PASS | FAIL | NEEDS_ACKNOWLEDGEMENT | INCOMPLETE
    reasons: list[str] = field(default_factory=list)
    acknowledged: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"decision": self.decision, "reasons": self.reasons, "acknowledged": self.acknowledged}


def decide_gate(
    results: Sequence[CaseResult],
    acknowledgements: Mapping[str, Sequence[Acknowledgement]],
    not_run: Sequence[str] = (),
    integrity_errors: Sequence[str] = (),
) -> GateDecision:
    failures: list[str] = []
    open_items: list[str] = []
    acknowledged: list[str] = []

    for result in results:
        acks = acknowledgements.get(result.case_id, ())
        if result.verdict is Verdict.ROLLBACK_CRASH:
            failures.append(f"{result.case_id}: ROLLBACK_CRASH ({result.cause})")
            continue
        for finding in result.findings:
            if finding.verdict in LOSS_VERDICTS:
                failures.append(f"{result.case_id}: {finding.verdict.value} at '{finding.path or '(whole item)'}'")
            elif finding.verdict in (Verdict.REVIEW_REQUIRED, Verdict.INCONCLUSIVE):
                label = f"{result.case_id}: {finding.verdict.value} at '{finding.path or '(whole item)'}'"
                if any(ack.matches(finding.verdict, finding.path, finding.cause) for ack in acks):
                    acknowledged.append(label)
                else:
                    open_items.append(label)
        if result.verdict is Verdict.INCONCLUSIVE and not any(f.verdict is Verdict.INCONCLUSIVE for f in result.findings):
            label = f"{result.case_id}: INCONCLUSIVE ({result.cause})"
            if any(ack.matches(Verdict.INCONCLUSIVE, None, result.cause) for ack in acks):
                acknowledged.append(label)
            else:
                open_items.append(label)

    if failures:
        return GateDecision("FAIL", failures + list(integrity_errors) + open_items, acknowledged)
    if integrity_errors:
        return GateDecision("INCOMPLETE", list(integrity_errors) + open_items, acknowledged)
    if not_run:
        return GateDecision("INCOMPLETE", [f"not run: {', '.join(not_run)}"] + open_items, acknowledged)
    if open_items:
        return GateDecision("NEEDS_ACKNOWLEDGEMENT", open_items, acknowledged)
    return GateDecision("PASS", [], acknowledged)
