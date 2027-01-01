from __future__ import annotations

import asyncio
import csv as _csv
import json
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import flet as ft
from nano_offline.components.filter_bar import toolbar_row

from nano_offline.core.toast import toast
from nano_offline.core.home_widget import refresh_home_widget

from nano_offline.components import (
    SearchSelect,
    ExpandingSearchField,
    SegmentedToggle,
    SegmentOption,
    SelectAllTextField,
    SmartAmountField,
    SmartDateField,
    empty_state,
    kpi_card,
    new_form_sheet,
    render_form_sheet,
    DataGrid,
    GridColumn,
    metric_row,
)

from nano_offline.services.invoice_service import InvoiceLineInput
from nano_offline.services.accounting_rebuilder import OPENING_BALANCE_MARKER
from nano_offline.components.buttons import stepper_icon_button, header_close_button, primary_button, secondary_button, danger_outline_button, danger_button, wire_busy
from nano_offline.components.column_visibility import ColumnVisibility
from nano_offline.components import sheets
from nano_offline.components.amount_chip import amount_chip, amount_chip_frame
from nano_offline.components.detail_panel import DetailPanel
from nano_offline.components.detail_sheet import (
    detail_kv,
    detail_section,
    detail_sheet_content,
    detail_table,
)
from nano_offline.components.new_item_sheet import build_new_item_panel, open_new_item_sheet
from nano_offline.components.print_profile import apply_print_profile, build_print_profile_panel, open_print_profile_dialog
from nano_offline.core.theme import Colors, Radius, Shadow
from nano_offline.core import detail_view_settings as dv
from nano_offline.core import currency
from nano_offline.core import privacy
from nano_offline.core import restaurant_settings
from nano_offline.core import sound
from nano_offline.core.margin_guard import check_sale_margin
from nano_offline.presenters import invoice_presenter
from nano_offline.presenters import invoice_editor_presenter
from nano_offline.core import invoice_settings
from nano_offline.core import barcode_settings
from nano_offline.core.platform_capabilities import supports

# Below this remaining quantity a stock item is flagged on the invoice line
# as running low -- there is no per-item reorder-point column in the schema
# yet, so this is a fixed, conservative default rather than a per-item
# setting.
LOW_STOCK_THRESHOLD = 5.0


def _default_invoice_unit(units: list[dict]) -> dict | None:
    """Prefer piece for new invoice lines, then the item's base unit."""
    return invoice_editor_presenter.default_invoice_unit(units)


def item_unit_line_match(row: dict, item_id: int, unit_id: int | None = None) -> bool:
    """Whether an invoice-line row is for ``item_id`` (and, when ``unit_id`` is
    given, the same unit). A barcode matched to a specific sub-unit (e.g. a
    carton code) must merge only with a line of that same unit instead of the
    item's first line -- otherwise scanning a carton bumps a piece line."""
    try:
        if not (row.get("item") and int(row["item"]) == int(item_id)):
            return False
    except (TypeError, ValueError):
        return False
    if unit_id is None:
        return True
    try:
        row_unit = int(row["unit"]) if row.get("unit") else None
    except (TypeError, ValueError):
        row_unit = None
    return row_unit == int(unit_id)


STATUS_AR = {
    "paid": "مدفوعة",
    "partial": "مدفوعة جزئيًا",
    "unpaid": "غير مدفوعة",
}


def _is_opening_invoice(inv: dict) -> bool:
    """Opening-stock 'أول المدة' invoices carry a notes marker; the list shows
    them as their own type instead of as an ordinary purchase invoice."""
    try:
        return OPENING_BALANCE_MARKER in str(inv.get("notes") or "")
    except Exception:
        return False


# Invoice list grid columns -- same table language as the materials screen.
# Every cell is display-only on purpose: an invoice is a financial record, so
# nothing is edited in place; tapping a row (or its open icon) opens the
# detail sheet, which carries payment/print/PDF/edit/delete.
INVOICE_GRID_COLUMNS = [
    GridColumn("id", "الفاتورة", width=80, align="center", kind="number", tooltip="رقم الفاتورة — اضغط للترتيب"),
    GridColumn("type", "النوع", width=76, align="center", kind="badge", tooltip="بيع (مبيعات) أو شراء (مشتريات)"),
    GridColumn("party_name", "الطرف", tooltip="العميل في المبيعات أو المورد في المشتريات — نقدي عند عدم التحديد"),
    GridColumn("invoice_date", "التاريخ", width=98, align="center", tooltip="تاريخ الفاتورة — الافتراضي ترتيب زمني مع تجميع (اليوم/أمس…)"),
    GridColumn("total", "الإجمالي", width=106, align="end", kind="money", tooltip="إجمالي الفاتورة بالمبلغ المعروض"),
    GridColumn(
        "remaining_amount", "المتبقي", width=106, align="end", kind="money",
        color_role=lambda value, _row: "warning" if float(value or 0) > 0 else None,
        tooltip="ما لم يُسدَّد بعد — أحمر عند التأخر عن السداد",
    ),
    GridColumn("payment_status", "الحالة", width=142, align="center", kind="badge", sortable=False, tooltip="حالة السداد، وتظهر مؤشرات التأخير بالأيام"),
]


