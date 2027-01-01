"""Pure presentation logic for the items (materials) screen.

Extracted from ``views/items_view.py``: the bulk-entry summary and the money
cell (de)serialisation. No ``flet`` here (enforced by
``tests/unit/test_presenters_no_flet.py``).
"""
from __future__ import annotations

from typing import Any, Iterable


def bulk_stats(rows: Iterable[dict], *, type_default: str = "مخزون") -> dict:
    """Summary of the bulk add/edit grid: rows ready to save + qty/price totals."""
    rows = list(rows)
    ready = 0
    qty_total = 0.0
    buy_total = 0.0
    sell_total = 0.0
    for row in rows:
        if not str(row.get("name") or "").strip():
            continue
        ready += 1
        if str(row.get("item_type") or type_default) == "مخزون":
            qty_total += _num(row.get("quantity"))
        buy_total += _num(row.get("purchase_price"))
        sell_total += _num(row.get("selling_price"))
    return {"ready": ready, "total": len(rows), "qty": qty_total, "buy": buy_total, "sell": sell_total}


def edit_item_cell_text(col: Any, value, settings) -> str | None:
    """Text shown when editing a cell: money is edited in the DISPLAY currency."""
    if col.kind == "money":
        if value in (None, ""):
            return ""
        from nano_offline.core import currency

        return currency.to_input_text(value, settings)
    return None


def parse_item_cell(col: Any, text: str, settings):
    """Convert an edited cell back to storage (money is stored as USD)."""
    from nano_offline.core import currency

    if col.kind == "money":
        return currency.parse_display_input(text, settings)
    cleaned = (text or "").strip()
    if col.kind == "number":
        cleaned = cleaned.replace(",", "")
        return float(cleaned) if cleaned else 0.0
    return cleaned


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


__all__ = ["bulk_stats", "edit_item_cell_text", "parse_item_cell",
           "component_unit_options", "component_unit_factor"]

def component_unit_options(units_rows, unit_map) -> list[tuple[str, str]]:
    """Picker options (id, name) for a recipe component's units.

    ``items.units()`` rows are keyed by ``id`` (not ``unit_id``); ``unit_map``
    maps the unit id to its display name.
    """
    out: list[tuple[str, str]] = []
    for u in units_rows or []:
        uid = u.get("id") if u.get("id") is not None else u.get("unit_id")
        if uid in (None, ""):
            continue
        out.append((str(uid), unit_map.get(str(uid), str(uid))))
    return out


def component_unit_factor(units_rows, unit_id) -> float:
    """Conversion factor of ``unit_id`` among an item's unit rows (1 when the
    base unit or unknown)."""
    if unit_id in (None, ""):
        return 1.0
    for u in units_rows or []:
        uid = u.get("id") if u.get("id") is not None else u.get("unit_id")
        if uid is not None and str(uid) == str(unit_id):
            return _num(u.get("conversion_factor")) or 1.0
    return 1.0
