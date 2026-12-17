"""Sample order service, CORRECTED old version (v1p).

Same operations as v1, but written to be safe to roll back to: UpdateItem on the fields it owns,
no coercion, no self-healing, no total recomputation, and it knows the new gift_hold status.
"""

import os
from datetime import UTC, datetime

import boto3
from botocore.exceptions import ClientError

_TABLE = None
LABELS = {
    "pending": "Awaiting payment",
    "paid": "Paid",
    "shipped": "On its way",
    "cancelled": "Cancelled",
    "gift_hold": "Held for gift",
}


def get_table():
    global _TABLE
    if _TABLE is None:
        _TABLE = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return _TABLE


def _set_address(event, now):
    names = {"#pk": "pk", "#a": "address", "#u": "updated_at"}
    values = {":now": now}
    clauses = ["#u = :now"]
    for index, field in enumerate(("street", "city", "zip")):
        names[f"#f{index}"] = field
        values[f":f{index}"] = event["address"][field]
        clauses.append(f"#a.#f{index} = :f{index}")
    try:
        get_table().update_item(
            Key={"pk": event["pk"]},
            UpdateExpression="SET " + ", ".join(clauses),
            ConditionExpression="attribute_exists(#pk)",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return {"ok": False, "reason": "order not found"}
        raise
    return {"ok": True}


def handler(event, context):
    op = event["op"]
    pk = event["pk"]
    if op == "set_address":
        return _set_address(event, event["now"])
    if op == "set_address_clock":
        return _set_address(event, datetime.now(UTC).isoformat())
    if op == "label":
        item = get_table().get_item(Key={"pk": pk}, ConsistentRead=True).get("Item")
        if item is None:
            return {"ok": False, "reason": "order not found"}
        return {"ok": True, "label": LABELS[item["status"]]}
    if op == "delete_order":
        get_table().delete_item(Key={"pk": pk})
        return {"ok": True}
    raise ValueError(f"unknown op {op!r}")
