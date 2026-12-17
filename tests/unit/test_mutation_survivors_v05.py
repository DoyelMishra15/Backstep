"""Tests written after mutation testing (tools/mutation_check.py) showed branches the earlier suites never pinned down.

Each group names the kind of mutant it kills: input validation in typed.py, error preconditions in compare.py,
and gate acknowledgement matching in gate.py.
"""

from __future__ import annotations

import base64
from typing import Any

import pytest

from backstep import typed
from backstep.compare import CaseResult, Declarations, Finding, Observation, Verdict, evaluate_case
from backstep.errors import InvalidValueError, UnsupportedValueError
from backstep.gate import Acknowledgement, decide_gate
from backstep.typed import ABSENT, from_plain, item_from_plain

B64 = base64.b64encode(b"x").decode()

# ------------------------------------------------------------------ typed.validate

BAD_VALUES: list[Any] = [
    "not-a-dict", {}, {"S": "a", "N": "1"}, {"Q": "a"},
    {"S": 1}, {"N": "abc"}, {"N": "NaN"}, {"N": "Infinity"}, {"N": 5},
    {"B": "text"}, {"BOOL": "true"}, {"BOOL": 1}, {"NULL": False}, {"NULL": "x"},
    {"L": "x"}, {"L": [1]}, {"M": []}, {"M": {"a": 1}}, {"M": {1: {"S": "a"}}},
    {"SS": []}, {"SS": "x"}, {"SS": [1]}, {"SS": ["a", "a"]},
    {"NS": []}, {"NS": ["1", "1.0"]}, {"NS": ["x"]},
    {"BS": []}, {"BS": ["x"]}, {"BS": [b"a", b"a"]},
]
GOOD_VALUES: list[Any] = [
    {"S": ""}, {"N": "0"}, {"N": "-1.50"}, {"B": b"x"}, {"BOOL": False}, {"NULL": True},
    {"L": [{"S": "a"}, {"N": "1"}]}, {"M": {"a": {"S": "b"}}},
    {"SS": ["a", "b"]}, {"NS": ["1", "2"]}, {"BS": [b"a", b"b"]},
]


@pytest.mark.parametrize("value", BAD_VALUES, ids=repr)
def test_validate_rejects_malformed_values(value: Any) -> None:
    with pytest.raises((InvalidValueError, UnsupportedValueError)):
        typed.validate(value)


@pytest.mark.parametrize("value", GOOD_VALUES, ids=repr)
def test_validate_accepts_well_formed_values(value: Any) -> None:
    typed.validate(value)


def test_nested_validation_errors_name_the_path() -> None:
    with pytest.raises(InvalidValueError, match=r"a\.b"):
        typed.validate({"M": {"a": {"M": {"b": {"S": 1}}}}}, "")
    with pytest.raises(InvalidValueError, match=r"x\[1\]"):
        typed.validate({"L": [{"S": "a"}, {"S": 2}]}, "x")


@pytest.mark.parametrize("item", [None, {}, [], {"": {"S": "a"}}, {1: {"S": "a"}}, {"a": {"S": 1}}], ids=repr)
def test_validate_item_rejects_bad_items(item: Any) -> None:
    with pytest.raises(InvalidValueError):
        typed.validate_item(item)


def test_number_range_and_digit_limits() -> None:
    assert typed.parse_number("0.0") == 0
    typed.parse_number("1E125")
    for text in ("1E126", "1E-131", "1" * 39, " nan ", "x"):
        with pytest.raises(InvalidValueError):
            typed.parse_number(text)
    with pytest.raises(InvalidValueError):
        typed.parse_number(5)  # type: ignore[arg-type]
    assert typed.canonical({"N": "1.0"}) == typed.canonical({"N": "1"})
    assert typed.canonical({"N": "1"}) != typed.canonical({"S": "1"})


# ------------------------------------------------------------------ plain-JSON conversion

def test_plain_conversion_of_every_type() -> None:
    assert from_plain("a") == {"S": "a"}
    assert from_plain(True) == {"BOOL": True}
    assert from_plain(None) == {"NULL": True}
    assert from_plain(3) == {"N": "3"}
    assert from_plain([1, "a"]) == {"L": [{"N": "1"}, {"S": "a"}]}
    assert from_plain({"a": 1}) == {"M": {"a": {"N": "1"}}}
    assert from_plain({"$n": "1.5"}) == {"N": "1.5"}
    assert from_plain({"$n": 7}) == {"N": "7"}
    assert from_plain({"$ss": ["a", "b"]}) == {"SS": ["a", "b"]}
    assert from_plain({"$ns": [1, "2.5"]}) == {"NS": ["1", "2.5"]}
    assert from_plain({"$b": B64}) == {"B": b"x"}
    assert from_plain({"$bs": [B64, base64.b64encode(b"y").decode()]}) == {"BS": [b"x", b"y"]}


