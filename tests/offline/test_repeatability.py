"""Repeatability: the same inputs give byte-identical reports (apart from timing), run after run."""

from __future__ import annotations

import json
from pathlib import Path

from backstep.cases import load_cases
from backstep.runner import run_check
from backstep.sink import LocalSink
from tests.conftest import ROOT, Env, version

CASES = load_cases(ROOT / "cases/orders")
CLOCK_CASE = "c12_unstable_baseline"  # reads the real clock on purpose: its raw values differ every run, its verdict must not
DETERMINISTIC = [c for c in CASES if c.id != CLOCK_CASE]


def canonical(report: dict) -> str:
    report = json.loads(json.dumps(report))
    report["started_at"] = report["finished_at"] = ""
    report["integrity"]["lease"] = None
    report["integrity"]["attempt_id"] = None  # unique per start by design
    report["integrity"]["case_attempts"] = None
    for doc in report["cases"]:
        doc["duration_s"] = 0
        doc["attempt_id"] = None
        doc["doc_digest"] = None  # covers the timing fields normalised below
        for inv in doc["invocations"]:
            inv["duration_ms"] = 0
            inv["request_id"] = None
        if doc["case"]["id"] == CLOCK_CASE:
            doc["states"] = None  # raw timestamps; the verdict and findings' paths are still compared
            for finding in doc["result"]["findings"]:
                finding["values"] = finding["explanation"] = finding["typed"] = None
    return json.dumps(report, sort_keys=True)


def one(env: Env, tmp_path: Path, old: str, new: str, cases=CASES) -> dict:
    return run_check(
        settings=env.settings, store=env.store, invoker=env.invoker(), lease=env.lease("repeat-run-01"), cases=cases,
        old=version(old), new=version(new), run_id="repeat-run-01", sink=LocalSink(tmp_path), environment=env.environment, sleep=lambda _s: None,
    )


def test_twenty_runs_of_each_pair_are_identical(env: Env, tmp_path: Path) -> None:
    n = 20 if env.kind == "fake" else 6  # the emulator is slower; the AWS acceptance test does the full 20
    for old, new in (("1", "3"), ("2", "3")):
        seen = {canonical(one(env, tmp_path / f"{old}-{i}", old, new)) for i in range(n)}
        assert len(seen) == 1, f"{len(seen)} different reports for pair {old}->{new}"


def test_html_is_deterministic(env: Env, tmp_path: Path) -> None:
    from backstep.report_html import render_html

    a, b = one(env, tmp_path / "a", "1", "3", DETERMINISTIC), one(env, tmp_path / "b", "1", "3", DETERMINISTIC)
    for report in (a, b):
        report["started_at"] = report["finished_at"] = ""
        report["integrity"]["lease"] = None
        report["integrity"]["attempt_id"] = None  # unique per start by design
        report["integrity"]["case_attempts"] = None
        for doc in report["cases"]:
            doc["duration_s"] = 0
            for inv in doc["invocations"]:
                inv["duration_ms"] = 0
    assert render_html(a) == render_html(b)
