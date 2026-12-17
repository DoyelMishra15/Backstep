"""v0.3 regression tests: one group per critical defect found in the v0.2 audit.

1. whole-item findings must be confirmed by the repeat run
2. the reserved lease key cannot be named, read, written or deleted through a case
3. the target function's timeout is enforced, not just warned about
4. stored results are only reused when bound, intact and proven clean
5. duplicate (at-least-once) deliveries are idempotent and never disturb a running or finished run
"""

from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from backstep.cases import load_cases, parse_case
from backstep.compare import Observation, Verdict, evaluate_case
from backstep.config import Settings
from backstep.errors import DuplicateEventError, InvalidValueError, LockHeldError, LockLostError, ResetError, SafetyError, StaleRunError
from backstep.lock import LOCK_KEY
from backstep.manifest import build_manifest
from backstep.preflight import config_fingerprint, describe_version, preflight
from backstep.runner import _case_doc, doc_digest, run_check  # noqa: PLC2701 - the digest helper is part of what is under test
from backstep.sink import LocalSink
from backstep.typed import item_from_plain
from tests.conftest import APPS, ROOT, Env, version
from tests.lambda_fake import FakeLambdaService

IDS = {"c01_attribute_dropped", "c02_unknown_enum_overwritten", "c10_no_effect"}


def go(env: Env, sink: Any, run_id: str = "harden-run-01", invoker: Any = None, cases: Any = None, **kw: Any) -> dict[str, Any]:
    return run_check(
        settings=kw.pop("settings", env.settings), store=env.store, invoker=invoker or env.invoker(), lease=env.lease(run_id),
        cases=cases or load_cases(ROOT / "cases/orders", IDS), old=kw.pop("old", version("1")), new=kw.pop("new", version("3")),
        run_id=run_id, sink=sink, environment=env.environment, sleep=lambda _s: None, **kw,
    )


@pytest.fixture
def moto_env(env: Env) -> Env:
    if env.kind != "moto":
        pytest.skip("needs real conditional-write semantics")
    return env


# ======================================================================== 1. whole-item confirmation
ITEM = item_from_plain({"pk": "A", "x": 1})
ITEM_W = item_from_plain({"pk": "A", "x": 2})


def observation(**over: Any) -> Observation:
    base: dict[str, Any] = {
        "case_id": "c", "footprint": ("A",), "initial": {"A": ITEM}, "baselines": [{"A": ITEM}, {"A": ITEM}],
        "new_state": {"A": ITEM_W}, "rollback": {"A": None}, "rollback_confirm": {"A": None},
    }
    base.update(over)
    return Observation(**base)


def whole_item(result: Any) -> Any:
    findings = [f for f in result.findings if f.path == ""]
    assert len(findings) == 1
    return findings[0]


def test_whole_item_drop_confirmed_by_the_repeat_stays_a_drop() -> None:
    finding = whole_item(evaluate_case(observation()))
    assert (finding.verdict, finding.rule) == (Verdict.POTENTIAL_DROP, "I5")


def test_whole_item_drop_not_reproduced_by_the_repeat_is_inconclusive() -> None:
    result = evaluate_case(observation(rollback_confirm={"A": ITEM_W}))
    finding = whole_item(result)
    assert (finding.verdict, finding.rule, finding.cause, finding.would_be) == (Verdict.INCONCLUSIVE, "CONFIRM", "UNSTABLE_ROLLBACK_RESULT", Verdict.POTENTIAL_DROP)
    assert result.verdict is Verdict.INCONCLUSIVE


def test_item_resurrected_by_old_version_needs_the_repeat_to_agree_too() -> None:
    # I4: the new version removed the item, the old version brought it back
    kw = {"new_state": {"A": None}, "rollback": {"A": ITEM}}
    assert whole_item(evaluate_case(observation(**kw, rollback_confirm={"A": ITEM}))).rule == "I4"
    flaky = whole_item(evaluate_case(observation(**kw, rollback_confirm={"A": None})))
    assert (flaky.verdict, flaky.rule) == (Verdict.INCONCLUSIVE, "CONFIRM")


