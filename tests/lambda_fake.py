"""A fake Lambda service: get_function_configuration and invoke over the real sample handlers.

It reproduces the response shapes the invoker and preflight rely on (ExecutedVersion, FunctionError,
Payload stream, request id). It cannot reproduce throttling, latency or real version retention.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from backstep.fakes import FakeInvoker


class _Body:
    def __init__(self, data: bytes) -> None:
        self._d = data

    def read(self) -> bytes:
        return self._d


class FakeLambdaService:
    def __init__(self, backend: Any, table: Any, apps: dict[str, Path], table_name: str = "scratch") -> None:
        self._inner = FakeInvoker(backend, apps, table=table)
        self._apps = apps
        self._table_name = table_name
        self.invocations: list[tuple[str, str]] = []

    def get_function_configuration(self, FunctionName: str, Qualifier: str | None = None) -> dict[str, Any]:
        number = Qualifier or "$LATEST"
        source = self._apps.get(number) or next(iter(self._apps.values()))
        return {
            "Version": number, "CodeSha256": hashlib.sha256(Path(source).read_bytes()).hexdigest(), "Runtime": "python3.12",
            "Handler": "app.handler", "MemorySize": 128, "Timeout": 10, "Role": "arn:aws:iam::1:role/r", "State": "Active",
            "LastUpdateStatus": "Successful", "LastModified": "2026-01-01T00:00:00.000+0000",
            "Environment": {"Variables": {"TABLE_NAME": self._table_name, "APP_LABEL": f"v{number}"}},
        }

    def invoke(self, FunctionName: str, Qualifier: str, Payload: bytes, **_: Any) -> dict[str, Any]:
        self.invocations.append((FunctionName, Qualifier))
        result = self._inner.invoke(Qualifier, json.loads(Payload))
        etype, _, emsg = (result.error_message or "Error: ").partition(": ")
        body = result.payload if result.ok else {"errorType": etype, "errorMessage": emsg}
        response: dict[str, Any] = {
            "StatusCode": 200, "ExecutedVersion": Qualifier, "Payload": _Body(json.dumps(body).encode()),
            "ResponseMetadata": {"RequestId": result.request_id},
        }
        if not result.ok:
            response["FunctionError"] = "Unhandled"
        return response
