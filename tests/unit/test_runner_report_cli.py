import json
from pathlib import Path

import pytest

from backstep.cases import load_cases
from backstep.cli import main
from backstep.errors import SafetyError
from backstep.report_html import render_html
from backstep.runner import run_check, validate_run_id
from backstep.sink import LocalSink
from tests.conftest import ROOT, Env, version

CASE_IDS = {"c01_attribute_dropped", "c10_no_effect"}


def go(env: Env, tmp_path: Path, run_id: str = "unit-run-01", cases=None, **kw):
    return run_check(
        settings=env.settings, store=env.store, invoker=kw.pop("invoker", None) or env.invoker(), lease=env.lease(run_id),
        cases=cases or load_cases(ROOT / "cases/orders", CASE_IDS), old=kw.pop("old", version("1")), new=kw.pop("new", version("3")),
        run_id=run_id, sink=kw.pop("sink", None) or LocalSink(tmp_path), environment=env.environment, sleep=lambda _s: None, **kw,
    )


def test_run_id_is_validated() -> None:
    for bad in ("short", "../../etc/passwd", "a b c d e f g h", "x" * 65):
        with pytest.raises(SafetyError):
            validate_run_id(bad)
    assert validate_run_id("20261208-130000-abc123")


def test_run_writes_all_outputs(env: Env, tmp_path: Path) -> None:
    report = go(env, tmp_path)
    base = tmp_path / "runs/unit-run-01"
    for name in ("report.json", "report.html", "summary.json", "status.json", "manifest.json", "cases/c01_attribute_dropped.json"):
        assert (base / name).exists(), name
    assert json.loads((base / "status.json").read_text())["state"] == "COMPLETE"
    assert report["gate"]["decision"] == "FAIL" and report["environment"] == env.environment


def test_run_is_reproducible_apart_from_timing(env: Env, tmp_path: Path) -> None:
    def stable(report: dict) -> str:
        for doc in report["cases"]:
            doc["duration_s"] = 0
            for inv in doc["invocations"]:
                inv["duration_ms"] = 0
        report["started_at"] = report["finished_at"] = ""
        report["integrity"]["lease"] = None
        report["integrity"]["attempt_id"] = None
        report["integrity"]["case_attempts"] = None
        for doc in report["cases"]:
            doc["attempt_id"] = None
            doc["manifest_digest"] = ""
            doc["doc_digest"] = ""
        report["integrity"]["manifest"] = None
        return json.dumps(report, sort_keys=True)

    assert stable(go(env, tmp_path / "a", "repro-run-a")) .replace("repro-run-a", "X") == stable(go(env, tmp_path / "b", "repro-run-b")).replace("repro-run-b", "X")


def test_time_budget_produces_a_partial_run_never_a_pass(env: Env, tmp_path: Path) -> None:
    report = go(env, tmp_path, seconds_left=lambda: 5.0)
    assert report["state"] == "PARTIAL" and report["gate"]["decision"] == "INCOMPLETE" and len(report["not_run"]) == 2


def test_html_report_escapes_hostile_values(env: Env, tmp_path: Path) -> None:
    report = go(env, tmp_path)
    evil = "<script>alert(1)</script><img src=x onerror=alert(2)>"
    report["cases"][0]["case"]["title"] = evil
    report["cases"][0]["result"]["findings"][0]["values"]["W"] = evil
    report["warnings"].append(evil)
    html = render_html(report)
    assert "<script" not in html.lower() and "<img" not in html.lower() and "&lt;script&gt;" in html


def test_html_report_has_required_sections(env: Env, tmp_path: Path) -> None:
    html = render_html(go(env, tmp_path))
    for text in ("Versions under test", "Code hash", "Findings", "Excluded and declared paths", "Testing boundaries", "Run integrity",
                 "not proof of rollback safety", "I &middot; original", "R &middot; old after new"):
        assert text in html, text


def test_html_report_labels_non_aws_environments(env: Env, tmp_path: Path) -> None:
    html = render_html(go(env, tmp_path))
    assert ("OFFLINE SIMULATION" if env.kind == "fake" else "EMULATOR") in html


def test_cli_demo_validate_render_and_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cases = str(ROOT / "cases/orders")
    assert main(["cases", "validate", "--cases", cases]) == 0
    assert main(["demo", "--pair", "unsafe", "--apps", str(ROOT / "app"), "--cases", cases, "--out", str(tmp_path)]) == 1
    assert main(["demo", "--pair", "corrected", "--apps", str(ROOT / "app"), "--cases", cases, "--out", str(tmp_path)]) == 2
    assert "OFFLINE SIMULATION" in capsys.readouterr().out
    report = tmp_path / "runs/offline-unsafe/report.json"
    assert main(["render", str(report), str(tmp_path / "x.html")]) == 0
    assert (tmp_path / "runs/offline-unsafe/report.html").exists()


def test_cli_json_output_is_machine_readable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["demo", "--json", "--apps", str(ROOT / "app"), "--cases", str(ROOT / "cases/orders"), "--out", str(tmp_path)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["exit_code"] == 1 and out["environment"] == "offline-simulation" and out["gate"] == "FAIL"
    assert out["counts"]["ROLLBACK_CRASH"] == 1 and len(out["manifest_digest"]) == 64


def test_cli_errors_exit_3_without_traceback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["cases", "validate", "--cases", str(tmp_path)]) == 3
    assert "error:" in capsys.readouterr().err
    assert main(["demo", "--apps", str(tmp_path), "--out", str(tmp_path)]) == 3


def test_local_sink_cannot_escape(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        LocalSink(tmp_path).put_text("../outside.txt", "x", "text/plain")
