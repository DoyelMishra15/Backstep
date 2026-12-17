"""Invoker, preflight, state store and experiment behaviour under injected faults."""

from typing import Any

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from backstep.cases import parse_case
from backstep.compare import Verdict
from backstep.config import Settings
from backstep.errors import InfraError, InvariantError, ResetError, SafetyError
from backstep.experiment import Experiment
from backstep.fakes import FakeDynamo
from backstep.invoker import InvokeResult, LambdaInvoker, require_numeric_version
from backstep.preflight import preflight
from backstep.state import DynamoStateStore, verify_scratch_table, wipe_scratch_table
from backstep.typed import item_from_plain

ARN = "arn:aws:dynamodb:us-east-1:111111111111:table/scratch"
SETTINGS = Settings(target_function="target", table_name="scratch", table_arn=ARN, bucket="b")


class Body:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data


class FakeLambda:
    def __init__(self, executed: str = "1", status: int = 200, errors: list[Exception] | None = None, config: dict | None = None) -> None:
        self.executed, self.status, self.errors, self.config, self.calls = executed, status, list(errors or []), config or {}, []

    def invoke(self, **kw: Any) -> dict:
        self.calls.append(kw)
        if self.errors:
            raise self.errors.pop(0)
        return {"StatusCode": self.status, "ExecutedVersion": self.executed, "Payload": Body(b'{"ok": true}'), "ResponseMetadata": {"RequestId": "r1"}}

    def get_function_configuration(self, FunctionName: str, Qualifier: str | None = None) -> dict:
        return self.config[Qualifier or "$LATEST"]


def client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "Invoke")


# ---- invoker
def test_aliases_and_latest_are_refused() -> None:
    for bad in ("$LATEST", "live", "", "1.5", "0", "-1"):
        with pytest.raises(SafetyError):
            require_numeric_version(bad)


def test_executed_version_must_match_the_qualifier() -> None:
    with pytest.raises(InvariantError):
        LambdaInvoker(FakeLambda(executed="2"), "target").invoke("1", {"op": "x"})


def test_missing_executed_version_is_an_error_when_required() -> None:
    client = FakeLambda()
    client.invoke = lambda **kw: {"StatusCode": 200, "Payload": Body(b"{}")}  # type: ignore[method-assign]
    with pytest.raises(InvariantError):
        LambdaInvoker(client, "target").invoke("1", {"op": "x"})


def test_invoke_uses_numeric_qualifier_and_succeeds() -> None:
    client = FakeLambda()
    result = LambdaInvoker(client, "target").invoke("1", {"op": "x"})
    assert result.ok and client.calls[0]["Qualifier"] == "1" and client.calls[0]["FunctionName"] == "target"


def test_throttle_is_retried_once_other_errors_never() -> None:
    sleeps: list[float] = []
    ok = FakeLambda(errors=[client_error("TooManyRequestsException")])
    assert LambdaInvoker(ok, "t", sleep=sleeps.append).invoke("1", {"a": 1}).ok and len(ok.calls) == 2
    twice = FakeLambda(errors=[client_error("TooManyRequestsException")] * 2)
    with pytest.raises(InfraError):
        LambdaInvoker(twice, "t", sleep=sleeps.append).invoke("1", {"a": 1})
    assert len(twice.calls) == 2
    other = FakeLambda(errors=[client_error("ServiceException")])
    with pytest.raises(InfraError):
        LambdaInvoker(other, "t", sleep=sleeps.append).invoke("1", {"a": 1})
    assert len(other.calls) == 1


def test_read_timeout_is_unknown_outcome_and_not_retried() -> None:
    client = FakeLambda(errors=[ReadTimeoutError(endpoint_url="x")])
    with pytest.raises(InfraError):
        LambdaInvoker(client, "t").invoke("1", {"a": 1})
    assert len(client.calls) == 1


# ---- preflight
def cfg(version: str, sha: str, table: str = "scratch", **extra: Any) -> dict:
    return {"Version": version, "CodeSha256": sha, "Runtime": "python3.12", "Handler": "app.handler", "MemorySize": 128, "Timeout": 10,
            "Role": "r", "State": "Active", "LastUpdateStatus": "Successful", "Environment": {"Variables": {"TABLE_NAME": table}}, **extra}


def test_preflight_accepts_two_different_versions() -> None:
    client = FakeLambda(config={"$LATEST": cfg("$LATEST", "c"), "1": cfg("1", "a"), "2": cfg("2", "b")})
    old, new, _ = preflight(client, SETTINGS, "1", "2")
    assert (old.number, new.number) == ("1", "2")


def test_preflight_refuses_wrong_table_identical_and_same_versions() -> None:
    wrong = FakeLambda(config={"$LATEST": cfg("$LATEST", "c"), "1": cfg("1", "a", table="prod-orders"), "2": cfg("2", "b")})
    with pytest.raises(SafetyError, match="scratch table"):
        preflight(wrong, SETTINGS, "1", "2")
    same = FakeLambda(config={"$LATEST": cfg("$LATEST", "c"), "1": cfg("1", "a"), "2": cfg("2", "a")})
    with pytest.raises(SafetyError, match="identical"):
        preflight(same, SETTINGS, "1", "2")
    with pytest.raises(SafetyError):
        preflight(same, SETTINGS, "1", "1")
    with pytest.raises(SafetyError):
        preflight(same, SETTINGS, "live", "2")


