import pytest

from backstep.errors import InvalidValueError
from backstep.typed import ABSENT, equal, format_path, from_plain, item_from_jsonable, item_from_plain, item_to_jsonable, parse_path


def test_missing_null_empty_zero_false_are_all_different() -> None:
    values = [ABSENT, from_plain(None), from_plain(""), from_plain(0), from_plain(False), from_plain([]), from_plain({})]
    for i, left in enumerate(values):
        for j, right in enumerate(values):
            assert equal(left, right) == (i == j), (i, j)


def test_numbers_compare_exactly_not_textually() -> None:
    assert equal({"N": "250"}, {"N": "250.0"})
    assert equal({"N": "1E2"}, {"N": "100"})
    assert not equal({"N": "0.1"}, {"N": "0.10000000000000001"})


def test_sets_are_unordered_lists_are_ordered() -> None:
    assert equal({"SS": ["a", "b"]}, {"SS": ["b", "a"]})
    assert not equal({"L": [{"S": "a"}, {"S": "b"}]}, {"L": [{"S": "b"}, {"S": "a"}]})


def test_maps_ignore_key_order() -> None:
    assert equal(from_plain({"a": 1, "b": 2}), from_plain({"b": 2, "a": 1}))


def test_floats_and_reserved_names_are_rejected() -> None:
    with pytest.raises(InvalidValueError):
        from_plain(1.5)
    with pytest.raises(InvalidValueError):
        from_plain({"$x": 1})
    assert from_plain({"$n": "1.5"}) == {"N": "1.5"}


def test_item_json_round_trip() -> None:
    item = item_from_plain({"pk": "a", "n": None, "s": {"$ss": ["x", "y"]}, "b": {"$b": "AAEC"}})
    assert item_from_jsonable(item_to_jsonable(item)) == item


def test_absent_cannot_be_used_as_a_boolean() -> None:
    with pytest.raises(BaseException):  # noqa: B017 - any error is acceptable; truthiness must not work
        bool(ABSENT)


def test_paths_escape_dots() -> None:
    assert parse_path(format_path(("a.b", "c"))) == ("a.b", "c")
    with pytest.raises(InvalidValueError):
        parse_path("a..b")
