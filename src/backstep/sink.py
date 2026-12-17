"""Where run results are written: S3 in AWS, a local folder for tests and local runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional, Protocol

from botocore.exceptions import ClientError


class ResultSink(Protocol):
    def put_json(self, key: str, obj: Any) -> None: ...
    def put_text(self, key: str, text: str, content_type: str) -> None: ...
    def get_json(self, key: str) -> Optional[Any]: ...
    def get_text(self, key: str) -> Optional[str]: ...
    def exists(self, key: str) -> bool: ...


class LocalSink:
    def __init__(self, root: Path) -> None:
        self._root = root

    def _path(self, key: str) -> Path:
        path = (self._root / key).resolve()
        if self._root.resolve() not in path.parents and path != self._root.resolve():
            raise ValueError(f"key escapes the output folder: {key}")
        return path

    def put_json(self, key: str, obj: Any) -> None:
        self.put_text(key, json.dumps(obj, indent=2, sort_keys=True), "application/json")

    def put_text(self, key: str, text: str, content_type: str) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def get_text(self, key: str) -> Optional[str]:
        path = self._path(key)
        return path.read_text(encoding="utf-8") if path.exists() else None

    def get_json(self, key: str) -> Optional[Any]:
        text = self.get_text(key)
        return None if text is None else json.loads(text)

    def exists(self, key: str) -> bool:
        return self._path(key).exists()


class S3Sink:
    def __init__(self, client: Any, bucket: str, expected_owner: Optional[str] = None) -> None:
        self._client = client
        self._bucket = bucket
        self._extra: dict[str, Any] = {"ExpectedBucketOwner": expected_owner} if expected_owner else {}

    def put_json(self, key: str, obj: Any) -> None:
        self.put_text(key, json.dumps(obj, indent=2, sort_keys=True), "application/json")

    def put_text(self, key: str, text: str, content_type: str) -> None:
        self._client.put_object(Bucket=self._bucket, Key=key, Body=text.encode("utf-8"), ContentType=content_type, ServerSideEncryption="AES256", **self._extra)

    def get_text(self, key: str) -> Optional[str]:
        try:
            return str(self._client.get_object(Bucket=self._bucket, Key=key, **self._extra)["Body"].read().decode("utf-8"))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise  # AccessDenied and everything else is an error, never "not found"

    def get_json(self, key: str) -> Optional[Any]:
        text = self.get_text(key)
        return None if text is None else json.loads(text)

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self._bucket, Key=key, **self._extra)
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise
