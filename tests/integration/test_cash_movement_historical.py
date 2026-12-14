"""Cash-movement KPI totals keep each movement's historical rate.

The home movement panel shows received/paid/net in the current display
currency, but each cash movement is converted at the rate it was recorded with
-- so changing the global rate does not revalue past cash flows.
"""
from __future__ import annotations

import pytest

from nano_offline.app_context import AppContext
from nano_offline.core import currency


def _ctx(tmp_path) -> AppContext:
    ctx = AppContext.create(tmp_path / "nano.db")
    ctx.auth.create_initial_admin("admin", "المدير", "StrongPass1")
    ctx.auth.login("admin", "StrongPass1")
    return ctx


def test_cash_movement_display_is_rate_stable(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.settings.set(currency.DISPLAY_CURRENCY_KEY, currency.DISPLAY_CURRENCY_SYP)
    ctx.settings.set(currency.EXCHANGE_RATE_KEY, "1000")
    box = ctx.cashboxes.default_box_id()
    customer = ctx.customers.create("عميل")

    # Voucher amount is stored/base currency (USD); at rate 1000 it is 2000 SYP.
    ctx.payments.create_voucher(
        voucher_type="receipt", amount=2.0, customer_id=customer, cashbox_id=box
    )

    first = ctx.reports.cash_movement_display()
    assert first["receipts"] == pytest.approx(2000.0)
    assert first["currency"] == currency.DISPLAY_CURRENCY_SYP

    # Changing the global rate must NOT revalue the historical SYP total.
    ctx.settings.set(currency.EXCHANGE_RATE_KEY, "2000")
    second = ctx.reports.cash_movement_display()
    assert second["receipts"] == pytest.approx(2000.0)

    # The raw (USD) total is unchanged too; only formatting at today's rate
    # would have made it look like 4000.
    assert ctx.reports.cash_movement()["receipts"] == pytest.approx(2.0)

    # USD display: the stored amount, no conversion.
    ctx.settings.set(currency.DISPLAY_CURRENCY_KEY, currency.DISPLAY_CURRENCY_USD)
    assert ctx.reports.cash_movement_display()["receipts"] == pytest.approx(2.0)