"""Items-screen presentation helpers: bulk summary + money cell (de)serialise."""
from __future__ import annotations

from types import SimpleNamespace

from nano_offline.core import currency
from nano_offline.presenters import items_presenter as ip

SYP = {currency.DISPLAY_CURRENCY_KEY: "SYP", currency.EXCHANGE_RATE_KEY: "13500"}
MONEY = SimpleNamespace(kind="money")
TEXT = SimpleNamespace(kind="text")
NUMBER = SimpleNamespace(kind="number")


def test_bulk_stats_counts_ready_qty_and_prices():
    rows = [
        {"name": "أ", "item_type": "مخزون", "quantity": 5, "purchase_price": 2, "selling_price": 3},
        {"name": "ب", "item_type": "خدمة", "quantity": 7, "purchase_price": 1, "selling_price": 4},
        {"name": "  ", "purchase_price": 9, "selling_price": 9},
    ]
    stats = ip.bulk_stats(rows)
    assert stats == {"ready": 2, "total": 3, "qty": 5.0, "buy": 3.0, "sell": 7.0}


def test_edit_item_cell_text_money_uses_display_currency():
    text = ip.edit_item_cell_text(MONEY, 5.0, SYP)
    assert text == currency.to_input_text(5.0, SYP)
    assert ip.edit_item_cell_text(MONEY, "", SYP) == ""
    assert ip.edit_item_cell_text(TEXT, "x", SYP) is None


def test_parse_item_cell_round_trips_money_and_numbers():
    assert ip.parse_item_cell(MONEY, currency.to_input_text(5.0, SYP), SYP) == 5.0
    assert ip.parse_item_cell(NUMBER, "1,200", SYP) == 1200.0
    assert ip.parse_item_cell(NUMBER, "", SYP) == 0.0
    assert ip.parse_item_cell(TEXT, "  abc ", SYP) == "abc"

def test_component_unit_options_and_factor_use_id_key():
    from nano_offline.presenters import items_presenter as ip

    rows = [
        {"id": 7, "name": "قطعة", "conversion_factor": 1, "is_base": True},
        {"id": 9, "name": "كرتونة", "conversion_factor": 12, "is_base": False},
    ]
    unit_map = {"7": "قطعة", "9": "كرتونة"}
    assert ip.component_unit_options(rows, unit_map) == [("7", "قطعة"), ("9", "كرتونة")]
    assert ip.component_unit_factor(rows, 7) == 1.0
    assert ip.component_unit_factor(rows, 9) == 12.0
    assert ip.component_unit_factor(rows, None) == 1.0
