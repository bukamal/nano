"""Root fix: every ledger posting carries its historical display rate.

A trigger stamps ledger_entries.display_rate from the source document snapshot
(invoice/payment/cashbox/party opening), so ledger-derived totals never revalue
when the global rate changes. invoice_totals also exposes historical-SYP sums.
"""
from __future__ import annotations

import pytest

from nano_offline.app_context import AppContext
from nano_offline.core import currency
from nano_offline.services.invoice_service import InvoiceLineInput


def _ctx(tmp_path) -> AppContext:
    ctx = AppContext.create(tmp_path / "nano.db")
    ctx.auth.create_initial_admin("admin", "المدير", "StrongPass1")
    ctx.auth.login("admin", "StrongPass1")
    return ctx


def _item(ctx: AppContext) -> tuple[int, int]:
    unit = ctx.definitions.create_unit("قطعة", "ق")
    item = ctx.items.create(
        name="مادة", purchase_price=5, selling_price=10, quantity=1000, base_unit_id=unit
    )
    return int(item), int(unit)


def _sale(ctx: AppContext, item: int, unit: int, customer: int, total: float) -> int:
    return ctx.invoices.create_invoice(
        invoice_type="sale",
        customer_id=customer,
        paid_amount=0,
        lines=[InvoiceLineInput(description="x", item_id=item, quantity=1, unit_price=total, unit_id=unit)],
    )


def test_ledger_postings_keep_their_historical_rate(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.settings.set(currency.DISPLAY_CURRENCY_KEY, currency.DISPLAY_CURRENCY_SYP)
    ctx.settings.set(currency.EXCHANGE_RATE_KEY, "1000")
    item, unit = _item(ctx)
    customer = ctx.customers.create("عميل")

    inv1 = _sale(ctx, item, unit, customer, 10)
    with ctx.db.connect() as conn:
        r1 = conn.execute(
            "SELECT display_rate FROM ledger_entries WHERE source_type='invoice' AND source_id=?",
            (inv1,),
        ).fetchone()
    assert float(r1["display_rate"]) == 1000.0

    ctx.settings.set(currency.EXCHANGE_RATE_KEY, "2000")
    inv2 = _sale(ctx, item, unit, customer, 10)
    with ctx.db.connect() as conn:
        old = conn.execute(
            "SELECT display_rate FROM ledger_entries WHERE source_type='invoice' AND source_id=?",
            (inv1,),
        ).fetchone()
        new = conn.execute(
            "SELECT display_rate FROM ledger_entries WHERE source_type='invoice' AND source_id=?",
            (inv2,),
        ).fetchone()
    assert float(old["display_rate"]) == 1000.0  # not revalued
    assert float(new["display_rate"]) == 2000.0


def test_invoice_totals_expose_historical_syp(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.settings.set(currency.DISPLAY_CURRENCY_KEY, currency.DISPLAY_CURRENCY_SYP)
    ctx.settings.set(currency.EXCHANGE_RATE_KEY, "1000")
    item, unit = _item(ctx)
    customer = ctx.customers.create("عميل")

    _sale(ctx, item, unit, customer, 10)  # 10 USD @1000 = 10000 SYP
    ctx.settings.set(currency.EXCHANGE_RATE_KEY, "2000")
    _sale(ctx, item, unit, customer, 10)  # 10 USD @2000 = 20000 SYP

    totals = ctx.invoices.invoice_totals("sale")
    assert totals["sales_sum"] == pytest.approx(20.0)  # stored USD
    assert totals["sales_sum_syp"] == pytest.approx(30000.0)  # historical SYP