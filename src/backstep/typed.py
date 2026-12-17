"""Type-preserving representation of DynamoDB values.

Values use DynamoDB's own typed form, for example ``{"S": "paid"}`` or ``{"N": "250"}``.
Numbers stay as strings and are compared as exact decimals, never as floats.
``ABSENT`` is a value of its own, distinct from ``NULL``, the empty string, zero and false.
"""

from __future__ import annotations

import base64
import binascii
import json
from decimal import Context, Decimal, InvalidOperation
from typing import Any, Union

from backstep.errors import InvalidValueError, UnsupportedValueError

AttributeValue = dict[str, Any]
Item = dict[str, AttributeValue]

TYPE_KEYS = frozenset({"S", "N", "B", "BOOL", "NULL", "L", "M", "SS", "NS", "BS"})
MAX_ITEM_BYTES = 400_000  # DynamoDB's item limit is 400 KB

_NUM_CTX = Context(prec=80, Emin=-999, Emax=999)
_MAX_DIGITS = 38
_MIN_EXPONENT = -130
_MAX_EXPONENT = 125


class _Absent:
    """Sentinel for a missing attribute. Using it in a boolean context is a bug."""

    _instance: _Absent | None = None

    def __new__(cls) -> _Absent:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "ABSENT"

    def __bool__(self) -> bool:
        raise TypeError("ABSENT must never be used in a boolean context; compare with 'is ABSENT'")


ABSENT = _Absent()
Value = Union[AttributeValue, _Absent]


# ---------------------------------------------------------------- numbers

def parse_number(text: str) -> Decimal:
    """Parse a DynamoDB number string exactly. Rejects NaN, infinity and out-of-range values."""
    if not isinstance(text, str):
        raise InvalidValueError(f"number must be a string, got {type(text).__name__}")
    try:
        value = Decimal(text.strip())
    except InvalidOperation as exc:
        raise InvalidValueError(f"invalid number {text!r}") from exc
    if not value.is_finite():
        raise InvalidValueError(f"number {text!r} is not finite")
    if value == 0:
        return Decimal(0)
    normal = value.normalize(_NUM_CTX)
    digits = len(normal.as_tuple().digits)
    if digits > _MAX_DIGITS:
        raise InvalidValueError(f"number {text!r} has more than {_MAX_DIGITS} significant digits")
    adjusted = normal.adjusted()
    if adjusted < _MIN_EXPONENT or adjusted > _MAX_EXPONENT:
        raise InvalidValueError(f"number {text!r} is outside DynamoDB's range")
    return normal


def _number_text(text: str) -> str:
    value = parse_number(text)
    if value == 0:
        return "0"
    return format(value, "f") if -30 < value.adjusted() < 30 else str(value)


# ---------------------------------------------------------------- validation

def validate(av: Any, path: str = "") -> None:
    """Raise if ``av`` is not a supported, well-formed typed DynamoDB value."""
    where = path or "<root>"
    if not isinstance(av, dict) or len(av) != 1:
        raise UnsupportedValueError(f"{where}: expected a single-type DynamoDB value, got {av!r}")
    (tag, body), = av.items()
    if tag not in TYPE_KEYS:
        raise UnsupportedValueError(f"{where}: unsupported DynamoDB type {tag!r}")
    if tag == "S":
        if not isinstance(body, str):
            raise InvalidValueError(f"{where}: S must be a string")
    elif tag == "N":
        parse_number(body)
    elif tag == "B":
        if not isinstance(body, (bytes, bytearray)):
            raise InvalidValueError(f"{where}: B must be bytes")
    elif tag == "BOOL":
        if not isinstance(body, bool):
            raise InvalidValueError(f"{where}: BOOL must be a boolean")
    elif tag == "NULL":
        if body is not True:
            raise InvalidValueError(f"{where}: NULL must be true")
    elif tag == "L":
        if not isinstance(body, list):
            raise InvalidValueError(f"{where}: L must be a list")
        for index, child in enumerate(body):
            validate(child, f"{path}[{index}]")
    elif tag == "M":
        if not isinstance(body, dict):
            raise InvalidValueError(f"{where}: M must be a map")
        for key, child in body.items():
            if not isinstance(key, str):
                raise InvalidValueError(f"{where}: map keys must be strings")
            validate(child, f"{path}.{key}" if path else key)
    else:  # SS, NS, BS
        if not isinstance(body, list) or not body:
            raise InvalidValueError(f"{where}: {tag} must be a non-empty list")
        if tag == "SS":
            if not all(isinstance(member, str) for member in body) or len(set(body)) != len(body):
                raise InvalidValueError(f"{where}: SS needs unique strings")
        elif tag == "NS":
            numbers = [parse_number(member) for member in body]
            if len(set(numbers)) != len(numbers):
                raise InvalidValueError(f"{where}: NS needs unique numbers")
        else:
            if not all(isinstance(member, (bytes, bytearray)) for member in body):
                raise InvalidValueError(f"{where}: BS needs bytes")
            if len({bytes(member) for member in body}) != len(body):
                raise InvalidValueError(f"{where}: BS needs unique members")


