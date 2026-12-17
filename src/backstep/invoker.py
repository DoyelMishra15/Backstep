"""Invoke published Lambda versions by explicit numeric qualifier.

Never an alias, never $LATEST, never weighted traffic: the code that ran must be known.
SDK retries are off. A throttle (the function did not run) is retried once; any other
unknown outcome raises InfraError and is never retried.
"""

from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from backstep.errors import InfraError, InvariantError, SafetyError

_VERSION_RE = re.compile(r"^[0-9]+$")
_LOG_TAIL_LIMIT = 2000


@dataclass(frozen=True)
class InvokeResult:
    version: str
    ok: bool
    payload: Any
    function_error: Optional[str]
    error_message: Optional[str]
    executed_version: Optional[str]
    request_id: Optional[str]
    duration_ms: float
    log_tail: Optional[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "ok": self.ok,
            "function_error": self.function_error,
            "error_message": self.error_message,
            "executed_version": self.executed_version,
            "request_id": self.request_id,
            "duration_ms": round(self.duration_ms, 1),
            "log_tail": self.log_tail,
        }


class Invoker(Protocol):
    def invoke(self, version: str, event: dict[str, Any]) -> InvokeResult: ...


def lambda_client_config(timeout_seconds: int) -> Config:
    """Client config for invoking the target: no SDK retries, read timeout above the function timeout."""
    return Config(
        retries={"total_max_attempts": 1, "mode": "standard"},
        read_timeout=timeout_seconds + 10,
        connect_timeout=5,
    )


def require_numeric_version(version: str) -> str:
    if not isinstance(version, str) or not _VERSION_RE.match(version) or int(version) < 1:
        raise SafetyError(f"version {version!r} is not a published version number (aliases and $LATEST are not allowed)")
    return version


class LambdaInvoker:
    def __init__(
        self,
        client: Any,
        function_name: str,
        require_executed_version: bool = True,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._function = function_name
        self._require_executed = require_executed_version
        self._sleep = sleep

    def invoke(self, version: str, event: dict[str, Any]) -> InvokeResult:
        require_numeric_version(version)
        payload = json.dumps(event).encode("utf-8")
        started = time.monotonic()
        response = self._call(version, payload)
        elapsed = (time.monotonic() - started) * 1000.0

        status = response.get("StatusCode")
        executed = response.get("ExecutedVersion")
        if status != 200:
            raise InfraError(f"unexpected invoke status {status}")
        if executed is None and self._require_executed:
            raise InvariantError("the invoke response did not include ExecutedVersion")
        if executed is not None and executed != version:
            raise InvariantError(f"requested version {version} but Lambda executed {executed}")

        raw = response["Payload"].read()
        try:
            body = json.loads(raw) if raw else None
        except json.JSONDecodeError as exc:
            raise InfraError(f"function returned a non-JSON payload: {raw[:200]!r}") from exc

        log_tail: Optional[str] = None
        encoded = response.get("LogResult")
        if encoded:
            log_tail = base64.b64decode(encoded).decode("utf-8", errors="replace")[-_LOG_TAIL_LIMIT:]

        function_error = response.get("FunctionError")
        message = None
        if function_error:
            if isinstance(body, dict):
                message = f"{body.get('errorType', 'Error')}: {body.get('errorMessage', '')}".strip()
            else:
                message = str(body)[:200]
        return InvokeResult(
            version=version,
            ok=function_error is None,
            payload=body,
            function_error=function_error,
            error_message=message,
            executed_version=executed,
            request_id=response.get("ResponseMetadata", {}).get("RequestId"),
            duration_ms=elapsed,
            log_tail=log_tail,
        )

    def _call(self, version: str, payload: bytes) -> dict[str, Any]:
        attempts = 0
        while True:
            attempts += 1
            try:
                return dict(self._client.invoke(
                    FunctionName=self._function,
                    Qualifier=version,
                    InvocationType="RequestResponse",
                    LogType="Tail",
                    Payload=payload,
                ))
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code == "TooManyRequestsException" and attempts == 1:
                    self._sleep(1.0)  # throttled before running: safe to try once more
                    continue
                raise InfraError(f"invoke failed ({code}): {exc}") from exc
            except BotoCoreError as exc:
                raise InfraError(f"invoke outcome unknown: {exc}") from exc
