import json

import pytest

from backstep.cases import parse_case
from backstep.compare import CaseResult, Finding, Verdict
from backstep.errors import InvalidValueError
from backstep.gate import Acknowledgement, decide_gate


def finding(verdict, path="a", cause=None):
    return Finding("k", path, verdict, "R", cause, "x", {}, {})


def result(verdict, *findings, cause=None, cid="c"):
    return CaseResult(cid, verdict, cause, list(findings))


def test_gate_fail_pass_ack_and_incomplete() -> None:
    assert decide_gate([result(Verdict.PRESERVED)], {}).decision == "PASS"
    assert decide_gate([result(Verdict.POTENTIAL_DROP, finding(Verdict.POTENTIAL_DROP))], {}).decision == "FAIL"
    review = result(Verdict.REVIEW_REQUIRED, finding(Verdict.REVIEW_REQUIRED, "t"))
    assert decide_gate([review], {}).decision == "NEEDS_ACKNOWLEDGEMENT"
    ack = Acknowledgement.from_dict({"verdict": "REVIEW_REQUIRED", "reason": "timestamp, checked", "path": "t"})
    assert decide_gate([review], {"c": [ack]}).decision == "PASS"
    assert decide_gate([result(Verdict.PRESERVED)], {}, not_run=["c2"]).decision == "INCOMPLETE"


def test_loss_and_crash_cannot_be_acknowledged() -> None:
    for verdict in ("POTENTIAL_DROP", "ROLLBACK_CRASH", "PRESERVED"):
        with pytest.raises(InvalidValueError):
            Acknowledgement.from_dict({"verdict": verdict, "reason": "ok"})
    with pytest.raises(InvalidValueError):
        Acknowledgement.from_dict({"verdict": "INCONCLUSIVE", "reason": " "})


def test_acknowledgement_for_another_path_does_not_apply() -> None:
    review = result(Verdict.REVIEW_REQUIRED, finding(Verdict.REVIEW_REQUIRED, "t"))
    ack = Acknowledgement.from_dict({"verdict": "REVIEW_REQUIRED", "reason": "r", "path": "other"})
    assert decide_gate([review], {"c": [ack]}).decision == "NEEDS_ACKNOWLEDGEMENT"


def base(**over):
    case = {"id": "c1", "seeds": [{"pk": "a", "n": 1}], "new_event": {"op": "x"}, "old_event": {"op": "y"}}
    case.update(over)
    return case


def test_case_parsing_accepts_a_valid_case() -> None:
    parsed = parse_case(base())
    assert parsed.keys == ("a",)


@pytest.mark.parametrize("bad", [
    {"id": "Bad Id"}, {"seeds": []}, {"seeds": [{"n": 1}]}, {"seeds": [{"pk": 5}]}, {"seeds": [{"pk": "a"}, {"pk": "a"}]},
    {"new_event": {}}, {"old_event": {"x": 1.5}}, {"unknown": 1}, {"declarations": {"volatile": {"t": ""}}},
    {"declarations": {"other": {}}}, {"seeds": [{"pk": "a", "x": 1.5}]},
])
def test_case_parsing_rejects_bad_input(bad) -> None:
    with pytest.raises(InvalidValueError):
        parse_case(base(**bad))


def test_shipped_cases_all_parse_and_have_both_expectations() -> None:
    from pathlib import Path

    from backstep.cases import load_cases

    cases = load_cases(Path(__file__).resolve().parents[2] / "cases" / "orders")
    assert len(cases) == 15
    for case in cases:
        assert set(case.expected) == {"unsafe", "corrected"}
        json.dumps(case.raw)
