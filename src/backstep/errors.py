"""Structured errors raised by Backstep."""

from __future__ import annotations


class BackstepError(Exception):
    """Base class for every error Backstep raises on purpose."""


class InvalidValueError(BackstepError):
    """A value or case file is malformed."""


class UnsupportedValueError(BackstepError):
    """A DynamoDB type or operation is outside what Backstep supports."""


class SafetyError(BackstepError):
    """A safety check failed. Backstep refuses to run (fail closed)."""


class ResetError(BackstepError):
    """The scratch table could not be brought to (or verified at) a target state."""


class InfraError(BackstepError):
    """An invocation outcome is unknown (timeout, connection loss, service error).

    The function may or may not have run, so callers must never retry the call blindly.
    """


class InvariantError(BackstepError):
    """An internal invariant was violated, for example ExecutedVersion did not match."""


class LockHeldError(SafetyError):
    """Another run holds the scratch-table lease."""

    def __init__(self, message: str, owner: str | None = None) -> None:
        super().__init__(message)
        self.owner = owner


class LockLostError(SafetyError):
    """This run no longer owns the scratch-table lease. It must stop and must not touch the table."""


class StaleRunError(SafetyError):
    """Existing results for this run id were produced with different versions, inputs or engine."""


class CleanupError(BackstepError):
    """The scratch table could not be verified empty after a case. The run stops."""


class DuplicateEventError(LockHeldError):
    """The same run id is already executing (an at-least-once duplicate delivery). Not an error for the run itself."""
