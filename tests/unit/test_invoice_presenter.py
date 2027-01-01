"""Invoice-list presentation helpers: historical currency + safe-mode masking."""
from __future__ import annotations

from nano_offline.core import currency
from nano_offline.core.privacy import MASK_TEXT
from nano_offline.presenters import invoice_presenter as ip

SYP_NOW = {currency.DISPLAY_CURRENCY_KEY: "SYP", currency.EXCHANGE_RATE_KEY: "2000"}
USD_NOW = {currency.DISPLAY_CURRENCY_KEY: "USD", currency.EXCHANGE_RATE_KEY: "2000"}
ROW_1000 = {"invoice_exchange_rate": 1000.0, "invoice_currency_code": "SYP", "invoice_currency_symbol": "ل.س"}


def _digits(text: str) -> str:
    return "".join(ch for ch in text if ch.isdigit())


def test_row_money_uses_historical_rate_in_syp():
    assert _digits(ip.invoice_row_money(5.0, ROW_1000, SYP_NOW)).startswith("5000")


def test_row_money_uses_stored_value_in_usd():
    assert _digits(ip.invoice_row_money(5.0, ROW_1000, USD_NOW)).startswith("5")


def test_row_money_falls_back_without_snapshot():
    # No snapshot -> current settings (2 USD in SYP at 2000 == 4000).
    assert _digits(ip.invoice_row_money(2.0, {}, SYP_NOW)).startswith("4000")


def test_kpi_money_masks_in_safe_mode():
    assert ip.invoice_kpi_money(10.0, 100.0, SYP_NOW, masked=True) == MASK_TEXT
    assert _digits(ip.invoice_kpi_money(10.0, 100.0, SYP_NOW)).startswith("100")
    assert _digits(ip.invoice_kpi_money(10.0, 100.0, USD_NOW)).startswith("10")


def test_matched_display_is_historical_and_masks():
    rows = [dict(ROW_1000), {"invoice_exchange_rate": 2000.0}]
    total = lambda r: 10.0
    assert _digits(ip.matched_display(rows, total, SYP_NOW)).startswith("30000")
    assert _digits(ip.matched_display(rows, total, USD_NOW)).startswith("20")
    assert ip.matched_display(rows, total, SYP_NOW, masked=True) == MASK_TEXT


def test_components_summary_formats_recipe_snapshot():
    from nano_offline.presenters import invoice_presenter as ip

    comps = [
        {"component_name": "طحين", "base_qty": 2},
        {"component_name": "سكر", "base_qty": 1.5},
    ]
    assert ip.components_summary(comps) == "طحين × 2، سكر × 1.5"
    assert ip.components_summary([]) == ""
