"""Run isolation: one run at a time may use the scratch table.

The lease is an item in the scratch table itself, taken with a conditional PutItem, so no extra AWS
service is needed. The owner renews it before every step (conditional on its own token). A run
that cannot renew has lost the lease and must stop without touching the table. A lease can only be
taken over after it has expired plus a clock-skew margin; the lease must outlive the target
function's timeout so a crashed run's last invocation has finished before anyone takes over.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable, Optional, Protocol

from botocore.exceptions import BotoCoreError, ClientError

from backstep.config import Settings
from backstep.errors import LockHeldError, LockLostError

LOCK_KEY = "__backstep_lock__"
RESERVED_KEY_PREFIX = "__backstep"


def is_reserved(value: str) -> bool:
    """Keys (and any string a case may carry) starting with this prefix belong to Backstep."""
    return isinstance(value, str) and value.startswith(RESERVED_KEY_PREFIX)


class Lease(Protocol):
    def acquire(self) -> None: ...
    def renew(self) -> None: ...
    def release(self) -> bool: ...
    def describe(self) -> dict[str, Any]: ...


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


class DynamoLease:
    def __init__(self, client: Any, settings: Settings, run_id: str, clock: Callable[[], float] = time.time) -> None:
        self._client = client
        self._table = settings.table_name
        self._key = settings.key_attribute
        self._lease = settings.lease_seconds
        self._skew = settings.lease_skew_seconds
        self._run_id = run_id
        self._clock = clock
        self._token: Optional[str] = None
        self.acquired_at: Optional[int] = None

    def _lock_key(self) -> dict[str, Any]:
        return {self._key: {"S": LOCK_KEY}}

    def acquire(self) -> None:
        now = int(self._clock())
        token = uuid.uuid4().hex
        item = {
            self._key: {"S": LOCK_KEY}, "owner": {"S": self._run_id}, "token": {"S": token},
            "expires_at": {"N": str(now + self._lease)}, "acquired_at": {"N": str(now)},
        }
        try:
            self._client.put_item(
                TableName=self._table, Item=item,
                ConditionExpression="attribute_not_exists(#k) OR #exp < :stale",
                ExpressionAttributeNames={"#k": self._key, "#exp": "expires_at"},
                ExpressionAttributeValues={":stale": {"N": str(now - self._skew)}},
            )
        except ClientError as exc:
            if _code(exc) == "ConditionalCheckFailedException":
                owner = self._holder_owner()
                raise LockHeldError(self._holder_text(now), owner=owner) from exc
            raise LockHeldError(f"cannot take the scratch-table lease: {exc}") from exc
        except BotoCoreError as exc:
            raise LockHeldError(f"cannot take the scratch-table lease: {exc}") from exc
        self._token = token
        self.acquired_at = now

    def _holder_owner(self) -> Optional[str]:
        try:
            holder = self._client.get_item(TableName=self._table, Key=self._lock_key(), ConsistentRead=True).get("Item") or {}
        except (ClientError, BotoCoreError):
            return None
        owner = holder.get("owner", {}).get("S")
        return str(owner) if owner else None

    def _holder_text(self, now: int) -> str:
        try:
            holder = self._client.get_item(TableName=self._table, Key=self._lock_key(), ConsistentRead=True).get("Item") or {}
        except (ClientError, BotoCoreError):
            holder = {}
        owner = holder.get("owner", {}).get("S", "unknown")
        expires = int(holder.get("expires_at", {}).get("N", "0"))
        remaining = expires + self._skew - now
        return f"scratch table is in use by run {owner!r}; its lease can be taken over in about {max(remaining, 0)} s"

    def renew(self) -> None:
        if self._token is None:
            raise LockLostError("this run does not hold the scratch-table lease")
        now = int(self._clock())
        try:
            self._client.update_item(
                TableName=self._table, Key=self._lock_key(),
                UpdateExpression="SET #exp = :new",
                ConditionExpression="#tok = :tok",
                ExpressionAttributeNames={"#exp": "expires_at", "#tok": "token"},
                ExpressionAttributeValues={":new": {"N": str(now + self._lease)}, ":tok": {"S": self._token}},
            )
        except ClientError as exc:
            if _code(exc) == "ConditionalCheckFailedException":
                self._token = None
                raise LockLostError("the scratch-table lease was lost (taken over or removed); stopping without touching the table") from exc
            raise LockLostError(f"cannot renew the scratch-table lease: {exc}") from exc
        except BotoCoreError as exc:
            raise LockLostError(f"cannot renew the scratch-table lease: {exc}") from exc

    def release(self) -> bool:
        """Delete the lease if we still own it. Returns whether we did."""
        if self._token is None:
            return False
        token, self._token = self._token, None
        try:
            self._client.delete_item(
                TableName=self._table, Key=self._lock_key(),
                ConditionExpression="#tok = :tok",
                ExpressionAttributeNames={"#tok": "token"}, ExpressionAttributeValues={":tok": {"S": token}},
            )
            return True
        except ClientError as exc:
            if _code(exc) == "ConditionalCheckFailedException":
                return False
            raise
        except BotoCoreError:
            return False

    def describe(self) -> dict[str, Any]:
        return {"kind": "dynamodb-item", "key": LOCK_KEY, "owner": self._run_id, "lease_seconds": self._lease,
                "skew_seconds": self._skew, "acquired_at": self.acquired_at}


class LockTable:
    """Shared in-memory lock state for InMemoryLease (tests and the offline demo)."""

    def __init__(self) -> None:
        self.mutex = threading.Lock()
        self.holder: Optional[dict[str, Any]] = None


class InMemoryLease:
    def __init__(self, table: LockTable, run_id: str, lease_seconds: int = 120, skew_seconds: int = 30,
                 clock: Callable[[], float] = time.time) -> None:
        self._t, self._run_id, self._lease, self._skew, self._clock = table, run_id, lease_seconds, skew_seconds, clock
        self._token: Optional[str] = None

    def acquire(self) -> None:
        now = int(self._clock())
        with self._t.mutex:
            holder = self._t.holder
            if holder is not None and holder["expires_at"] >= now - self._skew:
                raise LockHeldError(f"scratch table is in use by run {holder['owner']!r}", owner=str(holder["owner"]))
            self._token = uuid.uuid4().hex
            self._t.holder = {"owner": self._run_id, "token": self._token, "expires_at": now + self._lease}

    def renew(self) -> None:
        with self._t.mutex:
            if self._token is None or self._t.holder is None or self._t.holder["token"] != self._token:
                self._token = None
                raise LockLostError("the scratch-table lease was lost; stopping without touching the table")
            self._t.holder["expires_at"] = int(self._clock()) + self._lease

    def release(self) -> bool:
        with self._t.mutex:
            if self._token is not None and self._t.holder is not None and self._t.holder["token"] == self._token:
                self._t.holder = None
                self._token = None
                return True
            self._token = None
            return False

    def describe(self) -> dict[str, Any]:
        return {"kind": "in-memory", "owner": self._run_id, "lease_seconds": self._lease}
