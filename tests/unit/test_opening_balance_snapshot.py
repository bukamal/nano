"""Opening balances keep the exchange rate they were entered with.

Parties and cash boxes snapshot the display rate/currency when an opening
balance is set (`opening_exchange_rate` / `opening_currency_code`); reading it
through `currency.opening_settings` pins the historical value so changing
today's rate never reprices an existing opening balance.
"""
from __future__ import annotations

from pathlib import Path

from nano_offline.app_context import AppContext
from nano_offline.core import currency
from nano_offline.core.fsutil import tempdir


def _digits(text: str) -> str:
    return "".join(ch for ch in text if ch.isdigit())


def test_opening_settings_pins_historical_rate():
    row = {"opening_exchange_rate": 1000.0, "opening_currency_code": "SYP"}
    today = {"exchange_rate_syp_per_usd": "2000", "display_currency": "SYP"}
    pinned = currency.opening_settings(row, today)
    assert currency.get_effective_rate(pinned) == 1000.0
    assert _digits(currency.format_amount(5.0, pinned)).startswith("5000")
    # A row with no snapshot falls back to the passed settings unchanged.
    assert currency.opening_settings({}, today) is today


def test_party_opening_snapshot_stored_and_preserved():
    with tempdir(prefix="nano_party_open_") as td:
        ctx = AppContext.create(Path(td) / "nano.db")
        ctx.settings.set(currency.EXCHANGE_RATE_KEY, "1000")
        ctx.settings.set(currency.DISPLAY_CURRENCY_KEY, currency.DISPLAY_CURRENCY_SYP)

        pid = ctx.customers.create("عميل اختبار", opening_balance=5)
        row = ctx.customers.get(pid)
        assert float(row["opening_exchange_rate"]) == 1000.0
        assert row["opening_currency_code"] == "SYP"

        # Change the global rate, then edit only the phone (opening unchanged):
        # the historical snapshot must NOT move.
        ctx.settings.set(currency.EXCHANGE_RATE_KEY, "2000")
        ctx.customers.update(pid, "عميل اختبار", phone="0999", opening_balance=5)
        row2 = ctx.customers.get(pid)
        assert float(row2["opening_exchange_rate"]) == 1000.0

        # Actually changing the opening re-stamps it at today's rate.
        ctx.customers.update(pid, "عميل اختبار", opening_balance=10)
        row3 = ctx.customers.get(pid)
        assert float(row3["opening_exchange_rate"]) == 2000.0
