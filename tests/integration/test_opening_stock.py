from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from nano_offline.app_context import AppContext


def _ctx(tmp: str) -> AppContext:
    return AppContext.create(Path(tmp) / "nano.db")


def test_opening_candidates_and_capital_invoice():
    with TemporaryDirectory() as td:
        ctx = _ctx(td)
        unit = ctx.definitions.create_unit("قطعة", "ق")
        a = ctx.items.create(name="مادة أ", purchase_price=0, selling_price=0, quantity=0, base_unit_id=unit)
        b = ctx.items.create(name="مادة ب", purchase_price=0, selling_price=0, quantity=0, base_unit_id=unit)
        c = ctx.items.create(name="مادة ج", purchase_price=5, selling_price=8, quantity=3, base_unit_id=unit)

        ids = {int(r["id"]) for r in ctx.items.list_opening_candidates()}
        assert a in ids and b in ids and c not in ids
        assert ctx.items.count_opening_candidates() >= 2

        ctx.items.set_opening_stock(a, 10, 4.0)
        ctx.items.set_opening_stock(b, 5, 2.0)
        invoice_id = ctx.invoices.convert_opening_balances(item_ids=[a, b], capital=True)
        assert invoice_id

        with ctx.db.connect() as conn:
            inv = conn.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
            notes = str(inv["notes"])
            assert "__opening_balance__" in notes and "__opening_capital__" in notes
            lines = conn.execute(
                "SELECT COUNT(*) AS c FROM invoice_lines WHERE invoice_id=?", (invoice_id,)
            ).fetchone()["c"]
            assert lines == 2
            codes = {
                r["account_code"]
                for r in conn.execute(
                    "SELECT account_code FROM ledger_entries WHERE source_type='invoice' AND source_id=?",
                    (invoice_id,),
                ).fetchall()
            }
            assert "INVENTORY" in codes and "OPENING_EQUITY" in codes
            assert "PURCHASES" not in codes and "AP" not in codes
            qty_a = float(conn.execute("SELECT quantity FROM items WHERE id=?", (a,)).fetchone()["quantity"])
            assert abs(qty_a - 10) < 1e-6


def test_set_opening_stock_rejects_stock_and_used_items():
    with TemporaryDirectory() as td:
        ctx = _ctx(td)
        unit = ctx.definitions.create_unit("قطعة", "ق")
        stocked = ctx.items.create(name="بها رصيد", purchase_price=5, selling_price=8, quantity=3, base_unit_id=unit)
        with pytest.raises(ValueError):
            ctx.items.set_opening_stock(stocked, 1, 1)

def test_balance_sheet_reflects_capital_opening_and_balances():
    with TemporaryDirectory() as td:
        ctx = _ctx(td)
        unit = ctx.definitions.create_unit("قطعة", "ق")
        item = ctx.items.create(name="مادة رأسمالية", purchase_price=0, selling_price=0, quantity=0, base_unit_id=unit)
        ctx.items.set_opening_stock(item, 10, 4.0)
        ctx.invoices.convert_opening_balances(item_ids=[item], capital=True)

        bs = ctx.reports.balance_sheet()
        assert abs(bs["assets_total"] - 40.0) < 1e-6
        assert abs(bs["equity_total"] - 40.0) < 1e-6
        assert abs(bs["liabilities_total"]) < 1e-6
        assert bs["balanced"] is True
        assert any("المخزون" in r["label"] for r in bs["assets"])
        assert any("رأس المال" in r["label"] for r in bs["equity"])
