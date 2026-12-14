"""Invoice scan-to-line unit matching.

A keyboard-wedge barcode can be registered against a specific sub-unit (e.g. a
carton code on an item whose base unit is the piece). Scanning it must add or
bump a line of *that* unit, never a piece line. `add_or_bump_row` uses
`item_unit_line_match` for this decision; these tests pin the rule.
"""
from __future__ import annotations

from nano_offline.views.invoice_view import item_unit_line_match


def test_matches_by_item_only_when_no_unit_is_given():
    row = {"item": 5, "unit": 3}
    assert item_unit_line_match(row, 5)
    assert not item_unit_line_match(row, 6)


def test_requires_the_same_unit_when_a_unit_is_given():
    row = {"item": 5, "unit": 3}
    assert item_unit_line_match(row, 5, 3)
    assert not item_unit_line_match(row, 5, 4)


def test_blank_unit_row_does_not_match_a_specific_unit():
    row = {"item": 5, "unit": None}
    assert item_unit_line_match(row, 5)
    assert not item_unit_line_match(row, 5, 3)


def test_blank_or_malformed_item_never_matches():
    assert not item_unit_line_match({"item": None}, 5)
    assert not item_unit_line_match({"item": ""}, 5)
    assert not item_unit_line_match({"item": "x"}, 5)