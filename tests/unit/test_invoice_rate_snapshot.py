"""An issued invoice must keep the exchange rate it was created with.

The invoice detail sheet formats the summary (total/paid/remaining) through
``currency.invoice_settings(invoice, ...)``; this pins the historical rate so a
later change to the global exchange rate never re-prices an old invoice.
"""
from __future__ import annotations

from nano_offline.core import currency


def _digits(text: str) -> str:
    return "".join(ch for ch in text if ch.isdigit())


def test_invoice_snapshot_pins_historical_rate():
    invoice = {
        "invoice_exchange_rate": 1000.0,
        "invoice_currency_code": "SYP",
        "invoice_currency_symbol": "ل.س",
    }
    # Today's rate is now 2000; stored amount is 5 USD (issued at 1000 => 5000 SYP).
    today = {"exchange_rate_syp_per_usd": "2000", "display_currency": "SYP"}
    pinned = currency.invoice_settings(invoice, today)
    assert currency.get_effective_rate(pinned) == 1000.0
    assert _digits(currency.format_amount(5.0, pinned)).startswith("5000")
    # At today's rate the same 5 USD would show 10000 -- proving the difference.
    assert _digits(currency.format_amount(5.0, today)).startswith("10000")


def test_invoice_snapshot_absent_falls_back_to_current():
    today = {"exchange_rate_syp_per_usd": "2000", "display_currency": "SYP"}
    # Legacy invoice with no snapshot: falls back to the current settings.
    assert currency.invoice_settings({}, today) is today


def test_invoice_view_settings_honors_current_display_currency():
    inv = {"invoice_exchange_rate": 1000.0, "invoice_currency_code": "SYP"}
    usd_now = {currency.EXCHANGE_RATE_KEY: "2000", currency.DISPLAY_CURRENCY_KEY: "USD"}
    view = currency.invoice_view_settings(inv, usd_now)
    assert currency.get_display_currency(view) == "USD"
    assert currency.get_effective_rate(view) == 1.0  # USD display: stored value

    syp_now = {currency.EXCHANGE_RATE_KEY: "2000", currency.DISPLAY_CURRENCY_KEY: "SYP"}
    view2 = currency.invoice_view_settings(inv, syp_now)
    assert currency.get_display_currency(view2) == "SYP"
    assert currency.get_effective_rate(view2) == 1000.0  # historical, not 2000