# ---- state store and table checks
def test_reset_verifies_and_removes_strays() -> None:
    backend = FakeDynamo()
    store = DynamoStateStore(backend, SETTINGS)
    backend.items["stray"] = item_from_plain({"pk": "stray"})
    item = item_from_plain({"pk": "a", "n": 1})
    store.reset({"a": item})
    assert set(backend.items) == {"a"}
    store.reset({"a": None})
    assert backend.items == {}


def test_reset_refuses_too_many_strays_and_wrong_key() -> None:
    backend = FakeDynamo()
    store = DynamoStateStore(backend, SETTINGS)
    for index in range(SETTINGS.max_stray_items + 1):
        backend.items[f"s{index}"] = item_from_plain({"pk": f"s{index}"})
    with pytest.raises(ResetError):
        store.reset({"a": item_from_plain({"pk": "a"})})
    with pytest.raises(ResetError):
        DynamoStateStore(FakeDynamo(), SETTINGS).reset({"a": item_from_plain({"pk": "b"})})


def test_reset_detects_a_write_that_did_not_stick() -> None:
    backend = FakeDynamo()
    backend.put_item = lambda **kw: {}  # type: ignore[method-assign]
    with pytest.raises(ResetError, match="verification"):
        DynamoStateStore(backend, SETTINGS).reset({"a": item_from_plain({"pk": "a"})})


def test_verify_scratch_table_requires_tag_arn_and_few_items() -> None:
    backend = FakeDynamo()
    assert verify_scratch_table(backend, SETTINGS)["tag_verified"]
    backend.tags = {}
    with pytest.raises(SafetyError, match="not tagged"):
        verify_scratch_table(backend, SETTINGS)
    backend.tags = {"backstep-scratch": "true"}
    other = Settings(target_function="t", table_name="scratch", table_arn="arn:aws:dynamodb:us-east-1:222222222222:table/scratch", bucket="b")
    with pytest.raises(SafetyError, match="does not match"):
        verify_scratch_table(backend, other)
    for index in range(SETTINGS.max_table_items + 1):
        backend.items[f"k{index}"] = {"pk": {"S": f"k{index}"}}
    with pytest.raises(SafetyError, match="more than"):
        verify_scratch_table(backend, SETTINGS)


def test_wipe_requires_the_tag() -> None:
    backend = FakeDynamo()
    backend.items["a"] = {"pk": {"S": "a"}}
    backend.tags = {}
    with pytest.raises(SafetyError):
        wipe_scratch_table(backend, SETTINGS)
    assert "a" in backend.items
    backend.tags = {"backstep-scratch": "true"}
    assert wipe_scratch_table(backend, SETTINGS) == 1


def test_settings_validate() -> None:
    with pytest.raises(SafetyError):
        Settings("t", "scratch", ARN, "b", baseline_runs=1)
    with pytest.raises(SafetyError):
        Settings("t", "other", ARN, "b")


# ---- experiment under faults
class Scripted:
    """Invoker that plays back results; each entry is an InvokeResult-ish dict or an exception."""

    def __init__(self, script: list[Any]) -> None:
        self.script, self.calls = list(script), []

    def invoke(self, version: str, event: dict[str, Any]) -> InvokeResult:
        self.calls.append(version)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return InvokeResult(version, step, None, None if step else "Unhandled", None if step else "Boom: x", version, "rid", 1.0, None)


CASE = parse_case({"id": "c1", "seeds": [{"pk": "a", "n": 1}], "new_event": {"op": "n"}, "old_event": {"op": "o"}})


def experiment(script: list[Any], backend: FakeDynamo | None = None) -> tuple[Experiment, list[float]]:
    sleeps: list[float] = []
    backend = backend or FakeDynamo()
    return Experiment(SETTINGS, DynamoStateStore(backend, SETTINGS), Scripted(script), "1", "2", sleep=sleeps.append), sleeps


def test_unknown_outcome_quarantines_then_cleans_and_is_inconclusive() -> None:
    backend = FakeDynamo()
    exp, sleeps = experiment([InfraError("timeout")], backend)
    run = exp.run(CASE)
    assert run.result.verdict is Verdict.INCONCLUSIVE and run.result.cause == "INFRA"
    assert sleeps == [SETTINGS.invoke_timeout_seconds + SETTINGS.quarantine_margin_seconds]
    assert backend.items == {}


def test_old_version_failing_on_seed_is_baseline_invalid_not_a_crash() -> None:
    exp, _ = experiment([False])
    assert exp.run(CASE).result.cause == "BASELINE_INVALID"


def test_new_version_failing_is_inconclusive() -> None:
    exp, _ = experiment([True, True, False])
    run = exp.run(CASE)
    assert run.result.verdict is Verdict.INCONCLUSIVE and run.result.cause == "NEW_EVENT_FAILED"


def test_reset_failure_is_inconclusive() -> None:
    backend = FakeDynamo()
    backend.put_item = lambda **kw: {}  # type: ignore[method-assign]
    exp, _ = experiment([True], backend)
    assert exp.run(CASE).result.cause == "RESET_FAILED"


def test_invariant_violation_is_not_swallowed() -> None:
    exp, _ = experiment([InvariantError("wrong version")])
    with pytest.raises(InvariantError):
        exp.run(CASE)