def test_intentional_delete_difference_needs_the_repeat_to_agree_too() -> None:
    # I2: the old version deletes the item on the seed (baselines) but not on the new data
    kw = {"baselines": [{"A": None}, {"A": None}], "rollback": {"A": ITEM_W}}
    assert whole_item(evaluate_case(observation(**kw, rollback_confirm={"A": ITEM_W}))).rule == "I2"
    flaky = whole_item(evaluate_case(observation(**kw, rollback_confirm={"A": None})))
    assert (flaky.verdict, flaky.rule) == (Verdict.INCONCLUSIVE, "CONFIRM")


def flaky_case() -> Any:
    return parse_case({"id": "flaky-delete", "seeds": [{"pk": "ORDER#1001", "x": 1}], "new_event": {"op": "write"}, "old_event": {"op": "read"}})


def new_writer(event: dict, table: Any) -> dict:
    table.put_item(Item={"pk": "ORDER#1001", "x": 2})
    return {"ok": True}


def test_a_one_off_whole_item_deletion_is_not_reported_as_a_loss(env: Env, tmp_path: Path) -> None:
    calls = {"old": 0}

    def old_flaky(event: dict, table: Any) -> dict:
        calls["old"] += 1
        if calls["old"] == 3:  # baseline 1, baseline 2, then the rollback run: deleted once, never again
            table.delete_item(Key={"pk": "ORDER#1001"})
        return {"ok": True}

    report = go(env, LocalSink(tmp_path), invoker=env.invoker({"1": old_flaky, "3": new_writer}), cases=[flaky_case()])
    result = report["cases"][0]["result"]
    assert (result["verdict"], result["cause"]) == ("INCONCLUSIVE", "UNSTABLE_ROLLBACK_RESULT")
    assert report["gate"]["decision"] != "FAIL" or report["counts"]["POTENTIAL_DROP"] == 0
    assert report["counts"]["POTENTIAL_DROP"] == 0


def test_a_reproducible_whole_item_deletion_is_still_reported(env: Env, tmp_path: Path) -> None:
    def old_deletes_new_data(event: dict, table: Any) -> dict:
        item = table.get_item(Key={"pk": "ORDER#1001"}).get("Item")
        if item and int(item["x"]) == 2:
            table.delete_item(Key={"pk": "ORDER#1001"})
        return {"ok": True}

    report = go(env, LocalSink(tmp_path), invoker=env.invoker({"1": old_deletes_new_data, "3": new_writer}), cases=[flaky_case()])
    assert report["cases"][0]["result"]["verdict"] == "POTENTIAL_DROP" and report["gate"]["decision"] == "FAIL"


# ======================================================================== 2. reserved lease key
BAD_EVENTS = [
    {"order": LOCK_KEY}, {LOCK_KEY: 1}, {"a": ["x", LOCK_KEY]}, {"a": {"b": f"prefix{LOCK_KEY}"}}, {"pk": "__backstep_anything"},
]


@pytest.mark.parametrize("bad", BAD_EVENTS, ids=lambda e: json.dumps(e)[:40])
@pytest.mark.parametrize("which", ["new_event", "old_event"])
def test_events_cannot_name_the_reserved_namespace(bad: dict, which: str) -> None:
    raw = {"id": "x", "seeds": [{"pk": "A", "v": 1}], "new_event": {"a": 1}, "old_event": {"a": 1}}
    raw[which] = bad
    with pytest.raises(InvalidValueError, match="reserved"):
        parse_case(raw)


@pytest.mark.parametrize("seed", [{"pk": "A", "ref": LOCK_KEY}, {"pk": "A", "nested": {"k": [LOCK_KEY]}}, {"pk": "__backstep_x"}])
def test_seeds_cannot_carry_the_reserved_namespace(seed: dict) -> None:
    with pytest.raises(InvalidValueError, match="reserved"):
        parse_case({"id": "x", "seeds": [seed], "new_event": {"a": 1}, "old_event": {"a": 1}})


def test_the_shipped_cases_do_not_touch_the_reserved_namespace() -> None:
    assert len(load_cases(ROOT / "cases/orders")) == 15  # loading validates every case


