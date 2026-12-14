"""Party balance / statement follow the LIVE exchange rate (not a snapshot).

Decision (ب): the invoice keeps its own rate for total/paid (printed doc), but
the *remaining* -- the party balance and the statement running/closing balance --
is a live USD debt, so it is shown at today's rate and revalues when the rate
changes. The opening balance is part of that live balance, so it revalues too,
and suppliers show a positive payable.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from nano_offline.app_context import AppContext
from nano_offline.core import currency
from nano_offline.core.fsutil import tempdir
from nano_offline.services.invoice_service import InvoiceLineInput


def _ctx(tmp: str) -> AppContext:
    ctx = AppContext.create(Path(tmp) / "nano.db")
    ctx.auth.create_initial_admin("admin", "المدير", "StrongPass1")
    ctx.auth.login("admin", "StrongPass1")
    ctx.settings.set(currency.EXCHANGE_RATE_KEY, "1000")
    ctx.settings.set(currency.DISPLAY_CURRENCY_KEY, currency.DISPLAY_CURRENCY_SYP)
    return ctx


def _item(ctx):
    unit = ctx.definitions.create_unit("قطعة", "ق")
    return ctx.items.create(
        name="مادة", purchase_price=10.0, selling_price=15.0,
        quantity=100, base_unit_id=unit, barcode="LIVE-1",
    )


def test_party_balance_and_statement_revalue_with_rate():
    with tempdir(prefix="nano_live_rate_") as td:
        ctx = _ctx(td)
        item = _item(ctx)
        customer = ctx.customers.create("عميل", opening_balance=5)   # 5$ @1000 = 5000
        supplier = ctx.suppliers.create("مورد", opening_balance=3)   # 3$ @1000 = 3000

        sale_id = ctx.invoices.create_invoice(
            invoice_type="sale", customer_id=customer,
            lines=[InvoiceLineInput(description="x", item_id=item, quantity=2, unit_price=15.0)],
            paid_amount=4.0,
        )
        ctx.invoices.create_invoice(
            invoice_type="purchase", supplier_id=supplier,
            lines=[InvoiceLineInput(description="x", item_id=item, quantity=5, unit_price=10.0)],
        )

        # At rate 1000: customer 5 + 30 - 4 = 31$; supplier 3 + 50 = 53$ (payable +).
        assert ctx.customers.display_balances()[customer] == pytest.approx(31 * 1000)
        assert ctx.suppliers.display_balances()[supplier] == pytest.approx(53 * 1000)

        st = ctx.statements.party_statement("customer", customer)
        assert st["opening_balance_display"] == pytest.approx(5 * 1000)
        assert st["closing_balance_display"] == pytest.approx(31 * 1000)

        # Change the rate: everything that is a *balance* revalues.
        ctx.settings.set(currency.EXCHANGE_RATE_KEY, "2000")
        assert ctx.customers.display_balances()[customer] == pytest.approx(31 * 2000)
        assert ctx.suppliers.display_balances()[supplier] == pytest.approx(53 * 2000)

        st2 = ctx.statements.party_statement("customer", customer)
        assert st2["opening_balance_display"] == pytest.approx(5 * 2000)
        assert st2["closing_balance_display"] == pytest.approx(31 * 2000)
        # ...but the invoice's own total keeps its snapshot (printed at 1000).
        assert float(ctx.invoices.get_invoice(sale_id)["invoice_exchange_rate"]) == 1000.0


def test_aging_buckets_and_collection_totals_revalue_with_rate():
    """Aging bucket cards + collection/overdue KPIs are sums of open-invoice
    *remaining* (a live USD debt) -> they must track today's rate, matching the
    live remaining column in those reports."""
    with tempdir(prefix="nano_live_aging_") as td:
        ctx = _ctx(td)
        item = _item(ctx)
        customer = ctx.customers.create("عميل")
        ctx.invoices.create_invoice(
            invoice_type="sale", customer_id=customer,
            lines=[InvoiceLineInput(description="x", item_id=item, quantity=2, unit_price=15.0)],
            paid_amount=4.0,  # total 30, paid 4 -> remaining 26$
        )

        aging = ctx.reports.aging_summary("customer")
        assert sum(aging["buckets_display"].values()) == pytest.approx(26 * 1000)
        coll = ctx.reports.collection_priorities()
        assert coll["total_outstanding_display"] == pytest.approx(26 * 1000)

        ctx.settings.set(currency.EXCHANGE_RATE_KEY, "2000")
        aging2 = ctx.reports.aging_summary("customer")
        assert sum(aging2["buckets_display"].values()) == pytest.approx(26 * 2000)
        coll2 = ctx.reports.collection_priorities()
        assert coll2["total_outstanding_display"] == pytest.approx(26 * 2000)


def test_invoice_payment_uses_current_rate_not_snapshot():
    """The per-invoice payment sheet shows/parses at the CURRENT rate (like the
    list/detail); parsing at the invoice snapshot over-allocates and the guard
    rejects it (surfaced as "المبلغ الموزع ... يتجاوز المتبقي")."""
    with tempdir(prefix="nano_pay_rate_") as td:
        ctx = _ctx(td)
        item = _item(ctx)
        customer = ctx.customers.create("عميل")
        invoice_id = ctx.invoices.create_invoice(
            invoice_type="sale", customer_id=customer,
            lines=[InvoiceLineInput(description="x", item_id=item, quantity=2, unit_price=15.0)],
            paid_amount=4.0,  # total 30, paid 4 -> remaining 26$ @1000
        )
        ctx.settings.set(currency.EXCHANGE_RATE_KEY, "2000")  # rate doubles

        # The sheet default (current rate) parses back to the true remaining.
        syp_now = currency.to_input_text(26.0, ctx.settings)
        assert currency.parse_display_input(syp_now, ctx.settings) == pytest.approx(26.0)

        # The old bug: parsing that SYP amount at the invoice snapshot (1000)
        # yields 52$ > 26$ -> over-allocation, rejected by the guard.
        snapshot = currency.invoice_settings(ctx.invoices.get_invoice(invoice_id), ctx.settings)
        usd_bad = currency.parse_display_input(syp_now, snapshot)
        assert usd_bad == pytest.approx(52.0)
        with pytest.raises(ValueError, match="يتجاوز"):
            ctx.payments.register_invoice_payment(invoice_id, usd_bad)

        # The correct (current-rate) amount fully settles the invoice.
        ctx.payments.register_invoice_payment(
            invoice_id, currency.parse_display_input(syp_now, ctx.settings)
        )
        assert ctx.invoices.get_invoice(invoice_id)["remaining_amount"] == pytest.approx(0.0)