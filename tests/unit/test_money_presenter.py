"""Shared money display formatters: historical row + display, with safe-mode mask."""
from __future__ import annotations

from nano_offline.core import currency
from nano_offline.presenters import money_presenter as mp

SYP = {currency.DISPLAY_CURRENCY_KEY: "SYP", currency.EXCHANGE_RATE_KEY: "13500"}
MASK = "•••"


def test_display_masked_returns_mask_text():
    assert mp.display(5.0, SYP, masked=True, mask_text=MASK) == MASK


def test_display_formats_display_amount():
    assert mp.display(5.0, SYP, masked=False, mask_text=MASK) == currency.format_display_value(5.0, SYP)


def test_row_display_masked_returns_mask_text():
    row = {"display_rate": 27000, "display_code": "SYP"}
    assert mp.row_display(row, 5.0, SYP, masked=True, mask_text=MASK) == MASK


def test_row_display_uses_row_historical_rate():
    row = {"display_rate": 27000, "display_code": "SYP"}
    expected = currency.format_display_value(currency.row_display_value(row, 1.0, SYP), SYP)
    assert mp.row_display(row, 1.0, SYP, masked=False, mask_text=MASK) == expected