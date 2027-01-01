"""Invoice-editor presentation helpers: draft serialise + line input build."""
from __future__ import annotations

import pytest

from nano_offline.core import currency
from nano_offline.presenters import invoice_editor_presenter as iep

SYP = {currency.DISPLAY_CURRENCY_KEY: "SYP", currency.EXCHANGE_RATE_KEY: "13500"}
UNITS = [
    {"id": 1, "name": "قطعة", "is_base": True, "conversion_factor": 1},
    {"id": 2, "name": "كرتونة", "is_base": False, "conversion_factor": 12},
]


def units_of(_item_id):
    return UNITS


def test_default_invoice_unit_prefers_piece_then_base():
    assert iep.default_invoice_unit(UNITS)["id"] == 1
    base_only = [{"id": 7, "name": "علبة", "is_base": True, "conversion_factor": 1}]
    assert iep.default_invoice_unit(base_only)["id"] == 7
    assert iep.default_invoice_unit([]) is None


def test_serialize_lines_skips_blank_and_coerces():
    rows = [
        {"item": "5", "description": "", "unit": "2", "qty": None, "price": ""},
        {"item": None, "description": "  ", "unit": None, "qty": 9, "price": 1},
        {"item": None, "description": "ملاحظة", "qty": 2, "price": 3},
    ]
    out = iep.serialize_lines(rows)
    assert out == [
        {"item": 5, "description": "", "unit": 2, "qty": 1, "price": 0},
        {"item": None, "description": "ملاحظة", "unit": None, "qty": 2, "price": 3},
    ]


def test_rows_total_display_sums_item_lines_only():
    rows = [
        {"item": 1, "qty": 2, "price": 100},
        {"item": None, "qty": 5, "price": 9},
        {"item": 2, "qty": 1, "price": "bad"},
    ]
    assert iep.rows_total_display(rows) == 200.0


def test_rows_profit_display_sale_and_purchase():
    item_map = {1: {"average_cost": 2.0}}
    rows = [{"item": 1, "qty": 3, "price": 500}]
    assert iep.rows_profit_display(rows, item_map, 100.0, "sale") == 900.0
    assert iep.rows_profit_display(rows, item_map, 100.0, "purchase") == 0.0


def test_build_line_inputs_unit_factor_and_price():
    rows = [{"item": 1, "unit": 2, "qty": 3, "price": currency.to_input_text(1.0, SYP)}]
    line = iep.build_line_inputs(rows, units_of=units_of, money_settings=SYP)[0]
    assert line.item_id == 1
    assert line.unit_id == 2
    assert line.conversion_factor == 12
    assert line.quantity == 3
    assert line.unit_price == 1.0


def test_build_line_inputs_defaults_unit_and_allows_note_only():
    default_unit = iep.build_line_inputs(
        [{"item": 1, "qty": 1}], units_of=units_of, money_settings=SYP
    )[0]
    assert default_unit.unit_id == 1 and default_unit.conversion_factor == 1
    note = iep.build_line_inputs(
        [{"description": "شكراً", "qty": 1}], units_of=units_of, money_settings=SYP
    )[0]
    assert note.item_id is None and note.unit_id is None and note.unit_price == 0.0


def test_build_line_inputs_rejects_bad_rows():
    with pytest.raises(ValueError, match="كمية"):
        iep.build_line_inputs([{"item": 1, "qty": 0}], units_of=units_of, money_settings=SYP)
    with pytest.raises(ValueError, match="سعر"):
        iep.build_line_inputs(
            [{"item": 1, "qty": 1, "price": "abc"}], units_of=units_of, money_settings=SYP
        )
    with pytest.raises(ValueError, match="مادة"):
        iep.build_line_inputs([], units_of=units_of, money_settings=SYP)

def test_unit_price_display_rounds_base_before_factor():
    """Sub-unit price = snapped base display price x factor (no amplified
    storage rounding): 33 SYP at 13500 stored as 0.0024444 USD, x12 = 396."""
    from nano_offline.core import money

    usd = money.quantized(currency.parse_display_input("33", SYP))
    assert iep.unit_price_display(usd, 12, SYP) == 396.0
    usd_settings = {currency.DISPLAY_CURRENCY_KEY: "USD", currency.EXCHANGE_RATE_KEY: "13500"}
    assert iep.unit_price_display(5.0, 12, usd_settings) == 60.0
