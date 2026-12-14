"""Pure presentation logic for the invoice list screen.

Extracted from ``views/invoice_view.py`` so the historical-currency formatting
and masking rules are unit-testable without a Flet ``Page``. Behaviour is
identical to the inline closures it replaces.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

from nano_offline.core import currency
from nano_offline.core.privacy import MASK_TEXT


def invoice_row_money(value, row: dict | None, settings) -> str:
    """Format one list cell in the row's own historical currency snapshot.

    Falls back to the current settings if the snapshot is missing/invalid, so
    a legacy row still renders instead of raising.
    """
    view = settings
    if row:
        try:
            view = currency.invoice_view_settings(row, settings)
        except Exception:  # noqa: BLE001 - defensive: never break the grid
            view = settings
    return currency.format_amount(value, view)


def invoice_kpi_money(base_usd: float, syp_value: float, settings, *, masked: bool = False) -> str:
    """A list KPI card value: the current display currency, historical SYP,
    and the safe-mode mask when requested."""
    if masked:
        return MASK_TEXT
    if currency.get_display_currency(settings) == currency.DISPLAY_CURRENCY_USD:
        return currency.format_display_value(base_usd, settings)
    return currency.format_display_value(syp_value, settings)


def matched_display(
    rows: Iterable[dict],
    value_of: Callable[[dict], float],
    settings,
    *,
    masked: bool = False,
) -> str:
    """Sum ``value_of(row)`` over ``rows`` historically and format it.

    In SYP display each row is converted with its own ``invoice_exchange_rate``
    (falling back to the current rate); in USD display the stored value is used.
    """
    rows = list(rows)
    if masked:
        return MASK_TEXT
    if currency.get_display_currency(settings) == currency.DISPLAY_CURRENCY_USD:
        total = sum(float(value_of(r) or 0) for r in rows)
        return currency.format_display_value(total, settings)
    current = currency.get_exchange_rate(settings)
    total = 0.0
    for r in rows:
        rate = float(r.get("invoice_exchange_rate") or 0) or current
        total += float(value_of(r) or 0) * rate
    return currency.format_display_value(total, settings)


__all__ = ["invoice_row_money", "invoice_kpi_money", "matched_display"]
