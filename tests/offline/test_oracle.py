"""Independent oracle: the rules in docs/ALGORITHM.md re-implemented from the document, on plain Python values.

The oracle shares no code with ``compare.py`` or ``typed.py`` (it has its own value canonicalisation). Hypothesis
generates random items and random old/new behaviours; the engine's verdicts must equal the oracle's. A disagreement
means either the engine or the document is wrong, and is investigated rather than hidden. This reduces the
"expectations were written by the engine's author" weakness; it does not remove it (the oracle has the same author).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from backstep.compare import Observation, Verdict, evaluate_case
from backstep.typed import item_from_plain

SEVERITY = ["PRESERVED", "INCONCLUSIVE", "REVIEW_REQUIRED", "POTENTIAL_REVERT", "POTENTIAL_OVERWRITE", "POTENTIAL_DROP", "ROLLBACK_CRASH"]
LOSS = {"POTENTIAL_DROP", "POTENTIAL_OVERWRITE", "POTENTIAL_REVERT"}


# ---------------------------------------------------------------- values: plain tagged python, canonicalised by the oracle itself
def plain(tag: str, value: Any) -> Any:
    """What goes into a case file / item_from_plain."""
    if tag == "N":
        return {"$n": value}
    if tag == "SS":
        return {"$ss": sorted(value)}
    return value


def canon(tag: str, value: Any) -> Any:
    if tag == "N":
        return ("N", Decimal(value))
    if tag == "SS":
        return ("SS", frozenset(value))
    if tag == "L":
        return ("L", tuple(value))
    return (tag, value)


POOL = [
    ("S", "x"), ("S", "y"), ("S", ""), ("S", "1"),
    ("N", "1"), ("N", "1.0"), ("N", "2"), ("N", "0"),
    ("BOOL", True), ("BOOL", False), ("NULL", None),
    ("L", ("a", "b")), ("L", ("b", "a")),
    ("SS", ("p", "q")), ("SS", ("q", "p")), ("SS", ("p",)),
]
ATTRS = ["a", "b", "c"]
value = st.sampled_from(POOL) | st.none()  # None = attribute absent
state = st.fixed_dictionaries({name: value for name in ATTRS})


def build_item(attrs: dict[str, Optional[tuple[str, Any]]]) -> dict[str, Any]:
    body: dict[str, Any] = {"pk": "K"}
    for name, v in attrs.items():
        if v is not None:
            tag, val = v
            body[name] = None if tag == "NULL" else (list(val) if tag == "L" else plain(tag, val))
    return item_from_plain(body)


def c(v: Optional[tuple[str, Any]]) -> Any:
    return None if v is None else canon(*v)


# ---------------------------------------------------------------- the oracle (from docs/ALGORITHM.md)
def oracle_attr(i: Any, b1: Any, b2: Any, w: Any, r: Any, conf: Any) -> str:
    if b1 != b2:
        return "INCONCLUSIVE"  # P1
    base = b1
    if w == i:  # P2 / P3
        verdict = "PRESERVED" if r == base else "REVIEW_REQUIRED"
    elif base == i:  # new changed it, old normally does not
        if r == w:
            verdict = "PRESERVED"
        elif r is None:
            verdict = "POTENTIAL_DROP"
        elif r == i:
            verdict = "POTENTIAL_REVERT"
        else:
            verdict = "POTENTIAL_OVERWRITE"
    else:
        verdict = "PRESERVED" if r == w else "REVIEW_REQUIRED"
    if (verdict in LOSS or verdict == "REVIEW_REQUIRED") and conf != r:
        return "INCONCLUSIVE"  # CONFIRM
    return verdict


def oracle_case(i: dict, b1: dict, b2: dict, w: dict, r: dict, conf: dict) -> tuple[str, dict[str, str]]:
    per: dict[str, str] = {}
    for name in ATTRS:
        per[name] = oracle_attr(c(i[name]), c(b1[name]), c(b2[name]), c(w[name]), c(r[name]), c(conf[name]))
    verdict = max(per.values(), key=SEVERITY.index)
    if verdict == "PRESERVED" and all(c(w[n]) == c(i[n]) for n in ATTRS):  # NO_EFFECT: nothing changed, so nothing is shown
        verdict = "INCONCLUSIVE"
    return verdict, per


def engine(i: dict, b1: dict, b2: dict, w: dict, r: dict, conf: dict) -> Any:
    obs = Observation(
        case_id="oracle", footprint=("K",), initial={"K": build_item(i)}, baselines=[{"K": build_item(b1)}, {"K": build_item(b2)}],
        new_state={"K": build_item(w)}, rollback={"K": build_item(r)}, rollback_confirm={"K": build_item(conf)},
    )
    return evaluate_case(obs)


SETTINGS = settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])


def check(i, b1, b2, w, r, conf) -> None:
    expected, per_attr = oracle_case(i, b1, b2, w, r, conf)
    result = engine(i, b1, b2, w, r, conf)
    assert result.verdict.name == expected, (result.verdict.name, expected, per_attr, [(f.path, f.verdict.name, f.rule) for f in result.findings])
    got = {f.path: f.verdict.name for f in result.findings if f.path in ATTRS and f.verdict is not Verdict.PRESERVED}
    want = {n: v for n, v in per_attr.items() if v != "PRESERVED"}
    assert got == want, (got, want)


@SETTINGS
@given(i=state, b1=state, w=state, r=state, same_baseline=st.booleans(), b2=state, same_confirm=st.booleans(), conf=state)
def test_unit_rules_match_the_oracle_on_random_items(i, b1, w, r, same_baseline, b2, same_confirm, conf):
    check(i, b1, b1 if same_baseline else b2, w, r, r if same_confirm else conf)


@st.composite
def behaved(draw):
    """States derived from I the way real versions behave: old mostly leaves I alone, new changes some attributes, R is W / absent / I / other."""
    i = draw(state)
    other = draw(state)
    b = {n: draw(st.sampled_from([i[n], i[n], i[n], other[n]])) for n in ATTRS}
    w = {n: draw(st.sampled_from([i[n], other[n], other[n]])) for n in ATTRS}
    r = {n: draw(st.sampled_from([w[n], w[n], None, i[n], other[n]])) for n in ATTRS}
    conf = r if draw(st.integers(0, 9)) else draw(state)
    return i, b, b, w, r, conf


@SETTINGS
@given(case=behaved())
def test_unit_rules_match_the_oracle_on_realistic_behaviours(case):
    check(*case)


@SETTINGS
@given(i=state, w=state)
def test_an_old_version_that_leaves_data_alone_and_preserves_the_new_write_never_reports_a_finding(i, w):
    """Old version = no-op on I (B = I) and the new write survives it (R = W): nothing may be reported except NO_EFFECT."""
    result = engine(i, i, i, w, w, w)
    assert result.verdict.name in ("PRESERVED", "INCONCLUSIVE")
    assert not [f for f in result.findings if f.verdict is not Verdict.PRESERVED]


@SETTINGS
@given(i=state, w=state, r=state)
def test_an_old_version_that_changes_nothing_on_i_but_destroys_a_new_value_is_always_reported(i, w, r):
    """B = I; wherever the new version wrote a value and R differs from it, the engine must report that attribute (a drop, revert or overwrite)."""
    result = engine(i, i, i, w, r, r)
    reported = {f.path for f in result.findings if f.path in ATTRS and f.verdict.name in LOSS}
    for name in ATTRS:
        if c(w[name]) != c(i[name]) and c(r[name]) != c(w[name]):
            assert name in reported, (name, [(f.path, f.verdict.name) for f in result.findings])


@SETTINGS
@given(i=state, w=state, r=state)
def test_a_value_that_equals_in_every_observation_is_never_a_finding(i, w, r):
    same = {**i}
    result = engine(same, same, same, same, same, same)
    assert all(f.verdict is Verdict.PRESERVED for f in result.findings)


# ---------------------------------------------------------------- item-level presence
def item_state(present: bool, x: str) -> Any:
    return {"K": item_from_plain({"pk": "K", "x": x}) if present else None}


def oracle_item(b1: bool, b2: bool, w: bool, r: bool, conf: bool) -> str:
    """I is always present. Whole-item rules I1-I5 and P1 from the document."""
    if b1 != b2:
        return "INCONCLUSIVE"  # P1
    base_present = b1
    if not w and not r:
        return "PRESERVED"  # I3 (also I1 when the old version deletes anyway)
    if not w and r:
        verdict = "REVIEW_REQUIRED"  # I4
    elif w and not r:
        verdict = "PRESERVED" if not base_present else "POTENTIAL_DROP"  # I1 / I5
    else:
        verdict = "REVIEW_REQUIRED" if not base_present else None  # I2; both present is decided by units
    if verdict in ("REVIEW_REQUIRED", "POTENTIAL_DROP") and conf != r:
        return "INCONCLUSIVE"  # CONFIRM
    return verdict or "PRESERVED"


@SETTINGS
@given(b1=st.booleans(), b2=st.booleans(), w=st.booleans(), r=st.booleans(), conf=st.booleans())
def test_whole_item_rules_match_the_oracle(b1, b2, w, r, conf):
    # W differs from I whenever present (x='new'); R, when present, equals W or I as the old version's behaviour dictates
    obs = Observation(
        case_id="oracle-items", footprint=("K",), initial=item_state(True, "old"),
        baselines=[item_state(b1, "old"), item_state(b2, "old")], new_state=item_state(w, "new"),
        rollback=item_state(r, "new"), rollback_confirm=item_state(conf, "new"),
    )
    result = evaluate_case(obs)
    assert result.verdict.name == oracle_item(b1, b2, w, r, conf), (result.verdict.name, [(f.path, f.verdict.name, f.rule) for f in result.findings])


def test_zz_the_oracle_corpus_exercises_every_unit_verdict() -> None:
    """Deterministically exercise all six unit-level verdicts."""
    examples = {
        "PRESERVED": (
            ("S", "x"), ("S", "x"), ("S", "x"),
            ("S", "y"), ("S", "y"), ("S", "y"),
        ),
        "INCONCLUSIVE": (
            ("S", "x"), ("S", "x"), ("S", "y"),
            ("S", "y"), ("S", "y"), ("S", "y"),
        ),
        "REVIEW_REQUIRED": (
            ("S", "x"), ("S", "y"), ("S", "y"),
            ("S", "1"), ("S", "x"), ("S", "x"),
        ),
        "POTENTIAL_REVERT": (
            ("S", "x"), ("S", "x"), ("S", "x"),
            ("S", "y"), ("S", "x"), ("S", "x"),
        ),
        "POTENTIAL_OVERWRITE": (
            ("S", "x"), ("S", "x"), ("S", "x"),
            ("S", "y"), ("S", "1"), ("S", "1"),
        ),
        "POTENTIAL_DROP": (
            ("S", "x"), ("S", "x"), ("S", "x"),
            ("S", "y"), None, None,
        ),
    }

    for name, values in examples.items():
        states = tuple(
            {attribute: value for attribute in ATTRS}
            for value in values
        )
        expected, per_attr = oracle_case(*states)
        assert expected == name, (name, expected, per_attr)
        assert set(per_attr.values()) == {name}, (name, per_attr)
        check(*states)
