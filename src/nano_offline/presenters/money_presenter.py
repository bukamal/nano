"""Shared money display formatters for grids/KPIs (historical + safe-mode).

Extracted from ``views/finance_view.py`` and ``views/reports_view.py``. Pure:
the caller passes the safe-mode decision, so no ``privacy``/``flet`` import here.
"""
from __future__ import annotations

from nano_offline.core import currency


def row_display(row: dict, value, settings, *, masked: bool, mask_text: str) -> str:
    """Per-row historical amount: this document shown at its own rate."""
    if masked:
        return mask_text
    return currency.format_display_value(currency.row_display_value(row, value, settings), settings)


def display(value, settings, *, masked: bool, mask_text: str) -> str:
    """Format an already-display-currency (historical) amount."""
    if masked:
        return mask_text
    return currency.format_display_value(value, settings)


def number(value) -> str:
    """Grouped 3-decimal number with trailing zeros trimmed (quantities, counts)."""
    return f"{float(value or 0):,.3f}".rstrip("0").rstrip(".")


__all__ = ["row_display", "display", "number"]