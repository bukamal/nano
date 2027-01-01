"""Expense vouchers can be assigned to a category (create/edit) and categories
can be created from the expense form."""
from __future__ import annotations

from nano_offline.app_context import AppContext


def test_expense_category_create_assign_and_update(tmp_path):
    ctx = AppContext.create(tmp_path / "nano.db")
    transport = ctx.expenses.create_category("نقل")
    power = ctx.expenses.create_category("كهرباء")
    names = {c["name"] for c in ctx.expenses.list_categories()}
    assert {"نقل", "كهرباء"} <= names

    eid = ctx.expenses.create_expense(
        amount=10.0, description="أجرة", expense_date="2026-01-01", category_id=transport,
    )
    row = ctx.expenses.get_expense(eid)
    assert int(row["category_id"]) == int(transport)
    assert row["category"] == "نقل"

    ctx.expenses.update_expense(
        eid, amount=10.0, description="أجرة", expense_date="2026-01-01", category_id=power,
    )
    row2 = ctx.expenses.get_expense(eid)
    assert int(row2["category_id"]) == int(power)
    assert row2["category"] == "كهرباء"

    ctx.expenses.update_expense(
        eid, amount=10.0, description="أجرة", expense_date="2026-01-01", category_id=None,
    )
    row3 = ctx.expenses.get_expense(eid)
    assert not row3["category_id"]
