"""Sample order service, OLD version (v1), deliberately unsafe to roll back to.

It loads the whole order into its own model and writes the whole model back (PutItem),
so every attribute it does not know about is erased. It also coerces unknown status values,
restores a removed promo code from history, and recomputes the total ignoring line discounts.
"""

import os
from datetime import UTC, datetime

import boto3

_TABLE = None
KNOWN = ("pk", "status", "address", "items", "total", "updated_at", "promo_code", "promo_history")
KNOWN_STATUS = ("pending", "paid", "shipped", "cancelled")


def get_table():
    global _TABLE
    if _TABLE is None:
        _TABLE = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return _TABLE


def _load(pk):
    return get_table().get_item(Key={"pk": pk}, ConsistentRead=True).get("Item")


def _model(item):
    """The old code's idea of an order: only attributes it knows."""
    model = {name: item[name] for name in KNOWN if name in item}
    if model.get("status") not in KNOWN_STATUS:
        model["status"] = "pending"  # unknown status is coerced
    if "promo_code" not in model and model.get("promo_history"):
        model["promo_code"] = model["promo_history"][-1]  # self-heal
    model["total"] = sum(line["qty"] * line["price"] for line in model.get("items", []))
    return model


def _set_address(event, now):
    item = _load(event["pk"])
    if item is None:
        return {"ok": False, "reason": "order not found"}
    model = _model(item)
    model["address"] = {name: event["address"][name] for name in ("street", "city", "zip")}
    model["updated_at"] = now
    get_table().put_item(Item=model)  # full overwrite
    return {"ok": True}


def handler(event, context):
    op = event["op"]
    pk = event["pk"]
    if op == "set_address":
        return _set_address(event, event["now"])
    if op == "set_address_clock":
        return _set_address(event, datetime.now(UTC).isoformat())
    if op == "label":
        item = _load(pk)
        if item is None:
            return {"ok": False, "reason": "order not found"}
        labels = {"pending": "Awaiting payment", "paid": "Paid", "shipped": "On its way", "cancelled": "Cancelled"}
        return {"ok": True, "label": labels[item["status"]]}  # KeyError for an unknown status
    if op == "delete_order":
        get_table().delete_item(Key={"pk": pk})
        return {"ok": True}
    raise ValueError(f"unknown op {op!r}")
