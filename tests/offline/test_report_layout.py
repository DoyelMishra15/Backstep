"""The HTML report must not force horizontal page scrolling on a phone-width screen (found by axe/Chromium audit in v0.5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import ROOT

pytest.importorskip("playwright.sync_api")


def test_report_does_not_scroll_horizontally_on_a_phone(tmp_path: Path) -> None:
    from playwright.sync_api import Error, sync_playwright

    from backstep.cli import main

    assert main(["demo", "--pair", "unsafe", "--out", str(tmp_path), "--apps", str(ROOT / "app")]) in (0, 1, 2)
    html = next(tmp_path.rglob("report.html"))
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            for scheme in ("light", "dark"):
                page = browser.new_page(viewport={"width": 375, "height": 800}, color_scheme=scheme)
                page.goto(f"file://{html}")
                assert not page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth"), scheme
            browser.close()
    except Error as exc:  # no browser installed here
        pytest.skip(f"Chromium unavailable: {exc}")


def test_report_template_has_the_responsive_table_rule() -> None:
    text = (ROOT / "src/backstep/templates/report.html.j2").read_text()
    assert "@media (max-width:640px){table{display:block" in text and "overflow-wrap:anywhere" in text