def validate_item(item: Any) -> None:
    if not isinstance(item, dict) or not item:
        raise InvalidValueError("an item must be a non-empty mapping of attribute names to typed values")
    for name, value in item.items():
        if not isinstance(name, str) or not name:
            raise InvalidValueError("attribute names must be non-empty strings")
        validate(value, name)
    if len(json.dumps(item_to_jsonable(item))) > MAX_ITEM_BYTES:
        raise InvalidValueError("item is larger than the 400 KB DynamoDB limit")


# ---------------------------------------------------------------- canonical form and equality

def _canon(av: AttributeValue) -> Any:
    ((tag, body),) = av.items()
    if tag == "S":
        return {"S": body}
    if tag == "N":
        return {"N": _number_text(body)}
    if tag == "B":
        return {"B": base64.b64encode(bytes(body)).decode("ascii")}
    if tag == "BOOL":
        return {"BOOL": body}
    if tag == "NULL":
        return {"NULL": True}
    if tag == "L":
        return {"L": [_canon(child) for child in body]}
    if tag == "M":
        return {"M": {key: _canon(child) for key, child in sorted(body.items())}}
    if tag == "SS":
        return {"SS": sorted(body)}
    if tag == "NS":
        return {"NS": [_number_text(member) for member in sorted(body, key=parse_number)]}
    return {"BS": sorted(base64.b64encode(bytes(member)).decode("ascii") for member in body)}


def canonical(value: Value) -> str:
    """Deterministic text for a value. Two values are equal exactly when their canonical text is equal."""
    if value is ABSENT:
        return "ABSENT"
    assert isinstance(value, dict)
    return json.dumps(_canon(value), sort_keys=True, separators=(",", ":"))


def equal(left: Value, right: Value) -> bool:
    return canonical(left) == canonical(right)


# ---------------------------------------------------------------- plain JSON <-> typed

def from_plain(obj: Any) -> AttributeValue:
    """Convert plain JSON (as written in case files) to a typed value.

    Strings, integers, booleans, null, objects and arrays map to S, N, BOOL, NULL, M and L.
    Floats are rejected. Explicit wrappers: ``{"$n": "12.50"}``, ``{"$ss": [..]}``,
    ``{"$ns": [..]}``, ``{"$bs": [base64, ..]}``, ``{"$b": base64}``.
    """
    if obj is None:
        return {"NULL": True}
    if isinstance(obj, bool):
        return {"BOOL": obj}
    if isinstance(obj, int):
        parse_number(str(obj))
        return {"N": str(obj)}
    if isinstance(obj, float):
        raise InvalidValueError(f"floats are not allowed ({obj!r}); write decimals as {{\"$n\": \"{obj}\"}}")
    if isinstance(obj, str):
        return {"S": obj}
    if isinstance(obj, list):
        return {"L": [from_plain(child) for child in obj]}
    if isinstance(obj, dict):
        if len(obj) == 1:
            ((key, body),) = obj.items()
            if key in ("$n", "$ss", "$ns", "$bs", "$b"):
                return _wrapper(key, body)
        for key in obj:
            if not isinstance(key, str):
                raise InvalidValueError("object keys must be strings")
            if key.startswith("$"):
                raise InvalidValueError(f"attribute name {key!r} starts with '$', which is reserved")
        return {"M": {key: from_plain(child) for key, child in obj.items()}}
    raise UnsupportedValueError(f"unsupported value of type {type(obj).__name__}")


def _b64(text: Any) -> bytes:
    if not isinstance(text, str):
        raise InvalidValueError("binary values are written as base64 strings")
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidValueError(f"invalid base64 {text!r}") from exc


