"""Run configuration. Names come from the deployed stack, never from a request."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping, Optional

from backstep.errors import SafetyError

SCRATCH_TAG_KEY = "backstep-scratch"
SCRATCH_TAG_VALUE = "true"
ENGINE_VERSION = "0.5.0"
SCHEMA_VERSION = 4


@dataclass(frozen=True)
class Settings:
    target_function: str
    table_name: str
    table_arn: str
    bucket: str
    key_attribute: str = "pk"
    baseline_runs: int = 2
    max_stray_items: int = 50
    max_table_items: int = 200
    invoke_timeout_seconds: int = 10  # must match the target function's configured timeout
    quarantine_margin_seconds: int = 5
    time_reserve_seconds: int = 60
    max_cases: int = 60
    require_executed_version: bool = True
    lease_seconds: int = 120  # table lease; renewed before every step
    lease_skew_seconds: int = 30  # tolerance for clock differences between the CLI and the runner
    max_event_bytes: int = 16_384
    max_seed_bytes: int = 65_536

    def __post_init__(self) -> None:
        if self.baseline_runs < 2:
            raise SafetyError("baseline_runs must be at least 2 so unstable behaviour can be detected")
        if self.baseline_runs > 5:
            raise SafetyError("baseline_runs above 5 is not supported")
        if self.lease_seconds < 2 * (self.invoke_timeout_seconds + self.quarantine_margin_seconds):
            raise SafetyError("lease_seconds must be at least twice the invoke timeout plus quarantine margin")
        if not self.table_arn.endswith(f":table/{self.table_name}"):
            raise SafetyError("table ARN does not match the configured table name")

    @property
    def case_budget_seconds(self) -> int:
        """Worst-case time one case can take: every invocation at its timeout, plus one quarantine and slack.

        invocations = baselines + new write + rollback + rollback repeat + confirmation repeat.
        A case is never started with less time than this left, so the runner cannot be killed mid-case.
        """
        invocations = self.baseline_runs + 4
        return invocations * (self.invoke_timeout_seconds + 2) + self.quarantine_margin_seconds + self.invoke_timeout_seconds + 10

    @property
    def start_reserve_seconds(self) -> int:
        return max(self.time_reserve_seconds, self.case_budget_seconds)

    @staticmethod
    def from_env(env: Optional[Mapping[str, str]] = None) -> Settings:
        source = env if env is not None else os.environ
        missing = [name for name in ("TARGET_FUNCTION_NAME", "SCRATCH_TABLE_NAME", "SCRATCH_TABLE_ARN", "RESULTS_BUCKET") if not source.get(name)]
        if missing:
            raise SafetyError(f"missing required environment variables: {', '.join(missing)}")
        return Settings(
            target_function=source["TARGET_FUNCTION_NAME"],
            table_name=source["SCRATCH_TABLE_NAME"],
            table_arn=source["SCRATCH_TABLE_ARN"],
            bucket=source["RESULTS_BUCKET"],
            invoke_timeout_seconds=int(source.get("TARGET_TIMEOUT_SECONDS", "10")),
        )
