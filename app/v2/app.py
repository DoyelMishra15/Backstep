"""Sample order service, NEW version (v2).

Writes new attributes with UpdateItem, so it never touches what it does not know about.
Used as the version being rolled back FROM.
"""

import os

import boto3
from botocore.exceptions import ClientError

_TABLE = None


def get_table():
    global _TABLE
    if _TABLE is None:
        _TABLE = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return _TABLE


def _update(pk, sets=None, removes=None):
    """UpdateItem that only succeeds when the order exists."""
    names = {"#pk": "pk"}
    values = {}
    parts = []
    if sets:
        clauses = []
        for index, (path, value) in enumerate(sets.items()):
            segments = path.split(".")
            alias = []
            for position, segment in enumerate(segments):
                placeholder = f"#s{index}_{position}"
                names[placeholder] = segment
                alias.append(placeholder)
            values[f":v{index}"] = value
            clauses.append(f"{'.'.join(alias)} = :v{index}")
        parts.append("SET " + ", ".join(clauses))
    if removes:
        clauses = []
        for index, path in enumerate(removes):
            placeholder = f"#r{index}"
            names[placeholder] = path
            clauses.append(placeholder)
        parts.append("REMOVE " + ", ".join(clauses))
    kwargs = {
        "Key": {"pk": pk},
        "UpdateExpression": " ".join(parts),
        "ConditionExpression": "attribute_exists(#pk)",
        "ExpressionAttributeNames": names,
    }
    if values:
        kwargs["ExpressionAttributeValues"] = values
    try:
        get_table().update_item(**kwargs)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return {"ok": False, "reason": "order not found"}
        raise
    return {"ok": True}


def handler(event, context):
    op = event["op"]
    pk = event["pk"]
    if op == "set_gift_note":
        return _update(pk, sets={"gift_note": event["gift_note"]})
    if op == "set_gift_note_null":
        return _update(pk, sets={"gift_note": None})
    if op == "set_flags":
        return _update(pk, sets={"gift_wrap": False, "loyalty_points": 0, "gift_message": ""})
    if op == "set_landmark":
        return _update(pk, sets={"address.landmark": event["landmark"]})
    if op == "set_status":
        return _update(pk, sets={"status": event["status"]})
    if op == "clear_promo":
        return _update(pk, removes=["promo_code"])
    if op == "add_line":
        current = get_table().get_item(Key={"pk": pk}, ConsistentRead=True).get("Item")
        if current is None:
            return {"ok": False, "reason": "order not found"}
        line = {"sku": event["sku"], "qty": 1, "price": event["price"], "discount": event["discount"]}
        items = list(current["items"]) + [line]
        total = sum(entry["qty"] * entry["price"] - entry.get("discount", 0) for entry in items)
        return _update(pk, sets={"items": items, "total": total})
    if op == "ship":
        return _update(pk, sets={"status": "shipped", "updated_at": event["now"]})
    if op == "set_address":
        sets = {f"address.{name}": value for name, value in event["address"].items()}
        sets["updated_at"] = event["now"]
        return _update(pk, sets=sets)
    if op == "delete_order":
        get_table().delete_item(Key={"pk": pk})
        return {"ok": True}
    raise ValueError(f"unknown op {op!r}")
