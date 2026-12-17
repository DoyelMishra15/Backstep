"""One test per classification rule, written against hand-built observations."""

from typing import Any, Optional

from backstep.compare import Declarations, Observation, Verdict, evaluate_case
from backstep.typed import item_from_plain

K = "k"


def item(**attrs: Any) -> Optional[dict]:
    return item_from_plain({"pk": K, **attrs})


def run(i, b, w, r, b2=None, decl=None, **flags):
    obs = Observation(
        case_id="t", footprint=(K,), initial={K: i}, baselines=[{K: b}, {K: b if b2 is None else b2}],
        new_state={K: w}, rollback={K: r}, rollback_confirm={K: r}, **flags,
    )
    return evaluate_case(obs, decl)


def paths(result):
    return {f.path: f.verdict for f in result.findings if f.verdict is not Verdict.PRESERVED}


def test_drop() -> None:
    res = run(item(a=1), item(a=1), item(a=1, x="n"), item(a=1))
    assert res.verdict is Verdict.POTENTIAL_DROP and paths(res) == {"x": Verdict.POTENTIAL_DROP}


def test_revert() -> None:
    res = run(item(s="old"), item(s="old"), item(s="new"), item(s="old"))
    assert res.verdict is Verdict.POTENTIAL_REVERT


def test_overwrite() -> None:
    res = run(item(s="old"), item(s="old"), item(s="new"), item(s="third"))
    assert res.verdict is Verdict.POTENTIAL_OVERWRITE


def test_preserved_when_value_survives() -> None:
    res = run(item(s="old"), item(s="old"), item(s="new"), item(s="new"))
    assert res.verdict is Verdict.PRESERVED


def test_new_write_equal_to_seed_is_inconclusive_no_effect() -> None:
    res = run(item(s="a"), item(s="a"), item(s="a"), item(s="a"))
    assert res.verdict is Verdict.INCONCLUSIVE and res.cause == "NO_EFFECT"


def test_null_is_not_missing() -> None:
    res = run(item(), item(), item(x=None), item())
    assert res.verdict is Verdict.POTENTIAL_DROP


def test_zero_false_and_empty_string_are_preserved_values() -> None:
    res = run(item(), item(), item(a=0, b=False, c=""), item(a=0, b=False, c=""))
    assert res.verdict is Verdict.PRESERVED
    lost = run(item(), item(), item(a=0, b=False, c=""), item())
    assert set(paths(lost)) == {"a", "b", "c"}


def test_nested_loss_is_found_inside_a_map() -> None:
    res = run(item(m={"a": 1}), item(m={"a": 1}), item(m={"a": 1, "n": 2}), item(m={"a": 1}))
    assert paths(res) == {"m.n": Verdict.POTENTIAL_DROP}


def test_unstable_baseline_is_inconclusive() -> None:
    res = run(item(t="0"), item(t="1"), item(t="0", x=1), item(t="2", x=1), b2=item(t="9"))
    assert paths(res) == {"t": Verdict.INCONCLUSIVE}


def test_undeclared_timestamp_is_review_declared_is_excluded() -> None:
    args = (item(t="0", x=0), item(t="2", x=0), item(t="1", x=1), item(t="2", x=1))
    assert paths(run(*args)) == {"t": Verdict.REVIEW_REQUIRED}
    declared = run(*args, decl=Declarations(volatile={"t": "request time"}))
    assert declared.verdict is Verdict.PRESERVED and [e.path for e in declared.excluded] == ["t"]


def test_derived_loss_is_capped_at_review() -> None:
    args = (item(total=1), item(total=1), item(total=5), item(total=3))
    assert run(*args).verdict is Verdict.POTENTIAL_OVERWRITE
    capped = run(*args, decl=Declarations(derived={"total": "computed"}))
    assert capped.verdict is Verdict.REVIEW_REQUIRED
    assert capped.findings[0].would_be is Verdict.POTENTIAL_OVERWRITE


def test_intentional_delete_is_not_loss() -> None:
    res = run(item(a=1), None, None, None)
    assert res.verdict is Verdict.PRESERVED


def test_crash_only_on_new_data() -> None:
    obs = Observation("t", (K,), {K: item(a=1)}, [{K: item(a=1)}, {K: item(a=1)}], {K: item(a=1, g=1)}, None,
                      rollback_error="KeyError: 'g'", rollback_error_confirmed=True)
    assert evaluate_case(obs).verdict is Verdict.ROLLBACK_CRASH


def test_unconfirmed_crash_is_not_reported_as_crash() -> None:
    obs = Observation("t", (K,), {K: item(a=1)}, [{K: item(a=1)}, {K: item(a=1)}], {K: item(a=1, g=1)}, None,
                      rollback_error="timeout", rollback_error_confirmed=False)
    assert evaluate_case(obs).verdict is Verdict.INCONCLUSIVE


def test_infra_and_reset_and_baseline_errors_are_inconclusive_never_preserved() -> None:
    for flag in ("infra_error", "reset_error", "baseline_error", "new_error"):
        res = run(item(a=1), item(a=1), item(a=1), item(a=1), **{flag: "boom"})
        assert res.verdict is Verdict.INCONCLUSIVE, flag


def test_missing_rollback_state_is_inconclusive() -> None:
    obs = Observation("t", (K,), {K: item(a=1)}, [{K: item(a=1)}, {K: item(a=1)}], {K: item(a=1)}, None)
    assert evaluate_case(obs).verdict is Verdict.INCONCLUSIVE


def test_declarations_need_reasons() -> None:
    import pytest

    from backstep.errors import InvalidValueError

    with pytest.raises(InvalidValueError):
        Declarations(volatile={"t": " "})


def test_a_change_only_in_a_volatile_path_cannot_be_tested() -> None:
    args = (item(t="0"), item(t="2"), item(t="1"), item(t="2"))
    res = run(*args, decl=Declarations(volatile={"t": "request time"}))
    assert res.verdict is Verdict.INCONCLUSIVE and res.cause == "NO_EFFECT"
