"""Case files: seeds, events, declarations and (optionally) expectations."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from backstep.compare import Declarations
from backstep.errors import InvalidValueError
from backstep.gate import Acknowledgement
from backstep.lock import RESERVED_KEY_PREFIX, is_reserved
from backstep.typed import Item, item_from_plain

KEY_ATTRIBUTE = "pk"
MAX_EVENT_BYTES = 16_384
MAX_SEED_BYTES = 65_536
MAX_CASE_FILE_BYTES = 262_144
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ALLOWED_TOP = {"id", "title", "description", "seeds", "new_event", "old_event", "declarations", "acknowledged", "expected"}


@dataclass(frozen=True)
class Case:
    id: str
    title: str
    description: str
    seeds: dict[str, Item]  # table key -> typed item
    new_event: dict[str, Any]
    old_event: dict[str, Any]
    declarations: Declarations
    declarations_raw: dict[str, dict[str, str]]
    acknowledged: tuple[Acknowledgement, ...] = ()
    expected: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(self.seeds)


def _event(raw: Any, name: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        raise InvalidValueError(f"'{name}' must be a non-empty JSON object")
    _reject_floats(raw, name)
    _reject_reserved(raw, name)
    if len(json.dumps(raw, sort_keys=True)) > MAX_EVENT_BYTES:
        raise InvalidValueError(f"'{name}' is larger than {MAX_EVENT_BYTES} bytes")
    return raw


def _reject_reserved(value: Any, where: str) -> None:
    """No string, key or nested value in an event or seed may start with Backstep's reserved prefix.

    The target function could otherwise be told to read, overwrite or delete the lease item.
    """
    if isinstance(value, str):
        if is_reserved(value) or RESERVED_KEY_PREFIX in value:
            raise InvalidValueError(f"{where}: values containing {RESERVED_KEY_PREFIX!r} are reserved for Backstep")
    elif isinstance(value, dict):
        for key, child in value.items():
            _reject_reserved(key, f"{where} (key)")
            _reject_reserved(child, f"{where}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _reject_reserved(child, f"{where}[{index}]")


def _reject_floats(value: Any, where: str) -> None:
    if isinstance(value, float):
        raise InvalidValueError(f"{where}: floats are not allowed; use integers or strings")
    if isinstance(value, dict):
        for key, child in value.items():
            _reject_floats(child, f"{where}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _reject_floats(child, f"{where}[{index}]")


def parse_case(raw: Mapping[str, Any], source: str = "<case>") -> Case:
    if not isinstance(raw, dict):
        raise InvalidValueError(f"{source}: a case must be a JSON object")
    unknown = set(raw) - _ALLOWED_TOP
    if unknown:
        raise InvalidValueError(f"{source}: unknown fields {sorted(unknown)}")
    case_id = raw.get("id")
    if not isinstance(case_id, str) or not _ID_RE.match(case_id):
        raise InvalidValueError(f"{source}: 'id' must match {_ID_RE.pattern}")
    seeds_raw = raw.get("seeds")
    if not isinstance(seeds_raw, list) or not seeds_raw:
        raise InvalidValueError(f"{source}: 'seeds' must be a non-empty list of items")
    seeds: dict[str, Item] = {}
    for position, seed in enumerate(seeds_raw):
        _reject_reserved(seed, f"{source}: seed {position}")
        item = item_from_plain(seed)
        key_value = item.get(KEY_ATTRIBUTE)
        if key_value is None or set(key_value) != {"S"} or not key_value["S"]:
            raise InvalidValueError(f"{source}: seed {position} needs a non-empty string '{KEY_ATTRIBUTE}'")
        key = key_value["S"]
        if key.startswith(RESERVED_KEY_PREFIX):
            raise InvalidValueError(f"{source}: keys starting with {RESERVED_KEY_PREFIX!r} are reserved for Backstep")
        if len(json.dumps(seed, sort_keys=True)) > MAX_SEED_BYTES:
            raise InvalidValueError(f"{source}: seed {position} is larger than {MAX_SEED_BYTES} bytes")
        if key in seeds:
            raise InvalidValueError(f"{source}: duplicate seed key {key!r}")
        seeds[key] = item
    declarations_raw = raw.get("declarations", {})
    if not isinstance(declarations_raw, dict) or set(declarations_raw) - {"volatile", "derived"}:
        raise InvalidValueError(f"{source}: 'declarations' may only contain 'volatile' and 'derived'")
    volatile = declarations_raw.get("volatile", {})
    derived = declarations_raw.get("derived", {})
    declarations = Declarations(volatile, derived)
    acks = tuple(Acknowledgement.from_dict(entry) for entry in raw.get("acknowledged", []))
    return Case(
        id=case_id,
        title=str(raw.get("title", case_id)),
        description=str(raw.get("description", "")),
        seeds=seeds,
        new_event=_event(raw.get("new_event"), "new_event"),
        old_event=_event(raw.get("old_event"), "old_event"),
        declarations=declarations,
        declarations_raw={"volatile": dict(volatile), "derived": dict(derived)},
        acknowledged=acks,
        expected=dict(raw.get("expected", {})),
        raw=dict(raw),
    )


def load_case_file(path: Path) -> Case:
    if path.is_symlink():
        raise InvalidValueError(f"{path}: symbolic links are not accepted as case files")
    if path.stat().st_size > MAX_CASE_FILE_BYTES:
        raise InvalidValueError(f"{path}: larger than {MAX_CASE_FILE_BYTES} bytes")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise InvalidValueError(f"{path}: invalid JSON: {exc}") from exc
    return parse_case(raw, str(path))


def load_cases(directory: Path, only: Optional[set[str]] = None) -> list[Case]:
    files = sorted(directory.glob("*.json"))
    if not files:
        raise InvalidValueError(f"no case files in {directory}")
    cases = [load_case_file(path) for path in files]
    ids = [case.id for case in cases]
    if len(set(ids)) != len(ids):
        raise InvalidValueError("duplicate case ids")
    if only:
        missing = only - set(ids)
        if missing:
            raise InvalidValueError(f"unknown case ids: {sorted(missing)}")
        cases = [case for case in cases if case.id in only]
    return cases
