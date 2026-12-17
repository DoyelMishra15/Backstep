"""Accessibility audit of Backstep HTML reports with axe-core in headless Chromium (light/dark, desktop/phone widths).

    npm install axe-core            # anywhere
    AXE_JS=node_modules/axe-core/axe.min.js python tools/a11y_audit.py path/to/report.html [...]

Prints violations per view and whether the page scrolls horizontally. Automated checks find only part of the
accessibility problems; this is not a substitute for testing with assistive technology.
"""
import json
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

axe = Path(os.environ["AXE_JS"]).read_text()
out = {}
with sync_playwright() as p:
    b = p.chromium.launch()
    for path in sys.argv[1:]:
        for scheme in ("light", "dark"):
            for width in (1280, 375):
                page = b.new_page(viewport={"width": width, "height": 900}, color_scheme=scheme)
                page.goto("file://" + str(Path(path).resolve()))
                page.evaluate(axe)
                res = page.evaluate("async () => await axe.run(document, {runOnly: {type: 'tag', values: ['wcag2a','wcag2aa','wcag21a','wcag21aa','best-practice']}})")
                overflow = page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")
                out[f"{Path(path).parent.name}/{scheme}/{width}"] = {
                    "violations": [(v["id"], v["impact"], len(v["nodes"]), v["help"]) for v in res["violations"]],
                    "horizontal_scroll": overflow}
                page.close()
    b.close()
print(json.dumps(out, indent=1))
