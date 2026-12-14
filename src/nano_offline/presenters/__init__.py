"""Presentation helpers: pure data/formatting logic extracted from the views.

The rule for this package is simple and enforced by
``tests/unit/test_presenters_no_flet.py``: nothing here may import ``flet``.
Functions take plain data (``rows``, ``settings``, values) and return plain
values/strings, so screen layouts stay in ``views/`` while the data prep and
formatting are unit-testable in isolation.

This is an incremental refactor: each slice moves one screen's pure logic here
while keeping the view's behaviour byte-for-byte identical.

Extracted so far:

- ``items_presenter``          -- bulk-entry summary + item money cells
- ``invoice_presenter``        -- invoice list row/KPI money + matched display
- ``invoice_editor_presenter`` -- editor draft serialise, line inputs, totals
- ``money_presenter``          -- shared historical/display money + number fmt
- ``reports_presenter``        -- report number/donut breakdowns
- ``pos_presenter``            -- counter cart identity, price, totals, lines
"""
