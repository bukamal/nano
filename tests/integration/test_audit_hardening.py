"""Regression tests for the audit-hardening batch:

- F05 editing an invoice's initial payment may not push paid past the total
  (the incremental rebuild must enforce the full rebuild's invariant).
- F06 changing an invoice's party while a voucher of the old party is allocated
  is rejected, so balances can't diverge.
- F07 bulk price scaling must keep its precision (no zeroing tiny SYP prices).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from nano_offline.app_context import AppContext
from nano_offline.core import currency
from nano_offline.core.fsutil import tempdir
from nano_offline.services.invoice_service import InvoiceLineInput


def _ctx(td: str) -> AppContext:
    ctx = AppContext.create(Path(td) / "nano.db")
    ctx.auth.create_initial_admin("admin", "المدير", "StrongPass1")
    ctx.auth.login("admin", "StrongPass1")
    ctx.settings.set(currency.EXCHANGE_RATE_KEY, "1000")
    ctx.settings.set(currency.DISPLAY_CURRENCY_KEY, currency.DISPLAY_CURRENCY_SYP)
    return ctx


def _item(ctx: AppContext):
    unit = ctx.definitions.create_unit("قطعة", "ق")
    item = ctx.items.create(
        name="مادة", purchase_price=10.0, selling_price=15.0,
        quantity=1000, base_unit_id=unit, barcode="AH-1",
    )
    return unit, item


def _line(item, unit, qty=10, price=10.0):
    return InvoiceLineInput(description="x", item_id=item, quantity=qty, unit_price=price, unit_id=unit)


def test_f05_edit_initial_payment_cannot_exceed_total():
    with tempdir(prefix="nano_f05_") as td:
        ctx = _ctx(td)
        unit, item = _item(ctx)
        customer = ctx.customers.create("عميل")
        invoice_id = ctx.invoices.create_invoice(
            invoice_type="sale", customer_id=customer, paid_amount=20,
            lines=[_line(item, unit, qty=10, price=10.0)],  # total 100
        )
        ctx.payments.create_voucher(
            voucher_type="receipt", amount=50, customer_id=customer,
            allocation_mode="manual", allocations={invoice_id: 50.0},
        )
        assert float(ctx.invoices.get_invoice(invoice_id)["paid_amount"]) == pytest.approx(70.0)

        # Raising the initial payment to 60 would make paid 110 > total 100.
        with pytest.raises(ValueError):
            ctx.invoices.update_invoice(
                invoice_id, invoice_type="sale", customer_id=customer, paid_amount=60,
                lines=[_line(item, unit, qty=10, price=10.0)],
            )
        row = ctx.invoices.get_invoice(invoice_id)
        assert float(row["initial_paid_amount"]) == pytest.approx(20.0)
        assert float(row["paid_amount"]) == pytest.approx(70.0)
        assert float(row["remaining_amount"]) == pytest.approx(30.0)


def test_f06_changing_party_with_allocated_voucher_is_rejected():
    with tempdir(prefix="nano_f06_") as td:
        ctx = _ctx(td)
        unit, item = _item(ctx)
        a = ctx.customers.create("عميل أ")
        b = ctx.customers.create("عميل ب")
        invoice_id = ctx.invoices.create_invoice(
            invoice_type="sale", customer_id=a, paid_amount=0,
            lines=[_line(item, unit, qty=10, price=10.0)],  # total 100
        )
        ctx.payments.create_voucher(
            voucher_type="receipt", amount=50, customer_id=a,
            allocation_mode="manual", allocations={invoice_id: 50.0},
        )

        with pytest.raises(ValueError):
            ctx.invoices.update_invoice(
                invoice_id, invoice_type="sale", customer_id=b, paid_amount=0,
                lines=[_line(item, unit, qty=10, price=10.0)],
            )
        assert int(ctx.invoices.get_invoice(invoice_id)["customer_id"]) == a


def test_f07_bulk_price_scale_keeps_small_prices():
    with tempdir(prefix="nano_f07_") as td:
        ctx = _ctx(td)
        ctx.settings.set(currency.EXCHANGE_RATE_KEY, "13500")
        unit = ctx.definitions.create_unit("قطعة", "ق")
        # A 50 SYP price is ~0.0037 USD; +10% must stay ~55 SYP, not round to 0.
        item = ctx.items.create(
            name="س", purchase_price=0.001, selling_price=50 / 13500,
            quantity=0, base_unit_id=unit, barcode="F7-1",
        )
        ctx.items.bulk_scale_selling_price([item], 10, up=True)
        stored = float(ctx.items.get(item)["selling_price"])
        assert stored > 0
        displayed = stored * currency.get_effective_rate(ctx.settings)
        assert displayed == pytest.approx(55.0, abs=0.5)

def test_f05_fractional_over_allocation_rejected():
    """A sub-cent overflow (paid 100.004 > total 100) is rejected on the
    incremental edit path, not forgiven by cent rounding."""
    with tempdir(prefix="nano_f05f_") as td:
        ctx = _ctx(td)
        unit, item = _item(ctx)
        customer = ctx.customers.create("عميل")
        invoice_id = ctx.invoices.create_invoice(
            invoice_type="sale", customer_id=customer, paid_amount=20,
            lines=[_line(item, unit, qty=10, price=10.0)],  # total 100
        )
        ctx.payments.create_voucher(
            voucher_type="receipt", amount=50, customer_id=customer,
            allocation_mode="manual", allocations={invoice_id: 50.0},
        )
        with pytest.raises(ValueError):
            ctx.invoices.update_invoice(
                invoice_id, invoice_type="sale", customer_id=customer, paid_amount=50.004,
                lines=[_line(item, unit, qty=10, price=10.0)],
            )
        row = ctx.invoices.get_invoice(invoice_id)
        assert float(row["paid_amount"]) <= float(row["total"]) + 1e-9
        assert float(row["initial_paid_amount"]) == pytest.approx(20.0)


def test_f05_strict_guard_survives_settings_reset():
    """The strict guard is not a deletable setting: even after wiping the
    settings table (reset settings) a sub-cent overflow is still rejected."""
    with tempdir(prefix="nano_f05r_") as td:
        ctx = _ctx(td)
        with ctx.db.transaction() as conn:
            conn.execute("DELETE FROM settings")
        unit, item = _item(ctx)
        customer = ctx.customers.create("عميل")
        invoice_id = ctx.invoices.create_invoice(
            invoice_type="sale", customer_id=customer, paid_amount=20,
            lines=[_line(item, unit, qty=10, price=10.0)],
        )
        ctx.payments.create_voucher(
            voucher_type="receipt", amount=50, customer_id=customer,
            allocation_mode="manual", allocations={invoice_id: 50.0},
        )
        with pytest.raises(ValueError):
            ctx.invoices.update_invoice(
                invoice_id, invoice_type="sale", customer_id=customer, paid_amount=50.004,
                lines=[_line(item, unit, qty=10, price=10.0)],
            )


def test_f05_editor_later_allocation_uses_invoice_rate():
    """The editor subtracts later allocations converted to the invoice's own
    display rate (USD passes through), not raw USD."""
    from nano_offline.core import currency

    existing = {"invoice_exchange_rate": 13500, "invoice_currency_code": "SYP"}
    syp = {currency.DISPLAY_CURRENCY_KEY: "SYP", currency.EXCHANGE_RATE_KEY: "13500"}
    usd = {currency.DISPLAY_CURRENCY_KEY: "USD", currency.EXCHANGE_RATE_KEY: "13500"}
    assert currency.row_display_value(existing, 50.0, syp) == pytest.approx(50 * 13500)
    assert currency.row_display_value(existing, 50.0, usd) == pytest.approx(50.0)


def test_f05_strict_validator_catches_over_allocation_after_full_rebuild():
    """The strict per-invoice validator (run after an edit even when the full
    rebuild path was taken) rejects a sub-cent over-allocation."""
    from nano_offline.services.accounting_rebuilder import AccountingRebuilder

    with tempdir(prefix="nano_f05v_") as td:
        ctx = _ctx(td)
        unit, item = _item(ctx)
        customer = ctx.customers.create("عميل")
        invoice_id = ctx.invoices.create_invoice(
            invoice_type="sale", customer_id=customer, paid_amount=20,
            lines=[_line(item, unit, qty=10, price=10.0)],  # total 100
        )
        ctx.payments.create_voucher(
            voucher_type="receipt", amount=50, customer_id=customer,
            allocation_mode="manual", allocations={invoice_id: 50.0},
        )
        with ctx.db.transaction() as conn:
            conn.execute(
                "UPDATE payment_allocations SET amount=? WHERE invoice_id=? AND amount=?",
                (80.004, invoice_id, 50.0),
            )
            with pytest.raises(ValueError):
                AccountingRebuilder.validate_invoice_allocations(conn, invoice_id)
