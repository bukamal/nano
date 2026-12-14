"""End-to-end: receipt/payment vouchers, invoice payments, party opening
balances, and cash-box balances across the stored vs displayed currency.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import invariants  # noqa: E402

from nano_offline.app_context import AppContext  # noqa: E402
from nano_offline.core import currency  # noqa: E402
from nano_offline.services.invoice_service import InvoiceLineInput  # noqa: E402


def _ctx(tmp_path) -> AppContext:
    ctx = AppContext.create(tmp_path / "nano.db")
    ctx.auth.create_initial_admin("admin", "المدير", "StrongPass1")
    ctx.auth.login("admin", "StrongPass1")
    return ctx


def _item(ctx: AppContext) -> tuple[int, int]:
    units = ctx.definitions.list_units()
    unit = int(units[0]["id"]) if units else ctx.definitions.create_unit("قطعة", "ق")
    existing = next((r for r in ctx.items.list() if r["name"] == "مادة"), None)
    if existing is not None:
        return int(existing["id"]), unit
    item = ctx.items.create(
        name="مادة", purchase_price=1.0, selling_price=1.0, quantity=1000.0, base_unit_id=unit
    )
    return int(item), unit


def _invoice(ctx: AppContext, *, invoice_type: str, total: float, party_id: int, date: str | None = None) -> int:
    item, unit = _item(ctx)
    kwargs = {"customer_id": party_id} if invoice_type == "sale" else {"supplier_id": party_id}
    return ctx.invoices.create_invoice(
        invoice_type=invoice_type,
        paid_amount=0,
        invoice_date=date,
        lines=[InvoiceLineInput(description="x", item_id=item, quantity=total, unit_price=1.0, unit_id=unit)],
        **kwargs,
    )


def _payment_cashbox(ctx: AppContext, voucher_id: int) -> int | None:
    with ctx.db.connect() as conn:
        row = conn.execute(
            "SELECT cashbox_id FROM payments WHERE source_type='voucher' AND source_id=?",
            (voucher_id,),
        ).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else None


def test_receipt_and_payment_vouchers_allocate_update_balances_and_tag_box(tmp_path):
    ctx = _ctx(tmp_path)
    box = ctx.cashboxes.default_box_id()
    customer = ctx.customers.create("عميل")
    supplier = ctx.suppliers.create("مورد")
    sale = _invoice(ctx, invoice_type="sale", total=100.0, party_id=customer)
    purchase = _invoice(ctx, invoice_type="purchase", total=70.0, party_id=supplier)

    assert ctx.customers.get(customer)["balance"] == pytest.approx(100.0)
    assert ctx.suppliers.get(supplier)["balance"] == pytest.approx(70.0)

    receipt = ctx.payments.create_voucher(
        voucher_type="receipt", amount=40.0, customer_id=customer,
        allocations={sale: 40.0}, cashbox_id=box,
    )
    sale_row = ctx.invoices.get_invoice(sale)
    assert sale_row["paid_amount"] == pytest.approx(40.0)
    assert sale_row["remaining_amount"] == pytest.approx(60.0)
    assert ctx.customers.get(customer)["balance"] == pytest.approx(60.0)
    assert ctx.cashboxes.box_balance(box) == pytest.approx(40.0)
    assert _payment_cashbox(ctx, receipt) == box
    voucher = ctx.payments.get_voucher(receipt)
    assert voucher["allocated_amount"] == pytest.approx(40.0)
    assert voucher["unallocated_amount"] == pytest.approx(0.0)

    payment = ctx.payments.create_voucher(
        voucher_type="payment", amount=30.0, supplier_id=supplier,
        allocations={purchase: 30.0}, cashbox_id=box,
    )
    purchase_row = ctx.invoices.get_invoice(purchase)
    assert purchase_row["paid_amount"] == pytest.approx(30.0)
    assert purchase_row["remaining_amount"] == pytest.approx(40.0)
    assert ctx.suppliers.get(supplier)["balance"] == pytest.approx(40.0)
    assert ctx.cashboxes.box_balance(box) == pytest.approx(10.0)  # 40 in - 30 out
    assert _payment_cashbox(ctx, payment) == box

    mv = ctx.reports.cash_movement()
    assert mv["receipts"] == pytest.approx(40.0)
    assert mv["payments"] == pytest.approx(30.0)
    assert mv["net_movement"] == pytest.approx(10.0)
    assert ctx.reports.cash_movement(cashbox_id=box)["closing_balance"] == pytest.approx(10.0)

    invariants.assert_all(ctx)
    invariants.assert_rebuild_idempotent(ctx)


def test_invoice_partial_payments_sale_and_purchase(tmp_path):
    ctx = _ctx(tmp_path)
    box = ctx.cashboxes.default_box_id()
    customer = ctx.customers.create("عميل")
    supplier = ctx.suppliers.create("مورد")
    sale = _invoice(ctx, invoice_type="sale", total=50.0, party_id=customer)
    purchase = _invoice(ctx, invoice_type="purchase", total=80.0, party_id=supplier)

    ctx.payments.register_invoice_payment(sale, 20.0, cashbox_id=box)
    ctx.payments.register_invoice_payment(purchase, 35.0, cashbox_id=box)

    sale_row = ctx.invoices.get_invoice(sale)
    purchase_row = ctx.invoices.get_invoice(purchase)
    assert sale_row["paid_amount"] == pytest.approx(20.0)
    assert sale_row["remaining_amount"] == pytest.approx(30.0)
    assert purchase_row["paid_amount"] == pytest.approx(35.0)
    assert purchase_row["remaining_amount"] == pytest.approx(45.0)

    assert ctx.customers.get(customer)["balance"] == pytest.approx(30.0)
    assert ctx.suppliers.get(supplier)["balance"] == pytest.approx(45.0)
    # 20 received - 35 paid = -15 in the box.
    assert ctx.cashboxes.box_balance(box) == pytest.approx(-15.0)

    invariants.assert_all(ctx)
    invariants.assert_rebuild_idempotent(ctx)


def test_party_opening_balances_settle_through_vouchers(tmp_path):
    ctx = _ctx(tmp_path)
    box = ctx.cashboxes.default_box_id()
    customer = ctx.customers.create("مدين", opening_balance=120.0, opening_balance_date="2026-01-01")
    supplier = ctx.suppliers.create("دائن", opening_balance=80.0)
    assert ctx.customers.get(customer)["balance"] == pytest.approx(120.0)
    assert ctx.suppliers.get(supplier)["balance"] == pytest.approx(80.0)

    # Unallocated vouchers settle the opening balance directly (no invoice).
    ctx.payments.create_voucher(voucher_type="receipt", amount=20.0, customer_id=customer, cashbox_id=box)
    ctx.payments.create_voucher(voucher_type="payment", amount=30.0, supplier_id=supplier, cashbox_id=box)

    assert ctx.customers.get(customer)["balance"] == pytest.approx(100.0)
    assert ctx.suppliers.get(supplier)["balance"] == pytest.approx(50.0)
    assert ctx.cashboxes.box_balance(box) == pytest.approx(-10.0)  # 20 - 30

    invariants.assert_all(ctx)
    invariants.assert_rebuild_idempotent(ctx)


def test_cashbox_opening_and_transfer_are_in_stored_currency(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.settings.set(currency.EXCHANGE_RATE_KEY, "13500")
    ctx.settings.set(currency.DISPLAY_CURRENCY_KEY, "SYP")

    stored = currency.parse_display_input("13500", ctx.settings)
    assert stored == pytest.approx(1.0)

    box_a = ctx.cashboxes.create_box("A", opening_balance=stored)
    box_b = ctx.cashboxes.create_box("B")
    assert ctx.cashboxes.opening_balance(box_a) == pytest.approx(1.0)
    assert ctx.cashboxes.box_balance(box_a) == pytest.approx(1.0)
    # The displayed figure is the originally typed SYP value.
    assert currency.to_input_text(ctx.cashboxes.opening_balance(box_a), ctx.settings) == "13500"

    half = currency.parse_display_input("6750", ctx.settings)
    assert half == pytest.approx(0.5)
    ctx.cashboxes.transfer(box_a, box_b, half)
    assert ctx.cashboxes.box_balance(box_a) == pytest.approx(0.5)
    assert ctx.cashboxes.box_balance(box_b) == pytest.approx(0.5)
    assert ctx.cashboxes.total_balance() == pytest.approx(1.0)  # preserved
    assert currency.to_input_text(ctx.cashboxes.box_balance(box_a), ctx.settings) == "6750"

    # Switching the display currency must not change the stored balances.
    ctx.settings.set(currency.DISPLAY_CURRENCY_KEY, "USD")
    assert ctx.cashboxes.box_balance(box_a) == pytest.approx(0.5)
    assert currency.to_input_text(ctx.cashboxes.box_balance(box_a), ctx.settings) == "0.50"

    invariants.assert_all(ctx)
    invariants.assert_rebuild_idempotent(ctx)


def test_voucher_amount_stored_usd_but_recorded_in_box(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.settings.set(currency.EXCHANGE_RATE_KEY, "13500")
    ctx.settings.set(currency.DISPLAY_CURRENCY_KEY, "SYP")
    box = ctx.cashboxes.default_box_id()
    customer = ctx.customers.create("عميل")

    amount = currency.parse_display_input("27000", ctx.settings)  # 2.0 stored
    ctx.payments.create_voucher(voucher_type="receipt", amount=amount, customer_id=customer, cashbox_id=box)

    assert ctx.cashboxes.box_balance(box) == pytest.approx(2.0)
    assert currency.to_input_text(ctx.cashboxes.box_balance(box), ctx.settings) == "27000"
    assert ctx.customers.get(customer)["balance"] == pytest.approx(-2.0)  # paid ahead

    invariants.assert_all(ctx)
    invariants.assert_rebuild_idempotent(ctx)

def test_party_balance_updates_immediately_after_voucher(tmp_path):
    ctx = _ctx(tmp_path)
    customer = ctx.customers.create("عميل")
    supplier = ctx.suppliers.create("مورد")
    _invoice(ctx, invoice_type="sale", total=40.0, party_id=customer)
    _invoice(ctx, invoice_type="purchase", total=25.0, party_id=supplier)

    ctx.payments.create_voucher(voucher_type="receipt", amount=10.0, customer_id=customer)
    ctx.payments.create_voucher(voucher_type="payment", amount=5.0, supplier_id=supplier)

    # Both the single-row get() (used by detail views) and list() (used by the
    # parties screen grid) see the new balance right away.
    assert ctx.customers.get(customer)["balance"] == pytest.approx(30.0)
    assert ctx.suppliers.get(supplier)["balance"] == pytest.approx(20.0)
    assert next(r for r in ctx.customers.list() if r["id"] == customer)["balance"] == pytest.approx(30.0)
    assert next(r for r in ctx.suppliers.list() if r["id"] == supplier)["balance"] == pytest.approx(20.0)

    invariants.assert_all(ctx)


def test_transfers_do_not_inflate_receipts_or_payments(tmp_path):
    ctx = _ctx(tmp_path)
    a = ctx.cashboxes.default_box_id()
    b = ctx.cashboxes.create_box("B")
    for _ in range(3):
        ctx.cashboxes.transfer(a, b, 10.0, transfer_date="2026-05-01")
        ctx.cashboxes.transfer(b, a, 10.0, transfer_date="2026-05-01")

    mv = ctx.reports.cash_movement(date_from="2026-05-01", date_to="2026-05-01")
    assert mv["receipts"] == pytest.approx(0.0)
    assert mv["payments"] == pytest.approx(0.0)
    assert mv["closing_balance"] == pytest.approx(0.0)

    per_box = ctx.reports.cash_movement(
        date_from="2026-05-01", date_to="2026-05-01", cashbox_id=a
    )
    assert per_box["receipts"] == pytest.approx(0.0)
    assert per_box["payments"] == pytest.approx(0.0)
    assert per_box["closing_balance"] == pytest.approx(0.0)

    invariants.assert_all(ctx)


def test_vouchers_filter_by_cashbox(tmp_path):
    ctx = _ctx(tmp_path)
    a = ctx.cashboxes.default_box_id()
    b = ctx.cashboxes.create_box("B")
    customer = ctx.customers.create("عميل")
    v1 = ctx.payments.create_voucher(voucher_type="receipt", amount=10.0, customer_id=customer, cashbox_id=a)
    v2 = ctx.payments.create_voucher(voucher_type="receipt", amount=5.0, customer_id=customer, cashbox_id=b)

    ids_a = [int(v["id"]) for v in ctx.payments.list_vouchers(cashbox_id=a)]
    ids_b = [int(v["id"]) for v in ctx.payments.list_vouchers(cashbox_id=b)]
    assert v1 in ids_a and v1 not in ids_b
    assert v2 in ids_b and v2 not in ids_a
