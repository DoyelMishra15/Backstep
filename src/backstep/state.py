"""DynamoDB state management for the scratch table.

Snapshots read known keys with strongly consistent reads. A Scan is used only to discover stray
items (keys nobody asked about); it is never treated as a consistent snapshot of the table.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable, Mapping, Optional, Protocol, Sequence

from botocore.exceptions import BotoCoreError, ClientError

from backstep.compare import State
from backstep.config import SCRATCH_TAG_KEY, SCRATCH_TAG_VALUE, Settings
from backstep.errors import ResetError, SafetyError
from backstep.lock import LOCK_KEY, is_reserved
from backstep.typed import Item, equal, validate_item

LOG = logging.getLogger("backstep.state")
MAX_TRANSACT_ITEMS = 100


class StateStore(Protocol):
    """What the experiment needs from the scratch table."""

    def reset(self, target: State) -> None:
        """Make the table hold exactly ``target`` (keys mapped to None are deleted) and verify it."""

    def snapshot(self, keys: Sequence[str]) -> State:
        """Read the given keys with strongly consistent reads."""

    def discover_strays(self, known: Iterable[str]) -> list[str]:
        """Keys present in the table that are not in ``known``."""

    def capture(self, known: Sequence[str]) -> State:
        """Snapshot of ``known`` plus any stray keys found."""

    def leftovers(self) -> list[str]:
        """Every key in the table except the lease item. Empty means the table is clean."""


class DynamoStateStore:
    def __init__(self, client: Any, settings: Settings) -> None:
        self._client = client
        self._table = settings.table_name
        self._key = settings.key_attribute
        self._max_stray = settings.max_stray_items

    # ---- reads
    def _key_of(self, key: str) -> dict[str, Any]:
        return {self._key: {"S": key}}

    def snapshot(self, keys: Sequence[str]) -> State:
        unique = list(dict.fromkeys(keys))
        if any(is_reserved(key) for key in unique):
            raise ResetError("reserved Backstep keys cannot be read as case state")
        if not unique:
            return {}
        try:
            if len(unique) == 1:
                response = self._client.get_item(TableName=self._table, Key=self._key_of(unique[0]), ConsistentRead=True)
                return {unique[0]: response.get("Item")}
            if len(unique) > MAX_TRANSACT_ITEMS:
                raise ResetError(f"cases with more than {MAX_TRANSACT_ITEMS} keys are not supported")
            response = self._client.transact_get_items(
                TransactItems=[{"Get": {"TableName": self._table, "Key": self._key_of(key)}} for key in unique]
            )
            return {key: entry.get("Item") for key, entry in zip(unique, response["Responses"], strict=True)}
        except (ClientError, BotoCoreError) as exc:
            raise ResetError(f"snapshot failed: {exc}") from exc

    def discover_strays(self, known: Iterable[str]) -> list[str]:
        known_set = set(known)
        found: list[str] = []
        try:
            paginator = self._client.get_paginator("scan")
            for page in paginator.paginate(
                TableName=self._table, ProjectionExpression="#k", ExpressionAttributeNames={"#k": self._key}, ConsistentRead=True
            ):
                for item in page.get("Items", []):
                    value = item.get(self._key, {}).get("S")
                    if value is not None and value not in known_set and value != LOCK_KEY:
                        found.append(value)
        except (ClientError, BotoCoreError) as exc:
            raise ResetError(f"stray-item scan failed: {exc}") from exc
        return found

    def capture(self, known: Sequence[str]) -> State:
        strays = [key for key in self.discover_strays(known) if not is_reserved(key)]
        return self.snapshot([*known, *strays])

    def leftovers(self) -> list[str]:
        return self.discover_strays(())

    # ---- writes
    def reset(self, target: State) -> None:
        if any(is_reserved(key) for key in target):
            raise ResetError("reserved Backstep keys (including the lease item) cannot be part of a state")
        try:
            for key, item in target.items():
                if item is None:
                    self._client.delete_item(TableName=self._table, Key=self._key_of(key))
                else:
                    validate_item(item)
                    if item.get(self._key) != {"S": key}:
                        raise ResetError(f"item for key {key!r} does not carry that key in '{self._key}'")
                    self._client.put_item(TableName=self._table, Item=item)
            strays = self.discover_strays(target.keys())
            if len(strays) > self._max_stray:
                raise ResetError(f"{len(strays)} unexpected items found (limit {self._max_stray}); refusing to delete them")
            for key in strays:
                LOG.warning("deleting stray scratch item %s", key)
                self._client.delete_item(TableName=self._table, Key=self._key_of(key))
        except (ClientError, BotoCoreError) as exc:
            raise ResetError(f"reset failed: {exc}") from exc
        actual = self.snapshot(list(target.keys()))
        for key, expected in target.items():
            if not _items_equal(actual.get(key), expected):
                raise ResetError(f"verification failed for key {key!r}: the table does not hold the target state")


def _items_equal(left: Optional[Item], right: Optional[Item]) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return equal({"M": left}, {"M": right})


# ---------------------------------------------------------------- safety checks

def verify_scratch_table(client: Any, settings: Settings) -> dict[str, Any]:
    """Refuse to continue unless the configured table is the expected, tagged scratch table.

    Checks the table's ARN, key schema and state, requires the scratch tag, and refuses a table
    that already holds a surprising number of items.
    """
    try:
        description = client.describe_table(TableName=settings.table_name)["Table"]
        tags = client.list_tags_of_resource(ResourceArn=settings.table_arn).get("Tags", [])
    except (ClientError, BotoCoreError) as exc:
        raise SafetyError(f"cannot verify the scratch table: {exc}") from exc

    if description.get("TableArn") != settings.table_arn:
        raise SafetyError(f"table ARN {description.get('TableArn')} does not match the expected {settings.table_arn}")
    if description.get("TableStatus") != "ACTIVE":
        raise SafetyError(f"table status is {description.get('TableStatus')}, expected ACTIVE")
    schema = [(entry["AttributeName"], entry["KeyType"]) for entry in description.get("KeySchema", [])]
    if schema != [(settings.key_attribute, "HASH")]:
        raise SafetyError(f"unexpected key schema {schema}; expected a single '{settings.key_attribute}' hash key")
    tag_map = {tag["Key"]: tag["Value"] for tag in tags}
    if tag_map.get(SCRATCH_TAG_KEY) != SCRATCH_TAG_VALUE:
        raise SafetyError(f"table is not tagged {SCRATCH_TAG_KEY}={SCRATCH_TAG_VALUE}; refusing to touch it")

    try:
        count = client.scan(TableName=settings.table_name, Select="COUNT", ConsistentRead=True, Limit=settings.max_table_items + 1)
    except (ClientError, BotoCoreError) as exc:
        raise SafetyError(f"cannot count scratch table items: {exc}") from exc
    if count.get("Count", 0) > settings.max_table_items or "LastEvaluatedKey" in count:
        raise SafetyError(f"scratch table holds more than {settings.max_table_items} items; refusing to run")
    return {"name": settings.table_name, "arn": settings.table_arn, "tag_verified": True, "items_at_start": count.get("Count", 0)}


def wipe_scratch_table(client: Any, settings: Settings, now: Optional[float] = None, force_lease: bool = False) -> int:
    """Explicit cleanup: delete every item in the (verified) scratch table. Returns the number deleted.

    Refuses while a live lease is held (a run is using the table) unless ``force_lease`` is set.
    """
    import time as _time

    verify_scratch_table(client, settings)
    holder = client.get_item(TableName=settings.table_name, Key={settings.key_attribute: {"S": LOCK_KEY}}, ConsistentRead=True).get("Item")
    if holder is not None and not force_lease:
        expires = int(holder.get("expires_at", {}).get("N", "0")) + settings.lease_skew_seconds
        if expires >= int(now if now is not None else _time.time()):
            raise SafetyError(f"run {holder.get('owner', {}).get('S', 'unknown')!r} holds the table lease; wait for it or use --force-lease")
    deleted = 0
    paginator = client.get_paginator("scan")
    for page in paginator.paginate(
        TableName=settings.table_name, ProjectionExpression="#k", ExpressionAttributeNames={"#k": settings.key_attribute}, ConsistentRead=True
    ):
        for item in page.get("Items", []):
            client.delete_item(TableName=settings.table_name, Key={settings.key_attribute: item[settings.key_attribute]})
            deleted += 1
    return deleted


def key_map(state: Mapping[str, Optional[Item]]) -> list[str]:
    return list(state.keys())
