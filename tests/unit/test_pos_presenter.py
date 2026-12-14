"""POS presenters: cart identity, line price, totals, line inputs, notes."""
from __future__ import annotations

from nano_offline.presenters import pos_presenter as pp


def test_cart_key_base_unit_collapses_to_item_id():
    item = {"id": 5, "base_unit_id": 1}
    assert pp.cart_key(item, None) == 5
    assert pp.cart_key(item, 1) == 5
    assert pp.cart_key(item, 2) == (5, 2)


def test_cart_line_price_override_factor_and_discount():
    assert pp.cart_line_price({"unit_price": 10, "discount_pct": 25}) == 7.5
    assert pp.cart_line_price({"item": {"selling_price": 4}, "factor": 3}) == 12.0


def test_cart_total_sums_qty_times_price():
    rows = [
        {"unit_price": 3, "qty": 2},
        {"item": {"selling_price": 1}, "factor": 1, "qty": 5},
    ]
    assert pp.cart_total(rows) == 11.0


def test_cart_rows_respects_order_and_skips_missing():
    cart = {"a": {"id": "a"}, "b": {"id": "b"}}
    assert pp.cart_rows(cart, ["b", "x", "a"]) == [{"id": "b"}, {"id": "a"}]


def test_cart_line_inputs_maps_fields():
    rows = [{"item": {"id": 1, "name": "أ"}, "qty": 2, "unit_price": 3, "unit_id": 7, "factor": 2}]
    line = pp.cart_line_inputs(rows)[0]
    assert (line.description, line.item_id, line.quantity) == ("أ", 1, 2.0)
    assert (line.unit_price, line.unit_id, line.conversion_factor) == (3.0, 7, 2.0)


def test_discount_notes_formats_and_skips_zeros():
    rows = [
        {"item": {"name": "أ"}, "discount_pct": 5},
        {"item": {"name": "ب"}, "discount_pct": 0},
    ]
    assert pp.discount_notes(rows, qty_fmt=lambda v: f"{v:g}") == "خصومات — أ 5%"
    assert pp.discount_notes([{"item": {"name": "ب"}, "discount_pct": 0}], qty_fmt=str) is None