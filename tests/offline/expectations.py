"""Turn the hand-written expected patches in the case files into typed states."""

from __future__ import annotations

from typing import Any, Optional

from backstep.typed import item_from_plain, item_to_jsonable

VOLATILE = "$volatile"
_MARKER = item_to_jsonable(item_from_plain({"x": VOLATILE}))["x"]


def expected_state(seed: dict[str, Any], patch: dict[str, Any]) -> dict[str, Optional[dict[str, Any]]]:
    """Apply a patch ({pk: {set, remove}} or {pk: None}) to the seed. Returns key -> jsonable item/None."""
    out: dict[str, Optional[dict[str, Any]]] = {}
    for key, entry in patch.items():
        if entry is None:
            out[key] = None
            continue
        plain = dict(seed)
        for name in entry.get("remove", []):
            plain.pop(name, None)
        plain.update(entry.get("set", {}))
        out[key] = item_to_jsonable(item_from_plain(plain))
    return out


def same(expected: Optional[dict[str, Any]], actual: Optional[dict[str, Any]]) -> bool:
    """Equal, except that an attribute expected as $volatile only has to exist."""
    if expected is None or actual is None:
        return expected is None and actual is None
    if set(expected) != set(actual):
        return False
    return all(value == _MARKER or actual[name] == value for name, value in expected.items())
