from __future__ import annotations

import csv as _csv
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

import flet as ft

from nano_offline.core.toast import toast

from nano_offline.components import SearchSelect, SelectAllTextField, ExpandingSearchField, SmartAmountField, SmartDateField, DateChip, empty_state, kpi_card, new_form_sheet, render_form_sheet, metric_row, metric_controls, DataGrid, GridColumn
from nano_offline.components.column_visibility import ColumnVisibility
from nano_offline.components.buttons import danger_button, primary_button, secondary_button
from nano_offline.components.money_text import money_row
from nano_offline.components import sheets
from nano_offline.components.amount_chip import amount_chip
from nano_offline.components.detail_panel import DetailPanel
from nano_offline.components.tab_strip import make_tab_item, tab_bar
from nano_offline.components.filter_bar import filter_bar, period_dates, preset_select, toolbar_row
from nano_offline.components.detail_sheet import (
    detail_kv,
    detail_section,
    detail_sheet_content,
    detail_table,
)
from nano_offline.components.print_profile import apply_print_profile, open_print_profile_dialog
from nano_offline.services.statement_service import StatementService
from nano_offline.core.theme import Colors, Radius, Shadow
from nano_offline.core import detail_view_settings as dv
from nano_offline.core import currency
from nano_offline.core import privacy
from nano_offline.presenters import money_presenter
from nano_offline.core.platform_capabilities import feature_status
from nano_offline.core.expiring import invalidate_insights
from nano_offline.core.home_widget import refresh_home_widget


# Compatibility terminology: «سند دفع» هو نفسه «سند صرف» في الإصدارات السابقة.


def _make_scroll_loader():
    """Infinite-scroll glue: a throttled dispatcher the grid calls near the
    bottom, which runs whatever ``load_more`` the last refresh published."""
    gate = {"fn": None, "t": 0.0}

    def _load() -> None:
        fn = gate["fn"]
        if fn is None:
            return
        now = time.monotonic()
        if now - gate["t"] < 0.35:
            return
        gate["t"] = now
        try:
            fn()
        except Exception:
            pass

    return gate, _load


def _grid_density_button(page, settings, grid, key: str) -> ft.IconButton:
    """A persisted density toggle that resizes one finance grid's rows.

    Brings the read-only finance tables in line with the list grids elsewhere
    (vouchers/expenses/invoices) which already expose comfortable/compact.
    """
    compact = {"v": settings.get(f"ui.finance_{key}_density", "comfortable") == "compact"}
    button = ft.IconButton(
        icon=ft.Icons.DENSITY_SMALL if compact["v"] else ft.Icons.DENSITY_MEDIUM,
        tooltip="عرض مريح" if compact["v"] else "عرض مضغوط",
    )

    def apply() -> None:
        grid.set_row_height(36 if compact["v"] else 48)
        button.icon = ft.Icons.DENSITY_SMALL if compact["v"] else ft.Icons.DENSITY_MEDIUM
        button.tooltip = "عرض مريح" if compact["v"] else "عرض مضغوط"

    def toggle(_=None) -> None:
        compact["v"] = not compact["v"]
        apply()
        settings.set(f"ui.finance_{key}_density", "compact" if compact["v"] else "comfortable")
        page.update()

    button.on_click = toggle
    apply()
    return button


def _grid_columns_button(page, settings, grid, columns, key: str) -> ft.Control:
    """A persisted show/hide-columns menu wired to one finance grid."""
    visibility = ColumnVisibility(
        columns=columns,
        settings=settings,
        preference_key=f"ui.finance_{key}_hidden_columns",
        on_change=lambda: (grid.set_hidden_keys(visibility.hidden_keys), page.update()),
    )
    try:
        grid.set_hidden_keys(visibility.hidden_keys)
    except Exception:
        pass
    return visibility.button()

# Desktop grid columns for the vouchers screen (قبض/دفع). Both the
# allocated and unallocated shares are shown side by side so the
# "على الحساب" leftovers that need follow-up are one glance away.
VOUCHER_GRID_COLUMNS = [
    GridColumn("id", "السند", width=80, align="center", kind="number", tooltip="رقم السند — اضغط للترتيب"),
    GridColumn("voucher_type", "النوع", width=80, align="center", kind="badge", tooltip="قبض (من الحساب) أو دفع (إلى الحساب)"),
    GridColumn("party_name", "الحساب", tooltip="الطرف المرتبط بالسند — نقدي عند عدم التحديد"),
    GridColumn("voucher_date", "التاريخ", width=98, align="center", tooltip="تاريخ السند — يُخفى تلقائيًا على الشاشات الضيقة"),
    GridColumn(
        "amount", "المبلغ", width=110, align="end", kind="money",
        color_role=lambda _value, row: "success" if row.get("voucher_type") == "receipt" else "danger",
        tooltip="قيمة السند الإجمالية",
    ),
    GridColumn("allocated_amount", "موزّع", width=100, align="end", kind="money", tooltip="الجزء الموزّع على فواتير"),
    GridColumn(
        "unallocated_amount", "على الحساب", width=110, align="end", kind="money",
        color_role=lambda value, _row: "warning" if float(value or 0) > 0 else None,
        tooltip="رصيد غير موزّع — الصف مُظلَّل عند وجوده",
    ),
]

# Desktop grid columns for the expenses screen.
EXPENSE_GRID_COLUMNS = [
    GridColumn("description", "البيان", tooltip="وصف المصروف — اضغط للترتيب"),
    GridColumn("category_name", "التصنيف", width=140, align="center", kind="badge", tooltip="تصنيف المصروف"),
    GridColumn("expense_date", "التاريخ", width=100, align="center", tooltip="تاريخ المصروف"),
    GridColumn("reference", "المرجع", width=130, tooltip="رقم أو مرجع المستند — يُخفى تلقائيًا على الشاشات الضيقة"),
    GridColumn("_receipt", "الإيصال", width=80, align="center", kind="badge", sortable=False, tooltip="صورة إيصال مرفقة"),
    GridColumn("amount", "المبلغ", width=120, align="end", kind="money", color_role="danger", tooltip="قيمة المصروف"),
]

PARTY_STATEMENT_GRID_COLUMNS = [
    GridColumn("entry_date", "التاريخ", width=105, align="center"),
    GridColumn("source_label", "المصدر", width=95, align="center", kind="badge"),
    GridColumn("description", "البيان"),
    GridColumn("debit", "مدين", width=115, align="end", kind="money"),
    GridColumn("credit", "دائن", width=115, align="end", kind="money"),
    GridColumn("movement", "الحركة", width=115, align="end", kind="money"),
    GridColumn("balance", "الرصيد", width=125, align="end", kind="money"),
]

LEDGER_GRID_COLUMNS = [
    GridColumn("entry_date", "التاريخ", width=105, align="center"),
    GridColumn("source_label", "المصدر", width=95, align="center", kind="badge"),
    GridColumn("party_name", "الطرف", width=170),
    GridColumn("description", "البيان"),
    GridColumn("debit", "مدين", width=115, align="end", kind="money"),
    GridColumn("credit", "دائن", width=115, align="end", kind="money"),
    GridColumn("movement", "الحركة", width=115, align="end", kind="money"),
    GridColumn("balance", "الرصيد", width=125, align="end", kind="money"),
]

TRIAL_BALANCE_GRID_COLUMNS = [
    GridColumn("code", "الحساب", width=100, align="center"),
    GridColumn("label", "اسم الحساب"),
    GridColumn("debit", "مدين", width=145, align="end", kind="money"),
    GridColumn("credit", "دائن", width=145, align="end", kind="money"),
    GridColumn("balance", "الرصيد", width=145, align="end", kind="money"),
]

COLLECTION_GRID_COLUMNS = [
    GridColumn("invoice_id", "الفاتورة", width=85, align="center", kind="number"),
    GridColumn("party_name", "العميل"),
    GridColumn("invoice_date", "تاريخ الفاتورة", width=110, align="center"),
    GridColumn("due_date", "الاستحقاق", width=110, align="center"),
    GridColumn("days_until_due", "أيام للاستحقاق", width=110, align="center", kind="number"),
    GridColumn("remaining_amount", "المتبقي", width=130, align="end", kind="money", color_role="warning"),
]

COMMITMENT_GRID_COLUMNS = [
    GridColumn("invoice_id", "الفاتورة", width=85, align="center", kind="number"),
    GridColumn("invoice_type", "النوع", width=95, align="center", kind="badge"),
    GridColumn("party_name", "الحساب"),
    GridColumn("due_date", "الاستحقاق", width=110, align="center"),
    GridColumn("days_until_due", "أيام", width=70, align="center", kind="number"),
    GridColumn("remaining_amount", "المتبقي", width=130, align="end", kind="money", color_role="warning"),
]

ANOMALY_GRID_COLUMNS = [
    GridColumn("category", "التصنيف"),
    GridColumn("current_month_to_date", "هذا الشهر", width=130, align="end", kind="money"),
    GridColumn("expected_to_date", "المتوقع", width=130, align="end", kind="money"),
    GridColumn("difference", "الزيادة", width=130, align="end", kind="money", color_role="danger"),
    GridColumn("increase_percent", "نسبة الزيادة", width=110, align="end", kind="number", color_role="danger"),
]


def _detail_chip(icon, label: str, value: str) -> ft.Control:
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