def test_state_store_refuses_to_read_or_write_reserved_keys(env: Env) -> None:
    with pytest.raises(ResetError, match="reserved"):
        env.store.snapshot([LOCK_KEY])
    with pytest.raises(ResetError, match="reserved"):
        env.store.reset({"__backstep_other": None})
    with pytest.raises(ResetError, match="reserved"):
        env.store.reset({LOCK_KEY: item_from_plain({"pk": LOCK_KEY})})


def test_a_reserved_stray_written_by_the_function_is_removed_not_trusted(env: Env, tmp_path: Path) -> None:
    def new_with_reserved_stray(event: dict, table: Any) -> dict:
        table.put_item(Item={"pk": "ORDER#1001", "x": 2})
        table.put_item(Item={"pk": "__backstep_evil", "x": 1})
        return {"ok": True}

    report = go(env, LocalSink(tmp_path), invoker=env.invoker({"1": lambda e, t: {"ok": True}, "3": new_with_reserved_stray}), cases=[flaky_case()])
    assert report["state"] == "COMPLETE" and env.items() == {}


@pytest.mark.parametrize("attack", ["delete", "overwrite"])
def test_function_that_tampers_with_the_lease_item_stops_the_run(moto_env: Env, tmp_path: Path, attack: str) -> None:
    calls = {"n": 0}

    def hostile_old(event: dict, table: Any) -> dict:
        calls["n"] += 1
        if calls["n"] == 2:
            if attack == "delete":
                table.delete_item(Key={"pk": LOCK_KEY})
            else:
                table.put_item(Item={"pk": LOCK_KEY, "owner": "evil", "token": "evil", "expires_at": 9_999_999_999})
        return {"ok": True}

    sink = LocalSink(tmp_path)
    with pytest.raises(LockLostError):
        go(moto_env, sink, invoker=moto_env.invoker({"1": hostile_old, "3": new_writer}), cases=[flaky_case()])
    assert not (tmp_path / "runs/harden-run-01/report.json").exists(), "a run that lost its lease must not publish a report"
    assert calls["n"] == 2, "no further invocation after the lease is lost"


# ======================================================================== 3. timeout safety
class TimeoutLambda(FakeLambdaService):
    def __init__(self, *a: Any, latest: int = 10, versions: dict[str, int] | None = None) -> None:
        super().__init__(*a)
        self.latest, self.per_version = latest, versions or {}

    def get_function_configuration(self, FunctionName: str, Qualifier: str | None = None) -> dict[str, Any]:
        config = super().get_function_configuration(FunctionName, Qualifier)
        config["Timeout"] = self.per_version.get(Qualifier, config["Timeout"]) if Qualifier else self.latest
        return config


def test_a_version_with_a_longer_timeout_than_configured_is_refused(env: Env) -> None:
    lam = TimeoutLambda(env.client, env.table, APPS, versions={"3": 30})
    with pytest.raises(SafetyError, match="timeout"):
        describe_version(lam, env.settings, "3")
    with pytest.raises(SafetyError, match="timeout"):
        preflight(lam, env.settings, "1", "3")


def test_a_target_function_with_a_longer_timeout_than_configured_is_refused(env: Env) -> None:
    with pytest.raises(SafetyError, match="timeout"):
        preflight(TimeoutLambda(env.client, env.table, APPS, latest=60), env.settings, "1", "3")


def test_a_shorter_timeout_is_accepted(env: Env) -> None:
    old, new, _ = preflight(TimeoutLambda(env.client, env.table, APPS, latest=5, versions={"1": 5, "3": 5}), env.settings, "1", "3")
    assert old.timeout_s == 5 and new.timeout_s == 5


def test_a_zero_or_missing_timeout_is_refused(env: Env) -> None:
    with pytest.raises(SafetyError, match="timeout"):
        describe_version(TimeoutLambda(env.client, env.table, APPS, versions={"1": 0}), env.settings, "1")


def test_case_time_budget_covers_the_worst_case_and_grows_with_the_timeout(env: Env) -> None:
    s = env.settings
    worst_case = (s.baseline_runs + 4) * s.invoke_timeout_seconds + s.invoke_timeout_seconds + s.quarantine_margin_seconds  # invocations + one quarantine
    assert s.case_budget_seconds >= worst_case and s.start_reserve_seconds >= s.case_budget_seconds
    longer = dataclasses.replace(s, invoke_timeout_seconds=60, lease_seconds=400)
    assert longer.case_budget_seconds > s.case_budget_seconds and longer.start_reserve_seconds >= longer.case_budget_seconds


