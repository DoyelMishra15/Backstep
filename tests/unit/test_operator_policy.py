"""docs/OPERATOR_POLICY.json must cover every AWS call the operator tooling makes (and not be a wildcard)."""

from __future__ import annotations

import json
import re

from tests.conftest import ROOT

# boto3 method -> IAM action the call needs
NEEDED = {
    "describe_stacks": "cloudformation:DescribeStacks",
    "list_versions_by_function": "lambda:ListVersionsByFunction",
    "get_function_configuration": "lambda:GetFunctionConfiguration",
    "get_function": "lambda:GetFunction",
    "invoke": "lambda:InvokeFunction",
    "get_item": "dynamodb:GetItem",
    "transact_get_items": "dynamodb:GetItem",  # TransactGetItems is authorised by GetItem
    "put_item": "dynamodb:PutItem",
    "update_item": "dynamodb:UpdateItem",
    "delete_item": "dynamodb:DeleteItem",
    "scan": "dynamodb:Scan",
    "describe_table": "dynamodb:DescribeTable",
    "list_tags_of_resource": "dynamodb:ListTagsOfResource",
    "get_object": "s3:GetObject",
    "put_object": "s3:PutObject",
    "delete_object": "s3:DeleteObject",
    "delete_objects": "s3:DeleteObject",
    "head_object": "s3:GetObject",
    "list_object_versions": "s3:ListBucketVersions",
    "get_public_access_block": "s3:GetBucketPublicAccessBlock",
}
UNCHECKED = {"get_caller_identity", "get_paginator", "paginate", "client"}  # sts:GetCallerIdentity needs no permission


def _granted() -> set[str]:
    doc = json.loads((ROOT / "docs/OPERATOR_POLICY.json").read_text())
    actions: set[str] = set()
    for stmt in doc["Statement"]:
        got = stmt["Action"]
        actions |= {got} if isinstance(got, str) else set(got)
    return actions


def test_policy_grants_every_action_the_operator_tools_call() -> None:
    granted = _granted()
    assert not any("*" in a for a in granted), "no wildcard actions"
    called: set[str] = set()
    for name in ("cli.py", "verify.py", "teardown.py", "state.py", "lock.py", "sink.py", "preflight.py", "invoker.py"):
        text = (ROOT / "src/backstep" / name).read_text()
        called |= set(re.findall(r"\b(?:_?client|s3|lam|ddb|cfn|sts)\.([a-z_]+)\(", text))
    called -= UNCHECKED
    missing_map = {c for c in called if c not in NEEDED and c not in {"invoke"}}
    assert not missing_map, f"calls with no mapped IAM action: {missing_map}"
    needed = {NEEDED[c] for c in called if c in NEEDED}
    assert needed <= granted, f"policy lacks: {needed - granted}"


def test_policy_has_no_resource_wildcard() -> None:
    doc = json.loads((ROOT / "docs/OPERATOR_POLICY.json").read_text())
    for stmt in doc["Statement"]:
        res = [stmt["Resource"]] if isinstance(stmt["Resource"], str) else stmt["Resource"]
        assert all(r != "*" for r in res), stmt["Sid"]
