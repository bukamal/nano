"""Pure POS helpers: cart identity, line price, totals and line inputs.

Extracted from ``views/pos_view.py`` (flet-free).
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

from nano_offline.services.invoice_service import InvoiceLineInput


def cart_key(item: dict, unit_id: int | None):
    """Stable cart identity for one item *and* selling unit.

    Base-unit lines keep the plain ``item_id`` key; other units get a tuple.
    """
    item_id = int(item["id"])
    if unit_id is None:
        return item_id
    base_unit_id = item.get("base_unit_id")
    if base_unit_id is not None and int(unit_id) == int(base_unit_id):
        return item_id
    return (item_id, int(unit_id))


def cart_line_price(row: dict) -> float:
    """Stored-USD price for one *selected unit* of a cart line (discount applied)."""
    price = row.get("unit_price")
    if price is not None:
        base = float(price)
    else:
        item = row.get("item") or {}
        factor = float(row.get("factor") or 1)
        base = float(item.get("selling_price") or 0) * factor
    pct = float(row.get("discount_pct") or 0)
    if pct:
        base *= max(0.0, 1.0 - min(100.0, pct) / 100.0)
    return base


def cart_total(rows: Iterable[dict]) -> float:
    return sum(cart_line_price(row) * float(row["qty"]) for row in rows)


def cart_rows(cart: dict, order: Iterable) -> list[dict]:
    return [cart[key] for key in order if key in cart]


def cart_line_inputs(rows: Iterable[dict]) -> list[InvoiceLineInput]:
    return [
        InvoiceLineInput(
            description=str(row["item"]["name"]),
            item_id=int(row["item"]["id"]),
            quantity=float(row["qty"]),
            unit_price=cart_line_price(row),
            unit_id=row.get("unit_id"),
            conversion_factor=float(row.get("factor") or 1),
        )
        for row in rows
    ]


def discount_notes(rows: Iterable[dict], *, qty_fmt: Callable[[float], str]) -> str | None:
    lines = [
        f"{r['item']['name']} {qty_fmt(r.get('discount_pct') or 0)}%"
        for r in rows
        if float(r.get("discount_pct") or 0) > 0
    ]
    return ("خصومات — " + "، ".join(lines[:8])) if lines else None


__all__ = [
    "cart_key",
    "cart_line_price",
    "cart_total",
    "cart_rows",
    "cart_line_inputs",
    "discount_notes",
]