@pytest.mark.parametrize("raw", [
    1.5, {"$n": True}, {"$n": 1.5}, {"$n": "x"}, {"$b": 5}, {"$b": "!!!"}, {"$ss": []}, {"$ss": "a"}, {"$ss": ["a", "a"]},
    {"$ns": [1, 1]}, {"$bs": []}, {"$bs": [5]}, {"$other": 1}, {"$x": 1, "a": 2}, {"a": 1.5}, {1: "a"},
], ids=repr)
def test_plain_conversion_rejects_bad_input(raw: Any) -> None:
    with pytest.raises((InvalidValueError, UnsupportedValueError)):
        from_plain(raw)


def test_unsupported_python_type() -> None:
    with pytest.raises(UnsupportedValueError):
        from_plain(object())
    with pytest.raises(InvalidValueError):
        item_from_plain([])


# ------------------------------------------------------------------ typed JSON round trip, paths, display

def test_jsonable_round_trip_for_every_type() -> None:
    for value in GOOD_VALUES + [{"B": b""}]:
        assert typed.from_jsonable(typed.to_jsonable(value)) == value
    assert typed.from_jsonable("ABSENT") is ABSENT
    assert typed.to_jsonable(ABSENT) == "ABSENT"


@pytest.mark.parametrize("raw", [5, {}, {"S": "a", "N": "1"}, {"Q": "a"}, {"S": 1}, {"L": ["ABSENT"]}, {"M": {"a": "ABSENT"}}, {"B": 5}, {"B": "!!"}], ids=repr)
def test_from_jsonable_rejects_bad_input(raw: Any) -> None:
    with pytest.raises((InvalidValueError, UnsupportedValueError)):
        typed.from_jsonable(raw)


def test_path_parsing() -> None:
    assert typed.parse_path("a.b") == ("a", "b")
    assert typed.parse_path(r"a\.b.c") == ("a.b", "c")
    assert typed.parse_path("a") == ("a",)
    assert typed.parse_path("") == ()  # the whole item
    for bad in ("a..b", ".a", "a.", "a\\"):
        with pytest.raises(InvalidValueError):
            typed.parse_path(bad)


def test_child_and_is_map() -> None:
    m = {"M": {"a": {"S": "x"}}}
    assert typed.is_map(m) and not typed.is_map({"S": "x"}) and not typed.is_map(ABSENT)
    assert typed.child(m, "a") == {"S": "x"}
    assert typed.child(m, "zz") is ABSENT
    assert typed.child({"S": "x"}, "a") is ABSENT and typed.child(ABSENT, "a") is ABSENT


def test_display_forms_and_truncation() -> None:
    assert typed.display(ABSENT) == "absent"
    assert typed.display({"S": "paid"}) == '"paid" (S)'
    assert typed.display({"BOOL": False}) == "false (BOOL)"
    assert typed.display({"BOOL": True}) == "true (BOOL)"
    assert typed.display({"NULL": True}) == "null (NULL)"
    assert typed.display({"N": "1.50"}) == "1.5 (N)"
    assert typed.display({"B": b"x"}) == f"base64:{B64} (B)"
    assert typed.display({"L": [{"S": "a"}]}).endswith("(L)")
    long = typed.display({"S": "x" * 500}, limit=20)
    assert long.endswith("…" + " (S)") and len(long) < 40


# ------------------------------------------------------------------ compare: preconditions and declarations

K = "k"


def _obs(**kw: Any) -> Observation:
    it = item_from_plain({"pk": K, "a": 1})
    base: dict[str, Any] = dict(
        case_id="t", footprint=(K,), initial={K: it}, baselines=[{K: it}, {K: it}],
        new_state={K: item_from_plain({"pk": K, "a": 2})}, rollback={K: it}, rollback_confirm={K: it},
    )
    base.update(kw)
    return Observation(**base)


@pytest.mark.parametrize("field,cause", [
    ("infra_error", "INFRA"), ("reset_error", "RESET_FAILED"), ("baseline_error", "BASELINE_INVALID"), ("new_error", "NEW_EVENT_FAILED"),
])
def test_each_error_precondition_has_its_own_cause(field: str, cause: str) -> None:
    result = evaluate_case(_obs(**{field: "boom"}))
    assert result.verdict is Verdict.INCONCLUSIVE and result.cause == cause and "boom" in result.notes[0]


def test_error_precedence_is_infra_then_reset_then_baseline_then_new() -> None:
    every = dict(infra_error="i", reset_error="r", baseline_error="b", new_error="n")
    for drop, expected in (("infra_error", "RESET_FAILED"), ("reset_error", "BASELINE_INVALID"), ("baseline_error", "NEW_EVENT_FAILED")):
        every.pop(drop)
        assert evaluate_case(_obs(**every)).cause == expected