def test_no_case_is_started_without_the_worst_case_time_left(env: Env, tmp_path: Path) -> None:
    inv = env.invoker()
    report = go(env, LocalSink(tmp_path), invoker=inv, seconds_left=lambda: env.settings.start_reserve_seconds - 1)
    assert report["state"] == "PARTIAL" and len(report["not_run"]) == 3 and inv.log == [] and env.items() == {}
    assert any("not enough time" in w for w in report["warnings"])
    enough = go(env, LocalSink(tmp_path / "ok"), run_id="harden-run-02", seconds_left=lambda: env.settings.start_reserve_seconds)
    assert enough["state"] == "COMPLETE"


def test_template_keeps_timeouts_consistent() -> None:
    from tests.unit.test_template_policy import template

    resources = template()["Resources"]
    target, runner = resources["TargetFunction"]["Properties"], resources["RunnerFunction"]["Properties"]
    assert str(target["Timeout"]) == runner["Environment"]["Variables"]["TARGET_TIMEOUT_SECONDS"], "runner must be told the target's real timeout"
    settings = Settings("t", "scratch", "arn:aws:dynamodb:us-east-1:1:table/scratch", "b", invoke_timeout_seconds=int(target["Timeout"]))
    assert runner["Timeout"] > settings.start_reserve_seconds, "the runner must be able to finish at least one case"


# ======================================================================== 4. resume integrity
def partial_run(env: Env, sink: Any, run_id: str = "harden-run-01", cases: Any = None, finished: int = 2) -> dict[str, Any]:
    budget = iter([10_000.0] * finished)
    report = go(env, sink, run_id=run_id, cases=cases, seconds_left=lambda: next(budget, 0.0))
    assert report["state"] == "PARTIAL"
    return report


def rewrite(path: Path, change: Any, redigest: bool = False) -> None:
    doc = json.loads(path.read_text())
    change(doc)
    if redigest:
        doc["doc_digest"] = doc_digest(doc)
    path.write_text(json.dumps(doc))


