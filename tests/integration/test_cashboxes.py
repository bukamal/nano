from pathlib import Path
from tempfile import TemporaryDirectory

from nano_offline.app_context import AppContext


def _ctx(td: str) -> AppContext:
    return AppContext.create(Path(td) / "nano.db")


def test_default_box_and_opening_transfer_balances():
    with TemporaryDirectory() as td:
        ctx = _ctx(td)
        boxes = ctx.cashboxes.list_boxes()
        assert boxes and any(b["is_default"] for b in boxes)
        default_id = ctx.cashboxes.default_box_id()

        box2 = ctx.cashboxes.create_box("صندوق الفرع", opening_balance=100)
        assert abs(ctx.cashboxes.box_balance(box2) - 100) < 1e-6
        assert abs(ctx.cashboxes.total_balance() - 100) < 1e-6

        ctx.cashboxes.transfer(default_id, box2, 30)
        assert abs(ctx.cashboxes.box_balance(default_id) + 30) < 1e-6
        assert abs(ctx.cashboxes.box_balance(box2) - 130) < 1e-6
        assert abs(ctx.cashboxes.total_balance() - 100) < 1e-6

        result = ctx.cashboxes.reconcile(box2, 120)
        assert abs(result["variance"] + 10) < 1e-6  # short by 10
        assert abs(ctx.cashboxes.box_balance(box2) - 120) < 1e-6


def test_voucher_payment_is_tagged_to_its_box():
    with TemporaryDirectory() as td:
        ctx = _ctx(td)
        box2 = ctx.cashboxes.create_box("كاشير 2")
        customer = ctx.customers.create("عميل نقدي")
        # A receipt voucher assigned to box 2 must move box 2's balance only.
        ctx.payments.create_voucher(
            voucher_type="receipt", amount=50, customer_id=customer, cashbox_id=box2,
        )
        assert abs(ctx.cashboxes.box_balance(box2) - 50) < 1e-6
        assert abs(ctx.cashboxes.box_balance(ctx.cashboxes.default_box_id())) < 1e-6

def test_invoice_initial_payment_uses_chosen_box():
    from nano_offline.services.invoice_service import InvoiceLineInput

    with TemporaryDirectory() as td:
        ctx = _ctx(td)
        unit = ctx.definitions.create_unit("قطعة", "ق")
        item = ctx.items.create(name="مادة", purchase_price=5, selling_price=10, quantity=10, base_unit_id=unit)
        customer = ctx.customers.create("عميل")
        box2 = ctx.cashboxes.create_box("كاشير 2")
        ctx.invoices.create_invoice(
            invoice_type="sale", customer_id=customer, paid_amount=20, cashbox_id=box2,
            lines=[InvoiceLineInput(description="بيع", item_id=item, unit_id=unit, quantity=2, unit_price=10)],
        )
        assert abs(ctx.cashboxes.box_balance(box2) - 20) < 1e-6


def test_day_close_per_box_only_touches_that_box():
    with TemporaryDirectory() as td:
        ctx = _ctx(td)
        default_id = ctx.cashboxes.default_box_id()
        box2 = ctx.cashboxes.create_box("كاشير 2", opening_balance=100)
        res = ctx.cash_day_close.close_day(counted_cash=90, cashbox_id=box2)
        assert abs(float(res["variance"]) + 10) < 1e-6
        assert abs(ctx.cashboxes.box_balance(box2) - 90) < 1e-6
        assert abs(ctx.cashboxes.box_balance(default_id)) < 1e-6
        last = ctx.cash_day_close.last_close(cashbox_id=box2)
        assert last and last.get("cashbox_id") == box2


def test_opening_balance_roundtrips_display_currency():
    from nano_offline.core import currency

    with TemporaryDirectory() as td:
        ctx = _ctx(td)
        ctx.settings.set(currency.EXCHANGE_RATE_KEY, "13500")
        ctx.settings.set(currency.DISPLAY_CURRENCY_KEY, "SYP")
        stored = currency.parse_display_input("13500", ctx.settings)
        assert abs(stored - 1.0) < 1e-6
        box = ctx.cashboxes.create_box("فرع", opening_balance=stored)
        # Stored is USD; displayed back in SYP shows the same typed figure.
        assert abs(ctx.cashboxes.opening_balance(box) - 1.0) < 1e-6
        assert currency.to_input_text(ctx.cashboxes.opening_balance(box), ctx.settings) == "13500"


def test_cashbox_mutations_publish_change_event():
    from nano_offline.core import event_bus

    seen: list[str] = []
    unsub = event_bus.bus().subscribe(
        event_bus.CASHBOX_CHANGED, lambda _e, payload: seen.append(str(payload.get("action")))
    )
    try:
        with TemporaryDirectory() as td:
            ctx = _ctx(td)
            box = ctx.cashboxes.create_box("X")
            ctx.cashboxes.transfer(ctx.cashboxes.default_box_id(), box, 5.0)
            ctx.cashboxes.reconcile(box, 0.0)
    finally:
        unsub()
    assert "create" in seen
    assert "transfer" in seen
    assert event_bus.CASHBOX_CHANGED in event_bus.MUTATION_EVENTS
