"""Resume integrity: results are bound to versions, code hashes, inputs, settings and engine."""

from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path

import pytest

from backstep import manifest as manifest_module
from backstep.cases import load_cases, parse_case
from backstep.errors import InvariantError, StaleRunError
from backstep.manifest import RunManifest, build_manifest, diff_manifests, require_fresh
from backstep.runner import run_check
from backstep.sink import LocalSink
from tests.conftest import ROOT, Env, version

IDS = {"c01_attribute_dropped", "c02_unknown_enum_overwritten", "c10_no_effect"}


@pytest.fixture
def cases():
    return load_cases(ROOT / "cases/orders", IDS)


def manifest(env: Env, cases, old=None, new=None, run_id="resume-run-01", settings=None):
    return build_manifest(settings or env.settings, run_id, old or version("1"), new or version("3"), cases)


def go(env: Env, sink: LocalSink, cases, run_id="resume-run-01", invoker=None, old=None, new=None, settings=None, seconds_left=None):
    return run_check(seconds_left=seconds_left, 
        settings=settings or env.settings, store=env.store, invoker=invoker or env.invoker(), lease=env.lease(run_id), cases=cases,
        old=old or version("1"), new=new or version("3"), run_id=run_id, sink=sink, environment=env.environment, sleep=lambda _s: None,
    )


# ---- what the manifest binds
def test_manifest_changes_with_every_bound_input(env: Env, cases) -> None:
    base = manifest(env, cases)
    variants = {
        "old code": manifest(env, cases, old=version("1", "other-code")),
        "new code": manifest(env, cases, new=version("3", "other-code")),
        "old version number": manifest(env, cases, old=version("2")),
        "new version number": manifest(env, cases, new=version("4")),
        "run id": manifest(env, cases, run_id="resume-run-02"),
        "baseline runs": manifest(env, cases, settings=dataclasses.replace(env.settings, baseline_runs=3)),
    }
    for label, other in variants.items():
        assert other.digest != base.digest, label
    changed_event = copy.deepcopy(cases[0].raw)
    changed_event["old_event"]["now"] = "2030-01-01T00:00:00Z"
    assert manifest(env, [parse_case(changed_event), *cases[1:]]).digest != base.digest
    changed_decl = copy.deepcopy(cases[0].raw)
    changed_decl["declarations"] = {"volatile": {"updated_at": "x"}, "derived": {}}
    assert manifest(env, [parse_case(changed_decl), *cases[1:]]).digest != base.digest
    changed_seed = copy.deepcopy(cases[0].raw)
    changed_seed["seeds"][0]["total"] = 999
    assert manifest(env, [parse_case(changed_seed), *cases[1:]]).digest != base.digest
    assert manifest(env, cases[:-1]).digest != base.digest  # case removed


def test_manifest_ignores_what_cannot_change_results(env: Env, cases) -> None:
    base = manifest(env, cases)
    cosmetic = copy.deepcopy(cases[0].raw)
    cosmetic.update(title="renamed", description="reworded", acknowledged=[{"verdict": "INCONCLUSIVE", "reason": "ok"}], expected={})
    assert manifest(env, [parse_case(cosmetic), *cases[1:]]).digest == base.digest


def test_manifest_changes_with_engine_version(env: Env, cases, monkeypatch: pytest.MonkeyPatch) -> None:
    base = manifest(env, cases)
    monkeypatch.setattr(manifest_module, "ENGINE_VERSION", "9.9.9")
    other = manifest(env, cases)
    assert other.digest != base.digest
    assert any("engine_version" in p for p in diff_manifests(base, other))


def test_diff_names_the_difference(env: Env, cases) -> None:
    problems = diff_manifests(manifest(env, cases), manifest(env, cases, new=version("3", "different-code-hash")))
    assert problems and "new version code_sha256" in problems[0]


def test_corrupt_manifest_is_rejected(env: Env, cases) -> None:
    stored = manifest(env, cases).to_dict()
    stored["data"]["baseline_runs"] = 5
    with pytest.raises(StaleRunError, match="corrupt"):
        RunManifest.from_dict(stored)
    with pytest.raises(StaleRunError):
        require_fresh(stored, manifest(env, cases), "resume-run-01")


