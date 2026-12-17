"""Property tests: invariants that must hold for any generated values."""

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from backstep.compare import LOSS_VERDICTS, Observation, Verdict, evaluate_case
from backstep.typed import ABSENT, equal, from_plain, item_from_jsonable, item_from_plain, item_to_jsonable

settings.register_profile('backstep', suppress_health_check=[HealthCheck.too_slow], deadline=None)
settings.load_profile('backstep')

scalars = st.one_of(st.none(), st.booleans(), st.integers(-10**12, 10**12), st.text(max_size=8))
plain = st.recursive(scalars, lambda c: st.one_of(st.lists(c, max_size=3), st.dictionaries(st.text("abc", min_size=1, max_size=3), c, max_size=3)), max_leaves=8)
attrs = st.dictionaries(st.text("abcd", min_size=1, max_size=3), plain, max_size=4)


@given(attrs)
def test_item_round_trips_through_json(a) -> None:
    item = item_from_plain({"pk": "k", **a})
    assert item_from_jsonable(item_to_jsonable(item)) == item


@given(plain)
def test_equality_is_reflexive_and_symmetric(v) -> None:
    a, b = from_plain(v), from_plain(v)
    assert equal(a, b) and equal(b, a)


@given(st.lists(st.text("xyz", min_size=1, max_size=2), min_size=1, max_size=5, unique=True))
def test_set_order_never_matters(members) -> None:
    assert equal({"SS": members}, {"SS": list(reversed(members))})


@given(plain, plain)
def test_absent_null_empty_zero_false_never_equal_to_anything_else(a, b) -> None:
    for special in (ABSENT, from_plain(None), from_plain(""), from_plain(0), from_plain(False)):
        assert not equal(special, from_plain([a, b]))


def make(i, w, r, b=None):
    def item(d):
        return item_from_plain({"pk": "k", **d})

    base = item(i if b is None else b)
    return Observation("p", ("k",), {"k": item(i)}, [{"k": base}, {"k": base}], {"k": item(w)}, {"k": item(r)}, {"k": item(r)})


@settings(max_examples=150)
@given(attrs, attrs)
def test_unchanged_new_write_never_reports_loss(i, r) -> None:
    res = evaluate_case(make(i, i, r))
    assert not any(f.verdict in LOSS_VERDICTS for f in res.findings)


@settings(max_examples=150)
@given(attrs, attrs)
def test_rollback_equal_to_new_state_is_never_loss(i, w) -> None:
    res = evaluate_case(make(i, w, w))
    assert res.verdict not in LOSS_VERDICTS and res.verdict is not Verdict.ROLLBACK_CRASH


@settings(max_examples=150)
@given(attrs, attrs, attrs)
def test_verdict_is_deterministic(i, w, r) -> None:
    assert evaluate_case(make(i, w, r)).to_dict() == evaluate_case(make(i, w, r)).to_dict()