def test_incomplete_observations() -> None:
    assert evaluate_case(_obs(baselines=[{K: None}])).cause == "INCOMPLETE"
    assert evaluate_case(_obs(new_state=None)).cause == "INCOMPLETE"


def test_declaration_paths_must_not_be_empty_and_are_named_in_the_error() -> None:
    for kwargs in ({"volatile": {"": "r"}}, {"derived": {"": "r"}}):
        with pytest.raises(InvalidValueError):
            Declarations(**kwargs)


def test_label_for_three_baselines_and_unstable_cause_is_reported() -> None:
    it = item_from_plain({"pk": K, "a": 1})
    other = item_from_plain({"pk": K, "a": 9})
    result = evaluate_case(_obs(baselines=[{K: it}, {K: other}], new_state={K: item_from_plain({"pk": K, "a": 2})}))
    assert result.verdict is Verdict.INCONCLUSIVE and result.cause == "UNSTABLE_BASELINE"
    assert {"B", "B'"} <= set(result.findings[0].values)


def test_item_present_in_some_baselines_only_is_unstable() -> None:
    it = item_from_plain({"pk": K, "a": 1})
    result = evaluate_case(_obs(baselines=[{K: it}, {K: None}]))
    assert result.verdict is Verdict.INCONCLUSIVE


def test_item_absent_everywhere_is_skipped_but_other_keys_still_judged() -> None:
    it = item_from_plain({"pk": "k2", "a": 1})
    obs = Observation(
        case_id="t", footprint=(K, "k2"), initial={K: None, "k2": it}, baselines=[{K: None, "k2": it}, {K: None, "k2": it}],
        new_state={K: None, "k2": item_from_plain({"pk": "k2", "a": 2})}, rollback={K: None, "k2": it}, rollback_confirm={K: None, "k2": it},
    )
    result = evaluate_case(obs)
    assert result.verdict is Verdict.POTENTIAL_REVERT
    assert all(f.key != K for f in result.findings)


def test_inconclusive_case_takes_its_cause_from_the_first_inconclusive_finding_with_a_cause() -> None:
    it = item_from_plain({"pk": K, "a": 1})
    other = item_from_plain({"pk": K, "a": 9})
    result = evaluate_case(_obs(baselines=[{K: it}, {K: other}]))
    assert result.cause == "UNSTABLE_BASELINE"
    preserved = evaluate_case(_obs())
    assert preserved.cause is None or preserved.verdict is not Verdict.INCONCLUSIVE


def test_non_preserved_filter_and_dict_round_trip() -> None:
    f1 = Finding("k", "a", Verdict.PRESERVED, "P0", None, "t", {}, {})
    f2 = Finding("k", "b", Verdict.POTENTIAL_DROP, "P2", None, "t", {}, {})
    case = CaseResult("c", Verdict.POTENTIAL_DROP, None, findings=[f1, f2])
    assert case.non_preserved() == [f2]
    assert CaseResult.from_dict(case.to_dict()).non_preserved()[0].verdict is Verdict.POTENTIAL_DROP


def test_repeat_run_disagreement_downgrades_review_required_too() -> None:
    it = item_from_plain({"pk": K, "d": 1})
    old = it
    new = item_from_plain({"pk": K, "d": 2})
    decl = Declarations(derived={"d": "computed"})
    steady = evaluate_case(_obs(initial={K: it}, baselines=[{K: old}, {K: old}], new_state={K: new}, rollback={K: old}, rollback_confirm={K: old}), decl)
    assert steady.verdict is Verdict.REVIEW_REQUIRED
    flaky = evaluate_case(_obs(initial={K: it}, baselines=[{K: old}, {K: old}], new_state={K: new}, rollback={K: old},
                               rollback_confirm={K: item_from_plain({"pk": K, "d": 5})}), decl)
    assert flaky.verdict is Verdict.INCONCLUSIVE and flaky.findings[0].cause == "UNSTABLE_ROLLBACK_RESULT"


# ------------------------------------------------------------------ gate acknowledgement matching

def _case(verdict: Verdict, *, path: str | None = "a", cause: str | None = None, findings: bool = True) -> CaseResult:
    fs = [Finding("k", path, verdict, "R", cause, "t", {}, {})] if findings else []
    return CaseResult("c1", verdict, cause=cause, findings=fs)