class FinanceCenter:
    def __init__(self, page: ft.Page, ctx, content: ft.Container, on_changed=None, native_files=None, on_title_change=None, on_open_invoice=None, on_context_actions=None):
        self.page = page
        self.ctx = ctx
        self.content = content
        self.on_changed = on_changed
        self.native_files = native_files
        self.on_title_change = on_title_change
        # Drill-down from statement rows into the source document --
        # wired in main.py to the invoice center (same pattern as
        # parties_view's on_open_receipt/on_open_payment callbacks).
        self.on_open_invoice = on_open_invoice
        # Publishes this section's contextual ribbon actions while finance is
        # on screen (سند قبض / سند دفع / سند مصروف).
        self.on_context_actions = on_context_actions
        self._active_finance_view: str | None = None

    @property
    def is_vouchers_view(self) -> bool:
        return self._active_finance_view == "vouchers"

    def money(self, value) -> str:
        return privacy.money_ctx(value, self.ctx)

    def _row_display(self, row, value) -> str:
        """Per-row historical display amount (each document at its own rate)."""
        return money_presenter.row_display(
            row, value, self.ctx.settings,
            masked=privacy.hidden(self.ctx), mask_text=privacy.MASK_TEXT,
        )

    def _disp(self, value) -> str:
        """Format an already-display-currency (historical) amount; mask in safe mode."""
        return money_presenter.display(
            value, self.ctx.settings,
            masked=privacy.hidden(self.ctx), mask_text=privacy.MASK_TEXT,
        )

    def notify(self, text: str, kind: str | None = None, sound_kind: str | None = None) -> None:
        toast(self.page, text, kind=kind, sound_kind=sound_kind)

    def _changed(self) -> None:
        # Vouchers/expenses feed the dashboard's cached advisory block
        # (receivables pulse, alerts); drop the cache on every write.
        invalidate_insights()
        if self.on_changed:
            self.on_changed()

    def _set_header(self, title: str, subtitle: str = "") -> None:
        if self.on_title_change:
            self.on_title_change(title, subtitle)

    def _clear_context_actions(self) -> None:
        if self.on_context_actions:
            self.on_context_actions([])

    def _nav_chip(self, label: str, icon, *, active: bool, on_click) -> ft.Container:
        # Embedded underline tab (see components/tab_strip) instead of a pill
        # button, so the section switcher reads as page tabs.
        return make_tab_item(label, icon, active=active, on_click=on_click, size=11)

    def _section_nav(self, active: str) -> ft.Row:
        items = [
            ("overview", "المؤشرات المالية", ft.Icons.QUERY_STATS_OUTLINED, self.show_overview),
            ("vouchers", "السندات", ft.Icons.RECEIPT_LONG_OUTLINED, self.show_vouchers),
            ("expenses", "المصروفات", ft.Icons.PAYMENTS_OUTLINED, self.show_expenses),
            ("customers", "كشف العملاء", ft.Icons.PEOPLE_ALT_OUTLINED, lambda: self.show_statements("customer")),
            ("suppliers", "كشف الموردين", ft.Icons.LOCAL_SHIPPING_OUTLINED, lambda: self.show_statements("supplier")),
            ("ledger", "دفتر الأستاذ", ft.Icons.DESCRIPTION_OUTLINED, self.show_ledger),
        ]
        return tab_bar([
            self._nav_chip(label, icon, active=key == active, on_click=action)
            for key, label, icon, action in items
        ])

    def _summary_toggle(self, summary: ft.Control) -> ft.OutlinedButton:
        # Finance summaries start hidden so the tables get the space; a tap
        # reveals them. (Was default-visible, which buried the grids.)
        visible = {"value": self.ctx.settings.get("ui.finance_summary_visible", "false").strip().lower() in ("1", "true", "yes", "on")}
        summary.visible = visible["value"]

        def toggle(_=None):
            visible["value"] = not visible["value"]
            summary.visible = visible["value"]
            self.ctx.settings.set("ui.finance_summary_visible", str(visible["value"]).lower())
            button.text = "إخفاء الملخص" if visible["value"] else "إظهار الملخص"
            button.icon = ft.Icons.VISIBILITY_OFF_OUTLINED if visible["value"] else ft.Icons.INSIGHTS_OUTLINED
            self.page.update()

        button = ft.OutlinedButton(
            "إخفاء الملخص" if visible["value"] else "إظهار الملخص",
            icon=ft.Icons.VISIBILITY_OFF_OUTLINED if visible["value"] else ft.Icons.INSIGHTS_OUTLINED,
            on_click=toggle,
        )
        return button

    def show_center(self) -> None:
        self.show_vouchers()

    def show_overview(self) -> None:
        self._clear_context_actions()
        self._active_finance_view = "overview"
        self._set_header("المؤشرات المالية", "أولوية التحصيل، الالتزامات المستحقة، ومراجعة الصندوق")
        today = date.today().isoformat()
        collections = self.ctx.reports.collection_priorities(as_of=today)
        commitments = self.ctx.reports.cash_commitments(as_of=today)
        anomalies = self.ctx.reports.expense_anomalies(as_of=today)
        last_close = self.ctx.cash_day_close.last_close()

        def sort_overview_grid(grid, rows: list[dict], key: str | None, direction: str | None) -> None:
            ordered = list(rows)
            if key:
                numeric = {
                    "invoice_id", "days_overdue", "days_until_due", "remaining_amount",
                    "current_month_to_date",
                    "expected_to_date", "difference", "increase_percent",
                }
                ordered.sort(
                    key=lambda row: (
                        float(row.get(key) or 0) if key in numeric
                        else str(row.get(key) or "")
                    ),
                    reverse=direction == "desc",
                )
            grid.set_rows(ordered)

        _fmt = self._disp
        summary = metric_row([
            kpi_card("ذمم العملاء", _fmt(collections.get("total_outstanding_display", collections["total_outstanding"])),
                     ft.Icons.PEOPLE_ALT_OUTLINED, Colors.PRIMARY),
            kpi_card("متأخر للتحصيل", _fmt(collections.get("overdue_total_display", collections["overdue_total"])),
                     ft.Icons.SCHEDULE, Colors.DANGER_DARK),
            kpi_card("رصيد الصندوق", _fmt(commitments.get("book_cash_display", commitments["book_cash"])),
                     ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, Colors.SUCCESS),
            kpi_card("صافي الاستحقاق خلال 7 أيام", _fmt(commitments.get("net_next_7_days_display", commitments["net_next_7_days"])),
                     ft.Icons.EVENT_NOTE_OUTLINED, Colors.WARNING_DARK),
            kpi_card("صافي الاستحقاق خلال 30 يومًا", _fmt(commitments.get("net_next_30_days_display", commitments["net_next_30_days"])),
                     ft.Icons.CALENDAR_MONTH_OUTLINED, Colors.PURPLE),
            kpi_card("مصروفات تستحق المراجعة", str(len(anomalies["anomalies"])),
                     ft.Icons.TRENDING_UP, Colors.ORANGE),
        ], spacing=8, page=self.page)
        summary_toggle = self._summary_toggle(summary)

        collection_grid = DataGrid(
            layout_page=self.page,
            columns=COLLECTION_GRID_COLUMNS,
            rows=collections["invoices"],
            viewport_height=250,
            boxed=True,
            center_cells=True,
            on_sort=lambda key, direction: sort_overview_grid(
                collection_grid, collections["invoices"], key, direction
            ),
            empty_text="لا توجد ذمم مفتوحة",
            activate_tooltip="فتح الفاتورة",
            on_row_activate=lambda row: self.on_open_invoice(int(row["invoice_id"]))
            if self.on_open_invoice else None,
            on_row_menu=lambda row: [
                ("فتح الفاتورة", ft.Icons.OPEN_IN_NEW_ROUNDED,
                 lambda selected=row: self.on_open_invoice(int(selected["invoice_id"])))
            ] if self.on_open_invoice else [],
            row_bg=lambda row: (
                Colors.DANGER_BG if row.get("due_status") == "overdue"
                else Colors.WARNING_BG if row.get("due_status") == "due_today"
                else None
            ),
            formatter=lambda col, value, row: (
                self._disp(currency.row_display_value({}, value, self.ctx.settings)) if col.key == "remaining_amount"
                else self._row_display(row, value) if col.kind == "money"
                else "بلا تاريخ استحقاق" if col.key == "due_date" and not value
                else f"{value:+d}" if col.key == "days_until_due" and value is not None
                else str(value or "—")
            ),
        )
        commitment_grid = DataGrid(
            layout_page=self.page,
            columns=COMMITMENT_GRID_COLUMNS,
            rows=commitments["rows"],
            viewport_height=250,
            boxed=True,
            center_cells=True,
            on_sort=lambda key, direction: sort_overview_grid(
                commitment_grid, commitments["rows"], key, direction
            ),
            empty_text="لا توجد فواتير بتاريخ استحقاق معلوم",
            activate_tooltip="فتح الفاتورة",
            on_row_activate=lambda row: self.on_open_invoice(int(row["invoice_id"]))
            if self.on_open_invoice else None,
            on_row_menu=lambda row: [
                ("فتح الفاتورة", ft.Icons.OPEN_IN_NEW_ROUNDED,
                 lambda selected=row: self.on_open_invoice(int(selected["invoice_id"])))
            ] if self.on_open_invoice else [],
            formatter=lambda col, value, row: (
                self._disp(currency.row_display_value({}, value, self.ctx.settings)) if col.key == "remaining_amount"
                else self._row_display(row, value) if col.kind == "money"
                else ("بيع — قبض متوقع" if value == "sale" else "شراء — دفع متوقع")
                if col.key == "invoice_type"
                else f"{value:+d}" if col.key == "days_until_due" and value is not None
                else str(value or "—")
            ),
            row_bg=lambda row: Colors.DANGER_BG if int(row.get("days_until_due") or 0) < 0 else None,
        )
        anomaly_grid = DataGrid(
            layout_page=self.page,
            columns=ANOMALY_GRID_COLUMNS,
            rows=anomalies["anomalies"],
            viewport_height=210,
            boxed=True,
            center_cells=True,
            on_sort=lambda key, direction: sort_overview_grid(
                anomaly_grid, anomalies["anomalies"], key, direction
            ),
            empty_text="لا توجد زيادة غير معتادة وفق المقارنة المتاحة",
            formatter=lambda col, value, row: (
                self._row_display(row, value) if col.kind == "money"
                else f"{float(value):.0f}%" if col.key == "increase_percent" and value is not None
                else "جديد" if col.key == "increase_percent" and value is None
                else str(value or "—")
            ),
        )

        close_note = (
            f"آخر إغلاق {last_close.get('date', '—')} — الفرق عند الإغلاق "
            f"{self.money(last_close.get('variance', 0))}"
            if last_close else "لم يُسجّل إغلاق للصندوق بعد."
        )
        dated_note = (
            f"الاستحقاقات مبنية على مدد السداد المحددة لكل فاتورة. "
            f"دون تاريخ استحقاق: {commitments['undated_invoice_count']} فاتورة؛ "
            "لن تُدرج في صافي الاستحقاق."
        )

        async def export_finance_snapshot(_=None):
            if self.native_files is None:
                self.notify("تصدير الملفات غير مهيأ في هذا البناء", kind="error")
                return
            try:
                path = Path(tempfile.gettempdir()) / f"nano_finance_overview_{datetime.now():%Y%m%d_%H%M%S}.csv"
                with open(path, "w", encoding="utf-8-sig", newline="") as stream:
                    writer = _csv.writer(stream)
                    writer.writerow(["البيان", "التاريخ", "الطرف/التصنيف", "الاستحقاق", "المبلغ", "ملاحظات"])
                    for row in collections["invoices"]:
                        writer.writerow([
                            "أولوية تحصيل", row.get("invoice_date"), row.get("party_name"),
                            row.get("due_date") or "بلا استحقاق", row.get("remaining_amount"),
                            row.get("due_status"),
                        ])
                    for row in commitments["rows"]:
                        writer.writerow([
                            "التزام/استحقاق", row.get("due_date"), row.get("party_name"),
                            row.get("due_date"), row.get("remaining_amount"),
                            "بيع — قبض متوقع" if row["invoice_type"] == "sale" else "شراء — دفع متوقع",
                        ])
                    for row in anomalies["anomalies"]:
                        writer.writerow([
                            "ارتفاع مصروف", today, row.get("category"), "",
                            row.get("difference"),
                            f"الحالي {row['current_month_to_date']}، المتوقع {row['expected_to_date']}",
                        ])
                await self.native_files.share_file(
                    str(path), mime_type="text/csv", subject="تصدير المؤشرات المالية"
                )
            except Exception as exc:
                self.notify(str(exc), kind="error")

        def close_cash_day(_=None):
            counted_field = SelectAllTextField(
                label=currency.amount_field_label("المبلغ الفعلي في الصندوق", self.ctx.settings),
                value="",
                keyboard_type=ft.KeyboardType.NUMBER,
                prefix_icon=ft.Icons.PAYMENTS_OUTLINED,
            )
            note_field = SelectAllTextField(label="ملاحظة", multiline=True, min_lines=1, max_lines=3)
            post_adjustment = ft.Switch(label="ترحيل تسوية للفرق", value=True)
            print_after = ft.Switch(label="طباعة تقرير الإغلاق بعد الحفظ", value=True)
            preview = ft.Text("", color=Colors.TEXT_SECONDARY)
            dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER, title=ft.Text("مطابقة وإغلاق الصندوق"))

            def update_preview(_=None):
                try:
                    currency.parse_display_input(counted_field.value, self.ctx.settings)
                    preview.value = ""
                except Exception:
                    preview.value = "أدخل مبلغًا صحيحًا"
                    preview.color = Colors.DANGER_DARK
                try:
                    preview.update()
                except Exception:
                    pass

            def save_close(_=None):
                try:
                    counted = currency.parse_display_input(counted_field.value, self.ctx.settings)
                    session = self.ctx.auth.current()
                    result = self.ctx.cash_day_close.close_day(
                        counted_cash=counted,
                        note=note_field.value or "",
                        post_adjustment=bool(post_adjustment.value),
                        username=getattr(session, "username", None),
                        user_id=getattr(session, "id", None),
                    )
                except Exception as exc:
                    self.notify(str(exc), kind="error")
                    return
                self.page.close(dialog)
                self.notify(
                    "تم تسجيل الإغلاق"
                    + (" — رُحّلت تسوية" if result.get("adjustment_posted") else ""),
                    kind="success",
                    sound_kind="save",
                )
                if print_after.value and self.native_files is not None:
                    try:
                        movement = self.ctx.cash_day_close.today_cash_movement()
                        try:
                            today_summary = self.ctx.dashboard.today_summary()
                            today_summary = {
                                "today_sales": float(
                                    today_summary.get("total") or today_summary.get("sales") or 0
                                )
                            }
                        except Exception:
                            today_summary = {}
                        html = self.ctx.documents.day_close_html(
                            result, movement=movement, summary=today_summary
                        )

                        async def print_selected(layout: str, width: int):
                            try:
                                await self.native_files.print_html(
                                    apply_print_profile(html, layout, width),
                                    name="nano-day-close",
                                    paper_layout=layout,
                                    roll_width_mm=width,
                                )
                            except Exception as exc:
                                self.notify(str(exc), kind="error")

                        open_print_profile_dialog(
                            self.page,
                            self.ctx.settings,
                            print_selected,
                            surface="dashboard",
                            native_files=self.native_files,
                            preview_builder=lambda _layout, _width: html,
                        )
                    except Exception as exc:
                        self.notify(f"تعذر تجهيز تقرير الإغلاق: {exc}", kind="warning")
                self.show_overview()
                self._changed()

            counted_field.on_change = update_preview
            update_preview()
            dialog.content = ft.Column(
                [counted_field, note_field, preview, post_adjustment, print_after],
                tight=True,
                spacing=10,
                width=520,
            )
            dialog.actions = [
                ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dialog)),
                primary_button("تسجيل الإغلاق", icon=ft.Icons.CHECK, on_click=save_close),
            ]
            self.page.open(dialog)

        header = ft.Container(
            ft.Column(
                [
                    self._section_nav("overview"),
                    toolbar_row(self.page,
                        [ft.Text(f"ملخص حتى {today}", color=Colors.TEXT_SECONDARY),
                         ft.Container(expand=True),
                         summary_toggle,
                         ft.OutlinedButton("تصدير المؤشرات", icon=ft.Icons.DOWNLOAD_OUTLINED, on_click=export_finance_snapshot),
                         primary_button("مطابقة وإغلاق الصندوق", icon=ft.Icons.CHECK_CIRCLE_OUTLINE, on_click=close_cash_day)],
                        spacing=10,
                    ),
                ],
                spacing=10,
            ),
            padding=ft.padding.only(left=16, right=16, top=14, bottom=12),
            bgcolor=Colors.WHITE,
            border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
            shadow=Shadow.SM,
        )
        collection_tools = (
            _grid_columns_button(self.page, self.ctx.settings, collection_grid, COLLECTION_GRID_COLUMNS, "collections"),
            _grid_density_button(self.page, self.ctx.settings, collection_grid, "collections"),
        )
        commitment_tools = (
            _grid_columns_button(self.page, self.ctx.settings, commitment_grid, COMMITMENT_GRID_COLUMNS, "commitments"),
            _grid_density_button(self.page, self.ctx.settings, commitment_grid, "commitments"),
        )
        anomaly_tools = (
            _grid_columns_button(self.page, self.ctx.settings, anomaly_grid, ANOMALY_GRID_COLUMNS, "anomalies"),
            _grid_density_button(self.page, self.ctx.settings, anomaly_grid, "anomalies"),
        )

        def _grid_title(label: str, tools) -> ft.Control:
            return toolbar_row(self.page,
                [ft.Text(label, size=15, weight=ft.FontWeight.BOLD), ft.Container(expand=True), *tools],
                spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER,
            )

        body = ft.Column(
            [
                summary,
                _grid_title("أولوية التحصيل", collection_tools),
                ft.Text("الترتيب حسب الفواتير المتأخرة الفعلية وتاريخ الاستحقاق المحفوظ؛ غير المحدد لا يُعد متأخرًا.", size=11, color=Colors.TEXT_SECONDARY),
                collection_grid,
                _grid_title("الالتزامات والاستحقاقات", commitment_tools),
                ft.Text(dated_note, size=11, color=Colors.TEXT_SECONDARY),
                commitment_grid,
                _grid_title("مصروفات أعلى من المعتاد", anomaly_tools),
                ft.Text(
                    f"مقارنة الشهر حتى اليوم بمتوسط {anomalies['baseline_months']} أشهر سابقة مع مراعاة الأيام المنقضية. "
                    "إشارة للمراجعة وليست حكمًا بوجود خطأ.",
                    size=11, color=Colors.TEXT_SECONDARY,
                ),
                anomaly_grid,
                ft.Text(close_note, size=11, color=Colors.TEXT_SECONDARY),
                ft.Container(height=20),
            ],
            spacing=10,
            # Hidden outer scrollbar: the tables inside own their own scrollbar;
            # hiding the page-level one avoids two bars sitting side by side.
            scroll=ft.ScrollMode.HIDDEN,
            expand=True,
        )
        self.content.content = ft.Column(
            [header, ft.Container(body, expand=True, padding=16)],
            spacing=0,
            expand=True,
        )
        self.page.update()

    def show_vouchers(self) -> None:
        self._clear_context_actions()
        self._active_finance_view = "vouchers"
        self._set_header("السندات", "سندات القبض والدفع والمصروفات وربطها بالفواتير")
        search = ExpandingSearchField(
            label="بحث في السندات",
            hint_text="رقم السند، الحساب أو المرجع",
            prefix_icon=ft.Icons.SEARCH,
            on_focus=lambda e: grid.disarm(),
        )
        date_from = DateChip(label="من تاريخ")
        date_to = DateChip(label="إلى تاريخ")
        summary = metric_row([], page=self.page)
        summary_toggle = self._summary_toggle(summary)
        filter_state = {"type": "all"}
        # Same client-visible paging as parties/items/invoices (see
        # parties_view.py): vouchers only accumulate over the life of the
        # business, so building a card for every single one on every
        # refresh does not scale. Render a page at a time instead.
        render_limit = {"n": 100}
        # Filter chips (same language as the invoices/parties toolbars) instead
        # of a dropdown, so the vouchers screen reads like every other list.
        type_row = ft.Row(spacing=6, wrap=True)
        try:
            _voucher_boxes = self.ctx.cashboxes.list_boxes(include_inactive=False)
        except Exception:
            _voucher_boxes = []
        cashbox_dd = SearchSelect(
            label="الصندوق",
            choices=[("all", "كل الصناديق")] + [(str(b["id"]), b["name"]) for b in _voucher_boxes],
            value="all", allow_clear=False, dropdown=True,
        )

        def _box_id():
            raw = cashbox_dd.value
            try:
                return int(raw) if raw and raw != "all" else None
            except (TypeError, ValueError):
                return None

        def _filter_chip(key: str, label: str) -> ft.Container:
            active = filter_state["type"] == key
            return ft.Container(
                ft.Text(label, size=11, weight=ft.FontWeight.W_600, color=Colors.WHITE if active else Colors.TEXT_MUTED),
                padding=ft.padding.symmetric(horizontal=12, vertical=7),
                bgcolor=Colors.PRIMARY if active else Colors.WHITE,
                border=ft.border.all(1, Colors.PRIMARY if active else Colors.BORDER),
                border_radius=18, ink=True,
                on_click=lambda _=None, k=key: set_filter(k),
            )

        def render_type_chips() -> None:
            type_row.controls = [
                _filter_chip("all", "الكل"),
                _filter_chip("receipt", "قبض"),
                _filter_chip("payment", "دفع"),
            ]

        def set_filter(key: str):
            filter_state["type"] = key if key in ("all", "receipt", "payment") else "all"
            render_limit["n"] = 100
            render_type_chips()
            try:
                type_row.update()
            except Exception:
                pass
            refresh()

        # ---- desktop grid (same spreadsheet treatment as items/invoices) --
        grid_sort = {"key": None, "dir": None}
        density_state = {"compact": self.ctx.settings.get("ui.vouchers_density", "comfortable") == "compact"}
        selected_state = {"rows": []}
        export_state = {"rows": []}
        columns_visibility = ColumnVisibility(
            columns=VOUCHER_GRID_COLUMNS,
            settings=self.ctx.settings,
            preference_key="ui.vouchers_hidden_columns",
            auto_hidden=set(),
            on_change=lambda: (
                grid.set_hidden_keys(columns_visibility.hidden_keys),
                self.page.update(),
            ),
        )
        columns_button = columns_visibility.button()

        async def export_csv(_=None) -> None:
            rows_out = export_state["rows"]
            if not rows_out:
                self.notify("لا توجد بيانات للتصدير", kind="warning")
                return
            if self.native_files is None:
                self.notify("تصدير الملفات غير مهيأ في هذا البناء", kind="error")
                return
            try:
                path = Path(tempfile.gettempdir()) / f"nano_vouchers_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
                with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                    writer = _csv.writer(fh)
                    writer.writerow(["السند", "النوع", "الحساب", "التاريخ", "المبلغ", "موزّع", "على الحساب", "المرجع"])
                    for v in rows_out:
                        writer.writerow([
                            v.get("id") or "",
                            "قبض" if v.get("voucher_type") == "receipt" else "دفع",
                            v.get("party_name") or "نقدي",
                            v.get("voucher_date") or "",
                            v.get("amount") or 0,
                            v.get("allocated_amount") or 0,
                            v.get("unallocated_amount") or 0,
                            v.get("reference") or "",
                        ])
                await self.native_files.share_file(str(path), mime_type="text/csv", subject="تصدير السندات")
                self.notify("تم تجهيز ملف CSV (بترميز يفتح في Excel العربي)")
            except Exception as exc:
                self.notify(str(exc), kind="error")

        export_button = ft.IconButton(
            icon=ft.Icons.FILE_DOWNLOAD_OUTLINED,
            tooltip="تصدير CSV للعرض الحالي",
            on_click=export_csv,
        )

        def _grid_formatter(col, value, row):
            if col.key == "voucher_type":
                if row.get("voucher_type") == "receipt":
                    return ("قبض", Colors.SUCCESS, Colors.SUCCESS_BG)
                return ("دفع", Colors.DANGER_DARK, Colors.DANGER_BG)
            if col.key == "party_name":
                return str(value or "نقدي")
            if col.kind == "money":
                return self._row_display(row, value)
            return None

        def voucher_row_bg(row: dict) -> str | None:
            if float(row.get("unallocated_amount") or 0) > 1e-9:
                return Colors.WARNING_BG_ALT
            return None

        def voucher_expand_panel(row: dict) -> ft.Control:
            return ft.Row(
                [
                    _detail_chip(ft.Icons.TAG_OUTLINED, "المرجع", str(row.get("reference") or "—")),
                    _detail_chip(ft.Icons.CALENDAR_MONTH_OUTLINED, "التاريخ", str(row.get("voucher_date") or "—")),
                    _detail_chip(ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, "موزّع", self.money(row.get("allocated_amount"))),
                ],
                spacing=8, wrap=True,
            )

        def duplicate_voucher(row: dict) -> None:
            source = self.ctx.payments.get_voucher(int(row.get("id") or 0))
            if source:
                self.show_voucher_dialog(None, source.get("voucher_type") or "receipt", initial_data=source)

        def focus_search() -> None:
            grid.disarm()
            try:
                search.focus()
            except Exception:
                pass

        def apply_grid_sort(key: str | None, direction: str | None) -> None:
            grid_sort["key"], grid_sort["dir"] = key, direction
            render_limit["n"] = 100
            refresh()

        def render_bulk_bar(rows_out: list[dict]) -> None:
            selected_state["rows"] = list(rows_out)
            if not rows_out:
                bulk_bar.visible = False
                bulk_bar.content = None
            else:
                bulk_bar.content = toolbar_row(self.page,
                    [
                        ft.Icon(ft.Icons.CHECK_BOX, size=16, color=Colors.PRIMARY),
                        ft.Text(f"تم تحديد {len(rows_out)}", size=12, weight=ft.FontWeight.W_600, color=Colors.PRIMARY_DARK),
                        ft.Container(expand=True),
                        danger_button("حذف المحدد", icon=ft.Icons.DELETE_OUTLINE, on_click=confirm_bulk_delete, size="md"),
                        ft.TextButton("إلغاء التحديد", on_click=lambda _: grid.clear_selection()),
                    ],
                    spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                )
                bulk_bar.visible = True
            try:
                bulk_bar.update()
            except Exception:
                pass

        def confirm_bulk_delete(_=None) -> None:
            chosen = list(selected_state["rows"])
            if not chosen:
                return
            dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER, title=ft.Text("تأكيد حذف السندات"))

            def yes(_ev=None) -> None:
                self.page.close(dialog)
                deleted = 0
                failures = 0
                for voucher in chosen:
                    try:
                        self.ctx.payments.delete_voucher(int(voucher.get("id") or 0))
                        deleted += 1
                    except Exception:
                        failures += 1
                if failures:
                    self.notify(f"حُذف {deleted}، وتعذّر حذف {failures}", kind="warning")
                else:
                    self.notify(f"تم حذف {deleted} وعكس أثرها المالي", sound_kind="success")
                self.show_vouchers()
                self._changed()

            def no(_ev=None) -> None:
                self.page.close(dialog)

            dialog.content = ft.Text(f"سيتم حذف {len(chosen)} سند وتوزيعاتها وإعادة احتساب الذمم. هل تريد المتابعة؟")
            dialog.actions = [
                ft.TextButton("إلغاء", on_click=no),
                danger_button("حذف", on_click=yes),
            ]
            self.page.open(dialog)

        def toggle_density(_=None) -> None:
            compact = not density_state["compact"]
            density_state["compact"] = compact
            grid.set_row_height(36 if compact else 48)
            density_button.icon = ft.Icons.DENSITY_SMALL if compact else ft.Icons.DENSITY_MEDIUM
            density_button.tooltip = "عرض مريح" if compact else "عرض مضغوط"
            self.ctx.settings.set("ui.vouchers_density", "compact" if compact else "comfortable")
            self.page.update()

        density_button = ft.IconButton(
            icon=ft.Icons.DENSITY_SMALL if density_state["compact"] else ft.Icons.DENSITY_MEDIUM,
            tooltip="عرض مريح" if density_state["compact"] else "عرض مضغوط",
            on_click=toggle_density,
        )
        bulk_bar = ft.Container(visible=False)

        def voucher_menu(row: dict) -> list:
            voucher_id = int(row.get("id") or 0)
            return [
                ("فتح", ft.Icons.OPEN_IN_NEW_ROUNDED, lambda i=voucher_id: self.show_voucher_detail(i)),
                ("تعديل", ft.Icons.EDIT_OUTLINED, lambda i=voucher_id: self.show_voucher_dialog(i)),
                ("تكرار", ft.Icons.CONTENT_COPY_OUTLINED, lambda r=row: duplicate_voucher(r)),
                None,
                ("حذف", ft.Icons.DELETE_OUTLINE, lambda i=voucher_id: self.confirm_delete_voucher(i)),
            ]

        grid_height = max(300, min(560, int((self.page.height or 760) * 0.52)))
        scroll_gate, _scroll_load_more = _make_scroll_loader()
        grid = DataGrid(
            columns=VOUCHER_GRID_COLUMNS,
            rows=[],
            page=self.page,
            row_height=36 if density_state["compact"] else 48,
            viewport_height=grid_height,
            hidden_keys=columns_visibility.hidden_keys,
            on_row_activate=lambda row: self.show_voucher_detail(int(row.get("id") or 0)),
            on_sort=apply_grid_sort,
            selectable=True,
            on_selection_change=render_bulk_bar,
            on_row_menu=voucher_menu,
            row_bg=voucher_row_bg,
            on_row_expand=(voucher_expand_panel if dv.row_expand(self.ctx.settings) else None),
            on_search_shortcut=focus_search,
            on_new_shortcut=lambda: self.show_voucher_dialog(None, "receipt"),
            on_load_more=_scroll_load_more,
            formatter=_grid_formatter,
            boxed=True,
            center_cells=True,
            activate_tooltip="فتح السند",
            empty_text="لا توجد سندات",
        )
        grid_more = ft.Container(visible=False)
        desktop_list = ft.Column([bulk_bar, ft.Container(grid), grid_more], spacing=8)
        list_switch = ft.Container(content=desktop_list)

        vouchers_state = {"page": 300, "offset": 0, "done": False, "rows": []}

        def _load_vouchers_first() -> None:
            fetched = self.ctx.payments.list_vouchers(limit=vouchers_state["page"], offset=0, cashbox_id=_box_id())
            vouchers_state["rows"] = fetched
            vouchers_state["offset"] = len(fetched)
            vouchers_state["done"] = len(fetched) < vouchers_state["page"]

        def refresh(_=None, *, reload_first: bool = True):
            if reload_first:
                _load_vouchers_first()
            vouchers = vouchers_state["rows"]
            q = (search.value or "").strip().casefold()
            start = (date_from.value or "").strip()
            end = (date_to.value or "").strip()
            filtered = []
            for v in vouchers:
                if filter_state["type"] != "all" and v.get("voucher_type") != filter_state["type"]:
                    continue
                voucher_date = str(v.get("voucher_date") or "")
                if start and voucher_date < start:
                    continue
                if end and voucher_date > end:
                    continue
                hay = f"{v.get('id','')} {v.get('party_name','')} {v.get('reference','')}".casefold()
                if q and q not in hay:
                    continue
                filtered.append(v)
            _code = currency.get_display_currency(self.ctx.settings)
            _cur = currency.get_exchange_rate(self.ctx.settings)

            def _vrate(v) -> float:
                if _code == currency.DISPLAY_CURRENCY_USD:
                    return 1.0
                if str(v.get("payment_currency_code") or "SYP").strip().upper() != currency.DISPLAY_CURRENCY_SYP:
                    return _cur
                try:
                    rate = float(v.get("payment_exchange_rate") or 0)
                except (TypeError, ValueError):
                    rate = 0.0
                return rate if rate > 0 else _cur

            def _vsum(value_of) -> float:
                return sum(float(value_of(v) or 0) * _vrate(v) for v in filtered)

            _fmt = self._disp
            summary.controls = metric_controls([
                kpi_card("إجمالي القبض", _fmt(_vsum(lambda x: x.get("amount") if x.get("voucher_type") == "receipt" else 0)), ft.Icons.ADD_CARD, Colors.SUCCESS, on_tap=lambda _: set_filter("receipt")),
                kpi_card("إجمالي الدفع", _fmt(_vsum(lambda x: x.get("amount") if x.get("voucher_type") == "payment" else 0)), ft.Icons.PAYMENTS_OUTLINED, Colors.DANGER, on_tap=lambda _: set_filter("payment")),
                kpi_card("غير موزع في النتائج", _fmt(_vsum(lambda x: x.get("unallocated_amount"))), ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, Colors.PRIMARY),
            ], page=self.page)
            if grid_sort["key"]:
                sort_key = grid_sort["key"]
                reverse = grid_sort["dir"] == "desc"

                def sort_value(voucher):
                    if sort_key in ("id", "amount", "allocated_amount", "unallocated_amount"):
                        try:
                            return float(voucher.get(sort_key) or 0)
                        except (TypeError, ValueError):
                            return 0.0
                    return str(voucher.get(sort_key) or "")

                filtered.sort(key=sort_value, reverse=reverse)
            export_state["rows"] = filtered
            grid.set_hidden_keys(columns_visibility.hidden_keys)
            if not filtered:
                grid.set_rows([])
                if vouchers:
                    list_switch.content = empty_state(
                        "لا توجد سندات مطابقة",
                        icon=ft.Icons.RECEIPT_LONG_OUTLINED,
                        hint="جرّب تغيير البحث أو عوامل التصفية",
                    )
                else:
                    list_switch.content = empty_state(
                        "لا توجد سندات بعد",
                        icon=ft.Icons.RECEIPT_LONG_OUTLINED,
                        hint="أنشئ أول سند قبض أو دفع لتتبع حركة الصندوق",
                        action_label="سند قبض جديد",
                        on_action=lambda _: self.show_voucher_dialog(None, "receipt"),
                    )
                self.page.update()
                return
            shown = filtered[: render_limit["n"]]
            grid.set_rows(shown)

            def load_more_vouchers(_=None) -> None:
                if len(filtered) > render_limit["n"]:
                    render_limit["n"] += 100
                elif not vouchers_state["done"]:
                    fetched = self.ctx.payments.list_vouchers(
                        limit=vouchers_state["page"], offset=vouchers_state["offset"], cashbox_id=_box_id()
                    )
                    vouchers_state["offset"] += len(fetched)
                    vouchers_state["done"] = len(fetched) < vouchers_state["page"]
                    vouchers_state["rows"].extend(fetched)
                    render_limit["n"] += 100
                else:
                    return
                refresh(reload_first=False)

            # Infinite scroll: fetch the next batch when the user reaches the
            # bottom (no "عرض المزيد" button).
            scroll_gate["fn"] = load_more_vouchers
            grid_more.visible = False
            list_switch.content = desktop_list
            self.page.update()

        def refresh_from_search(_=None):
            render_limit["n"] = 100
            refresh()

        search.on_change = refresh_from_search

        def _box_changed(_=None):
            render_limit["n"] = 100
            refresh()
        cashbox_dd.on_change = _box_changed

        def set_period(period: str):
            start, end = period_dates(period)
            date_from.value = start.isoformat() if start else ""
            date_to.value = end.isoformat() if end else ""
            render_limit["n"] = 100
            refresh()

        # Same sticky-header / scrolling-body split as invoice_view and
        # items_view: section tabs, search, chips and actions in a bordered
        # white bar that stays put, KPI cards + the voucher list scroll under.
        sticky_header = ft.Container(
            ft.Column(
                [
                    self._section_nav("vouchers"),
                    filter_bar([
                        ft.Container(search, width=280),
                        type_row,
                        date_from, date_to,
                        preset_select("all", set_period),
                        cashbox_dd,
                        primary_button(
                            "سند قبض", icon=ft.Icons.ADD_CARD,
                            on_click=lambda _: self.show_voucher_dialog(None, "receipt"),
                            width=None, size="md",
                        ),
                        secondary_button(
                            "سند دفع", icon=ft.Icons.PAYMENTS_OUTLINED,
                            on_click=lambda _: self.show_voucher_dialog(None, "payment"),
                            width=None, size="md",
                        ),
                        secondary_button(
                            "مصروف جديد", icon=ft.Icons.RECEIPT_OUTLINED,
                            on_click=lambda _: self.show_expense_dialog(),
                            width=None, size="md",
                        ),
                        columns_button, export_button, density_button,
                        summary_toggle,
                    ]),
                ],
                spacing=10,
            ),
            padding=ft.padding.only(left=16, right=16, top=12, bottom=10),
            bgcolor=Colors.WHITE,
            border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
            shadow=Shadow.SM,
        )
        scroll_body = ft.Container(
            ft.Column(
                [
                    ft.Text("ملخص القيم مطابق لنتائج البحث والتصفية والفترة المحددة.", size=10, color=Colors.TEXT_SECONDARY),
                    summary,
                    list_switch,
                ],
                spacing=12,
                # Outer bar hidden; the voucher grid owns the visible one.
                scroll=ft.ScrollMode.HIDDEN,
                expand=True,
            ),
            expand=True,
            padding=ft.padding.only(top=12, left=16, right=16),
        )
        self._detail = DetailPanel(self.page, self.ctx.settings)
        body = ft.Column([sticky_header, scroll_body], spacing=0, expand=True)
        self.content.content = self._detail.mount(body)
        # Creation actions live in the shell's contextual ribbon now (the old
        # floating speed-dial was mobile chrome): one button per voucher type
        # so قبض / دفع / مصروف stay one click away from any finance tab.
        render_type_chips()
        refresh()

    def _voucher_html(self, voucher: dict) -> str:
        # Delegates to the shared DocumentService shell so the voucher shares
        # the exact branding header, typography, money formatting and print
        # profile of every other document (invoice/statement/day-close).
        return self.ctx.documents.voucher_html(voucher)

    def _open_payment_source(self, payment_id: int) -> None:
        """Drill-down for a ledger 'payment' movement: a real voucher opens
        its detail sheet, while an invoice's own initial payment (a derived
        reflection row, not a real voucher -- and its id lives in a
        different id space than vouchers) opens the invoice itself, so a
        tap can never land on an unrelated voucher that merely shares the
        numeric id."""
        try:
            prow = self.ctx.payments.payment_source(payment_id)
        except Exception:
            prow = None
        if prow is not None and str(prow.get("source_type")) == "invoice_initial" and prow.get("source_id") is not None:
            if self.on_open_invoice is not None:
                try:
                    self.on_open_invoice(int(prow["source_id"]))
                    return
                except (TypeError, ValueError):
                    pass
        self.show_voucher_detail(payment_id)

    def show_voucher_detail(self, voucher_id: int) -> None:
        voucher = self.ctx.payments.get_voucher(voucher_id)
        if not voucher:
            self.notify("السند غير موجود"); return
        receipt = voucher.get("voucher_type") == "receipt"
        title = "سند قبض" if receipt else "سند دفع"
        accent = Colors.SUCCESS if receipt else Colors.DANGER_DARK
        allocations = voucher.get("allocations") or []
        alloc_rows = [
            {"invoice": f"#{a.get('invoice_id')}", "amount": self.money(a.get("amount"))}
            for a in allocations
        ]
        # Bottom sheet instead of a centered AlertDialog -- same read-mostly
        # detail treatment used for item detail (items_view.py) and
        # customer/supplier detail (parties_view.py): opened by tapping a
        # row in a list, no destructive action of its own.
        _panel = getattr(self, "_detail", None)
        use_panel = _panel is not None and _panel.enabled
        detail_sheet, sheet_w = sheets.new_desktop_sheet(self.page)

        def close(_=None):
            if use_panel:
                _panel.close()
            else:
                self.page.close(detail_sheet)
        def edit(_=None):
            if not use_panel: close()
            self.show_voucher_dialog(voucher_id)
        def duplicate(_=None):
            if not use_panel: close()
            self.show_voucher_dialog(None, voucher.get("voucher_type") or "receipt", initial_data=voucher)
        async def print_voucher(_=None):
            if self.native_files is None:
                self.notify("الطباعة الأصلية غير مهيأة في هذا البناء"); return

            def voucher_document_html() -> str:
                return self._voucher_html(voucher)

            async def print_selected(layout: str, width: int) -> None:
                try:
                    html = apply_print_profile(voucher_document_html(), layout, width)
                    await self.native_files.print_html(
                        html,
                        name=f"nano-voucher-{voucher_id}",
                        paper_layout=layout,
                        roll_width_mm=width,
                    )
                except Exception as exc:
                    self.notify(str(exc), kind="error")

            open_print_profile_dialog(
                self.page,
                self.ctx.settings,
                print_selected,
                surface="voucher",
                native_files=self.native_files,
                preview_builder=lambda _layout, _width: voucher_document_html(),
            )

        # Wide desktop detail sheet: fixed comfortable height, scrollable
        # body, pinned action footer.
        sheet_h = sheets.sheet_height(self.page, sheets.DETAIL_HEIGHT_RATIO, min_height=440, max_height=680)
        panel_w, panel_h = _panel.size() if use_panel else (sheet_w, sheet_h)

        summary = ft.Row(
            [
                amount_chip(self.money(voucher.get("amount")), role="success" if receipt else "due", label=title, size=18,
                            icon=ft.Icons.PAYMENTS_OUTLINED if receipt else ft.Icons.REQUEST_QUOTE_OUTLINED, expand=True, padding=10),
                amount_chip(self.money(voucher.get("unallocated_amount")), role="gold", label="على الحساب", size=16,
                            icon=ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, expand=True, padding=10),
            ],
            spacing=8, wrap=False,
        )
        info_rows = [
            ("النوع", title),
            ("التاريخ", str(voucher.get("voucher_date") or "—")),
            ("الحساب", str(voucher.get("party_name") or "نقدي")),
            ("المرجع", str(voucher.get("reference") or "—")),
            ("المبلغ", self.money(voucher.get("amount"))),
            ("على الحساب", self.money(voucher.get("unallocated_amount"))),
            ("ملاحظات", voucher.get("notes") or "بدون ملاحظات"),
        ]
        sections = [
            detail_section("معلومات السند", detail_kv(info_rows)),
            detail_section(
                "التوزيعات",
                detail_table(
                    [
                        GridColumn("invoice", "الفاتورة", width=120, align="center"),
                        GridColumn("amount", "المبلغ", width=140, align="end", kind="money"),
                    ],
                    alloc_rows or [{"invoice": "—", "amount": "لا توجد توزيعات على فواتير"}],
                    height=180,
                ),
            ),
        ]
        actions = [
            ft.TextButton("حذف", icon=ft.Icons.DELETE_OUTLINE, on_click=lambda _: ((close() if not use_panel else None), self.confirm_delete_voucher(voucher_id))),
            ft.TextButton("تكرار", icon=ft.Icons.CONTENT_COPY, on_click=duplicate),
            secondary_button("طباعة", icon=ft.Icons.PRINT_OUTLINED, on_click=print_voucher, width=None, size="md"),
            secondary_button("تعديل", icon=ft.Icons.EDIT_OUTLINED, on_click=edit, width=None, size="md"),
            primary_button("إغلاق", on_click=close, width=None, size="md"),
        ]
        _content = detail_sheet_content(
            title=f"{title} #{voucher_id}",
            subtitle=str(voucher.get("party_name") or "نقدي"),
            icon=ft.Icons.PAYMENTS_OUTLINED if receipt else ft.Icons.REQUEST_QUOTE_OUTLINED,
            icon_color=accent,
            icon_bg=Colors.SUCCESS_BG if receipt else Colors.DANGER_BG,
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
            detail_sheet.content = _content
            self.page.open(detail_sheet)

    def show_voucher_dialog(
        self,
        voucher_id: int | None = None,
        voucher_type: str = "receipt",
        initial_data: dict | None = None,
        *,
        refresh_vouchers: bool = True,
        on_saved=None,
    ) -> None:
        existing = self.ctx.payments.get_voucher(voucher_id) if voucher_id else None
        seed = existing or initial_data or {}
        if voucher_id and not existing:
            self.notify("السند غير موجود")
            return

        current_type = existing["voucher_type"] if existing else seed.get("voucher_type", voucher_type)
        type_dd = ft.Dropdown(
            label="نوع السند",
            value=current_type,
            options=[
                ft.dropdown.Option(key="receipt", text="قبض من عميل"),
                ft.dropdown.Option(key="payment", text="دفع لمورد"),
            ],
            filled=True,
            bgcolor=Colors.BACKGROUND_ALT,
            border_radius=Radius.MD,
            border_color=Colors.BORDER,
        )
        party_dd = SearchSelect(label="الحساب")
        amount = SmartAmountField(
            label=currency.amount_field_label("المبلغ", self.ctx.settings),
            value=currency.to_input_text(seed.get("amount", 0), self.ctx.settings),
        )
        vdate = SmartDateField(label="التاريخ", value=str(seed.get("voucher_date") or date.today().isoformat()))
        reference = SelectAllTextField(label="المرجع", value=seed.get("reference") or "")
        notes = SelectAllTextField(label="ملاحظات", value=seed.get("notes") or "", multiline=True, min_lines=1, max_lines=3)
        _boxes = self.ctx.cashboxes.list_boxes(include_inactive=False)
        cashbox_dd = ft.Dropdown(
            label="الصندوق",
            options=[ft.dropdown.Option(str(b["id"]), b["name"]) for b in _boxes],
            value=next((str(b["id"]) for b in _boxes if b.get("is_default")),
                       (str(_boxes[0]["id"]) if _boxes else None)),
            filled=True, bgcolor=Colors.BACKGROUND_ALT, border_radius=Radius.MD, border_color=Colors.BORDER,
        )
        existing_allocations = {int(a["invoice_id"]): float(a["amount"]) for a in (existing.get("allocations") or [])} if existing else {}
        default_mode = "manual" if existing_allocations else "none" if existing else "oldest"
        allocation_mode = ft.Dropdown(
            label="توزيع الدفعة",
            value=default_mode,
            options=[
                ft.dropdown.Option(key="oldest", text="الأقدم أولًا تلقائيًا"),
                ft.dropdown.Option(key="manual", text="توزيع يدوي"),
                ft.dropdown.Option(key="none", text="رصيد على الحساب دون توزيع"),
            ],
            filled=True,
            bgcolor=Colors.BACKGROUND_ALT,
            border_radius=Radius.MD,
            border_color=Colors.BORDER,
        )
        manual_column = ft.Column(spacing=6)
        manual_fields: dict[int, ft.TextField] = {}

        def party_type() -> str:
            return "customer" if type_dd.value == "receipt" else "supplier"

        def load_parties(reset: bool = False) -> None:
            source = self.ctx.customers.list() if type_dd.value == "receipt" else self.ctx.suppliers.list()
            party_dd.label = "العميل" if type_dd.value == "receipt" else "المورد"
            party_dd.set_choices([(str(p["id"]), p["name"]) for p in source])
            if reset:
                party_dd.value = None
            elif seed and seed.get("voucher_type") == type_dd.value:
                pid = seed.get("customer_id") if type_dd.value == "receipt" else seed.get("supplier_id")
                party_dd.value = str(pid) if pid else None

        def refresh_manual(_=None) -> None:
            manual_column.controls = []
            manual_fields.clear()
            if allocation_mode.value != "manual":
                self.page.update()
                return
            if not party_dd.value:
                manual_column.controls.append(ft.Text("اختر الحساب أولًا لعرض الفواتير المفتوحة.", size=12, color=Colors.TEXT_SECONDARY))
                self.page.update()
                return
            exclude_payment_id = int(existing["payment_id"]) if existing and existing.get("payment_id") else None
            invoices = self.ctx.payments.allocatable_invoices(
                party_type(), int(party_dd.value), exclude_payment_id=exclude_payment_id
            )
            if not invoices:
                manual_column.controls.append(ft.Text("لا توجد فواتير قابلة للتوزيع.", size=12, color=Colors.TEXT_SECONDARY))
            for inv in invoices:
                iid = int(inv["id"])
                field = SmartAmountField(
                    label=f"توزيع على فاتورة #{iid}",
                    value=currency.to_input_text(existing_allocations.get(iid, 0), self.ctx.settings),
                    width=170,
                )
                manual_fields[iid] = field
                manual_column.controls.append(
                    ft.Container(
                        ft.Row(
                            [
                                ft.Column(
                                    [
                                        ft.Text(f"فاتورة #{iid}", weight=ft.FontWeight.BOLD),
                                        ft.Row(
                                            [
                                                ft.Text(f"{inv['invoice_date']} • المتاح للتوزيع ", size=11, color=Colors.TEXT_SECONDARY),
                                                money_row(inv["allocatable_amount"], self.ctx.settings, size=11, color=Colors.TEXT_SECONDARY),
                                            ],
                                            spacing=2, tight=True,
                                        ),
                                    ],
                                    expand=True,
                                    spacing=2,
                                ),
                                field,
                            ],
                        ),
                        padding=8,
                        border=ft.border.all(1, Colors.BORDER_ALT),
                        border_radius=8,
                    )
                )
            self.page.update()

        def type_changed(_):
            load_parties(reset=True)
            refresh_manual()

        type_dd.on_change = type_changed
        party_dd.on_change = refresh_manual
        allocation_mode.on_change = refresh_manual
        load_parties()

        sheet = new_form_sheet()

        def close(_=None):
            self.page.close(sheet)

        def save(_):
            try:
                amount_value = currency.parse_display_input(amount.value, self.ctx.settings)
                pid = int(party_dd.value) if party_dd.value else None
                kwargs = {
                    "voucher_type": type_dd.value,
                    "amount": amount_value,
                    "voucher_date": vdate.value,
                    "reference": reference.value,
                    "notes": notes.value,
                    "allocation_mode": allocation_mode.value,
                    "allocations": {
                        iid: currency.parse_display_input(field.value, self.ctx.settings)
                        for iid, field in manual_fields.items()
                    } if allocation_mode.value == "manual" else None,
                    "customer_id": pid if type_dd.value == "receipt" else None,
                    "supplier_id": pid if type_dd.value == "payment" else None,
                    "cashbox_id": int(cashbox_dd.value) if cashbox_dd.value else None,
                }
                if voucher_id:
                    self.ctx.payments.update_voucher(voucher_id, **kwargs)
                    message = f"تم تعديل السند #{voucher_id}"
                else:
                    new_id = self.ctx.payments.create_voucher(**kwargs)
                    message = f"تم حفظ السند #{new_id}"
                close()
                self.notify(message)
                if refresh_vouchers:
                    self.show_vouchers()
                self._changed()
                if on_saved is not None:
                    try:
                        on_saved()
                    except Exception:
                        pass
                # PHASE10: receipt/payment vouchers move the cash balance
                # shown on the home screen widget -- refresh it right away.
                refresh_home_widget(self.page, self.native_files, self.ctx.dashboard, self.ctx.settings)
            except Exception as exc:
                self.notify(str(exc), kind="error")

        render_form_sheet(
            self.page, sheet,
            title="تعديل سند" if voucher_id else "سند جديد",
            fields=[
                ft.ResponsiveRow(
                    [
                        ft.Container(type_dd, col={"xs": 12, "md": 6}),
                        ft.Container(party_dd, col={"xs": 12, "md": 6}),
                        ft.Container(amount, col={"xs": 6, "md": 4}),
                        ft.Container(vdate, col={"xs": 6, "md": 4}),
                        ft.Container(reference, col={"xs": 12, "md": 4}),
                        ft.Container(cashbox_dd, col={"xs": 12, "md": 6}),
                    ]
                ),
                allocation_mode,
                manual_column,
                notes,
            ],
            on_close=close, on_save=save,
        )
        self.page.open(sheet)
        refresh_manual()

    def confirm_delete_voucher(self, voucher_id: int) -> None:
        dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)

        def close(_=None):
            self.page.close(dialog)

        def delete(_):
            try:
                self.ctx.payments.delete_voucher(voucher_id)
                self.page.close(dialog)
                self.notify("تم حذف السند وعكس أثره المالي", kind="success", sound_kind="delete")
                self.show_vouchers()
                self._changed()
            except Exception as exc:
                self.page.close(dialog)
                self.notify(str(exc), kind="error")

        dialog.title = ft.Text("حذف السند")
        dialog.content = ft.Text("سيتم حذف السند وتوزيعاته وإعادة احتساب الذمم والفواتير. هل تريد المتابعة؟")
        dialog.actions = [ft.TextButton("إلغاء", on_click=close), danger_button("حذف", icon=ft.Icons.DELETE_FOREVER, on_click=delete)]
        self.page.open(dialog)

    def show_expenses(self) -> None:
        self._clear_context_actions()
        self._active_finance_view = "expenses"
        self._set_header("المصروفات", "تسجيل ومتابعة مصروفات النشاط")
        search = ExpandingSearchField(
            label="بحث في المصروفات",
            hint_text="البيان، التصنيف أو المرجع",
            prefix_icon=ft.Icons.SEARCH,
            on_focus=lambda e: grid.disarm(),
        )
        date_from = DateChip(label="من تاريخ")
        date_to = DateChip(label="إلى تاريخ")
        summary = metric_row([], page=self.page)
        summary_toggle = self._summary_toggle(summary)
        # Same client-visible paging as parties/items/invoices/vouchers —
        # see parties_view.py.
        render_limit = {"n": 100}

        # ---- desktop grid (same spreadsheet treatment as items/invoices) --
        grid_sort = {"key": None, "dir": None}
        density_state = {"compact": self.ctx.settings.get("ui.expenses_density", "comfortable") == "compact"}
        selected_state = {"rows": []}
        export_state = {"rows": []}
        columns_visibility = ColumnVisibility(
            columns=EXPENSE_GRID_COLUMNS,
            settings=self.ctx.settings,
            preference_key="ui.expenses_hidden_columns",
            auto_hidden=set(),
            on_change=lambda: (
                grid.set_hidden_keys(columns_visibility.hidden_keys),
                self.page.update(),
            ),
        )
        columns_button = columns_visibility.button()

        async def export_csv(_=None) -> None:
            rows_out = export_state["rows"]
            if not rows_out:
                self.notify("لا توجد بيانات للتصدير", kind="warning")
                return
            if self.native_files is None:
                self.notify("تصدير الملفات غير مهيأ في هذا البناء", kind="error")
                return
            try:
                path = Path(tempfile.gettempdir()) / f"nano_expenses_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
                with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                    writer = _csv.writer(fh)
                    writer.writerow(["البيان", "التصنيف", "التاريخ", "المرجع", "إيصال", "المبلغ"])
                    for exp in rows_out:
                        writer.writerow([
                            exp.get("description") or "",
                            exp.get("category_name") or "بلا تصنيف",
                            exp.get("expense_date") or "",
                            exp.get("reference") or "",
                            "نعم" if exp.get("has_receipt") else "لا",
                            exp.get("amount") or 0,
                        ])
                await self.native_files.share_file(str(path), mime_type="text/csv", subject="تصدير المصروفات")
                self.notify("تم تجهيز ملف CSV (بترميز يفتح في Excel العربي)")
            except Exception as exc:
                self.notify(str(exc), kind="error")

        export_button = ft.IconButton(
            icon=ft.Icons.FILE_DOWNLOAD_OUTLINED,
            tooltip="تصدير CSV للعرض الحالي",
            on_click=export_csv,
        )

        def _grid_formatter(col, value, row):
            if col.key == "category_name":
                return str(value or "بلا تصنيف")
            if col.key == "_receipt":
                if row.get("has_receipt"):
                    return ("إيصال", Colors.PRIMARY, Colors.PRIMARY_BG)
                return ("—", Colors.TEXT_SECONDARY, Colors.BACKGROUND)
            if col.key == "reference":
                return str(value or "بدون مرجع")
            if col.kind == "money":
                return self._row_display(row, value)
            return None

        def expense_expand_panel(row: dict) -> ft.Control:
            return ft.Row(
                [
                    _detail_chip(ft.Icons.CATEGORY_OUTLINED, "التصنيف", str(row.get("category_name") or "بلا تصنيف")),
                    _detail_chip(ft.Icons.CALENDAR_MONTH_OUTLINED, "التاريخ", str(row.get("expense_date") or "—")),
                    _detail_chip(ft.Icons.TAG_OUTLINED, "المرجع", str(row.get("reference") or "بدون مرجع")),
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
            render_limit["n"] = 100
            refresh()

        def render_bulk_bar(rows_out: list[dict]) -> None:
            selected_state["rows"] = list(rows_out)
            if not rows_out:
                bulk_bar.visible = False
                bulk_bar.content = None
            else:
                bulk_bar.content = toolbar_row(self.page,
                    [
                        ft.Icon(ft.Icons.CHECK_BOX, size=16, color=Colors.PRIMARY),
                        ft.Text(f"تم تحديد {len(rows_out)}", size=12, weight=ft.FontWeight.W_600, color=Colors.PRIMARY_DARK),
                        ft.Container(expand=True),
                        danger_button("حذف المحدد", icon=ft.Icons.DELETE_OUTLINE, on_click=confirm_bulk_delete, size="md"),
                        ft.TextButton("إلغاء التحديد", on_click=lambda _: grid.clear_selection()),
                    ],
                    spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                )
                bulk_bar.visible = True
            try:
                bulk_bar.update()
            except Exception:
                pass

        def confirm_bulk_delete(_=None) -> None:
            chosen = list(selected_state["rows"])
            if not chosen:
                return
            dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER, title=ft.Text("تأكيد حذف المصروفات"))

            def yes(_ev=None) -> None:
                self.page.close(dialog)
                deleted = 0
                failures = 0
                for exp in chosen:
                    try:
                        self.ctx.expenses.delete_expense(int(exp.get("id") or 0))
                        deleted += 1
                    except Exception:
                        failures += 1
                if failures:
                    self.notify(f"حُذف {deleted}، وتعذّر حذف {failures}", kind="warning")
                else:
                    self.notify(f"تم حذف {deleted} مصروف", sound_kind="success")
                self.show_expenses()
                self._changed()

            def no(_ev=None) -> None:
                self.page.close(dialog)

            dialog.content = ft.Text(f"سيتم حذف {len(chosen)} مصروف. هل تريد المتابعة؟")
            dialog.actions = [
                ft.TextButton("إلغاء", on_click=no),
                danger_button("حذف", on_click=yes),
            ]
            self.page.open(dialog)

        def toggle_density(_=None) -> None:
            compact = not density_state["compact"]
            density_state["compact"] = compact
            grid.set_row_height(36 if compact else 48)
            density_button.icon = ft.Icons.DENSITY_SMALL if compact else ft.Icons.DENSITY_MEDIUM
            density_button.tooltip = "عرض مريح" if compact else "عرض مضغوط"
            self.ctx.settings.set("ui.expenses_density", "compact" if compact else "comfortable")
            self.page.update()

        density_button = ft.IconButton(
            icon=ft.Icons.DENSITY_SMALL if density_state["compact"] else ft.Icons.DENSITY_MEDIUM,
            tooltip="عرض مريح" if density_state["compact"] else "عرض مضغوط",
            on_click=toggle_density,
        )
        bulk_bar = ft.Container(visible=False)

        def expense_menu(row: dict) -> list:
            expense_id = int(row.get("id") or 0)
            items: list = [("تعديل", ft.Icons.EDIT_OUTLINED, lambda i=expense_id: self.show_expense_dialog(i))]
            if row.get("has_receipt"):
                items.append(("عرض الإيصال", ft.Icons.IMAGE_OUTLINED, lambda i=expense_id: self.show_receipt_photo(i)))
            items.append(None)
            items.append(("حذف", ft.Icons.DELETE_OUTLINE, lambda i=expense_id: self.confirm_delete_expense(i)))
            return items

        grid_height = max(300, min(560, int((self.page.height or 760) * 0.52)))
        scroll_gate, _scroll_load_more = _make_scroll_loader()
        grid = DataGrid(
            columns=EXPENSE_GRID_COLUMNS,
            rows=[],
            page=self.page,
            row_height=36 if density_state["compact"] else 48,
            viewport_height=grid_height,
            hidden_keys=columns_visibility.hidden_keys,
            on_row_activate=lambda row: self.show_expense_dialog(int(row.get("id") or 0)),
            on_sort=apply_grid_sort,
            selectable=True,
            on_selection_change=render_bulk_bar,
            on_row_menu=expense_menu,
            on_row_expand=(expense_expand_panel if dv.row_expand(self.ctx.settings) else None),
            on_search_shortcut=focus_search,
            on_new_shortcut=lambda: self.show_expense_dialog(),
            on_load_more=_scroll_load_more,
            formatter=_grid_formatter,
            boxed=True,
            center_cells=True,
            activate_tooltip="تعديل المصروف",
            empty_text="لا توجد مصروفات",
        )
        grid_more = ft.Container(visible=False)
        desktop_list = ft.Column([bulk_bar, ft.Container(grid), grid_more], spacing=8)
        list_switch = ft.Container(content=desktop_list)

        def set_period(period: str):
            start, end = period_dates(period)
            date_from.value = start.isoformat() if start else ""
            date_to.value = end.isoformat() if end else ""
            render_limit["n"] = 100
            refresh()

        expenses_state = {"page": 300, "offset": 0, "done": False, "rows": []}

        def _load_expenses_first() -> None:
            fetched = self.ctx.expenses.list_expenses(limit=expenses_state["page"], offset=0)
            expenses_state["rows"] = fetched
            expenses_state["offset"] = len(fetched)
            expenses_state["done"] = len(fetched) < expenses_state["page"]

        def refresh(_=None, *, reload_first: bool = True):
            if reload_first:
                _load_expenses_first()
            expenses = expenses_state["rows"]
            q = (search.value or "").strip().casefold()
            start = (date_from.value or "").strip()
            end = (date_to.value or "").strip()
            filtered = [
                e for e in expenses
                if (not q or q in f"{e.get('description','')} {e.get('category_name','')} {e.get('reference','')}".casefold())
                and (not start or str(e.get("expense_date") or "") >= start)
                and (not end or str(e.get("expense_date") or "") <= end)
            ]
            if grid_sort["key"]:
                sort_key = grid_sort["key"]
                reverse = grid_sort["dir"] == "desc"

                def sort_value(expense):
                    if sort_key == "amount":
                        try:
                            return float(expense.get(sort_key) or 0)
                        except (TypeError, ValueError):
                            return 0.0
                    return str(expense.get(sort_key) or "")

                filtered.sort(key=sort_value, reverse=reverse)
            _ecode = currency.get_display_currency(self.ctx.settings)
            _ecur = currency.get_exchange_rate(self.ctx.settings)

            def _erate(e) -> float:
                if _ecode == currency.DISPLAY_CURRENCY_USD:
                    return 1.0
                try:
                    rate = float(e.get("expense_exchange_rate") or 0)
                except (TypeError, ValueError):
                    rate = 0.0
                return rate if rate > 0 else _ecur

            total = sum(float(e.get("amount") or 0) * _erate(e) for e in filtered)
            categories = {str(e.get("category_name") or "بلا تصنيف") for e in filtered}
            summary.controls = metric_controls([
                kpi_card("إجمالي المصروفات في النتائج", self._disp(total), ft.Icons.PAYMENTS_OUTLINED, Colors.DANGER_DARK),
                kpi_card("عدد المصروفات", str(len(filtered)), ft.Icons.RECEIPT_OUTLINED, Colors.PRIMARY),
                kpi_card("التصنيفات", str(len(categories)), ft.Icons.CATEGORY_OUTLINED, Colors.PURPLE),
            ], page=self.page)
            export_state["rows"] = filtered
            grid.set_hidden_keys(columns_visibility.hidden_keys)
            if not filtered:
                grid.set_rows([])
                if expenses:
                    list_switch.content = empty_state(
                        "لا توجد مصروفات مطابقة",
                        icon=ft.Icons.RECEIPT_OUTLINED,
                        hint="جرّب تغيير البحث أو عوامل التصفية",
                    )
                else:
                    list_switch.content = empty_state(
                        "لا توجد مصروفات بعد",
                        icon=ft.Icons.RECEIPT_OUTLINED,
                        hint="سجّل أول مصروف لمتابعة تكاليف النشاط",
                        action_label="مصروف جديد",
                        on_action=lambda _: self.show_expense_dialog(),
                    )
                self.page.update()
                return
            shown = filtered[: render_limit["n"]]
            grid.set_rows(shown)

            def load_more_expenses(_=None) -> None:
                if len(filtered) > render_limit["n"]:
                    render_limit["n"] += 100
                elif not expenses_state["done"]:
                    fetched = self.ctx.expenses.list_expenses(
                        limit=expenses_state["page"], offset=expenses_state["offset"]
                    )
                    expenses_state["offset"] += len(fetched)
                    expenses_state["done"] = len(fetched) < expenses_state["page"]
                    expenses_state["rows"].extend(fetched)
                    render_limit["n"] += 100
                else:
                    return
                refresh(reload_first=False)

            # Infinite scroll (no button).
            scroll_gate["fn"] = load_more_expenses
            grid_more.visible = False
            list_switch.content = desktop_list
            self.page.update()

        def refresh_from_search(_=None):
            render_limit["n"] = 100
            refresh()

        search.on_change = refresh_from_search
        # Same sticky-header / scrolling-body split as show_vouchers and
        # invoice_view: section tabs + search stay pinned, KPI cards and the
        # expense list scroll together beneath them.
        sticky_header = ft.Container(
            ft.Column(
                [
                    self._section_nav("expenses"),
                    filter_bar([
                        ft.Container(search, width=280),
                        date_from, date_to,
                        preset_select("all", set_period),
                        primary_button(
                            "مصروف جديد", icon=ft.Icons.ADD,
                            on_click=lambda _: self.show_expense_dialog(),
                            width=None, size="md",
                        ),
                        columns_button, export_button, density_button,
                        summary_toggle,
                    ]),
                ],
                spacing=10,
            ),
            padding=ft.padding.only(left=16, right=16, top=14, bottom=12),
            bgcolor=Colors.WHITE,
            border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
            shadow=Shadow.SM,
        )
        scroll_body = ft.Container(
            ft.Column(
                [
                    summary,
                    list_switch,
                    ft.Container(height=24),
                ],
                spacing=12,
                # Outer bar hidden; the expense grid owns the visible one.
                scroll=ft.ScrollMode.HIDDEN,
                expand=True,
            ),
            expand=True,
            padding=ft.padding.only(top=12, left=16, right=16),
        )
        self.content.content = ft.Column([sticky_header, scroll_body], spacing=0, expand=True)
        refresh()

    def show_expense_dialog(self, expense_id: int | None = None) -> None:
        existing = self.ctx.expenses.get_expense(expense_id) if expense_id else None
        # PHASE10 wave2 (B4): optional receipt photo captured with the system
        # camera (see native_files.capture_receipt). Bytes stay in memory here
        # and are written straight into the expense row's BLOB column on save
        # -- no temp file on the device, and it travels with every backup.
        import base64 as _b64

        _stored = self.ctx.expenses.get_expense_receipt(expense_id) if expense_id else None
        receipt_photo: dict = {
            "bytes": (_stored["image"] if _stored else None),
            "name": (_stored.get("name") if _stored else None),
        }

        def _photo_preview_controls() -> list:
            if receipt_photo["bytes"]:
                return [
                    ft.Container(
                        ft.Image(src_base64=_b64.b64encode(receipt_photo["bytes"]).decode("ascii"), height=130, fit=ft.ImageFit.COVER),
                        border_radius=12, clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
                    ),
                    ft.Text(receipt_photo["name"] or "receipt.jpg", size=11, color=Colors.TEXT_SECONDARY),
                ]
            return [ft.Text("لا توجد صورة إيصال — يمكنك التقاطها من زر التصوير", size=11, color=Colors.TEXT_FAINT)]

        photo_area = ft.Column(_photo_preview_controls(), spacing=6, horizontal_alignment=ft.CrossAxisAlignment.CENTER)

        async def _capture_receipt(_=None):
            if self.native_files is None:
                self.notify("صورة الإيصال غير مدعومة في هذا البناء")
                return
            try:
                shot = await self.native_files.capture_receipt(filename="receipt.jpg")
            except (RuntimeError, OSError) as exc:
                self.notify(str(exc), kind="error")
                return
            if not shot:
                return  # المستخدم تراجع عن التصوير — ليس خطأ
            receipt_photo["bytes"] = _b64.b64decode(shot["bytes"])
            receipt_photo["name"] = shot.get("name") or "receipt.jpg"
            photo_area.controls = _photo_preview_controls()
            self.page.update()
            self.notify("تم التقاط صورة الإيصال", kind="success")

        def _remove_receipt(_=None):
            receipt_photo["bytes"] = None
            receipt_photo["name"] = None
            photo_area.controls = _photo_preview_controls()
            self.page.update()

        capture_fallback = feature_status("camera_capture") == "fallback:file-pick"
        capture_button = ft.OutlinedButton(
            "اختيار صورة الإيصال" if capture_fallback else "التقاط صورة الإيصال",
            icon=ft.Icons.IMAGE_OUTLINED if capture_fallback else ft.Icons.PHOTO_CAMERA_OUTLINED,
            on_click=lambda _: self.page.run_task(_capture_receipt),
        )
        remove_button = ft.TextButton(
            "إزالة الصورة", icon=ft.Icons.DELETE_OUTLINE, on_click=_remove_receipt,
        )
        photo_buttons = [capture_button] + ([remove_button] if receipt_photo["bytes"] else [])
        description_value = str(existing.get("description") or "مصروف") if existing else "مصروف"
        reference_value = str(existing.get("reference") or "") if existing else ""
        amount = SmartAmountField(
            label=currency.amount_field_label("المبلغ", self.ctx.settings),
            value=currency.to_input_text(existing.get("amount", 0) if existing else 0, self.ctx.settings),
        )
        edate = SmartDateField(label="التاريخ", value=str(existing["expense_date"] if existing else date.today().isoformat()))
        notes = SelectAllTextField(label="ملاحظات", value=(existing.get("notes") or "") if existing else "", multiline=True)
        _exp_boxes = self.ctx.cashboxes.list_boxes(include_inactive=False)
        cashbox_dd = ft.Dropdown(
            label="الدفع من صندوق",
            options=[ft.dropdown.Option(str(b["id"]), b["name"]) for b in _exp_boxes],
            value=str(existing["cashbox_id"]) if existing and existing.get("cashbox_id") else
                  next((str(b["id"]) for b in _exp_boxes if b.get("is_default")), (str(_exp_boxes[0]["id"]) if _exp_boxes else None)),
            filled=True, bgcolor=Colors.BACKGROUND_ALT, border_radius=Radius.MD, border_color=Colors.BORDER,
        )
        sheet = new_form_sheet()

        try:
            _cats = self.ctx.expenses.list_categories()
        except Exception:
            _cats = []
        category_dd = ft.Dropdown(
            label="التصنيف",
            options=[ft.dropdown.Option("", "— بلا تصنيف —")] + [
                ft.dropdown.Option(str(c["id"]), str(c["name"])) for c in _cats
            ],
            value=str(existing["category_id"]) if existing and existing.get("category_id") else "",
            filled=True, bgcolor=Colors.BACKGROUND_ALT, border_radius=Radius.MD, border_color=Colors.BORDER,
        )
        new_category = SelectAllTextField(label="أو أضف تصنيفًا جديدًا")
        add_category_btn = ft.OutlinedButton("إضافة", icon=ft.Icons.ADD)

        def _add_category(_=None):
            nm = (new_category.value or "").strip()
            if not nm:
                self.notify("أدخل اسم التصنيف")
                return
            try:
                cid = self.ctx.expenses.create_category(nm)
            except Exception as exc:
                self.notify(str(exc), kind="error")
                return
            try:
                updated = self.ctx.expenses.list_categories()
            except Exception:
                updated = []
            category_dd.options = [ft.dropdown.Option("", "— بلا تصنيف —")] + [
                ft.dropdown.Option(str(c["id"]), str(c["name"])) for c in updated
            ]
            category_dd.value = str(cid)
            new_category.value = ""
            self.page.update()

        add_category_btn.on_click = _add_category

        def close(_=None):
            self.page.close(sheet)

        def save(_):
            try:
                kwargs = {
                    "amount": currency.parse_display_input(amount.value, self.ctx.settings),
                    "description": description_value,
                    "expense_date": edate.value,
                    "category_id": int(category_dd.value) if category_dd.value else None,
                    "reference": reference_value,
                    "notes": notes.value,
                    "receipt_image": receipt_photo["bytes"],
                    "receipt_name": receipt_photo["name"],
                    "cashbox_id": int(cashbox_dd.value) if cashbox_dd.value else None,
                }
                if expense_id:
                    self.ctx.expenses.update_expense(expense_id, **kwargs)
                else:
                    self.ctx.expenses.create_expense(**kwargs)
                close()
                self.notify("تم حفظ المصروف")
                self.show_expenses()
                self._changed()
            except Exception as exc:
                self.notify(str(exc), kind="error")

        render_form_sheet(
            self.page, sheet,
            title="تعديل مصروف" if expense_id else "مصروف جديد",
            fields=[
                ft.ResponsiveRow(
                    [
                        ft.Container(amount, col={"xs": 12, "md": 6}),
                        ft.Container(edate, col={"xs": 12, "md": 6}),
                        ft.Container(cashbox_dd, col={"xs": 12, "md": 6}),
                        ft.Container(category_dd, col={"xs": 12, "md": 6}),
                        ft.Container(
                            ft.Row([new_category, add_category_btn], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                            col={"xs": 12, "md": 6},
                        ),
                        ft.Container(notes, col={"xs": 12, "md": 6}),
                        ft.Container(
                            ft.Column(
                                [
                                    ft.Text("إيصال (اختياري)", size=12, weight=ft.FontWeight.W_600),
                                    photo_area,
                                    ft.Row(photo_buttons, wrap=True),
                                ],
                                spacing=8,
                                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                            padding=12,
                            bgcolor=Colors.BACKGROUND,
                            border=ft.border.all(1, Colors.BORDER),
                            border_radius=Radius.MD,
                            col={"xs": 12, "md": 6},
                        ),
                    ],
                    spacing=12,
                    run_spacing=10,
                    rtl=True,
                )
            ],
            on_close=close, on_save=save,
        )
        try:
            sheet.content.height = sheets.sheet_height(
                self.page, 0.62, min_height=460, max_height=760
            )
        except Exception:
            pass
        self.page.open(sheet)

    def show_receipt_photo(self, expense_id: int) -> None:
        receipt = self.ctx.expenses.get_expense_receipt(expense_id)
        if not receipt or not receipt.get("image"):
            self.notify("لا توجد صورة إيصال لهذا المصروف")
            return
        import base64 as _b64

        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text(receipt.get("name") or "صورة الإيصال", text_align=ft.TextAlign.CENTER),
            content=ft.Container(
                ft.Image(src_base64=_b64.b64encode(receipt["image"]).decode("ascii"), fit=ft.ImageFit.CONTAIN),
                border_radius=12, clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            ),
            actions=[ft.FilledButton("إغلاق", on_click=lambda _: self.page.close(dialog))],
            actions_alignment=ft.MainAxisAlignment.CENTER,
        )
        self.page.open(dialog)

    def confirm_delete_expense(self, expense_id: int) -> None:
        dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)

        def close(_=None):
            self.page.close(dialog)

        def delete(_):
            try:
                self.ctx.expenses.delete_expense(expense_id)
                self.page.close(dialog)
                self.notify("تم حذف المصروف", kind="success", sound_kind="delete")
                self.show_expenses()
                self._changed()
            except Exception as exc:
                self.page.close(dialog)
                self.notify(str(exc), kind="error")

        dialog.title = ft.Text("حذف المصروف")
        dialog.content = ft.Text("سيتم حذف المصروف وعكس أثره على الصندوق والأرباح.")
        dialog.actions = [ft.TextButton("إلغاء", on_click=close), danger_button("حذف", on_click=delete)]
        self.page.open(dialog)

    def show_statements(self, party_type: str, party_id: int | None = None) -> None:
        self._clear_context_actions()
        self._active_finance_view = "customers" if party_type == "customer" else "suppliers"
        source = self.ctx.customers.list() if party_type == "customer" else self.ctx.suppliers.list()
        title = "كشف حساب العملاء" if party_type == "customer" else "كشف حساب الموردين"
        active = "customers" if party_type == "customer" else "suppliers"
        self._set_header(title, "الرصيد والحركات على الحساب خلال فترة محددة")
        party_dd = SearchSelect(
            label="العميل" if party_type == "customer" else "المورد",
            choices=[(str(p["id"]), p["name"]) for p in source],
            collapsed_width=170, expanded_width=320,
        )
        date_from = DateChip(label="من تاريخ")
        date_to = DateChip(label="إلى تاريخ")
        result = ft.Column(spacing=8)
        export_actions = ft.Row(visible=False, wrap=True)
        statement_summary = ft.Container()
        statement_summary_button = self._summary_toggle(statement_summary)
        statement_rows: list[dict] = []
        export_rows: list[dict] = []
        sort_state = {"key": None, "direction": None}

        def open_statement_source(row: dict) -> None:
            source_type = str(row.get("source_type") or "")
            try:
                source_id = int(row["source_id"]) if row.get("source_id") is not None else None
            except (TypeError, ValueError):
                source_id = None
            if source_id is None:
                return
            if source_type == "invoice" and self.on_open_invoice:
                self.on_open_invoice(source_id)
            elif source_type == "payment":
                self._open_payment_source(source_id)

        def sort_statement(key: str | None, direction: str | None) -> None:
            sort_state.update(key=key, direction=direction)
            export_rows[:] = list(statement_rows)
            if key:
                reverse = direction == "desc"
                export_rows.sort(
                    key=lambda row: (
                        float(row.get(key) or 0)
                        if key in {"debit", "credit", "movement", "balance"}
                        else str(row.get(key) or "")
                    ),
                    reverse=reverse,
                )
            statement_grid.set_rows(export_rows)

        statement_grid = DataGrid(
            columns=PARTY_STATEMENT_GRID_COLUMNS,
            rows=[],
            page=self.page,
            viewport_height=max(320, min(600, int((self.page.height or 760) * 0.55))),
            boxed=True,
            center_cells=True,
            on_sort=sort_statement,
            on_row_activate=open_statement_source,
            on_row_menu=lambda row: [
                ("فتح المستند المصدر", ft.Icons.OPEN_IN_NEW_ROUNDED,
                 lambda selected=row: open_statement_source(selected))
            ] if row.get("source_id") is not None and row.get("source_type") in {"invoice", "payment"} else [],
            activate_tooltip="فتح المستند المصدر",
            empty_text="لا توجد حركات في الفترة المحددة",
            formatter=lambda col, value, row: (
                (
                    self._disp(currency.row_display_value({}, value, self.ctx.settings))
                    if col.key == "balance"
                    else self._row_display(row, value)
                ) if col.kind == "money"
                else str(value or row.get("source_label") or "—")
            ),
        )

        statement_tools = (
            _grid_columns_button(self.page, self.ctx.settings, statement_grid, PARTY_STATEMENT_GRID_COLUMNS, "statement"),
            _grid_density_button(self.page, self.ctx.settings, statement_grid, "statement"),
        )

        async def export_statement_csv(_=None):
            if not export_rows:
                self.notify("لا توجد حركات للتصدير", kind="warning")
                return
            if self.native_files is None:
                self.notify("تصدير الملفات غير مهيأ في هذا البناء", kind="error")
                return
            try:
                path = Path(tempfile.gettempdir()) / f"nano_statement_{party_type}_{party_dd.value}_{datetime.now():%Y%m%d_%H%M%S}.csv"
                with open(path, "w", encoding="utf-8-sig", newline="") as stream:
                    writer = _csv.writer(stream)
                    writer.writerow(["التاريخ", "المصدر", "البيان", "مدين", "دائن", "الحركة", "الرصيد"])
                    for row in export_rows:
                        writer.writerow([
                            row.get("entry_date"), row.get("source_label"), row.get("description"),
                            row.get("debit"), row.get("credit"), row.get("movement"), row.get("balance"),
                        ])
                await self.native_files.share_file(str(path), mime_type="text/csv", subject="تصدير كشف الحساب")
            except Exception as exc:
                self.notify(str(exc), kind="error")

        def statement_document_html() -> str:
            return self.ctx.documents.statement_html(
                party_type,
                int(party_dd.value),
                date_from=(date_from.value or "").strip() or None,
                date_to=(date_to.value or "").strip() or None,
            )

        async def print_statement(_):
            if not party_dd.value:
                self.notify("اختر الحساب أولًا")
                return
            if self.native_files is None:
                self.notify("الطباعة الأصلية غير مهيأة في هذا البناء")
                return
            async def print_selected(layout: str, width: int) -> None:
                try:
                    html = apply_print_profile(statement_document_html(), layout, width)
                    await self.native_files.print_html(
                        html,
                        name=f"nano-statement-{party_type}-{party_dd.value}",
                        paper_layout=layout,
                        roll_width_mm=width,
                    )
                except Exception as exc:
                    self.notify(str(exc), kind="error")

            open_print_profile_dialog(
                self.page,
                self.ctx.settings,
                print_selected,
                surface="statement",
                native_files=self.native_files,
                preview_builder=lambda _layout, _width: statement_document_html(),
            )

        async def share_statement_pdf(_):
            if not party_dd.value:
                self.notify("اختر الحساب أولًا")
                return
            if self.native_files is None:
                self.notify("تصدير PDF غير مهيأ في هذا البناء")
                return
            async def share_selected(layout: str, width: int) -> None:
                try:
                    html = apply_print_profile(statement_document_html(), layout, width)
                    await self.native_files.share_pdf(
                        html,
                        filename=f"nano_statement_{party_type}_{party_dd.value}.pdf",
                        paper_layout=layout,
                        roll_width_mm=width,
                    )
                except Exception as exc:
                    self.notify(str(exc), kind="error")

            open_print_profile_dialog(
                self.page,
                self.ctx.settings,
                share_selected,
                title="تنسيق كشف PDF",
                surface="statement",
                native_files=self.native_files,
                preview_builder=lambda _layout, _width: statement_document_html(),
            )

        export_actions.controls = [
            ft.OutlinedButton("طباعة الكشف", icon=ft.Icons.PRINT_OUTLINED, on_click=print_statement),
            ft.OutlinedButton("مشاركة PDF", icon=ft.Icons.PICTURE_AS_PDF_OUTLINED, on_click=share_statement_pdf),
            ft.OutlinedButton("تصدير CSV", icon=ft.Icons.DOWNLOAD_OUTLINED, on_click=export_statement_csv),
            statement_summary_button,
            *statement_tools,
        ]

        def render(_=None):
            result.controls = []
            if not party_dd.value:
                export_actions.visible = False
                self.page.update()
                return
            try:
                data = self.ctx.statements.party_statement(
                    party_type,
                    int(party_dd.value),
                    date_from=(date_from.value or "").strip() or None,
                    date_to=(date_to.value or "").strip() or None,
                )
                export_actions.visible = True
                # Opening/closing balances are shown at today's rate (live revaluation).
                # Movements (debit/credit totals) keep their historical snapshot.
                statement_summary.content = metric_row([
                    kpi_card("رصيد نهاية الفترة", self._disp(data.get("closing_balance_display")), ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, Colors.PRIMARY),
                    kpi_card("رصيد بداية الفترة", self._disp(data.get("opening_balance_display")), ft.Icons.HISTORY_OUTLINED, Colors.PURPLE),
                    kpi_card("إجمالي المدين", self._disp(data.get("debit_total_display")), ft.Icons.ARROW_DOWNWARD, Colors.PRIMARY),
                    kpi_card("إجمالي الدائن", self._disp(data.get("credit_total_display")), ft.Icons.ARROW_UPWARD, Colors.PURPLE),
                    kpi_card("فواتير مفتوحة", str(len(data["open_invoices"])), ft.Icons.RECEIPT_LONG_OUTLINED, Colors.ORANGE),
                ], page=self.page)
                result.controls.append(statement_summary)
                statement_rows[:] = list(data["rows"])
                export_rows[:] = list(statement_rows)
                if sort_state["key"]:
                    sort_statement(sort_state["key"], sort_state["direction"])
                else:
                    statement_grid.set_rows(export_rows)
                result.controls.append(statement_grid)
            except Exception as exc:
                export_actions.visible = False
                self.notify(str(exc), kind="error")
            self.page.update()

        def render_from_filters(_=None):
            render()

        party_dd.on_change = render_from_filters
        def set_period(period: str):
            start, end = period_dates(period)
            date_from.value = start.isoformat() if start else ""
            date_to.value = end.isoformat() if end else ""
            render_from_filters()
        # Same sticky-header / scrolling-body split as the other finance
        # sections: section tabs and the account/date filters stay pinned,
        # the KPI cards and statement rows scroll beneath them.
        sticky_header = ft.Container(
            ft.Column(
                [
                    self._section_nav(active),
                    filter_bar([
                        ft.Container(party_dd, width=260),
                        date_from, date_to,
                        preset_select("all", set_period),
                        ft.FilledButton("عرض الكشف", icon=ft.Icons.SEARCH, on_click=render_from_filters),
                        export_actions,
                    ]),
                ],
                spacing=10,
            ),
            padding=ft.padding.only(left=16, right=16, top=14, bottom=12),
            bgcolor=Colors.WHITE,
            border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
            shadow=Shadow.SM,
        )
        scroll_body = ft.Container(
            ft.Column([result, ft.Container(height=24)], spacing=12, scroll=ft.ScrollMode.HIDDEN, expand=True),
            expand=True,
            padding=ft.padding.only(top=12, left=16, right=16),
        )
        self.content.content = ft.Column([sticky_header, scroll_body], spacing=0, expand=True)
        if party_id is not None:
            # Deep-link entry (party card, receivables report): preselect
            # the account and render immediately instead of waiting for a
            # manual pick. Unknown ids simply leave the picker empty.
            try:
                wanted = str(int(party_id))
            except (TypeError, ValueError):
                wanted = None
            if wanted is not None and any(str(p["id"]) == wanted for p in source):
                party_dd.value = wanted
                render_from_filters()
                return
        self.page.update()

    def show_ledger(self) -> None:
        """General-ledger hub with sortable trial-balance and activity tables."""
        self._clear_context_actions()
        self._active_finance_view = "ledger"
        self._set_header("دفتر الأستاذ", "ميزان المراجعة وكشوف الحسابات من القيود المرحلة")
        account_dd = SearchSelect(
            label="الحساب",
            choices=[(code, label) for code, (label, _) in StatementService.ACCOUNT_LABELS.items()],
            collapsed_width=170, expanded_width=320,
        )
        date_from = DateChip(label="من تاريخ")
        date_to = DateChip(label="إلى تاريخ")
        result = ft.Column(spacing=8)
        trial_rows: list[dict] = []
        account_rows: list[dict] = []
        export_rows: list[dict] = []
        trial_sort = {"key": None, "direction": None}
        ledger_sort = {"key": None, "direction": None}

        def sort_rows(rows: list[dict], key: str | None, direction: str | None, numeric: set[str]) -> list[dict]:
            ordered = list(rows)
            if key:
                ordered.sort(
                    key=lambda row: float(row.get(key) or 0) if key in numeric else str(row.get(key) or ""),
                    reverse=direction == "desc",
                )
            return ordered

        def sort_trial(key: str | None, direction: str | None) -> None:
            trial_sort.update(key=key, direction=direction)
            trial_grid.set_rows(sort_rows(trial_rows, key, direction, {"debit", "credit", "balance"}))

        def sort_ledger(key: str | None, direction: str | None) -> None:
            ledger_sort.update(key=key, direction=direction)
            export_rows[:] = sort_rows(account_rows, key, direction, {"debit", "credit", "movement", "balance"})
            ledger_grid.set_rows(export_rows)

        def pick_account(row: dict) -> None:
            account_dd.value = str(row.get("code") or "")
            try:
                account_dd.update()
            except Exception:
                pass
            render_from_filters()

        def open_ledger_source(row: dict) -> None:
            source_type = str(row.get("source_type") or "")
            try:
                source_id = int(row["source_id"]) if row.get("source_id") is not None else None
            except (TypeError, ValueError):
                source_id = None
            if source_id is None:
                return
            if source_type == "invoice" and self.on_open_invoice:
                self.on_open_invoice(source_id)
            elif source_type == "payment":
                self._open_payment_source(source_id)

        trial_grid = DataGrid(
            layout_page=self.page,
            columns=TRIAL_BALANCE_GRID_COLUMNS,
            rows=[],
            viewport_height=250,
            boxed=True,
            center_cells=True,
            on_sort=sort_trial,
            on_row_activate=pick_account,
            on_row_menu=lambda row: [
                ("عرض حركات الحساب", ft.Icons.OPEN_IN_NEW_ROUNDED,
                 lambda selected=row: pick_account(selected))
            ],
            activate_tooltip="عرض حركات الحساب",
            empty_text="لا توجد قيود",
            formatter=lambda col, value, row: self._row_display(row, value) if col.kind == "money" else str(value or ""),
        )
        ledger_grid = DataGrid(
            layout_page=self.page,
            columns=LEDGER_GRID_COLUMNS,
            rows=[],
            viewport_height=max(320, min(600, int((self.page.height or 760) * 0.55))),
            boxed=True,
            center_cells=True,
            on_sort=sort_ledger,
            on_row_activate=open_ledger_source,
            on_row_menu=lambda row: [
                ("فتح المستند المصدر", ft.Icons.OPEN_IN_NEW_ROUNDED,
                 lambda selected=row: open_ledger_source(selected))
            ] if row.get("source_id") is not None and row.get("source_type") in {"invoice", "payment"} else [],
            activate_tooltip="فتح المستند المصدر",
            empty_text="لا توجد حركات لهذا الحساب في الفترة المحددة",
            formatter=lambda col, value, row: (
                self._row_display(row, value) if col.kind == "money"
                else str(value or row.get("party_name") or "—")
            ),
        )
        trial_tools = (
            _grid_columns_button(self.page, self.ctx.settings, trial_grid, TRIAL_BALANCE_GRID_COLUMNS, "trial"),
            _grid_density_button(self.page, self.ctx.settings, trial_grid, "trial"),
        )
        ledger_tools = (
            _grid_columns_button(self.page, self.ctx.settings, ledger_grid, LEDGER_GRID_COLUMNS, "ledger"),
            _grid_density_button(self.page, self.ctx.settings, ledger_grid, "ledger"),
        )
        export_button = ft.OutlinedButton("تصدير CSV", icon=ft.Icons.DOWNLOAD_OUTLINED)

        async def export_ledger(_=None):
            if self.native_files is None:
                self.notify("تصدير الملفات غير مهيأ في هذا البناء", kind="error")
                return
            try:
                if account_dd.value:
                    rows = export_rows
                    filename = "nano_general_ledger"
                    headers = ["التاريخ", "المصدر", "الطرف", "البيان", "مدين", "دائن", "الحركة", "الرصيد"]
                    values = lambda row: [
                        row.get("entry_date"), row.get("source_label"), row.get("party_name"),
                        row.get("description"), row.get("debit"), row.get("credit"),
                        row.get("movement"), row.get("balance"),
                    ]
                else:
                    rows = sort_rows(trial_rows, trial_sort["key"], trial_sort["direction"], {"debit", "credit", "balance"})
                    filename = "nano_trial_balance"
                    headers = ["الحساب", "اسم الحساب", "مدين", "دائن", "الرصيد"]
                    values = lambda row: [row.get("code"), row.get("label"), row.get("debit"), row.get("credit"), row.get("balance")]
                if not rows:
                    self.notify("لا توجد بيانات للتصدير", kind="warning")
                    return
                path = Path(tempfile.gettempdir()) / f"{filename}_{datetime.now():%Y%m%d_%H%M%S}.csv"
                with open(path, "w", encoding="utf-8-sig", newline="") as stream:
                    writer = _csv.writer(stream)
                    writer.writerow(headers)
                    writer.writerows(values(row) for row in rows)
                await self.native_files.share_file(str(path), mime_type="text/csv", subject="تصدير دفتر الأستاذ")
            except Exception as exc:
                self.notify(str(exc), kind="error")

        export_button.on_click = export_ledger

        # Ledger KPIs follow the same convention as the other finance tabs:
        # hidden by default, revealed by the toolbar toggle (persisted).
        kpi_state = {
            "v": str(self.ctx.settings.get("ui.finance_kpi_visible", "0")).strip().lower() in ("1", "true", "yes", "on"),
            "boxes": [],
        }

        def _kpi(controls, spacing: int = 8):
            box = metric_row(controls, spacing=spacing, page=self.page)
            box.visible = kpi_state["v"]
            kpi_state["boxes"].append(box)
            return box

        def _toggle_kpi(_=None):
            kpi_state["v"] = not kpi_state["v"]
            for box in kpi_state["boxes"]:
                box.visible = kpi_state["v"]
                try:
                    box.update()
                except Exception:
                    pass
            try:
                self.ctx.settings.set("ui.finance_kpi_visible", "1" if kpi_state["v"] else "0")
            except Exception:
                pass
            kpi_btn.icon = ft.Icons.VISIBILITY_OFF_OUTLINED if kpi_state["v"] else ft.Icons.INSIGHTS_OUTLINED
            try:
                kpi_btn.update()
            except Exception:
                pass

        kpi_btn = ft.IconButton(
            icon=ft.Icons.VISIBILITY_OFF_OUTLINED if kpi_state["v"] else ft.Icons.INSIGHTS_OUTLINED,
            tooltip="إظهار/إخفاء الإحصائيات",
            on_click=_toggle_kpi,
        )

        def render_trial() -> None:
            tb = self.ctx.statements.trial_balance()
            balanced = bool(tb["balanced"])
            result.controls.append(
                ft.Text("ميزان المراجعة", size=14, weight=ft.FontWeight.BOLD, color=Colors.TEXT_SECONDARY),
            )
            result.controls.append(
                _kpi([
                    kpi_card("إجمالي مدين", self._disp(tb.get("total_debit_display", tb["total_debit"])), ft.Icons.ARROW_DOWNWARD, Colors.PRIMARY),
                    kpi_card("إجمالي دائن", self._disp(tb.get("total_credit_display", tb["total_credit"])), ft.Icons.ARROW_UPWARD, Colors.PURPLE),
                    kpi_card("حالة التوازن", self._disp(abs(tb.get("difference_display", tb["difference"]))), ft.Icons.CHECK_CIRCLE_OUTLINE if balanced else ft.Icons.WARNING_AMBER_ROUNDED, Colors.SUCCESS if balanced else Colors.DANGER_DARK, suffix="متوازن" if balanced else "فرق غير مرحل"),
                ], spacing=8)
            )
            trial_rows[:] = list(tb["accounts"])
            trial_grid.set_rows(sort_rows(
                trial_rows, trial_sort["key"], trial_sort["direction"], {"debit", "credit", "balance"}
            ))
            result.controls.append(trial_grid)

        def render_account() -> None:
            data = self.ctx.statements.account_statement(
                str(account_dd.value),
                date_from=(date_from.value or "").strip() or None,
                date_to=(date_to.value or "").strip() or None,
            )
            result.controls.append(
                ft.Text(f"كشف حساب: {data['label']}", size=14, weight=ft.FontWeight.BOLD, color=Colors.TEXT_SECONDARY),
            )
            result.controls.append(
                _kpi([
                    kpi_card("الرصيد الافتتاحي", self._disp(data.get("opening_balance_display")), ft.Icons.HISTORY_OUTLINED, Colors.PURPLE),
                    kpi_card("إجمالي مدين", self._disp(data.get("debit_total_display")), ft.Icons.ARROW_DOWNWARD, Colors.PRIMARY),
                    kpi_card("إجمالي دائن", self._disp(data.get("credit_total_display")), ft.Icons.ARROW_UPWARD, Colors.PURPLE),
                    kpi_card("الرصيد الختامي", self._disp(data.get("closing_balance_display")), ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, Colors.SUCCESS),
                ], spacing=8)
            )
            account_rows[:] = list(data["rows"])
            export_rows[:] = sort_rows(
                account_rows, ledger_sort["key"], ledger_sort["direction"],
                {"debit", "credit", "movement", "balance"},
            )
            ledger_grid.set_rows(export_rows)
            result.controls.append(ledger_grid)

        def render(_=None):
            result.controls = []
            kpi_state["boxes"] = []
            try:
                render_trial()
                if account_dd.value:
                    render_account()
            except Exception as exc:
                self.notify(str(exc), kind="error")
            self.page.update()

        def render_from_filters(_=None):
            render()

        account_dd.on_change = render_from_filters
        def set_period(period: str):
            start, end = period_dates(period)
            date_from.value = start.isoformat() if start else ""
            date_to.value = end.isoformat() if end else ""
            render_from_filters()

        sticky_header = ft.Container(
            ft.Column(
                [
                    self._section_nav("ledger"),
                    filter_bar([
                        ft.Container(account_dd, width=260),
                        date_from, date_to,
                        preset_select("all", set_period),
                        kpi_btn,
                        *trial_tools,
                        *ledger_tools,
                        export_button,
                        ft.FilledButton("عرض", icon=ft.Icons.SEARCH, on_click=render_from_filters),
                    ]),
                ],
                spacing=10,
            ),
            padding=ft.padding.only(left=16, right=16, top=14, bottom=12),
            bgcolor=Colors.WHITE,
            border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
            shadow=Shadow.SM,
        )
        scroll_body = ft.Container(
            ft.Column([result, ft.Container(height=24)], spacing=12, scroll=ft.ScrollMode.HIDDEN, expand=True),
            expand=True,
            padding=ft.padding.only(top=12, left=16, right=16),
        )
        self.content.content = ft.Column([sticky_header, scroll_body], spacing=0, expand=True)
        render()