def _wrapper(key: str, body: Any) -> AttributeValue:
    if key == "$n":
        if isinstance(body, bool) or not isinstance(body, (str, int)):
            raise InvalidValueError("$n takes a decimal string or an integer")
        text = str(body)
        parse_number(text)
        return {"N": text}
    if key == "$b":
        return {"B": _b64(body)}
    if not isinstance(body, list) or not body:
        raise InvalidValueError(f"{key} takes a non-empty list")
    if key == "$ss":
        result: AttributeValue = {"SS": list(body)}
    elif key == "$ns":
        result = {"NS": [str(member) for member in body]}
    else:
        result = {"BS": [_b64(member) for member in body]}
    validate(result)
    return result


def item_from_plain(obj: Any) -> Item:
    if not isinstance(obj, dict):
        raise InvalidValueError("an item must be a JSON object")
    item = {name: from_plain(value) for name, value in obj.items()}
    validate_item(item)
    return item


def to_jsonable(av: Value) -> Any:
    """JSON-safe copy of a typed value (bytes become base64 text). ABSENT becomes the string 'ABSENT'."""
    if av is ABSENT:
        return "ABSENT"
    assert isinstance(av, dict)
    ((tag, body),) = av.items()
    if tag == "B":
        return {"B": base64.b64encode(bytes(body)).decode("ascii")}
    if tag == "BS":
        return {"BS": [base64.b64encode(bytes(member)).decode("ascii") for member in body]}
    if tag == "L":
        return {"L": [to_jsonable(child) for child in body]}
    if tag == "M":
        return {"M": {key: to_jsonable(child) for key, child in body.items()}}
    return {tag: body}


def from_jsonable(obj: Any) -> Value:
    if obj == "ABSENT":
        return ABSENT
    if not isinstance(obj, dict) or len(obj) != 1:
        raise InvalidValueError(f"not a typed JSON value: {obj!r}")
    ((tag, body),) = obj.items()
    if tag == "B":
        return {"B": _b64(body)}
    if tag == "BS":
        return {"BS": [_b64(member) for member in body]}
    if tag == "L":
        return {"L": [_non_absent(from_jsonable(child)) for child in body]}
    if tag == "M":
        return {"M": {key: _non_absent(from_jsonable(child)) for key, child in body.items()}}
    result: AttributeValue = {tag: body}
    validate(result)
    return result


def _non_absent(value: Value) -> AttributeValue:
    if value is ABSENT:
        raise InvalidValueError("ABSENT cannot be nested inside a value")
    assert isinstance(value, dict)
    return value


def item_to_jsonable(item: Item) -> dict[str, Any]:
    return {name: to_jsonable(value) for name, value in item.items()}


def item_from_jsonable(obj: Any) -> Item:
    if not isinstance(obj, dict):
        raise InvalidValueError("an item must be a JSON object")
    return {name: _non_absent(from_jsonable(value)) for name, value in obj.items()}


# ---------------------------------------------------------------- paths

def format_path(parts: tuple[str, ...]) -> str:
    """Dotted path text. Dots and backslashes inside attribute names are escaped with a backslash."""
    return ".".join(part.replace("\\", "\\\\").replace(".", "\\.") for part in parts)


def parse_path(text: str) -> tuple[str, ...]:
    if text == "":
        return ()
    parts: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 1
            if index >= len(text):
                raise InvalidValueError(f"dangling escape in path {text!r}")
            current.append(text[index])
        elif char == ".":
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    parts.append("".join(current))
    if any(part == "" for part in parts):
        raise InvalidValueError(f"empty segment in path {text!r}")
    return tuple(parts)


def is_map(value: Value) -> bool:
    return value is not ABSENT and isinstance(value, dict) and "M" in value


def child(value: Value, key: str) -> Value:
    """The attribute ``key`` of a map value, or ABSENT."""
    if not is_map(value):
        return ABSENT
    assert isinstance(value, dict)
    found: Value = value["M"].get(key, ABSENT)
    return found


# ---------------------------------------------------------------- display

def display(value: Value, limit: int = 140) -> str:
    """Short, type-aware text for reports, for example ``"paid" (S)`` or ``false (BOOL)``."""
    if value is ABSENT:
        return "absent"
    assert isinstance(value, dict)
    ((tag, body),) = value.items()
    if tag == "S":
        text = f'"{body}"'
    elif tag == "N":
        text = _number_text(body)
    elif tag == "BOOL":
        text = "true" if body else "false"
    elif tag == "NULL":
        text = "null"
    elif tag == "B":
        text = "base64:" + base64.b64encode(bytes(body)).decode("ascii")
    else:
        text = json.dumps(to_jsonable(value), sort_keys=True, separators=(",", ":"))
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return f"{text} ({tag})"
