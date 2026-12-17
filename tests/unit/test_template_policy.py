"""The runner's IAM policy must allow every API call the runner makes, and the target's must allow nothing more than item operations."""

from __future__ import annotations

import ast
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


class _Loader(yaml.SafeLoader):
    pass


def _tagged(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> dict:
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}


_Loader.add_multi_constructor("!", _tagged)


def template() -> dict:
    return yaml.load((ROOT / "template.yaml").read_text(), Loader=_Loader)  # noqa: S506 - SafeLoader subclass


def actions(role: str) -> set[str]:
    out: set[str] = set()
    for policy in template()["Resources"][role]["Properties"]["Policies"]:
        for statement in policy["PolicyDocument"]["Statement"]:
            acts = statement["Action"]
            out.update([acts] if isinstance(acts, str) else acts)
    return out


# boto3 operation -> IAM action, for the calls made by code that runs inside the runner Lambda
RUNNER_CALLS = {
    "get_item": "dynamodb:GetItem", "put_item": "dynamodb:PutItem", "delete_item": "dynamodb:DeleteItem", "update_item": "dynamodb:UpdateItem",
    "describe_table": "dynamodb:DescribeTable", "list_tags_of_resource": "dynamodb:ListTagsOfResource", "transact_get_items": "dynamodb:GetItem",
    "invoke": "lambda:InvokeFunction", "get_function_configuration": "lambda:GetFunctionConfiguration",
    "get_object": "s3:GetObject", "put_object": "s3:PutObject", "head_object": "s3:GetObject",
}
RUNNER_MODULES = ["state.py", "lock.py", "invoker.py", "preflight.py", "sink.py", "runner.py", "experiment.py"]


def called_operations() -> set[str]:
    found: set[str] = set()
    for name in RUNNER_MODULES:
        for node in ast.walk(ast.parse((ROOT / "src/backstep" / name).read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in (*RUNNER_CALLS, "scan", "get_paginator", "paginate"):
                found.add(node.func.attr)
    return found


def test_runner_policy_covers_every_call_the_runner_code_makes() -> None:
    granted = actions("RunnerRole")
    missing = {RUNNER_CALLS[op] for op in called_operations() if op in RUNNER_CALLS} - granted
    assert not missing, f"runner code calls APIs its IAM policy does not allow: {sorted(missing)}"
    assert "dynamodb:Scan" in granted  # paginated scan for stray detection
    assert "s3:ListBucket" in granted  # a missing key must be a 404, not a 403


def test_runner_policy_has_no_wildcards_and_target_policy_is_item_operations_only() -> None:
    for role in ("RunnerRole", "TargetRole"):
        assert not any("*" in a for a in actions(role)), role
    assert actions("TargetRole") <= {"dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "logs:CreateLogStream", "logs:PutLogEvents"}


def test_no_resource_star_in_policies() -> None:
    for role in ("RunnerRole", "TargetRole"):
        for policy in template()["Resources"][role]["Properties"]["Policies"]:
            for statement in policy["PolicyDocument"]["Statement"]:
                resources = statement["Resource"]
                assert resources != "*" and "*" not in (resources if isinstance(resources, list) and all(isinstance(r, str) for r in resources) else [])


def test_bucket_is_private_encrypted_and_expiring() -> None:
    props = template()["Resources"]["ResultsBucket"]["Properties"]
    assert all(props["PublicAccessBlockConfiguration"].values())
    assert props["BucketEncryption"] and props["LifecycleConfiguration"]["Rules"][0]["ExpirationInDays"] == 7


def test_runner_has_no_automatic_retries_and_table_is_tagged() -> None:
    res = template()["Resources"]
    assert res["RunnerFunction"]["Properties"]["EventInvokeConfig"]["MaximumRetryAttempts"] == 0
    tags = {t["Key"]: t["Value"] for t in res["ScratchTable"]["Properties"]["Tags"]}
    assert tags["backstep-scratch"] == "true"
