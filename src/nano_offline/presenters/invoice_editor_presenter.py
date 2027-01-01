"""Pure presentation logic for the invoice editor (table sheet / document tabs).

Extracted from ``views/invoice_view.py``: turning grid rows into a draft
(``serialize_lines``) and into validated ``InvoiceLineInput``s
(``build_line_inputs``), plus the unit-choice rule. No ``flet`` here.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

from nano_offline.core import currency
from nano_offline.services.invoice_service import InvoiceLineInput


def default_invoice_unit(units: list[dict]) -> dict | None:
    """Prefer piece for new invoice lines, then the item's base unit."""
    if not units:
        return None
    piece = next((unit for unit in units if str(unit.get("name") or "").strip() == "قطعة"), None)
    if piece is not None:
        return piece
    return next((unit for unit in units if unit.get("is_base")), units[0])


def serialize_lines(rows: Iterable[dict]) -> list[dict]:
    """Grid rows -> draft lines (skip rows with neither item nor description)."""
    out: list[dict] = []
    for row in rows:
        if not row.get("item") and not str(row.get("description") or "").strip():
            continue
        out.append({
            "item": int(row["item"]) if row.get("item") else None,
            "description": str(row.get("description") or ""),
            "unit": int(row["unit"]) if row.get("unit") else None,
            "qty": row.get("qty") or 1,
            "price": row.get("price") or 0,
        })
    return out


def rows_total_display(rows: Iterable[dict]) -> float:
    """Sum of item lines in the display currency (qty * display price)."""
    total = 0.0
    for row in rows:
        if not row.get("item"):
            continue
        try:
            total += float(row.get("qty") or 0) * float(row.get("price") or 0)
        except (TypeError, ValueError):
            continue
    return total


def rows_profit_display(rows: Iterable[dict], item_map: dict, rate: float, invoice_type: str | None) -> float:
    """Estimated profit (display currency) of the current sales lines."""
    if (invoice_type or "sale") != "sale":
        return 0.0
    profit = 0.0
    for row in rows:
        if not row.get("item"):
            continue
        try:
            qty = float(row.get("qty") or 0)
            price_disp = float(row.get("price") or 0)
        except (TypeError, ValueError):
            continue
        item_row = item_map.get(int(row["item"]))
        cost_usd = float(
            (item_row or {}).get("average_cost") or (item_row or {}).get("purchase_price") or 0
        )
        price_usd = (price_disp / rate) if rate else price_disp
        profit += (price_usd - cost_usd) * qty * rate
    return profit


def build_line_inputs(
    rows: Iterable[dict],
    *,
    units_of: Callable[[int], list[dict]],
    money_settings,
) -> list[InvoiceLineInput]:
    """Grid rows -> validated invoice lines (raises on bad qty/price/empty)."""
    inputs: list[InvoiceLineInput] = []
    for idx, row in enumerate(rows, start=1):
        item_id = int(row["item"]) if row.get("item") else None
        description = str(row.get("description") or "").strip()
        if item_id is None and not description:
            continue
        try:
            qty = float(row.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0.0
        if qty <= 0:
            raise ValueError(f"كمية البند {idx} غير صحيحة")
        try:
            unit_price = (
                currency.parse_display_input(str(row.get("price")), money_settings)
                if row.get("price") not in (None, "")
                else 0.0
            )
        except Exception as exc:  # noqa: BLE001 - surface as a field error
            raise ValueError(f"سعر البند {idx} غير صحيح") from exc
        units = units_of(item_id) if item_id is not None else []
        unit_row = None
        if row.get("unit"):
            unit_row = next((u for u in units if int(u["id"]) == int(row["unit"])), None)
        if unit_row is None:
            unit_row = default_invoice_unit(units)
        inputs.append(
            InvoiceLineInput(
                description=description,
                item_id=item_id,
                unit_id=int(unit_row["id"]) if unit_row else None,
                conversion_factor=float((unit_row or {}).get("conversion_factor") or row.get("_factor") or 1),
                quantity=qty,
                unit_price=unit_price,
            )
        )
    if not inputs:
        raise ValueError("أدخل مادة وكمية على الأقل")
    return inputs


__all__ = ["default_invoice_unit", "serialize_lines", "rows_total_display", "rows_profit_display", "unit_price_display", "build_line_inputs"]

def unit_price_display(base_usd: float, factor: float, settings, *, rate: float | None = None) -> float:
    """Display price for a sub-unit: the base price is snapped/rounded to the
    display price precision FIRST, then multiplied by the unit factor, so a
    small USD storage rounding error is not amplified by the factor."""
    base = currency.display_price(float(base_usd or 0), settings, rate=rate)
    return round(base * float(factor or 1), currency.decimals_for(settings, "price"))
