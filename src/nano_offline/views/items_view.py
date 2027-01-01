from __future__ import annotations

import asyncio
import csv as _csv
import tempfile
from datetime import datetime
from pathlib import Path

import flet as ft
from nano_offline.components.filter_bar import toolbar_row as build_toolbar
from nano_offline.components.metric_row import metric_row

from nano_offline.core import branding
from nano_offline.core.toast import toast

from nano_offline.components import SearchSelect, SegmentedToggle, SegmentOption, SelectAllTextField, ExpandingSearchField, kpi_card, DataGrid, GridColumn, metric_controls
from nano_offline.components import sheets
from nano_offline.components.amount_chip import amount_chip
from nano_offline.components.detail_panel import DetailPanel
from nano_offline.components.detail_sheet import (
    detail_kv,
    detail_section,
    detail_sheet_content,
    detail_table,
)
from nano_offline.components.buttons import header_close_button, inline_icon_button, primary_button, secondary_button, danger_button, danger_outline_button
from nano_offline.components.command_bar import RibbonAction
from nano_offline.components.column_visibility import ColumnVisibility
from nano_offline.components.print_profile import apply_print_profile, open_print_profile_dialog, preview_document
from nano_offline.core.theme import Colors, IconSize, Radius, Shadow
from nano_offline.core import currency
from nano_offline.core import privacy
from nano_offline.presenters import items_presenter
from nano_offline.core import barcode_quality
from nano_offline.core import barcode_settings
from nano_offline.core import detail_view_settings as dv
from nano_offline.core.platform_capabilities import supports

# Desktop grid columns. Only name + the two prices are inline-editable:
# quantity is derived from inventory movements (see ItemRepository.update,
# which has no quantity parameter) and the rest are display-only.
ITEM_GRID_COLUMNS = [
    GridColumn("name", "الاسم", tooltip="اسم المادة أو الخدمة"),
    GridColumn("category_name", "التصنيف", width=120, tooltip="التصنيف المسجّل للمادة"),
    GridColumn("unit_name", "الوحدة", width=80, tooltip="الوحدة الأساسية للمادة"),
    GridColumn("item_type", "النوع", width=80, align="center", kind="badge", tooltip="مخزون (يُتابع) أو خدمة (لا مخزون)"),
    GridColumn("quantity", "الكمية", width=90, align="end", kind="number", tooltip="الكمية المتاحة حاليًا من حركات المخزون"),
    GridColumn("purchase_price", "سعر الشراء", width=110, align="end", kind="money", color_role="danger", tooltip="آخر سعر شراء"),
    GridColumn("selling_price", "سعر البيع", width=110, align="end", kind="money", color_role="success", tooltip="سعر البيع الحالي"),
    GridColumn("_stock_usd", "مجموع المتوفر $", width=130, align="end", sortable=False, tooltip="الكمية × متوسط التكلفة (بالدولار)"),
    GridColumn("_stock_syp", "مجموع المتوفر ل.س", width=140, align="end", sortable=False, tooltip="قيمة المخزون بالتكلفة × سعر الصرف"),
    GridColumn("_status", "الحالة", width=100, align="center", kind="badge", sortable=False, tooltip="متوفر / منخفض / نفد / خدمة"),
]


def _edit_item_cell_text(col: GridColumn, value, row: dict, settings) -> str | None:
    """Start a price edit in the display currency, not the stored USD."""
    return items_presenter.edit_item_cell_text(col, value, settings)


def _parse_item_cell(col: GridColumn, text: str, settings):
    """Convert a cell edit back to storage; money is stored as USD."""
    return items_presenter.parse_item_cell(col, text, settings)


def _confirm_similar(page: ft.Page, *, title: str, message: str, on_confirm) -> None:
    """Non-blocking guard dialog: ask once, then let the caller proceed
    either way -- never silently reject, since two genuinely different
    records can legitimately look very close to each other (size variants
    of the same product, two branches with a near-identical name, etc).
    Shared by the barcode-similarity and name-similarity checks below.
    """
    dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER, title=ft.Text(title))

    def yes(_=None) -> None:
        page.close(dialog)
        on_confirm()

    def no(_=None) -> None:
        page.close(dialog)

    dialog.content = ft.Text(message)
    dialog.actions = [ft.TextButton("إلغاء", on_click=no), ft.FilledButton("متابعة على أي حال", on_click=yes)]
    page.open(dialog)


def _confirm_similar_barcode(page: ft.Page, similar_names: list[str], on_confirm) -> None:
    """Barcode is a likely typo/scan-glitch away from another item's code
    (see ``core.barcode_quality.find_similar``)."""
    names = "، ".join(similar_names[:3])
    _confirm_similar(
        page,
        title="تنبيه تشابه باركود",
        message=(
            f"هذا الباركود قريب جدًا من باركود مادة أخرى ({names}) — قد يكون خطأ كتابة أو مسح. "
            "هل تريد المتابعة على أي حال؟"
        ),
        on_confirm=on_confirm,
    )


def _confirm_similar_name(page: ft.Page, similar_names: list[str], on_confirm) -> None:
    """Name is an exact or near-duplicate of another item already on file
    (see ``ItemRepository.find_similar_names``)."""
    names = "، ".join(similar_names[:3])
    _confirm_similar(
        page,
        title="تنبيه تشابه اسم",
        message=(
            f"يوجد بالفعل مادة باسم مشابه جدًا ({names}) — قد تكون هذه نفس المادة. "
            "هل تريد المتابعة وإضافتها كمادة منفصلة؟"
        ),
        on_confirm=on_confirm,
    )


def _icon_bubble(icon: str, *, color: str = Colors.PRIMARY, bgcolor: str = Colors.PRIMARY_BG) -> ft.Container:
    return ft.Container(
        ft.Icon(icon, color=color, size=24),
        width=48, height=48, alignment=ft.alignment.center,
        bgcolor=bgcolor, border_radius=Radius.MD,
    )


class _PagedSheetNav:
    """Passed into each page's builder so it can drive its own transitions
    (advance automatically after a successful scan, jump back to rescan,
    close outright) without the pages needing to know about each other."""

    def __init__(self, page: ft.Page, sheet: ft.BottomSheet, state: dict, renderer):
        self._page = page
        self._sheet = sheet
        self._state = state
        self._renderer = renderer

    def close(self) -> None:
        self._page.close(self._sheet)

    def goto(self, index: int) -> None:
        self._state["idx"] = max(0, min(self._state["count"] - 1, index))
        self._renderer()

    def next(self) -> None:
        self.goto(self._state["idx"] + 1)

    def back(self) -> None:
        self.goto(self._state["idx"] - 1)


