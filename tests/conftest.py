"""Shared fixtures. 'fake' = hand-written in-memory fakes; 'moto' = the moto AWS emulator (real boto3 request paths).

Neither is real AWS. Evidence from them is labelled offline-simulation and emulator respectively.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple

import boto3
import pytest
from moto import mock_aws

from backstep.config import Settings
from backstep.fakes import FakeDynamo, FakeInvoker
from backstep.lock import DynamoLease, InMemoryLease, LockTable
from backstep.preflight import VersionInfo
from backstep.state import DynamoStateStore

ROOT = Path(__file__).resolve().parents[1]
APPS = {"1": ROOT / "app/v1/app.py", "2": ROOT / "app/v1p/app.py", "3": ROOT / "app/v2/app.py"}
REGION = "us-east-1"


class Env(NamedTuple):
    kind: str
    client: Any  # low-level DynamoDB client (or FakeDynamo)
    table: Callable[[], Any]  # resource-style table factory for handlers
    settings: Settings
    store: DynamoStateStore
    lease: Callable[[str], Any]
    s3: Any
    environment: str
    steal: Callable[[], None]  # make some other owner hold the lease (simulates a takeover)
    lease_expired: Callable[[], None]  # make the current lease look expired

    def invoker(self, versions: dict[str, Path] | None = None) -> FakeInvoker:
        return FakeInvoker(self.client, versions or APPS, table=self.table)

    def items(self) -> dict[str, Any]:
        """Everything in the table, typed, including the lease item."""
        if self.kind == "fake":
            return dict(self.client.items)
        out = {}
        for page in self.client.get_paginator("scan").paginate(TableName="scratch", ConsistentRead=True):
            for item in page["Items"]:
                out[item["pk"]["S"]] = item
        return out


def version(number: str, code: str | None = None) -> VersionInfo:
    return VersionInfo(number, code or f"sha-{number}", f"cfg-{number}", "python3.12", "app.handler", 128, 10, "role", "scratch", "now", "", number)


@pytest.fixture(autouse=True)
def _dummy_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"), ("AWS_SESSION_TOKEN", "testing"),
                        ("AWS_DEFAULT_REGION", REGION), ("AWS_REGION", REGION)):
        monkeypatch.setenv(name, value)


@contextlib.contextmanager
def build_env(kind: str) -> Iterator[Env]:
    """A fresh backend. Callers must have dummy AWS credentials in the environment (see _dummy_credentials)."""
    if kind == "fake":
        backend = FakeDynamo()
        arn = "arn:aws:dynamodb:us-east-1:111111111111:table/scratch"
        settings = Settings(target_function="target", table_name="scratch", table_arn=arn, bucket="b")
        locks = LockTable()
        def steal_fake() -> None:
            locks.holder = {"owner": "thief", "token": "stolen", "expires_at": 2**40}

        def expire_fake() -> None:
            if locks.holder:
                locks.holder["expires_at"] = 0

        yield Env("fake", backend, backend.table, settings, DynamoStateStore(backend, settings), lambda rid: InMemoryLease(locks, rid), None,
                  "offline-simulation", steal_fake, expire_fake)
        return
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=REGION)
        arn = ddb.create_table(
            TableName="scratch", AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}], BillingMode="PAY_PER_REQUEST",
            Tags=[{"Key": "backstep-scratch", "Value": "true"}],
        )["TableDescription"]["TableArn"]
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket="results")
        resource = boto3.resource("dynamodb", region_name=REGION).Table("scratch")
        settings = Settings(target_function="target", table_name="scratch", table_arn=arn, bucket="results")
        def steal_moto() -> None:
            ddb.put_item(TableName="scratch", Item={"pk": {"S": "__backstep_lock__"}, "owner": {"S": "thief"}, "token": {"S": "stolen"},
                                                    "expires_at": {"N": str(2**40)}, "acquired_at": {"N": "0"}})

        def expire_moto() -> None:
            ddb.update_item(TableName="scratch", Key={"pk": {"S": "__backstep_lock__"}}, UpdateExpression="SET expires_at = :z",
                            ExpressionAttributeValues={":z": {"N": "0"}})

        yield Env("moto", ddb, lambda: resource, settings, DynamoStateStore(ddb, settings), lambda rid: DynamoLease(ddb, settings, rid), s3,
                  "emulator", steal_moto, expire_moto)


@pytest.fixture(params=["fake", "moto"])
def env(request: pytest.FixtureRequest) -> Iterator[Env]:
    with build_env(request.param) as built:
        yield built
