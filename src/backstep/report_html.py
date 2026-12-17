"""Self-contained HTML report. Every value is escaped (Jinja autoescape); no external assets."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

_TEMPLATE_DIR = Path(__file__).parent / "templates"


def render_html(report: Mapping[str, Any]) -> str:
    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATE_DIR)),
        autoescape=select_autoescape(enabled_extensions=("j2", "html"), default_for_string=True, default=True),
        undefined=StrictUndefined,
    )
    html = env.get_template("report.html.j2").render(r=_Dot(report))
    if "<script" in html.lower():
        raise ValueError("report must not contain scripts")
    return html


class _Dot(dict):  # type: ignore[type-arg]
    """Dict with attribute access, so templates can write r.gate.decision. Missing keys raise."""

    def __getattr__(self, name: str) -> Any:
        try:
            value = self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc
        return _wrap(value)

    def __getitem__(self, name: str) -> Any:
        return _wrap(dict.__getitem__(self, name))


def _wrap(value: Any) -> Any:
    if isinstance(value, _Dot):
        return value
    if isinstance(value, dict):
        return _Dot(value)
    if isinstance(value, list):
        return [_wrap(entry) for entry in value]
    return value