def _open_paged_sheet(
    page: ft.Page,
    *,
    icon: str,
    icon_color: str = Colors.PRIMARY,
    icon_bg: str = Colors.PRIMARY_BG,
    title: str,
    page_count: int,
    render_page,
) -> ft.BottomSheet:
    """Multi-step bottom sheet: one focused screen per step, with a small
    dot indicator, instead of every field for a multi-part flow (issue a
    card / scan a card / confirm an import) stacked into a single tall,
    cluttered form. ``render_page(index, nav)`` must return
    ``(subtitle, body_control, footer_controls)`` for that step; ``nav``
    is a :class:`_PagedSheetNav` the page uses to advance, go back, or
    close. Reuses the same drag-handle / rounded-top / shadow shell as
    every other sheet in this app (security_view._open_sheet, form_sheet.py)."""
    sheet, paged_sheet_w = sheets.new_desktop_sheet(page)
    state = {"idx": 0, "count": page_count, "opened": False}

    subtitle_text = ft.Text("", size=11, color=Colors.TEXT_SECONDARY)
    body_holder = ft.Column([], spacing=14, tight=True)
    footer_holder = ft.Row([], spacing=10, alignment=ft.MainAxisAlignment.END)
    dots = ft.Row([], spacing=6, alignment=ft.MainAxisAlignment.CENTER)

    def render() -> None:
        subtitle, body, footer = render_page(state["idx"], nav)
        subtitle_text.value = subtitle
        body_holder.controls = [body]
        footer_holder.controls = footer
        dots.controls = [
            ft.Container(width=7, height=7, border_radius=4, bgcolor=Colors.PRIMARY if i == state["idx"] else Colors.BORDER_STRONG)
            for i in range(page_count)
        ]
        if state["opened"]:
            page.update()

    nav = _PagedSheetNav(page, sheet, state, render)

    render()  # initial content, before the sheet is attached -- no .update() yet
    sheet.content = sheets.sheet_frame(
        ft.Column(
            [
                ft.Row([sheets.sheet_handle()], alignment=ft.MainAxisAlignment.CENTER),
                ft.Row(
                    [
                        _icon_bubble(icon, color=icon_color, bgcolor=icon_bg),
                        ft.Column([ft.Text(title, size=18, weight=ft.FontWeight.BOLD), subtitle_text], spacing=1, expand=True),
                    ],
                    spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                *([dots] if page_count > 1 else []),
                ft.Divider(height=1, color=Colors.BORDER_ALT),
                body_holder,
                footer_holder,
            ],
            spacing=14, tight=True, scroll=ft.ScrollMode.AUTO,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        ),
        width=paged_sheet_w,
    )
    page.open(sheet)
    state["opened"] = True
    return sheet


class ItemsCenter:
    """Items/services list: search, filters, definitions dialog, add/edit, detail view.

    Extracted from ``main.py`` (previously the inline ``items_view`` closure).
    """

    def __init__(self, page: ft.Page, ctx, content: ft.Container, *, native_files=None, on_title_change=None, on_open_stocktake=None, on_context_actions=None, on_verify_invoice=None):
        self.page = page
        self.ctx = ctx
        self.content = content
        self.native_files = native_files
        self.on_title_change = on_title_change
        self.on_open_stocktake = on_open_stocktake
        self.on_context_actions = on_context_actions
        self.on_verify_invoice = on_verify_invoice

    def _set_header(self, title: str, subtitle: str = "") -> None:
        if self.on_title_change:
            self.on_title_change(title, subtitle)

    def money(self, value, field: str = "total") -> str:
        return currency.format_amount(value, self.ctx.settings, field=field)

    def private_money(self, value, field: str = "price") -> str:
        # Cost/profit figures: masked under safe mode (selling prices stay).
        return privacy.money_ctx(value, self.ctx, field=field)

    def _qty(self, value) -> str:
        """Plain (non-currency) number formatting -- quantities, counts.

        No thousands separators; honors the admin qty-decimals setting, else
        strips trailing zeros.
        """
        return currency.format_qty(value, self.ctx.settings)

    def notify(self, text: str, kind: str | None = None, sound_kind: str | None = None) -> None:
        toast(self.page, text, kind=kind, sound_kind=sound_kind)

    def show_bulk_sheet(self, edit_item: dict | None = None, *, initial_row: dict | None = None, on_saved=None) -> None:
        """Open the bulk add/edit table sheet.

        The sheet is a nested closure defined while rendering the center, so
        this re-exposes it (used by the shell and by build-smoke tests). Call
        after :meth:`show_center`.
        """
        opener = getattr(self, "_open_bulk_sheet", None)
        if callable(opener):
            opener(edit_item=edit_item, initial_row=initial_row, on_saved=on_saved)

    def open_new_item_table(self, *, initial_row: dict | None = None, on_saved=None) -> bool:
        """Open the SAME Materials bulk-add table sheet from another screen
        (POS / invoice) without navigating away, pre-filled and reporting the
        created item ids back via ``on_saved``."""
        if not self._ensure_bulk_sheet():
            return False
        try:
            self.show_bulk_sheet(initial_row=initial_row, on_saved=on_saved)
            return True
        except Exception:
            return False

    def build_bulk_add_control(self, *, edit_item: dict | None = None, initial_row: dict | None = None,
                               on_saved=None, on_close=None):
        """Build the MaterialS bulk-add TABLE body (full toolkit) as a plain
        Control so a host can embed it in its own Stack overlay (an invoice
        sheet) instead of opening a second BottomSheet."""
        if not self._ensure_bulk_sheet():
            return None
        try:
            return self._open_bulk_sheet(
                edit_item=edit_item, initial_row=initial_row, on_saved=on_saved,
                embedded=True, on_close=on_close,
            )
        except Exception:
            return None

    def _ensure_bulk_sheet(self) -> bool:
        """Build the Materials closures off-screen if they don't exist yet.

        ``show_center`` mounts its UI into the shared content container and
        publishes header/ribbon actions + a keyboard handler; we suppress those
        side effects and build into a detached container so opening the bulk
        sheet from POS/invoices never disturbs the visible screen.
        """
        if callable(getattr(self, "_open_bulk_sheet", None)):
            return True
        saved_content = self.content
        saved_title = getattr(self, "on_title_change", None)
        saved_actions = getattr(self, "on_context_actions", None)
        saved_handler = getattr(self.page, "on_keyboard_event", None)
        self.content = ft.Container()
        self.on_title_change = lambda *a, **k: None
        self.on_context_actions = None
        try:
            self.show_center()
        except Exception:
            return False
        finally:
            self.content = saved_content
            self.on_title_change = saved_title
            self.on_context_actions = saved_actions
            try:
                self.page.on_keyboard_event = saved_handler
            except Exception:
                pass
        return callable(getattr(self, "_open_bulk_sheet", None))

    def show_center(self, prefill_barcode: str | None = None) -> None:
        page = self.page
        ctx = self.ctx
        content = self.content
        notify = self.notify
        money = self.money
        qty_fmt = self._qty
        self._set_header("المواد", "إدارة المخزون والخدمات والتصنيفات والوحدات")
        session = ctx.auth.current()
        can_view_cost = bool(session and session.can("view_cost"))
        item_columns = [
            column for column in ITEM_GRID_COLUMNS
            if can_view_cost or column.key not in {"purchase_price", "_stock_usd", "_stock_syp"}
        ]
        categories = ctx.definitions.list_categories()
        units = ctx.definitions.list_units()
        # Late-bound: `grid` is created a few lines below; the lambda only
        # runs once the user focuses search, by which point it exists.
        search = ExpandingSearchField(label="بحث في المواد", hint_text="اسم المادة أو الخدمة", prefix_icon=ft.Icons.SEARCH, on_focus=lambda e: grid.disarm(), collapsed_width=180, expanded_width=340)
        summary_row = metric_row([], page=page)
        filter_state = {"mode": "all"}
        # Render only a page of rows at a time instead of building a widget
        # for every matching item -- with a few thousand items, building
        # them all on every keystroke/filter change is what actually made
        # the screen feel slow (separate from the query itself). "تحميل
        # المزيد" grows this on demand instead of paying for everything
        # up front. Reset to the first page whenever the search/filter
        # changes, so results don't stay capped on the un-refined match.
        PAGE_SIZE = 100
        render_limit = {"n": PAGE_SIZE}
        # Infinite-scroll state for the desktop grid: the first page loads
        # eagerly; scrolling near the bottom appends the next offset page
        # (no "عرض المزيد" button).
        paging = {"offset": 0, "done": False, "loading": False}
        filter_boxes: dict[str, ft.Container] = {}
        sort_state = {"key": "name"}
        # Low-stock cutoff is configurable from settings (default 5) so a shop
        # can tune what "منخفض" means without a code change.
        try:
            LOW_STOCK = float(ctx.settings.get("ui.low_stock_threshold") or 5.0)
        except (TypeError, ValueError):
            LOW_STOCK = 5.0

        # ---- desktop grid (pilot) --------------------------------------
        def _status_tuple(row: dict):
            if row.get("item_type") != "مخزون":
                return ("خدمة", Colors.PURPLE, Colors.PURPLE_BG)
            if int(row.get("is_composite") or 0):
                return ("تجميعية", Colors.PRIMARY, Colors.PRIMARY_BG)
            q = float(row.get("quantity") or 0)
            if q <= 0:
                return ("نفد", Colors.DANGER_DARK, Colors.DANGER_BG)
            if q < LOW_STOCK:
                return ("منخفض", Colors.WARNING_DARK, Colors.WARNING_BG_ALT)
            return ("متوفر", Colors.SUCCESS, Colors.SUCCESS_BG)

        def _grid_formatter(col, value, row):
            if col.key == "_status":
                return _status_tuple(row)
            if col.key == "item_type":
                if int(row.get("is_composite") or 0):
                    return ("تجميعية", Colors.PRIMARY, Colors.PRIMARY_BG)
                return ("مخزون", Colors.PRIMARY, Colors.PRIMARY_BG) if row.get("item_type") == "مخزون" else ("خدمة", Colors.PURPLE, Colors.PURPLE_BG)
            if col.key == "category_name":
                return str(value or "بلا تصنيف")
            if col.key == "unit_name":
                return str(value or "بلا وحدة")
            if col.key == "quantity":
                if int(row.get("is_composite") or 0):
                    return "—"
                return qty_fmt(value) if row.get("item_type") == "مخزون" else "—"
            if col.key in ("_stock_usd", "_stock_syp"):
                try:
                    stock_qty = float(row.get("quantity") or 0)
                    avg_cost = float(row.get("average_cost") or 0)
                except (TypeError, ValueError):
                    stock_qty = avg_cost = 0.0
                stock_value = stock_qty * avg_cost
                if not stock_value:
                    return ""
                # Stock value is derived from cost -> masked in safe mode.
                if privacy.hidden(ctx):
                    return privacy.MASK_TEXT
                if col.key == "_stock_usd":
                    sym = str(ctx.settings.get(currency.USD_DISPLAY_SYMBOL_KEY) or currency.DEFAULT_USD_DISPLAY_SYMBOL)
                    return currency.format_amount(stock_value, rate=1.0, symbol=sym, decimals=2)
                rate = currency.get_exchange_rate(ctx.settings)
                sym = str(ctx.settings.get(currency.DISPLAY_SYMBOL_KEY) or currency.DEFAULT_DISPLAY_SYMBOL)
                return currency.format_amount(
                    stock_value, rate=rate, symbol=sym,
                    code=currency.DISPLAY_CURRENCY_SYP,
                )
            if col.key == "purchase_price":
                # Purchase price is sensitive cost data -> masked in safe mode.
                return self.private_money(value, field="price")
            if col.kind == "money":
                return money(value, field="price")
            return None  # text columns: default rendering

        def _grid_commit(row_index: int, key: str, value) -> None:
            # update() rewrites every field, so read the current row first and
            # change only the edited key -- otherwise a price edit would blank
            # the category/unit/barcode.
            row = grid.row_at(row_index) or {}
            item_id = int(row.get("id") or 0)
            try:
                fresh = ctx.items.get(item_id)
                if fresh is None:
                    raise ValueError("المادة غير موجودة")
                units = [
                    {"unit_id": u["id"], "conversion_factor": u.get("conversion_factor", 1),
                     "selling_price": u.get("selling_price"), "purchase_price": u.get("purchase_price")}
                    for u in ctx.items.units(item_id)
                ]
                kwargs = dict(
                    name=fresh["name"], category_id=fresh.get("category_id"),
                    item_type=fresh.get("item_type") or "مخزون",
                    purchase_price=fresh.get("purchase_price") or 0,
                    selling_price=fresh.get("selling_price") or 0,
                    base_unit_id=fresh.get("base_unit_id"), barcode=fresh.get("barcode"),
                    item_units=units,
                )
                kwargs[key] = value
                ctx.items.update(item_id, **kwargs)
            except Exception as exc:
                notify(str(exc), kind="error")
                raise  # let the grid revert the optimistic cell value

        grid_sort = {"key": None, "dir": None}
        density_state = {"compact": ctx.settings.get("ui.items_density", "comfortable") == "compact"}
        selected_state = {"rows": []}
        export_state: dict = {"rows": [], "query": None}
        columns_visibility = ColumnVisibility(
            columns=item_columns,
            settings=ctx.settings,
            preference_key="ui.items_hidden_columns",
            auto_hidden={"category_name", "unit_name"} if (page.width or 1200) < 720 else set(),
            on_change=lambda: (
                grid.set_hidden_keys(columns_visibility.hidden_keys),
                page.update(),
            ),
        )
        columns_button = columns_visibility.button()

        async def export_csv(_=None) -> None:
            rows = export_state.get("rows") or []
            if not rows:
                # The grid only holds one page; for the export pull the whole
                # filtered set in one query (same search/filter/sort as shown).
                query_ctx = export_state.get("query")
                if query_ctx is not None:
                    query, mode, order_by, descending, ids = query_ctx
                    try:
                        rows = await ctx.items.aio.list(
                            query, None, 0,
                            mode=mode, low_stock=LOW_STOCK,
                            order_by=order_by, descending=descending, ids=ids,
                        )
                    except Exception as exc:
                        notify(str(exc), kind="error")
                        return
            if not rows:
                notify("لا توجد بيانات للتصدير", kind="warning")
                return
            if self.native_files is None:
                notify("تصدير الملفات غير مهيأ في هذا البناء", kind="error")
                return
            try:
                path = Path(tempfile.gettempdir()) / f"nano_items_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
                with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                    writer = _csv.writer(fh)
                    writer.writerow(["الاسم", "التصنيف", "الوحدة", "النوع", "الكمية", "سعر الشراء", "سعر البيع", "الباركود"])
                    for item in rows:
                        writer.writerow([
                            item.get("name") or "",
                            item.get("category_name") or "",
                            item.get("unit_name") or "",
                            item.get("item_type") or "",
                            item.get("quantity") or 0,
                            item.get("purchase_price") or 0,
                            item.get("selling_price") or 0,
                            item.get("barcode") or "",
                        ])
                await self.native_files.share_file(str(path), mime_type="text/csv", subject="تصدير المواد")
                notify("تم تجهيز ملف CSV (بترميز يفتح في Excel العربي)")
            except Exception as exc:
                notify(str(exc), kind="error")

        export_button = ft.IconButton(
            icon=ft.Icons.FILE_DOWNLOAD_OUTLINED,
            tooltip="تصدير CSV للعرض الحالي",
            on_click=export_csv,
        )

        def item_row_bg(row: dict) -> str | None:
            if row.get("item_type") != "مخزون":
                return None
            qty = float(row.get("quantity") or 0)
            if qty <= 0:
                return Colors.DANGER_BG
            if qty < LOW_STOCK:
                return Colors.WARNING_BG_ALT
            return None

        def item_expand_panel(row: dict) -> ft.Control:
            item_id = int(row.get("id") or 0)
            stock_value = float(row.get("quantity") or 0) * float(row.get("average_cost") or 0)
            last_move = "لا حركات مخزون"
            try:
                moves = ctx.items.movements(item_id, limit=1)
                if moves:
                    mv = moves[0]
                    def movement_text(value) -> str:
                        if value is None:
                            return ""
                        text = str(value).strip()
                        return "" if text.casefold() == "none" else text

                    kind_label = movement_text(mv.get("movement_type") or mv.get("kind"))
                    quantity_label = movement_text(mv.get("quantity"))
                    date_label = movement_text(mv.get("movement_date"))[:10]
                    last_move = " • ".join(
                        part or "—" for part in (kind_label or "حركة", quantity_label, date_label)
                    )
            except Exception:
                pass

            def chip(icon, label: str, value: str):
                return ft.Container(
                    ft.Row(
                        [
                            ft.Icon(icon, size=15, color=Colors.PRIMARY),
                            ft.Text(f"{label}: ", size=11, color=Colors.TEXT_SECONDARY),
                            ft.Text(value, size=11, weight=ft.FontWeight.W_600, color=Colors.TEXT_PRIMARY),
                        ],
                        spacing=5,
                    ),
                    padding=ft.padding.symmetric(horizontal=10, vertical=7),
                    border=ft.border.all(1, Colors.BORDER),
                    border_radius=10,
                    bgcolor=Colors.WHITE,
                )

            return ft.Row(
                [
                    chip(ft.Icons.QR_CODE_2_OUTLINED, "الباركود", str(row.get("barcode") or "بلا باركود")),
                    chip(ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, "قيمة المخزون", self.private_money(stock_value)),
                    chip(ft.Icons.HISTORY_ROUNDED, "آخر حركة", last_move),
                ],
                spacing=8, wrap=True,
            )

        def focus_search() -> None:
            grid.disarm()
            try:
                search.focus()
            except Exception:
                pass

        def apply_grid_sort(key: str | None, direction: str | None) -> None:
            grid_sort["key"], grid_sort["dir"] = key, direction
            render_limit["n"] = PAGE_SIZE
            refresh()

        def render_bulk_bar(rows: list[dict]) -> None:
            selected_state["rows"] = list(rows)
            if not rows:
                bulk_bar.visible = False
                bulk_bar.content = None
            else:
                bulk_bar.content = build_toolbar(page,
                    [
                        ft.Icon(ft.Icons.CHECK_BOX, size=16, color=Colors.PRIMARY),
                        ft.Text(f"تم تحديد {len(rows)}", size=12, weight=ft.FontWeight.W_600, color=Colors.PRIMARY_DARK),
                        secondary_button("طباعة باركود", icon=ft.Icons.QR_CODE_2, on_click=print_selected_barcodes, width=None, size="md"),
                        danger_button("حذف المحدد", icon=ft.Icons.DELETE_OUTLINE, on_click=confirm_bulk_delete, size="md"),
                        ft.TextButton("إلغاء التحديد", on_click=lambda _: grid.clear_selection()),
                    ],
                    spacing=8, wrap=True, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                )
                bulk_bar.visible = True
            try:
                bulk_bar.update()
            except Exception:
                pass

        def confirm_bulk_delete(_=None) -> None:
            rows = list(selected_state["rows"])
            if not rows:
                return
            dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER, title=ft.Text("تأكيد حذف المواد"))

            def yes(_ev=None) -> None:
                page.close(dialog)

                async def _after():
                    await asyncio.sleep(0.12)
                    deleted = 0
                    failures = 0
                    for row in rows:
                        try:
                            ctx.items.delete(int(row.get("id") or 0))
                            deleted += 1
                        except Exception:
                            failures += 1
                    grid.clear_selection()
                    refresh()
                    if failures:
                        notify(f"حُذفت {deleted} مادة، وتعذّر حذف {failures} لارتباطها بحركات أو فواتير", kind="warning")
                    else:
                        notify(f"حُذفت {deleted} مادة", sound_kind="success")

                try:
                    page.run_task(_after)
                except Exception:
                    pass

            def no(_ev=None) -> None:
                page.close(dialog)

            dialog.content = ft.Text(
                f"سيتم حذف {len(rows)} مادة محددة. المواد المرتبطة بحركات مخزون أو فواتير لن تُحذف."
            )
            dialog.actions = [
                ft.TextButton("إلغاء", on_click=no),
                danger_button("حذف", on_click=yes),
            ]
            page.open(dialog)

        def print_selected_barcodes(_=None) -> None:
            entries = [(row, 1) for row in selected_state["rows"]]
            if entries:
                open_barcode_with_profile(entries)

        def toggle_density(_=None) -> None:
            compact = not density_state["compact"]
            density_state["compact"] = compact
            grid.set_row_height(36 if compact else 48)
            density_button.icon = ft.Icons.DENSITY_SMALL if compact else ft.Icons.DENSITY_MEDIUM
            density_button.tooltip = "عرض مريح" if compact else "عرض مضغوط"
            ctx.settings.set("ui.items_density", "compact" if compact else "comfortable")
            page.update()

        density_button = ft.IconButton(
            icon=ft.Icons.DENSITY_SMALL if density_state["compact"] else ft.Icons.DENSITY_MEDIUM,
            tooltip="عرض مريح" if density_state["compact"] else "عرض مضغوط",
            on_click=toggle_density,
        )
        bulk_bar = ft.Container(visible=False)

        grid = DataGrid(
            columns=item_columns,
            rows=[],
            page=page,
            row_height=36 if density_state["compact"] else 48,
            hidden_keys=columns_visibility.hidden_keys,
            on_row_activate=lambda row: show_item_detail(row),
            on_sort=apply_grid_sort,
            selectable=True,
            on_selection_change=render_bulk_bar,
            on_row_menu=lambda row: [
                ("تعديل", ft.Icons.EDIT_OUTLINED, lambda r=row: _choose_item_form(edit_item=r)),
                ("طباعة باركود", ft.Icons.QR_CODE_2, lambda r=row: open_barcode_with_profile([(r, 1)])),
                None,
                ("حذف", ft.Icons.DELETE_OUTLINE, lambda r=row: confirm_delete_item(r)),
            ],
            row_bg=item_row_bg,
            on_row_expand=(item_expand_panel if dv.row_expand(ctx.settings) else None),
            on_search_shortcut=focus_search,
            on_new_shortcut=lambda: _choose_item_form(),
            on_load_more=lambda: _load_more_dispatch(),
            formatter=_grid_formatter,
            boxed=True,
            center_cells=True,
        )
        grid_more = ft.Container(visible=False)

        def filter_box(key: str, label: str, icon):
            box = ft.Container(
                ft.Row([ft.Icon(icon, size=15), ft.Text(label, size=11, weight=ft.FontWeight.W_600)], spacing=5),
                padding=ft.padding.symmetric(horizontal=11, vertical=8),
                border_radius=20, border=ft.border.all(1, Colors.BORDER), ink=True,
                on_click=lambda _, k=key: set_filter(k),
            )
            filter_boxes[key] = box
            return box

        def update_filter_styles():
            for key, box in filter_boxes.items():
                selected = key == filter_state["mode"]
                box.bgcolor = Colors.PRIMARY if selected else Colors.WHITE
                box.border = ft.border.all(1, Colors.PRIMARY if selected else Colors.BORDER)
                row = box.content
                if isinstance(row, ft.Row):
                    for control in row.controls:
                        if isinstance(control, ft.Text):
                            control.color = Colors.WHITE if selected else Colors.TEXT_MUTED
                        elif isinstance(control, ft.Icon):
                            control.color = Colors.WHITE if selected else Colors.TEXT_SECONDARY

        def set_filter(key: str):
            filter_state["mode"] = key
            render_limit["n"] = PAGE_SIZE
            update_filter_styles()
            refresh()

        SORT_CHOICES = [
            ("name", "الاسم (أ-ي)"),
            ("price_desc", "السعر: الأعلى أولاً"),
            ("price_asc", "السعر: الأدنى أولاً"),
            ("qty_asc", "الكمية: الأقل أولاً"),
        ]
        sort_dd = ft.Dropdown(
            label="ترتيب حسب",
            value=sort_state["key"],
            options=[ft.dropdown.Option(key=k, text=label) for k, label in SORT_CHOICES],
            filled=True,
            bgcolor=Colors.BACKGROUND_ALT,
            border_radius=Radius.MD,
            border_color=Colors.BORDER,
            width=190,
        )
        sort_dd.on_focus = lambda e: grid.disarm()

        def sort_changed(_=None):
            sort_state["key"] = sort_dd.value or "name"
            refresh()

        sort_dd.on_change = sort_changed

        # Definitions manager — a live-editable list (add/rename/delete) for
        # categories and units, replacing the old add-only dialog. A
        # BottomSheet rather than an AlertDialog, matching the pattern
        # already shipping for the item-detail view and main.py's "المزيد"
        # sheet. `categories`/`units` above are read by the table sheet's
        # dropdowns via closure at call time (not at definition time), so
        # re-syncing those two variables here keeps the editor's dropdowns
        # fresh — no full self.show_center() reload needed.
        definitions_tab = {"value": "categories"}
        definitions_sheet, _definitions_w = sheets.new_desktop_sheet(self.page)

        def sync_definitions_lists() -> None:
            nonlocal categories, units
            categories = ctx.definitions.list_categories()
            units = ctx.definitions.list_units()

        DEFAULT_UNIT_NAME = "قطعة"

        def ensure_default_unit_id() -> str | None:
            """Id of the "قطعة" unit, used to pre-select the base-unit field
            when adding a new material. Most stock is counted per piece, so
            defaulting to it saves a search-and-tap on every single add;
            "وحدة إضافية" and any other unit remain one tap away as before.
            Creates the unit once on first use if the shop hasn't defined
            any units yet, instead of leaving new items with a blank base
            unit until someone sets one up manually.
            """
            nonlocal units
            existing = next((u for u in units if (u.get("name") or "").strip() == DEFAULT_UNIT_NAME), None)
            if existing:
                return str(existing["id"])
            try:
                new_id = ctx.definitions.create_unit(DEFAULT_UNIT_NAME)
            except Exception:
                return None
            units = ctx.definitions.list_units()
            return str(new_id)

        def open_rename_definition(entry: dict, is_category: bool) -> None:
            name_field = SelectAllTextField(label="الاسم", value=entry["name"])
            abbr_field = SelectAllTextField(label="الاختصار", value=entry.get("abbreviation") or "") if not is_category else None
            dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)

            def close(_=None):
                page.close(dialog)

            def save(_=None):
                try:
                    if is_category:
                        ctx.definitions.rename_category(int(entry["id"]), name_field.value or "")
                    else:
                        ctx.definitions.rename_unit(int(entry["id"]), name_field.value or "", abbr_field.value if abbr_field else None)
                    close()
                    notify("تم التحديث")
                    render_definitions_sheet()
                except Exception as exc:
                    notify(str(exc), kind="error")

            dialog.title = ft.Text(f"تعديل {'التصنيف' if is_category else 'الوحدة'}")
            field_list: list[ft.Control] = [name_field] + ([abbr_field] if abbr_field else [])
            dialog.content = ft.Container(ft.Column(field_list, spacing=10, tight=True), width=380)
            dialog.actions = [secondary_button("إلغاء", on_click=close, size="md"), primary_button("حفظ", icon=ft.Icons.SAVE_OUTLINED, on_click=save, width=None, size="md")]
            page.open(dialog)

        def confirm_delete_definition(entry: dict, is_category: bool) -> None:
            # Only reachable for entries with item_count == 0 (see
            # render_definitions_sheet — rows still in use aren't wrapped
            # in a Dismissible at all), but delete_category/delete_unit are
            # re-checked here too and any failure just restores the row via
            # render_definitions_sheet(), so a race is never destructive.
            label = "التصنيف" if is_category else "الوحدة"
            confirm = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)

            def close(_=None):
                page.close(confirm)
                render_definitions_sheet()  # restores the swiped-away row

            def remove(_=None):
                try:
                    if is_category:
                        ctx.definitions.delete_category(int(entry["id"]))
                    else:
                        ctx.definitions.delete_unit(int(entry["id"]))
                    page.close(confirm)
                    notify(f"تم حذف {label}", kind="success", sound_kind="delete")
                    render_definitions_sheet()
                except Exception as exc:
                    page.close(confirm)
                    notify(str(exc), kind="error")
                    render_definitions_sheet()

            confirm.title = ft.Text(f"حذف {label}")
            confirm.content = ft.Text(f"هل تريد حذف «{entry['name']}»؟")
            confirm.actions = [ft.TextButton("إلغاء", on_click=close), danger_button("حذف", icon=ft.Icons.DELETE_FOREVER, on_click=remove)]
            page.open(confirm)

        def render_definitions_sheet() -> None:
            sync_definitions_lists()
            is_categories = definitions_tab["value"] == "categories"

            def set_tab(key: str) -> None:
                definitions_tab["value"] = key
                render_definitions_sheet()

            def tab_chip(label: str, key: str, count: int):
                active = definitions_tab["value"] == key
                return ft.Container(
                    ft.Text(f"{label} ({count})", size=12, color=Colors.WHITE if active else Colors.TEXT_MUTED, weight=ft.FontWeight.BOLD if active else ft.FontWeight.W_500, text_align=ft.TextAlign.CENTER),
                    padding=ft.padding.symmetric(horizontal=14, vertical=9),
                    bgcolor=Colors.PRIMARY if active else Colors.WHITE,
                    border=ft.border.all(1, Colors.PRIMARY if active else Colors.BORDER),
                    border_radius=14, on_click=lambda _, k=key: set_tab(k), ink=True, expand=True,
                )

            data = categories if is_categories else units

            def _def_menu(row):
                entry = row.get("_entry") or {}
                items = [("تعديل", ft.Icons.EDIT_OUTLINED, lambda e=entry: open_rename_definition(e, is_categories))]
                if int(row.get("_count") or 0) == 0:
                    items.append(("حذف", ft.Icons.DELETE_OUTLINE, lambda e=entry: confirm_delete_definition(e, is_categories)))
                return items

            def_grid_rows = []
            for entry in data:
                count = int(entry.get("item_count") or 0)
                def_grid_rows.append({
                    "name": entry["name"],
                    "abbr": "" if is_categories else str(entry.get("abbreviation") or ""),
                    "count": f"{count} مادة" if count else "غير مستخدم",
                    "_count": count,
                    "_entry": entry,
                })
            def_columns = [GridColumn("name", "الاسم", width=240)]
            if not is_categories:
                def_columns.append(GridColumn("abbr", "الاختصار", width=120, align="center"))
            def_columns.append(GridColumn("count", "الاستخدام", width=150, align="center"))
            def_grid = DataGrid(
                columns=def_columns, rows=def_grid_rows, page=page,
                on_row_menu=_def_menu,
                center_cells=True, boxed=True, viewport_height=300,
                empty_text=("لا توجد تصنيفات بعد" if is_categories else "لا توجد وحدات بعد"),
            )

            new_name = SelectAllTextField(hint_text="تصنيف جديد…" if is_categories else "وحدة جديدة…", border_radius=20, content_padding=ft.padding.symmetric(horizontal=16, vertical=10), border_color=Colors.BORDER, expand=True)
            new_abbr = SelectAllTextField(hint_text="اختصار", border_radius=20, content_padding=ft.padding.symmetric(horizontal=14, vertical=10), border_color=Colors.BORDER, width=90) if not is_categories else None

            def add_new(_=None):
                try:
                    if is_categories:
                        ctx.definitions.create_category(new_name.value or "")
                    else:
                        ctx.definitions.create_unit(new_name.value or "", new_abbr.value if new_abbr else None)
                except Exception as exc:
                    notify(str(exc), kind="error")
                    return
                notify("تمت الإضافة")
                render_definitions_sheet()

            add_row_controls: list[ft.Control] = [new_name] + ([new_abbr] if new_abbr else []) + [
                ft.IconButton(ft.Icons.ADD_CIRCLE, icon_size=IconSize.HERO, icon_color=Colors.PRIMARY, tooltip="إضافة", on_click=add_new),
            ]
            add_card = ft.Container(
                ft.Column(
                    [
                        ft.Row(
                            [ft.Icon(ft.Icons.ADD_CIRCLE_OUTLINE, size=15, color=Colors.PRIMARY), ft.Text("إضافة تصنيف جديد" if is_categories else "إضافة وحدة جديدة", size=12, weight=ft.FontWeight.W_600, color=Colors.TEXT_MUTED_DARK)],
                            spacing=6,
                        ),
                        ft.Row(add_row_controls, spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    ],
                    spacing=8,
                ),
                padding=12, bgcolor=Colors.BACKGROUND_ALT, border_radius=Radius.MD,
            )

            definitions_sheet.content = sheets.sheet_frame(
                ft.Column(
                    [
                        sheets.sheet_handle(),
                        ft.Row(
                            [
                                _icon_bubble(ft.Icons.SELL_OUTLINED if is_categories else ft.Icons.STRAIGHTEN, color=Colors.PRIMARY, bgcolor=Colors.PRIMARY_BG),
                                ft.Column(
                                    [
                                        ft.Text("التصنيفات والوحدات", size=17, weight=ft.FontWeight.BOLD),
                                        ft.Text(f"{len(categories)} تصنيف، {len(units)} وحدة قياس", size=11, color=Colors.TEXT_SECONDARY),
                                    ],
                                    spacing=1, expand=True,
                                ),
                                header_close_button(lambda _: page.close(definitions_sheet)),
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=12,
                        ),
                        ft.Row([tab_chip("التصنيفات", "categories", len(categories)), tab_chip("الوحدات", "units", len(units))], spacing=8),
                        ft.Container(def_grid, height=300),
                        add_card,
                    ],
                    spacing=12, tight=True, scroll=ft.ScrollMode.AUTO,
                    horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                ),
                width=sheets.sheet_width(self.page),
            )
            page.update()

        def open_definitions_sheet(_=None) -> None:
            render_definitions_sheet()
            page.open(definitions_sheet)

        def open_barcode_print_dialog(
            entries: list[tuple[dict, int]],
            *,
            layout: str = "sheet",
            roll_width_mm: int | None = None,
        ) -> None:
            """entries: [(item_dict, copies), ...] for items that already have a barcode.

            ``layout``/``roll_width_mm`` come from the printer-type chip in
            open_bulk_barcode_sheet() above (falling back to the admin's saved
            default from core.barcode_settings when called directly, e.g. from
            a single-item action elsewhere) -- see barcode_labels_html()'s
            docstring for what each layout actually renders.
            """
            usable = [(it, max(1, int(n or 1))) for it, n in entries if str(it.get("barcode") or "").strip()]
            if not usable:
                notify("لا توجد مواد لها باركود ضمن التحديد")
                return
            total = sum(n for _, n in usable)
            is_roll = layout == "roll"
            roll_width_mm = roll_width_mm or barcode_settings.label_roll_width_mm(ctx.settings)
            sheet, sheet_w = sheets.new_desktop_sheet(self.page)
            price_qr_toggle = ft.Checkbox(
                label="إضافة رمز QR للسعر (يمسحه الزبون بكاميرا هاتفه)",
                value=barcode_settings.label_price_qr_default(ctx.settings),
            )
            show_price_toggle = ft.Checkbox(
                label="إظهار سعر البيع في الملصق",
                value=barcode_settings.label_show_price(ctx.settings),
            )
            show_company_toggle = ft.Checkbox(
                label="إظهار اسم الشركة داخل كل ملصق",
                value=barcode_settings.label_show_company(ctx.settings),
            )
            columns_field = SearchSelect(
                label="عدد الأعمدة",
                choices=[("2", "٢ أعمدة"), ("3", "٣ أعمدة"), ("4", "٤ أعمدة")],
                value=str(barcode_settings.label_columns(ctx.settings)),
                allow_clear=False,
                dropdown=True,
            )
            printer_note = ft.Container(
                ft.Row(
                    [
                        ft.Icon(ft.Icons.RECEIPT_LONG_OUTLINED if is_roll else ft.Icons.APPS_ROUNDED, size=16, color=Colors.PURPLE),
                        ft.Text(
                            f"طابعة حرارية — لفة {roll_width_mm} مم، ملصق واحد لكل صفحة" if is_roll else "ورق A4 — عدة ملصقات في كل صفحة",
                            size=11, color=Colors.TEXT_MUTED_DARK,
                        ),
                    ],
                    spacing=6,
                ),
                padding=ft.padding.symmetric(horizontal=10, vertical=8),
                bgcolor=Colors.PURPLE_BG, border_radius=Radius.SM,
            )

            def close(_=None):
                page.close(sheet)

            def build_html() -> str:
                labels = []
                for it, copies in usable:
                    for _ in range(copies):
                        labels.append({"name": it.get("name"), "barcode": it.get("barcode"), "price": it.get("selling_price")})
                try:
                    columns = int(columns_field.value or barcode_settings.label_columns(ctx.settings))
                except ValueError:
                    columns = barcode_settings.label_columns(ctx.settings)
                return ctx.documents.barcode_labels_html(
                    labels,
                    columns=columns,
                    include_price_qr=price_qr_toggle.value,
                    label_size=barcode_settings.label_dimensions(ctx.settings),
                    show_text=barcode_settings.label_show_text(ctx.settings),
                    show_price=show_price_toggle.value,
                    show_company_name=show_company_toggle.value,
                    layout=layout,
                    roll_width_mm=roll_width_mm,
                )

            async def do_print(_):
                close()
                if self.native_files is None:
                    notify("الطباعة الأصلية غير مهيأة في هذا البناء")
                    return
                try:
                    await self.native_files.print_html(
                        build_html(),
                        name="nano-barcode-labels",
                        paper_layout=layout,
                        roll_width_mm=roll_width_mm,
                    )
                except Exception as exc:
                    notify(str(exc), kind="error")

            async def do_pdf(_):
                close()
                if self.native_files is None:
                    notify("تصدير PDF غير مهيأ في هذا البناء")
                    return
                try:
                    await self.native_files.share_pdf(
                        build_html(),
                        filename="nano_barcode_labels.pdf",
                        paper_layout=layout,
                        roll_width_mm=roll_width_mm,
                    )
                except Exception as exc:
                    notify(str(exc), kind="error")

            async def do_preview(_):
                if self.native_files is None:
                    notify("المعاينة غير مهيأة في هذا البناء")
                    return
                try:
                    result = await preview_document(
                        self.native_files,
                        build_html(),
                        name="nano-barcode-labels",
                        layout=layout,
                        roll_width_mm=roll_width_mm,
                    )
                    notify("تم فتح المعاينة في المتصفح." if result == "browser" else "تم تجهيز معاينة PDF.")
                except Exception as exc:
                    notify(f"تعذرت المعاينة: {exc}", kind="error")

            surface_label = f"لفة حرارية {roll_width_mm} مم" if is_roll else "ورق A4"
            label_rows = [
                {"name": it.get("name") or "—", "barcode": it.get("barcode") or "—", "copies": int(copies or 1)}
                for it, copies in usable
            ]
            labels_grid = DataGrid(
                columns=[
                    GridColumn("name", "المادة"),
                    GridColumn("barcode", "الباركود", width=180, align="center"),
                    GridColumn("copies", "عدد الملصقات", width=140, align="center", kind="number"),
                ],
                rows=label_rows, center_cells=True, boxed=True,
                viewport_height=min(220, 40 + 34 * len(label_rows)),
                empty_text="لا توجد مواد",
            )
            sheet.content = sheets.sheet_frame(
                ft.Column(
                    [
                        ft.Row(
                            [
                                ft.Text("طباعة ملصقات الباركود", size=18, weight=ft.FontWeight.BOLD, expand=True),
                                header_close_button(close),
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        ft.Text(f"سيتم إنشاء {total} ملصق باركود لِـ {len(usable)} مادة على {surface_label}."),
                        labels_grid,
                        printer_note,
                        *([columns_field] if not is_roll else []),
                        show_price_toggle,
                        show_company_toggle,
                        price_qr_toggle,
                        ft.Text("تغيير هذه الخيارات يؤثر على هذه الطباعة فقط؛ الافتراضيات محفوظة في الإدارة.", size=10, color=Colors.TEXT_SECONDARY),
                        ft.Row(
                            [
                                secondary_button("إلغاء", icon=ft.Icons.CLOSE, on_click=close),
                                ft.OutlinedButton("معاينة", icon=ft.Icons.VISIBILITY_OUTLINED, on_click=do_preview),
                                ft.OutlinedButton("تصدير PDF", icon=ft.Icons.DESCRIPTION_OUTLINED, on_click=do_pdf),
                                ft.FilledButton("طباعة", icon=ft.Icons.PRINT_OUTLINED, on_click=do_print),
                            ],
                            spacing=8, wrap=True,
                        ),
                    ],
                    spacing=10, tight=True, scroll=ft.ScrollMode.AUTO,
                ),
                width=sheet_w,
            )
            page.open(sheet)

        def open_barcode_with_profile(entries: list[tuple[dict, int]]) -> None:
            async def open_labels(layout: str, width: int) -> None:
                await asyncio.sleep(0.1)
                open_barcode_print_dialog(entries, layout=layout, roll_width_mm=width)

            def preview_labels(layout: str, width: int) -> str:
                labels = [
                    {"name": item.get("name"), "barcode": item.get("barcode"), "price": item.get("selling_price")}
                    for item, copies in entries
                    for _ in range(max(1, int(copies or 1)))
                    if str(item.get("barcode") or "").strip()
                ]
                if not labels:
                    raise ValueError("لا توجد مواد لها باركود ضمن التحديد")
                return ctx.documents.barcode_labels_html(
                    labels,
                    columns=barcode_settings.label_columns(ctx.settings),
                    include_price_qr=barcode_settings.label_price_qr_default(ctx.settings),
                    label_size=barcode_settings.label_dimensions(ctx.settings),
                    show_text=barcode_settings.label_show_text(ctx.settings),
                    show_price=barcode_settings.label_show_price(ctx.settings),
                    show_company_name=barcode_settings.label_show_company(ctx.settings),
                    layout=layout,
                    roll_width_mm=width,
                )

            open_print_profile_dialog(
                page,
                ctx.settings,
                open_labels,
                title="نوع ورق ملصقات الباركود",
                initial_layout=barcode_settings.label_layout(ctx.settings),
                initial_roll_width=barcode_settings.label_roll_width(ctx.settings),
                surface="label",
                native_files=self.native_files,
                preview_builder=preview_labels,
            )

        def open_item_card_sheet(item: dict) -> None:
            """Issue a signed QR 'item card' for one item -- a two-page
            sheet (choose what to include, then share) instead of one
            cluttered form, matching the design agreed on above."""
            include_selling = ft.Checkbox(label="تضمين سعر البيع", value=True)
            include_purchase = ft.Checkbox(label="تضمين سعر الشراء (يكشف تكلفتك لمن يمسح الرمز)", value=False)
            include_category = ft.Checkbox(label="تضمين التصنيف", value=bool(item.get("category_name")))
            include_unit = ft.Checkbox(label="تضمين الوحدة", value=True)
            size_text = ft.Text("", size=10, color=Colors.TEXT_FAINT)

            item_units = ctx.items.units(int(item["id"])) if item.get("id") else []
            base_unit_row = next((u for u in item_units if u.get("is_base")), None)
            base_unit_name = (base_unit_row or {}).get("name")

            def build_payload() -> str:
                return ctx.items.build_item_card(
                    name=item.get("name") or "",
                    barcode=item.get("barcode") or "",
                    purchase_price=float(item.get("purchase_price") or 0) if include_purchase.value else None,
                    selling_price=float(item.get("selling_price") or 0) if include_selling.value else None,
                    unit=base_unit_name if include_unit.value else None,
                    category=item.get("category_name") if include_category.value else None,
                )

            def size_reading(payload: str) -> tuple[str, str]:
                n = len(payload.encode("utf-8"))
                color = Colors.WARNING_DARK if n > 200 else Colors.TEXT_FAINT
                return f"الحجم التقريبي: {n} بايت — كلما قلّت الحقول كان المسح أسرع وأوثق", color

            def on_option_change(_=None):
                size_text.value, size_text.color = size_reading(build_payload())
                size_text.update()

            for cb in (include_selling, include_purchase, include_category, include_unit):
                cb.on_change = on_option_change

            def item_card_document_html() -> str:
                return ctx.documents.item_card_html(
                    payload=build_payload(), name=item.get("name") or "", barcode=item.get("barcode"),
                    purchase_price=float(item.get("purchase_price") or 0) if include_purchase.value else None,
                    selling_price=float(item.get("selling_price") or 0) if include_selling.value else None,
                    unit=base_unit_name if include_unit.value else None,
                    category=item.get("category_name") if include_category.value else None,
                )

            async def do_print(_=None):
                if self.native_files is None:
                    notify("الطباعة الأصلية غير مهيأة في هذا البناء")
                    return

                async def print_selected(layout: str, width: int) -> None:
                    try:
                        html = apply_print_profile(item_card_document_html(), layout, width)
                        await self.native_files.print_html(
                            html,
                            name="nano-item-card",
                            paper_layout=layout,
                            roll_width_mm=width,
                        )
                    except Exception as exc:
                        notify(str(exc), kind="error")

                open_print_profile_dialog(
                    page,
                    ctx.settings,
                    print_selected,
                    surface="item",
                    native_files=self.native_files,
                    preview_builder=lambda _layout, _width: item_card_document_html(),
                )

            async def do_pdf(_=None):
                if self.native_files is None:
                    notify("تصدير PDF غير مهيأ في هذا البناء")
                    return

                async def share_selected(layout: str, width: int) -> None:
                    try:
                        html = apply_print_profile(item_card_document_html(), layout, width)
                        await self.native_files.share_pdf(
                            html,
                            filename=f"nano_item_card_{item.get('id')}.pdf",
                            paper_layout=layout,
                            roll_width_mm=width,
                        )
                    except Exception as exc:
                        notify(str(exc), kind="error")

                open_print_profile_dialog(
                    page,
                    ctx.settings,
                    share_selected,
                    title="تنسيق ملف PDF",
                    surface="item",
                    native_files=self.native_files,
                    preview_builder=lambda _layout, _width: item_card_document_html(),
                )

            def render_page(idx: int, nav):
                if idx == 0:
                    # Initial value primed directly (no .update()) -- same
                    # reasoning as the margin/checksum priming in the item
                    # editor above: these controls aren't attached to the
                    # page yet at this point.
                    size_text.value, size_text.color = size_reading(build_payload())
                    body = ft.Column(
                        [
                            ft.Text(f"{item.get('name')}", weight=ft.FontWeight.BOLD),
                            ft.Text("اختر البيانات التي تُضمَّن داخل رمز البطاقة قبل مشاركتها", size=11, color=Colors.TEXT_SECONDARY),
                            include_selling, include_purchase, include_category, include_unit,
                            size_text,
                        ],
                        spacing=6, tight=True,
                    )
                    footer = [
                        secondary_button("إلغاء", on_click=lambda _: nav.close(), size="md"),
                        primary_button("التالي", icon=ft.Icons.ARROW_BACK_ROUNDED, on_click=lambda _: nav.next(), width=None, size="md"),
                    ]
                    return "الخطوة ١ من ٢ — اختيار البيانات", body, footer

                summary_rows = [ft.Text(item.get("name") or "", weight=ft.FontWeight.BOLD)]
                if item.get("barcode"):
                    summary_rows.append(ft.Text(f"الباركود: {item.get('barcode')}", size=11, color=Colors.TEXT_SECONDARY))
                if include_selling.value:
                    summary_rows.append(
                        ft.Row(
                            [
                                ft.Text("سعر البيع: ", size=11, color=Colors.TEXT_SECONDARY),
                                ft.Text(self.money(item.get("selling_price"), field="price"), size=11, weight=ft.FontWeight.BOLD, color=Colors.TEXT_SECONDARY),
                            ],
                            spacing=0, tight=True,
                        )
                    )
                if include_purchase.value:
                    summary_rows.append(
                        ft.Row(
                            [
                                ft.Text("سعر الشراء: ", size=11, color=Colors.TEXT_SECONDARY),
                                ft.Text(self.private_money(item.get("purchase_price")), size=11, weight=ft.FontWeight.BOLD, color=Colors.TEXT_SECONDARY),
                            ],
                            spacing=0, tight=True,
                        )
                    )
                if include_category.value and item.get("category_name"):
                    summary_rows.append(ft.Text(f"التصنيف: {item.get('category_name')}", size=11, color=Colors.TEXT_SECONDARY))
                if include_unit.value and base_unit_name:
                    summary_rows.append(ft.Text(f"الوحدة: {base_unit_name}", size=11, color=Colors.TEXT_SECONDARY))
                body = ft.Column(
                    [
                        ft.Container(
                            ft.Column(summary_rows, spacing=3),
                            padding=12, bgcolor=Colors.PRIMARY_BG, border_radius=Radius.MD,
                            border=ft.border.all(1, Colors.PRIMARY_BORDER),
                        ),
                        ft.Text(
                            "المسح على جهاز آخر لنفس منشأتك يضيفها فورًا كموثوقة. من جهاز خارجي، تظهر كبيانات غير موثّقة تحتاج مراجعة قبل الحفظ.",
                            size=10, color=Colors.TEXT_FAINT,
                        ),
                    ],
                    spacing=10, tight=True,
                )
                footer = [
                    secondary_button("رجوع", icon=ft.Icons.ARROW_FORWARD_ROUNDED, on_click=lambda _: nav.back(), size="md"),
                    ft.OutlinedButton("طباعة", icon=ft.Icons.PRINT_OUTLINED, on_click=do_print),
                    ft.FilledButton("مشاركة PDF", icon=ft.Icons.IOS_SHARE_ROUNDED, on_click=do_pdf),
                ]
                return "الخطوة ٢ من ٢ — جاهزة للمشاركة", body, footer

            _open_paged_sheet(
                page, icon=ft.Icons.QR_CODE_2_ROUNDED, icon_color=Colors.PRIMARY, icon_bg=Colors.PRIMARY_BG,
                title="بطاقة المادة", page_count=2, render_page=render_page,
            )

        def open_import_card_sheet(_=None) -> None:
            """Scan a signed item card issued by open_item_card_sheet() (or
            an external one) and add/update the matching item -- a
            scan-then-confirm two-page flow instead of one screen mixing
            camera control and a data-entry form."""
            state = {"parsed": None, "status": None, "match": None, "nav": None, "merge_mode": "update"}
            scan_status = ft.Text("", size=11, color=Colors.TEXT_SECONDARY)

            async def do_scan(_=None):
                if self.native_files is None:
                    scan_status.value = "مسح الباركود غير مهيأ في هذا البناء"
                    scan_status.color = Colors.DANGER
                    page.update()
                    return
                scan_status.value = "جارٍ فتح الكاميرا..."
                scan_status.color = Colors.TEXT_SECONDARY
                page.update()
                try:
                    code = await self.native_files.scan_barcode()
                except Exception as exc:
                    scan_status.value = str(exc); scan_status.color = Colors.DANGER; page.update()
                    return
                if not code:
                    scan_status.value = "لم تتم قراءة أي رمز (تم الإلغاء أو رفض إذن الكاميرا)"
                    scan_status.color = Colors.DANGER
                    page.update()
                    return
                status, parsed, reason = ctx.items.verify_item_card(code)
                if status == "invalid":
                    scan_status.value = reason
                    scan_status.color = Colors.DANGER
                    scan_status.update()
                    return
                state["status"] = status
                state["parsed"] = parsed
                name = parsed.get("name") or ""
                barcode = parsed.get("barcode")
                state["match"] = None
                if barcode:
                    # Indexed point lookup instead of scanning every item.
                    exact = ctx.items.find_by_barcode(barcode)
                    if exact:
                        state["match"] = exact
                if state["match"] is None and name:
                    similar = ctx.items.find_similar_names(name)
                    if similar:
                        found = next(
                            (i for i in ctx.items.list(search=similar[0], limit=5)
                             if i.get("name") == similar[0]),
                            None,
                        )
                        state["match"] = found
                state["merge_mode"] = "update" if state["match"] else "new"
                state["nav"].next()  # advance to the confirm page

            def do_save(nav) -> None:
                parsed = state["parsed"]
                if not parsed:
                    return
                cat_id = None
                if parsed.get("category"):
                    found_cat = next((c for c in categories if c["name"] == parsed["category"]), None)
                    cat_id = found_cat["id"] if found_cat else None
                unit_id = None
                if parsed.get("unit"):
                    found_unit = next((u for u in units if u["name"] == parsed["unit"]), None)
                    unit_id = found_unit["id"] if found_unit else None
                unit_id = unit_id or ensure_default_unit_id()
                kwargs = dict(
                    name=parsed.get("name") or "",
                    item_type="مخزون",
                    category_id=cat_id,
                    purchase_price=parsed.get("purchase_price") or 0,
                    selling_price=parsed.get("selling_price") or 0,
                    base_unit_id=int(unit_id) if unit_id else None,
                    item_units=[],
                    barcode=parsed.get("barcode"),
                )
                try:
                    match = state["match"] if state["merge_mode"] == "update" else None
                    if match:
                        ctx.items.update(int(match["id"]), **kwargs)
                        notify("تم تحديث المادة الموجودة")
                    else:
                        ctx.items.create(quantity=0, **kwargs)
                        notify("تمت إضافة المادة من البطاقة")
                    nav.close()
                    refresh()
                except Exception as exc:
                    notify(str(exc), kind="error")

            def render_page(idx: int, nav):
                state["nav"] = nav
                if idx == 0:
                    body = ft.Column(
                        [
                            ft.Text(f"وجّه الكاميرا نحو بطاقة QR لمادة صادرة من {branding.APP_NAME_AR} (من هذا الجهاز أو من جهاز آخر).", size=12, color=Colors.TEXT_SECONDARY),
                            ft.FilledButton("فتح الكاميرا ومسح البطاقة", icon=ft.Icons.QR_CODE_SCANNER, on_click=do_scan, visible=supports("barcode_camera_scan")),
                            scan_status,
                        ],
                        spacing=12, tight=True,
                    )
                    footer = [secondary_button("إلغاء", on_click=lambda _: nav.close(), size="md")]
                    return "الخطوة ١ من ٢ — المسح", body, footer

                parsed = state["parsed"] or {}
                status = state["status"]
                badge_map = {
                    "trusted": ("موقّعة ومطابقة — من هذا الجهاز أو من نفس منشأتك", Colors.SUCCESS_DARK, Colors.SUCCESS_BG),
                    "external": ("من مصدر خارجي — راجع البيانات قبل الحفظ", Colors.WARNING_DARK, Colors.WARNING_BG),
                }
                badge_text, badge_color, badge_bg = badge_map.get(status, ("", Colors.TEXT_SECONDARY, Colors.BACKGROUND_ALT))
                rows = [ft.Text(parsed.get("name") or "", weight=ft.FontWeight.BOLD)]
                if parsed.get("barcode"):
                    rows.append(ft.Text(f"الباركود: {parsed['barcode']}", size=11, color=Colors.TEXT_SECONDARY))
                if parsed.get("selling_price") is not None:
                    rows.append(
                        ft.Row(
                            [
                                ft.Text("سعر البيع: ", size=11, color=Colors.TEXT_SECONDARY),
                                ft.Text(self.money(parsed["selling_price"], field="price"), size=11, weight=ft.FontWeight.BOLD, color=Colors.TEXT_SECONDARY),
                            ],
                            spacing=0, tight=True,
                        )
                    )
                if parsed.get("purchase_price") is not None:
                    rows.append(
                        ft.Row(
                            [
                                ft.Text("سعر الشراء: ", size=11, color=Colors.TEXT_SECONDARY),
                                ft.Text(self.private_money(parsed["purchase_price"]), size=11, weight=ft.FontWeight.BOLD, color=Colors.TEXT_SECONDARY),
                            ],
                            spacing=0, tight=True,
                        )
                    )
                if parsed.get("category"):
                    rows.append(ft.Text(f"التصنيف: {parsed['category']}", size=11, color=Colors.TEXT_SECONDARY))
                if parsed.get("unit"):
                    rows.append(ft.Text(f"الوحدة: {parsed['unit']}", size=11, color=Colors.TEXT_SECONDARY))

                extra: list[ft.Control] = []
                if state["match"]:
                    def on_merge_mode_change(value):
                        state["merge_mode"] = value
                    merge_toggle = SegmentedToggle(
                        options=[
                            ("update", f"تحديث «{state['match'].get('name')}»"),
                            ("new", "مادة جديدة منفصلة"),
                        ],
                        value=state["merge_mode"],
                        on_change=lambda _: on_merge_mode_change(merge_toggle.value),
                    )
                    extra = [
                        ft.Text("توجد مادة مطابقة أو مشابهة بالفعل بهذا الجهاز:", size=11, weight=ft.FontWeight.W_600, color=Colors.TEXT_SECONDARY),
                        merge_toggle,
                    ]

                body = ft.Column(
                    [
                        ft.Container(
                            ft.Text(badge_text, size=11, weight=ft.FontWeight.W_600, color=badge_color),
                            padding=ft.padding.symmetric(horizontal=10, vertical=6), bgcolor=badge_bg, border_radius=20,
                        ),
                        ft.Container(ft.Column(rows, spacing=3), padding=12, bgcolor=Colors.BACKGROUND_ALT, border_radius=Radius.MD),
                        *extra,
                    ],
                    spacing=10, tight=True,
                )
                footer = [
                    secondary_button("رجوع للمسح", icon=ft.Icons.ARROW_FORWARD_ROUNDED, on_click=lambda _: nav.goto(0), size="md"),
                    primary_button("حفظ", icon=ft.Icons.CHECK_ROUNDED, on_click=lambda _: do_save(nav), width=None, size="md"),
                ]
                return "الخطوة ٢ من ٢ — المعاينة والحفظ", body, footer

            _open_paged_sheet(
                page, icon=ft.Icons.QR_CODE_SCANNER, icon_color=Colors.PURPLE, icon_bg=Colors.PURPLE_BG,
                title="استيراد بطاقة مادة", page_count=2, render_page=render_page,
            )

        def open_bulk_barcode_sheet(_=None) -> None:
            PAGE = 60
            state = {"search": "", "offset": 0, "total": 0}
            selected: set[int] = set()
            copies: dict[int, int] = {}
            row_checks: dict[int, ft.Checkbox] = {}

            sheet, _sheet_w = sheets.new_desktop_sheet(self.page)

            printer_layout = SegmentedToggle(
                options=[SegmentOption(k, v) for k, v in barcode_settings.LABEL_LAYOUT_LABELS.items()],
                value=barcode_settings.label_layout(ctx.settings),
            )
            roll_width_toggle = SegmentedToggle(
                options=[SegmentOption(k, v) for k, v in barcode_settings.LABEL_ROLL_WIDTH_LABELS.items()],
                value=barcode_settings.label_roll_width(ctx.settings),
            )
            roll_width_row = ft.Row(
                [ft.Text("عرض اللفة:", size=11, color=Colors.TEXT_SECONDARY), roll_width_toggle],
                spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                visible=printer_layout.value == "roll",
            )

            def on_layout_change(_=None) -> None:
                roll_width_row.visible = printer_layout.value == "roll"
                roll_width_row.update()

            printer_layout.on_change = on_layout_change

            def close(_=None):
                page.close(sheet)

            def copies_value(item_id: int) -> int:
                try:
                    return max(1, int(float(copies.get(item_id, 1))))
                except Exception:
                    return 1

            def _row(it: dict) -> ft.Control:
                item_id = int(it["id"])
                cb = ft.Checkbox(
                    value=item_id in selected,
                    on_change=lambda e, i=item_id: _toggle(i, bool(e.control.value)),
                )
                row_checks[item_id] = cb
                copies_field = SelectAllTextField(
                    value=str(copies_value(item_id)), width=56,
                    text_align=ft.TextAlign.CENTER, keyboard_type=ft.KeyboardType.NUMBER, dense=True,
                    on_change=lambda e, i=item_id: _set_copies(i, e.control.value),
                )
                return ft.Container(
                    ft.Row(
                        [
                            cb,
                            ft.Column(
                                [
                                    ft.Text(it["name"], size=12, weight=ft.FontWeight.W_600),
                                    ft.Text(str(it.get("barcode") or ""), size=9, color=Colors.TEXT_SECONDARY, font_family="monospace"),
                                ],
                                expand=True, spacing=1,
                            ),
                            ft.Column(
                                [ft.Text("نسخ", size=9, color=Colors.TEXT_FAINT), copies_field],
                                spacing=1, horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=8,
                    ),
                    padding=ft.padding.symmetric(horizontal=10, vertical=8),
                    bgcolor=Colors.WHITE, border=ft.border.all(1, Colors.BORDER), border_radius=14, shadow=Shadow.SM,
                )

            list_column = ft.Column(spacing=8)
            load_more_btn = ft.TextButton("عرض المزيد", icon=ft.Icons.KEYBOARD_ARROW_DOWN_ROUNDED)
            more_wrap = ft.Container(load_more_btn, visible=False)

            counter_text = ft.Text("لم يتم تحديد أي مادة بعد", size=11, color=Colors.TEXT_SECONDARY)
            counter_badge = ft.Container(
                counter_text, padding=ft.padding.symmetric(horizontal=10, vertical=6),
                bgcolor=Colors.BACKGROUND_ALT, border=ft.border.all(1, Colors.BORDER), border_radius=20,
            )
            confirm_button = ft.FilledButton("متابعة", icon=ft.Icons.QR_CODE_2, expand=True, disabled=True)
            select_all_box = ft.Checkbox(value=False, label="تحديد الكل")

            def _safe_update(*controls):
                for control in controls:
                    try:
                        control.update()
                    except Exception:
                        pass

            def _update_summary():
                n = len(selected)
                counter_text.value = f"{n} محدّدة للطباعة" if n else "لم يتم تحديد أي مادة بعد"
                counter_badge.bgcolor = Colors.PRIMARY_BG if n else Colors.BACKGROUND_ALT
                counter_badge.border = ft.border.all(1, Colors.PRIMARY_BORDER if n else Colors.BORDER)
                confirm_button.disabled = n == 0
                confirm_button.text = f"متابعة ({n})" if n else "متابعة"
                _safe_update(counter_text, counter_badge, confirm_button)

            def _toggle(item_id: int, value: bool):
                if value:
                    selected.add(item_id)
                    copies.setdefault(item_id, 1)
                else:
                    selected.discard(item_id)
                _update_summary()

            def _set_copies(item_id: int, raw):
                try:
                    copies[item_id] = max(1, int(float(raw or 1)))
                except Exception:
                    copies[item_id] = 1

            def _toggle_all(e):
                value = bool(e.control.value)
                try:
                    ids = ctx.items.list_ids(state["search"], mode="has_barcode")
                except Exception as exc:
                    notify(str(exc), kind="error")
                    return
                if value:
                    selected.update(ids)
                else:
                    selected.difference_update(ids)
                for item_id, cb in row_checks.items():
                    cb.value = item_id in selected
                    try:
                        cb.update()
                    except Exception:
                        pass
                _update_summary()

            def _page(reset: bool):
                if reset:
                    state["offset"] = 0
                    list_column.controls.clear()
                    row_checks.clear()
                try:
                    state["total"] = ctx.items.count(state["search"], mode="has_barcode")
                    rows = ctx.items.list(state["search"], PAGE, state["offset"], mode="has_barcode")
                except Exception as exc:
                    notify(str(exc), kind="error")
                    return
                for it in rows:
                    list_column.controls.append(_row(it))
                state["offset"] += len(rows)
                more_wrap.visible = state["offset"] < state["total"]
                _safe_update(list_column, more_wrap)
                _update_summary()

            def confirm(_=None):
                if not selected:
                    notify("اختر مادة واحدة على الأقل للطباعة")
                    return
                try:
                    rows = ctx.items.list_by_ids(list(selected))
                except Exception as exc:
                    notify(str(exc), kind="error")
                    return
                entries = [
                    (row, copies_value(int(row["id"])))
                    for row in rows if str(row.get("barcode") or "").strip()
                ]
                if not entries:
                    notify("المواد المحددة بلا باركود")
                    return
                layout = printer_layout.value or barcode_settings.DEFAULT_LABEL_LAYOUT
                roll_width_mm = barcode_settings.LABEL_ROLL_WIDTH_MM.get(
                    roll_width_toggle.value or "", barcode_settings.label_roll_width_mm(ctx.settings)
                )
                close()
                open_barcode_print_dialog(entries, layout=layout, roll_width_mm=roll_width_mm)

            confirm_button.on_click = confirm
            select_all_box.on_change = _toggle_all
            load_more_btn.on_click = lambda _=None: _page(reset=False)

            search_field = SelectAllTextField(
                hint_text="ابحث بالاسم أو الباركود...", prefix_icon=ft.Icons.SEARCH, dense=True,
                border_radius=20, content_padding=ft.padding.symmetric(horizontal=14, vertical=8),
                border_color=Colors.BORDER,
            )

            def _search(_=None):
                state["search"] = (search_field.value or "").strip()
                _page(reset=True)

            search_field.on_change = _search

            printer_section = ft.Container(
                ft.Column(
                    [
                        ft.Row([ft.Icon(ft.Icons.PRINT_OUTLINED, size=15, color=Colors.TEXT_SECONDARY), ft.Text("نوع الطابعة", size=12, weight=ft.FontWeight.W_600, color=Colors.TEXT_MUTED_DARK)], spacing=6),
                        printer_layout,
                        roll_width_row,
                    ],
                    spacing=8,
                ),
                padding=12, bgcolor=Colors.BACKGROUND_ALT, border_radius=Radius.MD,
            )

            sheet.content = ft.Container(
                ft.Column(
                    [
                        ft.Container(width=44, height=5, bgcolor=Colors.BORDER_STRONG, border_radius=10, alignment=ft.alignment.center),
                        ft.Row(
                            [
                                _icon_bubble(ft.Icons.QR_CODE_2_ROUNDED, color=Colors.PURPLE, bgcolor=Colors.PURPLE_BG),
                                ft.Column(
                                    [
                                        ft.Text("طباعة ملصقات الباركود", size=17, weight=ft.FontWeight.BOLD),
                                        ft.Text("ابحث عن المواد وحددها ثم اختر عدد النسخ ونوع الطابعة", size=11, color=Colors.TEXT_SECONDARY),
                                    ],
                                    spacing=1, expand=True,
                                ),
                                header_close_button(close),
                            ],
                            spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        printer_section,
                        search_field,
                        ft.Row([select_all_box, ft.Container(expand=True), counter_badge], vertical_alignment=ft.CrossAxisAlignment.CENTER),
                        ft.Container(list_column, height=300),
                        more_wrap,
                        ft.Row(
                            [
                                ft.OutlinedButton("إلغاء", on_click=close, expand=True),
                                confirm_button,
                            ],
                            spacing=10,
                        ),
                    ],
                    spacing=12, tight=True, scroll=ft.ScrollMode.AUTO,
                    horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                ),
                padding=ft.padding.only(left=18, right=18, top=12, bottom=20),
                bgcolor=Colors.WHITE,
                border_radius=ft.border_radius.only(top_left=28, top_right=28),
                shadow=Shadow.LG,
            )
            sheet.content.width = _sheet_w
            page.open(sheet)
            _page(reset=True)

        def open_bulk_edit_sheet(_=None) -> None:
            """Bulk edit as a real selectable table: search, pick rows, then move
            category or scale the selling price. Scrolling loads more rows."""
            PAGE = 60
            state = {"search": "", "offset": 0, "total": 0, "loading": False}
            selected: set[int] = set()
            sheet, _sheet_w = sheets.new_desktop_sheet(self.page)

            def close(_=None):
                page.close(sheet)

            def _update_summary():
                n = len(selected)
                counter_text.value = f"{n} محدّدة" if n else "لم يتم تحديد أي مادة"
                counter_badge.bgcolor = Colors.PRIMARY_BG if n else Colors.BACKGROUND_ALT
                counter_badge.border = ft.border.all(1, Colors.PRIMARY_BORDER if n else Colors.BORDER)
                move_button.disabled = n == 0 or not move_category.value
                price_button.disabled = n == 0
                for c in (counter_text, counter_badge, move_button, price_button):
                    try:
                        c.update()
                    except Exception:
                        pass

            def _on_selection(rows):
                selected.clear()
                for r in rows:
                    try:
                        selected.add(int(r["id"]))
                    except Exception:
                        pass
                _update_summary()

            def _page(reset: bool) -> None:
                if state["loading"] and not reset:
                    return
                state["loading"] = True
                if reset:
                    state["offset"] = 0
                try:
                    total = ctx.items.count(state["search"])
                    rows = ctx.items.list(state["search"], PAGE, state["offset"])
                except Exception as exc:
                    state["loading"] = False
                    notify(str(exc), kind="error")
                    return
                state["total"] = int(total)
                payload = [dict(r) for r in rows]
                if reset:
                    edit_grid.set_rows(payload)
                else:
                    edit_grid.append_rows(payload)
                state["offset"] += len(rows)
                state["loading"] = False
                _update_summary()

            edit_grid = DataGrid(
                columns=[
                    GridColumn("name", "اسم المادة"),
                    GridColumn("category_name", "التصنيف", width=170, align="center"),
                    GridColumn("selling_price", "سعر البيع", width=150, align="end", kind="money"),
                ],
                rows=[], page=page, selectable=True,
                on_selection_change=_on_selection,
                on_load_more=lambda: _page(False),
                center_cells=True, boxed=True,
                empty_text="لا توجد مواد",
            )

            search_field = SelectAllTextField(
                hint_text="ابحث بالاسم أو الباركود...", prefix_icon=ft.Icons.SEARCH, dense=True,
                border_radius=20, content_padding=ft.padding.symmetric(horizontal=14, vertical=8),
                border_color=Colors.BORDER,
            )
            search_field.on_focus = lambda e: edit_grid.disarm()

            def _search(_=None):
                state["search"] = (search_field.value or "").strip()
                _page(reset=True)

            search_field.on_change = _search

            counter_text = ft.Text("لم يتم تحديد أي مادة", size=11, color=Colors.TEXT_SECONDARY)
            counter_badge = ft.Container(
                counter_text, padding=ft.padding.symmetric(horizontal=10, vertical=6),
                bgcolor=Colors.BACKGROUND_ALT, border=ft.border.all(1, Colors.BORDER), border_radius=20,
            )

            move_category = ft.Dropdown(
                label="نقل التصنيف إلى",
                options=[ft.dropdown.Option(key=str(c["id"]), text=c["name"]) for c in categories],
                filled=True, bgcolor=Colors.BACKGROUND_ALT,
                border_radius=Radius.MD, border_color=Colors.BORDER, expand=2,
            )
            move_category.on_change = lambda _=None: _update_summary()
            move_button = ft.FilledButton("نقل المحدد", icon=ft.Icons.DRIVE_FILE_MOVE_OUTLINED, disabled=True, expand=1)

            price_mode = {"value": "up"}
            price_pct = SelectAllTextField(label="النسبة %", value="10", keyboard_type=ft.KeyboardType.NUMBER, width=90)
            up_chip = ft.Container(ft.Text("رفع", size=12, weight=ft.FontWeight.W_600), padding=ft.padding.symmetric(horizontal=14, vertical=9), border_radius=12, ink=True)
            down_chip = ft.Container(ft.Text("خفض", size=12, weight=ft.FontWeight.W_600), padding=ft.padding.symmetric(horizontal=14, vertical=9), border_radius=12, ink=True)

            def style_price_mode(do_update: bool = True):
                up_chip.bgcolor = Colors.PRIMARY if price_mode["value"] == "up" else Colors.WHITE
                up_chip.content.color = Colors.WHITE if price_mode["value"] == "up" else Colors.TEXT_MUTED
                up_chip.border = ft.border.all(1, Colors.PRIMARY if price_mode["value"] == "up" else Colors.BORDER)
                down_chip.bgcolor = Colors.DANGER if price_mode["value"] == "down" else Colors.WHITE
                down_chip.content.color = Colors.WHITE if price_mode["value"] == "down" else Colors.TEXT_MUTED
                down_chip.border = ft.border.all(1, Colors.DANGER if price_mode["value"] == "down" else Colors.BORDER)
                if do_update:
                    up_chip.update()
                    down_chip.update()

            def set_price_mode(mode: str):
                price_mode["value"] = mode
                style_price_mode()

            up_chip.on_click = lambda _: set_price_mode("up")
            down_chip.on_click = lambda _: set_price_mode("down")
            style_price_mode(do_update=False)
            price_button = ft.FilledButton("تطبيق على سعر البيع", icon=ft.Icons.PERCENT, disabled=True, expand=True)

            def apply_category_move(_=None):
                ids = list(selected)
                if not ids or not move_category.value:
                    return
                try:
                    moved = ctx.items.bulk_set_category(ids, int(move_category.value))
                except Exception as exc:
                    notify(str(exc), kind="error")
                    return
                notify(f"تم نقل {moved} مادة إلى التصنيف الجديد", sound_kind="success")
                close()
                refresh()

            def apply_price_change(_=None):
                ids = list(selected)
                if not ids:
                    return
                try:
                    pct = float(price_pct.value or 0)
                except ValueError:
                    notify("النسبة يجب أن تكون رقمًا")
                    return
                if pct == 0:
                    notify("أدخل نسبة تغيير غير صفرية")
                    return
                try:
                    changed = ctx.items.bulk_scale_selling_price(ids, pct, up=price_mode["value"] == "up")
                except Exception as exc:
                    notify(str(exc), kind="error")
                    return
                notify(f"تم تعديل سعر البيع لـ {changed} مادة", sound_kind="success")
                close()
                refresh()

            move_button.on_click = apply_category_move
            price_button.on_click = apply_price_change

            def _action_card(icon: str, title: str, controls: list[ft.Control]) -> ft.Container:
                return ft.Container(
                    ft.Column(
                        [
                            ft.Row([ft.Icon(icon, size=15, color=Colors.PRIMARY), ft.Text(title, size=12, weight=ft.FontWeight.W_600, color=Colors.TEXT_MUTED_DARK)], spacing=6),
                            *controls,
                        ],
                        spacing=10,
                    ),
                    padding=12, bgcolor=Colors.BACKGROUND_ALT, border_radius=Radius.MD,
                )

            move_card = _action_card(
                ft.Icons.DRIVE_FILE_MOVE_OUTLINED, "نقل إلى تصنيف",
                [ft.Row([move_category, move_button], spacing=8, vertical_alignment=ft.CrossAxisAlignment.END)],
            )
            price_card = _action_card(
                ft.Icons.PERCENT, "تعديل نسبة سعر البيع",
                [ft.Row([up_chip, down_chip, price_pct, price_button], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER)],
            )

            sheet.content = ft.Container(
                ft.Column(
                    [
                        ft.Container(width=44, height=5, bgcolor=Colors.BORDER_STRONG, border_radius=10, alignment=ft.alignment.center),
                        ft.Row(
                            [
                                _icon_bubble(ft.Icons.EDIT_NOTE_OUTLINED, color=Colors.PRIMARY, bgcolor=Colors.PRIMARY_BG),
                                ft.Column(
                                    [
                                        ft.Text("تعديل جماعي", size=17, weight=ft.FontWeight.BOLD),
                                        ft.Text("ابحث وحدّد مواد ثم طبّق نقل تصنيف أو تعديل سعر بيع على المحدد", size=11, color=Colors.TEXT_SECONDARY),
                                    ],
                                    spacing=1, expand=True,
                                ),
                                header_close_button(close),
                            ],
                            spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        search_field,
                        ft.Row([counter_badge, ft.Container(expand=True)], vertical_alignment=ft.CrossAxisAlignment.CENTER),
                        ft.Container(edit_grid, expand=True),
                        ft.Divider(height=1, color=Colors.BORDER),
                        move_card,
                        price_card,
                    ],
                    spacing=12, expand=True,
                    horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                ),
                padding=ft.padding.only(left=18, right=18, top=12, bottom=20),
                bgcolor=Colors.WHITE,
                border_radius=ft.border_radius.only(top_left=28, top_right=28),
                shadow=Shadow.LG,
            )
            sheet.content.width = _sheet_w
            page.open(sheet)
            _page(reset=True)

        def open_barcode_assign_sheet(_=None) -> None:
            """Fast barcode assignment table.

            Two columns (name, barcode) with the row number; the barcode cell
            is the only editable one and Enter/Tab move *down inside that
            column* (see DataGrid single_column_edit) so a whole page can be
            filled top-to-bottom without touching the mouse. Rows load 100 at a
            time and more arrive on scroll. Default filter: items with no
            barcode yet.
            """
            PAGE = 100
            state = {"search": "", "only_missing": True, "offset": 0, "done": False,
                     "loading": False, "total": 0, "token": 0}
            sheet, _sheet_w = sheets.new_desktop_sheet(self.page)

            def close(_=None):
                try:
                    assign_grid.detach()
                    grid.attach()
                except Exception:
                    pass
                page.close(sheet)
                # The sheet edits items.barcode directly; refresh the list so the
                # barcode chip (and any later edit) reflects the new value.
                try:
                    refresh()
                except Exception:
                    pass

            def _mode() -> str:
                return "no_barcode" if state["only_missing"] else "all"

            def _numbered(rows: list[dict], start: int) -> list[dict]:
                out = []
                for i, raw in enumerate(rows):
                    row = dict(raw)
                    row["_row_no"] = start + i + 1
                    out.append(row)
                return out

            def _commit(row_index, key, value):
                if key != "barcode":
                    return
                row = assign_grid.row_at(row_index) or {}
                item_id = int(row.get("id") or 0)
                if item_id:
                    # Raises on a duplicate -> the grid restores the cell and
                    # reports via on_edit_error, and the cursor stays put.
                    ctx.items.set_barcode(item_id, str(value or "").strip() or None)

            def _edit_error(message: str) -> None:
                notify(message, kind="error")

            async def _load(reset: bool) -> None:
                if state["loading"] and not reset:
                    return
                state["token"] += 1
                token = state["token"]
                state["loading"] = True
                offset = 0 if reset else state["offset"]
                try:
                    total, rows = await asyncio.gather(
                        ctx.items.aio.count(state["search"], mode=_mode()),
                        ctx.items.aio.list(state["search"], PAGE, offset, mode=_mode()),
                    )
                except Exception as exc:
                    state["loading"] = False
                    notify(str(exc), kind="error")
                    return
                if token != state["token"]:
                    return
                state["total"] = int(total)
                if reset:
                    state["offset"] = 0
                    assign_grid.set_rows(_numbered(rows, 0))
                else:
                    assign_grid.append_rows(_numbered(rows, state["offset"]))
                state["offset"] += len(rows)
                state["done"] = state["offset"] >= state["total"] or len(rows) < PAGE
                state["loading"] = False
                counter.value = f"{state['offset']} من {state['total']}"
                try:
                    counter.update()
                    page.update()
                except Exception:
                    pass
                if reset and rows:
                    assign_grid.start_editing(row=0, key="barcode")

            def _load_more() -> None:
                if state["done"] or state["loading"]:
                    return
                try:
                    page.run_task(_load, False)
                except Exception:
                    pass

            assign_grid = DataGrid(
                columns=[
                    GridColumn("_row_no", "#", width=54, align="center", sortable=False),
                    GridColumn("name", "اسم المادة"),
                    GridColumn("barcode", "الباركود", width=300, editable=True,
                               tooltip="اكتب الباركود ثم Enter/Tab للانتقال للصف التالي"),
                ],
                rows=[],
                page=page,
                on_cell_commit=_commit,
                on_edit_error=_edit_error,
                on_load_more=_load_more,
                single_column_edit=True,
                center_cells=True,
                boxed=True,
                viewport_height=max(320, int((self.page.height or 800) * 0.60)),
                empty_text="لا توجد مواد",
                on_barcode=lambda code: _assign_scan_barcode(code),
                barcode_capture_keys={"barcode"},
            )

            def _assign_scan_barcode(code: str) -> bool:
                """Scanner burst in the assign-barcode sheet: write the code to
                the active row, persist it (set_cell -> on_cell_commit) and move
                to the next row's editor."""
                code = str(code or "").strip()
                if not code:
                    return False
                try:
                    row = int(assign_grid.nav.row)
                except Exception:
                    row = 0
                if not (0 <= row < len(assign_grid.rows)):
                    return False
                assign_grid.set_cell(row, "barcode", code)
                try:
                    assign_grid._advance_vertical(1)
                except Exception:
                    pass
                return True

            search = SelectAllTextField(
                hint_text="ابحث بالاسم أو الباركود...", prefix_icon=ft.Icons.SEARCH, dense=True,
                border_radius=20, content_padding=ft.padding.symmetric(horizontal=14, vertical=8),
                border_color=Colors.BORDER,
            )
            search.on_focus = lambda e: assign_grid.disarm()

            def _on_search(_=None):
                state["search"] = (search.value or "").strip()
                state["done"] = False
                page.run_task(_load, True)

            search.on_change = _on_search

            only_missing = ft.Switch(label="بلا باركود فقط", value=True, active_color=Colors.PRIMARY)

            def _on_filter(_=None):
                state["only_missing"] = bool(only_missing.value)
                state["done"] = False
                page.run_task(_load, True)

            only_missing.on_change = _on_filter
            counter = ft.Text("", size=11, color=Colors.TEXT_SECONDARY)

            sheet.content = ft.Container(
                ft.Column(
                    [
                        ft.Container(width=44, height=5, bgcolor=Colors.BORDER_STRONG, border_radius=10, alignment=ft.alignment.center),
                        ft.Row(
                            [
                                _icon_bubble(ft.Icons.QR_CODE_2, color=Colors.PRIMARY, bgcolor=Colors.PRIMARY_BG),
                                ft.Column(
                                    [
                                        ft.Text("إسناد الباركودات", size=17, weight=ft.FontWeight.BOLD),
                                        ft.Text("أسنِد باركودًا لكل مادة — Enter/Tab ينتقل للصف التالي داخل عمود الباركود", size=11, color=Colors.TEXT_SECONDARY),
                                    ],
                                    spacing=1, expand=True,
                                ),
                                header_close_button(close),
                            ],
                            spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        ft.Row(
                            [ft.Container(search, expand=True), only_missing, counter],
                            spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        ft.Container(assign_grid, expand=True),
                    ],
                    spacing=12, tight=True, expand=True,
                ),
                padding=ft.padding.only(left=18, right=18, top=12, bottom=20),
                bgcolor=Colors.WHITE,
                border_radius=ft.border_radius.only(top_left=28, top_right=28),
                shadow=Shadow.LG,
            )
            sheet.content.width = _sheet_w
            page.open(sheet)
            page.run_task(_load, True)

        def open_opening_stock_sheet(_=None) -> None:
            """«أول المدة»: list zero-stock, never-invoiced items and enter the
            opening quantity + purchase price, then save them all in ONE opening
            invoice (inventory vs capital). Scanner- and keyboard-friendly."""
            PAGE = 100
            state = {"search": "", "offset": 0, "done": False, "loading": False,
                     "total": 0, "token": 0}
            sheet, sheet_w = sheets.new_desktop_sheet(self.page)

            def close(_=None):
                try:
                    os_grid.detach()
                    grid.attach()
                except Exception:
                    pass
                page.close(sheet)

            def _numbered(rows: list[dict], start: int) -> list[dict]:
                out = []
                for i, raw in enumerate(rows):
                    row = dict(raw)
                    row["_row_no"] = start + i + 1
                    row["qty"] = ""
                    row["price"] = raw.get("purchase_price") or 0
                    out.append(row)
                return out

            code_index: dict[int, int] = {}

            def _rebuild_index() -> None:
                code_index.clear()
                for idx, row in enumerate(os_grid.rows):
                    try:
                        code_index[int(row["id"])] = idx
                    except Exception:
                        continue

            async def _load(reset: bool) -> None:
                if state["loading"] and not reset:
                    return
                state["token"] += 1
                token = state["token"]
                state["loading"] = True
                offset = 0 if reset else state["offset"]
                try:
                    total, rows = await asyncio.gather(
                        ctx.items.aio.count_opening_candidates(state["search"]),
                        ctx.items.aio.list_opening_candidates(state["search"], PAGE, offset),
                    )
                except Exception as exc:
                    state["loading"] = False
                    notify(str(exc), kind="error")
                    return
                if token != state["token"]:
                    return
                state["total"] = int(total)
                if reset:
                    state["offset"] = 0
                    os_grid.set_rows(_numbered(rows, 0))
                else:
                    os_grid.append_rows(_numbered(rows, state["offset"]))
                state["offset"] += len(rows)
                state["done"] = state["offset"] >= state["total"] or len(rows) < PAGE
                state["loading"] = False
                _rebuild_index()
                counter.value = f"{state['offset']} من {state['total']}"
                try:
                    counter.update()
                    page.update()
                except Exception:
                    pass
                if reset and rows:
                    os_grid.move_to(0, "qty", edit=True)

            def _load_more() -> None:
                if state["done"] or state["loading"]:
                    return
                try:
                    page.run_task(_load, False)
                except Exception:
                    pass

            def _scan(code: str) -> bool:
                code = str(code or "").strip()
                if not code:
                    return False
                found = ctx.items.find_by_barcode(code)
                if not found:
                    notify("لا توجد مادة بهذا الباركود", kind="error", sound_kind="barcode_error")
                    return True
                idx = code_index.get(int(found["id"]))
                if idx is None:
                    notify("هذه المادة ليست ضمن مواد أول المدة (لها رصيد أو فواتير)", kind="warning")
                    return True
                os_grid.move_to(idx, "qty", edit=True)
                return True

            os_grid = DataGrid(
                columns=[
                    GridColumn("_row_no", "#", width=54, align="center", sortable=False),
                    GridColumn("name", "اسم المادة"),
                    GridColumn("qty", "الكمية", width=120, align="end", kind="number", editable=True),
                    GridColumn("price", "سعر الشراء", width=150, align="end", kind="money", editable=True),
                ],
                rows=[], page=page,
                formatter=lambda col, value, row: (
                    self.money(value) if col.key == "price" and value not in (None, "") else None
                ),
                edit_formatter=lambda col, value, row: _edit_item_cell_text(col, value, row, ctx.settings),
                parser=lambda col, text: _parse_item_cell(col, text, ctx.settings),
                on_load_more=_load_more,
                center_cells=True, boxed=True,
                viewport_height=max(320, int((self.page.height or 800) * 0.60)),
                empty_text="لا توجد مواد بكمية صفر",
                on_barcode=lambda code: _scan(code),
                tab_editable_only=True,
            )

            search = SelectAllTextField(
                hint_text="ابحث بالاسم أو الباركود...", prefix_icon=ft.Icons.SEARCH, dense=True,
                border_radius=20, content_padding=ft.padding.symmetric(horizontal=14, vertical=8),
                border_color=Colors.BORDER,
            )
            search.on_focus = lambda e: os_grid.disarm()

            def _on_search(_=None):
                state["search"] = (search.value or "").strip()
                state["done"] = False
                page.run_task(_load, True)

            search.on_change = _on_search
            counter = ft.Text("", size=11, color=Colors.TEXT_SECONDARY)

            async def _do_save(capital: bool) -> None:
                rows: list[tuple[int, float, float]] = []
                for raw in os_grid.rows:
                    try:
                        qty = float(str(raw.get("qty") or 0).replace(",", ""))
                    except (TypeError, ValueError):
                        qty = 0.0
                    if qty <= 0:
                        continue
                    try:
                        price = float(str(raw.get("price") or 0).replace(",", ""))
                    except (TypeError, ValueError):
                        price = 0.0
                    if price < 0:
                        notify("سعر الشراء غير صحيح", kind="error")
                        return
                    rows.append((int(raw["id"]), qty, price))
                if not rows:
                    notify("أدخل كمية لمادة واحدة على الأقل", kind="warning")
                    return
                save_btn.disabled = True
                try:
                    item_ids: list[int] = []
                    for item_id, qty, price in rows:
                        await ctx.items.aio.set_opening_stock(item_id, qty, price)
                        item_ids.append(item_id)
                    await asyncio.to_thread(
                        ctx.invoices.convert_opening_balances,
                        item_ids=item_ids, reference="أول المدة", capital=capital,
                    )
                except Exception as exc:
                    save_btn.disabled = False
                    notify(str(exc), kind="error")
                    return
                notify("تم إنشاء فاتورة أول المدة", kind="success", sound_kind="save")
                close()
                self.show_center()

            choice_overlay = ft.Container(
                visible=False, expand=True,
                bgcolor=ft.Colors.with_opacity(0.45, ft.Colors.BLACK),
                alignment=ft.alignment.center,
                on_click=lambda _=None: None,
            )

            def _ask_and_save(_=None):
                def _pick(capital: bool) -> None:
                    choice_overlay.visible = False
                    try:
                        choice_overlay.update()
                    except Exception:
                        pass
                    page.run_task(_do_save, capital)

                def _cancel(_e=None) -> None:
                    choice_overlay.visible = False
                    try:
                        choice_overlay.update()
                    except Exception:
                        pass

                choice_overlay.content = ft.Container(
                    ft.Column(
                        [
                            ft.Text("طريقة تسجيل أول المدة", size=16, weight=ft.FontWeight.BOLD),
                            ft.Text(
                                "• رأس المال: مخزون مدين / رأس مال دائن (قيد محاسبي).\n"
                                "• رصيد المخزون: تسوية مخزون فقط بلا قيد محاسبي.",
                                size=12, color=Colors.TEXT_SECONDARY,
                            ),
                            ft.Row(
                                [
                                    ft.TextButton("إلغاء", on_click=_cancel),
                                    ft.TextButton("رصيد المخزون", on_click=lambda _e=None: _pick(False)),
                                    ft.FilledButton("رأس المال", on_click=lambda _e=None: _pick(True)),
                                ],
                                alignment=ft.MainAxisAlignment.CENTER, spacing=10,
                            ),
                        ],
                        spacing=12, tight=True,
                    ),
                    width=460, padding=18, bgcolor=Colors.WHITE,
                    border_radius=Radius.LG, shadow=Shadow.LG,
                )
                choice_overlay.visible = True
                try:
                    choice_overlay.update()
                except Exception:
                    pass

            save_btn = primary_button(
                "حفظ فاتورة أول المدة", icon=ft.Icons.SAVE_OUTLINED,
                on_click=_ask_and_save, width=None, size="md",
            )

            main_col = ft.Column(
                [
                    ft.Container(width=44, height=5, bgcolor=Colors.BORDER_STRONG, border_radius=10, alignment=ft.alignment.center),
                    ft.Row(
                        [
                            _icon_bubble(ft.Icons.INVENTORY_2_OUTLINED, color=Colors.PRIMARY, bgcolor=Colors.PRIMARY_BG),
                            ft.Column(
                                [
                                    ft.Text("أول المدة", size=17, weight=ft.FontWeight.BOLD),
                                    ft.Text(
                                        "أدخل الكمية وسعر الشراء للمواد التي رصيدها صفر — تُحفظ كلها بفاتورة واحدة",
                                        size=11, color=Colors.TEXT_SECONDARY,
                                    ),
                                ],
                                spacing=1, expand=True,
                            ),
                            header_close_button(close),
                        ],
                        spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Row([ft.Container(search, expand=True), counter], spacing=10,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    ft.Container(os_grid, expand=True),
                    ft.Row([ft.Container(expand=True), save_btn], spacing=8),
                ],
                spacing=12, tight=True, expand=True,
            )
            sheet.content = ft.Container(
                ft.Stack([main_col, choice_overlay], expand=True),
                padding=ft.padding.only(left=18, right=18, top=12, bottom=20),
                bgcolor=Colors.WHITE,
                border_radius=ft.border_radius.only(top_left=28, top_right=28),
                shadow=Shadow.LG,
            )
            sheet.content.width = sheet_w
            page.open(sheet)
            page.run_task(_load, True)

        def open_bulk_add_sheet(_=None, *, edit_item: dict | None = None, initial_row: dict | None = None, on_saved=None, embedded: bool = False, on_close=None):
            """Comprehensive multi-item entry: a full table in a wide sheet.

            With ``edit_item`` it opens the same table pre-filled with that
            item's row and saves an update instead of a create — so editing a
            material uses the same modern table surface as adding one.

            Every column is editable per row (name, barcode, category, unit,
            type, prices, quantity) and the grid carries the table toolkit:
            column visibility, density, sorting, multi-select with batch
            duplicate/delete, per-row menu, CSV export and live footer
            totals. The selectors above the grid act as defaults stamped
            onto each new row ("تطبيق على الكل" stamps the whole sheet).
            Saving is one batch; on a partial failure the rows that did save
            are removed from the grid so a retry never re-creates them.
            """
            # Always edit the freshest row: the barcode-assignment sheet (and
            # other surfaces) can update an item after the list row was loaded,
            # so a stale edit_item would hide a newly assigned barcode.
            if edit_item is not None:
                try:
                    fresh = ctx.items.get(int(edit_item["id"]))
                    if fresh is not None:
                        edit_item = fresh
                except Exception:
                    pass
            # Holds the in-sheet overlay used by the composite-recipe editor.
            # The recipe window is rendered INSIDE this sheet (not as a routed
            # dialog/overlay) so it draws above the table and stays interactive
            # while the add-item sheet remains open behind it.
            recipe_overlay_ref: list = []
            # The recipe editor and its material picker are opened repeatedly in
            # one bulk session; cache the inventory list once instead of
            # re-reading all items on every open.
            recipe_items_cache: dict = {"inventory": None, "by_id": None}

            def _recipe_inventory():
                if recipe_items_cache["inventory"] is None:
                    rows = [i for i in ctx.items.list() if i.get("item_type") == "مخزون"]
                    recipe_items_cache["inventory"] = rows
                    recipe_items_cache["by_id"] = {int(i["id"]): i for i in rows}
                return recipe_items_cache["inventory"], recipe_items_cache["by_id"]
            cat_options = [(str(c["id"]), c["name"]) for c in categories]
            sections_for_bulk = ctx.sections.list()
            section_map = {str(s["id"]): s["name"] for s in sections_for_bulk}
            default_unit = ensure_default_unit_id()
            unit_options = [(str(u["id"]), u["name"]) for u in units]
            cat_map = {str(c["id"]): c["name"] for c in categories}
            unit_map = {str(u["id"]): u["name"] for u in units}

            bulk_density_state = {"compact": ctx.settings.get("ui.bulk_add_density", "comfortable") == "compact"}

            type_sel = SearchSelect(
                label="النوع الافتراضي", choices=[("مخزون", "مخزون"), ("خدمة", "خدمة")],
                value="مخزون", allow_clear=False, dropdown=True,
            )
            cat_sel = SearchSelect(label="التصنيف الافتراضي", choices=cat_options, value=None)
            unit_sel = SearchSelect(
                label="الوحدة الافتراضية", choices=unit_options,
                value=default_unit, allow_clear=False,
            )

            bulk_columns = [
                GridColumn("name", "الاسم", editable=True, tooltip="اسم المادة أو الخدمة"),
                GridColumn("barcode", "الباركود", width=150, editable=True, tooltip="الباركود الأساسي (اختياري)"),
                GridColumn("category_id", "التصنيف", width=140, editable=True, kind="picker", tooltip="نقرة على الخلية ثم Enter للاختيار"),
                GridColumn("item_type", "النوع", width=100, align="center", editable=True, kind="picker", tooltip="مخزون يُتابع بالمخزون، وخدمة لا"),
                GridColumn("is_composite", "تجميعية", width=90, align="center", editable=True, kind="picker", tooltip="مادة تُصنع من مواد أولية — اختر «نعم» لتحديد الوصفة"),
                GridColumn("has_extra_units", "وحدات إضافية", width=120, align="center", editable=True, kind="picker", tooltip="وحدات بيع/شراء إضافية بمعامل وسعر بيع/شراء وباركود لكل وحدة"),
                GridColumn("section_id", "القسم", width=110, editable=True, kind="picker", tooltip="محطة الطباعة (مطبخ/بار/...) — اختياري"),
                GridColumn("base_unit_id", "الوحدة", width=110, editable=True, kind="picker", tooltip="الوحدة الأساسية للبيع والشراء"),
                GridColumn("quantity", "الكمية", width=90, align="end", kind="number", editable=True, tooltip="الكمية الافتتاحية (للمخزون فقط)"),
                GridColumn("purchase_price", "سعر الشراء", width=120, align="end", kind="money", editable=True),
                GridColumn("selling_price", "سعر البيع", width=120, align="end", kind="money", editable=True),
                GridColumn("_status", "الحالة", width=110, align="center", sortable=False, tooltip="جاهز للحفظ / ناقص الاسم"),
            ]
            # Hide the quantity column by default (first run only). Once the
            # user toggles columns the stored preference wins, so it never
            # keeps forcing itself hidden.
            try:
                if ctx.settings.get("ui.bulk_add_hidden_columns", None) is None:
                    ctx.settings.set("ui.bulk_add_hidden_columns", "quantity")
            except Exception:
                pass
            bulk_visibility = ColumnVisibility(
                columns=bulk_columns,
                settings=ctx.settings,
                preference_key="ui.bulk_add_hidden_columns",
                on_change=lambda: (
                    bulk_grid.set_hidden_keys(bulk_visibility.hidden_keys),
                    page.update(),
                ),
            )
            bulk_columns_button = bulk_visibility.button()

            def bulk_formatter(col: GridColumn, value, row: dict):
                if col.key == "category_id":
                    return cat_map.get(str(value)) if value else "بلا تصنيف"
                if col.key == "base_unit_id":
                    return unit_map.get(str(value)) if value else None
                if col.key == "alternate_unit_id":
                    return unit_map.get(str(value)) if value else None
                if col.key == "section_id":
                    return section_map.get(str(value)) if value else "بلا قسم"
                if col.key == "item_type":
                    return value or "مخزون"
                if col.key == "is_composite":
                    try:
                        active = bool(int(value or 0))
                    except (TypeError, ValueError):
                        active = False
                    if not active:
                        return "لا"
                    count = len(row.get("components") or [])
                    return f"نعم ({count})" if count else "نعم — بلا وصفة"
                if col.key == "has_extra_units":
                    units = row.get("extra_units") or []
                    if not units:
                        return "لا"
                    return f"نعم ({len(units)})"
                if col.key == "_status":
                    if str(row.get("name") or "").strip():
                        return ("جاهز", Colors.SUCCESS_DARK, Colors.SUCCESS_BG)
                    return ("ناقص الاسم", Colors.TEXT_FAINT, Colors.BACKGROUND_ALT)
                if col.kind == "money":
                    return money(value) if value else ""
                return None

            def bulk_row_bg(row: dict) -> str | None:
                """Flag rows whose barcode duplicates another row's in the draft."""
                code = str(row.get("barcode") or "").strip()
                if not code:
                    return None
                copies = sum(1 for other in bulk_grid.rows if str(other.get("barcode") or "").strip() == code)
                return Colors.DANGER_BG if copies > 1 else None

            bulk_bar = ft.Container(
                visible=False,
                padding=ft.padding.symmetric(horizontal=10, vertical=6),
                border_radius=Radius.SM,
                bgcolor=Colors.PRIMARY_BG,
            )

            def on_bulk_cell_commit(index: int, key: str, value) -> None:
                # Marking a row as composite opens the recipe editor right away
                # so the user is never left with a composite that has no
                # materials (which the save step would reject).
                try:
                    became_composite = key == "is_composite" and bool(int(value or 0))
                except (TypeError, ValueError):
                    became_composite = False
                # Same idea for extra units: picking «نعم» opens the unit editor.
                try:
                    wants_extra_units = key == "has_extra_units" and bool(int(value or 0))
                except (TypeError, ValueError):
                    wants_extra_units = False
                if became_composite:
                    _open_recipe_dialog(index)
                elif wants_extra_units:
                    _open_extra_units_window(index)
                # A barcode entered/scanned on the last row appends a fresh row
                # and moves into it, so consecutive scans keep flowing without
                # a manual «سطر جديد» (the keystroke itself is typed normally).
                if key == "barcode" and str(value or "").strip():
                    try:
                        if int(index) >= len(bulk_grid.rows) - 1:
                            bulk_grid.add_row(row_defaults())
                            bulk_grid.move_to(len(bulk_grid.rows) - 1, "barcode")
                    except Exception:
                        pass
                refresh_bulk_footer()

            # The sheet pins its header and action footer; the grid takes
            # whatever height is left, so the table and its totals row stay
            # put while the rows scroll in their own viewport.
            bulk_grid = DataGrid(
                columns=bulk_columns, rows=[], page=page,
                row_height=36 if bulk_density_state["compact"] else 48,
                center_cells=True,
                hidden_keys=bulk_visibility.hidden_keys,
                formatter=bulk_formatter,
                edit_formatter=lambda col, value, row: _edit_item_cell_text(col, value, row, ctx.settings),
                parser=lambda col, text: _parse_item_cell(col, text, ctx.settings),
                row_bg=bulk_row_bg,
                on_cell_commit=on_bulk_cell_commit,
                picker_options=lambda col, _row: bulk_choices(col.key),
                on_picker_free=lambda index, query: _bulk_picker_free(index, query),
                on_barcode=lambda code: _bulk_scan_barcode(code),
                barcode_capture_keys={"barcode"},
                on_sort=lambda key, direction: apply_bulk_sort(key, direction),
                on_row_menu=(None if edit_item is not None else (lambda row: bulk_row_menu(row))),
                selectable=(edit_item is None),
                on_selection_change=(None if edit_item is not None else (lambda rows: render_bulk_selection(rows))),
                empty_text="اضغط «سطر جديد» لبدء الإدخال",
            )

            def bulk_stats() -> dict:
                return items_presenter.bulk_stats(bulk_grid.rows)

            def refresh_bulk_footer() -> None:
                """Live summary: rows ready to save plus quantity/value totals."""
                stats = bulk_stats()
                if not bulk_grid.rows:
                    bulk_grid.set_footer(None)
                    return
                bulk_grid.set_footer({
                    "name": f"{stats['ready']} جاهز من {stats['total']} صف",
                    "quantity": qty_fmt(stats["qty"]) if stats["qty"] else "",
                    "purchase_price": self.private_money(stats["buy"]) if stats["buy"] else "",
                    "selling_price": money(stats["sell"]) if stats["sell"] else "",
                })

            def default_id(selector) -> int | None:
                try:
                    return int(selector.value) if selector.value else None
                except (TypeError, ValueError):
                    return None

            def row_defaults() -> dict:
                return {
                    "item_type": type_sel.value or "مخزون",
                    "category_id": default_id(cat_sel) or "",
                    "base_unit_id": default_id(unit_sel) or "",
                    "is_composite": 0,
                    "has_extra_units": 0,
                    "extra_units": [],
                    "components": [],
                    "section_id": "",
                    "alternate_unit_id": "",
                    "alternate_conversion_factor": 1.0,
                    "alternate_purchase_price": "",
                    "alternate_selling_price": "",
                    "alternate_barcode": "",
                }

            def add_blank(_=None) -> None:
                bulk_grid.add_row(row_defaults())
                refresh_bulk_footer()

            def _bulk_scan_barcode(code: str) -> bool:
                """Hardware-scanner burst: write the full barcode into the
                active row and advance to the next row (adding one if needed),
                so consecutive scans fill rows without entering edit mode."""
                code = str(code or "").strip()
                if not code:
                    return False
                if not bulk_grid.rows:
                    bulk_grid.add_row(row_defaults())
                try:
                    row = int(bulk_grid.nav.row)
                except Exception:
                    row = 0
                row = max(0, min(row, len(bulk_grid.rows) - 1))
                bulk_grid.set_cell(row, "barcode", code)
                nxt = row + 1
                if nxt >= len(bulk_grid.rows):
                    bulk_grid.add_row(row_defaults())
                bulk_grid.move_to(nxt, "barcode")
                refresh_bulk_footer()
                return True

            def duplicate_rows(rows: list[dict]) -> None:
                for row in rows:
                    data = {k: v for k, v in row.items() if k != "_status"}
                    bulk_grid.add_row(data)
                if rows:
                    refresh_bulk_footer()

            def delete_row(target: dict) -> None:
                for index, row in enumerate(bulk_grid.rows):
                    if row == target:
                        bulk_grid.remove_row(index)
                        break
                refresh_bulk_footer()

            def bulk_row_menu(row: dict) -> list:
                return [
                    ("تكرار الصف", ft.Icons.CONTENT_COPY_OUTLINED, lambda r=row: duplicate_rows([dict(r)])),
                    ("حذف الصف", ft.Icons.DELETE_OUTLINE, lambda r=row: delete_row(r)),
                ]

            def remove_selected_rows() -> None:
                selected = bulk_grid.selected_rows()
                if not selected:
                    return
                rows_now = bulk_grid.rows
                doomed: list[int] = []
                for wanted in selected:
                    for index, row in enumerate(rows_now):
                        if index not in doomed and row == wanted:
                            doomed.append(index)
                            break
                for index in sorted(doomed, reverse=True):
                    bulk_grid.remove_row(index)
                refresh_bulk_footer()

            def render_bulk_selection(rows: list[dict]) -> None:
                if not rows:
                    bulk_bar.visible = False
                    bulk_bar.content = None
                else:
                    bulk_bar.content = ft.Row(
                        [
                            ft.Icon(ft.Icons.CHECK_BOX, size=16, color=Colors.PRIMARY),
                            ft.Text(f"تم تحديد {len(rows)} صف", size=12, weight=ft.FontWeight.W_600, color=Colors.PRIMARY_DARK),
                            secondary_button("تكرار المحدد", icon=ft.Icons.CONTENT_COPY_OUTLINED, on_click=lambda _=None: duplicate_rows(list(rows)), width=None, size="md"),
                            danger_outline_button("حذف المحدد", icon=ft.Icons.DELETE_OUTLINE, on_click=lambda _=None: remove_selected_rows(), width=None, size="md"),
                            ft.TextButton("إلغاء التحديد", on_click=lambda _=None: bulk_grid.clear_selection()),
                        ],
                        spacing=8, wrap=True, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    )
                    bulk_bar.visible = True
                try:
                    bulk_bar.update()
                except Exception:
                    pass

            def apply_bulk_sort(key, direction) -> None:
                if key:
                    def sort_value(row: dict):
                        value = row.get(key)
                        if key in (
                            "quantity", "purchase_price", "selling_price",
                            "alternate_conversion_factor", "alternate_purchase_price",
                            "alternate_selling_price",
                        ):
                            try:
                                return float(value or 0)
                            except (TypeError, ValueError):
                                return 0.0
                        return str(value or "")

                    bulk_grid.set_rows(sorted(bulk_grid.rows, key=sort_value, reverse=direction == "desc"))
                refresh_bulk_footer()

            def bulk_toggle_density(_=None) -> None:
                compact = not bulk_density_state["compact"]
                bulk_density_state["compact"] = compact
                bulk_grid.set_row_height(36 if compact else 48)
                bulk_density_button.icon = ft.Icons.DENSITY_SMALL if compact else ft.Icons.DENSITY_MEDIUM
                bulk_density_button.tooltip = "عرض مريح" if compact else "عرض مضغوط"
                ctx.settings.set("ui.bulk_add_density", "compact" if compact else "comfortable")
                page.update()

            async def bulk_export_csv(_=None) -> None:
                rows = [row for row in bulk_grid.rows if str(row.get("name") or "").strip()]
                if not rows:
                    notify("لا توجد صفوف جاهزة للتصدير", kind="warning")
                    return
                if self.native_files is None:
                    notify("تصدير الملفات غير مهيأ في هذا البناء", kind="error")
                    return
                try:
                    path = Path(tempfile.gettempdir()) / f"nano_bulk_items_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
                    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                        writer = _csv.writer(fh)
                        writer.writerow([
                            "الاسم", "الباركود", "التصنيف", "النوع", "الوحدة", "الكمية",
                            "سعر الشراء", "سعر البيع", "الوحدة الفرعية", "معامل التحويل",
                            "شراء الوحدة الفرعية", "بيع الوحدة الفرعية", "باركود فرعي",
                        ])
                        for row in rows:
                            writer.writerow([
                                row.get("name") or "",
                                row.get("barcode") or "",
                                cat_map.get(str(row.get("category_id") or "")) or "",
                                row.get("item_type") or "مخزون",
                                unit_map.get(str(row.get("base_unit_id") or "")) or "",
                                row.get("quantity") or 0,
                                row.get("purchase_price") or 0,
                                row.get("selling_price") or 0,
                                unit_map.get(str(row.get("alternate_unit_id") or "")) or "",
                                row.get("alternate_conversion_factor") or 1,
                                row.get("alternate_purchase_price") or "",
                                row.get("alternate_selling_price") or "",
                                row.get("alternate_barcode") or "",
                            ])
                    await self.native_files.share_file(str(path), mime_type="text/csv", subject="تصدير مسودة الإدخال")
                    notify("تم تجهيز ملف CSV للصفوف الجاهزة")
                except Exception as exc:
                    notify(str(exc), kind="error")

            def _open_recipe_dialog(index: int) -> None:
                """Define/replace the recipe (materials) of one bulk row.

                Rendered as an in-page overlay (a centred window over a dimmed
                backdrop) rather than a routed dialog/bottom-sheet: the add-item
                sheet therefore stays open behind it, the keyboard/picker keep
                working exactly like the other editable tables, and no route
                push can dismiss the sheet.
                """
                row = bulk_grid.row_at(index) or bulk_grid.rows[index]
                saved = {"done": False}
                inventory, by_id = _recipe_inventory()

                def _material_name(value) -> str:
                    if value in (None, ""):
                        return ""
                    item = by_id.get(int(value))
                    return str(item.get("name")) if item else ""

                def _material_default_unit(value):
                    if value in (None, ""):
                        return None
                    item = by_id.get(int(value))
                    if not item:
                        return None
                    base_unit_id = item.get("base_unit_id")
                    return str(base_unit_id) if base_unit_id not in (None, "") else None

                def _recipe_formatter(col, value, row_values):
                    if col.key == "component":
                        return _material_name(value)
                    if col.key == "unit_id":
                        return unit_map.get(str(value)) if value not in (None, "") else ""
                    if col.key == "quantity":
                        try:
                            return f"{float(value):g}" if value not in (None, "") else ""
                        except (TypeError, ValueError):
                            return ""
                    return None

                def _recipe_edit_formatter(col, value, row_values):
                    if col.key == "component":
                        return _material_name(value)
                    return None

                def _component_units(component_id) -> list[tuple[str, str]]:
                    """The units the chosen material can be consumed in (its own
                    base + alternate units), else every defined unit."""
                    if component_id in (None, ""):
                        return list(unit_options)
                    try:
                        rows = ctx.items.units(int(component_id))
                    except Exception:
                        return list(unit_options)
                    if not rows:
                        return list(unit_options)
                    return items_presenter.component_unit_options(rows, unit_map)

                def _component_factor(component_id, unit_id) -> float:
                    """Conversion factor of ``unit_id`` for the material (1 for its
                    base unit or when unknown)."""
                    if unit_id in (None, "") or component_id in (None, ""):
                        return 1.0
                    try:
                        return items_presenter.component_unit_factor(
                            ctx.items.units(int(component_id)), unit_id
                        )
                    except Exception:
                        return 1.0

                recipe_picker_options_cache: dict = {"options": None}

                def recipe_picker_options(col, row_values):
                    if col.key == "component":
                        # Build the id/name option list once per bulk session
                        # instead of re-mapping every inventory row on each
                        # picker open (thousands of items in a big database).
                        if recipe_picker_options_cache["options"] is None:
                            recipe_picker_options_cache["options"] = [
                                (int(i["id"]), str(i["name"])) for i in inventory
                            ]
                        return recipe_picker_options_cache["options"]
                    if col.key == "unit_id":
                        return _component_units(row_values.get("component"))
                    return []

                status = ft.Text("", size=11, color=Colors.DANGER)

                def on_recipe_commit(r_index: int, key: str, value) -> None:
                    # Choosing a material defaults its row's unit to that
                    # material's base unit; the user can still change it after.
                    if key == "component":
                        recipe_grid.set_cell(r_index, "unit_id", _material_default_unit(value), notify=False)

                recipe_grid = DataGrid(
                    columns=[
                        GridColumn("component", "المادة الأولية", editable=True, kind="picker"),
                        GridColumn("quantity", "الكمية لكل وحدة", editable=True, kind="number", width=140, align="end"),
                        GridColumn("unit_id", "الوحدة", editable=True, kind="picker", width=120, align="center"),
                    ],
                    rows=[], page=page, row_height=42, center_cells=True,
                    formatter=_recipe_formatter,
                    edit_formatter=_recipe_edit_formatter,
                    on_cell_commit=on_recipe_commit,
                    picker_options=recipe_picker_options,
                    on_picker_free=lambda r_index, query: _recipe_picker_free(r_index, query),
                    parser=lambda col, text: (
                        float((text or "0").replace(",", ".")) if col.key == "quantity" else text
                    ),
                    empty_text="اضغط «إضافة مادة» أو سطر جديد",
                )

                def _recipe_picker_free(r_index: int, query: str) -> bool:
                    # A scanned/typed barcode in the component picker: resolve it
                    # to the material and select it (with its base unit).
                    if recipe_grid.nav.key != "component":
                        return False
                    found = self.ctx.items.find_by_barcode(query)
                    if found is None:
                        self.notify("لا توجد مادة بهذا الباركود", kind="error", sound_kind="barcode_error")
                        return True
                    item_id = int(found["id"])
                    recipe_grid.set_cell(r_index, "component", item_id)
                    recipe_grid.set_cell(r_index, "unit_id", _material_default_unit(item_id), notify=False)
                    return True

                for comp in row.get("components") or []:
                    recipe_grid.add_row({
                        "component": int(comp["component_item_id"]) if comp.get("component_item_id") else None,
                        "quantity": float(comp.get("quantity") or 1),
                        "unit_id": (
                            str(comp.get("unit_id")) if comp.get("unit_id") not in (None, "")
                            else _material_default_unit(comp.get("component_item_id"))
                        ),
                    })
                if not recipe_grid.rows:
                    recipe_grid.add_row({"component": None, "quantity": 1, "unit_id": None})

                def add_recipe_row(_=None) -> None:
                    recipe_grid.add_row({"component": None, "quantity": 1, "unit_id": None})

                def close(_=None) -> None:
                    # Leaving a composite row with an empty recipe would make the
                    # bulk save reject it; drop the flag instead so the user can
                    # just retry by picking «نعم».
                    try:
                        live = bulk_grid.row_at(index) or row
                        if not saved["done"] and int(live.get("is_composite") or 0) and not (live.get("components") or []):
                            bulk_grid.set_cell(index, "is_composite", 0, notify=False)
                            refresh_bulk_footer()
                    except Exception:
                        pass
                    try:
                        if recipe_overlay_ref:
                            recipe_overlay_ref[0].visible = False
                            recipe_overlay_ref[0].update()
                    except Exception:
                        pass
                    # The recipe grid took over the page keyboard handler; hand
                    # it back to the bulk grid on the way out.
                    try:
                        bulk_grid.attach()
                    except Exception:
                        pass

                def save_recipe(_=None) -> None:
                    components: list[dict] = []
                    seen: set[int] = set()
                    for r in recipe_grid.rows:
                        cid = r.get("component")
                        if not cid:
                            continue
                        cid_int = int(cid)
                        if cid_int in seen:
                            status.value = "لا يمكن تكرار المادة نفسها في الوصفة"
                            status.update()
                            return
                        try:
                            qty = float(r.get("quantity") or 0)
                        except (TypeError, ValueError):
                            qty = 0
                        if qty <= 0:
                            status.value = "الكمية يجب أن تكون أكبر من صفر"
                            status.update()
                            return
                        seen.add(cid_int)
                        unit_id = r.get("unit_id")
                        components.append(
                            {
                                "component_item_id": cid_int,
                                "quantity": qty,
                                "unit_id": int(unit_id) if unit_id not in (None, "") else None,
                                "conversion_factor": _component_factor(cid_int, unit_id),
                            }
                        )
                    if not components:
                        status.value = "أضف مادة أولية واحدة على الأقل"
                        status.update()
                        return
                    bulk_grid.set_cell(index, "components", components, notify=False)
                    bulk_grid.set_cell(index, "is_composite", 1, notify=False)
                    saved["done"] = True
                    refresh_bulk_footer()
                    close()

                panel = ft.Container(
                    ft.Column(
                        [
                            ft.Row(
                                [
                                    ft.Text("مواد الوصفة (مادة تجميعية)", size=16, weight=ft.FontWeight.BOLD, expand=True),
                                    inline_icon_button(ft.Icons.CLOSE, lambda _=None: close()),
                                ],
                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                            ft.Text(
                                "حدّد المواد الأولية الداخلة في وحدة واحدة. عند بيع هذه المادة "
                                "تُستهلك هذه المواد تلقائيًا من المخزون.",
                                size=11, color=Colors.TEXT_SECONDARY,
                            ),
                            ft.Container(recipe_grid, expand=True),
                            ft.Row(
                                [ft.OutlinedButton("إضافة مادة", icon=ft.Icons.ADD_CIRCLE_OUTLINE, on_click=add_recipe_row)],
                                alignment=ft.MainAxisAlignment.START,
                            ),
                            status,
                            ft.Row(
                                [
                                    ft.TextButton("إلغاء", on_click=close),
                                    ft.FilledButton("حفظ الوصفة", icon=ft.Icons.SAVE_OUTLINED, on_click=save_recipe),
                                ],
                                alignment=ft.MainAxisAlignment.CENTER,
                                spacing=10,
                            ),
                        ],
                        spacing=10, tight=True, expand=True,
                    ),
                    width=min(580, sheet_w - 32), height=min(470, sheet_h - 32),
                    padding=16,
                    bgcolor=Colors.WHITE,
                    border_radius=Radius.LG,
                    shadow=Shadow.LG,
                    rtl=True,
                )
                if not recipe_overlay_ref:
                    return
                overlay = recipe_overlay_ref[0]
                overlay.content = panel
                overlay.visible = True
                overlay.update()
                # Make the recipe table the active grid for soft-keyboard
                # navigation while it is open.
                try:
                    recipe_grid.attach()
                except Exception:
                    pass

            def _open_extra_units_window(index: int) -> None:
                """Editor for a row's additional (alternate) units.

                Same in-sheet overlay window as the recipe editor: a table where
                each row is one alternate unit with its conversion factor,
                selling/purchase price and barcode.
                """
                row = bulk_grid.row_at(index) or bulk_grid.rows[index]
                saved = {"done": False}
                status = ft.Text("", size=11, color=Colors.DANGER)

                def _extra_formatter(col, value, row_values):
                    if col.key == "unit_id":
                        return unit_map.get(str(value)) if value not in (None, "") else ""
                    if col.key in ("purchase_price", "selling_price"):
                        return money(value, field="price") if value not in (None, "") else ""
                    if col.key == "conversion_factor":
                        try:
                            return f"{float(value):g}" if value not in (None, "") else ""
                        except (TypeError, ValueError):
                            return ""
                    return None

                def _extra_edit_formatter(col, value, row_values):
                    if col.key in ("purchase_price", "selling_price"):
                        return _edit_item_cell_text(col, value, row_values, ctx.settings)
                    return None

                def _extra_parser(col, text):
                    if col.key == "conversion_factor":
                        cleaned = (text or "").replace(",", "")
                        return float(cleaned) if cleaned else 0.0
                    return _parse_item_cell(col, text, ctx.settings)

                units_grid = DataGrid(
                    columns=[
                        GridColumn("unit_id", "الوحدة", editable=True, kind="picker", width=130),
                        GridColumn("conversion_factor", "معامل التحويل", editable=True, kind="number", width=120, align="end"),
                        GridColumn("purchase_price", "سعر الشراء", editable=True, kind="money", width=130, align="end"),
                        GridColumn("selling_price", "سعر البيع", editable=True, kind="money", width=130, align="end"),
                        GridColumn("barcode", "الباركود", editable=True, width=170),
                    ],
                    rows=[], page=page, row_height=42, center_cells=True,
                    formatter=_extra_formatter,
                    edit_formatter=_extra_edit_formatter,
                    parser=_extra_parser,
                    picker_options=lambda col, _row: (
                        [(int(u["id"]), u["name"]) for u in units] if col.key == "unit_id" else []
                    ),
                    empty_text="اضغط «إضافة وحدة» أو سطر جديد",
                )
                for u in row.get("extra_units") or []:
                    units_grid.add_row({
                        "unit_id": int(u["unit_id"]) if u.get("unit_id") not in (None, "") else None,
                        "conversion_factor": float(u.get("conversion_factor") or 1),
                        "purchase_price": u.get("purchase_price") if u.get("purchase_price") is not None else "",
                        "selling_price": u.get("selling_price") if u.get("selling_price") is not None else "",
                        "barcode": u.get("barcode") or "",
                    })
                if not units_grid.rows:
                    units_grid.add_row({"unit_id": None, "conversion_factor": 1, "purchase_price": "", "selling_price": "", "barcode": ""})

                def add_unit_row(_=None) -> None:
                    units_grid.add_row({"unit_id": None, "conversion_factor": 1, "purchase_price": "", "selling_price": "", "barcode": ""})

                def close(_=None) -> None:
                    try:
                        live = bulk_grid.row_at(index) or row
                        if not saved["done"] and not (live.get("extra_units") or []):
                            bulk_grid.set_cell(index, "has_extra_units", 0, notify=False)
                            refresh_bulk_footer()
                    except Exception:
                        pass
                    try:
                        if recipe_overlay_ref:
                            recipe_overlay_ref[0].visible = False
                            recipe_overlay_ref[0].update()
                    except Exception:
                        pass
                    try:
                        bulk_grid.attach()
                    except Exception:
                        pass

                def save_units(_=None) -> None:
                    extra: list[dict] = []
                    seen: set[int] = set()
                    for r in units_grid.rows:
                        uid = r.get("unit_id")
                        if uid in (None, ""):
                            continue
                        uid_int = int(uid)
                        if uid_int in seen:
                            status.value = "لا يمكن تكرار الوحدة نفسها"
                            status.update()
                            return
                        try:
                            factor = float(r.get("conversion_factor") or 0)
                        except (TypeError, ValueError):
                            factor = 0
                        if factor <= 0:
                            status.value = "معامل تحويل الوحدة يجب أن يكون أكبر من صفر"
                            status.update()
                            return
                        seen.add(uid_int)
                        extra.append({
                            "unit_id": uid_int,
                            "conversion_factor": factor,
                            "purchase_price": r.get("purchase_price") if r.get("purchase_price") not in (None, "") else None,
                            "selling_price": r.get("selling_price") if r.get("selling_price") not in (None, "") else None,
                            "barcode": str(r.get("barcode") or "").strip(),
                        })
                    bulk_grid.set_cell(index, "extra_units", extra, notify=False)
                    bulk_grid.set_cell(index, "has_extra_units", 1 if extra else 0, notify=False)
                    saved["done"] = True
                    refresh_bulk_footer()
                    close()

                panel = ft.Container(
                    ft.Column(
                        [
                            ft.Row(
                                [
                                    ft.Text("وحدات إضافية", size=16, weight=ft.FontWeight.BOLD, expand=True),
                                    inline_icon_button(ft.Icons.CLOSE, lambda _=None: close()),
                                ],
                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                            ft.Text(
                                "أضف وحدات بيع/شراء إضافية (مثل كرتون أو علبة) لكل وحدة معامل تحويل "
                                "وسعر بيع/شراء وباركود اختياري.",
                                size=11, color=Colors.TEXT_SECONDARY,
                            ),
                            ft.Container(units_grid, expand=True),
                            ft.Row(
                                [ft.OutlinedButton("إضافة وحدة", icon=ft.Icons.ADD_CIRCLE_OUTLINE, on_click=add_unit_row)],
                                alignment=ft.MainAxisAlignment.START,
                            ),
                            status,
                            ft.Row(
                                [
                                    ft.TextButton("إلغاء", on_click=close),
                                    ft.FilledButton("حفظ الوحدات", icon=ft.Icons.SAVE_OUTLINED, on_click=save_units),
                                ],
                                alignment=ft.MainAxisAlignment.CENTER,
                                spacing=10,
                            ),
                        ],
                        spacing=10, tight=True, expand=True,
                    ),
                    width=min(660, sheet_w - 32), height=min(470, sheet_h - 32),
                    padding=16,
                    bgcolor=Colors.WHITE,
                    border_radius=Radius.LG,
                    shadow=Shadow.LG,
                    rtl=True,
                )
                if not recipe_overlay_ref:
                    return
                overlay = recipe_overlay_ref[0]
                overlay.content = panel
                overlay.visible = True
                overlay.update()
                try:
                    units_grid.attach()
                except Exception:
                    pass

            def _category_picker_free(index: int, query: str) -> bool:
                # Typing a category that doesn't exist yet in the picker opens
                # the in-sheet categories window (same surface as «وحدات إضافية»)
                # so the category can be created without leaving the sheet.
                if bulk_grid.nav.key != "category_id":
                    return False
                typed = str(query or "").strip()
                if not typed:
                    return False
                norm = typed.casefold()
                for c in categories:
                    if str(c.get("name") or "").strip().casefold() == norm:
                        bulk_grid.set_cell(index, "category_id", int(c["id"]))
                        return True
                _open_category_window(index, typed)
                return True

            def _open_category_window(index: int, typed_name: str) -> None:
                status = ft.Text("", size=11, color=Colors.DANGER)

                cat_grid = DataGrid(
                    columns=[GridColumn("name", "اسم التصنيف", editable=True, width=260)],
                    rows=[{"name": typed_name}], page=page, row_height=40, center_cells=True,
                    empty_text="اضغط «إضافة تصنيف» لسطر جديد",
                )

                def add_cat_row(_=None) -> None:
                    cat_grid.add_row({"name": ""})

                def close(_=None) -> None:
                    try:
                        if recipe_overlay_ref:
                            recipe_overlay_ref[0].visible = False
                            recipe_overlay_ref[0].update()
                    except Exception:
                        pass
                    try:
                        bulk_grid.attach()
                    except Exception:
                        pass

                def save_cats(_=None) -> None:
                    existing = {
                        str(c.get("name") or "").strip().casefold(): int(c["id"]) for c in categories
                    }
                    picked: int | None = None
                    created: list[tuple[int, str]] = []
                    for r in cat_grid.rows:
                        nm = str(r.get("name") or "").strip()
                        if not nm:
                            continue
                        key = nm.casefold()
                        cid = existing.get(key)
                        if cid is None:
                            try:
                                cid = int(ctx.definitions.create_category(nm))
                            except Exception as exc:
                                status.value = str(exc)
                                status.update()
                                return
                            existing[key] = cid
                            created.append((cid, nm))
                        if nm.casefold() == typed_name.casefold() and picked is None:
                            picked = cid
                    for cid, nm in created:
                        cat_map[str(cid)] = nm
                        if (str(cid), nm) not in cat_options:
                            cat_options.append((str(cid), nm))
                    if picked is None and created:
                        picked = created[0][0]
                    if created:
                        try:
                            sync_definitions_lists()
                        except Exception:
                            pass
                    if picked is not None:
                        bulk_grid.set_cell(index, "category_id", int(picked))
                    close()

                panel = ft.Container(
                    ft.Column(
                        [
                            ft.Row(
                                [
                                    ft.Text("التصنيفات", size=16, weight=ft.FontWeight.BOLD, expand=True),
                                    inline_icon_button(ft.Icons.CLOSE, lambda _=None: close()),
                                ],
                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                            ft.Text(
                                "اكتب تصنيفات جديدة أو عدّل الموجودة. التصنيف غير الموجود سيُضاف تلقائيًا "
                                "ويُسند إلى الصف.",
                                size=11, color=Colors.TEXT_SECONDARY,
                            ),
                            ft.Container(cat_grid, expand=True),
                            ft.Row(
                                [ft.OutlinedButton("إضافة تصنيف", icon=ft.Icons.ADD_CIRCLE_OUTLINE, on_click=add_cat_row)],
                                alignment=ft.MainAxisAlignment.START,
                            ),
                            status,
                            ft.Row(
                                [
                                    ft.TextButton("إلغاء", on_click=close),
                                    ft.FilledButton("حفظ التصنيفات", icon=ft.Icons.SAVE_OUTLINED, on_click=save_cats),
                                ],
                                alignment=ft.MainAxisAlignment.CENTER,
                                spacing=10,
                            ),
                        ],
                        spacing=10, tight=True, expand=True,
                    ),
                    width=min(520, sheet_w - 32), height=min(430, sheet_h - 32),
                    padding=16,
                    bgcolor=Colors.WHITE,
                    border_radius=Radius.LG,
                    shadow=Shadow.LG,
                    rtl=True,
                )
                if not recipe_overlay_ref:
                    return
                overlay = recipe_overlay_ref[0]
                overlay.content = panel
                overlay.visible = True
                overlay.update()
                try:
                    cat_grid.attach()
                except Exception:
                    pass

            def _bulk_picker_free(index: int, query: str) -> bool:
                key = bulk_grid.nav.key
                if key == "category_id":
                    return _category_picker_free(index, query)
                if key in ("base_unit_id", "alternate_unit_id"):
                    return _unit_picker_free(index, query, key)
                return False

            def _unit_picker_free(index: int, query: str, column_key: str = "base_unit_id") -> bool:
                # Typing a unit that doesn't exist opens the in-sheet units
                # window (same pattern as the category picker).
                typed = str(query or "").strip()
                if not typed:
                    return False
                norm = typed.casefold()
                for u in units:
                    if str(u.get("name") or "").strip().casefold() == norm:
                        bulk_grid.set_cell(index, column_key, int(u["id"]))
                        return True
                _open_unit_window(index, typed, column_key)
                return True

            def _open_unit_window(index: int, typed_name: str, column_key: str) -> None:
                status = ft.Text("", size=11, color=Colors.DANGER)
                unit_grid = DataGrid(
                    columns=[
                        GridColumn("name", "اسم الوحدة", editable=True, width=200),
                        GridColumn("abbr", "الاختصار", editable=True, width=110),
                    ],
                    rows=[{"name": typed_name, "abbr": ""}], page=page, row_height=38, center_cells=True,
                    empty_text="اضغط «إضافة وحدة» لسطر جديد",
                )

                def add_unit_row(_=None) -> None:
                    unit_grid.add_row({"name": "", "abbr": ""})

                def close(_=None) -> None:
                    try:
                        if recipe_overlay_ref:
                            recipe_overlay_ref[0].visible = False
                            recipe_overlay_ref[0].update()
                    except Exception:
                        pass
                    try:
                        bulk_grid.attach()
                    except Exception:
                        pass

                def save_units(_=None) -> None:
                    existing = {str(u.get("name") or "").strip().casefold(): int(u["id"]) for u in units}
                    picked: int | None = None
                    created: list[tuple[int, str]] = []
                    for r in unit_grid.rows:
                        nm = str(r.get("name") or "").strip()
                        if not nm:
                            continue
                        key = nm.casefold()
                        uid = existing.get(key)
                        if uid is None:
                            try:
                                uid = int(ctx.definitions.create_unit(nm, str(r.get("abbr") or "").strip() or None))
                            except Exception as exc:
                                status.value = str(exc)
                                status.update()
                                return
                            existing[key] = uid
                            created.append((uid, nm))
                        if nm.casefold() == typed_name.casefold() and picked is None:
                            picked = uid
                    for uid, nm in created:
                        unit_map[str(uid)] = nm
                        if (str(uid), nm) not in unit_options:
                            unit_options.append((str(uid), nm))
                    if picked is None and created:
                        picked = created[0][0]
                    if created:
                        try:
                            sync_definitions_lists()
                        except Exception:
                            pass
                    if picked is not None:
                        bulk_grid.set_cell(index, column_key, int(picked))
                    close()

                panel = ft.Container(
                    ft.Column(
                        [
                            ft.Row(
                                [
                                    ft.Text("الوحدات", size=16, weight=ft.FontWeight.BOLD, expand=True),
                                    inline_icon_button(ft.Icons.CLOSE, lambda _=None: close()),
                                ],
                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                            ft.Text(
                                "اكتب وحدات جديدة أو عدّل الموجودة. الوحدة غير الموجودة ستُضاف تلقائيًا "
                                "وتُسند إلى الصف.",
                                size=11, color=Colors.TEXT_SECONDARY,
                            ),
                            ft.Container(unit_grid, expand=True),
                            ft.Row(
                                [ft.OutlinedButton("إضافة وحدة", icon=ft.Icons.ADD_CIRCLE_OUTLINE, on_click=add_unit_row)],
                                alignment=ft.MainAxisAlignment.START,
                            ),
                            status,
                            ft.Row(
                                [
                                    ft.TextButton("إلغاء", on_click=close),
                                    ft.FilledButton("حفظ الوحدات", icon=ft.Icons.SAVE_OUTLINED, on_click=save_units),
                                ],
                                alignment=ft.MainAxisAlignment.CENTER,
                                spacing=10,
                            ),
                        ],
                        spacing=10, tight=True, expand=True,
                    ),
                    width=min(480, sheet_w - 32), height=min(430, sheet_h - 32),
                    padding=16,
                    bgcolor=Colors.WHITE,
                    border_radius=Radius.LG,
                    shadow=Shadow.LG,
                    rtl=True,
                )
                if not recipe_overlay_ref:
                    return
                overlay = recipe_overlay_ref[0]
                overlay.content = panel
                overlay.visible = True
                overlay.update()
                try:
                    unit_grid.attach()
                except Exception:
                    pass

            def bulk_choices(key: str) -> list[tuple]:
                if key == "category_id":
                    return [(None, "بلا تصنيف")] + [(int(c["id"]), c["name"]) for c in categories]
                if key == "base_unit_id":
                    return [(int(u["id"]), u["name"]) for u in units]
                if key == "alternate_unit_id":
                    return [(None, "بلا وحدة فرعية")] + [(int(u["id"]), u["name"]) for u in units]
                if key == "item_type":
                    return [("مخزون", "مخزون"), ("خدمة", "خدمة")]
                if key == "is_composite":
                    return [(0, "لا"), (1, "نعم")]
                if key == "has_extra_units":
                    return [(0, "لا"), (1, "نعم")]
                if key == "section_id":
                    return [(None, "بلا قسم")] + [(int(s["id"]), s["name"]) for s in sections_for_bulk]
                return []

            def apply_defaults_to_all(_=None) -> None:
                defaults = row_defaults()
                for index, row in enumerate(bulk_grid.rows):
                    for key, value in defaults.items():
                        if str(row.get(key) or "") != str(value or ""):
                            bulk_grid.set_cell(index, key, value, notify=False)
                refresh_bulk_footer()
                notify("تم تطبيق الافتراضيات على كل الصفوف")

            def save_all(_=None) -> None:
                type_default = type_sel.value or "مخزون"
                created_indices: list[int] = []
                created_ids: list[int] = []
                updated_ids: list[int] = []
                updated_count = 0
                errors: list[str] = []
                warnings: list[str] = []
                for index, row in enumerate(bulk_grid.rows):
                    name = str(row.get("name") or "").strip()
                    if not name:
                        continue
                    barcode = str(row.get("barcode") or "").strip()
                    if not barcode and barcode_settings.auto_generate_enabled(ctx.settings):
                        # Auto-generate the internal barcode for rows the
                        # cashier left blank (kind/prefix from the barcode
                        # settings screen).
                        barcode = barcode_quality.generate_barcode_value(
                            barcode_settings.default_kind(ctx.settings),
                            prefix=barcode_settings.internal_prefix(ctx.settings),
                        )
                        try:
                            bulk_grid.set_cell(index, "barcode", barcode, notify=False)
                        except Exception:
                            pass
                    row_id = row.get("_id")
                    try:
                        try:
                            is_composite = bool(int(row.get("is_composite") or 0))
                        except (TypeError, ValueError):
                            is_composite = False
                        components = row.get("components") or []
                        if is_composite and not components:
                            raise ValueError("أضف مواد الوصفة للمادة التجميعية")
                        alternate_unit_id = int(row["alternate_unit_id"]) if row.get("alternate_unit_id") else None
                        # Additional units edited in the «وحدات إضافية» window take
                        # precedence; otherwise fall back to the single alternate
                        # unit columns (kept for backward compatibility).
                        extra_units = row.get("extra_units") or []
                        alternate_units = []
                        unit_barcodes: list[tuple[int, str]] = []
                        if extra_units:
                            for u in extra_units:
                                if u.get("unit_id") in (None, ""):
                                    continue
                                alternate_units.append({
                                    "unit_id": int(u["unit_id"]),
                                    "conversion_factor": float(u.get("conversion_factor") or 1),
                                    "purchase_price": u.get("purchase_price") or None,
                                    "selling_price": u.get("selling_price") or None,
                                })
                                code = str(u.get("barcode") or "").strip()
                                if code:
                                    unit_barcodes.append((int(u["unit_id"]), code))
                        elif alternate_unit_id is not None:
                            alternate_units.append({
                                "unit_id": alternate_unit_id,
                                "conversion_factor": float(row.get("alternate_conversion_factor") or 1),
                                "purchase_price": row.get("alternate_purchase_price") or None,
                                "selling_price": row.get("alternate_selling_price") or None,
                            })
                            alt_code = str(row.get("alternate_barcode") or "").strip()
                            if alt_code:
                                unit_barcodes.append((alternate_unit_id, alt_code))
                        fields = dict(
                            name=name,
                            category_id=int(row["category_id"]) if row.get("category_id") else None,
                            item_type="مخزون" if is_composite else str(row.get("item_type") or type_default),
                            purchase_price=row.get("purchase_price") or 0,
                            selling_price=row.get("selling_price") or 0,
                            base_unit_id=int(row["base_unit_id"]) if row.get("base_unit_id") else None,
                            item_units=alternate_units,
                            barcode=barcode or None,
                            is_composite=is_composite,
                            components=components if is_composite else None,
                            section_id=int(row["section_id"]) if row.get("section_id") else None,
                        )
                        if row_id:
                            # Edit mode: update the existing item in place.
                            if fields["item_type"] == "مخزون" and not is_composite:
                                fields["quantity"] = float(row.get("quantity") or 0)
                            ctx.items.update(int(row_id), **fields)
                            updated_count += 1
                            updated_ids.append(int(row_id))
                            item_id = int(row_id)
                        else:
                            item_id = ctx.items.create(
                                quantity=0 if is_composite else (row.get("quantity") or 0), **fields
                            )
                            created_indices.append(index)
                            created_ids.append(int(item_id))
                        # Keep each selected unit's secondary barcode in sync.
                        # Primary already handled via fields['barcode']; the
                        # extra-unit windows can clear a code, so blank codes
                        # drop the unit's old entry rather than persisting it.
                        target_units = {uid for uid, _ in unit_barcodes}
                        for uid in {u["unit_id"] for u in alternate_units} | target_units:
                            code = next((c for u, c in unit_barcodes if u == uid), "")
                            try:
                                existing_codes = [
                                    b for b in ctx.items.list_barcodes(item_id)
                                    if b.get("unit_id") == uid
                                ]
                            except Exception:
                                existing_codes = []
                            have = {str(b.get("barcode") or "") for b in existing_codes}
                            if code:
                                if code not in have:
                                    for b in existing_codes:
                                        try:
                                            ctx.items.remove_barcode(int(b["id"]))
                                        except Exception:
                                            pass
                                    try:
                                        ctx.items.add_barcode(item_id, code, unit_id=uid)
                                    except Exception as exc:
                                        warnings.append(f"{name} — باركود الوحدة: {exc}")
                            else:
                                for b in existing_codes:
                                    try:
                                        ctx.items.remove_barcode(int(b["id"]))
                                    except Exception:
                                        pass
                    except Exception as exc:
                        errors.append(f"{name}: {exc}")
                # Drop the rows that did save; a retry can then only ever
                # process the ones that failed (no duplicate-barcode loops).
                for index in sorted(created_indices, reverse=True):
                    bulk_grid.remove_row(index)
                refresh_bulk_footer()
                if created_ids:
                    # Opening stock becomes an inventory-only "أول المدة"
                    # purchase invoice (no cash/payable impact).
                    try:
                        ctx.invoices.convert_opening_balances(item_ids=created_ids, reference="أول المدة")
                    except Exception as exc:
                        warnings.append(f"أول المدة: {exc}")
                if updated_ids:
                    # A balance set while editing an item that has no documents
                    # yet is opening stock too -> create/refresh its "أول المدة"
                    # invoice (no-op for items that already have real invoices).
                    try:
                        ctx.invoices.convert_opening_balances(item_ids=updated_ids, reference="أول المدة")
                    except Exception as exc:
                        warnings.append(f"أول المدة: {exc}")
                if not created_indices and not updated_count and not errors:
                    notify("لا توجد صفوف للحفظ", kind="error")
                    return
                if created_indices:
                    notify(f"تمت إضافة {len(created_indices)} مادة", sound_kind="success")
                if updated_count and not created_indices:
                    notify(f"تم تحديث {updated_count} مادة", sound_kind="success")
                if errors:
                    notify(errors[0] if len(errors) == 1 else f"تعذّر حفظ بعض البيانات: {errors[0]}", kind="error")
                    page.update()
                    return
                if warnings:
                    notify(warnings[0] if len(warnings) == 1 else f"تمت الإضافة مع تعذّر حفظ بعض الباركودات: {warnings[0]}", kind="warning")
                close()
                refresh()
                if on_saved is not None and created_ids:
                    try:
                        on_saved(list(created_ids))
                    except Exception:
                        pass

            # While one of the header selectors has focus, its field eats
            # Backspace/Enter -- the grid must not also act on those keys
            # (same reason the list disarms on its search box). The grid
            # re-arms on the next cell click or when a row is added.
            def _disarm_on_focus(selector) -> None:
                previous = selector.field.on_focus

                def chained(e, _prev=previous):
                    bulk_grid.disarm()
                    if callable(_prev):
                        _prev(e)

                selector.field.on_focus = chained

            for _selector in (type_sel, cat_sel, unit_sel):
                _disarm_on_focus(_selector)

            # One row: the edited item (edit mode) or the current defaults.
            if edit_item is not None:
                try:
                    _edit_id = int(edit_item["id"])
                    _alt_units = ctx.items.units(_edit_id)
                    _barcodes = ctx.items.list_barcodes(_edit_id)
                except Exception:
                    _edit_id, _alt_units, _barcodes = int(edit_item.get("id") or 0), [], []
                # ``units()`` returns dicts keyed by ``id`` and lists the base
                # unit first (is_base); the secondary unit is the first non-base.
                _alt = next((u for u in _alt_units if not u.get("is_base")), {})
                _alt_unit_id = _alt.get("id") or ""
                _alt_barcode = ""
                if _alt_unit_id != "":
                    _alt_barcode = next(
                        (b.get("barcode") for b in _barcodes if b.get("unit_id") == _alt.get("id")),
                        "",
                    )
                _prefill = {
                    "name": edit_item.get("name") or "",
                    "barcode": edit_item.get("barcode") or "",
                    "category_id": edit_item.get("category_id") or "",
                    "item_type": edit_item.get("item_type") or "مخزون",
                    "base_unit_id": edit_item.get("base_unit_id") or "",
                    "quantity": edit_item.get("quantity") or 0,
                    "purchase_price": edit_item.get("purchase_price") or 0,
                    "selling_price": edit_item.get("selling_price") or 0,
                    "is_composite": 1 if int(edit_item.get("is_composite") or 0) else 0,
                    "section_id": edit_item.get("section_id") or "",
                    "extra_units": [
                        {
                            "unit_id": u.get("id"),
                            "conversion_factor": u.get("conversion_factor") or 1,
                            "purchase_price": u.get("purchase_price") if u.get("purchase_price") is not None else "",
                            "selling_price": u.get("selling_price") if u.get("selling_price") is not None else "",
                            "barcode": next(
                                (b.get("barcode") for b in _barcodes if b.get("unit_id") == u.get("id")),
                                "",
                            ),
                        }
                        for u in _alt_units if not u.get("is_base")
                    ],
                    "has_extra_units": 1 if any(not u.get("is_base") for u in _alt_units) else 0,
                    "components": [
                        {
                            "component_item_id": int(c["component_item_id"]),
                            "quantity": float(c.get("quantity") or 0),
                            "conversion_factor": float(c.get("conversion_factor") or 1),
                        }
                        for c in ctx.items.components(_edit_id)
                    ],
                    "alternate_unit_id": _alt_unit_id,
                    "alternate_conversion_factor": _alt.get("conversion_factor") or 1.0,
                    "alternate_purchase_price": _alt.get("purchase_price") if _alt.get("purchase_price") is not None else "",
                    "alternate_selling_price": _alt.get("selling_price") if _alt.get("selling_price") is not None else "",
                    "alternate_barcode": _alt_barcode or "",
                }
                _idx = bulk_grid.add_row()
                if _idx is not None:
                    # Apply the FULL prefill -- including hidden columns and the
                    # non-column id -- through set_cell, which writes the real
                    # row. (add_row only keeps visible columns, so applying it
                    # there would blank any hidden column on save.)
                    for _key, _value in _prefill.items():
                        bulk_grid.set_cell(_idx, _key, _value, notify=False)
                    bulk_grid.set_cell(_idx, "_id", _edit_id, notify=False)
            else:
                bulk_grid.add_row(row_defaults())
                if initial_row:
                    _seed_idx = len(bulk_grid.rows) - 1
                    for _k, _v in dict(initial_row).items():
                        try:
                            bulk_grid.set_cell(_seed_idx, _k, _v, notify=False)
                        except Exception:
                            pass
            refresh_bulk_footer()

            # A wide, tall sheet: the table is the point, so it gets the
            # full workbench width instead of the narrow default column.
            page_w = int(page.width or 1280)
            page_h = int(page.height or 800)
            sheet_w = max(360, page_w - 32)
            sheet_h = max(420, int(page_h * 0.85))

            sheet = ft.BottomSheet(
                content=ft.Container(),
                is_scroll_controlled=True,
                enable_drag=True,
                maintain_bottom_view_insets_padding=True,
                size_constraints=ft.BoxConstraints(min_width=sheet_w, max_width=sheet_w),
            )
            # Drag-dismissing the sheet never runs close(); restore the list
            # grid's keyboard handler here too, or the list loses arrow/Enter
            # navigation until the next navigation event.
            sheet.on_dismiss = lambda e: grid.attach()

            def close(_=None):
                # The bulk grid took over the page's keyboard handler when it
                # was built; hand it back on the way out. When embedded (inside
                # an invoice's own overlay) the host restores its own handler.
                if embedded:
                    if on_close is not None:
                        try:
                            on_close()
                        except Exception:
                            pass
                    return
                page.close(sheet)
                grid.attach()

            def _escape_close():
                dirty = any(str(r.get("name") or "").strip() for r in bulk_grid.rows)
                if not dirty:
                    close()
                    return
                dialog = ft.AlertDialog(
                    modal=True,
                    title=ft.Text("إغلاق جدول المواد؟"),
                    content=ft.Text("توجد صفوف غير محفوظة. هل تريد الإغلاق دون حفظها؟"),
                    actions=[
                        ft.TextButton("متابعة التحرير", on_click=lambda _=None: page.close(dialog)),
                        ft.TextButton("إغلاق بدون حفظ", on_click=lambda _=None: (page.close(dialog), close())),
                    ],
                    actions_alignment=ft.MainAxisAlignment.CENTER,
                )
                page.open(dialog)

            sheet._nano_escape_close = _escape_close

            bulk_density_button = ft.IconButton(
                icon=ft.Icons.DENSITY_SMALL if bulk_density_state["compact"] else ft.Icons.DENSITY_MEDIUM,
                tooltip="عرض مريح" if bulk_density_state["compact"] else "عرض مضغوط",
                on_click=bulk_toggle_density,
            )
            bulk_export_button = ft.IconButton(
                icon=ft.Icons.FILE_DOWNLOAD_OUTLINED,
                tooltip="تصدير الصفوف الجاهزة CSV",
                on_click=bulk_export_csv,
            )
            base = ft.Container(
                ft.Column(
                    [
                        ft.Container(width=44, height=5, bgcolor=Colors.BORDER_STRONG, border_radius=10, alignment=ft.alignment.center),
                        ft.Row(
                            [
                                _icon_bubble(ft.Icons.VIEW_LIST_OUTLINED, color=Colors.PRIMARY, bgcolor=Colors.PRIMARY_BG),
                                ft.Column(
                                    [
                                        ft.Text("تعديل مادة" if edit_item else "مادة جديدة", size=17, weight=ft.FontWeight.BOLD),
                                        ft.Text("عدّل بيانات المادة في الجدول ثم احفظ." if edit_item else "أضف مادة أو أكثر في جدول متكامل: أعمدة قابلة للإظهار والترتيب والتصدير، وأسطر تُكرر أو تُحذف، ثم احفظ الكل دفعة واحدة", size=11, color=Colors.TEXT_SECONDARY),
                                    ],
                                    spacing=1, expand=True,
                                ),
                                header_close_button(close),
                            ],
                            spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        ft.Row(
                            [
                                ft.OutlinedButton("تكرار الأخير", icon=ft.Icons.CONTENT_COPY_OUTLINED, on_click=lambda _=None: duplicate_rows(bulk_grid.rows[-1:] if bulk_grid.rows else []), visible=edit_item is None),
                                ft.Text("Enter للتنقل • F2 للتحرير • Shift+الأسهم لتحديد نطاق • Ctrl+C/V نسخ/لصق • Ctrl+Z/Y تراجع/إعادة", size=10, color=Colors.TEXT_SECONDARY),
                                bulk_columns_button,
                                bulk_density_button,
                                bulk_export_button,
                            ],
                            spacing=8, wrap=True, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        bulk_bar,
                        ft.Container(
                            bulk_grid,
                            expand=True,
                            border=ft.border.all(1, Colors.BORDER),
                            border_radius=Radius.MD,
                            clip_behavior=ft.ClipBehavior.HARD_EDGE,
                        ),
                        # Pinned action footer: always visible under the
                        # scrolling rows, with the same layout in every state.
                        ft.Container(
                            ft.Column(
                                [
                                    ft.Row(
                                        [
                                            ft.Icon(ft.Icons.INFO_OUTLINE, size=14, color=Colors.TEXT_SECONDARY),
                                            ft.Text(
                                                "الحفظ يتجاهل الصفوف بلا اسم — أضف سطرًا أو كرر الأخير",
                                                size=10,
                                                color=Colors.TEXT_SECONDARY,
                                                expand=True,
                                            ),
                                        ],
                                        spacing=8,
                                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                    ),
                                    ft.Row(
                                        [primary_button("حفظ الكل", icon=ft.Icons.SAVE_OUTLINED, on_click=save_all, width=260)],
                                        alignment=ft.MainAxisAlignment.CENTER,
                                    ),
                                ],
                                spacing=8,
                                tight=True,
                            ),
                            padding=ft.padding.only(top=10),
                            border=ft.border.only(top=ft.BorderSide(1, Colors.BORDER)),
                        ),
                    ],
                    spacing=10, expand=True,
                    horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                ),
                width=sheet_w,
                height=sheet_h,
                padding=ft.padding.only(left=18, right=18, top=12, bottom=16),
                bgcolor=Colors.WHITE,
                border_radius=ft.border_radius.only(top_left=28, top_right=28),
                shadow=Shadow.LG,
                rtl=True,
            )
            recipe_overlay = ft.Container(
                visible=False,
                width=sheet_w, height=sheet_h,
                bgcolor=ft.Colors.with_opacity(0.4, ft.Colors.BLACK),
                alignment=ft.alignment.center,
                on_click=lambda _=None: None,
            )
            recipe_overlay_ref.append(recipe_overlay)
            built = ft.Stack([base, recipe_overlay], width=sheet_w, height=sheet_h)
            if embedded:
                # Return the full table body so the caller can place it in its
                # own Stack overlay (e.g. an invoice sheet) instead of opening
                # a second BottomSheet (which would dismiss the first).
                return built
            sheet.content = built
            page.open(sheet)

        def show_item_detail(item: dict):
            try:
                data = ctx.items.get(int(item["id"])) or item
                stats = ctx.items.activity_summary(int(item["id"]))
                movements = ctx.items.movements(int(item["id"]), limit=20)
                item_units = ctx.items.units(int(item["id"]))
            except Exception as exc:
                notify(str(exc), kind="error"); return
            type_labels = {"sale": "بيع", "purchase": "شراء", "adjustment": "تسوية"}
            movement_rows = []
            for mv in movements:
                delta = float(mv.get("quantity_delta") or 0)
                movement_rows.append({
                    "date": str(mv.get("movement_date") or "—"),
                    "type": type_labels.get(mv.get("movement_type"), str(mv.get("movement_type") or "—")),
                    "qty": f"{delta:+,.2f}",
                    "invoice": f"#{mv.get('invoice_id')}" if mv.get("invoice_id") else "—",
                })
            units_text = "، ".join(f"{u['name']} × {float(u.get('conversion_factor') or 1):g}" for u in item_units) or "بلا وحدة"

            # Adjustment-only history may be removed with an explicitly
            # deleted item once its inventory is empty. Invoice and stocktake
            # references remain protected by the repository.
            can_delete = (
                abs(float(data.get("quantity") or 0)) < 1e-9
                and abs(float(data.get("opening_quantity") or 0)) < 1e-9
                and int(stats.get("invoice_line_count") or 0) == 0
                and int(stats.get("non_adjustment_movement_count") or 0) == 0
                and int(stats.get("stocktake_line_count") or 0) == 0
            )
            # Opening balance can only be cleared while the item has never
            # been invoiced; removing the baseline under real documents would
            # corrupt inventory valuation (the repository re-checks anyway).
            can_clear_opening = (
                str(data.get("item_type")) == "مخزون"
                and float(data.get("opening_quantity") or 0) > 1e-9
                and not (int(stats.get("sale_count") or 0) or int(stats.get("purchase_count") or 0))
            )

            # Bottom sheet instead of a centered AlertDialog: this is a
            # read-mostly detail view (no destructive/confirm action), so a
            # sheet the user can drag/dismiss reads more natural on a phone
            # than a modal box floating mid-screen. Reuses the exact
            # BottomSheet + drag-handle + rounded-top pattern already
            # proven in main.py's "المزيد" sheet — not a new, untested one.
            use_panel = getattr(self, "_detail", None) is not None and self._detail.enabled
            detail_sheet, sheet_w = sheets.new_desktop_sheet(page)

            def close(_=None):
                if use_panel:
                    self._detail.close()
                else:
                    page.close(detail_sheet)

            async def edit(_=None):
                # Closing detail_sheet and opening the editor's BottomSheet
                # in the same synchronous tick races Flutter's bottom-sheet
                # dismiss animation: the editor sheet gets built and its
                # `open` flag set, but nothing renders because the previous
                # sheet's pop route hasn't finished. A short yield lets the
                # close animation complete first, so the editor actually
                # appears (same class of "invisible because still-open
                # overlay" issue as the SnackBar-behind-scrim case above).
                if not use_panel:
                    close()
                    await asyncio.sleep(0.1)
                _choose_item_form(edit_item=data)

            async def delete_it(_=None):
                # The desktop grid has no swipe-to-delete, so deletion lives
                # here. Same close-then-act yield as edit(): the confirm
                # dialog must not open while the sheet's dismiss animation is
                # still running (its pop route would swallow the new overlay).
                if not use_panel:
                    close()
                    await asyncio.sleep(0.1)
                confirm_delete_item(data)

            async def clear_opening(_=None):
                # Same close-then-act yield as edit()/delete_it().
                if not use_panel:
                    close()
                    await asyncio.sleep(0.1)
                confirm_clear_opening(data)

            # Same fix as the item editor and barcode-print sheets above:
            # give the OUTER sheet Container an explicit height computed
            # from the real screen height instead of letting Flutter
            # shrink-wrap header + fixed-420px stats/history + footer and
            # clip whatever exceeds its ~9/16-screen ceiling. The
            # طباعة/تعديل/إغلاق row is pulled out of the scrollable content
            # into a fixed footer so it's always reachable.
            total_sheet_h = sheets.sheet_height(page, sheets.DETAIL_HEIGHT_RATIO, min_height=480, max_height=720)
            panel_width, panel_height = self._detail.size() if use_panel else (sheet_w, total_sheet_h)

            summary = ft.Row(
                [
                    amount_chip(qty_fmt(stats.get("quantity")), role="primary", label="المخزون", size=16, icon=ft.Icons.INVENTORY, expand=True, padding=10),
                    amount_chip(money(stats.get("average_cost")), role="gold", label="متوسط التكلفة", size=16, icon=ft.Icons.PRICE_CHECK_OUTLINED, expand=True, padding=10),
                    amount_chip(money(stats.get("inventory_cost_value")), role="gold", label="قيمة المخزون", size=16, icon=ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, expand=True, padding=10),
                    amount_chip(money(stats.get("inventory_sale_value")), role="success", label="بسعر البيع", size=16, icon=ft.Icons.SELL_OUTLINED, expand=True, padding=10),
                ],
                spacing=8, wrap=False,
            )
            info_rows = [
                ("النوع", data.get("item_type") or "مخزون"),
                ("التصنيف", data.get("category_name") or "بلا تصنيف"),
                ("الوحدات", units_text),
                ("الباركود", str(data.get("barcode") or "—")),
                ("سعر البيع", money(data.get("selling_price"))),
                ("سعر الشراء", money(data.get("purchase_price"))),
                ("المخزون الحالي", qty_fmt(stats.get("quantity"))),
                ("كمية مباعة", qty_fmt(stats.get("sold_qty"))),
                ("كمية مشتراة", qty_fmt(stats.get("purchased_qty"))),
                ("فواتير بيع", str(int(stats.get("sale_count") or 0))),
                ("فواتير شراء", str(int(stats.get("purchase_count") or 0))),
                ("آخر بيع", str(stats.get("last_sale_date") or "—")),
                ("آخر شراء", str(stats.get("last_purchase_date") or "—")),
            ]
            sections: list[ft.Control] = [
                detail_section("معلومات المادة", detail_kv(info_rows)),
            ]
            if int(data.get("is_composite") or 0):
                try:
                    recipe_rows = ctx.items.components(int(data["id"]))
                except Exception:
                    recipe_rows = []
                comp_rows = []
                for c in recipe_rows:
                    cid = c.get("component_item_id")
                    try:
                        comp_item = ctx.items.get(int(cid)) if cid else None
                    except Exception:
                        comp_item = None
                    avg = float((comp_item or {}).get("average_cost") or 0)
                    qty = float(c.get("quantity") or 0)
                    factor = float(c.get("conversion_factor") or 1)
                    comp_rows.append({
                        "name": c.get("component_name") or "—",
                        "qty": qty_fmt(qty),
                        "unit": c.get("unit_abbreviation") or c.get("unit_name") or "—",
                        "cost": money(qty * factor * avg) if avg else "—",
                    })
                sections.append(
                    detail_section(
                        "مواد الوصفة",
                        detail_table(
                            [
                                GridColumn("name", "المكوّن", width=180),
                                GridColumn("qty", "الكمية لكل وحدة", width=120, align="end"),
                                GridColumn("unit", "الوحدة", width=90, align="center"),
                                GridColumn("cost", "تكلفة المكوّن", width=120, align="end", kind="money"),
                            ],
                            comp_rows or [{"name": "لا توجد مكوّنات محفوظة", "qty": "", "unit": "", "cost": ""}],
                            height=180,
                        ),
                    )
                )
            if item_units:
                unit_rows = [
                    {
                        "name": u.get("name") or "—",
                        "factor": f"{float(u.get('conversion_factor') or 1):g}",
                        "sell": money(u.get("selling_price")) if u.get("selling_price") not in (None, "") else "—",
                        "buy": money(u.get("purchase_price")) if u.get("purchase_price") not in (None, "") else "—",
                        "barcode": str(u.get("barcode") or "—"),
                    }
                    for u in item_units
                ]
                sections.append(
                    detail_section(
                        "الوحدات",
                        detail_table(
                            [
                                GridColumn("name", "الوحدة", width=120),
                                GridColumn("factor", "المعامل", width=90, align="end"),
                                GridColumn("sell", "سعر البيع", width=110, align="end", kind="money"),
                                GridColumn("buy", "سعر الشراء", width=110, align="end", kind="money"),
                                GridColumn("barcode", "الباركود", width=160),
                            ],
                            unit_rows,
                            height=150,
                        ),
                    )
                )
            sections.append(
                detail_section(
                    "آخر حركات المخزون",
                    detail_table(
                        [
                            GridColumn("date", "التاريخ", width=115),
                            GridColumn("type", "النوع", width=90, align="center"),
                            GridColumn("qty", "الكمية", width=100, align="end", kind="number"),
                            GridColumn("invoice", "الفاتورة", width=100, align="end"),
                        ],
                        movement_rows or [{"date": "—", "type": "لا توجد حركات مخزون بعد", "qty": "", "invoice": ""}],
                        height=220,
                    ),
                )
            )
            actions: list[ft.Control] = []
            if str(data.get("barcode") or "").strip():
                actions.append(secondary_button("طباعة الباركود", icon=ft.Icons.QR_CODE_2, on_click=lambda _, i=data: (close() if not use_panel else None, open_barcode_with_profile([(i, 1)])), expand=True))
            actions.append(secondary_button("بطاقة QR", icon=ft.Icons.SHARE_ROUNDED, on_click=lambda _, i=data: (close() if not use_panel else None, open_item_card_sheet(i)), expand=True))
            actions.append(secondary_button("تعديل", icon=ft.Icons.EDIT_OUTLINED, on_click=edit, expand=True))
            actions.append(primary_button("إغلاق", on_click=close, expand=True))
            if can_delete:
                actions.append(ft.TextButton("حذف", icon=ft.Icons.DELETE_OUTLINE, on_click=delete_it))
            if can_clear_opening:
                actions.append(ft.TextButton("حذف الرصيد الافتتاحي", icon=ft.Icons.MONEY_OFF_ROUNDED, on_click=clear_opening))

            _content = detail_sheet_content(
                title=data["name"],
                subtitle=f"{data.get('item_type')} • {data.get('category_name') or 'بلا تصنيف'}",
                icon=ft.Icons.INVENTORY_2_OUTLINED,
                on_close=close,
                summary=summary,
                sections=sections,
                actions=actions,
                tabs=dv.tabs(ctx.settings),
                width=panel_width if use_panel else sheet_w,
                height=panel_height if use_panel else total_sheet_h,
            )
            if use_panel:
                self._detail.open(_content)
            else:
                detail_sheet.content = _content
                page.open(detail_sheet)

        def confirm_delete_item(item: dict) -> None:
            # The repository rechecks invoice, stocktake, and balance guards,
            # so a stale detail sheet cannot delete newly-used history.
            confirm = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)

            async def _after_close(action):
                # Dismiss animation first, then rebuild/show toast -- doing both
                # in one tick leaves a stuck modal barrier over the UI.
                await asyncio.sleep(0.12)
                action()

            def close(_=None):
                page.close(confirm)
                try:
                    page.run_task(_after_close, refresh)  # restores the swiped row
                except Exception:
                    pass

            def remove(_=None):
                try:
                    ctx.items.delete(int(item["id"]))
                    page.close(confirm)

                    def _after():
                        notify("تم حذف المادة", kind="success", sound_kind="delete")
                        refresh()

                    try:
                        page.run_task(_after_close, _after)
                    except Exception:
                        pass
                except Exception as exc:
                    page.close(confirm)
                    message = str(exc)

                    def _after_err():
                        notify(message, kind="error")
                        refresh()

                    try:
                        page.run_task(_after_close, _after_err)
                    except Exception:
                        pass

            confirm.title = ft.Text("حذف المادة")
            confirm.content = ft.Text(
                f"هل تريد حذف «{item['name']}»؟ لا يمكن حذفها ما دام لها رصيد أو فواتير أو جرد؛ "
                "وسيُحذف سجل تسويات المخزون معها."
            )
            confirm.actions = [ft.TextButton("إلغاء", on_click=close), danger_button("حذف", icon=ft.Icons.DELETE_FOREVER, on_click=remove)]
            page.open(confirm)

        def confirm_clear_opening(item: dict) -> None:
            confirm = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)

            def close(_=None):
                page.close(confirm)

            def do_clear(_=None):
                try:
                    result = ctx.items.delete_opening_balance(int(item["id"]))
                    page.close(confirm)
                    qty = float(result.get("removed_quantity") or 0)

                    async def _after():
                        await asyncio.sleep(0.12)
                        notify(f"تم حذف الرصيد الافتتاحي ({qty:g})", kind="success", sound_kind="delete")
                        refresh()

                    try:
                        page.run_task(_after)
                    except Exception:
                        pass
                except Exception as exc:
                    page.close(confirm)
                    message = str(exc)

                    async def _err():
                        await asyncio.sleep(0.12)
                        notify(message, kind="error")

                    try:
                        page.run_task(_err)
                    except Exception:
                        pass

            confirm.title = ft.Text("حذف الرصيد الافتتاحي")
            confirm.content = ft.Text(
                f"سيُصفَّر الرصيد الافتتاحي للمادة «{item['name']}» وتُحذف حركة الافتتاح، ولا يمكن التراجع. "
                "لن يُسمح بذلك إذا استُخدمت المادة في أي فاتورة."
            )
            confirm.actions = [
                ft.TextButton("إلغاء", on_click=close),
                danger_button("حذف", icon=ft.Icons.DELETE_FOREVER, on_click=do_clear),
            ]
            page.open(confirm)

        # Restock predictions are expensive to recompute; cache the id set for
        # the lifetime of the screen (a fresh show_center rebuilds the cache).
        restock_cache: dict = {"ids": None}

        async def _restock_ids() -> list[int]:
            if restock_cache["ids"] is None:
                try:
                    preds = await asyncio.to_thread(self.ctx.dashboard.restock_predictions, 200)
                    restock_cache["ids"] = [int(p["item_id"]) for p in preds]
                except Exception:
                    restock_cache["ids"] = []
            return restock_cache["ids"]

        refresh_token = {"n": 0}

        def _sort_args() -> tuple[str, bool]:
            """(order_by, descending) for the current header/dropdown sort."""
            if grid_sort["key"]:
                return grid_sort["key"], grid_sort["dir"] == "desc"
            key = sort_state["key"]
            if key == "price_desc":
                return "price_desc", True
            if key == "price_asc":
                return "price_asc", False
            if key == "qty_asc":
                return "qty_asc", False
            return "name", False

        async def _render_items(token: int) -> None:
            query = (search.value or "").strip()
            mode = filter_state["mode"]
            order_by, descending = _sort_args()
            ids = await _restock_ids() if mode == "restock" else None
            try:
                rows, totals, globals_ = await asyncio.gather(
                    ctx.items.aio.list(
                        query, render_limit["n"], 0,
                        mode=mode, low_stock=LOW_STOCK,
                        order_by=order_by, descending=descending, ids=ids,
                    ),
                    ctx.items.aio.summary(query, mode=mode, low_stock=LOW_STOCK, ids=ids),
                    ctx.items.aio.summary(),
                )
            except Exception as exc:
                notify(str(exc), kind="error")
                return
            if token != refresh_token["n"]:
                return  # a newer query already landed; drop this stale page
            total = int(totals["count"])
            summary_row.controls = metric_controls([
                kpi_card("عدد المواد", str(int(globals_["count"])), ft.Icons.INVENTORY_2_OUTLINED, Colors.PRIMARY),
                kpi_card("قيمة المخزون", money(globals_["inventory_value"]), ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, Colors.SUCCESS),
                kpi_card("مخزون منخفض", str(int(globals_["low_count"])), ft.Icons.WARNING_AMBER_ROUNDED, Colors.DANGER, on_tap=lambda _: set_filter("low")),
                kpi_card("الخدمات", str(int(globals_["service_count"])), ft.Icons.HANDYMAN_OUTLINED, Colors.PURPLE, on_tap=lambda _: set_filter("service")),
            ], page=page)
            # Desktop spreadsheet grid, driven by search/filters/sort.
            export_state["rows"] = []
            export_state["query"] = (query, mode, order_by, descending, ids)
            grid.set_hidden_keys(columns_visibility.hidden_keys)
            grid.set_rows(rows)
            if total:
                footer = {
                    "name": f"{total} مادة",
                    "quantity": qty_fmt(totals["total_quantity"]),
                }
                if can_view_cost:
                    total_value = float(totals["inventory_value"])
                    # Each stock-value column keeps its own currency in the
                    # footer too (USD stays USD, SYP stays SYP) instead of
                    # following the global display currency.
                    usd_symbol = str(
                        ctx.settings.get(currency.USD_DISPLAY_SYMBOL_KEY)
                        or currency.DEFAULT_USD_DISPLAY_SYMBOL
                    )
                    syp_symbol = str(
                        ctx.settings.get(currency.DISPLAY_SYMBOL_KEY)
                        or currency.DEFAULT_DISPLAY_SYMBOL
                    )
                    footer["_stock_usd"] = currency.format_amount(
                        total_value, rate=1.0, symbol=usd_symbol, decimals=2
                    )
                    footer["_stock_syp"] = currency.format_amount(
                        total_value,
                        rate=currency.get_exchange_rate(ctx.settings),
                        symbol=syp_symbol,
                        code=currency.DISPLAY_CURRENCY_SYP,
                    )
                grid.set_footer(footer)
            else:
                grid.set_footer(None)
            # First page loaded: remember how far we got so scrolling can fetch
            # the next offset page (no button).
            paging["offset"] = len(rows)
            paging["done"] = len(rows) < render_limit["n"] or len(rows) >= total
            paging["loading"] = False
            grid_more.visible = False
            list_switch.content = desktop_list
            update_filter_styles(); page.update()

        async def _load_more_page() -> None:
            if paging["done"] or paging["loading"]:
                return
            paging["loading"] = True
            token = refresh_token["n"]
            query = (search.value or "").strip()
            mode = filter_state["mode"]
            order_by, descending = _sort_args()
            ids = await _restock_ids() if mode == "restock" else None
            offset = paging["offset"]
            try:
                rows = await ctx.items.aio.list(
                    query, PAGE_SIZE, offset,
                    mode=mode, low_stock=LOW_STOCK,
                    order_by=order_by, descending=descending, ids=ids,
                )
            except Exception as exc:
                paging["loading"] = False
                notify(str(exc), kind="error")
                return
            if token != refresh_token["n"]:
                paging["loading"] = False
                return
            if rows:
                grid.append_rows(rows)
                paging["offset"] = offset + len(rows)
                if len(rows) < PAGE_SIZE:
                    paging["done"] = True
            else:
                paging["done"] = True
            paging["loading"] = False
            try:
                page.update()
            except Exception:
                pass

        def _load_more_dispatch() -> None:
            if paging["done"] or paging["loading"]:
                return
            try:
                page.run_task(_load_more_page)
            except Exception:
                pass

        def _schedule_render(delay: float) -> None:
            refresh_token["n"] += 1
            token = refresh_token["n"]

            async def _task() -> None:
                if delay:
                    await asyncio.sleep(delay)
                    if refresh_token["n"] != token:
                        return  # coalesced away by a newer keystroke
                await _render_items(token)

            try:
                page.run_task(_task)
            except Exception:
                # No task runner (headless build/legacy): render inline so the
                # screen still populates instead of silently staying empty.
                try:
                    asyncio.get_event_loop().run_until_complete(_render_items(token))
                except Exception:
                    pass

        def refresh(_=None):
            _schedule_render(0.0)

        def refresh_from_search(e=None):
            # A new search term makes the old page size meaningless (it was
            # sized against a different, larger result set) -- start over
            # from the first page so "تحميل المزيد" reflects the new query.
            render_limit["n"] = PAGE_SIZE
            _schedule_render(0.25)  # coalesce fast typing into one query

        search.on_change = refresh_from_search

        def search_submit(_=None):
            # Enter bypasses the debounce and renders the current query now.
            render_limit["n"] = PAGE_SIZE
            refresh()

        search.on_submit = search_submit
        # Horizontally scrollable instead of wrap=True: on narrow phones the
        # old wrap=True Row let each chip's Container claim the full row
        # width (one chip per visual line -- "مكتظة جدا" / too crowded).
        # A single scrolling row keeps chips at their natural compact width
        # and puts sort_dd beside them instead of stacking everything.
        filters = ft.Row([
            filter_box("all", "الكل", ft.Icons.APPS_ROUNDED),
            filter_box("stock", "مخزون", ft.Icons.INVENTORY_2_OUTLINED),
            filter_box("composite", "تجميعية", ft.Icons.WIDGETS_OUTLINED),
            filter_box("service", "خدمات", ft.Icons.HANDYMAN_OUTLINED),
            filter_box("low", "منخفض", ft.Icons.WARNING_AMBER_ROUNDED),
            filter_box("restock", "سينفد", ft.Icons.SCHEDULE_ROUNDED),
            filter_box("no_barcode", "بلا باركود", ft.Icons.QR_CODE_2_OUTLINED),
            filter_box("no_price", "بلا سعر", ft.Icons.MONEY_OFF_OUTLINED),
            filter_box("no_movement", "بلا حركة", ft.Icons.HOURGLASS_EMPTY_ROUNDED),
        ], spacing=6, scroll=ft.ScrollMode.AUTO)
        sort_dd.width = 130
        # Single compact toolbar: fixed-width search + the (horizontally
        # scrollable) filter chips inside a bounded expand container + sort +
        # actions. Safe layout rules: no wrap=True with an expand child, and
        # no scrollable row left unbounded next to an expand sibling.
        from nano_offline.core.platform_capabilities import compact_layout
        filter_controls = filters.controls if compact_layout(page) else [ft.Container(filters, expand=True)]
        toolbar_row = build_toolbar(page,
            [
                ft.Container(search, width=280),
                *filter_controls,
                sort_dd,
                columns_button,
                export_button,
                density_button,
            ],
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=8,
        )

        # Sticky header: only search + filters, always reachable while
        # scrolling a long item list -- everything else (stats, list) moves
        # to the scrolling body below it.
        sticky_top = ft.Container(
            toolbar_row,
            padding=ft.padding.only(left=18, right=18, top=12, bottom=10),
            bgcolor=Colors.WHITE,
            border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
        )

        # Stats summary starts collapsed -- 4 stat cards above the list was
        # a lot of vertical space to pay on every visit just to reach the
        # actual items. Tap the header to expand/collapse.
        stats_expanded = {"value": False}
        stats_chevron = ft.Icon(ft.Icons.KEYBOARD_ARROW_DOWN_ROUNDED, size=18, color=Colors.TEXT_SECONDARY)
        stats_body = ft.Container(summary_row, visible=stats_expanded["value"])

        def toggle_stats(_=None):
            stats_expanded["value"] = not stats_expanded["value"]
            stats_body.visible = stats_expanded["value"]
            stats_chevron.name = ft.Icons.KEYBOARD_ARROW_UP_ROUNDED if stats_expanded["value"] else ft.Icons.KEYBOARD_ARROW_DOWN_ROUNDED
            page.update()

        stats_header = ft.Container(
            ft.Row(
                [
                    ft.Icon(ft.Icons.BAR_CHART_ROUNDED, size=15, color=Colors.TEXT_SECONDARY),
                    ft.Text("ملخص المخزون", size=12, weight=ft.FontWeight.W_600, color=Colors.TEXT_SECONDARY, expand=True),
                    stats_chevron,
                ],
                vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=6,
            ),
            padding=ft.padding.symmetric(horizontal=2, vertical=4),
            on_click=toggle_stats, ink=True, border_radius=8,
        )

        # The stats block is mounted once (a control must not have two
        # parents); `list_switch` holds the desktop grid.
        desktop_list = ft.Column(
            [ft.Container(grid, expand=True), grid_more],
            spacing=8, expand=True,
        )
        list_switch = ft.Container(content=desktop_list, expand=True)
        list_area = ft.Container(
            ft.Column([stats_header, stats_body, bulk_bar, list_switch], spacing=8, expand=True),
            padding=ft.padding.only(left=18, right=18, top=14, bottom=10),
            expand=True,
        )

        items_main = ft.Column(
            [
                sticky_top,
                list_area,
            ],
            spacing=0, expand=True,
        )
        self._detail = DetailPanel(page, ctx.settings)
        content.content = self._detail.mount(items_main)
        refresh()

        # One entry point that lets the user pick the surface: the fast bulk
        # table (many items at once) or the paged step-by-step form (one item,
        # with the composite recipe editor). Used for both add and edit.
        def _choose_item_form(*, edit_item: dict | None = None) -> None:
            # The step-by-step "pages" editor was removed: add/edit always
            # uses the table sheet (the same one the bulk actions use).
            open_bulk_add_sheet(edit_item=edit_item)

        # Expose the bulk add/edit sheet opener for the shell/tests (the bulk
        # table is defined above as a nested closure).
        self._open_bulk_sheet = open_bulk_add_sheet
        # Publish this section's contextual ribbon actions (desktop). The
        # shell resets them to its own defaults on the next navigation, so
        # these closures are only ever invoked while items is on screen.
        if self.on_context_actions is not None:
            self.on_context_actions([
                RibbonAction("new_item", "مادة جديدة", ft.Icons.ADD_ROUNDED, accent=True, on_click=lambda _=None: _choose_item_form()),
                RibbonAction("definitions", "تصنيفات ووحدات", ft.Icons.TUNE_ROUNDED, on_click=lambda _=None: open_definitions_sheet()),
                RibbonAction("bulk_barcode", "طباعة الباركودات", ft.Icons.QR_CODE_2, on_click=lambda _=None: open_bulk_barcode_sheet()),
                RibbonAction("bulk_edit", "تعديل جماعي", ft.Icons.EDIT_NOTE_OUTLINED, on_click=lambda _=None: open_bulk_edit_sheet()),
                *(
                    [RibbonAction("verify_invoice", "تحقق من فاتورة", ft.Icons.QR_CODE_SCANNER_OUTLINED, on_click=lambda _=None: self.on_verify_invoice and self.on_verify_invoice())]
                    if self.on_verify_invoice is not None
                    else []
                ),
                RibbonAction("assign_barcodes", "إسناد الباركودات", ft.Icons.QR_CODE_2, on_click=lambda _=None: open_barcode_assign_sheet()),
                RibbonAction("opening_stock", "أول المدة", ft.Icons.INVENTORY_2_OUTLINED, on_click=lambda _=None: open_opening_stock_sheet()),
                *(
                    [RibbonAction("import_card", "استيراد بطاقة", ft.Icons.QR_CODE_SCANNER, on_click=lambda _=None: open_import_card_sheet())]
                    if supports("barcode_camera_scan")
                    else []
                ),
            ])
        if prefill_barcode:
            open_bulk_add_sheet(initial_row={"barcode": prefill_barcode})


__all__ = ["ItemsCenter"]
