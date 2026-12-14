"""Pure report helpers: percent breakdowns for category charts.

Extracted from ``views/reports_view.py`` (flet-free).
"""
from __future__ import annotations

from collections.abc import Iterable


def donut_segments(
    rows: Iterable[dict],
    *,
    label_key: str,
    value_key: str,
    max_slices: int = 6,
) -> list[dict]:
    """Top ``max_slices`` positive rows as {label, value, pct} (largest first).

    Returns ``[]`` when there is nothing positive, so callers can skip the chart.
    """
    positive = [r for r in rows if _num(r.get(value_key)) > 0]
    if not positive:
        return []
    total = sum(_num(r.get(value_key)) for r in positive)
    out: list[dict] = []
    for row in sorted(positive, key=lambda r: -_num(r.get(value_key)))[:max_slices]:
        value = _num(row.get(value_key))
        pct = (value / total * 100) if total else 0.0
        out.append({"label": str(row.get(label_key)), "value": value, "pct": pct})
    return out


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


__all__ = ["donut_segments"]