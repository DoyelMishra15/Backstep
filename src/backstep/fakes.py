"""In-memory stand-ins for DynamoDB and Lambda, so the real handlers and the real engine can run offline.

What is faithful: typed storage (everything is stored as DynamoDB wire-format JSON), the boto3
serializer rules (no floats), consistent reads, condition and update-expression semantics for the
subset the sample apps use, ClientError codes. What is not: throttling, latency, eventual
consistency, size limits, concurrency. Offline results are therefore NOT evidence about real AWS.
"""

from __future__ import annotations

import copy
import importlib.util
import re
import sys
import types
from pathlib import Path
from typing import Any, Callable, Optional

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from backstep.invoker import InvokeResult

_SER = TypeSerializer()
_DES = TypeDeserializer()


def _client_error(code: str, message: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


class FakeDynamo:
    """Backing store plus a low-level client view and a resource-style table view."""

    def __init__(self, table_name: str = "scratch", key: str = "pk") -> None:
        self.table_name = table_name
        self.key = key
        self.items: dict[str, dict[str, Any]] = {}
        self.tags = {"backstep-scratch": "true"}
        self.calls: list[str] = []

    # ---- low-level client API (what DynamoStateStore uses)
    def get_item(self, TableName: str, Key: dict[str, Any], ConsistentRead: bool = False, **_: Any) -> dict[str, Any]:
        self.calls.append("get_item")
        item = self.items.get(Key[self.key]["S"])
        return {"Item": copy.deepcopy(item)} if item is not None else {}

    def put_item(self, TableName: str, Item: dict[str, Any], **_: Any) -> dict[str, Any]:
        self.calls.append("put_item")
        self.items[Item[self.key]["S"]] = copy.deepcopy(Item)
        return {}

    def delete_item(self, TableName: str, Key: dict[str, Any], **_: Any) -> dict[str, Any]:
        self.calls.append("delete_item")
        self.items.pop(Key[self.key]["S"], None)
        return {}

    def transact_get_items(self, TransactItems: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append("transact_get_items")
        return {"Responses": [self.get_item(**entry["Get"]) for entry in TransactItems]}

    def scan(self, TableName: str, Select: Optional[str] = None, **_: Any) -> dict[str, Any]:
        return {"Count": len(self.items), "Items": [{self.key: {"S": key}} for key in self.items]}

    def get_paginator(self, name: str) -> FakeDynamo._Paginator:
        assert name == "scan"
        return FakeDynamo._Paginator(self)

    class _Paginator:
        def __init__(self, outer: FakeDynamo) -> None:
            self._outer = outer

        def paginate(self, **_: Any) -> list[dict[str, Any]]:
            return [{"Items": [{self._outer.key: {"S": key}} for key in list(self._outer.items)]}]

    def describe_table(self, TableName: str) -> dict[str, Any]:
        arn = f"arn:aws:dynamodb:us-east-1:111111111111:table/{self.table_name}"
        return {"Table": {"TableArn": arn, "TableStatus": "ACTIVE", "KeySchema": [{"AttributeName": self.key, "KeyType": "HASH"}]}}

    def list_tags_of_resource(self, ResourceArn: str) -> dict[str, Any]:
        return {"Tags": [{"Key": k, "Value": v} for k, v in self.tags.items()]}

    # ---- resource-style table (what the sample handlers use)
    def table(self) -> FakeTable:
        return FakeTable(self)


class FakeTable:
    def __init__(self, backend: FakeDynamo) -> None:
        self._b = backend

    def get_item(self, Key: dict[str, Any], ConsistentRead: bool = False) -> dict[str, Any]:
        item = self._b.items.get(Key[self._b.key])
        return {"Item": _DES.deserialize({"M": copy.deepcopy(item)})} if item is not None else {}

    def put_item(self, Item: dict[str, Any], **_: Any) -> dict[str, Any]:
        typed: dict[str, Any] = dict(_SER.serialize(Item)["M"])  # raises TypeError for floats, like boto3
        self._b.items[Item[self._b.key]] = typed
        return {}

    def delete_item(self, Key: dict[str, Any], **_: Any) -> dict[str, Any]:
        self._b.items.pop(Key[self._b.key], None)
        return {}

    def update_item(
        self,
        Key: dict[str, Any],
        UpdateExpression: str,
        ExpressionAttributeNames: Optional[dict[str, str]] = None,
        ExpressionAttributeValues: Optional[dict[str, Any]] = None,
        ConditionExpression: Optional[str] = None,
        **_: Any,
    ) -> dict[str, Any]:
        names = ExpressionAttributeNames or {}
        values = ExpressionAttributeValues or {}
        stored = self._b.items.get(Key[self._b.key])
        if ConditionExpression is not None:
            match = re.fullmatch(r"attribute_exists\((#\w+)\)", ConditionExpression.strip())
            if not match:
                raise NotImplementedError(f"unsupported condition: {ConditionExpression}")
            if stored is None or names[match.group(1)] not in stored:
                raise _client_error("ConditionalCheckFailedException", "The conditional request failed", "UpdateItem")
        item = _DES.deserialize({"M": copy.deepcopy(stored)}) if stored is not None else {self._b.key: Key[self._b.key]}
        for clause, body in re.findall(r"(SET|REMOVE)\s+(.*?)(?=\s+(?:SET|REMOVE)\s|$)", UpdateExpression.strip()):
            for part in (piece.strip() for piece in body.split(",")):
                if clause == "SET":
                    path_text, value_ref = (side.strip() for side in part.split("="))
                    self._set(item, [names[p] for p in path_text.split(".")], values[value_ref])
                else:
                    self._remove(item, [names[p] for p in part.split(".")])
        self._b.items[Key[self._b.key]] = dict(_SER.serialize(item)["M"])
        return {}

    @staticmethod
    def _set(item: dict[str, Any], path: list[str], value: Any) -> None:
        node = item
        for part in path[:-1]:
            if not isinstance(node.get(part), dict):
                raise _client_error("ValidationException", "The document path provided in the update expression is invalid for update", "UpdateItem")
            node = node[part]
        node[path[-1]] = value

    @staticmethod
    def _remove(item: dict[str, Any], path: list[str]) -> None:
        node = item
        for part in path[:-1]:
            node = node.get(part, {})
        node.pop(path[-1], None)


class FakeInvoker:
    """Runs the real handler module of each version against the fake table."""

    def __init__(self, backend: Any, versions: dict[str, Any], function_name: str = "target", table: Optional[Callable[[], Any]] = None) -> None:
        """``table`` returns the resource-style table the handlers use; defaults to the fake backend's table."""
        self._backend = backend
        self._table = table or backend.table
        self._modules = {number: self._load_any(number, path) for number, path in versions.items()}
        self.log: list[tuple[str, dict[str, Any]]] = []

    def _load_any(self, number: str, source: Any) -> Any:
        if callable(source):  # a Python callable (event, table) -> dict, used by tests to model other behaviours
            return types.SimpleNamespace(handler=lambda event, _ctx, fn=source: fn(event, self._table()))
        return self._load(number, source, self._table)

    @staticmethod
    def _load(number: str, path: Path, table: Callable[[], Any]) -> Any:
        name = f"_sample_app_v{number}_{abs(hash(str(path)))}"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        module.get_table = table  # type: ignore[attr-defined]  # the handlers call get_table() at run time
        return module

    def invoke(self, version: str, event: dict[str, Any]) -> InvokeResult:
        self.log.append((version, event))
        module = self._modules[version]
        try:
            body = module.handler(copy.deepcopy(event), None)
            ok, error, message = True, None, None
        except Exception as exc:  # a function error, as Lambda reports it
            body, ok, error, message = None, False, "Unhandled", f"{type(exc).__name__}: {exc}"
        return InvokeResult(
            version=version, ok=ok, payload=body, function_error=error, error_message=message,
            executed_version=version, request_id=f"fake-{len(self.log):04d}", duration_ms=1.0, log_tail=None,
        )