class InvoiceCenter:
    """Responsive invoice center/editor for Flet 0.28.x."""

    def __init__(self, page: ft.Page, ctx, content: ft.Container, on_saved=None, native_files=None, on_title_change=None, on_create_item=None, build_item_table=None, on_open_invoice_editor=None):
        # Dedicated list mode: None (combined), "sale", or "purchase". Set by
        # the shell's sales/purchases tabs; internal refreshes keep it.
        self._list_mode: str | None = None
        # The exact control tree this center last painted into ``content``.
        # Used after a sheet closes to decide whether the invoices list is
        # actually the surface underneath (then refresh it) or whether the
        # sheet was opened from another section (then leave navigation alone).
        self._invoice_surface = None
        self.page = page
        self.ctx = ctx
        self.content = content
        self.on_saved = on_saved
        self.native_files = native_files
        self.on_title_change = on_title_change
        # Opens the shared Materials bulk-add table sheet when a scanned/typed
        # item doesn't exist (value, on_saved, as_name) -> bool.
        self.on_create_item = on_create_item
        # Builds the full Materials bulk-add TABLE body for embedding in this
        # sheet's Stack overlay: (initial_row, on_saved_ids, on_close) -> Control.
        self.build_item_table = build_item_table
        # Shell hook: open the table invoice editor as a document tab (tabs
        # mode). (kind, invoice_id|None) -> None.
        self.on_open_invoice_editor = on_open_invoice_editor
        # Swapped per editor build: capture the live draft / guarded close.
        self.capture_invoice_state = None
        self.request_invoice_close = None
        self.invoice_type = "sale"
        self.editing_id: int | None = None
        self.lines: list[dict] = []

    def money(self, value: float) -> str:
        return currency.format_amount(value, self.ctx.settings)

    def _row_money(self, value: float, row: dict | None) -> str:
        """Format an amount in the *invoice row's own* currency snapshot.

        The list shows each invoice at the currency/rate it was issued with
        (exactly like the detail sheet and print), so editing the global
        exchange rate later never re-expresses historical invoices.
        """
        try:
            return invoice_presenter.invoice_row_money(value, row, self.ctx.settings)
        except Exception:
            return currency.format_amount(value, self.ctx.settings)

    @staticmethod
    def _qty(value) -> str:
        """Plain (non-currency) number formatting -- quantities, unit ratios.

        No thousands separators and no forced decimals: whole amounts render
        as "15", fractional ones keep only the decimals that matter ("12.5"),
        so quantities never show comma separators in invoice lines.
        """
        v = float(value or 0)
        if v == int(v):
            return str(int(v))
        return f"{v:.3f}".rstrip("0").rstrip(".")

    def notify(self, text: str, kind: str | None = None, sound_kind: str | None = None) -> None:
        toast(self.page, text, kind=kind, sound_kind=sound_kind)

    def _offer_new_item(self, value: str, on_saved, *, as_name: bool = False) -> bool:
        """A scanned barcode / typed name matched nothing. Inside an invoice
        sheet this is shown in that sheet's own Stack overlay (a dialog/route
        over a BottomSheet dismisses the sheet); the create step embeds the
        add-item TABLE panel in the same overlay so the invoice sheet stays."""
        overlay = getattr(self, "_sheet_overlay_ctl", None)

        if overlay is not None:
            saved_handler = {"fn": getattr(self.page, "on_keyboard_event", None)}

            def _hide(_=None):
                overlay.visible = False
                try:
                    overlay.update()
                except Exception:
                    pass
                try:
                    self.page.on_keyboard_event = saved_handler["fn"]
                except Exception:
                    pass

            def _confirm(_=None):
                def _saved_one(item_id):
                    try:
                        on_saved(int(item_id))
                    except Exception:
                        pass

                def _saved_ids(ids):
                    try:
                        if ids:
                            _saved_one(int(ids[0]))
                    except Exception:
                        pass

                initial = {"name": value} if as_name else {"barcode": value}
                ctrl = None
                if self.build_item_table is not None:
                    try:
                        ctrl = self.build_item_table(initial, _saved_ids, _hide)
                    except Exception:
                        ctrl = None
                if ctrl is None:
                    ctrl = build_new_item_panel(
                        self.page, self.ctx,
                        barcode=("" if as_name else value), name=(value if as_name else ""),
                        notify=self.notify, on_saved=_saved_one, on_close=_hide,
                    )
                overlay.content = ctrl
                overlay.visible = True
                try:
                    overlay.update()
                except Exception:
                    pass

            overlay.content = ft.Container(
                ft.Column(
                    [
                        ft.Row([
                            ft.Icon(ft.Icons.HELP_OUTLINE_ROUNDED, size=22, color=Colors.WARNING_DARKER),
                            ft.Text("لا توجد مادة مطابقة", size=15, weight=ft.FontWeight.BOLD),
                        ], spacing=8),
                        ft.Text(
                            (f"الاسم المُدخل: {value}" if as_name else f"الباركود الممسوح: {value}")
                            + "\nهل تريد إنشاء مادة جديدة؟",
                            size=12, color=Colors.TEXT_SECONDARY,
                        ),
                        ft.Row(
                            [
                                ft.TextButton("إلغاء", on_click=_hide),
                                ft.FilledButton("إنشاء مادة جديدة", on_click=_confirm),
                            ],
                            alignment=ft.MainAxisAlignment.END,
                        ),
                    ],
                    spacing=12, tight=True,
                ),
                width=420, padding=18, bgcolor=Colors.WHITE,
                border_radius=18, shadow=ft.BoxShadow(blur_radius=24, color=ft.Colors.with_opacity(0.18, ft.Colors.BLACK)),
            )
            overlay.visible = True
            try:
                overlay.update()
            except Exception:
                pass
            return True

        # Not inside a sheet (no Stack overlay): the usual modal dialog is fine.
        dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER,
                                title=ft.Text("لا توجد مادة مطابقة"))

        def create(_=None):
            self.page.close(dialog)
            if self.on_create_item is not None:
                try:
                    self.on_create_item(value, on_saved, as_name)
                    return
                except Exception:
                    pass
            kwargs = {"name": value} if as_name else {"barcode": value}
            open_new_item_sheet(self.page, self.ctx, notify=self.notify, on_saved=on_saved, **kwargs)

        def cancel(_=None):
            self.page.close(dialog)

        if as_name:
            dialog.content = ft.Text(f"الاسم المُدخل: {value}\nهل تريد إنشاء مادة جديدة بهذا الاسم؟")
        else:
            dialog.content = ft.Text(f"الباركود الممسوح: {value}\nهل تريد إنشاء مادة جديدة بهذا الباركود؟")
        dialog.actions = [
            ft.TextButton("إلغاء", on_click=cancel),
            ft.FilledButton("إنشاء مادة جديدة", on_click=create),
        ]
        self.page.open(dialog)
        return True

    def _display_invoice_number(self, invoice_id: int) -> str:
        return invoice_settings.format_invoice_number(invoice_id, self.ctx.settings)


    def _log_invoice_print(self, invoice_id: int, *, channel: str = "print") -> None:
        """Record reprint activity in audit_log for management transparency."""
        try:
            session = self.ctx.auth.current()
            username = getattr(session, "username", None) if session else None
            user_id = getattr(session, "id", None) if session else None
        except Exception:
            username, user_id = None, None
        try:
            return self.ctx.audit.log_print(
                entity_type="invoice",
                entity_id=int(invoice_id),
                channel=channel,
                user_id=user_id,
                username=username,
            )
        except Exception:
            return 0

    def _print_handler(self, invoice_id: int):
        def handler(_):
            if self.native_files is None:
                self.notify("الطباعة الأصلية غير مهيأة في هذا البناء")
                return

            def invoice_document_html() -> str:
                return self.ctx.documents.invoice_html(invoice_id)

            async def print_selected(layout: str, width: int) -> None:
                self.notify("جارٍ تحضير الطباعة...")
                try:
                    html = apply_print_profile(invoice_document_html(), layout, width)
                    await self.native_files.print_html(
                        html,
                        name=f"nano-invoice-{invoice_id}",
                        paper_layout=layout,
                        roll_width_mm=width,
                    )
                    count = self._log_invoice_print(invoice_id, channel="print")
                    if count and count > 1:
                        self.notify(f"طُبعت الفاتورة (مرة رقم {count})")
                except Exception as exc:
                    self.notify(str(exc), kind="error")

            open_print_profile_dialog(
                self.page,
                self.ctx.settings,
                print_selected,
                surface="invoice",
                native_files=self.native_files,
                preview_builder=lambda _layout, _width: invoice_document_html(),
            )
        return handler

    async def _print_invoice_now(self, invoice_id: int, layout: str, roll_width_mm: int) -> None:
        """Print directly with a confirmed profile (no dialog of its own).

        Used by the in-sheet print window so the invoice sheet stays open
        while the A4/thermal settings appear above it.
        """
        if self.native_files is None:
            self.notify("الطباعة الأصلية غير مهيأة في هذا البناء")
            return
        self.notify("جارٍ تحضير الطباعة...")
        try:
            html = apply_print_profile(
                self.ctx.documents.invoice_html(invoice_id), layout, roll_width_mm
            )
            await self.native_files.print_html(
                html,
                name=f"nano-invoice-{invoice_id}",
                paper_layout=layout,
                roll_width_mm=roll_width_mm,
            )
            count = self._log_invoice_print(invoice_id, channel="print")
            if count and count > 1:
                self.notify(f"طُبعت الفاتورة (مرة رقم {count})")
        except Exception as exc:
            self.notify(str(exc), kind="error")

    def _pdf_handler(self, invoice_id: int):
        def handler(_):
            if self.native_files is None:
                self.notify("تصدير PDF غير مهيأ في هذا البناء")
                return

            def invoice_document_html() -> str:
                return self.ctx.documents.invoice_html(invoice_id)

            async def share_selected(layout: str, width: int) -> None:
                self.notify("جارٍ تجهيز ملف PDF...")
                try:
                    html = apply_print_profile(invoice_document_html(), layout, width)
                    shared = await self.native_files.share_pdf(
                        html,
                        filename=f"nano_invoice_{invoice_id}.pdf",
                        paper_layout=layout,
                        roll_width_mm=width,
                    )
                    if shared:
                        self._log_invoice_print(invoice_id, channel="pdf")
                    if not shared:
                        self.notify("تم إلغاء المشاركة")
                except Exception as exc:
                    self.notify(str(exc), kind="error")

            open_print_profile_dialog(
                self.page,
                self.ctx.settings,
                share_selected,
                title="تنسيق ملف PDF",
                surface="invoice",
                native_files=self.native_files,
                preview_builder=lambda _layout, _width: invoice_document_html(),
            )
        return handler

    def _party_insight_text(self, is_sale: bool, party_id: int) -> str | None:
        """One-line activity insight for a selected party: last invoice
        recency, usual reorder rhythm and outstanding balance.

        Shared by the full-page editor and the new-invoice sheet so both
        surfaces show the same hint instead of two drifting copies.
        """
        repo = self.ctx.customers if is_sale else self.ctx.suppliers
        try:
            summary = repo.activity_summary(party_id)
        except Exception:
            return None
        count = int(summary.get("invoice_count") or 0)
        if count == 0:
            return None
        parts: list[str] = []
        last_date_obj: date | None = None
        last_date_str = summary.get("last_invoice_date")
        if last_date_str:
            try:
                last_date_obj = date.fromisoformat(str(last_date_str)[:10])
                days_since = (date.today() - last_date_obj).days
                if days_since <= 0:
                    parts.append("آخر فاتورة اليوم")
                elif days_since == 1:
                    parts.append("آخر فاتورة أمس")
                else:
                    parts.append(f"آخر فاتورة قبل {days_since} يوم")
            except Exception:
                last_date_obj = None
        recent_dates = sorted({
            r["invoice_date"] for r in (summary.get("recent_invoices") or []) if r.get("invoice_date")
        })
        if last_date_obj is not None and len(recent_dates) >= 2:
            try:
                parsed = [date.fromisoformat(str(d)[:10]) for d in recent_dates]
                intervals = [
                    (parsed[i + 1] - parsed[i]).days
                    for i in range(len(parsed) - 1)
                    if (parsed[i + 1] - parsed[i]).days > 0
                ]
                if intervals:
                    avg_days = round(sum(intervals) / len(intervals))
                    if avg_days >= 1:
                        next_expected = last_date_obj + timedelta(days=avg_days)
                        days_left = (next_expected - date.today()).days
                        if -2 <= days_left <= 3:
                            parts.append("اقترب موعد طلبه المعتاد")
                        elif days_left < -2:
                            parts.append("تجاوز موعد طلبه المعتاد")
            except Exception:
                pass
        outstanding = float(summary.get("outstanding_total") or 0)
        if outstanding > 1e-9:
            parts.append(f"مستحق عليه {self.money(outstanding)}")
        return " • ".join(parts) if parts else None

    def _sale_margin_warnings(self, inputs: list[InvoiceLineInput], item_map: dict[int, dict]) -> list[str]:
        """Margin-guard messages for a sale invoice's prepared lines.

        Extracted so the full-page editor's save and the new-invoice
        sheet's save share one rule (stored USD price per base unit vs the
        item's average cost) instead of two drifting copies.
        """
        warnings: list[str] = []
        for line in inputs:
            if not line.item_id:
                continue
            item = item_map.get(int(line.item_id))
            result = check_sale_margin(
                unit_price_usd=float(line.unit_price) / max(float(line.conversion_factor or 1), 1e-9),
                item=item,
                settings=self.ctx.settings,
            )
            if result.get("flag"):
                warnings.append(result.get("message") or "بيع تحت التكلفة")
        return warnings

    @staticmethod
    def _selectable_items(items: list[dict], invoice_type: str | None) -> list[dict]:
        """Items allowed to appear on an invoice of ``invoice_type``.

        Composite items are sellable recipes and can never be purchased (the
        service layer rejects it), so they are hidden from purchase pickers
        while staying available for sales.
        """
        if (invoice_type or "sale") == "purchase":
            return [i for i in items if not int(i.get("is_composite") or 0)]
        return items

    def _show_center_error(self, exc: Exception) -> None:
        """Render a recoverable error state instead of leaving a gray Flutter ErrorWidget."""
        if self.on_title_change:
            self.on_title_change("الفواتير", "تعذر تحميل شاشة الفواتير")
        message = str(exc).strip() or exc.__class__.__name__
        self.content.content = ft.Column(
            [
                ft.Text("الفواتير", size=24, weight=ft.FontWeight.BOLD),
                ft.Container(
                    ft.Column(
                        [
                            ft.Icon(ft.Icons.ERROR_OUTLINE, size=42, color=Colors.DANGER_DARKER),
                            ft.Text("تعذر تحميل شاشة الفواتير", size=18, weight=ft.FontWeight.BOLD),
                            ft.Text(
                                "تم منع انهيار الواجهة. أعد المحاولة، وإذا تكرر الخطأ فاحتفظ بالتفاصيل التالية.",
                                size=12,
                                color=Colors.TEXT_SECONDARY,
                                text_align=ft.TextAlign.CENTER,
                            ),
                            ft.Text(message, size=11, color=Colors.DANGER_DARKER, selectable=True),
                            ft.FilledButton("إعادة المحاولة", icon=ft.Icons.REFRESH, on_click=lambda _: self.show_center()),
                        ],
                        spacing=10,
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    padding=20,
                    border=ft.border.all(1, Colors.DANGER_BORDER),
                    border_radius=14,
                    bgcolor=Colors.DANGER_BG,
                ),
            ],
            spacing=12,
            scroll=ft.ScrollMode.AUTO,
        )
        self.page.update()

    def _can_delete(self) -> bool:
        session = self.ctx.auth.current()
        return bool(session and session.can("delete_invoices"))

    def _can_invoice_kind(self, invoice_type: str | None) -> bool:
        session = self.ctx.auth.current()
        if not session:
            return False
        key = "invoices_purchases" if (invoice_type or "sale") == "purchase" else "invoices_sales"
        return session.can(key)

    def _deny_invoice_kind(self, invoice_type: str | None) -> bool:
        if self._can_invoice_kind(invoice_type):
            return False
        self.notify(
            "لا تملك صلاحية إنشاء أو تعديل هذا النوع من الفواتير", kind="warning"
        )
        return True

    def _bottom_sheet(self, *, icon: str, icon_color: str, icon_bg: str, title: str, subtitle: str, body: ft.Control) -> ft.BottomSheet:
        # Same modal shell used by SecurityCenter/LoginGate (drag handle,
        # rounded top corners, icon bubble + title/subtitle, LG shadow) --
        # kept identical so every "more options" surface in the app looks
        # like one system instead of a mix of AlertDialogs and sheets.
        sheet, sheet_w = sheets.new_desktop_sheet(self.page)
        sheet_h = sheets.sheet_height(self.page, sheets.DETAIL_HEIGHT_RATIO, min_height=420, max_height=700)

        def close(_=None):
            self.page.close(sheet)

        sheet.content = detail_sheet_content(
            title=title,
            subtitle=subtitle,
            icon=icon,
            icon_color=icon_color,
            icon_bg=icon_bg,
            on_close=close,
            sections=[body],
            width=sheet_w,
            height=sheet_h,
        )
        self.page.open(sheet)
        return sheet

    def _sheet_action(self, *, icon: str, icon_color: str, icon_bg: str, label: str, sublabel: str, on_click) -> ft.Container:
        return ft.Container(
            ft.Row(
                [
                    ft.Container(ft.Icon(icon, color=icon_color, size=20), width=40, height=40, alignment=ft.alignment.center, bgcolor=icon_bg, border_radius=12),
                    ft.Column([ft.Text(label, size=14, weight=ft.FontWeight.W_600), ft.Text(sublabel, size=11, color=Colors.TEXT_SECONDARY)], spacing=1, expand=True),
                    ft.Icon(ft.Icons.CHEVRON_LEFT_ROUNDED, size=18, color=Colors.TEXT_FAINT),
                ],
                spacing=10,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.padding.symmetric(horizontal=10, vertical=10),
            border_radius=12,
            ink=True,
            on_click=on_click,
        )

    def _invoice_more_dialog(self, invoice: dict) -> None:
        invoice_id = int(invoice["id"])
        sale = invoice.get("type") == "sale"
        party = invoice.get("party_name") or "نقدي"

        def close(_=None):
            self.page.close(sheet)

        async def do_print(_):
            close()
            # Same fix as the detail-sheet -> editor-sheet transition in
            # items_view.py: closing this BottomSheet and immediately
            # triggering more overlay activity (notify()'s SnackBar, here)
            # in the same synchronous tick races Flutter's dismiss
            # animation, so the SnackBar can silently never render. A short
            # yield lets the close animation finish first.
            await asyncio.sleep(0.1)
            self._print_handler(invoice_id)(None)

        async def do_pdf(_):
            close()
            await asyncio.sleep(0.1)
            self._pdf_handler(invoice_id)(None)

        def do_delete(_):
            close()
            self.confirm_delete(invoice_id)

        body_actions = [
            self._sheet_action(icon=ft.Icons.PRINT_OUTLINED, icon_color=Colors.PRIMARY, icon_bg=Colors.PRIMARY_BG, label="طباعة", sublabel="طباعة الفاتورة مباشرة", on_click=do_print),
            self._sheet_action(icon=ft.Icons.DESCRIPTION_OUTLINED, icon_color=Colors.PRIMARY, icon_bg=Colors.PRIMARY_BG, label="مشاركة PDF", sublabel="تصدير الفاتورة كملف PDF", on_click=do_pdf),
        ]
        if self._can_delete():
            body_actions.append(self._sheet_action(icon=ft.Icons.DELETE_OUTLINE, icon_color=Colors.DANGER, icon_bg=Colors.DANGER_BG, label="حذف الفاتورة", sublabel="حذف نهائي مع إعادة احتساب المخزون والأرصدة", on_click=do_delete))
        body = ft.Column(body_actions, spacing=4)
        sheet = self._bottom_sheet(
            icon=ft.Icons.RECEIPT_LONG_ROUNDED,
            icon_color=Colors.PRIMARY,
            icon_bg=Colors.PRIMARY_BG,
            title=f"فاتورة {'بيع' if sale else 'شراء'} #{self._display_invoice_number(invoice_id)}",
            subtitle=party,
            body=body,
        )

    def show_invoice_detail(self, invoice_id: int) -> None:
        """Tap-to-open quick view for an invoice card -- same role as
        items_view.show_item_detail: a read-mostly bottom sheet (totals +
        line items) with print/PDF/edit reachable from a footer, so opening
        an invoice from the list no longer requires jumping straight into
        the full editor just to look at it.
        """
        invoice = self.ctx.invoices.get_invoice(invoice_id)
        if not invoice:
            self.notify("الفاتورة غير موجودة")
            return

        sale = invoice.get("type") == "sale"
        kind = "بيع" if sale else "شراء"
        party = invoice.get("party_name") or "نقدي"
        detail_settings = currency.invoice_settings(invoice, self.ctx.settings)
        total = float(invoice.get("total") or 0)
        paid_amount = float(invoice.get("paid_amount") or 0)
        remaining = max(0.0, float(invoice.get("remaining_amount") or 0))
        status_key = invoice.get("payment_status") or ""
        status = STATUS_AR.get(status_key, status_key)
        accent = Colors.SUCCESS if sale else Colors.PURPLE
        accent_bg = Colors.SUCCESS_BG if sale else Colors.PURPLE_BG

        line_table_rows: list[dict] = []
        units_cache: dict[int, list] = {}
        try:
            components_by_line = self.ctx.invoices.invoice_line_components(invoice_id)
        except Exception:
            components_by_line = {}
        for line in invoice.get("lines") or []:
            qty = float(line.get("quantity") or 0)
            unit_price = float(line.get("unit_price") or 0)
            line_total = float(line.get("total") or 0)
            unit = line.get("unit_abbreviation") or line.get("unit_name") or ""
            name = line.get("item_name") or line.get("description") or "—"
            # Cross-unit equivalent (e.g. "≈ 6.67 صندوق" under a 10-meter
            # line): computed from the stored quantity_in_base divided by
            # each sibling unit's factor. Shown only when the item really
            # has more than one unit, so single-unit lines look exactly as
            # before. "=" marks the exact base-unit value, "≈" the rounded
            # sub-unit conversions.
            equiv_text = None
            try:
                line_item_id = int(line.get("item_id")) if line.get("item_id") is not None else None
            except (TypeError, ValueError):
                line_item_id = None
            if line_item_id is not None:
                if line_item_id not in units_cache:
                    try:
                        units_cache[line_item_id] = self.ctx.items.units(line_item_id)
                    except Exception:
                        units_cache[line_item_id] = []
                siblings = units_cache[line_item_id]
                if len(siblings) > 1:
                    try:
                        base_qty = float(line.get("quantity_in_base") or 0)
                    except (TypeError, ValueError):
                        base_qty = 0.0
                    try:
                        line_uid = int(line.get("unit_id")) if line.get("unit_id") is not None else None
                    except (TypeError, ValueError):
                        line_uid = None
                    parts = []
                    for u in siblings:
                        try:
                            uid = int(u.get("id"))
                        except (TypeError, ValueError):
                            continue
                        if uid == line_uid:
                            continue
                        try:
                            uf = float(u.get("conversion_factor") or 0)
                        except (TypeError, ValueError):
                            continue
                        if uf <= 0 or base_qty <= 0:
                            continue
                        mark = "=" if u.get("is_base") else "≈"
                        parts.append(f"{mark} {self._qty(base_qty / uf)} {u.get('name') or ''}".strip())
                    if parts:
                        equiv_text = "، ".join(parts)
            comp_text = invoice_presenter.components_summary(
                components_by_line.get(int(line.get("id") or 0)), self._qty
            )
            line_table_rows.append({
                "name": name
                + (f"  ·  يتكوّن من: {comp_text}" if comp_text else "")
                + (f"  ·  {equiv_text}" if equiv_text else ""),
                "qty": f"{self._qty(qty)} {unit}".strip(),
                "price": currency.format_amount(unit_price, detail_settings),
                "total": currency.format_amount(line_total, detail_settings),
            })

        _panel = getattr(self, "_detail", None)
        use_panel = _panel is not None and _panel.enabled

        def close(_=None):
            if use_panel:
                _panel.close()
            else:
                self.page.close(sheet)

        async def edit(_=None):
            # Same close-then-yield-then-open fix used everywhere else in
            # this file/items_view -- closing this sheet and opening the
            # editor's sheet in the same tick can race Flutter's dismiss
            # animation and leave the editor invisible.
            if not use_panel:
                close()
                await asyncio.sleep(0.1)
            self.show_editor(invoice_id)

        async def do_print(_):
            if not use_panel:
                close()
                await asyncio.sleep(0.1)
            self._print_handler(invoice_id)(None)

        async def do_pdf(_):
            if not use_panel:
                close()
                await asyncio.sleep(0.1)
            self._pdf_handler(invoice_id)(None)

        async def do_pay(_=None):
            # Same close-then-yield-then-open dance as _invoice_more_dialog:
            # firing another overlay in the same tick as this sheet's close
            # races Flutter's dismiss animation.
            if not use_panel:
                close()
                await asyncio.sleep(0.1)
            self.show_payment_dialog(invoice_id)

        async def do_delete(_=None):
            if not use_panel:
                close()
                await asyncio.sleep(0.1)
            self.confirm_delete(invoice_id)

        can_pay = remaining > 1e-9 and bool(invoice.get("customer_id") if sale else invoice.get("supplier_id"))

        export_row = []
        if self.native_files is not None:
            export_row = [
                ft.OutlinedButton("طباعة", icon=ft.Icons.PRINT_OUTLINED, on_click=do_print, expand=True),
                ft.OutlinedButton("PDF", icon=ft.Icons.DESCRIPTION_OUTLINED, on_click=do_pdf, expand=True),
            ]

        summary = ft.Row(
            [
                amount_chip(currency.format_amount(total, detail_settings), role="primary", label="الإجمالي", size=16, icon=ft.Icons.RECEIPT_LONG_OUTLINED, expand=True, padding=10),
                amount_chip(currency.format_amount(paid_amount, detail_settings), role="success", label="المدفوع", size=16, icon=ft.Icons.CHECK_CIRCLE_OUTLINE, expand=True, padding=10),
                amount_chip(currency.format_amount(remaining, self.ctx.settings), role="due" if remaining > 1e-9 else "success", label="المتبقي", size=16, icon=ft.Icons.SCHEDULE, expand=True, padding=10),
            ],
            spacing=8, wrap=False,
        )
        info_rows = [
            ("النوع", kind),
            ("الطرف", party),
            ("التاريخ", str(invoice.get("invoice_date") or "—")),
            ("الحالة", status),
            ("الإجمالي", currency.format_amount(total, detail_settings)),
            ("المدفوع", currency.format_amount(paid_amount, detail_settings)),
            ("المتبقي", currency.format_amount(remaining, self.ctx.settings)),
            ("مرجع", str(invoice.get("reference") or "—")),
        ]
        sections = [
            detail_section("معلومات الفاتورة", detail_kv(info_rows)),
            detail_section(
                "الأصناف",
                detail_table(
                    [
                        GridColumn("name", "المادة", width=260),
                        GridColumn("qty", "الكمية", width=110, align="end", kind="number"),
                        GridColumn("price", "السعر", width=120, align="end", kind="money"),
                        GridColumn("total", "الإجمالي", width=130, align="end", kind="money"),
                    ],
                    line_table_rows or [{"name": "لا توجد أسطر", "qty": "", "price": "", "total": ""}],
                    height=250,
                ),
            )
        ]
        actions: list[ft.Control] = []
        actions.extend(export_row)
        if can_pay:
            # The invoice table has no swipe gesture, so payment lives here
            # (and nowhere else) for outstanding invoices with a known party.
            actions.append(ft.FilledButton("تسجيل دفعة", icon=ft.Icons.PAYMENTS_OUTLINED, on_click=do_pay, expand=True))
        actions.append(ft.OutlinedButton("تعديل", icon=ft.Icons.EDIT_OUTLINED, on_click=edit, expand=True))
        actions.append(ft.FilledButton("إغلاق", on_click=close, expand=True))
        if self._can_delete():
            actions.append(ft.TextButton("حذف الفاتورة", icon=ft.Icons.DELETE_OUTLINE, on_click=do_delete))

        sheet, sheet_w = sheets.new_desktop_sheet(self.page)
        sheet_h = sheets.sheet_height(self.page, sheets.DETAIL_HEIGHT_RATIO, min_height=420, max_height=700)
        panel_w, panel_h = _panel.size() if use_panel else (sheet_w, sheet_h)
        _content = detail_sheet_content(
            title=f"فاتورة {kind} #{self._display_invoice_number(invoice_id)}",
            subtitle=f"{party} • {invoice.get('invoice_date') or '—'}",
            icon=ft.Icons.TRENDING_UP if sale else ft.Icons.TRENDING_DOWN,
            icon_color=accent,
            icon_bg=accent_bg,
            on_close=close,
            summary=summary,
            sections=sections,
            actions=actions,
            tabs=dv.tabs(self.ctx.settings),
            width=panel_w,
            height=panel_h,
        )
        if use_panel:
            _panel.open(_content)
        else:
            sheet.content = _content
            self.page.open(sheet)

    def _open_create_party_dialog(self, is_sale: bool, on_created) -> None:
        """Quick-create a customer/supplier from an invoice sheet.

        Mirrors the POS payment sheet's "+" button: a small name/phone form
        that creates the party and hands its id back to the caller to select.
        """
        repo = self.ctx.customers if is_sale else self.ctx.suppliers
        title = "عميل جديد" if is_sale else "مورد جديد"
        name_field = SelectAllTextField(label="الاسم *", autofocus=True)
        phone_field = SelectAllTextField(label="الهاتف (اختياري)", keyboard_type=ft.KeyboardType.PHONE)
        sheet = new_form_sheet()

        def close(_=None):
            self.page.close(sheet)

        def save(_=None):
            name = (name_field.value or "").strip()
            if not name:
                self.notify("الاسم مطلوب", kind="error")
                return
            try:
                party_id = int(repo.create(name, (phone_field.value or "").strip()))
            except Exception as exc:
                self.notify(str(exc), kind="error")
                return
            close()
            self.notify(f"تمت إضافة {'العميل' if is_sale else 'المورد'}", sound_kind="save")
            if on_created:
                on_created(party_id)

        render_form_sheet(self.page, sheet, title=title, fields=[name_field, phone_field], on_close=close, on_save=save)
        self.page.open(sheet)

    def show_center(self, initial_type: str | None = None, *, locked: bool = False) -> None:
        """Reference-style invoice browser: the same table language as the
        materials screen (round clipped grid, centred cells, tinted pinned
        header, zebra rows), with chip filters, KPI cards and the overdue
        alert kept on top of it.

        ``locked`` is used by the dedicated Sales/Purchases tabs: the list is
        pinned to one type, its type chips disappear, and the title/KPIs match
        that surface. Internal refreshes (``show_center()``) keep the mode.
        """
        if locked:
            self._list_mode = initial_type if initial_type in ("sale", "purchase") else None
        elif initial_type in ("sale", "purchase"):
            self._list_mode = None
        mode = self._list_mode
        session = self.ctx.auth.current()
        can_sales = bool(session and session.can("invoices_sales"))
        can_purchases = bool(session and session.can("invoices_purchases"))
        if mode == "sale" and not can_sales:
            mode = self._list_mode = None
        if mode == "purchase" and not can_purchases:
            mode = self._list_mode = None
        if initial_type not in ("sale", "purchase"):
            initial_type = "all"
        if mode:
            initial_type = mode
        if not mode and initial_type == "all" and can_sales != can_purchases:
            initial_type = "sale" if can_sales else "purchase"
        if self.on_title_change:
            if mode == "sale":
                self.on_title_change("المبيعات", "فواتير البيع وحالات السداد")
            elif mode == "purchase":
                self.on_title_change("المشتريات", "فواتير الشراء وحالات السداد")
            else:
                self.on_title_change("الفواتير", "المبيعات والمشتريات وحالات السداد")
        try:
            # Server-side paging: load the first page now and fetch more on
            # demand, so a 300k-invoice database is fully reachable instead of
            # being hard-capped at 250 rows. KPIs/totals come from SQL
            # aggregates over the whole table, not this page.
            list_state = {"page": 250, "offset": 0, "done": False}
            search = ExpandingSearchField(
                label="بحث في الفواتير",
                hint_text="رقم الفاتورة، العميل، المورد أو المرجع",
                prefix_icon=ft.Icons.SEARCH,
                border_radius=16,
                on_focus=lambda e: invoice_grid.disarm(),
                collapsed_width=200,
                expanded_width=360,
            )
            cards = ft.Container(expand=True)
            filters = {"type": initial_type, "status": "all", "opening": "all"}

            def _server_type() -> str | None:
                """Invoice type pushed to SQL, so a dedicated tab (or a type
                chip) pages that type only -- otherwise the first 250 rows of a
                mixed 300k database could contain no purchases at all."""
                if mode in ("sale", "purchase"):
                    return mode
                value = filters.get("type")
                if value == "opening":
                    return "purchase"
                return value if value in ("sale", "purchase") else None

            invoices = self.ctx.invoices.list_invoices(
                invoice_type=_server_type(), limit=list_state["page"], offset=0
            )
            list_state["offset"] = len(invoices)
            list_state["done"] = len(invoices) < list_state["page"]
            # Same reasoning as the items screen: build only a page of cards
            # at a time instead of all (up to 250) on every keystroke.
            render_limit = {"n": 100}
            type_row = ft.Row(spacing=6, wrap=True)
            status_row = ft.Row(spacing=6, wrap=True)

            try:
                totals = self.ctx.invoices.invoice_totals(invoice_type=_server_type())
            except Exception:
                totals = {}
            outstanding = float(totals.get("remaining_sum") or 0)
            open_count = int(totals.get("open_count") or 0)
            sales_total = float(totals.get("sales_sum") or 0)
            purchases_total = float(totals.get("purchases_sum") or 0)
            profits_total = float(totals.get("profit_sum") or 0)
            total_invoices_count = int(totals.get("count") or 0)

            def _kpi_display(base_usd: float, syp_value: float) -> str:
                return invoice_presenter.invoice_kpi_money(
                    base_usd, syp_value, self.ctx.settings, masked=privacy.hidden(self.ctx)
                )

            _sales_disp = _kpi_display(sales_total, float(totals.get("sales_sum_syp") or 0))
            _purch_disp = _kpi_display(purchases_total, float(totals.get("purchases_sum_syp") or 0))
            _profit_disp = _kpi_display(profits_total, float(totals.get("profit_sum_syp") or 0))
            _outstanding_disp = _kpi_display(outstanding, float(totals.get("remaining_sum_syp") or 0))

            def days_since(invoice_date_str) -> int | None:
                if not invoice_date_str:
                    return None
                try:
                    return (date.today() - date.fromisoformat(str(invoice_date_str)[:10])).days
                except Exception:
                    return None

            overdue_threshold = invoice_settings.overdue_days(self.ctx.settings)
            overdue_invoices = [
                i for i in invoices
                if i.get("payment_status") != "paid"
                and (days_since(i.get("invoice_date")) or 0) > overdue_threshold
            ]
            overdue_total = sum(max(0.0, float(i.get("remaining_amount") or 0)) for i in overdue_invoices)

            def matches(inv: dict) -> bool:
                query = (search.value or "").strip().lower()
                ftype = filters["type"]
                if ftype == "opening":
                    if not _is_opening_invoice(inv):
                        return False
                elif ftype != "all":
                    if inv.get("type") != ftype:
                        return False
                # On the Purchases screen, opening-stock «أول المدة» invoices are
                # part of the purchase history; the sub-filter can hide/show them.
                opening_mode = filters.get("opening", "all")
                if opening_mode == "opening_only" and not _is_opening_invoice(inv):
                    return False
                if opening_mode == "purchase_only" and _is_opening_invoice(inv):
                    return False
                if filters["status"] == "outstanding":
                    if inv.get("payment_status") not in {"unpaid", "partial"}:
                        return False
                elif filters["status"] != "all" and inv.get("payment_status") != filters["status"]:
                    return False
                if not query:
                    return True
                haystack = " ".join(
                    [
                        str(inv.get("id") or ""),
                        self._display_invoice_number(int(inv.get("id") or 0)),
                        str(inv.get("party_name") or "نقدي"),
                        str(inv.get("reference") or ""),
                        str(inv.get("invoice_date") or ""),
                    ]
                ).lower()
                return query in haystack

            def _grid_formatter(col, value, row):
                if col.key == "id":
                    return f"#{self._display_invoice_number(int(row.get('id') or 0))}"
                if col.key == "type":
                    if _is_opening_invoice(row):
                        return ("أول مدة", Colors.PRIMARY_DARK, Colors.PRIMARY_BG)
                    if row.get("type") == "sale":
                        return ("بيع", Colors.SUCCESS_DARKER, Colors.SUCCESS_BG)
                    return ("شراء", Colors.PURPLE, Colors.PURPLE_BG)
                if col.key == "party_name":
                    return str(value or "نقدي")
                if col.key == "payment_status":
                    status_key = str(row.get("payment_status") or "")
                    label = STATUS_AR.get(status_key, status_key)
                    remaining = max(0.0, float(row.get("remaining_amount") or 0))
                    days = days_since(row.get("invoice_date")) if remaining > 1e-9 else None
                    if days is not None and days > overdue_threshold:
                        return (f"{label} • متأخرة {days}ي", Colors.DANGER_DARKER, Colors.DANGER_BG)
                    if status_key == "paid":
                        return (label, Colors.SUCCESS_DARKER, Colors.SUCCESS_BG)
                    if status_key == "partial":
                        return (label, Colors.ORANGE_DARK, Colors.WARNING_BG_ALT)
                    return (label, Colors.DANGER_DARKER, Colors.DANGER_BG)
                if col.key == "profit_amount" and privacy.hidden(self.ctx):
                    # Safe mode hides costs/profits everywhere, including this
                    # list's profit column (revenue columns stay visible).
                    return privacy.MASK_TEXT
                if col.kind == "money":
                    # The remaining is a *live* USD debt, so it is shown at
                    # today's rate and revalues when the rate changes; the
                    # total/paid keep the invoice's own snapshot.
                    if col.key == "remaining_amount":
                        return self.money(value)
                    return self._row_money(value, row)
                return None

            grid_sort = {"key": None, "dir": None}
            density_state = {"compact": self.ctx.settings.get("ui.invoices_density", "comfortable") == "compact"}
            selected_state = {"rows": []}
            grid_height = max(300, min(560, int((self.page.height or 760) * 0.52)))
            export_state = {"rows": []}
            profit_column = GridColumn(
                "profit_amount", "الربح", width=110, align="end", kind="money",
                color_role="signed",
                tooltip="الإجمالي − تكلفة البضاعة المباعة (COGS)",
            )
            if mode == "sale":
                _base_cols = list(INVOICE_GRID_COLUMNS)
                _profit_at = next(
                    (i for i, c in enumerate(_base_cols) if c.key == "payment_status"),
                    len(_base_cols),
                )
                invoice_columns = _base_cols[:_profit_at] + [profit_column] + _base_cols[_profit_at:]
            else:
                invoice_columns = list(INVOICE_GRID_COLUMNS)
            invoice_visibility = ColumnVisibility(
                columns=invoice_columns,
                settings=self.ctx.settings,
                preference_key="ui.invoices_hidden_columns",
                auto_hidden={"invoice_date"} if (self.page.width or 1200) < 720 else set(),
                on_change=lambda: (
                    invoice_grid.set_hidden_keys(invoice_visibility.hidden_keys),
                    self.page.update(),
                ),
            )
            columns_button = invoice_visibility.button()

            async def export_csv(_=None) -> None:
                rows = export_state["rows"]
                if not rows:
                    self.notify("لا توجد بيانات للتصدير", kind="warning")
                    return
                if self.native_files is None:
                    self.notify("تصدير الملفات غير مهيأ في هذا البناء", kind="error")
                    return
                try:
                    path = Path(tempfile.gettempdir()) / f"nano_invoices_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
                    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                        writer = _csv.writer(fh)
                        writer.writerow(["الفاتورة", "النوع", "الطرف", "التاريخ", "الإجمالي", "المدفوع", "المتبقي", "الحالة", "المرجع"])
                        for inv in rows:
                            writer.writerow([
                                self._display_invoice_number(int(inv.get("id") or 0)),
                                "بيع" if inv.get("type") == "sale" else "شراء",
                                inv.get("party_name") or "نقدي",
                                inv.get("invoice_date") or "",
                                inv.get("total") or 0,
                                inv.get("paid_amount") or 0,
                                max(0.0, float(inv.get("remaining_amount") or 0)),
                                STATUS_AR.get(str(inv.get("payment_status") or ""), inv.get("payment_status") or ""),
                                inv.get("reference") or "",
                            ])
                    await self.native_files.share_file(str(path), mime_type="text/csv", subject="تصدير الفواتير")
                    self.notify("تم تجهيز ملف CSV (بترميز يفتح في Excel العربي)")
                except Exception as exc:
                    self.notify(str(exc), kind="error")

            export_button = ft.IconButton(
                icon=ft.Icons.FILE_DOWNLOAD_OUTLINED,
                tooltip="تصدير CSV للعرض الحالي",
                on_click=export_csv,
            )

            def focus_search() -> None:
                invoice_grid.disarm()
                try:
                    search.focus()
                except Exception:
                    pass

            def invoice_is_overdue(row: dict) -> bool:
                remaining = max(0.0, float(row.get("remaining_amount") or 0))
                days = days_since(row.get("invoice_date"))
                return remaining > 1e-9 and days is not None and days > overdue_threshold

            def invoice_row_bg(row: dict) -> str | None:
                return Colors.DANGER_BG if invoice_is_overdue(row) else None

            def invoice_group(row: dict) -> str | None:
                if grid_sort["key"]:
                    return None
                if invoice_is_overdue(row):
                    return "متأخرة السداد"
                days = days_since(row.get("invoice_date"))
                if days is None:
                    return "بدون تاريخ"
                if days <= 0:
                    return "اليوم"
                if days == 1:
                    return "أمس"
                if days <= 7:
                    return "هذا الأسبوع"
                if days <= 30:
                    return "هذا الشهر"
                return "أقدم من شهر"

            def detail_chip(icon, label: str, value: str) -> ft.Control:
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

            def invoice_expand_panel(row: dict) -> ft.Control:
                chips = [
                    detail_chip(ft.Icons.TAG_OUTLINED, "المرجع", str(row.get("reference") or "—")),
                    detail_chip(
                        ft.Icons.PAYMENTS_OUTLINED, "مدفوع",
                        f"{self._row_money(row.get('paid_amount'), row)} من {self._row_money(row.get('total'), row)}",
                    ),
                ]
                notes = str(row.get("notes") or "").strip()
                if notes:
                    chips.append(detail_chip(ft.Icons.NOTES_OUTLINED, "ملاحظات", notes[:80]))
                return ft.Row(chips, spacing=8, wrap=True)

            def duplicate_invoice(invoice_id: int) -> None:
                src = self.ctx.invoices.get_invoice(invoice_id)
                if not src:
                    return
                lines = [
                    {"item_id": ln.get("item_id"), "quantity": ln.get("quantity"), "unit_price": ln.get("unit_price")}
                    for ln in (src.get("lines") or [])
                    if ln.get("item_id")
                ]
                skipped = len(src.get("lines") or []) - len(lines)
                party = src.get("customer_id") if src.get("type") == "sale" else src.get("supplier_id")
                self.show_editor(None, src.get("type"), prefill_lines=lines, party_id=party)
                if skipped:
                    self.notify(f"تم تجاهل {skipped} بند بلا مادة أثناء التكرار", kind="warning")

            def apply_grid_sort(key: str | None, direction: str | None) -> None:
                grid_sort["key"], grid_sort["dir"] = key, direction
                render_limit["n"] = 100
                refresh_cards()

            def row_menu(row: dict) -> list:
                invoice_id = int(row.get("id") or 0)
                remaining = max(0.0, float(row.get("remaining_amount") or 0))

                def after_menu_closes(callback):
                    async def open_action():
                        await asyncio.sleep(0.12)
                        callback(None)

                    self.page.run_task(open_action)

                items: list = [
                    ("فتح", ft.Icons.OPEN_IN_NEW_ROUNDED, lambda i=invoice_id: self.show_invoice_detail(i)),
                    ("تعديل", ft.Icons.EDIT_OUTLINED, lambda i=invoice_id: self.show_editor(i)),
                    ("تكرار كفاتورة جديدة", ft.Icons.CONTENT_COPY_OUTLINED, lambda i=invoice_id: duplicate_invoice(i)),
                ]
                if remaining > 1e-9:
                    items.append(("تسجيل دفعة", ft.Icons.PAYMENTS_OUTLINED, lambda i=invoice_id: self.show_payment_dialog(i)))
                items.extend([
                    ("طباعة", ft.Icons.PRINT_OUTLINED, lambda i=invoice_id: after_menu_closes(self._print_handler(i))),
                    ("مشاركة PDF", ft.Icons.PICTURE_AS_PDF, lambda i=invoice_id: after_menu_closes(self._pdf_handler(i))),
                ])
                if str(row.get("type")) == "sale":
                    def _send_new(i=invoice_id) -> None:
                        try:
                            sent = self.ctx.section_print.send_new_invoice(int(i))
                        except Exception as exc:
                            self.notify(str(exc), kind="error")
                            return
                        if sent:
                            self.notify(f"تم إرسال {sent} تذكرة للبنود الجديدة", sound_kind="success")
                        else:
                            self.notify("لا توجد بنود جديدة للإرسال", kind="warning")

                    def _resend_all(i=invoice_id) -> None:
                        try:
                            sent = self.ctx.section_print.reprint_invoice(int(i))
                        except Exception as exc:
                            self.notify(str(exc), kind="error")
                            return
                        if sent:
                            self.notify(f"تمت إعادة إرسال تذاكر {sent} قسم", sound_kind="success")
                        else:
                            self.notify("لا توجد أقسام/طابعات مُعدّة لهذه الفاتورة", kind="warning")

                    items.append(("إرسال البنود الجديدة للمطبخ", ft.Icons.SEND, _send_new))
                    items.append(("إعادة إرسال كل التذاكر", ft.Icons.PRINT_OUTLINED, _resend_all))
                    if restaurant_settings.allow_cancel(self.ctx.settings):
                        items.append((
                            "إلغاء الطلب (إلغاء المطبخ)",
                            ft.Icons.CANCEL_OUTLINED,
                            lambda i=invoice_id: self.confirm_cancel_order(i),
                        ))

                if remaining > 1e-9 and str(row.get("type")) == "sale":
                    def _merge_open_order(i=invoice_id) -> None:
                        others = [o for o in self.ctx.invoices.open_sale_orders() if int(o["id"]) != int(i)]
                        if not others:
                            self.notify("لا يوجد طلب مفتوح آخر للدمج", kind="warning")
                            return
                        dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)
                        pick = SearchSelect(
                            label="الطلب المفتوح الذي سيُدمج في هذا الطلب",
                            choices=[
                                (str(o["id"]), str(o.get("reference") or f"طلب #{o['id']}"))
                                for o in others
                            ],
                            allow_clear=False,
                        )

                        def _confirm(_=None) -> None:
                            if not pick.value:
                                return
                            try:
                                self.ctx.invoices.merge_sale_orders(int(i), [int(pick.value)])
                            except Exception as exc:
                                self.notify(str(exc), kind="error")
                                return
                            self.page.close(dialog)

                            async def _after():
                                await asyncio.sleep(0.12)
                                self.show_center()
                                self.notify("تم دمج الطلب", sound_kind="success")

                            try:
                                self.page.run_task(_after)
                            except Exception:
                                pass

                        dialog.title = ft.Text("دمج طلب مفتوح")
                        dialog.content = ft.Column([pick], spacing=8, tight=True, width=380)
                        dialog.actions = [
                            ft.TextButton("إلغاء", on_click=lambda _=None: self.page.close(dialog)),
                            ft.FilledButton("دمج", on_click=_confirm),
                        ]
                        self.page.open(dialog)

                    def _split_open_order(i=invoice_id) -> None:
                        invoice = self.ctx.invoices.get_invoice(int(i)) or {}
                        order_lines = invoice.get("lines") or []
                        if len(order_lines) < 2:
                            self.notify("يحتاج الطلب بندين على الأقل للتقسيم", kind="warning")
                            return
                        dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)
                        boxes: list[tuple[int, ft.Checkbox]] = []
                        for index, line in enumerate(order_lines):
                            boxes.append((index, ft.Checkbox(
                                label=f"{float(line.get('quantity') or 0):g} × {line.get('item_name') or line.get('description') or ''}",
                                value=False,
                            )))

                        def _confirm(_=None) -> None:
                            chosen = [index for index, box in boxes if box.value]
                            if not chosen:
                                self.notify("حدّد بندًا واحدًا على الأقل", kind="warning")
                                return
                            try:
                                self.ctx.invoices.split_sale_order(int(i), chosen)
                            except Exception as exc:
                                self.notify(str(exc), kind="error")
                                return
                            self.page.close(dialog)

                            async def _after():
                                await asyncio.sleep(0.12)
                                self.show_center()
                                self.notify("تم تقسيم الطلب", sound_kind="success")

                            try:
                                self.page.run_task(_after)
                            except Exception:
                                pass

                        dialog.title = ft.Text("تقسيم الطلب إلى طلب جديد")
                        dialog.content = ft.Column(
                            [
                                ft.Text("حدّد البنود التي ستُنقل إلى طلب جديد:", size=11, color=Colors.TEXT_SECONDARY),
                                *[box for _index, box in boxes],
                            ],
                            spacing=6, tight=True, width=420, scroll=ft.ScrollMode.AUTO,
                        )
                        dialog.actions = [
                            ft.TextButton("إلغاء", on_click=lambda _=None: self.page.close(dialog)),
                            ft.FilledButton("تقسيم", on_click=_confirm),
                        ]
                        self.page.open(dialog)

                    items.append(("دمج طلب مفتوح في هذا الطلب", ft.Icons.CALL_MERGE, _merge_open_order))
                    items.append(("تقسيم الطلب", ft.Icons.CALL_SPLIT, _split_open_order))
                if self._can_delete():
                    items.extend([
                        None,
                        ("حذف", ft.Icons.DELETE_OUTLINE, lambda i=invoice_id: self.confirm_delete(i)),
                    ])
                return items

            def render_bulk_bar(rows: list[dict]) -> None:
                selected_state["rows"] = list(rows)
                if not rows:
                    bulk_bar.visible = False
                    bulk_bar.content = None
                else:
                    bulk_bar.content = toolbar_row(self.page,
                        [
                            ft.Icon(ft.Icons.CHECK_BOX, size=16, color=Colors.PRIMARY),
                            ft.Text(f"تم تحديد {len(rows)}", size=12, weight=ft.FontWeight.W_600, color=Colors.PRIMARY_DARK),
                            danger_button("حذف المحدد", icon=ft.Icons.DELETE_OUTLINE, on_click=confirm_bulk_delete, size="md"),
                            ft.TextButton("إلغاء التحديد", on_click=lambda _: invoice_grid.clear_selection()),
                        ],
                        spacing=8, wrap=True, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    )
                    bulk_bar.visible = True
                try:
                    bulk_bar.update()
                except Exception:
                    pass

            def confirm_bulk_delete(_=None) -> None:
                if not self._can_delete():
                    self.notify("لا تملك صلاحية حذف الفواتير", kind="warning")
                    return
                rows = list(selected_state["rows"])
                if not rows:
                    return
                dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER, title=ft.Text("تأكيد حذف الفواتير"))

                def yes(_ev=None) -> None:
                    self.page.close(dialog)

                    async def _after():
                        await asyncio.sleep(0.12)
                        deleted = 0
                        failures = 0
                        for row in rows:
                            try:
                                self.ctx.invoices.delete_invoice(int(row.get("id") or 0))
                                deleted += 1
                            except Exception:
                                failures += 1
                        self.show_center()
                        if failures:
                            self.notify(f"حُذفت {deleted} فاتورة، وتعذّر حذف {failures}", kind="warning")
                        else:
                            self.notify(f"حُذفت {deleted} فاتورة", sound_kind="success")

                    try:
                        self.page.run_task(_after)
                    except Exception:
                        pass

                def no(_ev=None) -> None:
                    self.page.close(dialog)

                dialog.content = ft.Text(
                    f"سيتم حذف {len(rows)} فاتورة محددة نهائيًا. سيُعاد احتساب الحسابات والمخزون تلقائيًا."
                )
                dialog.actions = [
                    ft.TextButton("إلغاء", on_click=no),
                    danger_button("حذف", on_click=yes),
                ]
                self.page.open(dialog)

            def toggle_density(_=None) -> None:
                compact = not density_state["compact"]
                density_state["compact"] = compact
                invoice_grid.set_row_height(36 if compact else 48)
                density_button.icon = ft.Icons.DENSITY_SMALL if compact else ft.Icons.DENSITY_MEDIUM
                density_button.tooltip = "عرض مريح" if compact else "عرض مضغوط"
                self.ctx.settings.set("ui.invoices_density", "compact" if compact else "comfortable")
                self.page.update()

            density_button = ft.IconButton(
                icon=ft.Icons.DENSITY_SMALL if density_state["compact"] else ft.Icons.DENSITY_MEDIUM,
                tooltip="عرض مريح" if density_state["compact"] else "عرض مضغوط",
                on_click=toggle_density,
            )
            bulk_bar = ft.Container(visible=False)

            # Same table language as the materials screen: round clipped
            # card, tinted pinned header, zebra rows, centred cells. Rows are
            # display-only on purpose -- an invoice is a financial record, so
            # nothing is edited in place; the row's open icon (or a row tap)
            # leads to the detail sheet, which carries payment/print/PDF/
            # edit/delete. The bounded viewport keeps the header pinned even
            # though the invoice screen itself scrolls as one page.
            # Infinite scroll: the grid asks for more when the user reaches the
            # bottom; the current refresh pass publishes its ``load_more`` here.
            scroll_gate = {"fn": None, "t": 0.0}

            def _scroll_load_more() -> None:
                fn = scroll_gate["fn"]
                if fn is None:
                    return
                now = time.monotonic()
                if now - scroll_gate["t"] < 0.35:
                    return
                scroll_gate["t"] = now
                try:
                    fn()
                except Exception:
                    pass

            invoice_grid = DataGrid(
                columns=invoice_columns,
                rows=[],
                page=self.page,
                row_height=36 if density_state["compact"] else 48,
                viewport_height=grid_height,
                hidden_keys=invoice_visibility.hidden_keys,
                on_row_activate=lambda row: self.show_invoice_detail(int(row.get("id") or 0)),
                on_sort=apply_grid_sort,
                selectable=True,
                on_selection_change=render_bulk_bar,
                on_row_menu=row_menu,
                row_bg=invoice_row_bg,
                group_by=invoice_group,
                on_row_expand=(invoice_expand_panel if dv.row_expand(self.ctx.settings) else None),
                on_search_shortcut=focus_search,
                on_new_shortcut=lambda: self.show_editor(None, "sale"),
                on_load_more=_scroll_load_more,
                formatter=_grid_formatter,
                boxed=True,
                center_cells=True,
                activate_tooltip="فتح الفاتورة",
                empty_text="لا توجد فواتير",
            )
            grid_more = ft.Container(visible=False)
            desktop_list = ft.Column(
                [bulk_bar, ft.Container(invoice_grid, expand=True), grid_more],
                spacing=8, expand=True,
            )

            def _matched_display(rows, value_of) -> str:
                return invoice_presenter.matched_display(rows, value_of, self.ctx.settings)

            def refresh_cards(_=None):
                matched = [inv for inv in invoices if matches(inv)]
                if grid_sort["key"]:
                    sort_key = grid_sort["key"]
                    reverse = grid_sort["dir"] == "desc"

                    def sort_value(inv):
                        if sort_key in ("id", "total", "remaining_amount"):
                            try:
                                return float(inv.get(sort_key) or 0)
                            except (TypeError, ValueError):
                                return 0.0
                        return str(inv.get(sort_key) or "")

                    matched.sort(key=sort_value, reverse=reverse)
                else:
                    # Default view: overdue invoices pinned first, the rest
                    # stay in the service's date-descending order, and the
                    # group banners narrate "متأخرة السداد / اليوم / أمس…".
                    matched.sort(key=lambda inv: 0 if invoice_is_overdue(inv) else 1)
                export_state["rows"] = matched
                invoice_grid.set_hidden_keys(invoice_visibility.hidden_keys)
                def load_more(_=None) -> None:
                    # One stable action: reveal the next batch, and pull the
                    # next server page as soon as the loaded set runs out, so a
                    # 300k database is reachable. Triggered by scrolling to the
                    # bottom (no button).
                    if list_state["done"] and len(matched) <= render_limit["n"]:
                        return
                    render_limit["n"] += 100
                    if len(matched) <= render_limit["n"] and not list_state["done"]:
                        fetched = self.ctx.invoices.list_invoices(
                            invoice_type=_server_type(),
                            limit=list_state["page"],
                            offset=list_state["offset"],
                        )
                        list_state["offset"] += len(fetched)
                        list_state["done"] = len(fetched) < list_state["page"]
                        if fetched:
                            invoices.extend(fetched)
                    refresh_cards()

                invoice_grid.set_group_by(None if grid_sort["key"] else invoice_group)
                shown = matched[: render_limit["n"]]
                if not shown:
                    invoice_grid.set_footer(None)
                    invoice_grid.set_rows([])
                    if not list_state["done"]:
                        # The current server page had no row of this type; keep
                        # a way to page deeper instead of dead-ending.
                        from nano_offline.components import load_more_control
                        grid_more.content = load_more_control(
                            shown=0,
                            total=(len(matched) if (filters["status"] != "all" or bool((search.value or "").strip())) else total_invoices_count),
                            on_click=load_more,
                        )
                        # Empty page but more server rows exist: keep the tiny
                        # button here (a 0-row grid can't fire scroll), and arm
                        # the scroll path too.
                        grid_more.visible = True
                        scroll_gate["fn"] = load_more
                    else:
                        grid_more.visible = False
                    if invoices:
                        cards.content = empty_state(
                            "لا توجد فواتير مطابقة",
                            icon=ft.Icons.RECEIPT_LONG_OUTLINED,
                            hint="جرّب تغيير البحث أو عوامل التصفية",
                        )
                    else:
                        cards.content = empty_state(
                            "لا توجد فواتير بعد",
                            icon=ft.Icons.RECEIPT_LONG_OUTLINED,
                            hint="أنشئ أول فاتورة بيع أو شراء",
                            action_label="بيع جديد",
                            on_action=lambda _: self.show_editor(None, "sale"),
                        )
                    self.page.update()
                    return

                invoice_grid.set_rows(shown)
                # Totals cover the whole filtered set, not just the first
                # page of 60 -- so the footer answers "how much is open in
                # what I'm looking at" without paging through 250 rows.
                _client_filtered_footer = filters["status"] != "all" or bool((search.value or "").strip())
                footer_values = {
                    "type": (f"{len(matched):,} فاتورة" if _client_filtered_footer
                             else f"{len(matched):,} / {total_invoices_count:,} فاتورة"),
                    "total": _matched_display(matched, lambda inv: float(inv.get("total") or 0)),
                    "remaining_amount": _matched_display(matched, lambda inv: max(0.0, float(inv.get("remaining_amount") or 0))),
                }
                if mode == "sale":
                    # Historical per-invoice profit, and masked in safe mode
                    # (the per-row cells already show the mask there).
                    footer_values["profit_amount"] = invoice_presenter.matched_display(
                        matched, lambda inv: float(inv.get("profit_amount") or 0),
                        self.ctx.settings, masked=privacy.hidden(self.ctx),
                    )
                invoice_grid.set_footer(footer_values)
                # Infinite scroll replaces the old "عرض المزيد" button: the grid
                # asks for the next batch when the user reaches the bottom.
                scroll_gate["fn"] = load_more
                grid_more.visible = False
                cards.content = desktop_list
                self.page.update()

            def refresh_from_search(e=None):
                render_limit["n"] = 100
                refresh_cards()

            def chip(text: str, key: str, value: str, row: ft.Row):
                active = filters[key] == value
                return ft.Container(
                    ft.Text(text, size=11, color=Colors.WHITE if active else Colors.TEXT_MUTED, weight=ft.FontWeight.BOLD if active else ft.FontWeight.W_500),
                    padding=ft.padding.symmetric(horizontal=12, vertical=8),
                    bgcolor=Colors.PRIMARY if active else Colors.WHITE,
                    border=ft.border.all(1, Colors.PRIMARY if active else Colors.BORDER),
                    border_radius=14,
                    on_click=lambda _: set_filter(key, value), ink=True,
                )

            def render_filters() -> None:
                type_controls = []
                # A dedicated Sales/Purchases tab has its type pinned, so the
                # type chips are hidden there (status chips remain).
                if mode is None:
                    if can_sales and can_purchases:
                        type_controls.append(chip("الكل", "type", "all", type_row))
                    if can_sales:
                        type_controls.append(chip("مبيعات", "type", "sale", type_row))
                    if can_purchases:
                        type_controls.append(chip("مشتريات", "type", "purchase", type_row))
                        type_controls.append(chip("أول مدة", "type", "opening", type_row))
                elif mode == "purchase":
                    # The Purchases screen already pins the type; these chips
                    # only split «مشتريات» vs the opening-stock «أول مدة».
                    type_controls.append(chip("الكل", "opening", "all", type_row))
                    type_controls.append(chip("مشتريات", "opening", "purchase_only", type_row))
                    type_controls.append(chip("أول مدة", "opening", "opening_only", type_row))
                type_row.controls = type_controls
                status_row.controls = [
                    chip("كل الحالات", "status", "all", status_row),
                    chip("المستحق", "status", "outstanding", status_row),
                    chip("غير مدفوعة", "status", "unpaid", status_row),
                    chip("جزئية", "status", "partial", status_row),
                    chip("مدفوعة", "status", "paid", status_row),
                ]

            def set_filter(key: str, value: str) -> None:
                filters[key] = value
                render_limit["n"] = 100
                if key == "type":
                    # Re-query from the server with the new type so the whole
                    # database of that type is reachable (not just the page we
                    # happened to load for the previous type).
                    fetched = self.ctx.invoices.list_invoices(
                        invoice_type=_server_type(), limit=list_state["page"], offset=0
                    )
                    invoices.clear()
                    invoices.extend(fetched)
                    list_state["offset"] = len(fetched)
                    list_state["done"] = len(fetched) < list_state["page"]
                render_filters()
                refresh_cards()

            search.on_change = refresh_from_search
            render_filters()
            refresh_cards()

            # --- Sticky header: search + filters stay put while the list
            # below scrolls, so they're never lost mid-scroll on a long
            # invoice list. ---
            type_label = ft.Text("النوع", size=10, color=Colors.TEXT_SECONDARY)
            status_label = ft.Text("حالة السداد", size=10, color=Colors.TEXT_SECONDARY)
            type_filter_row = ft.Row(
                [type_label, type_row], spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER, wrap=True,
                visible=mode is None or mode == "purchase",
            )
            status_filter_row = ft.Row([status_label, status_row], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER, wrap=True)
            # Single compact toolbar: fixed-width search, the type/status chip
            # groups, then an expand spacer and the actions. No outer wrap=True
            # (that with an expand child is an invalid Wrap+Expanded layout).
            sticky_header = ft.Container(
                toolbar_row(self.page,
                    [
                        ft.Container(search, width=280),
                        type_filter_row,
                        status_filter_row,
                        ft.Container(expand=True),
                        columns_button,
                        export_button,
                        density_button,
                    ],
                    spacing=10,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                padding=ft.padding.only(left=16, right=16, top=12, bottom=10),
                bgcolor=Colors.WHITE,
                border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
                shadow=Shadow.SM,
            )

            # --- Scrollable middle: KPI cards (collapsible), overdue alert, invoice list. ---
            if mode == "purchase":
                kpi_cards = metric_row([
                    kpi_card("إجمالي المشتريات", _purch_disp, ft.Icons.TRENDING_DOWN, Colors.PURPLE, on_tap=lambda _: set_filter("type", "purchase")),
                    kpi_card("المستحق على الموردين", _outstanding_disp, ft.Icons.SCHEDULE, Colors.ORANGE, on_tap=lambda _: set_filter("status", "outstanding")),
                    kpi_card("فواتير مفتوحة", str(open_count), ft.Icons.RECEIPT_LONG_OUTLINED, Colors.PRIMARY, on_tap=lambda _: set_filter("status", "outstanding")),
                    kpi_card("إجمالي الفواتير", f"{total_invoices_count:,}", ft.Icons.INVENTORY_2_OUTLINED, Colors.PURPLE),
                ], spacing=8, page=self.page)
            elif mode == "sale":
                kpi_cards = metric_row([
                    kpi_card("إجمالي المبيعات", _sales_disp, ft.Icons.TRENDING_UP, Colors.SUCCESS, on_tap=lambda _: set_filter("type", "sale")),
                    kpi_card("إجمالي الربح", _profit_disp, ft.Icons.SAVINGS_OUTLINED, Colors.PURPLE),
                    kpi_card("المستحق", _outstanding_disp, ft.Icons.SCHEDULE, Colors.ORANGE, on_tap=lambda _: set_filter("status", "outstanding")),
                    kpi_card("فواتير مفتوحة", str(open_count), ft.Icons.RECEIPT_LONG_OUTLINED, Colors.PRIMARY, on_tap=lambda _: set_filter("status", "outstanding")),
                    kpi_card("إجمالي الفواتير", f"{total_invoices_count:,}", ft.Icons.INVENTORY_2_OUTLINED, Colors.PURPLE),
                ], spacing=8, page=self.page)
            else:
                kpi_cards = metric_row([
                    kpi_card("إجمالي المبيعات", _sales_disp, ft.Icons.TRENDING_UP, Colors.SUCCESS, on_tap=lambda _: set_filter("type", "sale")),
                    kpi_card("المستحق", _outstanding_disp, ft.Icons.SCHEDULE, Colors.ORANGE, on_tap=lambda _: set_filter("status", "outstanding")),
                    kpi_card("فواتير مفتوحة", str(open_count), ft.Icons.RECEIPT_LONG_OUTLINED, Colors.PRIMARY, on_tap=lambda _: set_filter("status", "outstanding")),
                    kpi_card("إجمالي الفواتير", f"{total_invoices_count:,}", ft.Icons.INVENTORY_2_OUTLINED, Colors.PURPLE),
                ], spacing=8, page=self.page)
            kpi_collapsed = {
                "v": self.ctx.settings.get("ui.invoices_kpi_collapsed", "true").strip().lower()
                in ("1", "true", "yes", "on")
            }
            kpi_container = ft.Container(
                kpi_cards,
                padding=ft.padding.only(left=16, right=16, top=12),
                visible=not kpi_collapsed["v"],
            )
            kpi_toggle_icon = ft.Icon(
                ft.Icons.KEYBOARD_ARROW_DOWN_ROUNDED if kpi_collapsed["v"] else ft.Icons.KEYBOARD_ARROW_UP_ROUNDED,
                size=18,
                color=Colors.TEXT_SECONDARY,
            )
            kpi_toggle_text = ft.Text(
                "إظهار الإحصائيات" if kpi_collapsed["v"] else "إخفاء الإحصائيات",
                size=11,
                color=Colors.TEXT_SECONDARY,
            )
            def _toggle_kpis(e=None):
                kpi_collapsed["v"] = not kpi_collapsed["v"]
                kpi_container.visible = not kpi_collapsed["v"]
                self.ctx.settings.set("ui.invoices_kpi_collapsed", str(kpi_collapsed["v"]).lower())
                kpi_toggle_icon.name = ft.Icons.KEYBOARD_ARROW_DOWN_ROUNDED if kpi_collapsed["v"] else ft.Icons.KEYBOARD_ARROW_UP_ROUNDED
                kpi_toggle_text.value = "إظهار الإحصائيات" if kpi_collapsed["v"] else "إخفاء الإحصائيات"
                self.page.update()
            kpi_toggle = ft.Container(
                ft.Row([kpi_toggle_icon, kpi_toggle_text], spacing=4, alignment=ft.MainAxisAlignment.CENTER),
                padding=ft.padding.symmetric(horizontal=12, vertical=6),
                on_click=_toggle_kpis, ink=True, border_radius=10,
            )
            kpi_header = ft.Row([kpi_toggle], alignment=ft.MainAxisAlignment.CENTER)
            scroll_body = ft.Column(
                [
                    kpi_container,
                    kpi_header,
                    ft.Container(
                        ft.Row(
                            [
                                ft.Icon(ft.Icons.ERROR_OUTLINE, size=16, color=Colors.DANGER_DARKER),
                                ft.Row(
                                    [
                                        ft.Text(
                                            f"{len(overdue_invoices)} فاتورة متأخرة السداد أكثر من 30 يومًا بقيمة ",
                                            size=11, color=Colors.DANGER_DARKER,
                                        ),
                                        ft.Text(self.money(overdue_total), size=11, color=Colors.DANGER_DARKER),
                                    ],
                                    spacing=0,
                                    tight=True,
                                    expand=True,
                                ),
                            ],
                            spacing=8,
                        ),
                        padding=ft.padding.symmetric(horizontal=12, vertical=9),
                        bgcolor=Colors.DANGER_BG, border=ft.border.all(1, Colors.DANGER_BORDER), border_radius=12,
                        visible=bool(overdue_invoices),
                        margin=ft.margin.symmetric(horizontal=16),
                    ),
                    ft.Container(cards, padding=ft.padding.symmetric(horizontal=16), expand=True),
                ],
                spacing=8,
                scroll=ft.ScrollMode.AUTO,
                expand=True,
            )

            # New sale/purchase invoices are created from the shell's ribbon
            # (فاتورة بيع / فاتورة شراء); the old floating speed-dial was
            # mobile chrome.
            self._detail = DetailPanel(self.page, self.ctx.settings)
            self.content.content = self._detail.mount(
                ft.Column([sticky_header, scroll_body], spacing=0, expand=True)
            )
            self._invoice_surface = self.content.content
            self.page.update()
        except Exception as exc:
            self._show_center_error(exc)

    def show_payment_dialog(self, invoice_id: int) -> None:
        invoice = self.ctx.invoices.get_invoice(invoice_id)
        if not invoice:
            self.notify("الفاتورة غير موجودة")
            return
        remaining = max(0.0, float(invoice["remaining_amount"] or 0))
        if remaining <= 1e-9:
            self.notify("الفاتورة مسددة بالكامل")
            return

        # Keep the invoice's own currency for the field (an SYP invoice is paid
        # in pounds even if the display currency later switched to dollars),
        # but value it at TODAY'S rate: the remaining is a live USD debt, so it
        # must match the list/statement -- which show the remaining at today's
        # rate -- and can never over-allocate the invoice.
        _pay_base = currency.invoice_settings(invoice, self.ctx.settings)
        pay_settings = (
            {**_pay_base, currency.EXCHANGE_RATE_KEY: str(currency.get_exchange_rate(self.ctx.settings))}
            if isinstance(_pay_base, dict)
            else self.ctx.settings
        )
        amount = SmartAmountField(
            label=currency.amount_field_label("المبلغ", pay_settings),
            value=currency.to_input_text(remaining, pay_settings),
        )
        payment_date = SmartDateField(label="التاريخ", value=date.today().isoformat())
        reference = SelectAllTextField(label="المرجع")
        notes = SelectAllTextField(label="ملاحظات", multiline=True, min_lines=1, max_lines=3)
        sheet = new_form_sheet()

        def close(_=None):
            self.page.close(sheet)

        def save(_):
            try:
                voucher_id = self.ctx.payments.register_invoice_payment(
                    invoice_id,
                    currency.parse_display_input(amount.value, pay_settings),
                    payment_date=payment_date.value,
                    reference=reference.value,
                    notes=notes.value,
                )
                close()
                self.notify(f"تم تسجيل الدفعة بسند #{voucher_id}", sound_kind="save")
                self.show_center()
                if self.on_saved:
                    self.on_saved()
            except Exception as exc:
                self.notify(str(exc), kind="error")

        render_form_sheet(
            self.page, sheet,
            title=f"تسجيل دفعة — فاتورة #{self._display_invoice_number(invoice_id)}",
            fields=[
                ft.Row(
                    [
                        ft.Text(f"{invoice.get('party_name') or '—'} • المتبقي ", color=Colors.TEXT_SECONDARY),
                        ft.Text(currency.format_amount(remaining, pay_settings), color=Colors.TEXT_SECONDARY),
                    ],
                    spacing=0,
                    tight=True,
                ),
                amount, payment_date, reference, notes,
            ],
            on_close=close, on_save=save,
            save_label="تسجيل", save_icon=ft.Icons.PAYMENTS_OUTLINED,
        )
        self.page.open(sheet)

    def confirm_delete(self, invoice_id: int) -> None:
        if not self._can_delete():
            self.notify("لا تملك صلاحية حذف الفواتير", kind="warning")
            return
        invoice = self.ctx.invoices.get_invoice(invoice_id)
        if not invoice:
            self.notify("الفاتورة غير موجودة")
            return

        dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)

        def close(_=None):
            self.page.close(dialog)

        async def _run_after_close(action):
            # Let the dialog's dismiss animation finish before rebuilding the
            # screen / showing a toast; doing both in the same tick left a
            # stuck modal barrier (a translucent veil) over the whole UI.
            await asyncio.sleep(0.12)
            action()

        def do_delete(_):
            try:
                self.ctx.invoices.delete_invoice(invoice_id)
                self.page.close(dialog)
                label = f"تم حذف الفاتورة #{self._display_invoice_number(invoice_id)} وعكس آثارها المحاسبية والمخزنية"

                def _after():
                    self.notify(label, kind="success", sound_kind="delete")
                    self.show_center()
                    if self.on_saved:
                        self.on_saved()

                try:
                    self.page.run_task(_run_after_close, _after)
                except Exception:
                    pass
            except Exception as exc:
                self.page.close(dialog)
                message = str(exc)
                try:
                    self.page.run_task(_run_after_close, lambda: self.notify(message, kind="error"))
                except Exception:
                    pass

        dialog.title = ft.Text("تأكيد حذف الفاتورة")
        dialog.content = ft.Text(
            f"سيتم حذف الفاتورة #{self._display_invoice_number(invoice_id)} وإعادة احتساب المخزون والأرصدة والتكلفة. لا يمكن التراجع عن العملية."
        )
        dialog.actions = [
            ft.TextButton("إلغاء", on_click=close),
            ft.FilledButton("حذف نهائي", icon=ft.Icons.DELETE_FOREVER, on_click=do_delete),
        ]
        self.page.open(dialog)

    def show_new_invoice_sheet(
        self,
        invoice_type: str | None = None,
        *,
        prefill_lines: list[dict] | None = None,
        party_id: int | None = None,
    ) -> None:
        """Create a sale/purchase invoice through a 3-step bottom sheet.

        Step 1 (بيانات): type, party -- with the same one-line activity
        insight the page editor shows -- date and reference. Step 2 (بنود):
        the same editable DataGrid used by the bulk-entry sheet and the
        materials screen (picker column, live count/total footer, barcode
        scan). Step 3 (الدفع): paid amount with quick chips, notes and a
        live remaining summary.

        Saving deliberately reuses the page editor's exact rules: the same
        ``InvoiceLineInput`` shape (unit_price stored in USD), the same
        margin guard (including its two-attempt confirm) and the same
        ``create_invoice`` call, so an invoice saved from this sheet is
        indistinguishable from one saved from the full page.
        """
        invoice_type = invoice_type if invoice_type in ("sale", "purchase") else "sale"
        if self._deny_invoice_kind(invoice_type):
            return
        self.invoice_type = invoice_type
        settings = self.ctx.settings
        rate = currency.get_effective_rate(settings)
        customers = self.ctx.customers.list()
        suppliers = self.ctx.suppliers.list()
        items = self.ctx.items.list()
        item_map = {int(i["id"]): i for i in items}
        previous_key_handler = getattr(self.page, "on_keyboard_event", None)
        step = {"idx": 0, "opened": False}
        wizard_state = {"list_dirty": False}

        def _safe_update(control) -> None:
            # A control may not be attached to the page yet on the first
            # render -- same guard the page editor uses.
            try:
                control.update()
            except Exception:
                pass

        # ------------------------------------------------------------- header
        type_dd = SegmentedToggle(
            options=[
                SegmentOption("sale", "بيع", ft.Icons.TRENDING_UP),
                SegmentOption("purchase", "شراء", ft.Icons.TRENDING_DOWN),
            ],
            value=invoice_type,
        )
        party_dd = SearchSelect(label="العميل")
        party_insight = ft.Container(visible=False)
        invoice_date = SmartDateField(label="التاريخ", value=date.today().isoformat())
        reference = SelectAllTextField(label="المرجع")

        def party_options() -> None:
            is_sale = (type_dd.value or "sale") == "sale"
            # Fetch live (not the build-time snapshot) so a party created from
            # this screen is present in the choices before we select it.
            try:
                source = self.ctx.customers.list() if is_sale else self.ctx.suppliers.list()
            except Exception:
                source = customers if is_sale else suppliers
            party_dd.label = "العميل" if is_sale else "المورد"
            party_dd.set_choices([(str(p["id"]), p["name"]) for p in source])
            if party_dd.value and not any(str(p["id"]) == party_dd.value for p in source):
                party_dd.value = None

        def _hide_cost() -> bool:
            # Purchase totals/prices are cost data -> masked in safe mode.
            return (type_dd.value or "sale") == "purchase" and privacy.hidden(self.ctx)

        def update_party_insight() -> None:
            is_sale = (type_dd.value or "sale") == "sale"
            text = self._party_insight_text(is_sale, int(party_dd.value)) if party_dd.value else None
            if not text:
                party_insight.visible = False
                _safe_update(party_insight)
                return
            party_insight.content = ft.Row(
                [
                    ft.Icon(ft.Icons.LIGHTBULB_OUTLINE, size=15, color=Colors.PRIMARY),
                    ft.Text(text, size=11, color=Colors.PRIMARY_DARK, expand=True),
                ],
                spacing=8,
            )
            party_insight.padding = ft.padding.symmetric(horizontal=10, vertical=8)
            party_insight.bgcolor = Colors.PRIMARY_BG
            party_insight.border = ft.border.all(1, Colors.PRIMARY_BORDER)
            party_insight.border_radius = 10
            party_insight.visible = True
            _safe_update(party_insight)

        # --------------------------------------------------------------- grid
        def default_display_price(item_row: dict) -> float:
            price_key = "selling_price" if (type_dd.value or "sale") == "sale" else "purchase_price"
            return currency.display_price(float(item_row.get(price_key) or 0), settings, rate=rate)

        def row_formatter(col, value, row):
            if col.key == "item":
                if not value:
                    return "— اختر مادة —"
                item_row = item_map.get(int(value))
                return item_row["name"] if item_row else "—"
            if col.key == "price":
                return currency.format_display_value(value, settings, with_symbol=False, field="price") if value else ""
            if col.key == "total":
                return currency.format_display_value(value, settings, with_symbol=False) if value else ""
            return None

        line_columns = [
            GridColumn("item", "المادة", editable=True, kind="picker"),
            GridColumn("unit", "الوحدة", width=72, align="center", sortable=False),
            GridColumn("qty", "الكمية", editable=True, kind="number", width=92, align="end"),
            GridColumn("price", currency.amount_field_label("السعر", settings), editable=True, kind="money", width=130, align="end"),
            GridColumn("total", "الإجمالي", width=120, align="end", kind="money", sortable=False),
            GridColumn("available", "المتاح", width=88, align="end", kind="number", sortable=False),
            GridColumn("barcode", "الباركود", width=140, sortable=False),
        ]
        line_visibility = ColumnVisibility(
            columns=line_columns,
            settings=settings,
            preference_key="ui.new_invoice_hidden_columns",
            on_change=lambda: (
                lines_grid.set_hidden_keys(line_visibility.hidden_keys),
                self.page.update(),
            ),
        )
        lines_grid = DataGrid(
            columns=line_columns,
            rows=[], page=self.page,
            row_height=36,
            center_cells=True,
            hidden_keys=line_visibility.hidden_keys,
            picker_options=lambda _col, _row: [
                (int(item_row["id"]), item_row["name"])
                for item_row in self._selectable_items(items, type_dd.value)
            ],
            on_cell_commit=lambda index, key, value: commit_sheet_line_cell(index, key, value),
            formatter=row_formatter,
            empty_text="اضغط «سطر جديد» أو «مسح باركود»",
            on_picker_free=lambda row, query: _on_picker_free(row, query),
            on_barcode=lambda code: _barcode_from_scan(code),
            barcode_capture_anywhere=True,
        )
        line_columns_button = line_visibility.button()

        def add_blank(_=None) -> None:
            lines_grid.add_row({"qty": 1})
            sound.play(self.page, "line_add")

        def add_or_bump_row(item_id: int) -> str:
            for index, row in enumerate(lines_grid.rows):
                if row.get("item") and int(row["item"]) == item_id:
                    try:
                        qty = float(row.get("qty") or 0) + 1
                    except (TypeError, ValueError):
                        qty = 1.0
                    lines_grid.set_cell(index, "qty", qty)
                    _fill_derived(index)
                    refresh_summary()
                    return "bumped"
            item_row = item_map.get(item_id)
            index = lines_grid.add_row({"qty": 1})
            lines_grid.set_cell(index, "item", item_id)
            if item_row is not None:
                lines_grid.set_cell(index, "price", default_display_price(item_row))
            _fill_derived(index)
            refresh_summary()
            return "added"

        async def scan_line(_=None) -> None:
            if self.native_files is None:
                self.notify("مسح الباركود غير مهيأ في هذا البناء", kind="error")
                return
            try:
                code = await self.native_files.scan_barcode()
            except Exception as exc:
                self.notify(str(exc), kind="error")
                return
            if not code:
                return
            found = self.ctx.items.find_by_barcode(code)
            if not found:
                self.notify("لا توجد مادة بهذا الباركود", kind="error", sound_kind="barcode_error")
                return
            status = add_or_bump_row(int(found["id"]))
            if barcode_settings.scan_feedback_mode(settings) == "brief":
                self.notify("✔", kind="success", sound_kind="scan")
            elif status == "bumped":
                self.notify(f"✔ زيدت الكمية: {found['name']}", kind="success", sound_kind="scan")
            else:
                self.notify(f"✔ أُضيف: {found['name']}", kind="success", sound_kind="scan")

        # Scan-to-line (see the table sheet note): the grid keeps focus and
        # hands the scanner burst here; no visible field.
        def _barcode_from_scan(code: str) -> bool:
            found = self.ctx.items.find_by_barcode(code)
            if not found:
                self._offer_new_item(code, lambda item_id: add_or_bump_row(int(item_id)))
                return True
            add_or_bump_row(int(found["id"]))
            if barcode_settings.scan_feedback_mode(settings) == "brief":
                self.notify("✔", kind="success", sound_kind="scan")
            else:
                self.notify(f"✔ أُضيف: {found['name']}", kind="success", sound_kind="scan")
            return True

        def _on_picker_free(row_index: int, query: str) -> bool:
            if lines_grid.nav.key != "item":
                return False
            found = self.ctx.items.find_by_barcode(query)
            if found is not None:
                add_or_bump_row(int(found["id"]))
                if barcode_settings.scan_feedback_mode(settings) == "brief":
                    self.notify("✔", kind="success", sound_kind="scan")
                else:
                    self.notify(f"✔ أُضيف: {found['name']}", kind="success", sound_kind="scan")
                return True

            def _assign(item_id) -> None:
                new_row = self.ctx.items.get(int(item_id))
                if new_row is not None:
                    item_map[int(item_id)] = new_row
                    if not any(int(i["id"]) == int(item_id) for i in items):
                        items.append(new_row)
                lines_grid.set_cell(int(row_index), "item", int(item_id))
                item_r = item_map.get(int(item_id))
                if item_r is not None:
                    lines_grid.set_cell(int(row_index), "price", default_display_price(item_r), notify=False)
                _fill_derived(int(row_index))
                refresh_summary()

            self._offer_new_item(query, _assign, as_name=True)
            return True

        # ------------------------------------------------- payment / summary
        paid = SmartAmountField(
            label=currency.amount_field_label("الدفعة الأولى", settings),
            value="0",
            on_change=lambda e: refresh_summary(),
        )
        _wiz_boxes = self.ctx.cashboxes.list_boxes(include_inactive=False)
        cashbox_dd = SearchSelect(
            label="الصندوق",
            choices=[(str(b["id"]), b["name"]) for b in _wiz_boxes],
            value=next((str(b["id"]) for b in _wiz_boxes if b.get("is_default")),
                       (str(_wiz_boxes[0]["id"]) if _wiz_boxes else None)),
            allow_clear=False, dropdown=True,
        )
        notes = SelectAllTextField(label="ملاحظات", multiline=True, min_lines=1, max_lines=3)
        lines_summary_text = ft.Text("لا بنود بعد", size=10, color=Colors.TEXT_SECONDARY)
        total_text = ft.Text("0", size=20, weight=ft.FontWeight.BOLD)
        remaining_text = ft.Text("0", size=16, weight=ft.FontWeight.BOLD)
        paid_progress = ft.ProgressBar(value=0, color=Colors.SUCCESS, bgcolor=Colors.BACKGROUND_ALT, height=6, border_radius=6)

        def rows_total_display() -> float:
            return invoice_editor_presenter.rows_total_display(lines_grid.rows)

        def refresh_summary(_=None) -> None:
            total = rows_total_display()
            count = sum(1 for row in lines_grid.rows if row.get("item"))
            lines_grid.set_footer(
                {"item": f"{count} بند", "price": currency.format_display_value(total, settings, with_symbol=False)} if count else None
            )
            lines_summary_text.value = f"{count} بند" if count else "لا بنود بعد"
            # Anonymous invoices are cash by definition (same rule the page
            # editor and the accounting service enforce): with no party the
            # paid field auto-fills with the total and locks. A named party
            # (customer/supplier) unlocks it so a partial/first payment can be
            # recorded.
            cash_without_party = not bool(party_dd.value)
            paid.disabled = cash_without_party
            paid.label = "مدفوع نقدًا (تلقائي)" if cash_without_party else currency.amount_field_label("الدفعة الأولى", settings)
            if cash_without_party:
                paid.value = currency.format_display_input(total, settings)
                paid_value = total
            else:
                try:
                    paid_value = float(paid.value or 0)
                except Exception:
                    paid_value = 0.0
            total_text.value = (privacy.MASK_TEXT if _hide_cost()
                                else currency.format_display_value(total, settings))
            remaining_text.value = (privacy.MASK_TEXT if _hide_cost()
                                    else currency.format_display_value(max(0.0, total - paid_value), settings))
            remaining_text.color = Colors.WHITE
            paid_progress.value = max(0.0, min(1.0, paid_value / total)) if total > 1e-9 else 1.0
            quick_chips.visible = not cash_without_party
            _safe_update(lines_summary_text)
            _safe_update(paid)
            _safe_update(total_text)
            _safe_update(remaining_text)
            _safe_update(paid_progress)
            _safe_update(quick_chips)

        def _fill_derived(index: int) -> None:
            """Refresh the read-only columns (unit/available/barcode/total)."""
            row = lines_grid.row_at(index) or {}
            item_id = row.get("item")
            item_row = item_map.get(int(item_id)) if item_id else None
            unit = ""
            available = ""
            barcode = ""
            if item_row is not None:
                unit = str(item_row.get("unit_abbreviation") or item_row.get("unit_name") or "")
                avail = item_row.get("quantity")
                available = avail if avail not in (None, "") else ""
                barcode = str(item_row.get("barcode") or "")
            try:
                total = float(row.get("qty") or 0) * float(row.get("price") or 0)
            except (TypeError, ValueError):
                total = 0.0
            lines_grid.set_cell(index, "unit", unit, notify=False)
            lines_grid.set_cell(index, "available", available, notify=False)
            lines_grid.set_cell(index, "barcode", barcode, notify=False)
            lines_grid.set_cell(index, "total", round(total, 2), notify=False)

        def commit_sheet_line_cell(index: int, key: str, value) -> None:
            if key == "item" and value:
                sound.play(self.page, "pick")
                row = lines_grid.row_at(index) or {}
                if not row.get("price"):
                    item_row = item_map.get(int(value))
                    if item_row is not None:
                        lines_grid.set_cell(index, "price", default_display_price(item_row), notify=False)
            _fill_derived(index)
            refresh_summary()

        def quick_pay(ratio: float) -> None:
            paid.value = currency.format_display_input(rows_total_display() * ratio, settings)
            _safe_update(paid)
            refresh_summary()

        def quick_pay_chip(label: str, ratio: float, icon) -> ft.Container:
            return ft.Container(
                ft.Row([ft.Icon(icon, size=14, color=Colors.PRIMARY), ft.Text(label, size=11, weight=ft.FontWeight.W_600)], spacing=5, tight=True),
                padding=ft.padding.symmetric(horizontal=10, vertical=7),
                border=ft.border.all(1, Colors.PRIMARY), border_radius=12,
                bgcolor=Colors.WHITE, ink=True,
                on_click=lambda _: quick_pay(ratio),
            )

        quick_chips = ft.Row(
            [
                quick_pay_chip("دفعة كاملة", 1.0, ft.Icons.CHECK_CIRCLE_OUTLINE),
                quick_pay_chip("النصف", 0.5, ft.Icons.PERCENT),
                quick_pay_chip("بدون دفعة", 0.0, ft.Icons.MONEY_OFF_OUTLINED),
            ],
            spacing=6, wrap=True,
        )

        # --------------------------------------------------------------- draft
        # An unfinished invoice survives an accidental dismiss (back gesture,
        # drag-down): its state is stored in settings and offered back next
        # time the same invoice type is being created.
        draft_key = "ui.invoice_draft"
        draft_saved = {"saved": False}

        def clear_draft() -> None:
            try:
                self.ctx.settings.set(draft_key, "")
            except Exception:
                pass

        def load_draft() -> dict | None:
            try:
                raw = self.ctx.settings.get(draft_key, "")
                if raw:
                    data = json.loads(raw)
                    if isinstance(data, dict) and data.get("lines") is not None:
                        return data
            except Exception:
                pass
            return None

        def persist_draft() -> None:
            if draft_saved["saved"]:
                return
            lines = []
            for row in lines_grid.rows:
                if not row.get("item"):
                    continue
                lines.append({"item_id": int(row["item"]), "qty": row.get("qty"), "price": row.get("price")})
            if not lines and not party_dd.value and not (reference.value or "").strip() and not (notes.value or "").strip():
                clear_draft()
                return
            payload = {
                "type": type_dd.value or "sale",
                "party_id": int(party_dd.value) if party_dd.value else None,
                "invoice_date": invoice_date.value,
                "reference": reference.value,
                "notes": notes.value,
                "paid": paid.value,
                "lines": lines,
            }
            try:
                self.ctx.settings.set(draft_key, json.dumps(payload, ensure_ascii=False))
            except Exception:
                pass

        def restore_draft(draft: dict) -> None:
            type_dd.value = draft.get("type") if draft.get("type") in ("sale", "purchase") else "sale"
            self.invoice_type = type_dd.value
            party_options()
            if draft.get("party_id"):
                try:
                    party_dd.value = str(int(draft["party_id"]))
                except Exception:
                    pass
            invoice_date.value = draft.get("invoice_date") or date.today().isoformat()
            reference.value = draft.get("reference") or ""
            notes.value = draft.get("notes") or ""
            paid.value = str(draft.get("paid") or "0")
            lines_grid.set_rows([])
            for line in draft.get("lines") or []:
                try:
                    item_id = int(line.get("item_id"))
                except (TypeError, ValueError):
                    continue
                item_row = item_map.get(item_id)
                if item_row is None:
                    continue
                index = lines_grid.add_row({"qty": line.get("qty") or 1})
                lines_grid.set_cell(index, "item", item_id)
                if line.get("price") not in (None, ""):
                    lines_grid.set_cell(index, "price", float(line["price"]))
                else:
                    lines_grid.set_cell(index, "price", default_display_price(item_row))
            update_party_insight()
            refresh_summary()

        draft_banner = ft.Container(visible=False)

        def hide_draft_banner() -> None:
            draft_banner.visible = False
            _safe_update(draft_banner)

        def show_draft_banner(draft: dict) -> None:
            draft_banner.content = ft.Row(
                [
                    ft.Icon(ft.Icons.RESTORE_ROUNDED, size=16, color=Colors.ORANGE_DARK),
                    ft.Text("توجد مسودة غير محفوظة لهذه الفاتورة", size=11, color=Colors.ORANGE_DARK, expand=True),
                    ft.TextButton("استعادة", on_click=lambda _: (restore_draft(draft), hide_draft_banner())),
                    ft.TextButton("حذف", on_click=lambda _: (clear_draft(), hide_draft_banner())),
                ],
                spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER,
            )
            draft_banner.padding = ft.padding.symmetric(horizontal=10, vertical=6)
            draft_banner.bgcolor = Colors.WARNING_BG_ALT
            draft_banner.border = ft.border.all(1, Colors.WARNING)
            draft_banner.border_radius = 10
            draft_banner.visible = True
            _safe_update(draft_banner)

        # ---------------------------------------------------------------- save
        def _default_unit(item_id: int) -> tuple[int | None, float]:
            try:
                units = self.ctx.items.units(item_id)
            except Exception:
                units = []
            unit = _default_invoice_unit(units)
            if unit is None:
                return None, 1.0
            try:
                return int(unit["id"]), float(unit.get("conversion_factor") or 1)
            except Exception:
                return None, 1.0

        def build_inputs() -> list[InvoiceLineInput]:
            inputs: list[InvoiceLineInput] = []
            for idx, row in enumerate(lines_grid.rows, start=1):
                if not row.get("item"):
                    continue
                item_id = int(row["item"])
                try:
                    qty = float(row.get("qty") or 0)
                except (TypeError, ValueError):
                    qty = 0.0
                if qty <= 0:
                    raise ValueError(f"كمية البند {idx} غير صحيح")
                try:
                    unit_price = (
                        currency.parse_display_input(str(row.get("price")), settings)
                        if row.get("price") not in (None, "")
                        else 0.0
                    )
                except Exception as exc:
                    raise ValueError(f"سعر البند {idx} غير صحيح") from exc
                unit_id, factor = _default_unit(item_id)
                inputs.append(
                    InvoiceLineInput(
                        description="",
                        item_id=item_id,
                        unit_id=unit_id,
                        conversion_factor=factor,
                        quantity=qty,
                        unit_price=unit_price,
                    )
                )
            if not inputs:
                raise ValueError("أدخل مادة وكمية على الأقل")
            return inputs

        def save(_=None) -> None:
            try:
                inputs = build_inputs()
                if (type_dd.value or "sale") == "sale" and not getattr(self, "_margin_override", False):
                    warnings = self._sale_margin_warnings(inputs, item_map)
                    if warnings:
                        self._margin_override = True
                        self.notify(warnings[0] + " — احفظ مرة أخرى للتأكيد", kind="warning")
                        return
                self._margin_override = False
                is_sale = (type_dd.value or "sale") == "sale"
                saved_id = self.ctx.invoices.create_invoice(
                    invoice_type=type_dd.value or "sale",
                    lines=inputs,
                    customer_id=int(party_dd.value) if (is_sale and party_dd.value) else None,
                    supplier_id=int(party_dd.value) if (not is_sale and party_dd.value) else None,
                    invoice_date=(invoice_date.value or "").strip(),
                    reference=reference.value,
                    notes=notes.value,
                    paid_amount=currency.parse_display_input(paid.value, settings),
                    allow_negative_stock=True if (is_sale and invoice_settings.allow_negative_stock(settings)) else None,
                    cashbox_id=int(cashbox_dd.value) if cashbox_dd.value else None,
                )
                draft_saved["saved"] = True
                clear_draft()
                self.notify(f"تم حفظ الفاتورة #{self._display_invoice_number(saved_id)}", sound_kind="save")
                # Keep the sheet open and reset the wizard in place so the
                # cashier can start the next invoice immediately -- no jump to
                # the invoices list under the sheet.
                lines_grid.set_rows([{"qty": 1}])
                party_dd.value = None
                reference.value = ""
                notes.value = ""
                paid.value = "0"
                invoice_date.value = date.today().isoformat()
                step["idx"] = 0
                draft_saved["saved"] = False
                update_party_insight()
                refresh_summary()
                render_step()
                try:
                    self.page.update()
                except Exception:
                    pass
                wizard_state["list_dirty"] = True

                async def open_print_after_close() -> None:
                    # Show the print settings INSIDE the still-open sheet; the
                    # invoice prints on confirm and the sheet never closes.
                    await asyncio.sleep(0.05)
                    try:
                        show_wizard_print_window(saved_id)
                    except Exception:
                        pass

                try:
                    self.page.run_task(open_print_after_close)
                except Exception:
                    pass
                if is_sale:
                    # Same PHASE10 refresh the page editor triggers: a sale
                    # moves the numbers on the home screen widget.
                    refresh_home_widget(self.page, self.native_files, self.ctx.dashboard, self.ctx.settings)
                if self.on_saved:
                    self.on_saved()
            except Exception as exc:
                self.notify(str(exc), kind="error")

        def type_changed(_=None) -> None:
            self.invoice_type = type_dd.value or "sale"
            party_options()
            # Prices are invoice-type dependent; refill selected rows --
            # exactly what the page editor's type_changed does.
            for index, row in enumerate(lines_grid.rows):
                if not row.get("item"):
                    continue
                item_row = item_map.get(int(row["item"]))
                if item_row is not None:
                    lines_grid.set_cell(index, "price", default_display_price(item_row))
            update_party_insight()
            refresh_summary()

        type_dd.on_change = type_changed
        party_dd.on_change = lambda e: (update_party_insight(), refresh_summary())

        # -------------------------------------------------------------- steps
        step1_body = ft.Column(
            [
                draft_banner,
                ft.Column([ft.Text("نوع الفاتورة", size=12, weight=ft.FontWeight.W_600, color=Colors.TEXT_SECONDARY), type_dd], spacing=6, tight=True),
                ft.Row(
                    [
                        ft.Column([party_dd, party_insight], spacing=6, tight=True, expand=True),
                        ft.IconButton(
                            icon=ft.Icons.PERSON_ADD_ALT_1_OUTLINED,
                            tooltip="إضافة عميل أو مورد جديد",
                            icon_color=Colors.PRIMARY,
                            on_click=lambda _=None: self._open_create_party_dialog(
                                (type_dd.value or "sale") == "sale",
                                lambda pid: (party_options(), setattr(party_dd, "value", str(pid)), _safe_update(party_dd), update_party_insight(), refresh_summary()),
                            ),
                        ),
                    ],
                    spacing=4, vertical_alignment=ft.CrossAxisAlignment.START,
                ),
                ft.ResponsiveRow(
                    [
                        ft.Container(invoice_date, col={"xs": 12, "md": 6}),
                        ft.Container(reference, col={"xs": 12, "md": 6}),
                    ],
                    spacing=7, run_spacing=7,
                ),
                ft.Container(
                    ft.Text("بدون اختيار عميل / مورد تُحسب الفاتورة نقدية تلقائيًا", size=10, color=Colors.PRIMARY, weight=ft.FontWeight.W_600),
                    padding=ft.padding.symmetric(horizontal=10, vertical=7), bgcolor=Colors.PRIMARY_BG, border_radius=12,
                ),
            ],
            spacing=12, tight=True,
        )

        step2_body = ft.Column(
            [
                ft.Row(
                    [
                        primary_button("سطر جديد", icon=ft.Icons.ADD, on_click=add_blank, width=None, size="md"),
                        secondary_button("مسح باركود", icon=ft.Icons.QR_CODE_SCANNER, on_click=scan_line, visible=supports("barcode_camera_scan"), width=None, size="md"),
                        line_columns_button,
                    ],
                    spacing=8, wrap=True,
                ),
                ft.Container(lines_grid, height=300, border=ft.border.all(1, Colors.BORDER), border_radius=Radius.MD),
                ft.Text("Enter للبحث والاختيار • Tab للتنقل • Shift+الأسهم لتحديد نطاق • Ctrl+C/V نسخ/لصق • Ctrl+Z/Y تراجع/إعادة", size=10, color=Colors.TEXT_SECONDARY),
            ],
            spacing=10, tight=True,
        )

        step3_body = ft.Column(
            [
                ft.Container(
                    ft.Column(
                        [
                            ft.Row([ft.Text("ملخص الفاتورة", size=12, weight=ft.FontWeight.W_600, color=Colors.TEXT_SECONDARY), ft.Container(expand=True), lines_summary_text], vertical_alignment=ft.CrossAxisAlignment.CENTER),
                            ft.Row(
                                [
                                    amount_chip_frame(total_text, role="primary", label="إجمالي الفاتورة", icon=ft.Icons.RECEIPT_LONG_OUTLINED, expand=True),
                                    amount_chip_frame(remaining_text, role="due", label="المتبقي", icon=ft.Icons.SCHEDULE, expand=True),
                                ],
                                spacing=8,
                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                            paid_progress,
                        ],
                        spacing=8, tight=True,
                    ),
                    padding=12, bgcolor=Colors.BACKGROUND, border_radius=12,
                ),
                ft.Column([ft.Text("الدفعة الأولى", size=12, weight=ft.FontWeight.W_600, color=Colors.TEXT_SECONDARY), quick_chips, paid, cashbox_dd], spacing=8, tight=True),
                notes,
            ],
            spacing=12, tight=True,
        )

        steps = [step1_body, step2_body, step3_body]
        step_titles = [
            "بيانات الفاتورة — النوع والطرف والتاريخ",
            "بنود الفاتورة — اختر المادة والكمية والسعر",
            "الدفع والمراجعة — الدفعة الأولى والملاحظات",
        ]

        title_text = ft.Text("فاتورة بيع جديدة", size=18, weight=ft.FontWeight.BOLD)
        subtitle_text = ft.Text("", size=11, color=Colors.TEXT_SECONDARY)
        icon_bubble = ft.Container(ft.Icon(ft.Icons.TRENDING_UP, color=Colors.SUCCESS, size=22), width=44, height=44, alignment=ft.alignment.center, bgcolor=Colors.SUCCESS_BG, border_radius=14)
        body_holder = ft.Column([], spacing=14, tight=True)
        footer_holder = ft.Row([], spacing=10, alignment=ft.MainAxisAlignment.END)
        step_tabs = ft.Row(spacing=6, scroll=ft.ScrollMode.AUTO, wrap=False)
        step_tab_defs = [
            ("بيانات", ft.Icons.DESCRIPTION_OUTLINED),
            ("البنود", ft.Icons.FORMAT_LIST_BULLETED),
            ("الدفع", ft.Icons.PAYMENTS_OUTLINED),
        ]

        def render_step_tabs() -> None:
            controls = []
            for i, (label, icon) in enumerate(step_tab_defs):
                active = i == step["idx"]
                controls.append(
                    ft.Container(
                        ft.Row(
                            [
                                ft.Icon(icon, size=15, color=Colors.PRIMARY if active else Colors.TEXT_SECONDARY),
                                ft.Text(
                                    f"{i + 1}. {label}", size=11,
                                    color=Colors.PRIMARY if active else Colors.TEXT_MUTED_DARK,
                                    weight=ft.FontWeight.BOLD if active else ft.FontWeight.W_600,
                                ),
                            ],
                            spacing=6, tight=True,
                        ),
                        padding=ft.padding.only(left=12, right=12, top=8, bottom=8),
                        bgcolor=Colors.WHITE if active else Colors.BACKGROUND_ALT,
                        border=ft.border.all(1, Colors.BORDER if active else Colors.BORDER_ALT),
                        border_radius=ft.border_radius.only(top_left=10, top_right=10),
                        ink=True,
                        on_click=lambda _e, i=i: jump(i),
                    )
                )
            step_tabs.controls = controls

        def jump(index: int) -> None:
            step["idx"] = max(0, min(len(steps) - 1, index))
            render_step()
            if step["opened"]:
                self.page.update()

        def render_step() -> None:
            idx = step["idx"]
            is_sale = (type_dd.value or "sale") == "sale"
            title_text.value = f"فاتورة {'بيع' if is_sale else 'شراء'} جديدة"
            icon_bubble.content = ft.Icon(ft.Icons.TRENDING_UP if is_sale else ft.Icons.TRENDING_DOWN, color=Colors.SUCCESS if is_sale else Colors.PURPLE, size=22)
            icon_bubble.bgcolor = Colors.SUCCESS_BG if is_sale else Colors.PURPLE_BG
            subtitle_text.value = f"الخطوة {['١', '٢', '٣'][idx]} من ٣ — {step_titles[idx]}"
            body_holder.controls = [steps[idx]]
            render_step_tabs()
            if idx == 0:
                footer_holder.controls = [
                    secondary_button("إلغاء", on_click=close, size="md"),
                    primary_button("التالي", icon=ft.Icons.ARROW_BACK_ROUNDED, on_click=lambda _: go(1), width=None, size="md"),
                ]
            elif idx < len(steps) - 1:
                footer_holder.controls = [
                    secondary_button("رجوع", icon=ft.Icons.ARROW_FORWARD_ROUNDED, on_click=lambda _: go(-1), size="md"),
                    primary_button("التالي", icon=ft.Icons.ARROW_BACK_ROUNDED, on_click=lambda _: go(1), width=None, size="md"),
                ]
            else:
                footer_holder.controls = [
                    secondary_button("رجوع", icon=ft.Icons.ARROW_FORWARD_ROUNDED, on_click=lambda _: go(-1), size="md"),
                    primary_button("حفظ وطباعة", icon=ft.Icons.SAVE_OUTLINED, on_click=save, width=None, size="md"),
                ]

        def go(delta: int) -> None:
            step["idx"] = max(0, min(len(steps) - 1, step["idx"] + delta))
            render_step()
            if step["opened"]:
                self.page.update()

        sheet = ft.BottomSheet(content=ft.Container(), is_scroll_controlled=True, enable_drag=True, maintain_bottom_view_insets_padding=True)
        wizard_sheet_w = sheets.sheet_width(self.page)
        wizard_sheet_h = sheets.sheet_height(self.page, sheets.DETAIL_HEIGHT_RATIO, min_height=480, max_height=760)
        sheets.constrain_width(sheet, wizard_sheet_w)
        wizard_print_overlay_ref: list = []

        def _dismiss_refresh() -> None:
            if not wizard_state["list_dirty"]:
                return
            wizard_state["list_dirty"] = False
            if self._invoice_surface is not self.content.content:
                return

            async def _refresh_list_after_close() -> None:
                await asyncio.sleep(0.1)
                try:
                    self.show_center()
                except Exception:
                    pass

            try:
                self.page.run_task(_refresh_list_after_close)
            except Exception:
                self.show_center()

        def close(_=None) -> None:
            # The grid took over the page's keyboard handler when built;
            # hand it back so the shell's shortcuts (and the list grid's
            # arrow/Enter navigation) keep working.
            self._sheet_overlay_ctl = None
            persist_draft()
            self.page.on_keyboard_event = previous_key_handler
            self.page.close(sheet)
            _dismiss_refresh()

        sheet.on_dismiss = lambda e: (persist_draft(), setattr(self.page, "on_keyboard_event", previous_key_handler), _dismiss_refresh())

        # ----------------------------------------------------------- initial
        party_options()
        if party_id:
            try:
                party_dd.value = str(int(party_id))
            except Exception:
                pass
        prefill_lines = prefill_lines or []
        for line in prefill_lines:
            item_id = line.get("item_id")
            if not item_id:
                continue
            item_id = int(item_id)
            item_row = item_map.get(item_id)
            index = lines_grid.add_row({"qty": line.get("quantity") or 1})
            lines_grid.set_cell(index, "item", item_id)
            price_usd = line.get("unit_price")
            if price_usd:
                lines_grid.set_cell(index, "price", currency.display_price(float(price_usd), settings, rate=rate))
            elif item_row is not None:
                lines_grid.set_cell(index, "price", default_display_price(item_row))
            _fill_derived(index)
        if not prefill_lines:
            # One blank row by default (single-row compact table); the cashier
            # adds more with «سطر جديد» or the barcode scanner.
            lines_grid.add_row({"qty": 1})
        update_party_insight()
        refresh_summary()

        draft = load_draft()
        if draft and draft.get("type") in (None, "", invoice_type):
            show_draft_banner(draft)

        render_step()
        base = ft.Container(
            ft.Column(
                [
                    ft.Row([ft.Container(width=44, height=5, bgcolor=Colors.BORDER_STRONG, border_radius=10)], alignment=ft.MainAxisAlignment.CENTER),
                    ft.Row(
                        [icon_bubble, ft.Column([title_text, subtitle_text], spacing=1, expand=True), header_close_button(close)],
                        spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    step_tabs,
                    ft.Divider(height=1, color=Colors.BORDER_ALT),
                    body_holder,
                    footer_holder,
                ],
                spacing=14, tight=True, scroll=ft.ScrollMode.AUTO,
            ),
            width=wizard_sheet_w,
            height=wizard_sheet_h,
            padding=ft.padding.only(left=20, right=20, top=12, bottom=24),
            bgcolor=Colors.WHITE,
            border_radius=ft.border_radius.only(top_left=28, top_right=28),
            shadow=Shadow.LG,
        )
        wizard_print_overlay = ft.Container(
            visible=False,
            width=wizard_sheet_w,
            height=wizard_sheet_h,
            bgcolor=ft.Colors.with_opacity(0.4, ft.Colors.BLACK),
            alignment=ft.alignment.center,
            on_click=lambda _=None: None,
        )
        wizard_print_overlay_ref.append(wizard_print_overlay)
        self._sheet_overlay_ctl = wizard_print_overlay

        def show_wizard_print_window(invoice_id: int) -> None:
            overlay = wizard_print_overlay_ref[0]

            def confirm(layout: str, roll_width_mm: int) -> None:
                overlay.visible = False
                try:
                    overlay.update()
                except Exception:
                    pass

                async def _run() -> None:
                    await self._print_invoice_now(invoice_id, layout, roll_width_mm)

                try:
                    self.page.run_task(_run)
                except Exception:
                    pass

            def cancel() -> None:
                overlay.visible = False
                try:
                    overlay.update()
                except Exception:
                    pass

            overlay.content = build_print_profile_panel(
                self.ctx.settings,
                on_confirm=confirm,
                on_cancel=cancel,
                surface="invoice",
                page=self.page,
                native_files=self.native_files,
                preview_builder=lambda _layout, _width, iid=invoice_id: self.ctx.documents.invoice_html(iid),
            )
            overlay.visible = True
            try:
                overlay.update()
            except Exception:
                pass

        sheet.content = ft.Stack([base, wizard_print_overlay], width=wizard_sheet_w, height=wizard_sheet_h)
        self.page.open(sheet)
        step["opened"] = True

    def show_table_invoice_sheet(
        self,
        invoice_type: str | None = None,
        invoice_id: int | None = None,
        *,
        host: str = "sheet",
        page_close=None,
        page_title=None,
        initial_draft: dict | None = None,
        isolated_drafts: bool = False,
    ) -> None:
        """Comprehensive invoice entry: one wide table sheet for sale/purchase.

        Same table language as the materials bulk-entry sheet: the full grid
        toolkit (column visibility, density, sorting, multi-select with batch
        duplicate/delete, per-row menu, CSV export and live footer totals)
        plus a per-line unit picker with the page editor's smart price chain
        (per-unit override, else base price x factor). It supports both new
        invoices and editing an existing invoice in the same sheet.
        """
        existing = self.ctx.invoices.get_invoice(invoice_id) if invoice_id else None
        if invoice_id and not existing:
            self.notify("الفاتورة غير موجودة")
            return
        # The live remaining must subtract EVERY payment already allocated to
        # this invoice, not just the editable first payment.
        later_allocations = 0.0
        if existing:
            later_allocations = max(
                0.0,
                float(existing.get("paid_amount") or 0)
                - float(existing.get("initial_paid_amount") or 0),
            )
        invoice_type = invoice_type if invoice_type in ("sale", "purchase") else "sale"
        if existing:
            invoice_type = existing["type"]
        if self._deny_invoice_kind(invoice_type):
            return
        self.editing_id = invoice_id
        self.invoice_type = invoice_type
        # Which invoice the sheet is currently editing (None = a new invoice).
        # Mutable because the in-sheet tabs switch between drafts/invoices.
        active = {"invoice_id": invoice_id}
        is_page = host == "page"
        # Deferred invoices-list refresh: saving keeps the sheet open, so we
        # must not navigate to the list underneath; we flag it and refresh
        # once the sheet is actually dismissed.
        sheet_state = {"list_dirty": False}
        settings = self.ctx.settings
        # Editing an existing invoice keeps its historical currency/rate (the
        # snapshot stored at issuance) so reopening + saving never re-prices it
        # against today's rate. New invoices use the current settings.
        money_settings = currency.invoice_settings(existing, settings) if existing else settings
        rate = currency.get_effective_rate(money_settings)
        display_code = currency.get_display_currency(money_settings)
        # Per-invoice exchange rate: defaults to the current (or the invoice's
        # historical) rate, editable for this invoice only -- it never changes
        # the global rate on the home/admin screens.
        invoice_rate_field = SelectAllTextField(
            label="سعر الصرف",
            value=f"{currency.get_exchange_rate(money_settings):.0f}",
            width=150,
            text_align=ft.TextAlign.CENTER,
            keyboard_type=ft.KeyboardType.NUMBER,
            hint_text="ل.س لكل 1$",
        )

        def _invoice_rate() -> float:
            try:
                value = float((invoice_rate_field.value or "").replace(",", "").strip())
            except ValueError:
                value = 0.0
            return value if value > 0 else currency.get_exchange_rate(money_settings)

        def _invoice_money_settings():
            return {
                currency.DISPLAY_CURRENCY_KEY: display_code,
                currency.EXCHANGE_RATE_KEY: str(_invoice_rate()),
            }

        customers = self.ctx.customers.list()
        suppliers = self.ctx.suppliers.list()
        items = self.ctx.items.list()
        item_map = {int(i["id"]): i for i in items}
        # Composite items hold no stock: derive their unit cost from the leaf
        # recipe so the average-cost / cost / profit columns are correct.
        try:
            _composite_costs = self.ctx.items.composite_unit_costs()
        except Exception:
            _composite_costs = {}
        effective_item_map = dict(item_map)
        for _cid, _ccost in _composite_costs.items():
            _row = item_map.get(int(_cid))
            if _row is not None:
                effective_item_map[int(_cid)] = {**_row, "average_cost": _ccost}
        previous_key_handler = getattr(self.page, "on_keyboard_event", None)

        def _safe_update(control) -> None:
            try:
                control.update()
            except Exception:
                pass

        # The party (customer for a sale, supplier for a purchase) is a single
        # header search field (party_dd) beside the date -- one party per
        # invoice, so it does not belong as a per-row table column.

        density_state = {"compact": settings.get("ui.table_invoice_density", "comfortable") == "compact"}

        # ------------------------------------------------------------- header
        type_dd = SegmentedToggle(
            options=[
                SegmentOption("sale", "بيع", ft.Icons.TRENDING_UP),
                SegmentOption("purchase", "شراء", ft.Icons.TRENDING_DOWN),
            ],
            value=invoice_type,
        )
        party_dd = SearchSelect(label="العميل")
        invoice_date = SmartDateField(
            label="التاريخ",
            value=str(existing["invoice_date"] if existing else date.today().isoformat()),
        )
        reference = SelectAllTextField(label="المرجع", value=(existing.get("reference") or "") if existing else "")
        notes = SelectAllTextField(label="ملاحظات", value=(existing.get("notes") or "").replace("__opening_balance__", "").strip() if existing else "", multiline=True, min_lines=1, max_lines=2)
        paid_initial = existing.get("initial_paid_amount", 0) if existing else 0

        def party_options() -> None:
            is_sale = (type_dd.value or "sale") == "sale"
            # Fetch live (not the build-time snapshot) so a party created from
            # this screen is present in the choices before we select it.
            try:
                source = self.ctx.customers.list() if is_sale else self.ctx.suppliers.list()
            except Exception:
                source = customers if is_sale else suppliers
            party_dd.label = "العميل" if is_sale else "المورد"
            party_dd.set_choices([(str(p["id"]), p["name"]) for p in source])
            if party_dd.value and not any(str(p["id"]) == party_dd.value for p in source):
                party_dd.value = None

        def _hide_cost() -> bool:
            # A purchase invoice's unit prices and totals are cost data and
            # must be masked in safe mode (selling prices stay visible).
            return (type_dd.value or "sale") == "purchase" and privacy.hidden(self.ctx)

        # ------------------------------------------------- lines: units/prices
        def _units_of(item_id: int) -> list[dict]:
            try:
                return self.ctx.items.units(int(item_id))
            except Exception:
                return []

        def _unit_label(unit_row: dict) -> str:
            return f"{unit_row.get('name')} × {self._qty(unit_row.get('conversion_factor'))}"

        def _unit_price_display(item_row: dict, unit_row: dict | None) -> float:
            """Same smart chain as the page editor: per-unit override wins,
            else base price x the unit's factor."""
            key = "purchase_price" if (type_dd.value or "sale") == "purchase" else "selling_price"
            if unit_row is not None:
                override = unit_row.get(key)
                if override not in (None, ""):
                    return currency.display_price(float(override), settings, rate=rate)
            factor = float((unit_row or {}).get("conversion_factor") or 1)
            return invoice_editor_presenter.unit_price_display(
                float(item_row.get(key) or 0), factor, settings, rate=rate
            )

        configured_rate = currency.get_exchange_rate(settings)
        usd_symbol = str(settings.get(currency.USD_DISPLAY_SYMBOL_KEY) or currency.DEFAULT_USD_DISPLAY_SYMBOL)
        syp_symbol = str(settings.get(currency.DISPLAY_SYMBOL_KEY) or currency.DEFAULT_DISPLAY_SYMBOL)

        def _usd_text(amount_usd: float) -> str:
            return currency.format_amount(amount_usd, rate=1.0, symbol=usd_symbol, decimals=2)

        def _syp_text(amount_usd: float) -> str:
            return currency.format_amount(
                amount_usd, rate=configured_rate, symbol=syp_symbol,
                code=currency.DISPLAY_CURRENCY_SYP,
            )

        # The extra cost/total columns are shown in the *complementary*
        # currency (opposite to the display currency, which the primary
        # price/total columns already use), so no column is ever duplicated.
        extra_currency = {
            "value": (
                currency.DISPLAY_CURRENCY_SYP
                if currency.get_display_currency(settings) == currency.DISPLAY_CURRENCY_USD
                else currency.DISPLAY_CURRENCY_USD
            )
        }

        def _extra_text(amount_usd: float) -> str:
            if extra_currency["value"] == currency.DISPLAY_CURRENCY_SYP:
                return _syp_text(amount_usd)
            return _usd_text(amount_usd)

        def row_formatter(col, value, row):
            if col.key == "_avg_cost":
                # The item's real weighted average cost (from its purchases and
                # opening balance), read-only, shown in the display currency.
                # Cost data is masked in safe mode before any formatting.
                if privacy.hidden(self.ctx):
                    return privacy.MASK_TEXT
                item_row = effective_item_map.get(int(row["item"])) if row.get("item") else None
                try:
                    avg_cost = float((item_row or {}).get("average_cost") or 0)
                except (TypeError, ValueError):
                    avg_cost = 0.0
                return currency.format_amount(avg_cost, settings, field="price") if avg_cost else ""
            if col.key in ("_extra_cost", "_extra_total"):
                try:
                    qty = float(row.get("qty") or 0)
                except (TypeError, ValueError):
                    qty = 0.0
                try:
                    price_disp = float(row.get("price") or 0)
                except (TypeError, ValueError):
                    price_disp = 0.0
                price_usd = (price_disp / rate) if rate else price_disp
                item_row = effective_item_map.get(int(row["item"])) if row.get("item") else None
                if (type_dd.value or "sale") == "sale":
                    cost_usd = float((item_row or {}).get("average_cost") or (item_row or {}).get("purchase_price") or 0)
                else:
                    cost_usd = price_usd
                if col.key == "_extra_cost":
                    if privacy.hidden(self.ctx):
                        return privacy.MASK_TEXT
                    return _extra_text(cost_usd)
                if _hide_cost():
                    return privacy.MASK_TEXT
                return _extra_text(qty * price_usd)
            if col.key == "item":
                if not value:
                    return "— اختر مادة —"
                item_row = item_map.get(int(value))
                return item_row["name"] if item_row else "—"
            if col.key == "description":
                return str(value or "")
            if col.key == "unit":
                if not value or not row.get("item"):
                    return None
                unit_row = next(
                    (u for u in _units_of(int(row["item"])) if int(u["id"]) == int(value)),
                    None,
                )
                return _unit_label(unit_row) if unit_row else None
            if col.key == "price":
                if _hide_cost():
                    return privacy.MASK_TEXT
                # Display-currency value: thousands separators + the display
                # currency's own decimals (0 for SYP, 2 for USD), no symbol.
                return currency.format_display_value(value, settings, with_symbol=False, field="price") if value else ""
            if col.key == "_total":
                if _hide_cost():
                    return privacy.MASK_TEXT
                try:
                    total = float(row.get("qty") or 0) * float(row.get("price") or 0)
                except (TypeError, ValueError):
                    total = 0.0
                return currency.format_display_value(round(total, 2), settings, with_symbol=False) if total else ""
            if col.key == "_profit":
                if (type_dd.value or "sale") != "sale":
                    return ""
                if privacy.hidden(self.ctx):
                    return privacy.MASK_TEXT
                try:
                    qty = float(row.get("qty") or 0)
                    price_disp = float(row.get("price") or 0)
                except (TypeError, ValueError):
                    qty = price_disp = 0.0
                item_row = effective_item_map.get(int(row["item"])) if row.get("item") else None
                cost_usd = float(
                    (item_row or {}).get("average_cost")
                    or (item_row or {}).get("purchase_price")
                    or 0
                )
                price_usd = (price_disp / rate) if rate else price_disp
                profit_disp = (price_usd - cost_usd) * qty * rate
                if abs(profit_disp) < 1e-9:
                    return ""
                return currency.format_display_value(round(profit_disp, 2), settings, with_symbol=False)
            if col.key == "_status":
                if not row.get("item") and not str(row.get("description") or "").strip():
                    return ("بلا مادة", Colors.TEXT_FAINT, Colors.BACKGROUND_ALT)
                try:
                    qty = float(row.get("qty") or 0)
                except (TypeError, ValueError):
                    qty = 0.0
                if qty <= 0:
                    return ("كمية غير صالحة", Colors.DANGER_DARKER, Colors.DANGER_BG)
                try:
                    price = float(row.get("price") or 0)
                except (TypeError, ValueError):
                    price = 0.0
                if price < 0:
                    return ("سعر غير صالح", Colors.DANGER_DARKER, Colors.DANGER_BG)
                if price == 0:
                    return ("بلا سعر", Colors.ORANGE_DARK, Colors.WARNING_BG_ALT)
                return ("جاهز", Colors.SUCCESS_DARK, Colors.SUCCESS_BG)
            return None

        edit_total_price = invoice_settings.edit_total_changes_price(settings)
        edit_total_qty = invoice_settings.edit_total_changes_qty(settings)
        line_columns = [
            GridColumn("item", "المادة", width=220, editable=True, kind="picker", tooltip="نقرة على الخلية ثم Enter للبحث والاختيار داخلها"),
            GridColumn("description", "البيان", width=220, editable=True, tooltip="وصف البند الظاهر في الفاتورة"),
            GridColumn("unit", "الوحدة", width=140, editable=True, kind="picker", tooltip="وحدة البند — تغيّر معامل التحويل والسعر"),
            GridColumn("qty", "الكمية", width=90, align="end", kind="number", editable=True),
            GridColumn("price", currency.amount_field_label("السعر", settings), width=140, align="end", kind="money", editable=True),
            GridColumn("_total", "الإجمالي", width=130, align="end", kind="money", editable=edit_total_price, tooltip="الكمية × السعر — عند التفعيل: تعديله يغيّر السعر ويثبّت الكمية"),
            GridColumn("_avg_cost", "التكلفة الوسطية", width=135, align="end", sortable=False, tooltip="متوسط تكلفة المادة الحقيقي (المشتريات + الرصيد الافتتاحي) بعملة العرض"),
            GridColumn("_extra_cost", "التكلفة", width=130, align="end", sortable=False, tooltip="تكلفة الوحدة بالعملة الإضافية (بدّل $/ل.س من الشريط)"),
            GridColumn("_extra_total", "الإجمالي", width=140, align="end", kind="money", editable=edit_total_qty, sortable=False, tooltip="إجمالي البند بالعملة الإضافية — عند التفعيل: تعديله يغيّر الكمية ويثبّت السعر"),
            GridColumn("_status", "الحالة", width=130, align="center", sortable=False, tooltip="جاهز للحفظ / بلا مادة / كمية أو سعر غير صالح"),
        ]
        if invoice_type == "sale":
            # Profit per sales line: (unit price - weighted average cost) × qty,
            # shown in the display currency. Purchases have no profit.
            _profit_col = GridColumn(
                "_profit", "الربح", width=120, align="end", sortable=False,
                tooltip="(السعر − التكلفة الوسطية) × الكمية",
            )
            _at = next((i for i, c in enumerate(line_columns) if c.key == "_total"), len(line_columns) - 1)
            line_columns.insert(_at + 1, _profit_col)
        line_visibility = ColumnVisibility(
            columns=line_columns,
            settings=settings,
            preference_key="ui.table_invoice_hidden_columns",
            on_change=lambda: (
                lines_grid.set_hidden_keys(line_visibility.hidden_keys),
                self.page.update(),
            ),
        )
        columns_button = line_visibility.button()

        extra_currency_toggle = SegmentedToggle(
            options=[
                SegmentOption(currency.DISPLAY_CURRENCY_USD, "$"),
                SegmentOption(currency.DISPLAY_CURRENCY_SYP, "ل.س"),
            ],
            value=extra_currency["value"],
        )

        def _extra_currency_changed(_=None):
            extra_currency["value"] = extra_currency_toggle.value or currency.DISPLAY_CURRENCY_USD
            try:
                lines_grid.refresh_display()
            except Exception:
                pass
            self.page.update()

        extra_currency_toggle.on_change = _extra_currency_changed

        bulk_bar = ft.Container(
            visible=False,
            padding=ft.padding.symmetric(horizontal=10, vertical=6),
            border_radius=Radius.SM,
            bgcolor=Colors.PRIMARY_BG,
        )

        # The sheet now pins its header and footer and lets the grid take the
        # remaining height, so the table (and its totals row) stay put while
        # the rows scroll inside their own viewport.
        def _extra_to_usd(value: float) -> float:
            """Convert an amount shown in the extra currency back to USD."""
            if extra_currency["value"] == currency.DISPLAY_CURRENCY_SYP:
                rate = currency.get_exchange_rate(settings)
                return (value / rate) if rate and rate > 0 else float(value or 0)
            return float(value or 0)

        def _extra_plain(amount_usd: float) -> str:
            """The extra-currency amount as plain numeric text (no symbol)."""
            if extra_currency["value"] == currency.DISPLAY_CURRENCY_SYP:
                return currency.format_amount(
                    amount_usd, rate=currency.get_exchange_rate(settings),
                    with_symbol=False, code=currency.DISPLAY_CURRENCY_SYP,
                )
            return currency.format_amount(
                amount_usd, rate=1.0, with_symbol=False, code=currency.DISPLAY_CURRENCY_USD,
            )

        def _edit_cell_text(col, value, row):
            # Prefill the editable computed totals with their current figure.
            if col.key == "_total":
                try:
                    total = float(row.get("qty") or 0) * float(row.get("price") or 0)
                except (TypeError, ValueError):
                    total = 0.0
                return currency.format_display_value(total, settings, with_symbol=False)
            if col.key == "_extra_total":
                try:
                    qty = float(row.get("qty") or 0)
                    price_usd = float(row.get("price") or 0) / (currency.get_effective_rate(settings) or 1.0)
                except (TypeError, ValueError):
                    qty = price_usd = 0.0
                return _extra_plain(qty * price_usd)
            return None

        lines_grid = DataGrid(
            columns=line_columns, rows=[], page=self.page,
            row_height=36 if density_state["compact"] else 48,
            hidden_keys=line_visibility.hidden_keys,
            formatter=row_formatter,
            edit_formatter=lambda col, value, row: _edit_cell_text(col, value, row),
            on_cell_commit=lambda index, key, value: commit_line_cell(index, key, value),
            picker_options=lambda col, row: (
                [
                    (int(item_row["id"]), item_row["name"])
                    for item_row in self._selectable_items(items, type_dd.value)
                ]
                if col.key == "item"
                else [
                    (int(unit_row["id"]), _unit_label(unit_row))
                    for unit_row in _units_of(int(row["item"]))
                ]
                if row.get("item")
                else []
            ),
            on_sort=lambda key, direction: apply_lines_sort(key, direction),
            on_row_menu=lambda row: lines_row_menu(row),
            selectable=True,
            on_selection_change=lambda rows: render_lines_selection(rows),
            empty_text="أدخل مادة للبدء أو امسح باركود",
            center_cells=True,
            on_picker_free=lambda row, query: _on_picker_free(row, query),
            # Keyboard-wedge scanner: capture the full fast burst before any
            # picker opens, then resolve it as a barcode (see _barcode_from_scan).
            on_barcode=lambda code: _barcode_from_scan(code),
            barcode_capture_anywhere=True,
        )

        def fill_line_defaults(index: int, item_id: int, unit_id: int | None = None) -> None:
            """After an item is picked: choose the unit (the barcode's matched
            unit when given, else the item's default) and stamp the unit-aware
            default price (only touches blank cells)."""
            item_row = item_map.get(int(item_id))
            if item_row is None:
                return
            units = _units_of(item_id)
            unit_row = None
            if unit_id is not None:
                unit_row = next((u for u in units if int(u["id"]) == int(unit_id)), None)
            if unit_row is None:
                unit_row = _default_invoice_unit(units)
            if unit_row is not None:
                lines_grid.set_cell(index, "unit", int(unit_row["id"]), notify=False)
            row = lines_grid.row_at(index) or {}
            if not str(row.get("description") or "").strip():
                lines_grid.set_cell(index, "description", str(item_row.get("name") or ""), notify=False)
            if not row.get("qty"):
                lines_grid.set_cell(index, "qty", 1, notify=False)
            lines_grid.set_cell(index, "price", _unit_price_display(item_row, unit_row), notify=False)

        def _on_picker_free(row_index: int, query: str) -> bool:
            # Typed an item name that matched nothing: offer to create it, then
            # assign the new item to this row (adding it to the local catalogue
            # so it shows in the picker/name formatter immediately).
            if lines_grid.nav.key != "item":
                return False

            def _assign(item_id, unit_id=None) -> None:
                new_row = self.ctx.items.get(int(item_id))
                if new_row is not None:
                    item_map[int(item_id)] = new_row
                    if not any(int(i["id"]) == int(item_id) for i in items):
                        items.append(new_row)
                lines_grid.set_cell(int(row_index), "item", int(item_id))
                fill_line_defaults(int(row_index), int(item_id), unit_id=unit_id)
                refresh_summary()

            # A keyboard-wedge scanner types the code into the item picker's
            # search box; Enter (with no name match) lands here. Resolve it as
            # a barcode first, then fall back to offering a new item.
            found = self.ctx.items.find_by_barcode(query)
            if found is not None:
                _assign(int(found["id"]), found.get("matched_unit_id"))
                if barcode_settings.scan_feedback_mode(settings) == "brief":
                    self.notify("✔", kind="success", sound_kind="scan")
                else:
                    self.notify(f"✔ أُضيف: {found['name']}", kind="success", sound_kind="scan")
                return True

            self._offer_new_item(query, _assign, as_name=True)
            return True

        def _apply_total_price(index: int, value) -> None:
            """Editing the display-currency total recomputes the unit price."""
            row = lines_grid.row_at(index) or {}
            try:
                qty = float(row.get("qty") or 0)
                total = float(value or 0)
            except (TypeError, ValueError):
                qty = total = 0.0
            if qty <= 0:
                self.notify("حدّد الكمية أولًا لحساب السعر من الإجمالي", kind="warning")
                lines_grid.refresh_display()
                return
            if total <= 0:
                self.notify("الإجمالي غير صالح", kind="warning")
                lines_grid.refresh_display()
                return
            price = round(total / qty, currency.decimals_for(settings, "price"))
            if price <= 0:
                self.notify("الإجمالي أقل من وحدة واحدة", kind="warning")
                lines_grid.refresh_display()
                return
            lines_grid.set_cell(index, "price", price, notify=False)
            self.notify(f"سعر الوحدة: {currency.format_display_value(price, settings, with_symbol=False, field='price')}")

        def _apply_total_qty(index: int, value) -> None:
            """Editing the extra-currency total recomputes the quantity."""
            row = lines_grid.row_at(index) or {}
            try:
                price_disp = float(row.get("price") or 0)
                amount_usd = _extra_to_usd(float(value or 0))
            except (TypeError, ValueError):
                price_disp = amount_usd = 0.0
            if price_disp <= 0:
                self.notify("حدّد السعر أولًا لحساب الكمية من الإجمالي", kind="warning")
                lines_grid.refresh_display()
                return
            rate = currency.get_effective_rate(settings) or 1.0
            price_usd = price_disp / rate if rate else price_disp
            qty = invoice_settings.quantity_for_total(amount_usd, price_usd, invoice_settings.total_qty_decimals(settings))
            if qty <= 0:
                self.notify("الإجمالي أقل من سعر وحدة واحدة", kind="warning")
                lines_grid.refresh_display()
                return
            lines_grid.set_cell(index, "qty", qty, notify=False)
            self.notify(f"الكمية المحتسبة: {currency.format_qty(qty, settings)}")

        def commit_line_cell(index: int, key: str, value) -> None:
            if key == "_total" and edit_total_price:
                _apply_total_price(index, value)
                refresh_summary()
                return
            if key == "_extra_total" and edit_total_qty:
                _apply_total_qty(index, value)
                refresh_summary()
                return
            if key == "item" and value:
                sound.play(self.page, "pick")
                fill_line_defaults(index, int(value))
            elif key == "unit" and value:
                row = lines_grid.row_at(index) or {}
                item_row = item_map.get(int(row.get("item") or 0))
                if item_row is not None:
                    unit_row = next(
                        (unit for unit in _units_of(int(item_row["id"])) if int(unit["id"]) == int(value)),
                        None,
                    )
                    if unit_row is not None:
                        lines_grid.set_cell(index, "price", _unit_price_display(item_row, unit_row), notify=False)
            refresh_summary()

        def add_blank(_=None) -> None:
            lines_grid.add_row({"qty": 1})
            refresh_summary()
            sound.play(self.page, "line_add")

        def add_or_bump_row(item_id: int, unit_id: int | None = None) -> str:
            for index, row in enumerate(lines_grid.rows):
                if not item_unit_line_match(row, item_id, unit_id):
                    continue
                try:
                    qty = float(row.get("qty") or 0) + 1
                except (TypeError, ValueError):
                    qty = 1.0
                lines_grid.set_cell(index, "qty", qty)
                refresh_summary()
                return "bumped"
            index = lines_grid.add_row({"qty": 1})
            lines_grid.set_cell(index, "item", item_id)
            fill_line_defaults(index, item_id, unit_id=unit_id)
            refresh_summary()
            return "added"

        async def scan_line(_=None) -> None:
            if self.native_files is None:
                self.notify("مسح الباركود غير مهيأ في هذا البناء", kind="error")
                return
            try:
                code = await self.native_files.scan_barcode()
            except Exception as exc:
                self.notify(str(exc), kind="error")
                return
            if not code:
                return
            found = self.ctx.items.find_by_barcode(code)
            if not found:
                self.notify("لا توجد مادة بهذا الباركود", kind="error", sound_kind="barcode_error")
                return
            status = add_or_bump_row(int(found["id"]), found.get("matched_unit_id"))
            if barcode_settings.scan_feedback_mode(settings) == "brief":
                self.notify("✔", kind="success", sound_kind="scan")
            elif status == "bumped":
                self.notify(f"✔ زيدت الكمية: {found['name']}", kind="success", sound_kind="scan")
            else:
                self.notify(f"✔ أُضيف: {found['name']}", kind="success", sound_kind="scan")

        # A hardware (keyboard-wedge) scanner types the code + Enter while the
        # grid keeps focus; DataGrid hands the fast burst here and we resolve it
        # to its item and drop it into the line -- no visible field needed.
        def _barcode_from_scan(code: str) -> bool:
            found = self.ctx.items.find_by_barcode(code)
            if not found:
                self._offer_new_item(code, lambda item_id: add_or_bump_row(int(item_id)))
                return True
            add_or_bump_row(int(found["id"]), found.get("matched_unit_id"))
            if barcode_settings.scan_feedback_mode(settings) == "brief":
                self.notify("✔", kind="success", sound_kind="scan")
            else:
                self.notify(f"✔ أُضيف: {found['name']}", kind="success", sound_kind="scan")
            return True

        # -------------------------------------------------- selection / menu
        def duplicate_rows(rows: list[dict]) -> None:
            for row in rows:
                if not row.get("item") and not str(row.get("description") or "").strip():
                    continue
                index = lines_grid.add_row({
                    "qty": row.get("qty") or 1,
                    "price": row.get("price"),
                    "description": row.get("description") or "",
                })
                if row.get("item"):
                    lines_grid.set_cell(index, "item", int(row["item"]))
                if row.get("unit"):
                    lines_grid.set_cell(index, "unit", int(row["unit"]))
            if rows:
                refresh_summary()

        def delete_row(target: dict) -> None:
            for index, row in enumerate(lines_grid.rows):
                if row == target:
                    lines_grid.remove_row(index)
                    break
            refresh_summary()

        def lines_row_menu(row: dict) -> list:
            return [
                ("تكرار السطر", ft.Icons.CONTENT_COPY_OUTLINED, lambda r=row: duplicate_rows([dict(r)])),
                ("حذف السطر", ft.Icons.DELETE_OUTLINE, lambda r=row: delete_row(r)),
            ]

        def remove_selected_rows() -> None:
            selected = lines_grid.selected_rows()
            if not selected:
                return
            rows_now = lines_grid.rows
            doomed: list[int] = []
            for wanted in selected:
                for index, row in enumerate(rows_now):
                    if index not in doomed and row == wanted:
                        doomed.append(index)
                        break
            for index in sorted(doomed, reverse=True):
                lines_grid.remove_row(index)
            refresh_summary()

        def render_lines_selection(rows: list[dict]) -> None:
            if not rows:
                bulk_bar.visible = False
                bulk_bar.content = None
            else:
                bulk_bar.content = ft.Row(
                    [
                        ft.Icon(ft.Icons.CHECK_BOX, size=16, color=Colors.PRIMARY),
                        ft.Text(f"تم تحديد {len(rows)} سطر", size=12, weight=ft.FontWeight.W_600, color=Colors.PRIMARY_DARK),
                        secondary_button("تكرار المحدد", icon=ft.Icons.CONTENT_COPY_OUTLINED, on_click=lambda _=None: duplicate_rows(list(rows)), width=None, size="md"),
                        danger_outline_button("حذف المحدد", icon=ft.Icons.DELETE_OUTLINE, on_click=lambda _=None: remove_selected_rows(), width=None, size="md"),
                        ft.TextButton("إلغاء التحديد", on_click=lambda _=None: lines_grid.clear_selection()),
                    ],
                    spacing=8, wrap=True, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                )
                bulk_bar.visible = True
            _safe_update(bulk_bar)

        def apply_lines_sort(key, direction) -> None:
            if key:
                def sort_value(row: dict):
                    value = row.get(key)
                    if key in ("qty", "price", "_total"):
                        try:
                            if key == "_total":
                                return float(row.get("qty") or 0) * float(row.get("price") or 0)
                            return float(value or 0)
                        except (TypeError, ValueError):
                            return 0.0
                    if key == "item":
                        item_row = item_map.get(int(value or 0))
                        return str((item_row or {}).get("name") or "")
                    return str(value or "")

                lines_grid.set_rows(sorted(lines_grid.rows, key=sort_value, reverse=direction == "desc"))
            refresh_summary()

        def toggle_density(_=None) -> None:
            compact = not density_state["compact"]
            density_state["compact"] = compact
            lines_grid.set_row_height(36 if compact else 48)
            density_button.icon = ft.Icons.DENSITY_SMALL if compact else ft.Icons.DENSITY_MEDIUM
            density_button.tooltip = "عرض مريح" if compact else "عرض مضغوط"
            settings.set("ui.table_invoice_density", "compact" if compact else "comfortable")
            self.page.update()

        async def export_csv(_=None) -> None:
            rows = [
                row for row in lines_grid.rows
                if row.get("item") or str(row.get("description") or "").strip()
            ]
            if not rows:
                self.notify("لا توجد بنود جاهزة للتصدير", kind="warning")
                return
            if self.native_files is None:
                self.notify("تصدير الملفات غير مهيأ في هذا البناء", kind="error")
                return
            try:
                path = Path(tempfile.gettempdir()) / f"nano_table_invoice_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
                with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                    writer = _csv.writer(fh)
                    writer.writerow(["المادة", "البيان", "الوحدة", "الكمية", "السعر", "الإجمالي"])
                    for row in rows:
                        item_row = item_map.get(int(row["item"])) or {} if row.get("item") else {}
                        unit_row = next(
                            (u for u in _units_of(int(row["item"])) if int(u["id"]) == int(row.get("unit") or 0)),
                            None,
                        ) if row.get("item") else None
                        try:
                            total = float(row.get("qty") or 0) * float(row.get("price") or 0)
                        except (TypeError, ValueError):
                            total = 0.0
                        writer.writerow([
                            item_row.get("name") or "",
                            row.get("description") or item_row.get("name") or "",
                            _unit_label(unit_row) if unit_row else "",
                            row.get("qty") or 0,
                            row.get("price") or 0,
                            round(total, 2),
                        ])
                await self.native_files.share_file(str(path), mime_type="text/csv", subject="تصدير بنود الفاتورة")
                self.notify("تم تجهيز ملف CSV للبنود الجاهزة")
            except Exception as exc:
                self.notify(str(exc), kind="error")

        # ------------------------------------------------------ payment / save
        paid = SmartAmountField(
            label=currency.amount_field_label("الدفعة الأولى", settings),
            value=currency.to_input_text(paid_initial, settings),
            text_size=13,
            on_change=lambda e: refresh_summary(),
        )
        _inv_boxes = self.ctx.cashboxes.list_boxes(include_inactive=False)
        cashbox_dd = SearchSelect(
            label="الصندوق",
            choices=[(str(b["id"]), b["name"]) for b in _inv_boxes],
            value=next((str(b["id"]) for b in _inv_boxes if b.get("is_default")),
                       (str(_inv_boxes[0]["id"]) if _inv_boxes else None)),
            allow_clear=False, dropdown=True,
        )
        total_text = ft.Text(
            "0", size=13, weight=ft.FontWeight.BOLD, color=Colors.TEXT_PRIMARY,
            max_lines=1, overflow=ft.TextOverflow.ELLIPSIS,
        )
        remaining_text = ft.Text(
            "0", size=13, weight=ft.FontWeight.BOLD, color=Colors.TEXT_PRIMARY,
            max_lines=1, overflow=ft.TextOverflow.ELLIPSIS,
        )

        def rows_total_display() -> float:
            return invoice_editor_presenter.rows_total_display(lines_grid.rows)

        def rows_profit_display() -> float:
            """Estimated profit (display currency) of the current sales lines."""
            return invoice_editor_presenter.rows_profit_display(
                lines_grid.rows, effective_item_map, rate, type_dd.value
            )

        def refresh_summary(_=None) -> None:
            total = rows_total_display()
            invoice_rows = [
                row for row in lines_grid.rows
                if row.get("item") or str(row.get("description") or "").strip()
            ]
            count = len(invoice_rows)
            qty_total = 0.0
            for row in invoice_rows:
                try:
                    qty_total += float(row.get("qty") or 0)
                except (TypeError, ValueError):
                    continue
            if count:
                footer = {
                    "item": f"{count} بند",
                    "qty": self._qty(qty_total),
                    "_total": (privacy.MASK_TEXT if _hide_cost()
                               else currency.format_display_value(total, settings, with_symbol=False)),
                }
                if (type_dd.value or "sale") == "sale":
                    footer["_profit"] = (
                        privacy.MASK_TEXT if privacy.hidden(self.ctx)
                        else currency.format_display_value(
                            round(rows_profit_display(), 2), settings, with_symbol=False
                        )
                    )
                lines_grid.set_footer(footer)
            else:
                lines_grid.set_footer(None)
            # Anonymous invoices are cash by definition (same rule the wizard
            # and the accounting service enforce): no party -> paid == total and
            # the field is locked. A named customer/supplier unlocks it for a
            # partial/first payment.
            cash_without_party = not bool(party_dd.value)
            paid.disabled = cash_without_party
            paid.label = "مدفوع نقدًا (تلقائي)" if cash_without_party else currency.amount_field_label("الدفعة الأولى", settings)
            if cash_without_party:
                paid.value = currency.format_display_input(total, settings)
                paid_value = total
            else:
                try:
                    paid_value = float(paid.value or 0)
                except Exception:
                    paid_value = 0.0
            total_text.value = currency.format_display_value(total, settings)
            remaining_text.value = currency.format_display_value(
                max(0.0, total - paid_value
                    - currency.row_display_value(existing, later_allocations, settings)),
                settings,
            )
            remaining_text.color = Colors.WHITE
            quick_chips.visible = not cash_without_party
            cash_note.visible = cash_without_party
            _safe_update(paid)
            _safe_update(total_text)
            _safe_update(remaining_text)
            _safe_update(quick_chips)
            _safe_update(cash_note)

        def quick_pay(ratio: float) -> None:
            paid.value = currency.format_display_input(rows_total_display() * ratio, settings)
            _safe_update(paid)
            refresh_summary()

        def quick_pay_chip(label: str, ratio: float, icon) -> ft.Container:
            return ft.Container(
                ft.Row([ft.Icon(icon, size=14, color=Colors.PRIMARY), ft.Text(label, size=11, weight=ft.FontWeight.W_600)], spacing=5, tight=True),
                padding=ft.padding.symmetric(horizontal=10, vertical=7),
                border=ft.border.all(1, Colors.PRIMARY), border_radius=12,
                bgcolor=Colors.WHITE, ink=True,
                on_click=lambda _: quick_pay(ratio),
            )

        quick_chips = ft.Row(
            [
                quick_pay_chip("دفعة كاملة", 1.0, ft.Icons.CHECK_CIRCLE_OUTLINE),
                quick_pay_chip("النصف", 0.5, ft.Icons.PERCENT),
                quick_pay_chip("بدون دفعة", 0.0, ft.Icons.MONEY_OFF_OUTLINED),
            ],
            spacing=6, wrap=True,
        )
        # Occupies the same slot as the quick-pay chips when the invoice has
        # no party, so the footer keeps one stable height instead of jumping
        # between "chips + paid field" and "paid field only".
        cash_note = ft.Container(
            ft.Row(
                [
                    ft.Icon(ft.Icons.PAYMENTS_OUTLINED, size=14, color=Colors.SUCCESS),
                    ft.Text("دفعة نقدية تلقائية — بدون طرف", size=11, weight=ft.FontWeight.W_600, color=Colors.SUCCESS),
                ],
                spacing=5, tight=True,
            ),
            padding=ft.padding.symmetric(horizontal=10, vertical=7),
            border=ft.border.all(1, Colors.SUCCESS),
            border_radius=12,
            bgcolor=Colors.SUCCESS_BG,
            visible=False,
        )

        # -------------------------------------------------------- invoice tabs
        # Several invoices in one sheet: each tab is an independent draft that
        # survives closing the sheet (persisted in settings), so a cashier can
        # hold a half-finished sale, jump to a purchase and come back without
        # losing the lines.
        tabs_key = "ui.invoice_tabs"
        tabs_state = {"items": [], "active": 0}
        tab_strip = ft.Row(spacing=6, scroll=ft.ScrollMode.AUTO, wrap=False)

        def _tab_title(tab: dict) -> str:
            if tab.get("invoice_id"):
                return f"تعديل #{self._display_invoice_number(int(tab['invoice_id']))}"
            return "شراء" if (tab.get("type") or "sale") == "purchase" else "بيع"

        def _serialize_lines() -> list[dict]:
            return invoice_editor_presenter.serialize_lines(lines_grid.rows)

        def _blank_tab(inv_type: str, invoice_id_: int | None = None) -> dict:
            return {
                "invoice_id": invoice_id_,
                "type": inv_type if inv_type in ("sale", "purchase") else "sale",
                "party_id": None,
                "date": date.today().isoformat(),
                "reference": "",
                "notes": "",
                "paid": "0",
                "lines": [],
            }

        def _snapshot_active() -> None:
            items = tabs_state["items"]
            if not items:
                return
            items[tabs_state["active"]].update({
                "type": type_dd.value or "sale",
                "party_id": party_dd.value,
                "date": invoice_date.value or date.today().isoformat(),
                "reference": reference.value or "",
                "notes": notes.value or "",
                "paid": paid.value or "0",
                "lines": _serialize_lines(),
            })

        def _capture_state() -> dict:
            _snapshot_active()
            items = tabs_state["items"]
            if not items:
                return _blank_tab(type_dd.value or invoice_type or "sale")
            return dict(items[tabs_state["active"]])

        def _persist_tabs() -> None:
            if isolated_drafts:
                # Tabbed editors keep their draft in the shell's tab registry,
                # so they must not write into the shared sheet-drafts store.
                return
            try:
                settings.set(tabs_key, json.dumps(tabs_state, ensure_ascii=False))
            except Exception:
                pass

        def render_tabs() -> None:
            controls = [_tab_chip(i) for i in range(len(tabs_state["items"]))]
            controls.append(
                ft.Container(
                    ft.Row(
                        [
                            ft.Icon(ft.Icons.ADD, size=15, color=Colors.PRIMARY),
                            ft.Text("جديدة", size=11, color=Colors.PRIMARY, weight=ft.FontWeight.W_600),
                        ],
                        spacing=5, tight=True,
                    ),
                    padding=ft.padding.only(left=12, right=12, top=8, bottom=8),
                    bgcolor=Colors.WHITE,
                    border=ft.border.all(1, Colors.PRIMARY_BORDER),
                    border_radius=ft.border_radius.only(top_left=10, top_right=10),
                    ink=True,
                    on_click=_add_tab,
                    tooltip="فاتورة جديدة في تبويب جديد",
                )
            )
            tab_strip.controls = controls
            try:
                tab_strip.update()
            except Exception:
                pass

        def _tab_chip(index: int) -> ft.Control:
            tab = tabs_state["items"][index]
            is_active = index == tabs_state["active"]
            is_purchase = (tab.get("type") or "sale") == "purchase"
            label_text = _tab_title(tab)
            if tab.get("lines"):
                label_text = f"{label_text} •"
            icon = ft.Icon(
                ft.Icons.TRENDING_DOWN if is_purchase else ft.Icons.TRENDING_UP,
                size=14,
                color=Colors.PRIMARY if is_active else Colors.TEXT_SECONDARY,
            )
            label = ft.Text(
                label_text, size=11,
                color=Colors.PRIMARY if is_active else Colors.TEXT_MUTED_DARK,
                weight=ft.FontWeight.BOLD if is_active else ft.FontWeight.W_600,
            )
            close_btn = ft.Container(
                ft.Icon(ft.Icons.CLOSE, size=12, color=Colors.PRIMARY),
                width=18, height=18, alignment=ft.alignment.center,
                border_radius=9, ink=True, visible=is_active,
                on_click=lambda _e, i=index: _close_tab(i),
            )
            body = ft.Container(
                ft.Row([icon, label, close_btn], spacing=6, tight=True),
                padding=ft.padding.only(left=12, right=8, top=8, bottom=8),
                ink=True, on_click=lambda _e, i=index: _switch_to(i),
            )
            return ft.Container(
                body,
                bgcolor=Colors.WHITE if is_active else Colors.BACKGROUND_ALT,
                border=ft.border.all(1, Colors.BORDER if is_active else Colors.BORDER_ALT),
                border_radius=ft.border_radius.only(top_left=10, top_right=10),
                tooltip="تعديل فاتورة محفوظة" if tab.get("invoice_id") else ("فاتورة شراء" if is_purchase else "فاتورة بيع"),
            )

        def _load_tab(index: int) -> None:
            index = max(0, min(index, len(tabs_state["items"]) - 1))
            tabs_state["active"] = index
            tab = tabs_state["items"][index]
            active["invoice_id"] = tab.get("invoice_id")
            type_dd.value = tab.get("type") or "sale"
            party_options()
            party_dd.value = str(tab["party_id"]) if tab.get("party_id") else None
            invoice_date.value = tab.get("date") or date.today().isoformat()
            reference.value = tab.get("reference") or ""
            notes.value = tab.get("notes") or ""
            paid.value = tab.get("paid") or "0"
            rows = tab.get("lines") or []
            lines_grid.set_rows(rows or [{"qty": 1}])
            header_title.value = _tab_title(tab)
            header_subtitle.value = f"فاتورة {'شراء' if (tab.get('type') or 'sale') == 'purchase' else 'بيع'}"
            if is_page and page_title is not None:
                try:
                    page_title(header_title.value)
                except Exception:
                    pass
            _is_sale_tab = (tab.get("type") or "sale") == "sale"
            icon_bubble.content = ft.Icon(
                ft.Icons.TRENDING_UP if _is_sale_tab else ft.Icons.TRENDING_DOWN,
                color=Colors.SUCCESS if _is_sale_tab else Colors.PURPLE, size=22,
            )
            icon_bubble.bgcolor = Colors.SUCCESS_BG if _is_sale_tab else Colors.PURPLE_BG
            self.editing_id = tab.get("invoice_id")
            self.invoice_type = tab.get("type") or "sale"
            try:
                _label = getattr(getattr(save_button, "content", None), "data", None)
                if isinstance(_label, dict) and _label.get("label") is not None:
                    _label["label"].value = "تحديث" if tab.get("invoice_id") else "حفظ وطباعة"
            except Exception:
                pass
            refresh_summary()
            render_tabs()
            try:
                self.page.update()
            except Exception:
                pass

        def _switch_to(index: int) -> None:
            if index == tabs_state["active"]:
                return
            _snapshot_active()
            _load_tab(index)
            _persist_tabs()

        def _close_tab(index: int, _e=None) -> None:
            items = tabs_state["items"]
            if not (0 <= index < len(items)):
                return
            if index == tabs_state["active"]:
                # Capture the live grid before deciding, so the close guard
                # sees lines that were just typed (not a stale snapshot).
                _snapshot_active()
            if len(items) == 1:
                # The final tab IS the sheet: route through the guarded close
                # WITHOUT popping first, otherwise the guard would see an empty
                # list and skip the unsaved-lines warning.
                close()
                return
            items.pop(index)
            _load_tab(min(index, len(items) - 1))
            _persist_tabs()

        def _add_tab(_e=None) -> None:
            _snapshot_active()
            items = tabs_state["items"]
            items.append(_blank_tab(type_dd.value or "sale"))
            _persist_tabs()
            _load_tab(len(items) - 1)

        def _init_tabs(initial_tab: dict) -> None:
            restored: list[dict] = []
            raw = "" if isolated_drafts else (settings.get(tabs_key) or "")
            if raw:
                try:
                    restored = [t for t in (json.loads(raw).get("items") or []) if isinstance(t, dict)]
                except Exception:
                    restored = []
            # Drop persisted edit tabs whose invoice no longer exists.
            pruned: list[dict] = []
            for tab in restored:
                iid = tab.get("invoice_id")
                if iid and not self.ctx.invoices.get_invoice(int(iid)):
                    continue
                pruned.append(tab)
            tabs_state["items"] = pruned
            if active["invoice_id"]:
                found = next((i for i, t in enumerate(tabs_state["items"]) if t.get("invoice_id") == active["invoice_id"]), None)
                if found is None:
                    tabs_state["items"].append(initial_tab)
                    found = len(tabs_state["items"]) - 1
                else:
                    # Refresh from the DB so a reopened edit tab shows latest data.
                    tabs_state["items"][found] = initial_tab
                _load_tab(found)
            else:
                # Reuse the first untouched blank tab; otherwise add a new one.
                blank = next(
                    (
                        i for i, t in enumerate(tabs_state["items"])
                        if not t.get("invoice_id") and not t.get("lines") and not t.get("party_id")
                        and not (t.get("reference") or "").strip() and not (t.get("notes") or "").strip()
                        and (str(t.get("type") or "sale") == str(initial_tab.get("type") or "sale"))
                    ),
                    None,
                )
                if blank is None:
                    tabs_state["items"].append(initial_tab)
                    blank = len(tabs_state["items"]) - 1
                _load_tab(blank)


        def build_inputs() -> list[InvoiceLineInput]:
            return invoice_editor_presenter.build_line_inputs(
                lines_grid.rows,
                units_of=_units_of,
                money_settings=_invoice_money_settings(),
            )

        def save(_=None) -> None:
            try:
                inputs = build_inputs()
                if (type_dd.value or "sale") == "sale" and not getattr(self, "_margin_override", False):
                    warnings = self._sale_margin_warnings(inputs, item_map)
                    if warnings:
                        self._margin_override = True
                        self.notify(warnings[0] + " — احفظ مرة أخرى للتأكيد", kind="warning")
                        return
                self._margin_override = False
                is_sale = (type_dd.value or "sale") == "sale"
                common = dict(
                    invoice_type=type_dd.value or "sale",
                    lines=inputs,
                    customer_id=int(party_dd.value) if (is_sale and party_dd.value) else None,
                    supplier_id=int(party_dd.value) if (not is_sale and party_dd.value) else None,
                    invoice_date=(invoice_date.value or "").strip(),
                    reference=reference.value,
                    notes=notes.value,
                    paid_amount=currency.parse_display_input(paid.value, _invoice_money_settings()),
                    allow_negative_stock=True if (is_sale and invoice_settings.allow_negative_stock(settings)) else None,
                    cashbox_id=int(cashbox_dd.value) if cashbox_dd.value else None,
                    exchange_rate=_invoice_rate(),
                )
                cur_id = active["invoice_id"]
                if cur_id:
                    self.ctx.invoices.update_invoice(cur_id, **common)
                    saved_id = cur_id
                    message = f"تم تعديل الفاتورة #{self._display_invoice_number(saved_id)} وإعادة احتساب المخزون والأرصدة"
                else:
                    saved_id = self.ctx.invoices.create_invoice(**common)
                    message = f"تم حفظ الفاتورة #{self._display_invoice_number(saved_id)}"

                # Close the saved tab but KEEP the sheet open (multi-invoice
                # workflow). If it was the last tab, start a fresh blank one
                # so the cashier can continue immediately.
                tabs_state["items"].pop(tabs_state["active"])
                if not tabs_state["items"]:
                    tabs_state["items"].append(_blank_tab(type_dd.value or "sale"))
                _load_tab(min(tabs_state["active"], len(tabs_state["items"]) - 1))
                _persist_tabs()
                sheet_state["list_dirty"] = True
                self.notify(message, sound_kind="save")

                async def open_print_after() -> None:
                    # Show the A4/thermal window INSIDE the sheet (Stack
                    # overlay) so it sits above the sheet and the sheet never
                    # closes; the saved invoice is printed on confirm.
                    await asyncio.sleep(0.05)
                    try:
                        show_print_window(saved_id)
                    except Exception:
                        pass

                try:
                    self.page.run_task(open_print_after)
                except Exception:
                    pass
                if is_sale:
                    # Same PHASE10 refresh the wizard/page editor trigger.
                    refresh_home_widget(self.page, self.native_files, self.ctx.dashboard, self.ctx.settings)
                if self.on_saved:
                    self.on_saved()
            except Exception as exc:
                self.notify(str(exc), kind="error")

        save_button = primary_button("تحديث" if active["invoice_id"] else "حفظ وطباعة", icon=ft.Icons.SAVE_OUTLINED)
        save_button.on_click = wire_busy(save_button, save)

        def type_changed(_=None) -> None:
            self.invoice_type = type_dd.value or "sale"
            party_options()
            is_sale = self.invoice_type == "sale"
            icon_bubble.content = ft.Icon(ft.Icons.TRENDING_UP if is_sale else ft.Icons.TRENDING_DOWN, color=Colors.SUCCESS if is_sale else Colors.PURPLE, size=22)
            icon_bubble.bgcolor = Colors.SUCCESS_BG if is_sale else Colors.PURPLE_BG
            # Prices are invoice-type dependent; refill selected rows with the
            # unit-aware default -- exactly what the page editor's type
            # change does.
            for index, row in enumerate(lines_grid.rows):
                if not row.get("item"):
                    continue
                item_row = item_map.get(int(row["item"]))
                if item_row is None:
                    continue
                units = _units_of(int(row["item"]))
                unit_row = next((u for u in units if int(u["id"]) == int(row.get("unit") or 0)), None)
                if unit_row is None:
                    unit_row = _default_invoice_unit(units)
                lines_grid.set_cell(index, "price", _unit_price_display(item_row, unit_row))
            refresh_summary()

        type_dd.on_change = type_changed
        party_dd.on_change = lambda e: refresh_summary()

        # ---------------------------------------------------------- controls
        density_button = ft.IconButton(
            icon=ft.Icons.DENSITY_SMALL if density_state["compact"] else ft.Icons.DENSITY_MEDIUM,
            tooltip="عرض مريح" if density_state["compact"] else "عرض مضغوط",
            on_click=toggle_density,
        )
        export_button = ft.IconButton(
            icon=ft.Icons.FILE_DOWNLOAD_OUTLINED,
            tooltip="تصدير البنود الجاهزة CSV",
            on_click=export_csv,
        )
        icon_bubble = ft.Container(
            ft.Icon(ft.Icons.TRENDING_UP, color=Colors.SUCCESS, size=22),
            width=44, height=44, alignment=ft.alignment.center,
            bgcolor=Colors.SUCCESS_BG, border_radius=14,
        )
        header_title = ft.Text(
            f"تعديل فاتورة #{self._display_invoice_number(invoice_id)}" if invoice_id else ("فاتورة مبيعات" if invoice_type == "sale" else "فاتورة مشتريات"),
            size=17, weight=ft.FontWeight.BOLD,
        )
        header_subtitle = ft.Text(
            "عدّل بيانات الفاتورة وبنودها من الجدول ثم احفظ التغييرات" if invoice_id else "أدخل البنود في الجدول ثم احفظ مباشرة",
            size=11, color=Colors.TEXT_SECONDARY,
        )

        # A wide, tall sheet: the table is the point, so it gets the full
        # workbench width instead of the narrow default column.
        page_w = int(self.page.width or 1280)
        page_h = int(self.page.height or 800)
        from nano_offline.core.platform_capabilities import compact_layout
        mobile = compact_layout(self.page)
        sheet_w = page_w if mobile else max(360, page_w - 32)
        sheet_h = int(page_h * 0.94) if mobile else max(460, int(page_h * 0.88))

        sheet = ft.BottomSheet(
            content=ft.Container(),
            is_scroll_controlled=True,
            enable_drag=True,
            maintain_bottom_view_insets_padding=True,
            size_constraints=ft.BoxConstraints(min_width=sheet_w, max_width=sheet_w),
        )

        def _dismiss_refresh() -> None:
            if not sheet_state["list_dirty"]:
                return
            sheet_state["list_dirty"] = False
            # Only refresh when the invoices list is the surface underneath;
            # if the sheet was opened from another section, refreshing would
            # yank the user to invoices, which is exactly what we avoid.
            if self._invoice_surface is not self.content.content:
                return

            async def _refresh_list_after_close() -> None:
                # Let the sheet's dismiss animation finish before the
                # list rebuilds underneath it.
                await asyncio.sleep(0.1)
                try:
                    self.show_center()
                except Exception:
                    pass

            try:
                self.page.run_task(_refresh_list_after_close)
            except Exception:
                self.show_center()

        def _overlay():
            return getattr(self, "_sheet_overlay_ctl", None)

        def _hide_overlay() -> None:
            ov = _overlay()
            if ov is not None:
                ov.visible = False
                try:
                    ov.update()
                except Exception:
                    pass

        def force_close(_=None) -> None:
            # Persist the live draft one last time (sheet mode writes it to the
            # shared drafts store; isolated tab editors keep it in the shell
            # registry, so this is a no-op there) -- so the "autosaved" copy the
            # confirm talks about is actually up to date on close.
            try:
                _snapshot_active()
                _persist_tabs()
            except Exception:
                pass
            # The grid took over the page's keyboard handler when built;
            # hand it back so the shell's shortcuts (and the list grid's
            # arrow/Enter navigation) keep working.
            self._sheet_overlay_ctl = None
            self.capture_invoice_state = None
            self.request_invoice_close = None
            self.page.on_keyboard_event = previous_key_handler
            if is_page:
                if page_close is not None:
                    page_close()
                return
            self.page.close(sheet)
            _dismiss_refresh()

        def _has_unsaved() -> bool:
            return any((tab.get("lines") or []) for tab in tabs_state["items"])

        def close(_=None) -> None:
            # A close with open lines warns first -- whether it comes from the
            # header X, ESC, or closing the last tab. The warning is rendered
            # INSIDE the sheet's overlay (a dialog over a BottomSheet would
            # dismiss the sheet).
            #
            # Snapshot the live grid into tabs_state FIRST so the guard counts
            # the lines just entered, not a snapshot from the last tab switch.
            _snapshot_active()
            if not _has_unsaved():
                force_close()
                return
            ov = _overlay()
            if ov is None:
                force_close()
                return

            def _quit(_=None):
                _hide_overlay()
                force_close()

            # Honest copy per mode: an isolated tabbed editor keeps its draft
            # in memory only, so closing really discards it -- do not promise
            # autosave that will not happen.
            warn_text = (
                "يوجد تبويب فاتورة ببنود غير محفوظة. سيؤدي الإغلاق إلى فقدان المسودة."
                if isolated_drafts
                else "توجد فواتير مفتوحة في التبويبات. تُحفظ المسودات تلقائيًا ويمكنك متابعة طباعتها لاحقًا."
            )

            ov.content = ft.Container(
                ft.Column(
                    [
                        ft.Row([
                            ft.Icon(ft.Icons.WARNING_AMBER_ROUNDED, size=22, color=Colors.WARNING_DARKER),
                            ft.Text("إغلاق جدول الفاتورة؟", size=15, weight=ft.FontWeight.BOLD),
                        ], spacing=8),
                        ft.Text(
                            warn_text,
                            size=12, color=Colors.TEXT_SECONDARY,
                        ),
                        ft.Row(
                            [
                                ft.TextButton("متابعة التحرير", on_click=lambda _=None: _hide_overlay()),
                                ft.FilledButton("إغلاق", on_click=_quit),
                            ],
                            alignment=ft.MainAxisAlignment.END,
                        ),
                    ],
                    spacing=12, tight=True,
                ),
                width=420, padding=18, bgcolor=Colors.WHITE,
                border_radius=18, shadow=ft.BoxShadow(blur_radius=24, color=ft.Colors.with_opacity(0.18, ft.Colors.BLACK)),
            )
            ov.visible = True
            try:
                ov.update()
            except Exception:
                pass

        def _escape_close() -> None:
            ov = _overlay()
            if ov is not None and ov.visible:
                _hide_overlay()
                return
            close()

        def _on_sheet_dismiss(_e=None) -> None:
            # Swipe/back dismissal bypasses close(): capture + persist the
            # live draft so a sheet-mode draft is not silently lost.
            try:
                _snapshot_active()
                _persist_tabs()
            except Exception:
                pass
            try:
                self.page.on_keyboard_event = previous_key_handler
            except Exception:
                pass
            _dismiss_refresh()

        sheet.on_dismiss = _on_sheet_dismiss

        sheet._nano_escape_close = _escape_close

        # ----------------------------------------------------------- initial
        party_options()
        if existing:
            is_sale = existing["type"] == "sale"
            party_id = existing.get("customer_id") if is_sale else existing.get("supplier_id")
            initial_rows = []
            for line in existing.get("lines") or []:
                item_id = int(line["item_id"]) if line.get("item_id") else None
                unit_id = int(line["unit_id"]) if line.get("unit_id") else None
                # Legacy invoices may have no (or a stale) unit_id; fall back
                # to the item's default unit so the unit column is never blank.
                if item_id is not None:
                    avail = _units_of(item_id)
                    if unit_id is None or not any(int(u["id"]) == unit_id for u in avail):
                        fallback = _default_invoice_unit(avail)
                        if fallback is not None:
                            unit_id = int(fallback["id"])
                initial_rows.append({
                    "item": item_id,
                    "description": line.get("description") or "",
                    "unit": unit_id,
                    "_factor": float(line.get("conversion_factor") or 1),
                    "qty": float(line.get("quantity") or 1),
                    "price": currency.display_price(float(line.get("unit_price") or 0), money_settings, rate=rate),
                })
            initial_tab = {
                "invoice_id": int(existing["id"]),
                "type": existing["type"],
                "party_id": party_id,
                "date": str(existing["invoice_date"]),
                "reference": existing.get("reference") or "",
                "notes": (existing.get("notes") or "").replace("__opening_balance__", "").strip(),
                "paid": currency.to_input_text(paid_initial, money_settings),
                "lines": initial_rows,
            }
        else:
            initial_tab = _blank_tab(invoice_type)
        if initial_draft:
            try:
                initial_tab = {**_blank_tab(initial_draft.get("type") or invoice_type or "sale"), **dict(initial_draft)}
            except Exception:
                pass
        _init_tabs(initial_tab)
        refresh_summary()

        base = ft.Container(
            ft.Column(
                [
                    ft.Container(width=44, height=5, bgcolor=Colors.BORDER_STRONG, border_radius=10, alignment=ft.alignment.center, visible=not is_page),
                    ft.Row(
                        [
                            icon_bubble,
                            ft.Column(
                                [
                                    header_title,
                                    header_subtitle,
                                ],
                                spacing=1, expand=True,
                            ),
                            header_close_button(close),
                        ],
                        visible=not is_page,
                        spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Row(
                        [
                            ft.Text("الفواتير المفتوحة", size=10, color=Colors.TEXT_SECONDARY),
                            ft.Container(tab_strip, expand=True),
                            ft.Container(type_dd, width=200),
                        ],
                        visible=not is_page,
                        spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Row(
                        [
                            secondary_button("مسح باركود", icon=ft.Icons.QR_CODE_SCANNER, on_click=scan_line, visible=supports("barcode_camera_scan"), width=None, size="md"),
                            ft.Text("Enter للتنقل • F2 للتحرير • Shift+الأسهم لتحديد نطاق • Ctrl+C/V نسخ/لصق • Ctrl+Z/Y تراجع/إعادة", size=10, color=Colors.TEXT_SECONDARY),
                            columns_button,
                            ft.Row(
                                [
                                    ft.Text("عملة الأعمدة الإضافية", size=10, color=Colors.TEXT_SECONDARY),
                                    ft.Container(extra_currency_toggle, width=120),
                                ],
                                spacing=6, tight=True,
                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                            density_button,
                            export_button,
                        ],
                        spacing=8, wrap=True, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    bulk_bar,
                    ft.Container(
                        lines_grid,
                        expand=True,
                        border=ft.border.all(1, Colors.BORDER),
                        border_radius=Radius.MD,
                        clip_behavior=ft.ClipBehavior.HARD_EDGE,
                    ),
                    # Pinned bottom bar (like the reference app): the date and
                    # payment on one line, then the totals and the save action.
                    ft.Container(
                        ft.Column(
                            [
                                ft.Row(
                                    [
                                        ft.Container(
                                            ft.Row(
                                                [
                                                    ft.Container(party_dd, expand=True),
                                                    ft.IconButton(
                                                        icon=ft.Icons.PERSON_ADD_ALT_1_OUTLINED,
                                                        tooltip="إضافة عميل أو مورد جديد",
                                                        icon_color=Colors.PRIMARY,
                                                        on_click=lambda _=None: self._open_create_party_dialog(
                                                            (type_dd.value or "sale") == "sale",
                                                            lambda pid: (party_options(), setattr(party_dd, "value", str(pid)), _safe_update(party_dd), refresh_summary()),
                                                        ),
                                                    ),
                                                ],
                                                spacing=4, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                            ),
                                            width=290,
                                        ),
                                        ft.Container(invoice_date, width=190),
                                        ft.Container(invoice_rate_field, width=150),
                                        ft.Container(expand=True),
                                        amount_chip_frame(total_text, role="primary", label="الإجمالي", icon=ft.Icons.RECEIPT_LONG_OUTLINED),
                                        amount_chip_frame(remaining_text, role="due", label="المتبقي", icon=ft.Icons.SCHEDULE),
                                        ft.Container(cashbox_dd, width=210),
                                        ft.Container(paid, width=170),
                                    ],
                                    spacing=10,
                                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                ),
                                # One compact action row: quick-pay chips paint
                                # behind a centred, wide (not square) save button.
                                ft.Stack(
                                    [
                                        ft.Row(
                                            [quick_chips, cash_note],
                                            spacing=8,
                                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                        ),
                                        ft.Row(
                                            [save_button],
                                            alignment=ft.MainAxisAlignment.CENTER,
                                        ),
                                    ],
                                    height=46,
                                ),
                            ],
                            spacing=8, tight=True,
                        ),
                        padding=ft.padding.only(top=8),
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

        if mobile:
            # Both tabs share the live invoice model and existing save handler.
            # Keep the editable grid in a bounded viewport above the keyboard.
            toolbar = ft.Row([
                secondary_button("مسح باركود", icon=ft.Icons.QR_CODE_SCANNER,
                                 on_click=scan_line, visible=supports("barcode_camera_scan")),
                columns_button, extra_currency_toggle, density_button, export_button,
            ], scroll=ft.ScrollMode.AUTO, spacing=6)
            extra_currency_toggle.width = 130
            payment = ft.ListView([
                ft.Row([ft.Container(party_dd, expand=True), ft.IconButton(
                    icon=ft.Icons.PERSON_ADD_ALT_1_OUTLINED, tooltip="إضافة عميل أو مورد جديد",
                    on_click=lambda _: self._open_create_party_dialog(
                        type_dd.value == "sale",
                        lambda pid: (party_options(), setattr(party_dd, "value", str(pid)), _safe_update(party_dd), refresh_summary()),
                    ),
                )]),
                invoice_date, invoice_rate_field, cashbox_dd, paid, quick_chips, cash_note,
                reference, notes,
                amount_chip_frame(total_text, role="primary", label="الإجمالي", icon=ft.Icons.RECEIPT_LONG_OUTLINED),
                amount_chip_frame(remaining_text, role="due", label="المتبقي", icon=ft.Icons.SCHEDULE),
                save_button,
            ], spacing=10, padding=8)
            base.padding = 6
            base.content = ft.Column([
                *([] if is_page else [ft.Row([ft.Container(type_dd, expand=True), header_close_button(close)]), tab_strip]),
                ft.Tabs(expand=True, tabs=[
                    ft.Tab(text="بنود الفاتورة", content=ft.Column([toolbar, bulk_bar, lines_grid], spacing=6)),
                    ft.Tab(text="السداد والحفظ", content=payment),
                ]),
            ], spacing=4, expand=True)

        # Print settings open INSIDE this sheet (a Stack overlay), never as a
        # dialog: an AlertDialog over a BottomSheet makes Flutter dismiss the
        # sheet. Same window pattern as the item sheet's recipe/units editor.
        print_overlay = ft.Container(
            visible=False,
            width=sheet_w,
            height=sheet_h,
            bgcolor=ft.Colors.with_opacity(0.4, ft.Colors.BLACK),
            alignment=ft.alignment.center,
            on_click=lambda _=None: None,
        )
        print_overlay_ref = [print_overlay]
        # Published so _offer_new_item / close render their panels inside this
        # sheet instead of opening a dialog (which would dismiss the sheet).
        self._sheet_overlay_ctl = print_overlay

        def show_print_window(invoice_id: int) -> None:
            overlay = print_overlay_ref[0]

            def confirm(layout: str, roll_width_mm: int) -> None:
                overlay.visible = False
                try:
                    overlay.update()
                except Exception:
                    pass

                async def _run() -> None:
                    await self._print_invoice_now(invoice_id, layout, roll_width_mm)

                try:
                    self.page.run_task(_run)
                except Exception:
                    pass

            def cancel() -> None:
                overlay.visible = False
                try:
                    overlay.update()
                except Exception:
                    pass

            overlay.content = build_print_profile_panel(
                self.ctx.settings,
                on_confirm=confirm,
                on_cancel=cancel,
                surface="invoice",
                page=self.page,
                native_files=self.native_files,
                preview_builder=lambda _layout, _width, iid=invoice_id: self.ctx.documents.invoice_html(iid),
            )
            overlay.visible = True
            try:
                overlay.update()
            except Exception:
                pass

        # Expose state capture + guarded close so the shell can preserve the
        # draft when leaving a tab and confirm before closing it.
        self.capture_invoice_state = _capture_state
        self.request_invoice_close = close
        if is_page:
            print_overlay.width = None
            print_overlay.height = None
            print_overlay.expand = True
            self.content.content = ft.Container(
                ft.Stack([base, print_overlay], expand=True), expand=True
            )
            self.page.update()
            return
        sheet.content = ft.Stack([base, print_overlay], width=sheet_w, height=sheet_h)
        self.page.open(sheet)

    def confirm_cancel_order(self, invoice_id: int) -> None:
        if not restaurant_settings.allow_cancel(self.ctx.settings):
            self.notify("إلغاء الطلب غير مسموح من الإعدادات", kind="warning")
            return
        dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)
        reason = SelectAllTextField(label="سبب الإلغاء (اختياري)")

        def do_cancel(_=None) -> None:
            try:
                self.ctx.invoices.cancel_sale_order(
                    int(invoice_id),
                    reason=reason.value or "",
                    print_void=restaurant_settings.cancel_print_void(self.ctx.settings),
                )
            except Exception as exc:
                self.notify(str(exc), kind="error")
                return
            self.page.close(dialog)
            self.show_center()
            self.notify("تم إلغاء الطلب وإشعار المطبخ", kind="success")

        dialog.title = ft.Text("إلغاء الطلب")
        dialog.content = ft.Column(
            [
                ft.Text("سيُلغى الطلب ويُعاد المخزون، وتُطبع إشعارات إلغاء للمطبخ.", size=11, color=Colors.TEXT_SECONDARY),
                reason,
            ],
            spacing=8, tight=True, width=380,
        )
        dialog.actions = [
            ft.TextButton("رجوع", on_click=lambda _=None: self.page.close(dialog)),
            ft.FilledButton("إلغاء الطلب", on_click=do_cancel),
        ]
        self.page.open(dialog)

    def show_table_invoice_page(
        self,
        invoice_type: str | None = None,
        invoice_id: int | None = None,
        *,
        page_close=None,
        page_title=None,
        initial_draft: dict | None = None,
    ) -> None:
        """Render the table invoice editor as a full page (document tab)
        instead of a bottom sheet -- same content, same features."""
        return self.show_table_invoice_sheet(
            invoice_type, invoice_id,
            host="page", page_close=page_close, page_title=page_title,
            initial_draft=initial_draft, isolated_drafts=True,
        )

    def show_editor(
        self,
        invoice_id: int | None = None,
        invoice_type: str | None = None,
        *,
        prefill_lines: list[dict] | None = None,
        party_id: int | None = None,
    ) -> None:
        if self.on_open_invoice_editor is not None and dv.mode(self.ctx.settings) == "tabs":
            kind = invoice_type or self.invoice_type or "sale"
            if invoice_id is not None:
                try:
                    existing = self.ctx.invoices.get_invoice(invoice_id)
                    if existing:
                        kind = existing["type"]
                except Exception:
                    pass
            self.on_open_invoice_editor(kind, invoice_id)
            return
        if invoice_id is None:
            # Creating a new invoice now goes through the 3-step bottom
            # sheet (same pattern as creating a material).
            self.show_new_invoice_sheet(invoice_type, prefill_lines=prefill_lines, party_id=party_id)
            return
        self.show_table_invoice_sheet(invoice_type, invoice_id)
        return

        existing = self.ctx.invoices.get_invoice(invoice_id) if invoice_id else None
        if invoice_id and not existing:
            self.notify("الفاتورة غير موجودة")
            return
        # The live remaining must subtract EVERY payment already allocated to
        # this invoice, not just the editable first payment.
        later_allocations = 0.0
        if existing:
            later_allocations = max(
                0.0,
                float(existing.get("paid_amount") or 0)
                - float(existing.get("initial_paid_amount") or 0),
            )

        self.editing_id = invoice_id
        self.invoice_type = (existing["type"] if existing else invoice_type) or "sale"
        if self.on_title_change:
            kind_label = "بيع" if self.invoice_type == "sale" else "شراء"
            self.on_title_change(
                f"تعديل فاتورة #{self._display_invoice_number(invoice_id)}" if invoice_id else f"فاتورة {kind_label}",
                "إدارة بيانات الفاتورة والبنود والدفع" if invoice_id else f"إنشاء فاتورة {kind_label} جديدة — النقدي افتراضيًا",
            )
        customers = self.ctx.customers.list()
        suppliers = self.ctx.suppliers.list()
        items = self.ctx.items.list()
        item_map = {int(i["id"]): i for i in items}
        best_sellers = self.ctx.items.best_sellers(limit=10)

        type_dd = SegmentedToggle(
            options=[
                SegmentOption("sale", "بيع", ft.Icons.TRENDING_UP),
                SegmentOption("purchase", "شراء", ft.Icons.TRENDING_DOWN),
            ],
            value=self.invoice_type,
        )
        party_dd = SearchSelect(label="العميل")
        party_insight = ft.Container(visible=False)
        suggestions_row = ft.Row(spacing=6, scroll=ft.ScrollMode.AUTO)
        suggestions_mode = {"key": "best"}

        def mode_chip(text: str, key: str) -> ft.Container:
            active = suggestions_mode["key"] == key
            return ft.Container(
                ft.Text(text, size=10, color=Colors.WHITE if active else Colors.TEXT_MUTED, weight=ft.FontWeight.W_600 if active else ft.FontWeight.W_500),
                padding=ft.padding.symmetric(horizontal=10, vertical=6),
                bgcolor=Colors.PRIMARY if active else Colors.WHITE,
                border=ft.border.all(1, Colors.PRIMARY if active else Colors.BORDER),
                border_radius=12,
                ink=True,
                on_click=lambda _, k=key: set_suggestions_mode(k),
            )

        suggestions_mode_row = ft.Row(spacing=6)
        suggestions_column = ft.Column([suggestions_mode_row, suggestions_row], spacing=6, visible=False)
        invoice_date = SmartDateField(label="التاريخ", value=str(existing["invoice_date"] if existing else date.today().isoformat()))
        reference = SelectAllTextField(label="المرجع", value=(existing.get("reference") or "") if existing else "")
        notes = SelectAllTextField(label="ملاحظات", value=(existing.get("notes") or "").replace("__opening_balance__", "").strip() if existing else "", multiline=True, min_lines=1, max_lines=3)
        line_hidden_state = {
            "keys": set(filter(None, self.ctx.settings.get("ui.invoice_editor_hidden_columns", "").split(",")))
        }
        line_density_state = {
            "compact": self.ctx.settings.get("ui.invoice_editor_density", "comfortable") == "compact"
        }
        paid = SelectAllTextField(
            label=currency.amount_field_label("الدفعة الأولى", self.ctx.settings),
            value=currency.to_input_text(existing["initial_paid_amount"] if existing else 0, self.ctx.settings),
            keyboard_type=ft.KeyboardType.NUMBER,
        )
        _cmp_boxes = self.ctx.cashboxes.list_boxes(include_inactive=False)
        cashbox_dd = SearchSelect(
            label="الصندوق",
            choices=[(str(b["id"]), b["name"]) for b in _cmp_boxes],
            value=(str(existing["cashbox_id"]) if existing and existing.get("cashbox_id") else
                   next((str(b["id"]) for b in _cmp_boxes if b.get("is_default")),
                        (str(_cmp_boxes[0]["id"]) if _cmp_boxes else None))),
            allow_clear=False, dropdown=True,
        )
        def _grid_item_name(value) -> str:
            if not value:
                return "— اختر مادة —"
            item_row = item_map.get(int(value))
            return item_row["name"] if item_row else "—"

        def _grid_unit_name(value, row) -> str | None:
            if not value or not row.get("item"):
                return None
            item_id = int(row.get("item"))
            unit_row = next((u for u in self.ctx.items.units(item_id) if int(u["id"]) == int(value)), None)
            if not unit_row:
                return None
            return f"{unit_row.get('name')} × {self._qty(unit_row.get('conversion_factor'))}"

        def row_formatter(col, value, row):
            if col.key == "item":
                return _grid_item_name(value)
            if col.key == "description":
                return str(value or "")
            if col.key == "unit":
                return _grid_unit_name(value, row)
            if col.key == "qty":
                try:
                    return self._qty(float(value or 0)) if value not in (None, "") else ""
                except (TypeError, ValueError):
                    return ""
            if col.key == "price":
                try:
                    return currency.format_display_value(float(value or 0), self.ctx.settings) if value not in (None, "") else ""
                except (TypeError, ValueError):
                    return ""
            if col.key == "_total":
                try:
                    total = float(row.get("qty") or 0) * float(row.get("price") or 0)
                    return currency.format_display_value(round(total, 2), self.ctx.settings) if total else ""
                except (TypeError, ValueError):
                    return ""
            if col.key == "_status":
                if not row.get("item"):
                    return ("بلا مادة", Colors.TEXT_FAINT, Colors.BACKGROUND_ALT)
                try:
                    qty = float(row.get("qty") or 0)
                    price = float(row.get("price") or 0)
                except (TypeError, ValueError):
                    qty = 0.0
                    price = 0.0
                if qty <= 0:
                    return ("كمية غير صالحة", Colors.DANGER_DARKER, Colors.DANGER_BG)
                if price < 0:
                    return ("سعر غير صالح", Colors.DANGER_DARKER, Colors.DANGER_BG)
                if price == 0:
                    return ("بلا سعر", Colors.ORANGE_DARK, Colors.WARNING_BG_ALT)
                return ("جاهز", Colors.SUCCESS_DARK, Colors.SUCCESS_BG)
            return None

        def grid_row_from_state(state: dict) -> dict:
            item_value = state["item"].value if state["item"].value else None
            unit_value = state["unit"].value if state["unit"].value else None
            qty_value = state["qty"].value if state["qty"].value not in (None, "") else 0
            try:
                price_value = float(currency.parse_display_input(str(state["price"].value or 0), self.ctx.settings))
            except Exception:
                price_value = 0.0
            return {
                "item": int(item_value) if item_value else None,
                "_state_id": id(state),
                "description": str(state["description"].value or ""),
                "unit": int(unit_value) if unit_value else None,
                "qty": float(qty_value) if qty_value not in (None, "") else 0.0,
                "price": price_value,
                "_total": float(qty_value or 0) * price_value,
            }

        def sync_lines_grid() -> None:
            lines_grid.set_rows([grid_row_from_state(state) for state in self.lines])
            refresh_editor_lines_footer()

        def refresh_editor_lines_footer() -> None:
            rows = lines_grid.rows
            if not rows:
                lines_grid.set_footer(None)
                return
            count = sum(1 for row in rows if row.get("item"))
            quantity = sum(float(row.get("qty") or 0) for row in rows if row.get("item"))
            total = sum(
                float(row.get("qty") or 0) * float(row.get("price") or 0)
                for row in rows
                if row.get("item")
            )
            lines_grid.set_footer({
                "item": f"{count} بند",
                "qty": self._qty(quantity),
                "_total": currency.format_display_value(round(total, 2), self.ctx.settings),
            })

        def apply_editor_lines_sort(key, direction) -> None:
            if not key:
                return

            def sort_value(state: dict):
                row = grid_row_from_state(state)
                value = row.get(key)
                if key in ("qty", "price", "_total"):
                    try:
                        if key == "_total":
                            return float(row.get("qty") or 0) * float(row.get("price") or 0)
                        return float(value or 0)
                    except (TypeError, ValueError):
                        return 0.0
                if key == "item":
                    return _grid_item_name(value).casefold()
                if key == "unit":
                    return (_grid_unit_name(value, row) or "").casefold()
                return str(value or "").casefold()

            self.lines[:] = sorted(self.lines, key=sort_value, reverse=direction == "desc")
            sync_lines_grid()

        def _editor_line_state(row: dict) -> dict | None:
            state_id = row.get("_state_id")
            return next((state for state in self.lines if id(state) == state_id), None)

        def duplicate_editor_lines(rows: list[dict]) -> None:
            for row in rows:
                state = _editor_line_state(row)
                if state is None:
                    continue
                try:
                    quantity = float(state["qty"].value or 1)
                    price = currency.parse_display_input(state["price"].value or "0", self.ctx.settings)
                except (TypeError, ValueError):
                    continue
                add_line({
                    "item_id": int(state["item"].value) if state["item"].value else None,
                    "unit_id": int(state["unit"].value) if state["unit"].value else None,
                    "description": state["description"].value or "",
                    "quantity": quantity,
                    "unit_price": price,
                })

        def delete_editor_line(row: dict) -> None:
            state = _editor_line_state(row)
            if state is not None:
                remove_line(state)

        def editor_line_row_menu(row: dict) -> list:
            return [
                ("تكرار السطر", ft.Icons.CONTENT_COPY_OUTLINED, lambda r=dict(row): duplicate_editor_lines([r])),
                ("حذف السطر", ft.Icons.DELETE_OUTLINE, lambda r=dict(row): delete_editor_line(r)),
            ]

        def remove_selected_editor_lines() -> None:
            selected = lines_grid.selected_rows()
            selected_ids = {row.get("_state_id") for row in selected}
            if not selected_ids:
                return
            if len(selected_ids) >= len(self.lines):
                self.notify("يجب أن تحتوي الفاتورة على بند واحد على الأقل")
                return
            for state in list(self.lines):
                if id(state) in selected_ids:
                    remove_line(state)

        def render_editor_lines_selection(rows: list[dict]) -> None:
            if not rows:
                lines_selection_bar.visible = False
                lines_selection_bar.content = None
            else:
                lines_selection_bar.content = ft.Row(
                    [
                        ft.Icon(ft.Icons.CHECK_BOX, size=16, color=Colors.PRIMARY),
                        ft.Text(
                            f"تم تحديد {len(rows)} بند",
                            size=12,
                            weight=ft.FontWeight.W_600,
                            color=Colors.PRIMARY_DARK,
                        ),
                        secondary_button(
                            "تكرار المحدد",
                            icon=ft.Icons.CONTENT_COPY_OUTLINED,
                            width=None,
                            size="md",
                            on_click=lambda _=None: duplicate_editor_lines(list(rows)),
                        ),
                        danger_outline_button(
                            "حذف المحدد",
                            icon=ft.Icons.DELETE_OUTLINE,
                            width=None,
                            size="md",
                            on_click=lambda _=None: remove_selected_editor_lines(),
                        ),
                        ft.TextButton("إلغاء التحديد", on_click=lambda _=None: lines_grid.clear_selection()),
                    ],
                    spacing=8,
                    wrap=True,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                )
                lines_selection_bar.visible = True
            _safe_update(lines_selection_bar)

        def commit_line_cell(index: int, key: str, value) -> None:
            if index < 0 or index >= len(self.lines):
                return
            state = self.lines[index]
            if key == "item" and value:
                sound.play(self.page, "pick")
                state["item"].value = str(int(value))
                item_changed(state)
            elif key == "description":
                state["description"].value = str(value or "")
            elif key == "unit" and value:
                state["unit"].value = str(int(value))
                unit_changed(state)
            elif key == "qty":
                state["qty"].value = str(value)
                recalc()
                refresh_stock_badge(state)
            elif key == "price":
                try:
                    display = currency.format_plain(float(value))
                except Exception:
                    display = str(value or 0)
                state["price"].value = display
                recalc()
                refresh_price_badge(state)
            sync_lines_grid()

        line_columns = [
            GridColumn("item", "المادة", width=220, editable=True, kind="picker", tooltip="اختر المادة أو الخدمة"),
            GridColumn("description", "البيان", width=220, editable=True, tooltip="وصف البند الظاهر في الفاتورة"),
            GridColumn("unit", "الوحدة", width=140, editable=True, kind="picker", tooltip="الوحدة المستخدمة في السطر"),
            GridColumn("qty", "الكمية", width=90, align="end", kind="number", editable=True),
            GridColumn("price", currency.amount_field_label("السعر", self.ctx.settings), width=150, align="end", kind="money", editable=True),
            GridColumn("_total", "الإجمالي", width=130, align="end", tooltip="الكمية × السعر"),
            GridColumn("_status", "الحالة", width=130, align="center", sortable=False, tooltip="جاهز للحفظ / بلا مادة / كمية أو سعر غير صالح"),
        ]
        line_hidden_state["keys"].intersection_update(col.key for col in line_columns)
        self.ctx.settings.set(
            "ui.invoice_editor_hidden_columns",
            ",".join(sorted(line_hidden_state["keys"])),
        )
        lines_selection_bar = ft.Container(
            visible=False,
            padding=ft.padding.symmetric(horizontal=10, vertical=6),
            border_radius=Radius.SM,
            bgcolor=Colors.PRIMARY_BG,
        )
        lines_grid = DataGrid(
            columns=line_columns,
            rows=[],
            page=self.page,
            viewport_height=max(240, int(int(self.page.height or 800) * 0.62) - 150),
            row_height=36 if line_density_state["compact"] else 48,
            center_cells=True,
            hidden_keys=set(line_hidden_state["keys"]),
            formatter=row_formatter,
            picker_options=lambda col, row: (
                [
                    (int(item_row["id"]), item_row["name"])
                    for item_row in self._selectable_items(items, type_dd.value)
                ]
                if col.key == "item"
                else [
                    (int(unit_row["id"]), f"{unit_row['name']} × {self._qty(unit_row['conversion_factor'])}")
                    for unit_row in self.ctx.items.units(int(row["item"]))
                ]
                if row.get("item")
                else []
            ),
            on_cell_commit=lambda index, key, value: commit_line_cell(index, key, value),
            on_sort=lambda key, direction: apply_editor_lines_sort(key, direction),
            on_row_menu=lambda row: editor_line_row_menu(row),
            selectable=True,
            on_selection_change=lambda rows: render_editor_lines_selection(rows),
            empty_text="اضغط «إضافة بند» أو «مسح باركود»",
            on_picker_free=lambda row, query: _on_editor_picker_free(row, query),
            on_barcode=lambda code: _barcode_from_scan(code),
            barcode_capture_anywhere=True,
        )
        total_text = ft.Text("0.00", size=20, weight=ft.FontWeight.BOLD)
        remaining_text = ft.Text("0.00", size=18, weight=ft.FontWeight.BOLD)
        paid_progress = ft.ProgressBar(value=0, color=Colors.SUCCESS, bgcolor=Colors.BACKGROUND_ALT, height=6, border_radius=6)

        def party_options() -> None:
            is_sale = type_dd.value == "sale"
            try:
                source = self.ctx.customers.list() if is_sale else self.ctx.suppliers.list()
            except Exception:
                source = customers if is_sale else suppliers
            party_dd.label = "العميل" if is_sale else "المورد"
            party_dd.set_choices([(str(p["id"]), p["name"]) for p in source])
            if existing and existing["type"] == type_dd.value:
                pid = existing.get("customer_id") if is_sale else existing.get("supplier_id")
                party_dd.value = str(pid) if pid else None
            elif party_dd.value and not any(str(p["id"]) == party_dd.value for p in source):
                party_dd.value = None

        def party_insight_text(is_sale: bool, party_id: int) -> str | None:
            return self._party_insight_text(is_sale, party_id)

        def _safe_update(control) -> None:
            # A control may not be attached to the page yet the first time
            # these run (e.g. the very first render before self.page.update()
            # has ever executed) -- same guard SegmentedToggle uses.
            try:
                control.update()
            except Exception:
                pass

        def update_party_insight() -> None:
            is_sale = type_dd.value == "sale"
            if not party_dd.value:
                party_insight.visible = False
                _safe_update(party_insight)
                return
            text = party_insight_text(is_sale, int(party_dd.value))
            if not text:
                party_insight.visible = False
                _safe_update(party_insight)
                return
            party_insight.content = ft.Row(
                [
                    ft.Icon(ft.Icons.LIGHTBULB_OUTLINE, size=15, color=Colors.PRIMARY),
                    ft.Text(text, size=11, color=Colors.PRIMARY_DARK, expand=True),
                ],
                spacing=8,
            )
            party_insight.padding = ft.padding.symmetric(horizontal=10, vertical=8)
            party_insight.bgcolor = Colors.PRIMARY_BG
            party_insight.border = ft.border.all(1, Colors.PRIMARY_BORDER)
            party_insight.border_radius = 10
            party_insight.visible = True
            _safe_update(party_insight)

        def suggestion_chip(item_row: dict, sub_label: str) -> ft.Container:
            item_id = int(item_row["id"])
            return ft.Container(
                ft.Column(
                    [
                        ft.Text(item_row["name"], size=11, weight=ft.FontWeight.W_600, color=Colors.TEXT_PRIMARY, max_lines=1),
                        ft.Text(sub_label, size=9, color=Colors.TEXT_SECONDARY),
                    ],
                    spacing=1, tight=True,
                ),
                padding=ft.padding.symmetric(horizontal=10, vertical=7),
                bgcolor=Colors.WHITE,
                border=ft.border.all(1, Colors.BORDER),
                border_radius=12,
                ink=True,
                on_click=lambda _, iid=item_id: add_or_bump_item(iid),
                width=130,
            )

        def refresh_suggestions(_=None) -> None:
            is_sale = type_dd.value == "sale"
            source: list[dict] = []
            if suggestions_mode["key"] == "history" and party_dd.value:
                source = self.ctx.items.purchased_by_party(type_dd.value or "sale", int(party_dd.value), limit=10)
            if not source:
                suggestions_mode["key"] = "best"
                source = best_sellers
            chips = []
            for row in source[:10]:
                if suggestions_mode["key"] == "history":
                    sub = f"اشتُري {int(row.get('times_bought') or 1)} مرة"
                else:
                    sub = "الأكثر مبيعًا" if is_sale else "متوفر"
                chips.append(suggestion_chip(row, sub))
            suggestions_row.controls = chips
            mode_row_controls = [mode_chip("الأكثر مبيعًا", "best")]
            if party_dd.value:
                mode_row_controls.append(mode_chip("مشترياته السابقة", "history"))
            suggestions_mode_row.controls = mode_row_controls
            suggestions_column.visible = bool(chips)
            _safe_update(suggestions_column)

        def set_suggestions_mode(key: str) -> None:
            suggestions_mode["key"] = key
            refresh_suggestions()

        def parse_number(control, label: str, allow_zero: bool = True) -> float:
            try:
                value = float(control.value or 0)
            except Exception as exc:
                raise ValueError(f"{label} غير صحيح") from exc
            if value < 0 or (not allow_zero and value <= 0):
                raise ValueError(f"{label} غير صحيح")
            return value

        def parse_money(control, label: str, allow_zero: bool = True) -> float:
            """Like ``parse_number`` but the field holds a displayed-currency figure -- convert to USD for storage."""
            try:
                display_value = float((control.value or "0").replace(",", ""))
            except Exception as exc:
                raise ValueError(f"{label} غير صحيح") from exc
            if display_value < 0 or (not allow_zero and display_value <= 0):
                raise ValueError(f"{label} غير صحيح")
            return currency.parse_display_input(control.value, self.ctx.settings)

        def recalc(_=None) -> None:
            total = 0.0
            for state in self.lines:
                try:
                    qty_value = float(state["qty"].value or 0)
                    price_value = float(state["price"].value or 0)
                    line_total = qty_value * price_value
                except Exception:
                    line_total = 0.0
                state["total"].value = currency.format_plain(line_total)
                total += line_total

            # Anonymous invoices are cash by definition: if no customer/supplier
            # is selected, Cashir settles the invoice in full automatically.
            # Restaurant mode allows saving an unpaid sale (open order) instead.
            restaurant_open = (type_dd.value or "sale") == "sale" and restaurant_settings.enabled(self.ctx.settings)
            cash_without_party = (not bool(party_dd.value)) and not restaurant_open
            paid.disabled = cash_without_party
            paid.label = "مدفوع نقدًا (تلقائي)" if cash_without_party else currency.amount_field_label("الدفعة الأولى", self.ctx.settings)
            if cash_without_party:
                paid.value = currency.format_display_input(total, self.ctx.settings)
                paid_value = total
            else:
                try:
                    paid_value = float(paid.value or 0)
                except Exception:
                    paid_value = 0.0
            total_text.value = currency.format_display_value(total, self.ctx.settings)
            remaining_text.value = currency.format_display_value(
                max(0, total - paid_value
                    - currency.row_display_value(existing, later_allocations, self.ctx.settings)),
                self.ctx.settings,
            )
            remaining_text.color = Colors.WHITE
            paid_progress.value = max(0.0, min(1.0, (paid_value / total))) if total > 1e-9 else 1.0
            self.page.update()

        def _derived_base_price(state: dict) -> tuple[float | None, str | None]:
            """Per-base-unit price (USD) derived from a sibling sub-unit.

            When the item itself carries no purchase/selling price but one of
            its sub-units has an explicit per-unit override (e.g. box =
            15000 with factor 1.5), the base-unit price is that override
            divided by its factor (15000 / 1.5 = 10000 per meter). Returns
            (price, unit name) or (None, None) when nothing can be derived.
            """
            key = "purchase_price" if type_dd.value == "purchase" else "selling_price"
            for row in (state.get("units") or {}).values():
                row = row or {}
                raw = row.get(key)
                if raw in (None, ""):
                    continue
                try:
                    price = float(raw)
                except (TypeError, ValueError):
                    continue
                if price <= 0:
                    continue
                try:
                    factor = float(row.get("conversion_factor") or 1)
                except (TypeError, ValueError):
                    continue
                if factor <= 0:
                    continue
                return price / factor, str(row.get("name") or "")
            return None, None

        def _fill_line_price(state: dict) -> None:
            """Smart price chain for one invoice line (display currency).

            1. explicit per-unit override of the chosen unit;
            2. item base price x the chosen unit's factor;
            3. derived base price (see _derived_base_price) x factor, with
               state["derived_from"] recording the source unit for the hint;
            4. zeroes when nothing is known (caller may warn, never blocks).
            """
            uid = int(state["unit"].value) if state["unit"].value else None
            urow = state.get("units", {}).get(uid) if uid else None
            key = "purchase_price" if type_dd.value == "purchase" else "selling_price"
            override = (urow or {}).get(key)
            if override not in (None, ""):
                state["price"].value = currency.format_plain(currency.to_display(float(override), currency.get_effective_rate(self.ctx.settings)))
                state["derived_from"] = None
                return
            try:
                base = float(state.get("base_price") or 0)
            except (TypeError, ValueError):
                base = 0.0
            factor = float(state.get("factor") or 1)
            if base > 0:
                state["price"].value = currency.format_plain(round(base * factor, currency.decimals_for(self.ctx.settings, "price")))
                state["derived_from"] = None
                return
            derived, dname = _derived_base_price(state)
            if derived is not None:
                state["price"].value = currency.format_plain(currency.to_display(derived * factor, currency.get_effective_rate(self.ctx.settings)))
                state["derived_from"] = dname
            else:
                state["price"].value = currency.format_plain(round(base * factor, currency.decimals_for(self.ctx.settings, "price")))
                state["derived_from"] = None

        def update_line_units(state: dict, selected_unit_id: int | None = None) -> None:
            unit_select = state["unit"]
            unit_select.options = []
            unit_select.value = None
            state["factor"] = 1.0
            if not state["item"].value:
                _safe_update(unit_select)
                return
            item_id_value = int(state["item"].value)
            units = self.ctx.items.units(item_id_value)
            state["units"] = {int(u["id"]): u for u in units}
            # قائمة منسدلة حقيقية (Dropdown) بدل الحقل البحثي: خيار واحد لكل وحدة.
            unit_select.options = [
                ft.dropdown.Option(key=str(u["id"]), text=f"{u['name']} × {self._qty(u['conversion_factor'])}")
                for u in units
            ]
            chosen = selected_unit_id if selected_unit_id in state["units"] else None
            if chosen is None and units:
                default_unit = _default_invoice_unit(units)
                chosen = int(default_unit["id"]) if default_unit else None
            if chosen is not None:
                unit_select.value = str(chosen)
                state["factor"] = float(state["units"][chosen]["conversion_factor"])
            _safe_update(unit_select)

        def item_changed(state: dict) -> None:
            if state["item"].value:
                item_row = item_map[int(state["item"].value)]
                state["description"].value = item_row["name"]
                base_price_usd = float(item_row["selling_price"] if type_dd.value == "sale" else item_row["purchase_price"])
                state["base_price"] = currency.display_price(base_price_usd, self.ctx.settings, rate=currency.get_effective_rate(self.ctx.settings))
                update_line_units(state)
                _fill_line_price(state)
            recalc()

        def unit_changed(state: dict) -> None:
            if state["unit"].value:
                uid = int(state["unit"].value)
                unit_row = state.get("units", {}).get(uid)
                state["factor"] = float(unit_row["conversion_factor"]) if unit_row else 1.0
                if state.get("base_price") is not None:
                    _fill_line_price(state)
            recalc()

        def remove_line(state: dict) -> None:
            if len(self.lines) <= 1:
                self.notify("يجب أن تحتوي الفاتورة على بند واحد على الأقل")
                return
            index = self.lines.index(state)
            self.lines.remove(state)
            if index < len(lines_grid.rows):
                lines_grid.remove_row(index)
            refresh_editor_lines_footer()
            recalc()

        def refresh_stock_badge(state: dict) -> None:
            badge = state.get("stock_badge")
            if badge is None:
                return
            if not invoice_settings.show_stock_badge(self.ctx.settings):
                badge.visible = False
                return
            item_id_value = state["item"].value
            show = False
            if type_dd.value == "sale" and item_id_value:
                item_row = item_map.get(int(item_id_value))
                if item_row and item_row.get("item_type") == "مخزون":
                    stock_qty = float(item_row.get("quantity") or 0)
                    if stock_qty <= LOW_STOCK_THRESHOLD:
                        label = "نفدت الكمية في المخزون" if stock_qty <= 0 else f"متبقي {self._qty(stock_qty)} فقط في المخزون"
                        badge.content = ft.Row(
                            [
                                ft.Icon(ft.Icons.WARNING_AMBER_ROUNDED, size=13, color=Colors.WARNING_DARKER),
                                ft.Text(label, size=10, color=Colors.WARNING_DARKER),
                            ],
                            spacing=5, tight=True,
                        )
                        badge.padding = ft.padding.symmetric(horizontal=8, vertical=4)
                        badge.bgcolor = Colors.WARNING_BG
                        badge.border_radius = 8
                        show = True
            badge.visible = show
            _safe_update(badge)

        def refresh_price_badge(state: dict) -> None:
            # بصمة السعر -- flags a purchase line whose price per base unit
            # is well off the item's recent history (same supplier first,
            # falling back to all suppliers). Purchase-only: sale prices are
            # the merchant's own choice, not something to second-guess here.
            badge = state.get("price_badge")
            if badge is None:
                return
            show = False
            if type_dd.value == "purchase" and state["item"].value:
                try:
                    price_usd = currency.parse_display_input(state["price"].value, self.ctx.settings)
                except Exception:
                    price_usd = None
                factor = float(state.get("factor") or 1)
                if price_usd is not None and price_usd >= 0 and factor > 0:
                    result = self.ctx.invoices.check_purchase_price(
                        item_id=int(state["item"].value),
                        unit_price=price_usd,
                        conversion_factor=factor,
                        supplier_id=int(party_dd.value) if party_dd.value else None,
                        exclude_invoice_id=self.editing_id,
                    )
                    if result.get("flag"):
                        badge.content = ft.Row(
                            [
                                ft.Icon(ft.Icons.PRICE_CHANGE_OUTLINED, size=13, color=Colors.WARNING_DARKER),
                                ft.Text(result["message"], size=10, color=Colors.WARNING_DARKER, expand=True),
                            ],
                            spacing=5, tight=True,
                        )
                        badge.padding = ft.padding.symmetric(horizontal=8, vertical=4)
                        badge.bgcolor = Colors.WARNING_BG
                        badge.border_radius = 8
                        show = True
            if not show and state.get("derived_from"):
                # Smart-price hint: the line price was derived from a sibling
                # sub-unit's override (e.g. per-meter price computed from the
                # box price), not typed by the user -- say so explicitly.
                try:
                    _pv = currency.parse_display_input(state["price"].value, self.ctx.settings)
                except Exception:
                    _pv = None
                if _pv:
                    badge.content = ft.Row(
                        [
                            ft.Icon(ft.Icons.INFO_OUTLINE, size=13, color=Colors.PRIMARY),
                            ft.Text(f"سعر مشتق من {state['derived_from']}", size=10, color=Colors.PRIMARY, expand=True),
                        ],
                        spacing=5, tight=True,
                    )
                    badge.padding = ft.padding.symmetric(horizontal=8, vertical=4)
                    badge.bgcolor = Colors.PRIMARY_BG
                    badge.border_radius = 8
                    show = True
            badge.visible = show
            _safe_update(badge)

        def add_line(initial: dict | None = None) -> None:
            initial = initial or {}
            initial_item = item_map.get(int(initial["item_id"])) if initial.get("item_id") else None
            state: dict = {
                "factor": float(initial.get("conversion_factor") or 1),
                "units": {},
                "derived_from": None,
                "base_price": (
                    currency.to_display(
                        float(initial_item["selling_price"] if type_dd.value == "sale" else initial_item["purchase_price"]),
                        currency.get_effective_rate(self.ctx.settings),
                    )
                    if initial_item else None
                ),
            }
            item_dd = SearchSelect(
                label="المادة / الخدمة",
                choices=[(str(i["id"]), i["name"]) for i in self._selectable_items(items, type_dd.value)],
                value=str(initial["item_id"]) if initial.get("item_id") else None,
            )
            description = SelectAllTextField(label="البيان", value=initial.get("description") or "")
            # قائمة منسدلة حقيقية بدل الحقل البحثي -- نقرة واحدة تُظهر كل الوحدات،
            # بنفس نمط القوائم المنسدلة في شاشات الأصناف والتقارير.
            unit_dd = ft.Dropdown(
                label="الوحدة",
                hint_text="اختر الوحدة",
                options=[],
                filled=True,
                bgcolor=Colors.BACKGROUND_ALT,
                border_radius=Radius.MD,
                border_color=Colors.BORDER,
            )
            qty = SelectAllTextField(label="الكمية", value=str(initial.get("quantity") or 1), keyboard_type=ft.KeyboardType.NUMBER)
            price = SmartAmountField(
                label=currency.amount_field_label("السعر", self.ctx.settings),
                value=currency.to_input_text(initial.get("unit_price") or 0, self.ctx.settings),
            )
            line_total = ft.Text("0.00", weight=ft.FontWeight.BOLD)
            stock_badge = ft.Container(visible=False)
            price_badge = ft.Container(visible=False)
            state.update({"item": item_dd, "description": description, "unit": unit_dd, "qty": qty, "price": price, "total": line_total, "stock_badge": stock_badge, "price_badge": price_badge})

            def bump_qty(delta: float) -> None:
                try:
                    current = float(qty.value or 0)
                except Exception:
                    current = 0.0
                new_value = max(0.0, current + delta)
                qty.value = str(int(new_value)) if new_value == int(new_value) else self._qty(new_value)
                qty.update()
                recalc()
                refresh_stock_badge(state)

            item_dd.on_change = lambda e: (item_changed(state), refresh_stock_badge(state), refresh_price_badge(state))
            unit_dd.on_change = lambda e: (unit_changed(state), refresh_price_badge(state))
            qty.on_change = lambda e: (recalc(), refresh_stock_badge(state))
            price.on_change = lambda e: (recalc(), refresh_price_badge(state))
            card = ft.Container(
                content=ft.Column(
                    [
                        ft.ResponsiveRow(
                            [
                                ft.Container(item_dd, col={"xs": 12, "md": 4}),
                                ft.Container(description, col={"xs": 12, "md": 4}),
                                ft.Container(unit_dd, col={"xs": 12, "md": 4}),
                            ]
                        ),
                        ft.ResponsiveRow(
                            [
                                ft.Container(
                                    ft.Row(
                                        [
                                            stepper_icon_button(ft.Icons.REMOVE_CIRCLE_OUTLINE, lambda e: bump_qty(-1), tooltip="إنقاص"),
                                            ft.Container(qty, expand=True),
                                            stepper_icon_button(ft.Icons.ADD_CIRCLE_OUTLINE, lambda e: bump_qty(1), tooltip="زيادة"),
                                        ],
                                        spacing=4, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                    ),
                                    col={"xs": 12, "md": 3},
                                ),
                                ft.Container(price, col={"xs": 5, "md": 3}),
                                ft.Container(
                                    ft.Column([ft.Text("الإجمالي", size=11, color=Colors.TEXT_SECONDARY), line_total], spacing=2),
                                    col={"xs": 8, "md": 3},
                                    padding=8,
                                ),
                                ft.Container(
                                    ft.IconButton(icon=ft.Icons.DELETE_OUTLINE, tooltip="حذف البند", on_click=lambda e: remove_line(state)),
                                    col={"xs": 4, "md": 3},
                                ),
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        stock_badge,
                        price_badge,
                    ],
                    spacing=4,
                ),
                padding=10,
                border=ft.border.all(1, Colors.BORDER_ALT),
                border_radius=12,
                bgcolor=Colors.WHITE,
                shadow=Shadow.SM,
            )
            state["card"] = card
            self.lines.append(state)
            lines_grid.add_row(grid_row_from_state(state))
            if initial.get("item_id"):
                update_line_units(state, int(initial["unit_id"]) if initial.get("unit_id") else None)
                # `price` above was seeded from initial.get("unit_price"), which
                # callers that only know the item (e.g. barcode scan-to-add)
                # don't have -- compute it the same way item_changed() would,
                # so a scanned line shows a real price and not "0.00".
                if not initial.get("unit_price") and state.get("base_price") is not None:
                    _fill_line_price(state)
            refresh_stock_badge(state)
            refresh_price_badge(state)
            sync_lines_grid()
            recalc()

        def add_or_bump_item(item_id: int, unit_id: int | None = None) -> str:
            # If this item already has a line on the invoice, bump its
            # quantity by one instead of adding a duplicate row -- matches
            # how a cashier expects repeated scans/taps of the same product
            # to behave at a real point of sale. A barcode matched to a
            # specific unit (e.g. a carton code) only merges with a line of
            # that same unit. Returns "bumped"/"added" so callers that want
            # scan feedback (see scan_to_add_line) can tell the two apart;
            # the manual item-picker call site below ignores the return value
            # and stays silent, same as before.
            existing_state = None
            for s in self.lines:
                if s["item"].value != str(item_id):
                    continue
                if unit_id is not None:
                    su = s.get("unit")
                    if not (su is not None and su.value and str(su.value) == str(int(unit_id))):
                        continue
                existing_state = s
                break
            if existing_state is not None:
                try:
                    existing_state["qty"].value = str(float(existing_state["qty"].value or 0) + 1)
                except Exception:
                    existing_state["qty"].value = "1"
                existing_state["qty"].update()
                recalc()
                sync_lines_grid()
                return "bumped"
            add_line({"item_id": item_id, "quantity": 1, "unit_id": unit_id})
            self.page.update()
            return "added"

        async def scan_to_add_line(_):
            if self.native_files is None:
                self.notify("مسح الباركود غير مهيأ في هذا البناء", kind="error")
                return
            try:
                code = await self.native_files.scan_barcode()
            except Exception as exc:
                self.notify(str(exc), kind="error")
                return
            if not code:
                return
            found = self.ctx.items.find_by_barcode(code)
            if not found:
                self.notify("لا توجد مادة بهذا الباركود", kind="error", sound_kind="barcode_error")
                return
            # Same audible/visual scan feedback as the POS screen's barcode
            # path (core/sound.py's dedicated "scan" tone, gated by the
            # same admin "الباركود" -> "طريقة إشعار المسح" setting) -- this
            # call site used to add the line completely silently, so a
            # successful scan into an invoice looked identical to a failed
            # one that just didn't show anything yet.
            status = add_or_bump_item(int(found["id"]), found.get("matched_unit_id"))
            if barcode_settings.scan_feedback_mode(self.ctx.settings) == "brief":
                self.notify("✔", kind="success", sound_kind="scan")
            elif status == "bumped":
                self.notify(f"✔ زيدت الكمية: {found['name']}", kind="success", sound_kind="scan")
            else:
                self.notify(f"✔ أُضيف: {found['name']}", kind="success", sound_kind="scan")

        # Scan-to-line for the full editor (see the table sheet note).
        def _barcode_from_scan(code: str) -> bool:
            found = self.ctx.items.find_by_barcode(code)
            if not found:
                self._offer_new_item(code, lambda item_id: add_or_bump_item(int(item_id)))
                return True
            add_or_bump_item(int(found["id"]), found.get("matched_unit_id"))
            if barcode_settings.scan_feedback_mode(self.ctx.settings) == "brief":
                self.notify("✔", kind="success", sound_kind="scan")
            else:
                self.notify(f"✔ أُضيف: {found['name']}", kind="success", sound_kind="scan")
            return True

        def _on_editor_picker_free(row_index: int, query: str) -> bool:
            if lines_grid.nav.key != "item":
                return False
            found = self.ctx.items.find_by_barcode(query)
            if found is not None:
                add_or_bump_item(int(found["id"]), found.get("matched_unit_id"))
                if barcode_settings.scan_feedback_mode(self.ctx.settings) == "brief":
                    self.notify("✔", kind="success", sound_kind="scan")
                else:
                    self.notify(f"✔ أُضيف: {found['name']}", kind="success", sound_kind="scan")
                return True
            if getattr(self, "_sheet_overlay_ctl", None) is not None:
                self._offer_new_item(query, lambda item_id: add_or_bump_item(int(item_id)), as_name=True)
            else:
                self.notify("لا توجد مادة بهذا الاسم — أضِفها من واجهة المواد", kind="warning")
            return True

        self.lines = []
        party_options()
        if existing:
            for line in existing["lines"]:
                add_line(line)
        elif prefill_lines:
            for line in prefill_lines:
                add_line(line)
            if not prefill_lines:
                add_line()
        else:
            add_line()
        # Optional party preselect (customer for sale / supplier for purchase)
        if party_id and not existing:
            try:
                party_dd.value = str(int(party_id))
                party_dd.update()
            except Exception:
                pass

        def type_changed(_):
            self.invoice_type = type_dd.value or "sale"
            party_options()
            # Prices are invoice-type dependent; refresh selected rows.
            for state in self.lines:
                if state["item"].value:
                    item_row = item_map[int(state["item"].value)]
                    base_price_usd = float(item_row["selling_price"] if type_dd.value == "sale" else item_row["purchase_price"])
                    state["base_price"] = currency.display_price(base_price_usd, self.ctx.settings, rate=currency.get_effective_rate(self.ctx.settings))
                    _fill_line_price(state)
                refresh_stock_badge(state)
                refresh_price_badge(state)
            update_party_insight()
            refresh_suggestions()
            recalc()

        def party_changed(_):
            # Supplier determines the price-history scope for purchase lines.
            for state in self.lines:
                refresh_price_badge(state)
            update_party_insight()
            refresh_suggestions()
            recalc()

        type_dd.on_change = type_changed
        party_dd.on_change = party_changed
        paid.on_change = recalc

        def save(_):
            try:
                inputs: list[InvoiceLineInput] = []
                for idx, state in enumerate(self.lines, start=1):
                    item_id_value = int(state["item"].value) if state["item"].value else None
                    unit_id_value = int(state["unit"].value) if state["unit"].value else None
                    inputs.append(
                        InvoiceLineInput(
                            description=(state["description"].value or "").strip(),
                            item_id=item_id_value,
                            unit_id=unit_id_value,
                            conversion_factor=float(state.get("factor") or 1),
                            quantity=parse_number(state["qty"], f"كمية البند {idx}", allow_zero=False),
                            unit_price=parse_money(state["price"], f"سعر البند {idx}"),
                        )
                    )
                # Margin guard for sale invoices (stored USD vs average cost)
                if (type_dd.value or "sale") == "sale" and not getattr(self, "_margin_override", False):
                    warnings = self._sale_margin_warnings(inputs, item_map)
                    if warnings:
                        self._margin_override = True
                        self.notify(
                            warnings[0] + " — احفظ مرة أخرى للتأكيد",
                            kind="warning",
                        )
                        return
                self._margin_override = False
                paid_value = parse_money(paid, "المبلغ المدفوع")
                common = dict(
                    invoice_type=type_dd.value or "sale",
                    lines=inputs,
                    customer_id=int(party_dd.value) if (type_dd.value == "sale" and party_dd.value) else None,
                    supplier_id=int(party_dd.value) if (type_dd.value == "purchase" and party_dd.value) else None,
                    invoice_date=(invoice_date.value or "").strip(),
                    reference=reference.value,
                    notes=notes.value,
                    paid_amount=paid_value,
                    allow_negative_stock=(
                        True
                        if (type_dd.value or "sale") == "sale"
                        and invoice_settings.allow_negative_stock(self.ctx.settings)
                        else None
                    ),
                    cashbox_id=int(cashbox_dd.value) if cashbox_dd.value else None,
                )
                if self.editing_id:
                    self.ctx.invoices.update_invoice(self.editing_id, **common)
                    saved_id = self.editing_id
                    message = f"تم تعديل الفاتورة #{self._display_invoice_number(saved_id)} وإعادة احتساب المخزون والأرصدة"
                else:
                    saved_id = self.ctx.invoices.create_invoice(**common)
                    message = f"تم حفظ الفاتورة #{self._display_invoice_number(saved_id)}"
                self.notify(message, sound_kind="save")
                self.show_center()
                if type_dd.value == "sale":
                    # PHASE10: sales move the two numbers on the home screen
                    # widget (today's total, cash) -- refresh it right away
                    # instead of waiting for the next periodic pass.
                    refresh_home_widget(self.page, self.native_files, self.ctx.dashboard, self.ctx.settings)
                if self.on_saved:
                    self.on_saved()
            except Exception as exc:
                self.notify(str(exc), kind="error")

        def open_bulk_lines_sheet(_=None) -> None:
            """Table-style quick entry for invoice lines.

            Reuses the editable DataGrid (same keys as every other table)
            with an inline searchable picker, so an item is never guessed
            by name. Chosen rows are applied through the
            exact ``add_line`` path the manual editor uses, so units,
            prices and the stock/price badges stay consistent.
            """
            previous_key_handler = getattr(self.page, "on_keyboard_event", None)
            rate = currency.get_effective_rate(self.ctx.settings)
            price_key = "selling_price" if (type_dd.value or self.invoice_type) == "sale" else "purchase_price"
            def default_display_price(item_row: dict) -> float:
                price_usd = float(item_row.get(price_key) or 0)
                return currency.display_price(price_usd, self.ctx.settings, rate=rate)

            def row_formatter(col, value, row):
                if col.key == "item":
                    if not value:
                        return "— اختر مادة —"
                    item_row = item_map.get(int(value))
                    return item_row["name"] if item_row else "—"
                if col.key == "price":
                    return currency.format_plain(value) if value else ""
                return None

            bulk_grid = DataGrid(
                columns=[
                    GridColumn("item", "المادة", width=220, editable=True, kind="picker"),
                    GridColumn("description", "البيان", width=220, editable=True),
                    GridColumn("qty", "الكمية", editable=True, kind="number", width=110, align="end"),
                    GridColumn("price", "السعر", editable=True, kind="money", width=150, align="end"),
                ],
                rows=[], page=self.page,
                row_height=36,
                center_cells=True,
                picker_options=lambda _col, _row: [
                    (int(item_row["id"]), item_row["name"])
                    for item_row in self._selectable_items(items, type_dd.value or self.invoice_type)
                ],
                on_cell_commit=lambda index, key, value: commit_bulk_cell(index, key, value),
                on_enter=lambda: apply_lines(),
                formatter=row_formatter,
                empty_text="اضغط «سطر جديد» لإضافة بنود",
            )

            def refresh_footer() -> None:
                """Live summary under the grid: picked rows + running total."""
                count = 0
                total = 0.0
                for row in bulk_grid.rows:
                    if not row.get("item"):
                        continue
                    count += 1
                    total += float(row.get("qty") or 0) * float(row.get("price") or 0)
                if not count:
                    bulk_grid.set_footer(None)
                    return
                bulk_grid.set_footer({
                    "item": f"{count} بند",
                    "price": currency.format_display_value(total, self.ctx.settings, with_symbol=False),
                })

            def commit_bulk_cell(index: int, key: str, value) -> None:
                if key == "item" and value:
                    row = bulk_grid.row_at(index) or {}
                    item_row = item_map.get(int(value))
                    if item_row is not None and not row.get("description"):
                        bulk_grid.set_cell(index, "description", item_row["name"], notify=False)
                    if item_row is not None and not row.get("price"):
                        bulk_grid.set_cell(index, "price", default_display_price(item_row), notify=False)
                refresh_footer()

            # One blank row by default (add more with «سطر جديد»).
            bulk_grid.add_row({"qty": 1})
            refresh_footer()

            def add_blank(_=None) -> None:
                bulk_grid.add_row({"qty": 1})
                sound.play(self.page, "line_add")

            def apply_lines(_=None) -> None:
                added = 0
                for row in bulk_grid.rows:
                    item_id = row.get("item")
                    if not item_id:
                        continue
                    try:
                        qty = float(row.get("qty") or 0)
                    except (TypeError, ValueError):
                        qty = 0.0
                    if qty <= 0:
                        continue
                    display_price = row.get("price") or 0
                    try:
                        unit_price_usd = currency.parse_display_input(str(display_price), self.ctx.settings) if display_price else 0.0
                    except Exception:
                        unit_price_usd = 0.0
                    add_line({
                        "item_id": int(item_id),
                        "description": row.get("description") or "",
                        "quantity": qty,
                        "unit_price": unit_price_usd,
                    })
                    added += 1
                if not added:
                    self.notify("أدخل مادة وكمية على الأقل", kind="error")
                    return
                close()
                self.notify(f"أُضيف {added} بند", kind="success")
                # add_line() appended cards to the editor behind the sheet;
                # repaint once the dismiss animation has been requested.
                try:
                    self.page.update()
                except Exception:
                    pass

            sheet, bulk_lines_w = sheets.new_desktop_sheet(self.page)
            sheet.on_dismiss = lambda e: setattr(self.page, "on_keyboard_event", previous_key_handler)

            def close(_=None) -> None:
                self._sheet_overlay_ctl = None
                self.page.close(sheet)
                # The grid took over the page's keyboard handler when built;
                # hand it back so the app's shortcuts keep working.
                self.page.on_keyboard_event = previous_key_handler

            sheet_h = sheets.sheet_height(self.page, sheets.TABLE_HEIGHT_RATIO, min_height=480)
            _bulk_overlay = ft.Container(
                visible=False, width=bulk_lines_w, height=sheet_h,
                bgcolor=ft.Colors.with_opacity(0.4, ft.Colors.BLACK),
                alignment=ft.alignment.center, on_click=lambda _=None: None,
            )
            self._sheet_overlay_ctl = _bulk_overlay
            _bulk_base = sheets.sheet_frame(
                ft.Column(
                    [
                        sheets.sheet_handle(),
                        ft.Row(
                            [
                                ft.Container(ft.Icon(ft.Icons.VIEW_LIST_OUTLINED, color=Colors.PRIMARY, size=20), width=40, height=40, alignment=ft.alignment.center, bgcolor=Colors.PRIMARY_BG, border_radius=12),
                                ft.Column(
                                    [
                                        ft.Text("إدخال سريع (جدول)", size=17, weight=ft.FontWeight.BOLD),
                                        ft.Text("اختر المادة لكل سطر ثم أدخل الكمية والسعر", size=11, color=Colors.TEXT_SECONDARY),
                                    ],
                                    spacing=1, expand=True,
                                ),
                                header_close_button(close),
                            ],
                            spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        ft.Row(
                            [
                                ft.FilledButton("سطر جديد", icon=ft.Icons.ADD, on_click=add_blank),
                                ft.Text("Enter للبحث والاختيار • Tab للتنقل • Shift+الأسهم لتحديد نطاق • Ctrl+C/V نسخ/لصق • Ctrl+Z/Y تراجع/إعادة", size=10, color=Colors.TEXT_SECONDARY, expand=True),
                            ],
                            spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        sheets.table_body(bulk_grid),
                        ft.Row(
                            [
                                ft.Container(expand=True),
                                ft.FilledButton("إضافة للفاتورة", icon=ft.Icons.PLAYLIST_ADD, on_click=apply_lines),
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                    ],
                    spacing=12, horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                ),
                width=bulk_lines_w,
                height=sheet_h,
            )
            sheet.content = ft.Stack([_bulk_base, _bulk_overlay], width=bulk_lines_w, height=sheet_h)
            self.page.open(sheet)

        def toggle_editor_column(key: str) -> None:
            if key in line_hidden_state["keys"]:
                line_hidden_state["keys"].discard(key)
            else:
                line_hidden_state["keys"].add(key)
            self.ctx.settings.set(
                "ui.invoice_editor_hidden_columns",
                ",".join(sorted(line_hidden_state["keys"])),
            )
            lines_grid.set_hidden_keys(line_hidden_state["keys"])
            editor_columns_button.items = editor_column_menu_items()
            editor_columns_button.update()
            self.page.update()

        def editor_column_menu_items() -> list:
            return [
                ft.PopupMenuItem(
                    text=col.label,
                    checked=col.key not in line_hidden_state["keys"],
                    on_click=lambda _, key=col.key: toggle_editor_column(key),
                )
                for col in line_columns
            ]

        def toggle_editor_density(_=None) -> None:
            compact = not line_density_state["compact"]
            line_density_state["compact"] = compact
            lines_grid.set_row_height(36 if compact else 48)
            editor_density_button.icon = ft.Icons.DENSITY_SMALL if compact else ft.Icons.DENSITY_MEDIUM
            editor_density_button.tooltip = "عرض مريح" if compact else "عرض مضغوط"
            self.ctx.settings.set("ui.invoice_editor_density", "compact" if compact else "comfortable")
            self.page.update()

        async def export_editor_lines_csv(_=None) -> None:
            rows = [row for row in lines_grid.rows if row.get("item")]
            if not rows:
                self.notify("لا توجد بنود جاهزة للتصدير", kind="warning")
                return
            if self.native_files is None:
                self.notify("تصدير الملفات غير مهيأ في هذا البناء", kind="error")
                return
            try:
                path = Path(tempfile.gettempdir()) / f"nano_invoice_{self.editing_id or 'draft'}_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
                with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                    writer = _csv.writer(fh)
                    writer.writerow(["المادة", "البيان", "الوحدة", "الكمية", "السعر", "الإجمالي"])
                    for row in rows:
                        item_row = item_map.get(int(row["item"])) or {}
                        writer.writerow([
                            item_row.get("name") or "",
                            row.get("description") or "",
                            _grid_unit_name(row.get("unit"), row) or "",
                            row.get("qty") or 0,
                            currency.format_display_value(float(row.get("price") or 0), self.ctx.settings),
                            currency.format_display_value(
                                float(row.get("qty") or 0) * float(row.get("price") or 0),
                                self.ctx.settings,
                            ),
                        ])
                await self.native_files.share_file(
                    str(path),
                    mime_type="text/csv",
                    subject="تصدير بنود الفاتورة",
                )
                self.notify("تم تجهيز ملف CSV لبنود الفاتورة")
            except Exception as exc:
                self.notify(str(exc), kind="error")

        editor_columns_button = ft.PopupMenuButton(
            icon=ft.Icons.VIEW_COLUMN,
            tooltip="إظهار/إخفاء الأعمدة",
            items=editor_column_menu_items(),
        )
        editor_density_button = ft.IconButton(
            icon=ft.Icons.DENSITY_SMALL if line_density_state["compact"] else ft.Icons.DENSITY_MEDIUM,
            tooltip="عرض مريح" if line_density_state["compact"] else "عرض مضغوط",
            on_click=toggle_editor_density,
        )
        editor_export_button = ft.IconButton(
            icon=ft.Icons.FILE_DOWNLOAD_OUTLINED,
            tooltip="تصدير البنود الجاهزة CSV",
            on_click=export_editor_lines_csv,
        )

        # Body scrolls; totals + save stay pinned in a sticky footer below it
        # so they're always visible even on a long line-item list, instead
        # of disappearing off the bottom of one long scrollable column.
        # Sticky top: back button + buy/sell toggle stay reachable no matter
        # how far the body is scrolled, instead of scrolling away with the
        # line items below them.
        sticky_top = ft.Container(
            ft.Column(
                [
                    ft.Row(
                        [
                            ft.OutlinedButton("رجوع للفواتير", icon=ft.Icons.ARROW_FORWARD, on_click=lambda _: self.show_center()),
                            ft.Container(
                                ft.Text("نقدي تلقائيًا عند عدم اختيار عميل / مورد", size=10, color=Colors.PRIMARY, weight=ft.FontWeight.W_600),
                                padding=ft.padding.symmetric(horizontal=10, vertical=7), bgcolor=Colors.PRIMARY_BG, border_radius=14,
                            ),
                        ],
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN, scroll=ft.ScrollMode.AUTO,
                    ),
                    type_dd,
                ],
                spacing=10,
            ),
            padding=ft.padding.only(left=16, right=16, top=12, bottom=8),
            bgcolor=Colors.WHITE,
            border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
        )

        invoice_details = ft.Container(
            ft.Column(
                [
                    ft.Text("بيانات الفاتورة", size=13, weight=ft.FontWeight.W_600, color=Colors.TEXT_SECONDARY),
                    ft.ResponsiveRow(
                        [
                            ft.Container(
                                ft.Row(
                                    [
                                        ft.Column([party_dd, party_insight], spacing=6, expand=True),
                                        ft.IconButton(
                                            icon=ft.Icons.PERSON_ADD_ALT_1_OUTLINED,
                                            tooltip="إضافة عميل أو مورد جديد",
                                            icon_color=Colors.PRIMARY,
                                            on_click=lambda _=None: self._open_create_party_dialog(
                                                (type_dd.value or "sale") == "sale",
                                                lambda pid: (party_options(), setattr(party_dd, "value", str(pid)), party_changed(None)),
                                            ),
                                        ),
                                    ],
                                    spacing=4, vertical_alignment=ft.CrossAxisAlignment.START,
                                ),
                                col={"xs": 12, "md": 5},
                            ),
                            ft.Container(invoice_date, col={"xs": 6, "md": 2}),
                            ft.Container(reference, col={"xs": 6, "md": 3}),
                        ],
                        spacing=8,
                    ),
                ],
                spacing=8,
                tight=True,
            ),
            padding=14,
            bgcolor=Colors.WHITE,
            border=ft.border.all(1, Colors.BORDER),
            border_radius=Radius.MD,
        )
        notes_section = ft.Container(
            ft.Column(
                [
                    ft.Text("ملاحظات الفاتورة", size=13, weight=ft.FontWeight.W_600, color=Colors.TEXT_SECONDARY),
                    notes,
                ],
                spacing=7,
                tight=True,
            ),
            padding=14,
            bgcolor=Colors.WHITE,
            border=ft.border.all(1, Colors.BORDER),
            border_radius=Radius.MD,
        )

        scroll_body = ft.Column(
            [
                invoice_details,
                notes_section,
                ft.Row(
                    [
                        ft.Text("بنود الفاتورة", size=18, weight=ft.FontWeight.BOLD, expand=True),
                        ft.OutlinedButton("مسح باركود", icon=ft.Icons.QR_CODE_SCANNER, on_click=scan_to_add_line, visible=supports("barcode_camera_scan")),
                        ft.OutlinedButton("إدخال سريع (جدول)", icon=ft.Icons.VIEW_LIST_OUTLINED, on_click=open_bulk_lines_sheet),
                        ft.OutlinedButton("إضافة بند", icon=ft.Icons.ADD, on_click=lambda _: add_line()),
                        editor_columns_button,
                        editor_density_button,
                        editor_export_button,
                    ]
                ),
                suggestions_column,
                lines_selection_bar,
                ft.Container(lines_grid, height=max(260, min(460, int(int(self.page.height or 800) * 0.46))), border=ft.border.all(1, Colors.BORDER), border_radius=Radius.MD),
                paid,
                cashbox_dd,
                ft.Text(
                    "عند تعديل أو حذف فاتورة تاريخية يعاد احتساب التكلفة المتوسطة، تكلفة المبيعات، المخزون والذمم داخل Transaction واحدة.",
                    size=11,
                    color=Colors.TEXT_SECONDARY,
                ),
                ft.Container(height=8),
            ],
            spacing=12,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )

        sticky_bar = ft.Container(
            ft.Column(
                [
                    paid_progress,
                    ft.Row(
                        [
                            amount_chip_frame(total_text, role="primary", label="إجمالي الفاتورة", icon=ft.Icons.RECEIPT_LONG_OUTLINED, expand=True),
                            amount_chip_frame(remaining_text, role="due", label="المتبقي", icon=ft.Icons.SCHEDULE, expand=True),
                            ft.FilledButton(
                                "حفظ التعديلات" if self.editing_id else "حفظ الفاتورة",
                                icon=ft.Icons.SAVE_OUTLINED,
                                on_click=save,
                                height=46,
                            ),
                        ],
                        spacing=10,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                ],
                spacing=8,
            ),
            padding=ft.padding.only(left=16, right=16, top=10, bottom=12),
            bgcolor=Colors.WHITE,
            border=ft.border.only(top=ft.BorderSide(1, Colors.BORDER)),
            shadow=Shadow.LG,
        )

        self.content.content = ft.Column([sticky_top, scroll_body, sticky_bar], spacing=0, expand=True)
        update_party_insight()
        refresh_suggestions()
        recalc()