def test_altered_case_content_is_rejected_even_when_the_binding_fields_are_intact(env: Env, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    partial_run(env, sink)
    path = tmp_path / "runs/harden-run-01/cases/c01_attribute_dropped.json"
    rewrite(path, lambda d: d["result"].update(verdict="PRESERVED"))
    inv = env.invoker()
    with pytest.raises(StaleRunError, match="digest"):
        go(env, sink, invoker=inv)
    assert inv.log == [] and env.items() == {}


def test_altered_report_of_a_completed_run_is_rejected_on_redelivery(env: Env, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    go(env, sink)
    rewrite(tmp_path / "runs/harden-run-01/report.json", lambda d: d["gate"].update(decision="PASS"))
    with pytest.raises(StaleRunError, match="report"):
        go(env, sink)


def test_completed_run_with_a_missing_case_file_is_rejected(env: Env, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    go(env, sink)
    (tmp_path / "runs/harden-run-01/cases/c10_no_effect.json").unlink()
    with pytest.raises(StaleRunError, match="missing"):
        go(env, sink)


def test_a_case_stored_without_a_proven_cleanup_is_run_again_not_reused(env: Env, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    partial_run(env, sink)
    path = tmp_path / "runs/harden-run-01/cases/c01_attribute_dropped.json"
    rewrite(path, lambda d: d["cleanup"].update(ok=False, verified_empty=False, error="1 item(s) remain"), redigest=True)
    inv = env.invoker()
    report = go(env, sink, invoker=inv)
    assert report["state"] == "COMPLETE"
    assert "c01_attribute_dropped" not in report["integrity"]["resumed_cases"], "an unproven cleanup must never be resumed over"
    assert any(step == "1" for step, _ in inv.log), "the case has to run again"
    assert json.loads(path.read_text())["cleanup"]["ok"] is True


def test_a_stored_invocation_of_an_unexpected_or_mismatched_version_is_rejected(env: Env, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    partial_run(env, sink)
    path = tmp_path / "runs/harden-run-01/cases/c01_attribute_dropped.json"
    rewrite(path, lambda d: d["invocations"][0].update(executed_version="9"), redigest=True)
    with pytest.raises(StaleRunError, match="unexpected version"):
        go(env, sink)


def test_unreadable_stored_result_is_rejected(env: Env, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    partial_run(env, sink)
    path = tmp_path / "runs/harden-run-01/cases/c01_attribute_dropped.json"
    rewrite(path, lambda d: d["result"].update(verdict="NOT_A_VERDICT"), redigest=True)
    with pytest.raises(StaleRunError, match="cannot be read"):
        go(env, sink)


def test_case_documents_carry_a_digest_that_covers_their_content(env: Env, tmp_path: Path) -> None:
    go(env, LocalSink(tmp_path))
    doc = json.loads((tmp_path / "runs/harden-run-01/cases/c10_no_effect.json").read_text())
    assert doc["doc_digest"] == doc_digest(doc)
    doc["duration_s"] += 1
    assert doc["doc_digest"] != doc_digest(doc)
    assert _case_doc  # imported for the digest contract above


# ---- what the manifest binds (version metadata)
def test_manifest_binds_function_arn_revision_and_timeout(env: Env) -> None:
    cases = load_cases(ROOT / "cases/orders", IDS)
    base = build_manifest(env.settings, "harden-run-01", version("1"), version("3"), cases)
    for field, value in (("function_arn", "arn:aws:lambda:us-east-1:1:function:other:3"), ("revision_id", "rev-2"), ("timeout_s", 9)):
        changed = build_manifest(env.settings, "harden-run-01", version("1"), dataclasses.replace(version("3"), **{field: value}), cases)
        assert changed.digest != base.digest, field
    other_settings = dataclasses.replace(env.settings, invoke_timeout_seconds=12, lease_seconds=200)
    assert build_manifest(other_settings, "harden-run-01", version("1"), version("3"), cases).digest != base.digest
    reordered = build_manifest(env.settings, "harden-run-01", version("1"), version("3"), list(reversed(cases)))
    assert reordered.digest != base.digest


@pytest.mark.parametrize("change", [{"KMSKeyArn": "arn:aws:kms:x"}, {"PackageType": "Image"}, {"EphemeralStorage": {"Size": 1024}},
                                    {"TracingConfig": {"Mode": "Active"}}, {"VpcConfig": {"SubnetIds": ["s-1"]}}, {"DeadLetterConfig": {"TargetArn": "arn:x"}}])
def test_config_fingerprint_covers_more_than_runtime_basics(change: dict) -> None:
    base = {"Runtime": "python3.12", "Handler": "app.handler", "MemorySize": 128, "Timeout": 10, "Role": "r"}
    assert config_fingerprint({**base, **change}) != config_fingerprint(base)


def test_version_info_records_arn_revision_and_layers(env: Env) -> None:
    class Rich(FakeLambdaService):
        def get_function_configuration(self, FunctionName: str, Qualifier: str | None = None) -> dict[str, Any]:
            config = super().get_function_configuration(FunctionName, Qualifier)
            config.update(FunctionArn=f"arn:aws:lambda:us-east-1:1:function:t:{Qualifier}", RevisionId="rev-abc", PackageType="Zip",
                          Architectures=["x86_64"], Layers=[{"Arn": "arn:layer:1"}])
            return config

    info = describe_version(Rich(env.client, env.table, APPS), env.settings, "3")
    assert (info.function_arn, info.revision_id, info.package_type) == ("arn:aws:lambda:us-east-1:1:function:t:3", "rev-abc", "Zip")
    assert info.to_dict()["layers"] == ["arn:layer:1"] and info.to_dict()["architectures"] == ["x86_64"]


# ======================================================================== 5. duplicate deliveries
def test_in_flight_duplicate_is_recognised_and_the_running_run_is_undisturbed(env: Env, tmp_path: Path) -> None:
    seen: dict[str, Any] = {}
    inner = env.invoker()

    class Nested:
        log = inner.log

        def invoke(self, v: str, event: dict) -> Any:
            if "dup" not in seen:  # while the first run is mid-flight, the same event is delivered again
                seen["dup"] = "tried"
                try:
                    go(env, LocalSink(tmp_path / "dup"), invoker=env.invoker())
                except DuplicateEventError as exc:
                    seen["dup"] = exc
            return inner.invoke(v, event)

    report = go(env, LocalSink(tmp_path / "main"), invoker=Nested())
    assert isinstance(seen["dup"], DuplicateEventError) and isinstance(seen["dup"], LockHeldError) and seen["dup"].owner == "harden-run-01"
    assert report["state"] == "COMPLETE" and env.items() == {}
    assert not (tmp_path / "dup/runs").exists(), "the duplicate must not write anything"


def test_a_different_run_id_is_a_lock_conflict_not_a_duplicate(env: Env, tmp_path: Path) -> None:
    seen: dict[str, Any] = {}
    inner = env.invoker()

    class Nested:
        log = inner.log

        def invoke(self, v: str, event: dict) -> Any:
            if "other" not in seen:
                seen["other"] = None
                try:
                    go(env, LocalSink(tmp_path / "other"), run_id="harden-run-02", invoker=env.invoker())
                except LockHeldError as exc:
                    seen["other"] = exc
            return inner.invoke(v, event)

    go(env, LocalSink(tmp_path / "main"), invoker=Nested())
    assert isinstance(seen["other"], LockHeldError) and not isinstance(seen["other"], DuplicateEventError)


def test_redelivery_of_a_finished_run_touches_neither_the_table_nor_the_results(env: Env, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    go(env, sink)
    before = {p.name: p.read_bytes() for p in (tmp_path / "runs/harden-run-01").rglob("*") if p.is_file()}
    inv = env.invoker()
    again = go(env, sink, invoker=inv)
    assert again["duplicate_event"] is True and inv.log == []
    assert {p.name: p.read_bytes() for p in (tmp_path / "runs/harden-run-01").rglob("*") if p.is_file()} == before


def test_redelivery_while_the_table_is_dirty_still_does_nothing(env: Env, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    go(env, sink)
    env.store.reset({"LEFTOVER#1": item_from_plain({"pk": "LEFTOVER#1"})})
    again = go(env, sink)  # a finished run is a no-op; it must not refuse, clean or touch the table
    assert again["duplicate_event"] is True and "LEFTOVER#1" in env.items()


def test_redelivery_with_changed_inputs_is_not_a_duplicate(env: Env, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    go(env, sink)
    raw = copy.deepcopy(load_cases(ROOT / "cases/orders", IDS)[0].raw)
    raw["old_event"]["note"] = "changed"
    with pytest.raises(StaleRunError):
        go(env, sink, cases=[parse_case(raw), *load_cases(ROOT / "cases/orders", IDS)[1:]])


def test_template_drops_delayed_and_retried_runner_events() -> None:
    from tests.unit.test_template_policy import template

    config = template()["Resources"]["RunnerFunction"]["Properties"]["EventInvokeConfig"]
    assert config["MaximumRetryAttempts"] == 0, "a failed run must not be re-run automatically against a possibly dirty table"
    assert 0 < config["MaximumEventAgeInSeconds"] <= 60, "an event that sat in the async queue must not start a run long after it was requested"


# ======================================================================== CLI and report
def test_cli_status_age_detects_a_runner_that_stopped_updating() -> None:
    from backstep.cli import _status_age_seconds

    assert _status_age_seconds({"updated_at": "2020-01-01T00:00:00Z"}) > 10**7
    assert _status_age_seconds({"updated_at": "garbage"}) == 0.0


def test_report_shows_the_bound_function_versions(env: Env, tmp_path: Path) -> None:
    old = dataclasses.replace(version("1"), function_arn="arn:aws:lambda:us-east-1:1:function:t:1", revision_id="rev-old")
    report = go(env, LocalSink(tmp_path), old=old)
    html = (tmp_path / "runs/harden-run-01/report.html").read_text()
    assert "arn:aws:lambda:us-east-1:1:function:t:1" in html and "rev-old" in html and report["integrity"]["manifest"]["data"]["old"]["revision_id"] == "rev-old"
