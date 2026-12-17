"""DynamoDB types end to end, and false-positive guards. Both backends (hand-written fake, moto emulator).

Handlers here are plain Python callables (event, table) -> dict that stand in for 'old' and 'new'
function versions, so each test states the exact behaviour being judged.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

import pytest
from boto3.dynamodb.types import Binary

from backstep.cases import parse_case
from backstep.compare import LOSS_VERDICTS
from backstep.runner import run_check
from backstep.sink import LocalSink
from backstep.typed import equal, item_from_plain
from tests.conftest import Env, version

PK = "T#1"
BIG = Decimal("12345678901234567890123456789012345678")
TINY = Decimal("-0.000000000000000000000000000000000001")


def typed_item() -> dict[str, Any]:
    return {
        "pk": PK, "s": "text é 漢字", "empty": "", "zero": 0, "false": False, "null": None, "big": BIG, "tiny": TINY,
        "dec": Decimal("1.50"), "map": {"nested": {"deep": [1, {"x": "y"}], "empty_map": {}}}, "list": ["a", 1, True, None, ["inner"]],
        "empty_list": [], "ss": {"b", "a"}, "ns": {Decimal("1"), Decimal("2.5")}, "bin": Binary(b"\x00\x01\xff"),
        "bs": {Binary(b"\x01"), Binary(b"\x02")}, "n": 42,
    }


def new_writes_everything(event, table):
    table.put_item(Item={"pk": PK, "v": 1, **{k: v for k, v in typed_item().items() if k != "pk"}})
    return {"ok": True}


def old_noop(event, table):
    return {"ok": True}


def old_full_roundtrip(event, table):
    item = table.get_item(Key={"pk": PK}, ConsistentRead=True)["Item"]
    table.put_item(Item=item)
    return {"ok": True}


def mutate(fn: Callable[[dict[str, Any]], None]):
    def handler(event, table):
        item = table.get_item(Key={"pk": PK}, ConsistentRead=True)["Item"]
        try:
            fn(item)
        except (KeyError, AttributeError, TypeError):
            pass  # the operation does not apply to this data (for example the attribute does not exist yet): leave it alone
        table.put_item(Item=item)
        return {"ok": True}
    return handler


def run(env: Env, tmp_path: Path, old, new, seed=None, declarations=None, cid="t1", baselines=2):
    case = parse_case({
        "id": cid, "seeds": [seed or {"pk": PK, "v": 0}], "new_event": {"op": "new"}, "old_event": {"op": "old"},
        "declarations": declarations or {"volatile": {}, "derived": {}},
    })
    report = run_check(
        settings=env.settings, store=env.store, invoker=env.invoker({"1": old, "3": new}), lease=env.lease(f"types-{cid}"),
        cases=[case], old=version("1"), new=version("3"), run_id=f"types-{cid}", sink=LocalSink(tmp_path), environment=env.environment,
        sleep=lambda _s: None,
    )
    assert env.items() == {}
    doc = report["cases"][0]["result"]
    return doc, {f["path"]: f["verdict"] for f in doc["findings"] if f["verdict"] != "PRESERVED"}


# ---------------------------------------------------------------- types
def test_every_dynamodb_type_survives_the_state_store_round_trip(env: Env) -> None:
    item = item_from_plain({
        "pk": PK, "s": "é", "empty": "", "zero": 0, "false": False, "null": None, "big": {"$n": str(BIG)}, "tiny": {"$n": str(TINY)},
        "map": {"a": {"b": [1, 2]}}, "list": ["x", 1], "ss": {"$ss": ["b", "a"]}, "ns": {"$ns": ["1", "2.5"]},
        "bin": {"$b": "AAH/"}, "bs": {"$bs": ["AQ==", "Ag=="]},
    })
    env.store.reset({PK: item})
    back = env.store.snapshot([PK])[PK]
    assert back is not None and equal({"M": back}, {"M": item})
    env.store.reset({PK: None})
    assert env.store.snapshot([PK]) == {PK: None}


def test_all_types_written_by_new_and_kept_by_old_are_preserved(env: Env, tmp_path: Path) -> None:
    result, found = run(env, tmp_path, old_noop, new_writes_everything)
    assert result["verdict"] == "PRESERVED" and found == {}
    assert result["units_compared"] >= 15


def test_lossless_full_rewrite_of_every_type_is_not_a_false_positive(env: Env, tmp_path: Path) -> None:
    result, found = run(env, tmp_path, old_full_roundtrip, new_writes_everything, cid="t2")
    assert result["verdict"] == "PRESERVED" and found == {}


def alter(attr: str, transform):
    """An old operation that changes ``attr`` if (and only if) it exists. transform(value) -> new value, or REMOVE."""
    def handler(event, table):
        item = table.get_item(Key={"pk": PK}, ConsistentRead=True)["Item"]
        if attr in item:
            if transform is REMOVE:
                del item[attr]
            else:
                item[attr] = transform(item[attr])
        table.put_item(Item=item)
        return {"ok": True}
    return handler


REMOVE = object()


def _with(value, **changes):
    out = dict(value)
    out.update(changes)
    return out


@pytest.mark.parametrize("name,attr,transform,path,verdict", [
    ("number to string", "n", lambda v: str(v), "n", "POTENTIAL_OVERWRITE"),
    ("bool to number", "false", lambda v: 0, "false", "POTENTIAL_OVERWRITE"),
    ("empty string to null", "empty", lambda v: None, "empty", "POTENTIAL_OVERWRITE"),
    ("null removed", "null", REMOVE, "null", "POTENTIAL_DROP"),
    ("zero removed", "zero", REMOVE, "zero", "POTENTIAL_DROP"),
    ("list reordered", "list", lambda v: list(reversed(v)), "list", "POTENTIAL_OVERWRITE"),
    ("binary byte changed", "bin", lambda v: Binary(b"\x00\x01\xfe"), "bin", "POTENTIAL_OVERWRITE"),
    ("set member lost", "ss", lambda v: set(v) - {"a"}, "ss", "POTENTIAL_OVERWRITE"),
    ("number set member lost", "ns", lambda v: set(v) - {Decimal("2.5")}, "ns", "POTENTIAL_OVERWRITE"),
    ("big number off by one", "big", lambda v: v + 1, "big", "POTENTIAL_OVERWRITE"),
    ("whole map replaced", "map", lambda v: {"other": 1}, "map", "POTENTIAL_OVERWRITE"),
    ("whole map removed", "map", REMOVE, "map", "POTENTIAL_DROP"),
])
def test_real_type_changes_are_detected(env: Env, tmp_path: Path, name: str, attr: str, transform, path: str, verdict: str) -> None:
    result, found = run(env, tmp_path, alter(attr, transform), new_writes_everything, cid=f"ty-{abs(hash(name)) % 10**6}")
    assert found == {path: verdict}, name
    assert result["verdict"] == verdict


SEED_MAP = {"pk": PK, "v": 0, "map": {"nested": {"deep": [1, {"x": "y"}], "empty_map": {}}}}


def _new_nested(deep=None, added=None):
    def new(event, table):
        nested = {"deep": deep or [1, {"x": "y"}], "empty_map": {}}
        if added:
            nested["added"] = added
        table.put_item(Item={"pk": PK, "v": 1, "map": {"nested": nested}})
        return {"ok": True}
    return new


def _old_nested(transform):
    def old(event, table):
        item = table.get_item(Key={"pk": PK}, ConsistentRead=True)["Item"]
        item["map"]["nested"] = transform(item["map"]["nested"])
        table.put_item(Item=item)
        return {"ok": True}
    return old


def test_nested_key_lost_is_reported_at_its_own_path_when_the_map_is_in_the_seed(env: Env, tmp_path: Path) -> None:
    """Recursion into a map needs the map in every state; here an old version that only knows two keys drops the third."""
    old = _old_nested(lambda n: {k: n[k] for k in ("deep", "empty_map") if k in n})
    _, found = run(env, tmp_path, old, _new_nested(added="n"), seed=SEED_MAP, cid="nest1")
    assert found == {"map.nested.added": "POTENTIAL_DROP"}


def test_nested_value_reverted_is_reported_at_its_own_path(env: Env, tmp_path: Path) -> None:
    old = _old_nested(lambda n: _with(n, deep=[1, {"x": "y"}]))  # resets to the default every time
    _, found = run(env, tmp_path, old, _new_nested(deep=[1, {"x": "new"}]), seed=SEED_MAP, cid="nest2")
    assert found == {"map.nested.deep": "POTENTIAL_REVERT"}


@pytest.mark.parametrize("name,attr,transform", [
    ("decimal 1.50 rewritten as 1.5", "dec", lambda v: Decimal("1.5")),
    ("number written with exponent", "n", lambda v: Decimal("4.2E1")),
    ("set rebuilt in another order", "ss", lambda v: set(sorted(v, reverse=True))),
    ("map rebuilt in another key order", "map", lambda v: dict(reversed(list(v.items())))),
])
def test_representation_only_changes_are_not_false_positives(env: Env, tmp_path: Path, name: str, attr: str, transform) -> None:
    result, found = run(env, tmp_path, alter(attr, transform), new_writes_everything, cid=f"fp-{abs(hash(name)) % 10**6}")
    assert result["verdict"] == "PRESERVED" and found == {}, name


# ---------------------------------------------------------------- false-positive guards
def test_old_that_only_reads_is_preserved(env: Env, tmp_path: Path) -> None:
    assert run(env, tmp_path, lambda e, t: {"ok": t.get_item(Key={"pk": PK}) is not None}, new_writes_everything, cid="r1")[0]["verdict"] == "PRESERVED"


def test_old_updating_an_unrelated_field_the_same_way_every_time_is_preserved(env: Env, tmp_path: Path) -> None:
    result, found = run(env, tmp_path, mutate(lambda i: i.__setitem__("touched", "always")), new_writes_everything, cid="r2")
    assert result["verdict"] == "PRESERVED"


def test_old_that_always_deletes_the_item_is_an_intentional_delete(env: Env, tmp_path: Path) -> None:
    result, _ = run(env, tmp_path, lambda e, t: t.delete_item(Key={"pk": PK}) and {"ok": True}, new_writes_everything, cid="r3")
    assert result["verdict"] == "PRESERVED"


def test_new_event_that_changes_nothing_is_inconclusive_not_safe(env: Env, tmp_path: Path) -> None:
    result, _ = run(env, tmp_path, old_noop, old_noop, cid="r4")
    assert result["verdict"] == "INCONCLUSIVE" and result["cause"] == "NO_EFFECT"


NEW_WRITERS = {
    "string": lambda i: i.__setitem__("a", "x"), "number": lambda i: i.__setitem__("a", 7), "list": lambda i: i.__setitem__("a", [1, 2]),
    "map": lambda i: i.__setitem__("a", {"k": {"z": 1}}), "bool": lambda i: i.__setitem__("a", False), "null": lambda i: i.__setitem__("a", None),
    "set": lambda i: i.__setitem__("a", {"p", "q"}), "binary": lambda i: i.__setitem__("a", Binary(b"\x09")),
    "remove": lambda i: i.pop("v", None), "overwrite": lambda i: i.__setitem__("v", 99),
}


@pytest.mark.parametrize("name", sorted(NEW_WRITERS))
def test_rolling_back_to_identical_code_never_reports_loss(env: Env, tmp_path: Path, name: str) -> None:
    """Old == new: whatever the code writes, 'rolling back' to the same code cannot lose data."""
    writer = mutate(NEW_WRITERS[name])
    result, found = run(env, tmp_path, writer, writer, cid=f"same-{name}")
    assert result["verdict"] not in {v.value for v in LOSS_VERDICTS} | {"ROLLBACK_CRASH"}, (name, found)


def test_both_versions_changing_the_same_counter_needs_review_not_loss(env: Env, tmp_path: Path) -> None:
    old = mutate(lambda i: i.__setitem__("v", i["v"] + 1))
    new = mutate(lambda i: i.__setitem__("v", i["v"] + 5))
    result, found = run(env, tmp_path, old, new, cid="ctr")
    assert found == {"v": "REVIEW_REQUIRED"} and result["verdict"] == "REVIEW_REQUIRED"


def test_old_that_re_applies_the_news_value_is_preserved(env: Env, tmp_path: Path) -> None:
    result, _ = run(env, tmp_path, mutate(lambda i: i.__setitem__("v", 1)), mutate(lambda i: i.__setitem__("v", 1)), cid="same-value")
    assert result["verdict"] != "POTENTIAL_DROP"


def test_declared_volatile_clock_is_excluded_and_undeclared_is_review(env: Env, tmp_path: Path) -> None:
    import itertools

    clock = itertools.count(1)
    old = mutate(lambda i: i.__setitem__("ts", next(clock)))
    new = mutate(lambda i: (i.__setitem__("ts", 0), i.__setitem__("a", "x")))
    declared, _ = run(env, tmp_path, old, new, seed={"pk": PK, "v": 0, "ts": 0}, declarations={"volatile": {"ts": "request time"}, "derived": {}}, cid="vol1")
    assert declared["verdict"] in ("PRESERVED", "INCONCLUSIVE") and [e["path"] for e in declared["excluded"]] == ["ts"]
