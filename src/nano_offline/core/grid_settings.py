"""Grid display preferences.

Currently one switch: **fit-to-width**. When on, an editable table distributes
its columns proportionally across the available width (using Flutter's flex)
instead of fixed pixel widths, so revealing many columns squeezes them to fit
rather than letting the right-hand columns overflow and get clipped. Turn it
off to restore the old fixed-width behaviour.

Read from ``DataGrid`` via the page's attached ``ctx`` (best-effort); defaults
to on so the fix applies everywhere without wiring a setting through every view.
"""

from __future__ import annotations

FIT_WIDTH_KEY = "ui.grid_fit_width"
DEFAULT_FIT_WIDTH = True

# Vertical column separators. Rows already carry a bottom border (the
# horizontal gridline); this adds a right border to every cell so wide tables
# read as a proper grid instead of a stack of rows.
VERTICAL_LINES_KEY = "ui.grid_vertical_lines"
DEFAULT_VERTICAL_LINES = True

# Crisp near-black separators instead of the faint grey. On by default so
# tables read as a proper grid at a glance.
DARK_LINES_KEY = "ui.grid_dark_lines"
DEFAULT_DARK_LINES = True

# Semantic per-column colour: a tinted header bar + a very light cell
# background derived from each column's colour role (money=gold, qty=cyan,
# totals=green, discount/red, dates=purple ...). On by default.
COLUMN_TINT_KEY = "ui.grid_column_tint"
DEFAULT_COLUMN_TINT = True

# Max milliseconds between two scanner keystrokes that still counts as one
# "burst" (keyboard-wedge barcode). Slower scanners need a larger gap; human
# typing is far slower, so raising it does not capture manual typing.
SCAN_GAP_KEY = "ui.grid_scan_gap_ms"
DEFAULT_SCAN_GAP_MS = 60


def fit_width(settings) -> bool:
    try:
        raw = settings.get(FIT_WIDTH_KEY, "1" if DEFAULT_FIT_WIDTH else "0")
    except Exception:
        return DEFAULT_FIT_WIDTH
    return str(raw).strip() == "1"


def vertical_lines(settings) -> bool:
    try:
        raw = settings.get(VERTICAL_LINES_KEY, "1" if DEFAULT_VERTICAL_LINES else "0")
    except Exception:
        return DEFAULT_VERTICAL_LINES
    return str(raw).strip() == "1"


def dark_lines(settings) -> bool:
    try:
        raw = settings.get(DARK_LINES_KEY, "1" if DEFAULT_DARK_LINES else "0")
    except Exception:
        return DEFAULT_DARK_LINES
    return str(raw).strip() == "1"


def column_tint(settings) -> bool:
    try:
        raw = settings.get(COLUMN_TINT_KEY, "1" if DEFAULT_COLUMN_TINT else "0")
    except Exception:
        return DEFAULT_COLUMN_TINT
    return str(raw).strip() == "1"


def scan_gap_ms(settings) -> int:
    """Burst gap in milliseconds, clamped to a sane 30–250 ms range."""
    try:
        value = int(float(settings.get(SCAN_GAP_KEY, DEFAULT_SCAN_GAP_MS)))
    except Exception:
        return DEFAULT_SCAN_GAP_MS
    return max(30, min(250, value))


def scan_gap_seconds(settings) -> float:
    return scan_gap_ms(settings) / 1000.0


__all__ = [
    "FIT_WIDTH_KEY",
    "DEFAULT_FIT_WIDTH",
    "fit_width",
    "VERTICAL_LINES_KEY",
    "DEFAULT_VERTICAL_LINES",
    "vertical_lines",
    "DARK_LINES_KEY",
    "DEFAULT_DARK_LINES",
    "dark_lines",
    "COLUMN_TINT_KEY",
    "DEFAULT_COLUMN_TINT",
    "column_tint",
    "SCAN_GAP_KEY",
    "DEFAULT_SCAN_GAP_MS",
    "scan_gap_ms",
    "scan_gap_seconds",
]
