"""The counterfactual preservation check: pure comparison and classification.

No I/O, no clock, no randomness. Given what was observed for one case (the seed ``I``, the
baseline runs ``B`` and ``B'``, the new-version write ``W`` and the post-rollback state ``R``),
decide a verdict for every attribute path. The rules are documented in docs/ALGORITHM.md and
every finding records the rule that produced it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional, Sequence

from backstep.errors import InvalidValueError
from backstep.typed import (
    ABSENT,
    Item,
    Value,
    canonical,
    child,
    display,
    equal,
    format_path,
    is_map,
    parse_path,
    to_jsonable,
)

State = dict[str, Optional[Item]]
"""A footprint state: table key -> item, or None when the item is absent."""


class Verdict(str, Enum):
    PRESERVED = "PRESERVED"
    POTENTIAL_DROP = "POTENTIAL_DROP"
    POTENTIAL_REVERT = "POTENTIAL_REVERT"
    POTENTIAL_OVERWRITE = "POTENTIAL_OVERWRITE"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    INCONCLUSIVE = "INCONCLUSIVE"
    ROLLBACK_CRASH = "ROLLBACK_CRASH"


LOSS_VERDICTS = frozenset({Verdict.POTENTIAL_DROP, Verdict.POTENTIAL_REVERT, Verdict.POTENTIAL_OVERWRITE})

# Most severe first.
SEVERITY_ORDER: tuple[Verdict, ...] = (
    Verdict.ROLLBACK_CRASH,
    Verdict.POTENTIAL_DROP,
    Verdict.POTENTIAL_OVERWRITE,
    Verdict.POTENTIAL_REVERT,
    Verdict.REVIEW_REQUIRED,
    Verdict.INCONCLUSIVE,
    Verdict.PRESERVED,
)
_RANK = {verdict: index for index, verdict in enumerate(SEVERITY_ORDER)}


def worst(verdicts: Sequence[Verdict]) -> Verdict:
    if not verdicts:
        return Verdict.PRESERVED
    return min(verdicts, key=lambda verdict: _RANK[verdict])


# ---------------------------------------------------------------- inputs

class Declarations:
    """Developer declarations, each with a mandatory reason.

    * volatile: excluded from the verdict, but listed in the report.
    * derived: still compared; a would-be loss verdict is capped at REVIEW_REQUIRED.

    A declared path also covers every path beneath it.
    """

    def __init__(
        self,
        volatile: Optional[Mapping[str, str]] = None,
        derived: Optional[Mapping[str, str]] = None,
    ) -> None:
        self._volatile = self._parse(volatile or {}, "volatile")
        self._derived = self._parse(derived or {}, "derived")

    @staticmethod
    def _parse(raw: Mapping[str, str], kind: str) -> dict[tuple[str, ...], str]:
        parsed: dict[tuple[str, ...], str] = {}
        for text, reason in raw.items():
            if not isinstance(reason, str) or not reason.strip():
                raise InvalidValueError(f"{kind} path {text!r} needs a non-empty reason")
            path = parse_path(text)
            if not path:
                raise InvalidValueError(f"{kind} path must not be empty")
            parsed[path] = reason.strip()
        return parsed

    @staticmethod
    def _lookup(table: Mapping[tuple[str, ...], str], path: tuple[str, ...]) -> Optional[str]:
        for declared, reason in table.items():
            if path[: len(declared)] == declared:
                return reason
        return None

    def volatile_reason(self, path: tuple[str, ...]) -> Optional[str]:
        return self._lookup(self._volatile, path)

    def derived_reason(self, path: tuple[str, ...]) -> Optional[str]:
        return self._lookup(self._derived, path)

    def to_dict(self) -> dict[str, dict[str, str]]:
        return {
            "volatile": {format_path(path): reason for path, reason in self._volatile.items()},
            "derived": {format_path(path): reason for path, reason in self._derived.items()},
        }


@dataclass
class Observation:
    """Everything observed for one case."""

    case_id: str
    footprint: tuple[str, ...]
    initial: State
    baselines: list[State] = field(default_factory=list)
    new_state: Optional[State] = None
    rollback: Optional[State] = None
    rollback_confirm: Optional[State] = None
    infra_error: Optional[str] = None
    reset_error: Optional[str] = None
    baseline_error: Optional[str] = None
    new_error: Optional[str] = None
    rollback_error: Optional[str] = None
    rollback_error_confirmed: Optional[bool] = None


# ---------------------------------------------------------------- outputs

@dataclass(frozen=True)
class Finding:
    key: str
    path: str  # dotted attribute path; "" means the whole item
    verdict: Verdict
    rule: str
    cause: Optional[str]
    explanation: str
    values: dict[str, str]  # display text per state: I, B, B', W, R
    typed: dict[str, Any]  # JSON-safe typed values per state
    would_be: Optional[Verdict] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "path": self.path,
            "verdict": self.verdict.value,
            "rule": self.rule,
            "cause": self.cause,
            "explanation": self.explanation,
            "values": self.values,
            "typed": self.typed,
            "would_be": self.would_be.value if self.would_be else None,
        }

    @staticmethod
    def from_dict(raw: Mapping[str, Any]) -> Finding:
        would = raw.get("would_be")
        return Finding(
            key=raw["key"], path=raw["path"], verdict=Verdict(raw["verdict"]), rule=raw["rule"],
            cause=raw.get("cause"), explanation=raw["explanation"], values=dict(raw["values"]),
            typed=dict(raw["typed"]), would_be=Verdict(would) if would else None,
        )


@dataclass(frozen=True)
class ExcludedPath:
    key: str
    path: str
    kind: str  # "volatile"
    reason: str
    values: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "path": self.path, "kind": self.kind, "reason": self.reason, "values": self.values}

    @staticmethod
    def from_dict(raw: Mapping[str, Any]) -> ExcludedPath:
        return ExcludedPath(raw["key"], raw["path"], raw["kind"], raw["reason"], dict(raw["values"]))


@dataclass
class CaseResult:
    case_id: str
    verdict: Verdict
    cause: Optional[str]
    findings: list[Finding] = field(default_factory=list)
    excluded: list[ExcludedPath] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    units_compared: int = 0

    def non_preserved(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.verdict is not Verdict.PRESERVED]

    def needs_confirmation(self) -> bool:
        return any(
            finding.verdict in LOSS_VERDICTS or finding.verdict is Verdict.REVIEW_REQUIRED
            for finding in self.findings
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "verdict": self.verdict.value,
            "cause": self.cause,
            "findings": [finding.to_dict() for finding in self.findings],
            "excluded": [excluded.to_dict() for excluded in self.excluded],
            "notes": self.notes,
            "units_compared": self.units_compared,
        }

    @staticmethod
    def from_dict(raw: Mapping[str, Any]) -> CaseResult:
        return CaseResult(
            case_id=raw["case_id"], verdict=Verdict(raw["verdict"]), cause=raw.get("cause"),
            findings=[Finding.from_dict(entry) for entry in raw.get("findings", [])],
            excluded=[ExcludedPath.from_dict(entry) for entry in raw.get("excluded", [])],
            notes=list(raw.get("notes", [])), units_compared=int(raw.get("units_compared", 0)),
        )


# ---------------------------------------------------------------- helpers

def _item_value(item: Optional[Item]) -> Value:
    return ABSENT if item is None else {"M": item}


def _item_equal(left: Optional[Item], right: Optional[Item]) -> bool:
    return equal(_item_value(left), _item_value(right))


def _units(values: Sequence[Value], path: tuple[str, ...]) -> list[tuple[str, ...]]:
    """Comparison units: recurse while the node is a map in every state, otherwise stop (leaf)."""
    if values and all(is_map(value) for value in values):
        names: set[str] = set()
        for value in values:
            assert isinstance(value, dict)
            names.update(value["M"].keys())
        units: list[tuple[str, ...]] = []
        for name in sorted(names):
            units.extend(_units([child(value, name) for value in values], path + (name,)))
        return units
    return [path]


def _at(value: Value, path: tuple[str, ...]) -> Value:
    for part in path:
        value = child(value, part)
    return value


def _evidence(
    initial: Value, baselines: Sequence[Value], new: Value, rollback: Value
) -> tuple[dict[str, str], dict[str, Any]]:
    shown: dict[str, str] = {"I": display(initial)}
    typed: dict[str, Any] = {"I": to_jsonable(initial)}
    for index, baseline in enumerate(baselines):
        label = "B" if index == 0 else "B'" if index == 1 else f"B{index + 1}"
        shown[label] = display(baseline)
        typed[label] = to_jsonable(baseline)
    shown["W"] = display(new)
    typed["W"] = to_jsonable(new)
    shown["R"] = display(rollback)
    typed["R"] = to_jsonable(rollback)
    return shown, typed


def _classify(initial: Value, base: Value, new: Value, rollback: Value) -> tuple[Verdict, str, str]:
    """Rules P2 to P5b for one stable, non-excluded unit. Returns (verdict, rule, explanation)."""
    new_changed = not equal(new, initial)
    old_changed = not equal(base, initial)

    if not new_changed:
        if equal(rollback, base):
            return Verdict.PRESERVED, "P2", "The new version did not change this value, and the old version treats it as it normally does."
        return (
            Verdict.REVIEW_REQUIRED,
            "P3",
            "The new version did not change this value, but the old version handled it differently on the new "
            "version's data than on the original data. A different attribute may be the cause.",
        )

    if not old_changed:
        if equal(rollback, new):
            return Verdict.PRESERVED, "P4a", "The new version changed this value and it survived the old version's operation."
        if rollback is ABSENT:
            return (
                Verdict.POTENTIAL_DROP,
                "P4b",
                "The new version wrote this value. After the old version ran, the attribute is gone. "
                "On the original data the old version leaves it alone.",
            )
        if equal(rollback, initial):
            return (
                Verdict.POTENTIAL_REVERT,
                "P4c",
                "The new version changed this value. After the old version ran, it is back to its original value. "
                "On the original data the old version leaves it alone.",
            )
        return (
            Verdict.POTENTIAL_OVERWRITE,
            "P4d",
            "The new version changed this value. After the old version ran, it holds a different value that is "
            "neither the new version's nor the original. On the original data the old version leaves it alone.",
        )

    if equal(rollback, new):
        return Verdict.PRESERVED, "P5a", "Both versions change this value, and the result equals what the new version wrote."
    return (
        Verdict.REVIEW_REQUIRED,
        "P5b",
        "Both versions change this value, so a difference cannot be attributed to loss. Check which result is correct.",
    )


def _result_for(case_id: str, verdict: Verdict, cause: str, note: str) -> CaseResult:
    return CaseResult(case_id=case_id, verdict=verdict, cause=cause, notes=[note])


# ---------------------------------------------------------------- main entry point

def evaluate_case(obs: Observation, declarations: Optional[Declarations] = None) -> CaseResult:
    """Apply rules E1-E5, I1-I5 and P0-P5b and aggregate to a case verdict."""
    decl = declarations or Declarations()
    cid = obs.case_id

    # E: case-level preconditions
    if obs.infra_error:
        return _result_for(cid, Verdict.INCONCLUSIVE, "INFRA", f"Infrastructure error: {obs.infra_error}")
    if obs.reset_error:
        return _result_for(cid, Verdict.INCONCLUSIVE, "RESET_FAILED", f"State reset failed: {obs.reset_error}")
    if obs.baseline_error:
        return _result_for(cid, Verdict.INCONCLUSIVE, "BASELINE_INVALID", f"The old version failed on the original data: {obs.baseline_error}")
    if obs.new_error:
        return _result_for(cid, Verdict.INCONCLUSIVE, "NEW_EVENT_FAILED", f"The new version failed on the original data: {obs.new_error}")
    if len(obs.baselines) < 2 or obs.new_state is None:
        return _result_for(cid, Verdict.INCONCLUSIVE, "INCOMPLETE", "Not enough observations (two baseline runs and a new-version state are required).")
    if obs.rollback_error:
        if obs.rollback_error_confirmed:
            return _result_for(
                cid, Verdict.ROLLBACK_CRASH, "OLD_VERSION_FAILS_ON_NEW_DATA",
                f"The old version succeeded on the original data but failed twice on the new version's data: {obs.rollback_error}",
            )
        return _result_for(
            cid, Verdict.INCONCLUSIVE, "FLAKY",
            f"The old version failed once on the new version's data but the repeat did not confirm it: {obs.rollback_error}",
        )
    if obs.rollback is None:
        return _result_for(cid, Verdict.INCONCLUSIVE, "INCOMPLETE", "No post-rollback state was captured.")

    result = CaseResult(case_id=cid, verdict=Verdict.PRESERVED, cause=None)
    new_changed = False

    for key in obs.footprint:
        i_item = obs.initial.get(key)
        b_items = [state.get(key) for state in obs.baselines]
        w_item = obs.new_state.get(key)
        r_item = obs.rollback.get(key)
        c_item = obs.rollback_confirm.get(key) if obs.rollback_confirm is not None else None

        if i_item is None and w_item is None and r_item is None and all(b is None for b in b_items):
            continue

        shown, typed = _evidence(_item_value(i_item), [_item_value(b) for b in b_items], _item_value(w_item), _item_value(r_item))

        def item_finding(verdict: Verdict, rule: str, cause: Optional[str], text: str) -> None:
            would: Optional[Verdict] = None
            # Whole-item findings that would block or need review must reproduce: the repeat run of the old
            # version on the new version's data has to agree about whether the item exists afterwards.
            if (
                obs.rollback_confirm is not None
                and (verdict in LOSS_VERDICTS or verdict is Verdict.REVIEW_REQUIRED)
                and (c_item is None) != (r_item is None)  # noqa: B023 - called within the iteration
            ):
                would = verdict
                verdict, rule, cause = Verdict.INCONCLUSIVE, "CONFIRM", "UNSTABLE_ROLLBACK_RESULT"
                text = ("A repeat of the old version's run on the new version's data disagreed about whether this item exists, "
                        "so the whole-item finding is not reproducible.")
            result.findings.append(Finding(key, "", verdict, rule, cause, text, shown, typed, would))  # noqa: B023 - called within the iteration

        if len({b is None for b in b_items}) > 1:
            item_finding(Verdict.INCONCLUSIVE, "P1", "UNSTABLE_BASELINE",
                         "The baseline runs disagree about whether this item exists, so its behaviour cannot be established.")
            continue
        b_item = b_items[0]

        if i_item is not None and b_item is None:
            new_changed = new_changed or not _item_equal(w_item, i_item)
            if r_item is None:
                item_finding(Verdict.PRESERVED, "I1", "INTENTIONAL_DELETE",
                             "The old version deletes this item on the original data too, so deletion is its normal behaviour.")
            else:
                item_finding(Verdict.REVIEW_REQUIRED, "I2", None,
                             "The old version deletes this item on the original data but not on the new version's data.")
            continue
        if w_item is None:
            new_changed = new_changed or i_item is not None
            if r_item is None:
                item_finding(Verdict.PRESERVED, "I3", None, "The new version removed this item and it stays removed.")
            else:
                item_finding(Verdict.REVIEW_REQUIRED, "I4", None,
                             "The new version removed this item, but the old version brought it back.")
            continue
        if r_item is None:
            new_changed = new_changed or not _item_equal(w_item, i_item)
            item_finding(Verdict.POTENTIAL_DROP, "I5", None,
                         "The whole item exists after the new version's write and is gone after the old version ran, "
                         "although the old version normally keeps it.")
            continue

        # Unit-level rules
        i_val, w_val, r_val = _item_value(i_item), _item_value(w_item), _item_value(r_item)
        b_vals = [_item_value(b) for b in b_items]
        c_val = _item_value(c_item) if obs.rollback_confirm is not None else None
        for path in _units([i_val, *b_vals, w_val, r_val], ()):
            result.units_compared += 1
            i_at = _at(i_val, path)
            b_at = [_at(b, path) for b in b_vals]
            w_at = _at(w_val, path)
            r_at = _at(r_val, path)
            path_text = format_path(path)
            shown, typed = _evidence(i_at, b_at, w_at, r_at)

            reason = decl.volatile_reason(path)
            if reason is not None:
                result.excluded.append(ExcludedPath(key, path_text, "volatile", reason, shown))
                continue

            if not equal(w_at, i_at):
                new_changed = True

            if all(equal(i_at, value) for value in [*b_at, w_at, r_at]):
                continue  # nothing differs anywhere: not interesting

            if any(not equal(b_at[0], other) for other in b_at[1:]):
                result.findings.append(Finding(
                    key, path_text, Verdict.INCONCLUSIVE, "P1", "UNSTABLE_BASELINE",
                    "The old version produced different results on two identical baseline runs, so its normal behaviour "
                    "for this value cannot be established. Declare the path volatile with a reason, or make the code deterministic.",
                    shown, typed))
                continue

            verdict, rule, text = _classify(i_at, b_at[0], w_at, r_at)
            would_be: Optional[Verdict] = None
            cause: Optional[str] = None

            if verdict in LOSS_VERDICTS and decl.derived_reason(path) is not None:
                would_be = verdict
                verdict = Verdict.REVIEW_REQUIRED
                rule = "CAP"
                cause = "DERIVED"
                text = (f"Declared derived ({decl.derived_reason(path)}). Without the declaration this would be "
                        f"{would_be.value}. Check that the old version's result is consistent with the data contract.")

            if c_val is not None and (verdict in LOSS_VERDICTS or verdict is Verdict.REVIEW_REQUIRED):
                if not equal(_at(c_val, path), r_at):
                    would_be = would_be or verdict
                    verdict = Verdict.INCONCLUSIVE
                    rule = "CONFIRM"
                    cause = "UNSTABLE_ROLLBACK_RESULT"
                    text = "A repeat of the old version's run on the new version's data gave a different result, so the finding is not reproducible."

            result.findings.append(Finding(key, path_text, verdict, rule, cause, text, shown, typed, would_be))

    result.verdict = worst([finding.verdict for finding in result.findings])
    if result.verdict is Verdict.PRESERVED and not new_changed:
        result.verdict = Verdict.INCONCLUSIVE
        result.cause = "NO_EFFECT"
        result.notes.append(
            "The new version's event changed nothing outside excluded paths, so this case exercised nothing. "
            "It is not evidence of safety. Choose a seed that differs from what the new event writes."
        )
    elif result.verdict is Verdict.INCONCLUSIVE:
        causes = [finding.cause for finding in result.findings if finding.verdict is Verdict.INCONCLUSIVE and finding.cause]
        result.cause = causes[0] if causes else None
    return result


def canonical_state(state: State) -> str:
    """Deterministic text for a whole footprint state (used for repeatability checks)."""
    parts = []
    for key in sorted(state):
        parts.append(f"{key}={canonical(_item_value(state[key]))}")
    return "\n".join(parts)
