"""Preferences for how row-detail content is presented.

A screen opens a row's details either as the classic bottom **sheet** (the
default) or in a **side panel** that can float over the content (no narrowing)
or dock as a resizable split. Inline row expansion (the accordion chevron) is an
independent toggle. All values are persisted in `settings` and read fresh, so a
change applies the next time a screen is rendered.
"""

from __future__ import annotations

MODE_KEY = "ui.detail_view_mode"            # "sheet" | "panel" | "tabs"
PLACEMENT_KEY = "ui.detail_panel_placement"  # "right" | "left"
LAYOUT_KEY = "ui.detail_panel_layout"        # "overlay" | "split"
WIDTH_KEY = "ui.detail_panel_width"          # px
ROW_EXPAND_KEY = "ui.detail_row_expand"      # "1" | "0"

DEFAULT_MODE = "sheet"
DEFAULT_PLACEMENT = "right"
DEFAULT_LAYOUT = "overlay"
DEFAULT_WIDTH = 460
DEFAULT_ROW_EXPAND = True

_VALID_MODES = ("sheet", "panel", "tabs")
_VALID_PLACEMENTS = ("right", "left")
_VALID_LAYOUTS = ("overlay", "split")


def mode(settings) -> str:
    try:
        value = str(settings.get(MODE_KEY, DEFAULT_MODE)).strip().lower()
    except Exception:
        return DEFAULT_MODE
    return value if value in _VALID_MODES else DEFAULT_MODE


def tabs(settings) -> bool:
    return mode(settings) == "tabs"


def placement(settings) -> str:
    try:
        value = str(settings.get(PLACEMENT_KEY, DEFAULT_PLACEMENT)).strip().lower()
    except Exception:
        return DEFAULT_PLACEMENT
    return value if value in _VALID_PLACEMENTS else DEFAULT_PLACEMENT


def layout(settings) -> str:
    try:
        value = str(settings.get(LAYOUT_KEY, DEFAULT_LAYOUT)).strip().lower()
    except Exception:
        return DEFAULT_LAYOUT
    return value if value in _VALID_LAYOUTS else DEFAULT_LAYOUT


def width(settings) -> int:
    try:
        value = int(float(settings.get(WIDTH_KEY, DEFAULT_WIDTH)))
    except Exception:
        return DEFAULT_WIDTH
    return max(320, min(760, value))


def row_expand(settings) -> bool:
    try:
        return str(settings.get(ROW_EXPAND_KEY, "1" if DEFAULT_ROW_EXPAND else "0")).strip() == "1"
    except Exception:
        return DEFAULT_ROW_EXPAND


__all__ = [
    "MODE_KEY", "PLACEMENT_KEY", "LAYOUT_KEY", "WIDTH_KEY", "ROW_EXPAND_KEY",
    "DEFAULT_MODE", "DEFAULT_PLACEMENT", "DEFAULT_LAYOUT", "DEFAULT_WIDTH", "DEFAULT_ROW_EXPAND",
    "mode", "tabs", "placement", "layout", "width", "row_expand",
]