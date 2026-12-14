"""Editable, keyboard-driven data grid for the desktop layout.

Renders like a modern spreadsheet: a rounded, clipped card holding a
pinned, tinted header row, subtly zebra-striped body rows, a hover
highlight, a soft-ringed active cell, and inline editing opened with
Enter (or a second click) on an editable column. Navigation semantics
live in the framework-free :mod:`nano_offline.components.grid_model`;
this module is only the Flet rendering + key wiring around it.

Two presentation switches exist for callers: ``boxed`` (draw the table's
own rounded border + shadow -- used by the full-screen Materials grid, and
left off where a caller already supplies its own frame, e.g. the bulk
sheets) and ``center_cells`` (centre every header and cell regardless of a
column's own ``align``).

Why the "selection highlight" model instead of making every cell a
``TextField``: a grid of live text inputs needs focus juggling on every
arrow key and swallows keystrokes in ways that are hard to reason about.
Here only the *one* cell being edited owns a ``TextField`` -- arrows move
a highlight (no focus needed), and Enter materialises an input just for
that cell. Shift+arrows extend a rectangular selection; Ctrl+C/Ctrl+V use
tab-separated display values, and Ctrl+Z/Ctrl+Y replay committed edits.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import math
import time
from typing import Callable

import flet as ft

from nano_offline.core.theme import Colors, Radius, Shadow, shade, tint
from nano_offline.components.grid_model import ColorRole, GridColumn, GridNavigator
from nano_offline.components.status_pill import status_pill


def _norm_key(key: str | None) -> str:
    """Normalise a Flet key string so matching does not depend on whether
    the client reports ``"Arrow Up"`` or ``"ArrowUp"`` / ``"arrowup"``."""
    return (key or "").strip().lower().replace(" ", "").replace("_", "")


_UP, _DOWN, _LEFT, _RIGHT = "arrowup", "arrowdown", "arrowleft", "arrowright"
_PAGE_UP, _PAGE_DOWN = "pageup", "pagedown"
_HISTORY_LIMIT = 100
# Above this many rows, the body switches its ListView to on-demand widget
# building so scrolling stays smooth; smaller grids stay eager as before.
_ON_DEMAND_THRESHOLD = 150

# Hardware (keyboard-wedge) barcode scanners type the code then Enter/Tab far
# faster than a human. These bound what counts as a scan burst.
_SCAN_GAP = 0.06        # max seconds between two consecutive scanner keys
_SCAN_MAX_WINDOW = 1.5  # a whole scan must finish within this window
_SCAN_MIN_LEN = 3       # shortest code we will hand to the callback
# Nominal width (as a flex weight) for columns that declare no width when
# fit-to-width is on.
_FIT_DEFAULT_WEIGHT = 160
_PICKER_WINDOW = 40

_COLOR_ROLE_TOKENS = {
    "primary": "PRIMARY",
    "success": "SUCCESS_DARKER",
    "danger": "DANGER_DARKER",
    "warning": "WARNING_DARKER",
    "purple": "PURPLE",
    "gold": "GOLD",
}

# Standard Arabic (Windows 101) keyboard: physical latin key -> Arabic letter.
# Used ONLY to seed the first character of a type-to-edit when the runtime
# reports the raw latin key (an Arabic IME delivers the latin key for the
# very first keystroke, so the composed letter would otherwise be wrong).
_AR_KEY_MAP = {
    "q": "ض", "w": "ص", "e": "ث", "r": "ق", "t": "ف", "y": "غ", "u": "ع",
    "i": "ه", "o": "خ", "p": "ح", "[": "ج", "]": "د",
    "a": "ش", "s": "س", "d": "ي", "f": "ب", "g": "ل", "h": "ا", "j": "ت",
    "k": "ن", "l": "م", ";": "ك", "'": "ط",
    "z": "ئ", "x": "ء", "c": "ؤ", "v": "ر", "b": "لا", "n": "ى", "m": "ة",
    ",": "و", ".": "ز", "/": "ظ", "`": "ذ",
}


def _default_text(col: GridColumn, value) -> str:
    if value is None:
        return ""
    if col.kind in ("number", "money"):
        try:
            num = float(value)
        except (TypeError, ValueError):
            return str(value)
        if col.kind == "money":
            return f"{num:,.2f}"
        return str(int(num)) if num == int(num) else f"{num:g}"
    return str(value)


def _default_parser(col: GridColumn, text: str):
    """Turn raw input back into a stored value (raises on bad numbers)."""
    if col.kind in ("number", "money"):
        cleaned = (text or "").strip().replace(",", "")
        if not cleaned:
            return 0.0
        value = float(cleaned)
        if not math.isfinite(value):
            raise ValueError("أدخل رقمًا محدودًا")
        return value
    return (text or "").strip()


class DataGrid(ft.Column):
    """Editable table control. See module docstring for the interaction model."""

    def __init__(
        self,
        *,
        columns: list[GridColumn],
        rows: list[dict] | None = None,
        page: ft.Page | None = None,
        layout_page: ft.Page | None = None,
        on_cell_commit: Callable[[int, str, object], None] | None = None,
        on_row_activate: Callable[[dict], None] | None = None,
        on_pick: Callable[[int, GridColumn], None] | None = None,
        picker_options: Callable[[GridColumn, dict], list[tuple[object, str]]] | None = None,
        picker_searchable: bool = True,
        formatter: Callable[[GridColumn, object, dict], object] | None = None,
        edit_formatter: Callable[[GridColumn, object, dict], object] | None = None,
        parser: Callable[[GridColumn, str], object] | None = None,
        activate_icon: str = ft.Icons.OPEN_IN_NEW_ROUNDED,
        activate_tooltip: str = "فتح",
        row_height: int = 48,
        header_height: int = 44,
        empty_text: str = "لا توجد بيانات",
        striped: bool = True,
        boxed: bool = False,
        center_cells: bool = False,
        on_sort: Callable[[str | None, str | None], None] | None = None,
        selectable: bool = False,
        on_selection_change: Callable[[list[dict]], None] | None = None,
        on_row_menu: Callable[[dict], list] | None = None,
        viewport_height: int | None = None,
        hidden_keys: set[str] | None = None,
        row_bg: Callable[[dict], str | None] | None = None,
        group_by: Callable[[dict], str | None] | None = None,
        on_row_expand: Callable[[dict], ft.Control | None] | None = None,
        on_search_shortcut: Callable[[], None] | None = None,
        on_new_shortcut: Callable[[], None] | None = None,
        on_edit_error: Callable[[str], None] | None = None,
        on_enter: Callable[[], None] | None = None,
        on_load_more: Callable[[], None] | None = None,
        single_column_edit: bool = False,
        on_barcode: Callable[[str], bool] | None = None,
        barcode_capture_keys: set[str] | None = None,
        barcode_capture_anywhere: bool = False,
        on_picker_free: Callable[[int, str], bool] | None = None,
        top_row: ft.Control | None = None,
        fit_width: bool | None = None,
        vertical_lines: bool | None = None,
        dark_lines: bool | None = None,
        column_tint: bool | None = None,
        tab_editable_only: bool = False,
    ):
        self._all_columns = list(columns)
        self._hidden_keys: set[str] = set(hidden_keys or set())
        self._columns = [c for c in self._all_columns if c.key not in self._hidden_keys]
        # Fit-to-width: distribute column widths proportionally across the
        # available width (no fixed pixels) so revealing many columns squeezes
        # them to fit instead of overflowing to the right. Resolved from the
        # admin setting when not forced by the caller.
        self._fit_width = self._resolve_fit_width(page) if fit_width is None else bool(fit_width)
        # Vertical column separators (a right border per cell) so wide tables
        # read as a grid. Resolved from the admin setting unless forced.
        self._vertical_lines = self._resolve_vertical_lines(page) if vertical_lines is None else bool(vertical_lines)
        self._dark_lines = self._resolve_grid_bool(page, "dark_lines", dark_lines)
        self._column_tint = self._resolve_grid_bool(page, "column_tint", column_tint)
        # Configurable keyboard-wedge burst gap (ms -> seconds).
        self._scan_gap_seconds = self._resolve_scan_gap(page)
        # Cell text weight follows Admin > المظهر's global bold switch.
        self._cell_bold = self._resolve_cell_bold(page)
        # When True, Enter/Tab/Shift+Tab move only between *editable* columns
        # (row-major), skipping read-only columns (e.g. the item name).
        self._tab_editable_only = bool(tab_editable_only)
        self._rows: list[dict] = [dict(r) for r in (rows or [])]
        self._page = page
        self._on_cell_commit = on_cell_commit
        self._on_row_activate = on_row_activate
        self._on_pick = on_pick
        self._picker_options = picker_options
        self._picker_searchable = picker_searchable
        self._formatter = formatter
        self._edit_formatter = edit_formatter
        self._parser = parser
        self._activate_icon = activate_icon
        self._activate_tooltip = activate_tooltip
        self._row_height = row_height
        self._header_height = header_height
        self._empty_text = empty_text
        self._striped = bool(striped)
        self._on_sort = on_sort
        self._selectable = bool(selectable)
        self._on_selection_change = on_selection_change
        self._on_row_menu = on_row_menu
        self._row_bg = row_bg
        self._group_by = group_by
        self._on_row_expand = on_row_expand
        self._on_search_shortcut = on_search_shortcut
        self._on_new_shortcut = on_new_shortcut
        self._on_enter = on_enter
        # Infinite-scroll paging: the view passes a callback that fetches the
        # next page and calls ``append_rows``. Debouncing/in-flight guarding is
        # the view's job (it knows the total); the grid just reports "near the
        # bottom" from the ListView scroll event.
        self._on_load_more = on_load_more
        # When True, Enter/Tab keep the cursor inside a single editable column
        # (moving down/up the rows) instead of tabbing across every column —
        # used by the barcode-assignment sheet for fast top-to-bottom entry.
        self._single_column_edit = bool(single_column_edit)
        # Optional keyboard-wedge barcode capture (see _maybe_barcode_event).
        self._on_barcode = on_barcode
        # When set, scanner-burst capture is restricted to these column keys
        # (e.g. {"barcode"}) so typing into a normal editable text column is
        # never hijacked. None keeps the legacy capture-everywhere behaviour.
        self._barcode_capture_keys = set(barcode_capture_keys) if barcode_capture_keys is not None else None
        # Explicit opt-in: allow scanner-burst capture on editable cells too
        # (safe because _maybe_barcode_event only treats ASCII buffers as
        # barcodes, so Arabic typing is never mistaken for a scan).
        self._barcode_capture_anywhere = bool(barcode_capture_anywhere)
        # Optional: called (row, typed_text) when a picker is confirmed with no
        # matching option (e.g. a typed item name that doesn't exist yet).
        self._on_picker_free = on_picker_free
        self._scan_buf = ""
        self._scan_pending = ""
        self._scan_pending_at = 0.0
        self._scan_started_at = 0.0
        self._scan_last_at = 0.0
        # An optional control pinned as the very first row *inside* the body
        # (below the column headers) -- e.g. an invoice's party selector, so
        # it reads as a row of the table rather than a field above it.
        self._top_row = top_row
        self._on_edit_error = on_edit_error
        self._expanded: set[int] = set()
        self._sort_key: str | None = None
        self._sort_dir: str | None = None
        self._checked: set[int] = set()
        self._check_buttons: list[ft.IconButton] = []
        self._select_all_button: ft.IconButton | None = None
        self._header: ft.Container | None = None
        # ``boxed`` draws the rounded card + subtle shadow around the whole
        # table (used by the full-screen Materials grid). Callers that mount
        # the grid inside their own bordered container (the bulk-entry sheets)
        # leave it off so the two borders never double up.
        self._boxed = bool(boxed)
        # ``center_cells`` centers every column's header *and* cell content,
        # overriding each column's own ``align`` -- the materials table reads
        # far cleaner with a symmetric, evenly-centred grid than with prices
        # pinned to one edge and names to the other.
        self._center_cells = bool(center_cells)
        self._footer_values: dict[str, str] | None = None

        self.nav = GridNavigator(self._columns, len(self._rows))
        self._cell_boxes: dict[tuple[int, int], ft.Container] = {}
        self._row_boxes: list[ft.Container] = []
        self._edit_field: ft.TextField | None = None
        self._last_commit_time = 0.0
        self._picker_control = None
        self._picker_values: dict[str, object] = {}
        # Inline picker state (search box + list rendered inside the grid body).
        self._picker_panel = None
        self._picker_search = None
        self._picker_list = None
        self._picker_items: list[tuple[object, str]] = []
        self._picker_visible: list[tuple[object, str]] = []
        self._picker_highlight = 0
        self._picker_row: int | None = None
        self._picker_key: str | None = None
        self._prev_cell: tuple[int, int] | None = None
        self._range_anchor: tuple[int, int] | None = None
        self._painted_selection: set[tuple[int, int]] = set()
        self._history: list[list[tuple[int, str, object, object]]] = []
        self._history_cursor = 0
        # Keyboard nav only reacts once the user has actually engaged the
        # grid (clicked a cell); otherwise a page-level handler would also
        # fire while the search box has focus (e.g. Enter there would open a
        # cell editor). The view calls disarm() when its own fields focus.
        self._armed = False
        self._shortcuts_enabled = True
        # A ListView (not a bare Column) so large tables can build their
        # Flutter widgets on demand -- scrolling thousands of rows stays
        # smooth. Small grids behave exactly as before (eager, all visible).
        self._body = ft.ListView(spacing=0, padding=0, expand=True)
        self._body.on_scroll = self._on_body_scroll
        # Stable per-instance prefix so row/picker keys stay unique across the
        # page when several grids coexist (used for scroll-into-view).
        self._uid = f"dg{id(self)}"
        # Footer (e.g. invoice totals) lives outside the scrolling body so it
        # stays pinned at the bottom of the table instead of drifting with the
        # rows. It shares the header's column geometry, so cells line up.
        self._footer_slot = ft.Container(visible=False)

        # Header and footer stay pinned; only the body (the ListView) scrolls.
        # All three live inside one rounded, clipped card so the tinted
        # header's top corners and the last row's bottom corners follow the
        # table's radius instead of squaring off against it.
        self._viewport = self._body
        card = ft.Container(
            ft.Column(
                [
                    self._build_header(),
                    self._viewport,
                    self._footer_slot,
                ],
                spacing=0,
                expand=True,
            ),
            bgcolor=Colors.WHITE,
            border_radius=Radius.MD,
            clip_behavior=ft.ClipBehavior.HARD_EDGE,
            expand=True,
        )
        if viewport_height:
            # A bounded height turns the inner body scroll into a real
            # viewport, which keeps the header pinned even when the grid
            # sits inside an outer page-level scroll (e.g. the invoice
            # list). Without it, `expand` already bounds the grid.
            card.height = int(viewport_height)
            card.expand = False
        if self._boxed:
            card.border = ft.border.all(1, Colors.BORDER)
            card.shadow = Shadow.SM
        # Scroll the card as a whole: the header, lines and footer must move
        # together while the body retains its independent vertical scrolling.
        # Read-only grids need screen geometry without taking over keyboard focus.
        from nano_offline.core.platform_capabilities import IS_ANDROID, compact_layout
        self._phone_card = card if IS_ANDROID or compact_layout(layout_page or page) else None
        if self._phone_card is not None:
            card.expand = False
            card.width = self._phone_width()
            viewport = ft.Row(
                [card], scroll=ft.ScrollMode.AUTO, spacing=0,
                expand=not bool(viewport_height), height=card.height,
                vertical_alignment=ft.CrossAxisAlignment.STRETCH,
            )
        else:
            viewport = card
        super().__init__(controls=[viewport], spacing=0, expand=not bool(viewport_height) if self._phone_card is not None else True)
        self._render_body()
        if page is not None:
            self.attach()

    def _phone_width(self):
        extra = self._trailing_width() + (40 if self._selectable else 0)
        if self._on_row_expand is not None:
            extra += 32
        return max(1, sum(c.width or _FIT_DEFAULT_WEIGHT for c in self._columns) + extra + 2)

    # ------------------------------------------------------------------ keys
    def attach(self) -> None:
        """Make this grid the page's keyboard handler (called on mount)."""
        if self._page is not None:
            self._page.on_keyboard_event = self._handle_key

    def detach(self) -> None:
        if self._page is not None:
            self._page.on_keyboard_event = None

    def _handle_key(self, e: ft.KeyboardEvent) -> None:
        # If one of the app's normal form fields currently has focus, do not
        # steal its keystrokes. The view-level `on_focus=grid.disarm()` only
        # covers a few search boxes; this page-level flag is set by every
        # SelectAllTextField, so typing the paid amount (or any form value)
        # while the invoice grid is armed no longer jumps into the item cell.
        if getattr(getattr(self, "_page", None), "_nano_text_focus", False):
            return
        if self._picker_control is not None:
            key = _norm_key(e.key)
            if key in ("escape", "esc"):
                self._cancel_picker()
            elif key == "enter":
                self._picker_commit()
            elif key in ("arrowdown", "pagedown"):
                self._picker_move(1)
            elif key in ("arrowup", "pageup"):
                self._picker_move(-1)
            return
        if self._edit_field is not None:
            # While a cell editor is open, Enter/Tab commit and move (Tab
            # behaves exactly like Enter, Shift+Tab moves backwards); Escape
            # cancels. Every other key is the user typing, so leave it to the
            # TextField.
            key = _norm_key(e.key)
            shift = bool(getattr(e, "shift", False))
            if key == "enter":
                if self._single_column_edit:
                    self._commit_edit(move=None)
                    if self._edit_field is None:
                        self._advance_vertical(1)
                else:
                    self._commit_edit(move="next")
            elif key == "tab":
                if self._single_column_edit:
                    self._commit_edit(move=None)
                    if self._edit_field is None:
                        self._advance_vertical(-1 if shift else 1)
                else:
                    self._commit_edit(move="prev" if shift else "next")
            elif key in ("escape", "esc"):
                self._cancel_edit()
            return

        key = _norm_key(e.key)
        if key not in ("enter", "tab"):
            # Any other key (arrows, typing, ...) means the commit's duplicate
            # press is long gone -- disarm the guard so the next Enter/Tab
            # navigates from wherever the user moved to.
            self._last_commit_time = 0.0
        if (
            self._edit_field is None
            and key in ("enter", "tab")
            and (time.monotonic() - self._last_commit_time) < 0.08
        ):
            # A single physical Enter/Tab can reach us twice: once through the
            # cell editor's on_submit and once through the page keyboard
            # handler. Swallow the duplicate so the cursor advances one cell,
            # not two (which skipped the next column, e.g. سعر البيع).
            self._last_commit_time = 0.0
            return
        if getattr(e, "ctrl", False) and key == "k":
            opener = getattr(self._page, "_nano_open_command_palette", None)
            if callable(opener):
                opener()
            return
        # View-level shortcuts stay live until a view control takes focus:
        # "/" jumps to search, Ctrl+N starts the screen's "new" action.
        if self._shortcuts_enabled and key == "/" and self._on_search_shortcut is not None:
            self._on_search_shortcut()
            return
        if self._shortcuts_enabled and getattr(e, "ctrl", False) and key == "n" and self._on_new_shortcut is not None:
            self._on_new_shortcut()
            return
        if key in ("escape", "esc"):
            # Consume ESC for the grid's own transient states first; otherwise
            # delegate to the shell's ESC-to-home hook so ESC still leaves the
            # section from any grid (the grid owns the page keyboard handler).
            if self._checked:
                self.clear_selection()
                return
            if self._range_anchor is not None:
                self._range_anchor = None
                self._paint_selection()
                return
            hook = getattr(self._page, "_nano_shell_escape", None)
            if callable(hook):
                try:
                    hook()
                except Exception:
                    pass
            return
        if not self._armed:
            return
        if self._on_barcode is not None and self._barcode_capture_allowed():
            if self._maybe_barcode_event(e, key):
                return

        shift = bool(getattr(e, "shift", False))
        if getattr(e, "ctrl", False) and (key == "y" or (key == "z" and shift)):
            self._replay_history(redo=True)
            return
        if getattr(e, "ctrl", False) and key == "z":
            self._replay_history(redo=False)
            return
        if getattr(e, "ctrl", False) and key == "c":
            self._copy_selection()
            return
        if getattr(e, "ctrl", False) and key == "v":
            self._paste_from_clipboard()
            return
        if getattr(e, "ctrl", False) and key == "a":
            # Select the whole grid, Excel-style.
            if self._rows and self._columns:
                self._range_anchor = (0, 0)
                self.nav.select(len(self._rows) - 1, len(self._columns) - 1)
                self._paint_selection()
            return
        if getattr(e, "ctrl", False) and key == "home":
            self._range_anchor = None
            if self._rows:
                self.nav.select(0, 0)
                self._paint_selection()
            return
        if getattr(e, "ctrl", False) and key == "end":
            self._range_anchor = None
            if self._rows and self._columns:
                self.nav.select(len(self._rows) - 1, len(self._columns) - 1)
                self._paint_selection()
            return

        # Excel-style type-to-edit: a printable character starts editing and
        # replaces the cell (undoable). Pickers still open on click/Enter.
        # Prefer a composed "character" when the runtime provides it; otherwise
        # the raw latin key is mapped to its standard-Arabic letter for the
        # first character only (an Arabic IME returns the latin key first).
        ch = getattr(e, "character", None)
        used_character = isinstance(ch, str) and len(ch) == 1
        raw = ch if used_character else (e.key or "")
        if (
            self.nav.is_editable
            and len(raw) == 1
            and raw.isprintable()
            and not getattr(e, "ctrl", False)
            and not getattr(e, "alt", False)
            and not getattr(e, "meta", False)
        ):
            if used_character:
                prefill = raw
            elif raw.isascii() and not self._is_barcode_column():
                prefill = _AR_KEY_MAP.get(raw.lower(), raw)
            else:
                prefill = raw
            self._begin_edit(prefill=prefill)
            return

        moved = False
        if key == _UP:
            moved = self.nav.move_up()
        elif key == _DOWN:
            moved = self.nav.move_down()
        elif key == _LEFT:
            moved = self.nav.move_left()
        elif key == _RIGHT:
            moved = self.nav.move_right()
        elif key == "tab":
            # Tab mirrors Enter (forward): step across every column, wrapping
            # to the next row and appending a fresh row at the very end.
            # Shift+Tab steps backwards. In single-column mode it stays in the
            # editable column, moving down the rows instead.
            if self._single_column_edit:
                self._advance_vertical(-1 if shift else 1)
                return
            if shift:
                moved = self.nav.tab(shift=True)
            else:
                self._advance_forward()
                return
        elif key == "home":
            moved = self.nav.home()
        elif key == "end":
            moved = self.nav.end()
        elif key == _PAGE_DOWN:
            moved = self.nav.page(1, self._page_rows())
        elif key == _PAGE_UP:
            moved = self.nav.page(-1, self._page_rows())
        elif key == "enter":
            if self._on_enter is not None:
                # The callback receives the active column key and returns
                # True to swallow the Enter (e.g. finish/close the sheet);
                # a falsy return falls through to normal navigation.
                try:
                    handled = self._on_enter(self.nav.key)
                except TypeError:
                    handled = self._on_enter()
                if handled:
                    return
            if self._single_column_edit:
                self._advance_vertical(1)
                return
            # Enter always navigates to the next editable cell, wrapping to the
            # next row (appending a row at the very end). Pickers open on
            # click/double-click or F2, never by Enter.
            self._advance_forward()
            return
        elif key == "f2":
            # Edit in place keeping the current value (Excel F2).
            self._begin_edit()
            return
        elif key in ("delete", "backspace"):
            self._clear_active()
            return
        else:
            return
        if moved:
            if shift and key in (_UP, _DOWN, _LEFT, _RIGHT, _PAGE_UP, _PAGE_DOWN, "home", "end"):
                if self._range_anchor is None:
                    self._range_anchor = self._prev_cell or self.nav.cell
            else:
                self._range_anchor = None
            self._paint_selection()
            self._notify_cell_selected()

    def _page_rows(self) -> int:
        page = self._page
        height = getattr(page, "height", None) if page is not None else None
        if height:
            return max(1, int(height // self._row_height) - 4)
        return 12

    def _scroll_to_key(self, key: str, *, duration: int = 120) -> None:
        """Scroll the body viewport so the control with ``key`` is visible."""
        if self._page is None:
            return
        try:
            self._viewport.scroll_to(key=key, duration=duration)
        except Exception:
            pass

    def _scroll_row_into_view(self, r: int, *, duration: int = 120) -> None:
        r = int(r)
        if not (0 <= r < len(self._rows)):
            return
        if len(self._rows) > _ON_DEMAND_THRESHOLD:
            # On-demand ListView: the target row may not be built yet, so a
            # key lookup would miss -- scroll by offset instead (rows are
            # fixed-height here) and keep it a couple of rows off the top.
            offset = max(0, r * self._row_height - 2 * self._row_height)
            if self._page is not None:
                try:
                    self._viewport.scroll_to(offset=offset, duration=duration)
                except Exception:
                    pass
            return
        self._scroll_to_key(f"{self._uid}-r{r}", duration=duration)

    def _scroll_list_key(self, key: str) -> None:
        if self._page is None or self._picker_list is None:
            return
        try:
            self._picker_list.scroll_to(key=key, duration=80)
        except Exception:
            pass

    # ------------------------------------------------------------------ build
    def _col_align(self, col: GridColumn):
        if self._center_cells:
            return ft.alignment.center
        return {
            "start": ft.alignment.center_right,  # leading edge in RTL
            "center": ft.alignment.center,
            "end": ft.alignment.center_left,
        }.get(col.align, ft.alignment.center_right)

    def _edit_align(self, col: GridColumn) -> ft.TextAlign:
        """Text alignment for the inline editor, kept in step with the cell
        it replaces so the value never jumps sideways when the box opens."""
        if self._center_cells or col.align == "center":
            return ft.TextAlign.CENTER
        return ft.TextAlign.LEFT if col.align == "end" else ft.TextAlign.RIGHT

    def _cell_kwargs(self, col: GridColumn) -> dict:
        if self._fit_width:
            # Flex every column by its nominal width so the row always fills the
            # available width without overflowing (header + rows stay aligned).
            return {"expand": int(col.width) if col.width else _FIT_DEFAULT_WEIGHT}
        if col.width is None:
            return {"expand": True}
        return {"width": col.width}

    @staticmethod
    def _resolve_fit_width(page) -> bool:
        ctx = getattr(page, "_nano_ctx", None) if page is not None else None
        settings = getattr(ctx, "settings", None)
        if settings is None:
            return True
        try:
            from nano_offline.core import grid_settings

            return grid_settings.fit_width(settings)
        except Exception:
            return True

    @staticmethod
    def _resolve_vertical_lines(page) -> bool:
        from nano_offline.core import grid_settings

        ctx = getattr(page, "_nano_ctx", None) if page is not None else None
        settings = getattr(ctx, "settings", None)
        if settings is None:
            return grid_settings.DEFAULT_VERTICAL_LINES
        try:
            return grid_settings.vertical_lines(settings)
        except Exception:
            return grid_settings.DEFAULT_VERTICAL_LINES

    @staticmethod
    def _resolve_grid_bool(page, which: str, forced: bool | None) -> bool:
        from nano_offline.core import grid_settings

        if forced is not None:
            return bool(forced)
        ctx = getattr(page, "_nano_ctx", None) if page is not None else None
        settings = getattr(ctx, "settings", None)
        reader = getattr(grid_settings, which, None)
        if settings is None or reader is None:
            return bool(getattr(grid_settings, f"DEFAULT_{which.upper()}", True))
        try:
            return bool(reader(settings))
        except Exception:
            return bool(getattr(grid_settings, f"DEFAULT_{which.upper()}", True))

    @staticmethod
    def _resolve_cell_bold(page) -> bool:
        from nano_offline.core import font_settings

        ctx = getattr(page, "_nano_ctx", None) if page is not None else None
        settings = getattr(ctx, "settings", None)
        if settings is None:
            return False
        try:
            return font_settings.ui_bold(settings)
        except Exception:
            return False

    @staticmethod
    def _resolve_scan_gap(page) -> float:
        from nano_offline.core import grid_settings

        ctx = getattr(page, "_nano_ctx", None) if page is not None else None
        settings = getattr(ctx, "settings", None)
        if settings is None:
            return grid_settings.DEFAULT_SCAN_GAP_MS / 1000.0
        try:
            return grid_settings.scan_gap_seconds(settings)
        except Exception:
            return grid_settings.DEFAULT_SCAN_GAP_MS / 1000.0

    def _gridline_color(self) -> str:
        return Colors.GRID_LINE if self._dark_lines else Colors.BORDER

    def _vline_side(self) -> ft.BorderSide | None:
        return ft.BorderSide(1, self._gridline_color()) if self._vertical_lines else None

    def _vline_border(self) -> ft.Border | None:
        side = self._vline_side()
        return ft.border.only(right=side) if side is not None else None

    def set_vertical_lines(self, enabled: bool) -> None:
        self._vertical_lines = bool(enabled)
        self._refresh_header()
        self._render_body()
        self._refresh_footer()

    def _col_role_name(self, col: GridColumn | None) -> str | None:
        """The semantic role *name* of a column (for footer chips)."""
        if col is None:
            return None
        role = col.color_role if isinstance(col.color_role, str) else None
        if role and role != "signed":
            return role
        if role is None:
            return {"money": "gold", "number": "primary"}.get(col.kind)
        return None

    def _col_role_color(self, col: GridColumn | None) -> str | None:
        """The semantic colour for a column (money=gold, qty=cyan ...).

        Explicit ``color_role`` wins; otherwise money/number kinds fall back
        to gold/primary so an un-annotated money column still reads as money.
        """
        if col is None:
            return None
        role = col.color_role if isinstance(col.color_role, str) else None
        token = _COLOR_ROLE_TOKENS.get(role or "")
        if token is None:
            token = {"money": "GOLD", "number": "PRIMARY"}.get(col.kind)
        return getattr(Colors, token) if token else None

    def _col_tint(self, col: GridColumn | None) -> str | None:
        if not self._column_tint:
            return None
        color = self._col_role_color(col)
        return tint(color, 0.90) if color else None

    def _col_header_tint(self, col: GridColumn | None) -> str | None:
        if not self._column_tint:
            return None
        color = self._col_role_color(col)
        return tint(color, 0.78) if color else None

    def _cell_bg_for(self, r: int, c: int) -> str | None:
        """Column tint for a cell, unless the row carries its own background
        (selection / overdue / zebra-stripe) which must win."""
        if not self._column_tint or r >= len(self._rows):
            return None
        if self._row_bg_for(r) != Colors.WHITE:
            return None
        col = self._columns[c] if 0 <= c < len(self._columns) else None
        return self._col_tint(col)

    def _trailing_width(self) -> int:
        return (48 if self._on_row_activate is not None else 0) + (40 if self._on_row_menu is not None else 0)

    def _header_alignment(self, col: GridColumn):
        if self._center_cells or col.align == "center":
            return ft.MainAxisAlignment.CENTER
        return ft.MainAxisAlignment.END if col.align == "end" else ft.MainAxisAlignment.START

    @staticmethod
    def _header_color(col: GridColumn) -> str | None:
        role = col.color_role if isinstance(col.color_role, str) else None
        token = _COLOR_ROLE_TOKENS.get(role or "")
        if token is None:
            token = {"money": "PRIMARY", "number": "PURPLE"}.get(col.kind)
        return getattr(Colors, token) if token else None

    @staticmethod
    def _cell_color(col: GridColumn, value, row: dict) -> str | None:
        role: ColorRole | None = col.color_role
        if callable(role):
            role = role(value, row)
        if role == "signed":
            try:
                number = float(value or 0)
            except (TypeError, ValueError):
                number = 0
            role = "success" if number > 0 else "danger" if number < 0 else None
        token = _COLOR_ROLE_TOKENS.get(role or "")
        return getattr(Colors, token) if token else None

    def _header_cell(self, col: GridColumn) -> ft.Control:
        # Uniform black header bar with pure-white bold labels (requested), so
        # every table header reads the same regardless of column role.
        label = ft.Text(
            col.label,
            size=12,
            weight=ft.FontWeight.W_700,
            color=Colors.HEADER_TEXT,
            max_lines=1,
            overflow=ft.TextOverflow.ELLIPSIS,
        )
        sortable = self._on_sort is not None and col.sortable
        if not sortable:
            inner: ft.Control = label
        else:
            arrow = None
            if self._sort_key == col.key:
                arrow = ft.Icon(
                    ft.Icons.ARROW_UPWARD if self._sort_dir == "asc" else ft.Icons.ARROW_DOWNWARD,
                    size=13,
                    color=Colors.HEADER_TEXT,
                )
            inner = ft.Row(
                [label] + ([arrow] if arrow is not None else []),
                spacing=4,
                alignment=self._header_alignment(col),
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            )
        return ft.Container(
            inner,
            height=self._header_height,
            alignment=self._col_align(col),
            padding=ft.padding.symmetric(horizontal=12),
            bgcolor=Colors.HEADER_BG,
            tooltip=(col.tooltip or (f"ترتيب حسب {col.label}" if sortable else None)),
            ink=bool(sortable),
            on_click=(lambda _, c=col: self._header_click(c)) if sortable else None,
            border=ft.border.only(right=self._vline_side()) if self._vertical_lines else None,
            **self._cell_kwargs(col),
        )

    def _header_cells(self) -> list[ft.Control]:
        cells: list[ft.Control] = []
        if self._on_row_expand is not None:
            cells.append(ft.Container(width=32, height=self._header_height, border=self._vline_border()))
        if self._selectable:
            self._select_all_button = ft.IconButton(
                icon=ft.Icons.CHECK_BOX_OUTLINE_BLANK,
                icon_size=18,
                icon_color=Colors.HEADER_TEXT,
                tooltip="تحديد الكل",
                on_click=lambda _: self._toggle_all(),
            )
            cells.append(
                ft.Container(
                    self._select_all_button,
                    width=40,
                    height=self._header_height,
                    alignment=ft.alignment.center,
                    border=self._vline_border(),
                )
            )
        for col in self._columns:
            cells.append(self._header_cell(col))
        trail = self._trailing_width()
        if trail:
            cells.append(ft.Container(width=trail, height=self._header_height, border=self._vline_border()))
        return cells

    def _build_header(self) -> ft.Container:
        self._header = ft.Container(
            ft.Row(self._header_cells(), spacing=0, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            bgcolor=Colors.HEADER_BG,
            border=ft.border.only(bottom=ft.BorderSide(2, self._gridline_color())),
        )
        return self._header

    def _refresh_header(self) -> None:
        header = self._header
        if header is None:
            return
        header.content = ft.Row(self._header_cells(), spacing=0, vertical_alignment=ft.CrossAxisAlignment.CENTER)
        self._safe_update(header)

    def _header_click(self, col: GridColumn) -> None:
        """Cycle a column through ascending -> descending -> unsorted.

        Sorting itself stays in the view: it owns the full (unpaginated)
        result set, so sorting here would only reorder the visible page.
        """
        if self._on_sort is None or not col.sortable:
            return
        if self._sort_key != col.key:
            self._sort_key, self._sort_dir = col.key, "asc"
        elif self._sort_dir == "asc":
            self._sort_dir = "desc"
        else:
            self._sort_key, self._sort_dir = None, None
        self._refresh_header()
        self._on_sort(self._sort_key, self._sort_dir)

    def set_sort(self, key: str | None, direction: str | None = None) -> None:
        """Update the sort indicator without invoking the view callback."""
        self._sort_key = key
        self._sort_dir = direction if key else None
        self._refresh_header()

    def set_group_by(self, hook: Callable[[dict], str | None] | None) -> None:
        """Turn the labelled group banners on/off (e.g. date buckets).

        Views disable grouping while an explicit column sort is active,
        since banners only make sense over a meaningful row order.
        """
        if hook is self._group_by:
            return
        self._group_by = hook
        self._render_body()
        self._safe_update(self._body)

    def set_hidden_keys(self, keys: set[str] | frozenset[str] | list[str]) -> None:
        """Show/hide columns by key (column-visibility menu), preserving rows."""
        valid = {k for k in keys if any(c.key == k for c in self._all_columns)}
        if valid == self._hidden_keys:
            return
        self._hidden_keys = valid
        self._columns = [c for c in self._all_columns if c.key not in self._hidden_keys]
        if self._phone_card is not None:
            self._phone_card.width = self._phone_width()
            self._safe_update(self._phone_card)
        self.nav = GridNavigator(self._columns, len(self._rows))
        self._range_anchor = None
        self._painted_selection.clear()
        self._prev_cell = None
        self._refresh_header()
        self._render_body()
        self._refresh_footer()
        self._safe_update(self._body)

    @property
    def hidden_keys(self) -> set[str]:
        return set(self._hidden_keys)

    def visible_keys(self) -> list[str]:
        return [c.key for c in self._columns]

    def _cell_text(self, r: int, c: int) -> str:
        col = self._columns[c]
        row = self._rows[r]
        value = row.get(col.key)
        text = ""
        if self._formatter is not None:
            out = self._formatter(col, value, row)
            if isinstance(out, tuple) and out:
                text = str(out[0])
            elif isinstance(out, ft.Control):
                text = ""
            elif out is not None:
                text = str(out)
        if not text:
            text = _default_text(col, value)
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def _copy_selection(self) -> None:
        """Copy the selected rectangle as tab-separated display values."""
        if self._page is None or not self._rows or not self._columns:
            return
        selected = self._selection_cells()
        row_start = min(row for row, _ in selected)
        row_end = max(row for row, _ in selected)
        col_start = min(col for _, col in selected)
        col_end = max(col for _, col in selected)
        output = io.StringIO()
        writer = csv.writer(output, delimiter="\t", lineterminator="\n")
        for row in range(row_start, row_end + 1):
            writer.writerow([self._cell_text(row, col) for col in range(col_start, col_end + 1)])
        try:
            self._page.set_clipboard(output.getvalue().rstrip("\n"))
        except Exception as exc:
            self._report_edit_error(f"تعذر نسخ الخلايا: {exc}")

    def _paste_from_clipboard(self) -> None:
        if self._page is None:
            return
        try:
            text = self._page.get_clipboard()
        except Exception as exc:
            self._report_edit_error(f"تعذرت قراءة الحافظة: {exc}")
            return
        if not text:
            return
        try:
            matrix = list(csv.reader(io.StringIO(text), delimiter="\t"))
        except csv.Error as exc:
            self._report_edit_error(f"تنسيق الحافظة غير صالح: {exc}")
            return
        if matrix and not any(matrix[-1]) and text.endswith(("\n", "\r")):
            matrix.pop()
        self._paste_matrix(matrix)

    def _paste_matrix(self, matrix: list[list[str]]) -> bool:
        if not matrix or not any(matrix):
            return False
        start_row, start_col = self.nav.cell
        if start_row + len(matrix) > len(self._rows) or start_col + max(map(len, matrix), default=0) > len(self._columns):
            self._report_edit_error("النطاق المنسوخ يتجاوز حدود الجدول")
            return False

        changes: list[tuple[int, str, object]] = []
        parser = self._parser or _default_parser
        for row_offset, values in enumerate(matrix):
            row_index = start_row + row_offset
            staged_row = dict(self._rows[row_index])
            for col_offset, text in enumerate(values):
                col_index = start_col + col_offset
                col = self._columns[col_index]
                if not col.editable:
                    continue
                try:
                    value = self._parse_pasted_value(col, text, row_index, parser, staged_row)
                except Exception as exc:
                    self._report_edit_error(f"قيمة غير صالحة في الصف {row_index + 1}، عمود «{col.label}»: {exc}")
                    return False
                staged_row[col.key] = value
                if self._rows[row_index].get(col.key) != value:
                    changes.append((row_index, col.key, value))
        if not changes:
            return True
        return self._apply_user_changes(changes, record_history=True)

    def _parse_pasted_value(self, col: GridColumn, text: str, row_index: int, parser, row_values: dict) -> object:
        if col.kind == "picker":
            clean = text.strip()
            if not clean:
                return None
            options = self._picker_options(col, row_values) if self._picker_options else []
            exact = []
            for value, label in options:
                if (clean == str(label) or clean == str(value)) and not any(value == match for match in exact):
                    exact.append(value)
            if not exact and " · " not in clean:
                for value, label in options:
                    if clean == str(label).split(" · ", 1)[0] and not any(value == match for match in exact):
                        exact.append(value)
            if len(exact) == 1:
                return exact[0]
            if len(exact) > 1:
                raise ValueError("الاسم متكرر؛ انسخ القيمة المميزة من القائمة")
            raise ValueError("لا تطابق مادة أو وحدة متاحة")
        return self._parse_value(col, text, parser)

    @staticmethod
    def _parse_value(col: GridColumn, text: str, parser) -> object:
        value = parser(col, text)
        if col.kind in ("number", "money"):
            try:
                finite = math.isfinite(float(value))
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("أدخل رقمًا صالحًا") from exc
            if not finite:
                raise ValueError("أدخل رقمًا محدودًا")
        return value

    def _report_edit_error(self, message: str) -> None:
        if self._on_edit_error is not None:
            self._on_edit_error(message)
            return
        if self._page is not None:
            try:
                self._page.open(ft.SnackBar(content=ft.Text(message)))
                return
            except Exception:
                pass
        logging.getLogger(__name__).warning("%s", message)

    def _row_snapshots(self, row_indices: set[int]) -> dict[int, dict]:
        return {index: dict(self._rows[index]) for index in row_indices if 0 <= index < len(self._rows)}

    def _apply_user_changes(self, changes: list[tuple[int, str, object]], *, record_history: bool, edit_sound: bool = True) -> bool:
        snapshots = self._row_snapshots({row for row, _, _ in changes})
        applied = False
        try:
            for row_index, key, value in changes:
                row = self._rows[row_index]
                old = row.get(key)
                if old == value:
                    continue
                row[key] = value
                applied = True
                if self._on_cell_commit is not None:
                    self._on_cell_commit(row_index, key, value)
        except Exception as exc:
            self._restore_rows(snapshots)
            self._report_edit_error(f"تعذر تطبيق التعديل: {exc}")
            return False

        if record_history:
            recorded: list[tuple[int, str, object, object]] = []
            for row_index, before in snapshots.items():
                after = self._rows[row_index]
                keys = list(before)
                keys.extend(key for key in after if key not in before)
                recorded.extend(
                    (row_index, key, before.get(key), after.get(key))
                    for key in keys
                    if before.get(key) != after.get(key)
                )
            self._record_history(recorded)
        if applied and edit_sound:
            self._notify_cell_edited()
        # Fast path: an ordinary cell edit only changes its own row. Rebuilding
        # the entire body made every keystroke/Enter O(rows) (hundreds of ms on
        # long invoices); repaint just the touched row(s) instead. Grouping is
        # the one case that can move a row between banners, so fall back there.
        changed_rows = sorted({row for row, _, _ in changes})
        if self._group_by is None and self._cell_boxes and changed_rows:
            changed_set = set(changed_rows)
            for r in changed_rows:
                self._render_row(r)
            # A view's row_bg hook can depend on other rows (e.g. duplicate
            # barcode detection); refresh those cheap attributes in one update.
            if self._row_bg is not None:
                for r, box in enumerate(self._row_boxes):
                    if r not in changed_set:
                        box.bgcolor = self._row_bg_for(r)
            self._safe_update(self._body)
        else:
            self._render_body()
            self._safe_update(self._body)
        return True

    def _play_cue(self, kind: str) -> None:
        """Best-effort sound cue for a grid interaction."""
        if self._page is None:
            return
        try:
            from nano_offline.core import sound

            sound.play(self._page, kind)
        except Exception:
            pass

    def _notify_cell_edited(self) -> None:
        """Play the short 'cell commit' cue for a real edit (best-effort).

        Centralised here so every editable grid gets it without each view
        wiring it; the picker path suppresses it separately (it plays the
        distinct 'pick' cue from the view instead).
        """
        self._play_cue("cell")

    def _notify_cell_selected(self) -> None:
        """Short cue when the active cell moves (click / arrows / Enter / Tab)."""
        self._play_cue("cell")

    def _notify_line_added(self) -> None:
        """Cue when a new blank row is appended to an editable grid."""
        self._play_cue("line_add")

    def _restore_rows(self, snapshots: dict[int, dict]) -> None:
        changed: list[tuple[int, str, object]] = []
        for row_index, before in snapshots.items():
            current = self._rows[row_index]
            keys = set(current) | set(before)
            changed.extend((row_index, key, before.get(key)) for key in keys if current.get(key) != before.get(key))
            self._rows[row_index] = dict(before)
        if self._on_cell_commit is not None:
            for row_index, key, value in reversed(changed):
                try:
                    self._on_cell_commit(row_index, key, value)
                except Exception:
                    logging.getLogger(__name__).exception("Failed to persist grid rollback for %s", key)
        self._render_body()
        self._safe_update(self._body)

    def _record_history(self, changes: list[tuple[int, str, object, object]]) -> None:
        if not changes:
            return
        self._history = self._history[: self._history_cursor]
        self._history.append(changes)
        if len(self._history) > _HISTORY_LIMIT:
            self._history.pop(0)
        self._history_cursor = len(self._history)

    def _replay_history(self, *, redo: bool) -> bool:
        if redo:
            if self._history_cursor >= len(self._history):
                return False
            entry = self._history[self._history_cursor]
            changes = [(row, key, new if redo else old) for row, key, old, new in entry]
        else:
            if self._history_cursor <= 0:
                return False
            entry = self._history[self._history_cursor - 1]
            changes = [(row, key, old) for row, key, old, _new in entry]
        if not self._apply_user_changes(changes, record_history=False, edit_sound=False):
            return False
        self._history_cursor += 1 if redo else -1
        return True

    def _display(self, col: GridColumn, value, row: dict) -> ft.Control:
        if self._formatter is not None:
            try:
                out = self._formatter(col, value, row)
            except Exception:
                # A view formatter bug must never freeze the grid: fall back to
                # the raw value instead of raising mid-render (which used to
                # leave an inline editor stuck open when a commit re-rendered
                # the row).
                logging.getLogger(__name__).exception("cell formatter failed for column %s", col.key)
                return self._text(col, _default_text(col, value), row=row, value_raw=value)
            if isinstance(out, ft.Control):
                return out
            if isinstance(out, tuple) and len(out) == 3:
                text, fg, bg = out
                return status_pill(str(text), fg, bg, size=10)
            if out is None:
                return self._text(col, _default_text(col, value), row=row, value_raw=value)
            return self._text(col, str(out), row=row, value_raw=value)
        return self._text(col, _default_text(col, value), row=row, value_raw=value)

    def _text(self, col: GridColumn, value, *, row: dict | None = None, value_raw=None) -> ft.Text:
        """Cell text: near-black (readable in both modes) and bold per the
        Admin > المظهر global-bold switch; money/number stay medium when the
        global bold is off so figures still read as a tidy block."""
        if self._cell_bold:
            weight = ft.FontWeight.W_700
        elif col.kind in ("money", "number"):
            weight = ft.FontWeight.W_600
        else:
            weight = None
        return ft.Text(
            str(value), size=12.5, color=Colors.TEXT_PRIMARY, weight=weight,
            max_lines=1, overflow=ft.TextOverflow.ELLIPSIS,
        )

    def _make_cell(self, r: int, c: int, col: GridColumn, row: dict) -> ft.Container:
        box = ft.Container(
            self._display(col, row.get(col.key), row),
            height=self._row_height,
            alignment=self._col_align(col),
            padding=ft.padding.symmetric(horizontal=12),
            border_radius=0,
            bgcolor=self._cell_bg_for(r, c),
            border=self._vline_border(),
            on_click=lambda _, rr=r, cc=c: self._on_cell_click(rr, cc),
            on_hover=lambda e, rr=r, cc=c: self._on_cell_hover(e, rr, cc),
            **self._cell_kwargs(col),
        )
        self._style_cell_selection(r, c, box)
        self._cell_boxes[(r, c)] = box
        return box

    def _check_cell(self, r: int) -> ft.Control:
        button = ft.IconButton(
            icon=ft.Icons.CHECK_BOX if r in self._checked else ft.Icons.CHECK_BOX_OUTLINE_BLANK,
            icon_size=18,
            icon_color=Colors.PRIMARY if r in self._checked else Colors.TEXT_FAINT,
            tooltip="تحديد الصف",
            on_click=lambda _, rr=r: self._toggle_check(rr),
        )
        self._check_buttons.append(button)
        return ft.Container(button, width=40, height=self._row_height, alignment=ft.alignment.center, border=self._vline_border())

    def _menu_items(self, row: dict) -> list[ft.Control]:
        items: list[ft.Control] = []
        if self._on_row_menu is None:
            return items
        for entry in self._on_row_menu(row):
            if entry is None:
                # This Flet version has no PopupMenuDivider; separators are
                # simply skipped.
                continue
            label, icon, callback = entry[0], entry[1], entry[2]
            items.append(
                ft.PopupMenuItem(
                    text=label,
                    icon=icon,
                    on_click=lambda _, cb=callback: cb(),
                )
            )
        return items

    def _make_row(self, r: int, row: dict) -> ft.Container:
        cells: list[ft.Control] = []
        if self._on_row_expand is not None:
            expanded = r in self._expanded
            cells.append(
                ft.Container(
                    ft.IconButton(
                        icon=ft.Icons.KEYBOARD_ARROW_UP_ROUNDED if expanded else ft.Icons.KEYBOARD_ARROW_DOWN_ROUNDED,
                        icon_size=16,
                        icon_color=Colors.TEXT_FAINT,
                        tooltip="تفاصيل سريعة",
                        on_click=lambda _, rr=r: self._toggle_expand(rr),
                    ),
                    width=32,
                    height=self._row_height,
                    alignment=ft.alignment.center,
                    border=self._vline_border(),
                )
            )
        if self._selectable:
            cells.append(self._check_cell(r))
        cells.extend(self._make_cell(r, c, col, row) for c, col in enumerate(self._columns))
        if self._on_row_activate is not None:
            cells.append(
                ft.Container(
                    ft.IconButton(
                        icon=self._activate_icon,
                        icon_size=16,
                        icon_color=Colors.TEXT_FAINT,
                        tooltip=self._activate_tooltip,
                        on_click=lambda _, rr=r: self.activate_row(rr),
                    ),
                    width=48,
                    height=self._row_height,
                    alignment=ft.alignment.center,
                    border=self._vline_border(),
                )
            )
        if self._on_row_menu is not None:
            cells.append(
                ft.Container(
                    ft.PopupMenuButton(
                        icon=ft.Icons.MORE_VERT,
                        icon_size=16,
                        icon_color=Colors.TEXT_FAINT,
                        tooltip="إجراءات",
                        items=self._menu_items(row),
                    ),
                    width=40,
                    height=self._row_height,
                    alignment=ft.alignment.center,
                    border=self._vline_border(),
                )
            )
        box = ft.Container(
            ft.Row(cells, spacing=0, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            key=f"{self._uid}-r{r}",
            border=ft.border.only(bottom=ft.BorderSide(1, self._gridline_color())),
            bgcolor=self._row_bg_for(r),
            on_hover=lambda e, rr=r: self._on_row_hover(e, rr),
        )
        self._row_boxes.append(box)
        return box

    def _row_bg_for(self, r: int) -> str:
        """Zebra stripe: a faint tint on alternate rows aids horizontal
        tracking across a wide table without the heavier card borders.

        A view-supplied ``row_bg`` hook (e.g. overdue invoices, out-of-stock
        items) wins over the stripe, and an explicit check-mark selection
        wins over both.
        """
        if r in self._checked:
            return Colors.PRIMARY_BG
        if self._row_bg is not None and 0 <= r < len(self._rows):
            try:
                tint = self._row_bg(self._rows[r])
            except Exception:
                tint = None
            if tint:
                return tint
        # Column tinting already bands the table vertically; a zebra stripe
        # on top of it would just muddy both, so skip the stripe in that mode.
        if self._striped and not self._column_tint and r % 2 == 1:
            return Colors.BACKGROUND_ALT
        return Colors.WHITE

    def _toggle_expand(self, r: int) -> None:
        if r in self._expanded:
            self._expanded.discard(r)
        else:
            self._expanded.add(r)
        self._render_body()
        self._safe_update(self._body)

    def _group_banner(self, label: str) -> ft.Control:
        return ft.Container(
            ft.Text(label, size=11, weight=ft.FontWeight.W_700, color=Colors.TEXT_SECONDARY),
            height=30,
            padding=ft.padding.symmetric(horizontal=14),
            alignment=ft.alignment.center_right,
            bgcolor=Colors.BACKGROUND,
            border=ft.border.only(top=ft.BorderSide(1, Colors.BORDER), bottom=ft.BorderSide(1, Colors.BORDER)),
        )

    def _build_footer(self) -> ft.Control | None:
        if not self._footer_values:
            return None
        cells: list[ft.Control] = []
        if self._on_row_expand is not None:
            cells.append(ft.Container(width=32, height=self._header_height, border=self._vline_border()))
        if self._selectable:
            cells.append(ft.Container(width=40, height=self._header_height, border=self._vline_border()))
        from nano_offline.components.amount_chip import chip_colors

        role_chip = {
            # Money (a total) reads gold; an outstanding/remaining figure reads
            # red so the two never look alike.
            "success": "success", "danger": "due", "warning": "due",
            "gold": "gold", "primary": "primary", "purple": "primary",
        }
        for col in self._columns:
            text = str(self._footer_values.get(col.key, "") or "")
            chip = None
            if self._column_tint and text:
                role = self._col_role_name(col)
                if role:
                    chip = chip_colors(role_chip.get(role, "neutral"))
            if chip:
                # A rounded, filled pill (not a full-height block) so each
                # figure reads as its own coloured rectangle, like the POS
                # total / home cash-movement chips.
                inner: ft.Control = ft.Container(
                    ft.Text(text, size=12, weight=ft.FontWeight.BOLD, color=chip[1]),
                    bgcolor=chip[0],
                    border_radius=Radius.SM,
                    padding=ft.padding.symmetric(horizontal=10, vertical=5),
                    alignment=ft.alignment.center,
                )
            else:
                inner = ft.Container(
                    ft.Text(text, size=12, weight=ft.FontWeight.BOLD, color=Colors.TEXT_PRIMARY),
                    padding=ft.padding.symmetric(horizontal=12),
                    alignment=self._col_align(col),
                )
            cells.append(
                ft.Container(
                    inner,
                    height=self._header_height,
                    alignment=self._col_align(col),
                    padding=ft.padding.symmetric(horizontal=6),
                    border=self._vline_border(),
                    **self._cell_kwargs(col),
                )
            )
        trail = self._trailing_width()
        if trail:
            cells.append(ft.Container(width=trail, height=self._header_height, border=self._vline_border()))
        return ft.Container(
            ft.Row(cells, spacing=0, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            bgcolor=Colors.BACKGROUND_ALT,
            border=ft.border.only(top=ft.BorderSide(2, self._gridline_color())),
        )

    def _refresh_footer(self) -> None:
        footer = self._build_footer()
        self._footer_slot.content = footer
        self._footer_slot.visible = footer is not None
        self._safe_update(self._footer_slot)

    def _render_body(self) -> None:
        self._cell_boxes.clear()
        self._row_boxes.clear()
        self._check_buttons.clear()
        self._edit_field = None
        # Clamp the cursor to the new row count *before* building cells so the
        # active-column highlight lands on a real cell.
        self.nav.set_rows(len(self._rows))
        controls: list[ft.Control] = []
        if self._top_row is not None:
            controls.append(self._top_row)
        if not self._rows:
            controls.append(
                ft.Container(
                    ft.Column(
                        [
                            ft.Container(
                                ft.Icon(ft.Icons.TABLE_ROWS_OUTLINED, size=28, color=Colors.PRIMARY),
                                width=62,
                                height=62,
                                bgcolor=Colors.PRIMARY_BG,
                                border_radius=31,
                                alignment=ft.alignment.center,
                            ),
                            ft.Text(self._empty_text, size=13, color=Colors.TEXT_SECONDARY),
                        ],
                        spacing=12,
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    padding=ft.padding.symmetric(vertical=52, horizontal=20),
                    alignment=ft.alignment.center,
                )
            )
        else:
            last_group: str | None = None
            for r, row in enumerate(self._rows):
                if self._group_by is not None:
                    try:
                        group = self._group_by(row)
                    except Exception:
                        group = None
                    if group and group != last_group:
                        controls.append(self._group_banner(str(group)))
                        last_group = str(group)
                controls.append(self._make_row(r, row))
                if self._picker_panel is not None and r == self._picker_row:
                    controls.append(self._picker_panel)
                if r in self._expanded and self._on_row_expand is not None:
                    try:
                        panel = self._on_row_expand(row)
                    except Exception:
                        panel = None
                    if panel is not None:
                        controls.append(
                            ft.Container(
                                panel,
                                padding=ft.padding.only(left=56, right=16, top=8, bottom=10),
                                bgcolor=Colors.BACKGROUND,
                                border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
                            )
                        )
        try:
            self._body.build_controls_on_demand = len(self._rows) > _ON_DEMAND_THRESHOLD
        except Exception:
            pass
        self._body.controls = controls
        self._painted_selection = self._selection_cells() if self._cell_boxes else set()
        self._prev_cell = self.nav.cell if self._cell_boxes else None
        self._sync_select_all()

    # ---------------------------------------------------------------- reload
    def row_at(self, index: int) -> dict | None:
        if 0 <= index < len(self._rows):
            return self._rows[index]
        return None

    def set_rows(self, rows: list[dict]) -> None:
        # Views call this on every refresh (data unchanged on most of them,
        # e.g. after set_hidden_keys/set_group_by bookkeeping). Rebuilding
        # the body for identical data is the dominant cost of a refresh
        # (~33ms per 60 rows, measured), so bail out early -- and keep the
        # user's expansion/selection state to boot.
        incoming = [dict(r) for r in rows]
        if incoming == self._rows:
            return
        self._rows = incoming
        self._history.clear()
        self._history_cursor = 0
        self._range_anchor = None
        self._painted_selection.clear()
        # A new result set (search/filter/sort) invalidates old row indices.
        self._checked.clear()
        self._expanded.clear()
        self._render_body()
        self._safe_update(self._body)
        self._emit_selection()
        # An editable grid is an entry surface: arm it as soon as it has data
        # so Enter/Tab (and type-to-edit) work immediately -- exactly like the
        # items bulk sheet, which arms through add_row. Read-only list grids
        # (no editable columns) stay unarmed until a click, so their row
        # navigation/activation is unchanged.
        if any(col.editable for col in self._all_columns):
            self._armed = True

    def append_rows(self, rows: list[dict]) -> None:
        """Append a page of rows without rebuilding the ones already shown.

        Used by infinite-scroll paging so scrolling down grows the table in
        O(page) instead of re-rendering every row (which also reset the scroll
        position). Falls back to a full rebuild only when the grid groups rows.
        """
        new = [dict(r) for r in rows]
        if not new:
            return
        start = len(self._rows)
        self._rows.extend(new)
        self.nav.set_rows(len(self._rows))
        try:
            self._body.build_controls_on_demand = len(self._rows) > _ON_DEMAND_THRESHOLD
        except Exception:
            pass
        if self._group_by is not None:
            self._render_body()
            self._safe_update(self._body)
            return
        try:
            added = [self._make_row(start + i, row) for i, row in enumerate(new)]
            self._body.controls.extend(added)
        except Exception:
            self._render_body()
        self._sync_select_all()
        self._safe_update(self._body)

    def _on_body_scroll(self, e) -> None:
        if self._on_load_more is None:
            return
        try:
            pixels = float(getattr(e, "pixels", 0) or 0)
            maxse = float(getattr(e, "max_scroll_extent", 0) or 0)
            vd = float(getattr(e, "viewport_dimension", 0) or 0)
        except Exception:
            return
        if maxse <= 0:
            return
        if (maxse - pixels) <= max(160.0, vd * 0.6):
            try:
                self._on_load_more()
            except Exception:
                pass

    def start_editing(self, *, row: int = 0, key: str | None = None) -> None:
        """Focus (and open the editor for) a cell — used to begin fast entry."""
        col = 0
        if key is not None:
            for i, c in enumerate(self._columns):
                if c.key == key:
                    col = i
                    break
        else:
            editable = self.nav.editable_cols
            col = editable[0] if editable else 0
        if not self._rows:
            return
        row = max(0, min(int(row), len(self._rows) - 1))
        self.nav.select(row, col)
        self._paint_selection()
        self._notify_cell_selected()
        if self.nav.is_editable:
            self._begin_edit()
        self._scroll_row_into_view(row)

    def set_row_height(self, height: int) -> None:
        """Switch density ("comfortable" 48px vs "compact" 36px)."""
        self._row_height = max(28, int(height))
        self._render_body()
        self._safe_update(self._body)

    def refresh_display(self) -> None:
        """Re-render cells for the current rows without changing the data.

        ``set_rows`` skips work when the data is unchanged, but a view may still
        need a repaint when external display state changes (e.g. the currency a
        formatter uses). Rebuilds the body and repaints the selection, leaving
        row data, history and selection intact.
        """
        self._render_body()
        self._safe_update(self._body)
        self._paint_selection()

    @property
    def rows(self) -> list[dict]:
        """Snapshot of the current data (copies, so callers can't mutate it)."""
        return [dict(r) for r in self._rows]

    def set_footer(self, values: dict[str, str] | None) -> None:
        """Show a bold summary row (e.g. column totals) under the data.

        ``values`` maps a column key to the text shown in that column's
        footer cell. Pass ``None`` to remove the footer.
        """
        self._footer_values = dict(values) if values else None
        self._refresh_footer()

    def add_row(self, row: dict | None = None) -> int:
        """Append a (blank) row, move the cursor to its first editable cell
        and arm the grid. Returns the new row's index.

        Used by the bulk-entry sheets: the user keeps appending rows and
        saves the whole batch at once, so a blank row must be ready for
        typing without a click.
        """
        blank = {col.key: "" for col in self._all_columns}
        if row:
            # Only keep keys that map to real columns, so a stray field can
            # never leak into the row that gets saved.
            blank.update({k: v for k, v in row.items() if k in blank})
        self._rows.append(blank)
        index = len(self._rows) - 1
        # Resize the model *before* selecting, otherwise select() clamps the
        # cursor against the old (one-shorter) row count.
        self.nav.set_rows(len(self._rows))
        editable = self.nav.editable_cols
        self.nav.select(index, editable[0] if editable else 0)
        self._armed = True
        self._range_anchor = None
        self._prev_cell = None
        self._render_body()
        self._safe_update(self._body)
        self._scroll_row_into_view(index)
        self._notify_line_added()
        return index

    def remove_row(self, index: int) -> None:
        """Drop a row (e.g. a blank entry the user no longer wants)."""
        if not (0 <= index < len(self._rows)):
            return
        del self._rows[index]
        self._history.clear()
        self._history_cursor = 0
        self._range_anchor = None
        self._painted_selection.clear()
        self._checked = {i if i < index else i - 1 for i in self._checked if i != index}
        self.nav.editing = False
        self._render_body()
        self._safe_update(self._body)
        self._emit_selection()

    def arm(self) -> None:
        """Enable keyboard navigation without requiring an initial click."""
        self._armed = True
        self._shortcuts_enabled = True

    def move_to(self, row: int, key: str | None = None, *, edit: bool = False) -> None:
        """Select a cell programmatically (used after a barcode scan).

        Passing ``key`` targets that column (falling back to the current one if
        it is hidden); ``edit=True`` opens its editor. Does not open an editor
        by default, so consecutive scans keep flowing through ``on_barcode``.
        """
        if not self._rows:
            return
        col = self.nav.col
        if key is not None:
            try:
                col = [c.key for c in self._columns].index(key)
            except ValueError:
                pass
        try:
            row = int(row)
        except (TypeError, ValueError):
            return
        row = max(0, min(row, len(self._rows) - 1))
        self.nav.select(row, col)
        self._paint_selection()
        self._notify_cell_selected()
        self._scroll_row_into_view(row)
        if edit:
            self._begin_edit()

    def set_cell(self, index: int, key: str, value, *, notify: bool = True) -> None:
        """Write ``value`` into one cell and repaint its row.

        Used by picker cells and by view callbacks that update dependent cells.
        """
        if not (0 <= index < len(self._rows)):
            return
        row = self._rows[index]
        old = row.get(key)
        if value == old:
            return
        row[key] = value
        if notify and self._on_cell_commit is not None:
            try:
                self._on_cell_commit(index, key, value)
            except Exception:
                row[key] = old
        self._render_row(index)
        self._safe_update(self._body)

    # ---------------------------------------------------------- multi-select
    def _toggle_check(self, r: int) -> None:
        if r in self._checked:
            self._checked.discard(r)
        else:
            self._checked.add(r)
        self._paint_check(r)
        self._sync_select_all()
        self._emit_selection()

    def _toggle_all(self) -> None:
        if self._rows and len(self._checked) == len(self._rows):
            self._checked.clear()
        else:
            self._checked = set(range(len(self._rows)))
        for r in range(len(self._rows)):
            self._paint_check(r)
        self._sync_select_all()
        self._emit_selection()

    def _paint_check(self, r: int) -> None:
        checked = r in self._checked
        if 0 <= r < len(self._check_buttons):
            button = self._check_buttons[r]
            button.icon = ft.Icons.CHECK_BOX if checked else ft.Icons.CHECK_BOX_OUTLINE_BLANK
            button.icon_color = Colors.PRIMARY if checked else Colors.TEXT_FAINT
            self._safe_update(button)
        if 0 <= r < len(self._row_boxes):
            box = self._row_boxes[r]
            box.bgcolor = self._row_bg_for(r)
            self._safe_update(box)

    def _sync_select_all(self) -> None:
        if self._select_all_button is None:
            return
        self._select_all_button.icon = (
            ft.Icons.CHECK_BOX
            if self._rows and len(self._checked) == len(self._rows)
            else ft.Icons.CHECK_BOX_OUTLINE_BLANK
        )
        self._safe_update(self._select_all_button)

    def selected_rows(self) -> list[dict]:
        return [dict(self._rows[i]) for i in sorted(self._checked) if 0 <= i < len(self._rows)]

    def clear_selection(self) -> None:
        self._checked.clear()
        for r in range(len(self._rows)):
            self._paint_check(r)
        self._sync_select_all()
        self._emit_selection()

    def _emit_selection(self) -> None:
        if self._on_selection_change is None:
            return
        try:
            self._on_selection_change(self.selected_rows())
        except Exception:
            pass

    # ------------------------------------------------------------- selection
    def _hover_bg(self, r: int, c: int) -> str:
        """A slightly darker shade of the cell's own background for hover."""
        base = self._cell_bg_for(r, c) or Colors.WHITE
        try:
            return shade(base, 0.08)
        except Exception:
            return Colors.BACKGROUND_ALT

    def _on_cell_hover(self, e, r: int, c: int) -> None:
        # The active/selected cell keeps its highlight; other cells darken on
        # hover and restore their column tint on leave.
        if (r, c) == self.nav.cell or (r, c) in self._selection_cells():
            return
        box = self._cell_boxes.get((r, c))
        if box is None:
            return
        if str(getattr(e, "data", "")).lower() == "true":
            box.bgcolor = self._hover_bg(r, c)
        else:
            box.bgcolor = self._cell_bg_for(r, c)
        self._safe_update(box)

    def _clear_text_focus(self) -> None:
        try:
            if self._page is not None:
                self._page._nano_text_focus = False
        except Exception:
            pass

    def _on_cell_click(self, r: int, c: int) -> None:
        col = self._columns[c] if 0 <= c < len(self._columns) else None
        if (
            self._on_row_activate is not None
            and col is not None
            and not col.editable
            and self._edit_field is None
            and self._picker_control is None
        ):
            # Any click on the row opens its details, not only the dedicated
            # open icon. Editable columns keep click-to-edit so inline editing
            # (bulk sheets) is unaffected -- those grids don't set
            # on_row_activate anyway.
            self.activate_row(r)
            return
        self._clear_text_focus()
        self._last_commit_time = 0.0  # a click is fresh intent, not a duplicate
        if self._picker_control is not None and self.nav.cell != (r, c):
            self._cancel_picker()
        had_range = self._range_anchor is not None
        self._range_anchor = None
        if had_range and self.nav.cell == (r, c):
            self._paint_selection()
        was_armed = self._armed
        self._armed = True
        self._shortcuts_enabled = True
        if self.nav.cell == (r, c):
            # First click on an already-active cell only arms the grid;
            # a second click opens the editor (click-to-select, click-again
            # -to-edit -- so the default-highlighted first cell doesn't pop
            # an editor on the very first click).
            if was_armed and self._edit_field is None and self._picker_control is None and self.nav.is_editable:
                self._begin_edit()
            return
        self.nav.select(r, c)
        self._paint_selection()
        self._notify_cell_selected()

    def disarm(self) -> None:
        """Stop handling navigation keys (e.g. while a view's search box has
        focus) until the user clicks a cell again."""
        self._armed = False
        self._shortcuts_enabled = False

    def _on_row_hover(self, e: ft.ControlEvent, r: int) -> None:
        # Do not fight the active row's own highlight.
        if self.nav.row == r:
            return
        box = self._row_boxes[r]
        box.bgcolor = Colors.PRIMARY_BG if e.data == "true" else self._row_bg_for(r)
        self._safe_update(box)

    def _paint_selection(self) -> None:
        selected = self._selection_cells()
        targets = self._painted_selection | selected
        if self._prev_cell is not None:
            targets.add(self._prev_cell)
        for (r, c) in targets:
            box = self._cell_boxes.get((r, c))
            if box is None:
                continue
            self._style_cell_selection(r, c, box)
            self._safe_update(box)
        self._painted_selection = selected
        self._prev_cell = self.nav.cell
        # Keyboard navigation must never leave the active cell past the
        # viewport's bottom edge -- follow it with the scroll.
        self._scroll_row_into_view(self.nav.row)

    def _selection_cells(self) -> set[tuple[int, int]]:
        if self._range_anchor is None:
            return {self.nav.cell}
        anchor_row, anchor_col = self._range_anchor
        row_start, row_end = sorted((anchor_row, self.nav.row))
        col_start, col_end = sorted((anchor_col, self.nav.col))
        return {(row, col) for row in range(row_start, row_end + 1) for col in range(col_start, col_end + 1)}

    def _style_cell_selection(self, row: int, col: int, box: ft.Container) -> None:
        active = (row, col) == self.nav.cell
        selected = (row, col) in self._selection_cells()
        box.bgcolor = Colors.PRIMARY_BG if selected else self._cell_bg_for(row, col)
        box.border = (
            ft.border.all(2, Colors.PRIMARY) if active
            else ft.border.all(1, Colors.PRIMARY_BORDER) if selected
            else self._vline_border()
        )

    # ------------------------------------------------------------------ edit
    def _begin_edit(self, prefill: str | None = None) -> None:
        self._clear_text_focus()
        self._reset_scan()  # any open edit ends a pending scan
        r, c = self.nav.cell
        col = self._columns[c] if 0 <= c < len(self._columns) else None
        box = self._cell_boxes.get((r, c))
        if col is None or box is None or not col.editable:
            return
        if col.kind == "picker":
            if self._picker_options is not None:
                self._begin_picker(r, col, box, prefill=prefill)
                return
            # Legacy picker cells may still delegate to a view-level selector.
            if self._on_pick is not None:
                self._on_pick(r, col)
            return
        self.nav.begin_edit()
        if prefill is not None:
            edit_text = prefill
        else:
            current = self._rows[r].get(col.key)
            edit_text = None
            if self._edit_formatter is not None:
                out = self._edit_formatter(col, current, self._rows[r])
                if out is not None:
                    edit_text = str(out)
            if edit_text is None:
                edit_text = _default_text(col, current)
        field = ft.TextField(
            value=edit_text,
            dense=True,
            text_size=12,
            color=Colors.TEXT_PRIMARY,
            autofocus=True,
            border_radius=0,
            border=ft.border.all(2, Colors.PRIMARY),
            bgcolor=Colors.WHITE,
            content_padding=ft.padding.symmetric(horizontal=8, vertical=6),
            text_align=self._edit_align(col),
            keyboard_type=ft.KeyboardType.NUMBER if col.kind in ("number", "money") else ft.KeyboardType.TEXT,
            on_submit=lambda _: self._commit_edit(move="next"),
            on_blur=lambda _: self._commit_edit(),
        )
        box.bgcolor = Colors.WHITE
        box.border = ft.border.all(2, Colors.PRIMARY)
        box.content = field
        self._edit_field = field
        self._safe_update(box)
        try:
            v = field.value or ""
            try:
                if prefill is not None:
                    field.selection = ft.TextSelection(base_offset=len(v), extent_offset=len(v))
                else:
                    field.selection = ft.TextSelection(base_offset=0, extent_offset=len(v))
            except Exception:
                pass
            field.focus()
        except Exception:
            pass

    def _begin_picker(self, row_index: int, col: GridColumn, box: ft.Container, prefill: str | None = None) -> None:
        options = self._picker_options(col, self._rows[row_index]) if self._picker_options else []
        if not options:
            if self._on_pick is not None:
                self._on_pick(row_index, col)
            return
        # Inline picker: an in-grid panel under the active row (search box +
        # our own results list). No dialog/overlay -> can't close the sheet,
        # and WE own filtering + the highlight, so arrow navigation never
        # resets the list (the built-in Dropdown did).
        self._picker_row = row_index
        self._picker_key = col.key
        self._picker_items = [(value, str(label)) for value, label in options]
        self._picker_highlight = 0
        self.nav.begin_edit()
        initial_query = prefill or ""

        self._picker_search = ft.TextField(
            value=initial_query,
            hint_text="اكتب للبحث...",
            autofocus=True,
            dense=True,
            border_radius=Radius.SM,
            prefix_icon=ft.Icons.SEARCH,
            on_change=lambda e: self._picker_filter(e.control.value),
            on_submit=lambda _: self._picker_commit(),
        )
        self._picker_list = ft.Column(
            [],
            spacing=0,
            scroll=ft.ScrollMode.AUTO,
            height=self._picker_list_height(),
        )
        self._picker_panel = ft.Container(
            ft.Column([self._picker_search, self._picker_list], spacing=6, tight=True),
            key=f"{self._uid}-picker",
            padding=ft.padding.only(left=52, right=14, top=6, bottom=8),
            bgcolor=Colors.PRIMARY_BG,
            border=ft.border.only(bottom=ft.BorderSide(1, Colors.PRIMARY_BORDER)),
        )
        self._picker_control = self._picker_panel  # truthy flag while open
        self._picker_filter(initial_query)
        self._render_body()
        self._safe_update(self._body)
        # Bring the just-opened panel into view (it is appended below the row).
        self._scroll_to_key(f"{self._uid}-picker", duration=120)
        try:
            self._picker_search.focus()
        except Exception:
            pass

    def _picker_list_height(self) -> int:
        return max(120, min(240, len(self._picker_items) * 38 + 8))

    def _picker_filter(self, query: str) -> None:
        q = (query or "").strip().casefold()
        self._picker_visible = [
            (value, label) for (value, label) in self._picker_items if not q or q in label.casefold()
        ]
        self._picker_highlight = 0
        self._picker_paint()

    def _picker_paint(self) -> None:
        if self._picker_list is None:
            return
        total = len(self._picker_visible)
        # Windowed results: a 10k-item catalogue must not build 10k Flet
        # controls every time a picker opens. Only the slice around the
        # current highlight is rendered; typing narrows the list itself.
        if total > _PICKER_WINDOW:
            start = max(0, min(self._picker_highlight - _PICKER_WINDOW // 2, total - _PICKER_WINDOW))
            end = start + _PICKER_WINDOW
        else:
            start, end = 0, total
        controls: list[ft.Control] = []
        if start > 0:
            controls.append(
                ft.Container(
                    ft.Text(f"اكتب للبحث · {start:,} نتيجة قبل هذه", size=10, color=Colors.TEXT_FAINT),
                    padding=ft.padding.symmetric(horizontal=10, vertical=4),
                )
            )
        for i in range(start, end):
            label = self._picker_visible[i][1]
            selected = i == self._picker_highlight
            controls.append(
                ft.Container(
                    ft.Row(
                        [
                            ft.Icon(ft.Icons.CHECK, size=15, color=Colors.PRIMARY) if selected else ft.Container(width=15),
                            ft.Text(label, size=13, color=Colors.PRIMARY if selected else Colors.TEXT_PRIMARY, expand=True),
                        ],
                        spacing=6,
                    ),
                    key=f"{self._uid}-pk{i}",
                    padding=ft.padding.symmetric(horizontal=10, vertical=8),
                    bgcolor=Colors.WHITE if selected else None,
                    border_radius=Radius.SM,
                    ink=True,
                    on_click=lambda _, k=i: self._picker_choose(k),
                )
            )
        if end < total:
            controls.append(
                ft.Container(
                    ft.Text(f"اكتب للبحث · {total - end:,} نتيجة أخرى", size=10, color=Colors.TEXT_FAINT),
                    padding=ft.padding.symmetric(horizontal=10, vertical=4),
                )
            )
        if not controls:
            controls.append(ft.Container(ft.Text("لا نتائج مطابقة", size=12, color=Colors.TEXT_FAINT), padding=10))
        self._picker_list.controls = controls
        try:
            self._picker_list.update()
        except Exception:
            pass
        # Keep the keyboard highlight inside the (windowed) results viewport.
        self._scroll_list_key(f"{self._uid}-pk{self._picker_highlight}")

    def _picker_move(self, delta: int) -> None:
        total = len(self._picker_visible)
        if total:
            self._picker_highlight = (self._picker_highlight + delta) % total
            self._picker_paint()

    def _picker_choose(self, index: int) -> None:
        if 0 <= index < len(self._picker_visible):
            self._picker_highlight = index
            self._picker_commit()

    def _picker_commit(self) -> None:
        if self._picker_control is None:
            return
        value = self._picker_visible[self._picker_highlight][0] if self._picker_visible else None
        row, key = self._picker_row, self._picker_key
        query = ""
        try:
            query = (self._picker_search.value or "").strip() if self._picker_search is not None else ""
        except Exception:
            query = ""
        self._picker_clear()
        if row is None or key is None or value is None:
            # No option matched: let the view offer to create the typed entry.
            if row is not None and key is not None and query and self._on_picker_free is not None:
                try:
                    self._on_picker_free(int(row), query)
                except Exception:
                    pass
            return
        if self._rows[row].get(key) == value:
            self._render_row(row)
            self._safe_update(self._body)
        else:
            # The view plays the distinct 'pick' cue for a picked material, so
            # don't also fire the generic cell-commit tick here.
            self._apply_user_changes([(row, key, value)], record_history=True, edit_sound=False)

    def _picker_clear(self) -> None:
        self._picker_control = None
        self._picker_panel = None
        self._picker_search = None
        self._picker_list = None
        self._picker_items = []
        self._picker_visible = []
        self._picker_row = None
        self._picker_key = None
        self._picker_values = {}
        self.nav.editing = False
        self._render_body()
        self._safe_update(self._body)

    def _cancel_picker(self) -> None:
        if self._picker_control is None:
            return
        self._picker_clear()

    def _commit_edit(self, *, move: str | None = None) -> None:
        field = self._edit_field
        if field is None:
            return
        r, c = self.nav.cell
        col = self._columns[c]
        try:
            value = self._parse_value(col, field.value or "", self._parser or _default_parser)
        except ValueError:
            # Keep the editor open and flag the cell instead of silently
            # throwing the typed value away -- the user can fix it in place
            # or press Escape to cancel.
            field.border = ft.border.all(2, Colors.DANGER)
            field.error_text = "قيمة غير صحيحة"
            self._safe_update(field)
            return
        self._edit_field = None
        self.nav.editing = False
        old = self._rows[r].get(col.key)
        if value is not None and value != old:
            if not self._apply_user_changes([(r, col.key, value)], record_history=True):
                return
        self._render_row(r)
        self._safe_update(self._body)
        # Enter/Tab commit and advance to the next cell (wrapping to the next
        # row, appending a row at the end); Shift+Tab steps backwards.
        if move in ("next", "prev"):
            # Arm the duplicate-press guard: the same physical key also comes
            # back through the page keyboard handler (see _handle_key).
            self._last_commit_time = time.monotonic()
        if move == "next":
            self._advance_forward()
        elif move == "prev":
            self._advance_backward()
        elif move == "down" and self.nav.move_down():
            self._paint_selection()

    def _editable_step(self, step: int) -> tuple[int, int] | None:
        """Next/prev *editable* cell (row-major), skipping read-only columns."""
        cols = self.nav.editable_cols
        if not cols or not self._rows:
            return None
        row, col = self.nav.row, self.nav.col
        if col in cols:
            cur = cols.index(col)
            pos = row * len(cols) + cur + step
            if pos < 0 or pos >= len(self._rows) * len(cols):
                return None
            r, ci = divmod(pos, len(cols))
            return (r, cols[ci])
        ahead = [c for c in cols if c > col] if step > 0 else [c for c in cols if c < col]
        if ahead:
            return (row, ahead[0] if step > 0 else ahead[-1])
        nr = row + step
        if 0 <= nr < len(self._rows):
            return (nr, cols[0] if step > 0 else cols[-1])
        return None

    def _advance_forward(self) -> None:
        """Move to the next cell; at the end of a row wrap to the first cell
        of the next row, and at the very end of the grid append a fresh row
        (editable grids only)."""
        if self._tab_editable_only:
            cell = self._editable_step(1)
            if cell is not None:
                self.nav.select(*cell)
                self._paint_selection()
                self._notify_cell_selected()
            return
        if self.nav.tab(False):
            self._paint_selection()
            self._notify_cell_selected()
            return
        if self.nav.editable_cols:
            self.add_row()

    def _reset_scan(self) -> None:
        self._scan_buf = ""
        self._scan_pending = ""
        self._scan_pending_at = 0.0
        self._scan_started_at = 0.0
        self._scan_last_at = 0.0

    def _is_barcode_column(self) -> bool:
        try:
            col = self._columns[self.nav.col]
        except Exception:
            return False
        if col is None:
            return False
        keys = self._barcode_capture_keys
        if keys is not None and getattr(col, "key", None) in keys:
            return True
        return getattr(col, "key", None) == "barcode"

    def _barcode_capture_allowed(self) -> bool:
        """Whether scanner-burst capture may hijack the next keystroke.

        Restricted to ``barcode_capture_keys`` when the grid sets them, so a
        normal editable text column (the name in the bulk-add table) never has
        its first keystroke held and flushed as raw latin text -- which made
        Arabic typing appear as the wrong (English) letters. Grids that do not
        restrict keys keep the legacy capture-everywhere behaviour.
        """
        # Only read-only cells are scanner-only targets. Any editable cell --
        # barcode, text, picker, quantity or price -- must receive the first
        # keystroke immediately so manual typing is not held/flushed. Editable
        # barcode fields still accept scanner input (typed into the cell, then
        # Enter commits), and the item picker resolves scanned barcodes through
        # its free-text path.
        if self._barcode_capture_anywhere:
            return True
        return not self.nav.is_editable

    def _localize_scan_prefill(self, text: str) -> str:
        # Characters buffered before any editor had focus arrive as raw latin
        # physical keys even in Arabic input; translate them back so a
        # slow/flushed keypress doesn't show as English. Numeric and explicit
        # barcode columns keep the raw text (that is the value).
        try:
            col = self._columns[self.nav.col]
        except Exception:
            col = None
        if col is not None:
            if col.kind in ("number", "money"):
                return text
            keys = self._barcode_capture_keys
            if keys is not None and getattr(col, "key", None) in keys:
                return text
        return "".join(
            _AR_KEY_MAP.get(ch.lower(), ch) if ch.isascii() else ch
            for ch in text
        )

    def _scan_open_edit(self, text: str) -> bool:
        if text and self.nav.is_editable:
            self._begin_edit(prefill=self._localize_scan_prefill(text))
            return True
        return False

    def _schedule_scan_flush(self) -> None:
        """Flush a lone held keypress into the cell editor.

        ``_maybe_barcode_event`` holds the first printable key briefly to tell a
        fast scanner burst from human typing. Without this the human's first
        keystroke stayed invisible until the *next* key arrived (the editor only
        opened once a second character came). After the scan gap passes with no
        burst, open the editor with the held character so typing starts from the
        very first key -- while a real burst (keys within the gap) is still
        captured untouched.
        """
        page = self._page
        if page is None or not hasattr(page, "run_task"):
            return

        async def _flush() -> None:
            await asyncio.sleep(self._scan_gap_seconds + 0.02)
            if self._edit_field is not None or not self._scan_pending:
                return
            text = self._scan_pending
            self._reset_scan()
            try:
                self._scan_open_edit(text)
            except Exception:
                pass

        try:
            page.run_task(_flush)
        except Exception:
            pass

    def _maybe_barcode_event(self, e: ft.KeyboardEvent, key: str) -> bool:
        """Detect a keyboard-wedge barcode burst and hand it to ``on_barcode``.

        A USB scanner emits the code then Enter/Tab much faster than a person
        can type. We hold the very first printable key briefly; if a second key
        follows within ``_SCAN_GAP`` we know it is a scanner and buffer until
        the terminator, then call the callback instead of typing into a cell.
        Returns True when the event was consumed.
        """
        cb = self._on_barcode
        if cb is None:
            return False
        # Never treat a Ctrl/Alt/Meta chord as scanner input: those are app
        # shortcuts (Ctrl+C/V/Z/Y/A, ...) and must reach their handlers below.
        # Also drop any half-buffered scan so a modifier key can't merge with
        # the next printable one.
        if getattr(e, "ctrl", False) or getattr(e, "alt", False) or getattr(e, "meta", False):
            self._reset_scan()
            return False
        now = time.monotonic()
        ch = getattr(e, "character", None)
        if not (isinstance(ch, str) and len(ch) == 1 and ch.isprintable()):
            raw = str(getattr(e, "key", "") or "")
            ch = raw if len(raw) == 1 and raw.isprintable() else ""
        terminator = key in ("enter", "tab")

        def _is_barcode(text: str) -> bool:
            # A scanner emits ASCII; human Arabic typing composes non-ASCII
            # characters, which must never be treated as a barcode.
            return bool(text) and text.isascii()

        # 1) A live burst in progress.
        if self._scan_buf:
            if ch and ch.isascii() and (now - self._scan_last_at) <= self._scan_gap_seconds and (now - self._scan_started_at) <= _SCAN_MAX_WINDOW:
                self._scan_buf += ch
                self._scan_last_at = now
                return True
            buf = self._scan_buf
            self._reset_scan()
            if terminator:
                if len(buf) >= _SCAN_MIN_LEN and _is_barcode(buf):
                    try:
                        if cb(buf):
                            return True
                    except Exception:
                        pass
                return self._scan_open_edit(buf + ch) or True
            if ch:
                return self._scan_open_edit(buf + ch) or True
            return False  # non-printable, non-terminator -> normal handling

        # 2) One held keystroke that may yet become a burst.
        if self._scan_pending:
            if ch and ch.isascii() and (now - self._scan_pending_at) <= self._scan_gap_seconds:
                self._scan_buf = self._scan_pending + ch
                self._scan_started_at = self._scan_pending_at
                self._scan_last_at = now
                self._scan_pending = ""
                return True
            pending = self._scan_pending
            self._reset_scan()
            if terminator:
                if len(pending) >= _SCAN_MIN_LEN and _is_barcode(pending):
                    try:
                        if cb(pending):
                            return True
                    except Exception:
                        pass
                return self._scan_open_edit(pending) or True
            if ch:
                return self._scan_open_edit(pending + ch) or True
            return False

        # 3) Nothing held: buffer the first printable key. `on_barcode` is only set
        #    by surfaces that want scanner capture, so we can hold it even when
        #    the active cell is read-only; human typing still falls back to the
        #    normal editor path after the gap.
        if ch:
            if not ch.isascii():
                # Human (Arabic) typing: open the editor immediately; a scanner
                # never emits non-ASCII characters.
                return self._scan_open_edit(ch) or True
            self._scan_pending = ch
            self._scan_pending_at = now
            self._schedule_scan_flush()
            return True
        return False

    def _advance_vertical(self, delta: int) -> None:
        """Move down/up inside the single editable column (barcode mode).

        If the cursor is on a read-only column it first jumps to the editable
        one on the same row and opens its editor, so Enter/Tab always land on
        the column the user is filling. At the last row, moving forward asks
        the view for the next page (infinite scroll).
        """
        cols = self.nav.editable_cols
        if not cols:
            return
        target = cols[0]
        if self.nav.col != target:
            self.nav.select(self.nav.row, target)
            self._paint_selection()
            self._notify_cell_selected()
            self._begin_edit()
            return
        nr = self.nav.row + int(delta)
        if 0 <= nr < len(self._rows):
            self.nav.select(nr, target)
            self._paint_selection()
            self._notify_cell_selected()
            self._begin_edit()
            self._scroll_row_into_view(nr)
        elif delta > 0 and self._on_load_more is not None:
            try:
                self._on_load_more()
            except Exception:
                pass

    def _advance_backward(self) -> None:
        """Step to the previous cell (Shift+Tab); stops at the very start."""
        if self._tab_editable_only:
            cell = self._editable_step(-1)
            if cell is not None:
                self.nav.select(*cell)
                self._paint_selection()
                self._notify_cell_selected()
            return
        if self.nav.tab(shift=True):
            self._paint_selection()
            self._notify_cell_selected()

    def _cancel_edit(self) -> None:
        if self._edit_field is None:
            return
        self._edit_field = None
        self.nav.editing = False
        self._render_row(self.nav.row)
        self._safe_update(self._body)

    def _clear_active(self) -> None:
        cells = self._selection_cells()
        changes = []
        for r, c in sorted(cells):
            if not (0 <= c < len(self._columns)):
                continue
            col = self._columns[c]
            if not col.editable:
                continue
            blank = None if col.kind == "picker" else "" if col.kind == "text" else 0.0
            if self._rows[r].get(col.key) != blank:
                changes.append((r, col.key, blank))
        if changes:
            self._apply_user_changes(changes, record_history=True)

    def _render_row(self, r: int) -> None:
        if not (0 <= r < len(self._rows)):
            return
        row_box = self._row_boxes[r]
        row = self._rows[r]
        for c, col in enumerate(self._columns):
            box = self._cell_boxes.get((r, c))
            if box is None:
                continue
            box.content = self._display(col, row.get(col.key), row)
            self._style_cell_selection(r, c, box)
            box.padding = ft.padding.symmetric(horizontal=12)
        row_box.bgcolor = self._row_bg_for(r)
        self._safe_update(row_box)

    # ----------------------------------------------------------- row action
    def activate_row(self, index: int) -> None:
        row = self.row_at(index)
        if row is not None and self._on_row_activate is not None:
            self._on_row_activate(row)

    @staticmethod
    def _safe_update(control: ft.Control) -> None:
        try:
            control.update()
        except Exception:
            pass


__all__ = ["DataGrid"]