# ---- resume behaviour
def test_resume_of_a_partial_run_reuses_finished_cases_and_runs_only_the_rest(env: Env, cases, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    budget = iter([10_000.0] * 2)  # time for two cases, then none
    first = go(env, sink, cases, seconds_left=lambda: next(budget, 0.0))
    assert first["state"] == "PARTIAL" and len(first["not_run"]) == len(cases) - 2
    inv = env.invoker()
    second = go(env, sink, cases, invoker=inv)
    assert second["state"] == "COMPLETE"
    assert second["integrity"]["resumed_cases"] == [c.id for c in cases[:2]]
    assert inv.log, "the remaining case must run"
    assert [d["result"] for d in second["cases"][:2]] == [d["result"] for d in first["cases"]]


def test_identical_rerun_of_a_completed_run_is_a_duplicate_and_runs_nothing(env: Env, cases, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    first = go(env, sink, cases)
    inv = env.invoker()
    again = go(env, sink, cases, invoker=inv)
    assert inv.log == [], "nothing should run again"
    assert again["duplicate_event"] is True and again["gate"] == first["gate"] and again["counts"] == first["counts"]


@pytest.mark.parametrize("what", ["old code", "new code", "version number", "event", "baseline"])
def test_resume_with_anything_changed_is_rejected_and_results_untouched(env: Env, cases, tmp_path: Path, what: str) -> None:
    sink = LocalSink(tmp_path)
    go(env, sink, cases)
    root = tmp_path / "runs/resume-run-01"
    before = {p.name: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    kwargs: dict = {"cases": cases}
    if what == "old code":
        kwargs["old"] = version("1", "tampered-code")
    elif what == "new code":
        kwargs["new"] = version("3", "tampered-code")
    elif what == "version number":
        kwargs["new"] = version("4")
    elif what == "event":
        raw = copy.deepcopy(cases[0].raw)
        raw["new_event"]["gift_note"] = "different"
        kwargs["cases"] = [parse_case(raw), *cases[1:]]
    else:
        kwargs["settings"] = dataclasses.replace(env.settings, baseline_runs=3)
    inv = env.invoker()
    with pytest.raises(StaleRunError):
        go(env, sink, invoker=inv, **kwargs)
    assert inv.log == [], "stale resume must not invoke anything"
    after = {p.name: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert after == before, "existing results must not be modified"
    assert env.items() == {}, "table must be untouched and the lease released"


def test_case_results_without_a_manifest_are_not_trusted(env: Env, cases, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    go(env, sink, cases)
    (tmp_path / "runs/resume-run-01/manifest.json").unlink()
    with pytest.raises(StaleRunError, match="no manifest"):
        go(env, sink, cases)


def test_tampered_case_file_is_rejected(env: Env, cases, tmp_path: Path) -> None:
    sink = LocalSink(tmp_path)
    go(env, sink, cases)
    path = tmp_path / "runs/resume-run-01/cases/c10_no_effect.json"
    doc = json.loads(path.read_text())
    doc["manifest_digest"] = "0" * 64
    path.write_text(json.dumps(doc))
    with pytest.raises(StaleRunError, match="c10_no_effect"):
        go(env, sink, cases)
    doc["manifest_digest"] = json.loads((tmp_path / "runs/resume-run-01/manifest.json").read_text())["digest"]
    doc["case_hash"] = "f" * 64
    path.write_text(json.dumps(doc))
    with pytest.raises(StaleRunError):
        go(env, sink, cases)


# ---- failure recovery
class CrashingInvoker:
    """Delegates to a real invoker but raises after N calls, like a runner killed mid-run."""

    def __init__(self, inner, crash_after: int) -> None:
        self.inner, self.left = inner, crash_after
        self.log = inner.log

    def invoke(self, version_number, event):
        if self.left == 0:
            raise InvariantError("simulated crash")
        self.left -= 1
        return self.inner.invoke(version_number, event)


def test_crash_mid_run_then_resume_gives_the_same_result_as_an_uninterrupted_run(env: Env, cases, tmp_path: Path) -> None:
    reference = go(env, LocalSink(tmp_path / "ref"), cases, run_id="resume-run-ref")
    crashing = CrashingInvoker(env.invoker(), crash_after=6)  # case 1 needs 5 invocations; crash inside case 2
    sink = LocalSink(tmp_path / "x")
    with pytest.raises(InvariantError):
        go(env, sink, cases, invoker=crashing)
    done = sorted(p.name for p in (tmp_path / "x/runs/resume-run-01/cases").glob("*.json"))
    assert done == ["c01_attribute_dropped.json"], "only the finished case is stored"
    # the crash left the table dirty: a resume must refuse until it is cleaned
    leftovers = env.store.leftovers()
    if leftovers:
        from backstep.errors import SafetyError

        with pytest.raises(SafetyError, match="not clean"):
            go(env, sink, cases)
        env.store.reset({key: None for key in leftovers})
    resumed = go(env, sink, cases)
    assert resumed["state"] == "COMPLETE" and resumed["integrity"]["resumed_cases"] == ["c01_attribute_dropped"]
    verdicts = lambda report: {d["case"]["id"]: d["result"]["verdict"] for d in report["cases"]}  # noqa: E731
    assert verdicts(resumed) == verdicts(reference)
    assert env.items() == {}