def test_acknowledgement_matching_is_exact_on_verdict_path_and_cause() -> None:
    res = [_case(Verdict.REVIEW_REQUIRED, path="a", cause="DERIVED")]
    ack = lambda **kw: {"c1": [Acknowledgement(Verdict.REVIEW_REQUIRED, "ok", **kw)]}  # noqa: E731
    assert decide_gate(res, ack()).decision == "PASS"
    assert decide_gate(res, ack(path="a")).decision == "PASS"
    assert decide_gate(res, ack(path="b")).decision == "NEEDS_ACKNOWLEDGEMENT"
    assert decide_gate(res, ack(cause="DERIVED")).decision == "PASS"
    assert decide_gate(res, ack(cause="OTHER")).decision == "NEEDS_ACKNOWLEDGEMENT"
    wrong = {"c1": [Acknowledgement(Verdict.INCONCLUSIVE, "ok")]}
    assert decide_gate(res, wrong).decision == "NEEDS_ACKNOWLEDGEMENT"
    assert decide_gate(res, {"other": ack()["c1"]}).decision == "NEEDS_ACKNOWLEDGEMENT"


def test_acknowledgement_parsing_rules() -> None:
    ok = Acknowledgement.from_dict({"verdict": "INCONCLUSIVE", "reason": "  because  ", "path": "a", "cause": "X"})
    assert (ok.reason, ok.path, ok.cause) == ("because", "a", "X") and ok.to_dict()["verdict"] == "INCONCLUSIVE"
    for raw in ({}, {"verdict": "NOPE", "reason": "r"}, {"verdict": "POTENTIAL_DROP", "reason": "r"},
                {"verdict": "INCONCLUSIVE"}, {"verdict": "INCONCLUSIVE", "reason": "  "}, {"verdict": "INCONCLUSIVE", "reason": 5}):
        with pytest.raises(InvalidValueError):
            Acknowledgement.from_dict(raw)


def test_findingless_inconclusive_case_needs_a_cause_matching_acknowledgement() -> None:
    res = [_case(Verdict.INCONCLUSIVE, cause="INFRA", findings=False)]
    assert decide_gate(res, {}).decision == "NEEDS_ACKNOWLEDGEMENT"
    good = {"c1": [Acknowledgement(Verdict.INCONCLUSIVE, "known", cause="INFRA")]}
    result = decide_gate(res, good)
    assert result.decision == "PASS" and result.acknowledged
    bad = {"c1": [Acknowledgement(Verdict.INCONCLUSIVE, "known", cause="OTHER")]}
    assert decide_gate(res, bad).decision == "NEEDS_ACKNOWLEDGEMENT"
    with_finding = [_case(Verdict.INCONCLUSIVE, cause="INFRA", findings=True)]
    assert len(decide_gate(with_finding, {}).reasons) == 1  # not reported twice


def test_gate_priorities_and_reasons_are_kept() -> None:
    crash = CaseResult("c2", Verdict.ROLLBACK_CRASH, cause="BOOM")
    drop = _case(Verdict.POTENTIAL_DROP)
    review = CaseResult("c3", Verdict.REVIEW_REQUIRED, None, findings=[Finding("k", "z", Verdict.REVIEW_REQUIRED, "CAP", None, "t", {}, {})])
    out = decide_gate([crash, drop, review], {}, not_run=["c9"], integrity_errors=["tampered"])
    assert out.decision == "FAIL"
    assert any("ROLLBACK_CRASH" in r for r in out.reasons) and any("POTENTIAL_DROP" in r and "'a'" in r for r in out.reasons)
    assert "tampered" in out.reasons and any("c3" in r for r in out.reasons)
    assert decide_gate([], {}, integrity_errors=["x"]).decision == "INCOMPLETE"
    inc = decide_gate([], {}, not_run=["c1", "c2"])
    assert inc.decision == "INCOMPLETE" and "c1, c2" in inc.reasons[0]
    whole = decide_gate([_case(Verdict.POTENTIAL_DROP, path=None)], {})
    assert "(whole item)" in whole.reasons[0]
    assert decide_gate([], {}).decision == "PASS" and decide_gate([], {}).to_dict()["reasons"] == []


def test_whole_item_label_when_the_path_is_empty() -> None:
    out = decide_gate([_case(Verdict.POTENTIAL_DROP, path="")], {})
    assert "at '(whole item)'" in out.reasons[0]


def test_downgrade_keeps_the_original_loss_verdict_as_would_be() -> None:
    it = item_from_plain({"pk": K, "d": 1})
    new = item_from_plain({"pk": K, "d": 2})
    result = evaluate_case(
        _obs(initial={K: it}, baselines=[{K: it}, {K: it}], new_state={K: new}, rollback={K: it},
             rollback_confirm={K: item_from_plain({"pk": K, "d": 5})}),
        Declarations(derived={"d": "computed"}),
    )
    assert result.findings[0].would_be is Verdict.POTENTIAL_REVERT
