"""All 15 cases x 2 version pairs x 2 backends (hand-written fake, moto emulator), real sample handlers, real engine.

The expected verdicts and the expected B, B', W and R states are hand-written in cases/orders/*.json
and do not come from the engine. Offline fakes are not evidence about real AWS.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from backstep.cases import load_cases
from backstep.preflight import VersionInfo
from backstep.runner import run_check
from backstep.sink import LocalSink
from tests.conftest import build_env
from tests.offline.expectations import expected_state, same

ROOT = Path(__file__).resolve().parents[2]
CASES = load_cases(ROOT / "cases" / "orders")
PAIRS = {"unsafe": ("1", "3"), "corrected": ("2", "3")}


def _version(number: str) -> VersionInfo:
    return VersionInfo(number, f"sha-{number}", f"cfg-{number}", "python3.12", "app.handler", 128, 10, "role", "scratch", "now", "", number)


@pytest.fixture(scope="module", params=[(kind, label) for kind in ("fake", "moto") for label in sorted(PAIRS)], ids=lambda p: f"{p[1]}-{p[0]}")
def run(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict]:
    kind, label = request.param
    old, new = PAIRS[label]
    mp = pytest.MonkeyPatch()
    for name, value in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"), ("AWS_SESSION_TOKEN", "testing"),
                        ("AWS_DEFAULT_REGION", "us-east-1"), ("AWS_REGION", "us-east-1")):
        mp.setenv(name, value)
    try:
        with build_env(kind) as env:
            report = run_check(
                settings=env.settings, store=env.store, invoker=env.invoker(), lease=env.lease(f"matrix-{label}"),
                cases=CASES, old=_version(old), new=_version(new), run_id=f"matrix-{label}", sink=LocalSink(tmp_path_factory.mktemp(label)),
                pair_label=label, environment=env.environment, sleep=lambda _s: None,
            )
            assert env.items() == {}, "scratch table (and lease item) must be empty after the run"
            yield {"label": label, "kind": kind, "report": report}
    finally:
        mp.undo()


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_case_matches_hand_written_expectation(run: dict, case) -> None:
    expected = case.expected[run["label"]]
    doc = next(entry for entry in run["report"]["cases"] if entry["case"]["id"] == case.id)
    result = doc["result"]
    assert result["verdict"] == expected["verdict"]
    assert result["cause"] == expected["cause"]
    found = {f["path"]: f["verdict"] for f in result["findings"] if f["verdict"] != "PRESERVED"}
    assert found == expected["findings"]
    assert sorted(e["path"] for e in result["excluded"]) == sorted(expected["excluded"])

    seed_plain = case.raw["seeds"][0]
    states = doc["states"]
    patches = expected["states"]
    assert same(expected_state(seed_plain, patches["B"])[seed_plain["pk"]], states["baselines"][0][seed_plain["pk"]]), "B"
    assert same(expected_state(seed_plain, patches["B'"] if "B'" in patches else patches["B"])[seed_plain["pk"]], states["baselines"][1][seed_plain["pk"]]), "B'"
    assert same(expected_state(seed_plain, patches["W"])[seed_plain["pk"]], states["W"][seed_plain["pk"]]), "W"
    if "error" in patches["R"]:
        assert states["R"] is None
        assert any(i["step"] == "rollback" and not i["ok"] and i["error_message"].startswith(patches["R"]["error"]) for i in doc["invocations"])
    else:
        assert same(expected_state(seed_plain, patches["R"])[seed_plain["pk"]], states["R"][seed_plain["pk"]]), "R"


def test_gate_per_pair(run: dict) -> None:
    gate = run["report"]["gate"]["decision"]
    assert gate == ("FAIL" if run["label"] == "unsafe" else "NEEDS_ACKNOWLEDGEMENT")


def test_unsafe_pair_counts(run: dict) -> None:
    counts = run["report"]["counts"]
    if run["label"] == "unsafe":
        assert counts["ROLLBACK_CRASH"] == 1 and counts["POTENTIAL_DROP"] == 4
        assert counts["POTENTIAL_OVERWRITE"] == 2 and counts["POTENTIAL_REVERT"] == 2
    else:
        assert counts["ROLLBACK_CRASH"] == counts["POTENTIAL_DROP"] == counts["POTENTIAL_OVERWRITE"] == counts["POTENTIAL_REVERT"] == 0
        assert counts["REVIEW_REQUIRED"] == 1 and counts["INCONCLUSIVE"] == 2


def test_report_json_is_serialisable_and_html_renders(run: dict) -> None:
    from backstep.report_html import render_html

    json.dumps(run["report"])
    html = render_html(run["report"])
    assert "Backstep rollback report" in html and "<script" not in html.lower()
