"""Preflight checks: the versions being tested are the versions that will be reported."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Optional

from botocore.exceptions import BotoCoreError, ClientError

from backstep.config import Settings
from backstep.errors import SafetyError
from backstep.invoker import require_numeric_version


@dataclass(frozen=True)
class VersionInfo:
    number: str
    code_sha256: str
    config_fingerprint: str
    runtime: str
    handler: str
    memory_mb: int
    timeout_s: int
    role: str
    table_name: str
    last_modified: str
    description: str
    app_label: Optional[str]
    function_arn: str = ""
    revision_id: str = ""
    package_type: str = ""
    architectures: tuple[str, ...] = ()
    layers: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = dict(self.__dict__)
        data["architectures"] = list(self.architectures)
        data["layers"] = list(self.layers)
        return data


def config_fingerprint(config: dict[str, Any]) -> str:
    """Hash of the configuration that, with the code, defines what a version does."""
    relevant = {
        "Runtime": config.get("Runtime"),
        "Handler": config.get("Handler"),
        "MemorySize": config.get("MemorySize"),
        "Timeout": config.get("Timeout"),
        "Role": config.get("Role"),
        "Layers": sorted(layer.get("Arn", "") for layer in config.get("Layers", [])),
        "Architectures": sorted(config.get("Architectures", [])),
        "PackageType": config.get("PackageType"),
        "EphemeralStorage": config.get("EphemeralStorage", {}).get("Size"),
        "KMSKeyArn": config.get("KMSKeyArn"),
        "DeadLetterConfig": config.get("DeadLetterConfig", {}).get("TargetArn"),
        "VpcConfig": sorted(config.get("VpcConfig", {}).get("SubnetIds", [])),
        "TracingConfig": config.get("TracingConfig", {}).get("Mode"),
        "Environment": dict(sorted(config.get("Environment", {}).get("Variables", {}).items())),
    }
    return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode("utf-8")).hexdigest()


def describe_version(client: Any, settings: Settings, version: str) -> VersionInfo:
    """Read one published version and verify it is safe to invoke."""
    require_numeric_version(version)
    try:
        config = client.get_function_configuration(FunctionName=settings.target_function, Qualifier=version)
    except (ClientError, BotoCoreError) as exc:
        raise SafetyError(f"cannot read version {version} of {settings.target_function}: {exc}") from exc

    if config.get("Version") != version:
        raise SafetyError(f"asked for version {version} but Lambda describes {config.get('Version')}")
    if config.get("State", "Active") != "Active":
        raise SafetyError(f"version {version} is in state {config.get('State')}, expected Active")
    if config.get("LastUpdateStatus", "Successful") != "Successful":
        raise SafetyError(f"version {version} last update status is {config.get('LastUpdateStatus')}")
    variables = config.get("Environment", {}).get("Variables", {})
    if variables.get("TABLE_NAME") != settings.table_name:
        raise SafetyError(
            f"version {version} is configured with TABLE_NAME={variables.get('TABLE_NAME')!r}, "
            f"not the scratch table {settings.table_name!r}; refusing to invoke it"
        )
    timeout = int(config.get("Timeout", 0))
    if timeout < 1 or timeout > settings.invoke_timeout_seconds:
        raise SafetyError(
            f"version {version} has a {timeout}s timeout but Backstep is configured for at most {settings.invoke_timeout_seconds}s "
            "(lease, quarantine and read timeouts are derived from it); set TARGET_TIMEOUT_SECONDS to the function's timeout"
        )
    return VersionInfo(
        number=version,
        code_sha256=config["CodeSha256"],
        config_fingerprint=config_fingerprint(config),
        runtime=config.get("Runtime", ""),
        handler=config.get("Handler", ""),
        memory_mb=int(config.get("MemorySize", 0)),
        timeout_s=timeout,
        role=config.get("Role", ""),
        table_name=variables["TABLE_NAME"],
        last_modified=config.get("LastModified", ""),
        description=config.get("Description", ""),
        app_label=variables.get("APP_LABEL"),
        function_arn=str(config.get("FunctionArn", "")),
        revision_id=str(config.get("RevisionId", "")),
        package_type=str(config.get("PackageType", "")),
        architectures=tuple(sorted(config.get("Architectures", []))),
        layers=tuple(sorted(layer.get("Arn", "") for layer in config.get("Layers", []))),
    )


def preflight(client: Any, settings: Settings, old_version: str, new_version: str) -> tuple[VersionInfo, VersionInfo, list[str]]:
    """Verify the target function and both versions. Returns (old, new, warnings)."""
    old_version = require_numeric_version(old_version)
    new_version = require_numeric_version(new_version)
    if old_version == new_version:
        raise SafetyError("the old and new versions are the same")
    warnings: list[str] = []
    try:
        latest = client.get_function_configuration(FunctionName=settings.target_function)
    except (ClientError, BotoCoreError) as exc:
        raise SafetyError(f"cannot read target function {settings.target_function}: {exc}") from exc
    if latest.get("State", "Active") != "Active" or latest.get("LastUpdateStatus", "Successful") != "Successful":
        raise SafetyError("the target function is not in a stable, active state")
    if int(latest.get("Timeout", 0)) > settings.invoke_timeout_seconds:
        raise SafetyError(
            f"the target function's timeout is {latest.get('Timeout')}s, above the {settings.invoke_timeout_seconds}s Backstep is configured for; "
            "a timed-out invocation could outlive the lease and quarantine. Set TARGET_TIMEOUT_SECONDS accordingly"
        )
    old = describe_version(client, settings, old_version)
    new = describe_version(client, settings, new_version)
    if old.code_sha256 == new.code_sha256 and old.config_fingerprint == new.config_fingerprint:
        raise SafetyError("both versions have identical code and configuration; there is nothing to compare")
    if int(old_version) > int(new_version):
        warnings.append("the old version number is higher than the new one; check the direction of the rollback")
    return old, new, warnings
