from __future__ import annotations

import csv as _csv
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

import flet as ft
from nano_offline.components.filter_bar import toolbar_row
from nano_offline.components.metric_row import metric_row

from nano_offline.core.toast import toast
from nano_offline.core.party_reliability import grade_party

from nano_offline.components import (
    SelectAllTextField, SmartAmountField, SmartDateField, SearchSelect,
    empty_state, new_form_sheet, render_form_sheet, metric_controls, DataGrid, GridColumn,
)
from nano_offline.components.column_visibility import ColumnVisibility
from nano_offline.components.buttons import danger_button, danger_outline_button, primary_button, secondary_button
from nano_offline.components import sheets
from nano_offline.components.amount_chip import amount_chip
from nano_offline.components.detail_panel import DetailPanel
from nano_offline.components.detail_sheet import (
    detail_kv,
    detail_section,
    detail_sheet_content,
    detail_table,
)
from nano_offline.components.command_bar import RibbonAction
from nano_offline.components.print_profile import apply_print_profile, open_print_profile_dialog
from nano_offline.core.theme import Colors, Shadow
from nano_offline.core import detail_view_settings as dv
from nano_offline.core import currency, privacy


# Desktop grid columns for the customers/suppliers screens. Balance is the
# headline number; grade summarizes outstanding-invoice behavior.
PARTY_GRID_COLUMNS = [
    GridColumn("name", "الاسم", tooltip="اسم العميل أو المورد — اضغط للترتيب"),
    GridColumn("phone", "الهاتف", width=120, align="center", tooltip="رقم الهاتف المسجّل — يُخفى تلقائيًا على الشاشات الضيقة"),
    GridColumn("balance", "الرصيد", width=120, align="end", kind="money", color_role="signed", tooltip="الرصيد الحالي: موجب يعني مبلغًا مستحقًا على الطرف"),
    GridColumn("_grade", "التقييم", width=170, align="center", kind="badge", sortable=False, tooltip="تقييم انتظام السداد بناءً على الفواتير غير المسددة"),
]


class PartyCenter:
    """Shared customer/supplier list, search, detail dialog, add/edit/delete.

    A single instance is reused for both customers and suppliers; the
    repository and title are passed to :meth:`show_center` per navigation.
    Extracted from ``main.py`` (previously the inline ``party_view`` closure).
    """

    def __init__(self, page: ft.Page, ctx, content: ft.Container, *, native_files=None, on_title_change=None, on_open_receipt=None, on_open_payment=None, on_open_statement=None, on_context_actions=None):
        self.page = page
        self.ctx = ctx
        self.content = content
        self.native_files = native_files
        self.on_title_change = on_title_change
        self.on_open_receipt = on_open_receipt
        self.on_open_payment = on_open_payment
        self.on_open_statement = on_open_statement
        # Publishes the screen's primary actions into the shell's command
        # strip (under the tab), like the items screen.
        self.on_context_actions = on_context_actions

    def _set_header(self, title: str, subtitle: str = "") -> None:
        if self.on_title_change:
            self.on_title_change(title, subtitle)

    def money(self, value, field: str = "total") -> str:
        return privacy.money_ctx(value, self.ctx, field=field)

    def notify(self, text: str, kind: str | None = None, sound_kind: str | None = None) -> None:
        toast(self.page, text, kind=kind, sound_kind=sound_kind)

    def show_center(self, repo, title: str) -> None:
        page = self.page
        content = self.content
        notify = self.notify
        money = self.money
        is_customer = repo.table == "customers"
        singular = "العميل" if is_customer else "المورد"
        self._set_header(title, f"إدارة بيانات {title} والحسابات المرتبطة")
        search = SelectAllTextField(
            label=f"بحث في {title}",
            hint_text="الاسم أو الهاتف",
            prefix_icon=ft.Icons.SEARCH,
            expand=True,
            on_focus=lambda e: grid.disarm(),
        )
        # Same paging as the items/invoices screens: build only a page of
        # rows at a time instead of every matching customer/supplier.
        render_limit = {"n": 100}
        summary_row = metric_row([], page=page)

        # ---- desktop grid (same spreadsheet treatment as items/invoices) --
        grid_sort = {"key": None, "dir": None}
        density_state = {"compact": self.ctx.settings.get("ui.parties_density", "comfortable") == "compact"}
        selected_state = {"rows": []}
        outstanding_state = {"map": {}}
        export_state = {"rows": []}
        columns_visibility = ColumnVisibility(
            columns=PARTY_GRID_COLUMNS,
            settings=self.ctx.settings,
            preference_key="ui.parties_hidden_columns",
            auto_hidden={"phone"} if (page.width or 1200) < 720 else set(),
            on_change=lambda: (
                grid.set_hidden_keys(columns_visibility.hidden_keys),
                page.update(),
            ),
        )
        columns_button = columns_visibility.button()

        async def export_csv(_=None) -> None:
            rows_out = export_state["rows"]
            if not rows_out:
                notify("لا توجد بيانات للتصدير", kind="warning")
                return
            if self.native_files is None:
                notify("تصدير الملفات غير مهيأ في هذا البناء", kind="error")
                return
            try:
                path = Path(tempfile.gettempdir()) / f"nano_parties_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
                with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                    writer = _csv.writer(fh)
                    writer.writerow(["الاسم", "الهاتف", "العنوان", "الرصيد", "التقييم"])
                    for party in rows_out:
                        rel = party_grade(party)
                        writer.writerow([
                            party.get("name") or "",
                            party.get("phone") or "",
                            party.get("address") or "",
                            party.get("balance") or 0,
                            (rel or {}).get("label") or "",
                        ])
                await self.native_files.share_file(str(path), mime_type="text/csv", subject=f"تصدير {title}")
                notify("تم تجهيز ملف CSV (بترميز يفتح في Excel العربي)")
            except Exception as exc:
                notify(str(exc), kind="error")

        export_button = ft.IconButton(
            icon=ft.Icons.FILE_DOWNLOAD_OUTLINED,
            tooltip="تصدير CSV للعرض الحالي",
            on_click=export_csv,
        )

        def party_grade(row: dict) -> dict | None:
            try:
                return grade_party(
                    balance=float(row.get("balance") or 0),
                    outstanding_rows=outstanding_state["map"].get(int(row.get("id") or 0), []),
                )
            except Exception:
                return None

        def _grid_formatter(col, value, row):
            if col.key == "balance":
                disp = row.get("_balance_display")
                if disp is None:
                    return money(value)
                if privacy.hidden(self.ctx):
                    return privacy.MASK_TEXT
                return currency.format_display_value(disp, self.ctx.settings)
            if col.key == "phone":
                return str(value or "—")
            if col.key == "_grade":
                rel = party_grade(row)
                if not rel:
                    return ("—", Colors.TEXT_SECONDARY, Colors.BACKGROUND)
                label = rel["label"]
                if rel.get("max_age_days"):
                    label = f"{label} · {rel['max_age_days']}ي"
                return (label, getattr(Colors, rel["color_token"], Colors.PRIMARY), getattr(Colors, rel["bg_token"], Colors.PRIMARY_BG))
            return None

        def party_row_bg(row: dict) -> str | None:
            rel = party_grade(row)
            if rel and rel.get("color_token") == "danger":
                return Colors.DANGER_BG
            return None

        def party_expand_panel(row: dict) -> ft.Control:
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
                    chip(ft.Icons.PHONE_OUTLINED, "الهاتف", str(row.get("phone") or "بلا هاتف")),
                    chip(ft.Icons.LOCATION_ON_OUTLINED, "العنوان", str(row.get("address") or "بلا عنوان")),
                    chip(ft.Icons.CALENDAR_MONTH_OUTLINED, "أُضيف", str(row.get("created_at") or "—")[:10]),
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

        def small_metric(label: str, value: str, icon, accent: str):
            return ft.Container(
                ft.Row(
                    [
                        ft.Container(ft.Icon(icon, size=19, color=accent), width=38, height=38, alignment=ft.alignment.center, bgcolor=Colors.BACKGROUND, border_radius=12),
                        ft.Column([ft.Text(label, size=10, color=Colors.TEXT_SECONDARY), ft.Text(value, size=17, weight=ft.FontWeight.BOLD)], spacing=1, expand=True),
                    ]
                ),
                padding=11,
                bgcolor=Colors.WHITE,
                border=ft.border.all(1, Colors.BORDER),
                border_radius=16,
                shadow=Shadow.SM,
            )

        def _split_opening(raw: float) -> tuple[float, str]:
            """Natural signed opening balance -> (magnitude, debit/credit side)."""
            if is_customer:
                return (raw, "debit") if raw >= 0 else (-raw, "credit")
            return (raw, "credit") if raw >= 0 else (-raw, "debit")

        def _natural_from(magnitude_usd: float, side: str) -> float:
            """(magnitude, side) -> the party's natural signed balance.

            Customer: debit = positive (receivable), credit = negative.
            Supplier: credit = positive (payable), debit = negative.
            """
            is_debit = str(side or "").strip().lower() == "debit"
            positive = is_debit if is_customer else (not is_debit)
            value = abs(float(magnitude_usd or 0))
            return value if positive else -value

        default_side = "debit" if is_customer else "credit"

        def _confirm_opening_change(on_confirm) -> None:
            dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)

            def close_d(_=None):
                page.close(dialog)

            def yes(_=None):
                close_d()
                on_confirm(None)

            dialog.title = ft.Text("تعديل الرصيد الافتتاحي")
            dialog.content = ft.Text(
                "سيُعاد ترحيل القيد الافتتاحي لهذا الحساب وتُحدَّث الأرصدة وكشف الحساب. "
                "تُسجَّل العملية في سجل التدقيق. هل تريد المتابعة؟"
            )
            dialog.actions = [
                ft.TextButton("إلغاء", on_click=close_d),
                primary_button("متابعة", on_click=yes, width=None, size="md"),
            ]
            page.open(dialog)

        def open_editor(party: dict | None = None):
            settings = self.ctx.settings
            raw_opening, party_side = _split_opening(float((party or {}).get("opening_balance") or 0))
            name = SelectAllTextField(label="الاسم", value=(party or {}).get("name", ""))
            phone = SelectAllTextField(label="الهاتف", value=(party or {}).get("phone") or "", keyboard_type=ft.KeyboardType.PHONE)
            address = SelectAllTextField(label="العنوان", value=(party or {}).get("address") or "", multiline=True, min_lines=1, max_lines=3)
            opening = SmartAmountField(
                label=currency.amount_field_label("الرصيد الافتتاحي", settings),
                value=currency.to_input_text(raw_opening, settings),
            )
            side = SearchSelect(
                label="نوع الرصيد الافتتاحي",
                choices=[("debit", "مدين (عليه)"), ("credit", "دائن (له)")],
                value=party_side, allow_clear=False, dropdown=True,
            )
            opening_date = SmartDateField(
                label="تاريخ الرصيد الافتتاحي",
                value=str((party or {}).get("opening_balance_date") or date.today().isoformat()),
            )
            party_curr = SearchSelect(
                label="عملة التعامل",
                choices=[("inherit", "موروثة (عملة العرض)"), ("SYP", "ليرة سورية (ل.س)"), ("USD", "دولار أمريكي ($)")],
                value=str((party or {}).get("currency") or "inherit"), allow_clear=False, dropdown=True,
            )
            credit = SmartAmountField(
                label=currency.amount_field_label("سقف الائتمان (اختياري)", settings),
                value=currency.to_input_text(float((party or {}).get("credit_limit") or 0), settings),
            )
            notes = SelectAllTextField(label="ملاحظات", value=(party or {}).get("notes") or "", multiline=True, min_lines=1, max_lines=2)
            sheet = new_form_sheet()

            def close(_=None):
                page.close(sheet)

            def payload() -> dict:
                magnitude = currency.parse_display_input(opening.value, settings)
                return {
                    "name": (name.value or "").strip(),
                    "phone": phone.value,
                    "address": address.value,
                    "opening_balance": _natural_from(magnitude, side.value or default_side),
                    "opening_balance_date": (opening_date.value or date.today().isoformat()),
                    "currency": "" if (party_curr.value in (None, "inherit")) else party_curr.value,
                    "credit_limit": max(0.0, currency.parse_display_input(credit.value, settings)),
                    "notes": notes.value,
                }

            def commit(_=None):
                try:
                    data = payload()
                    name_value, phone_value, address_value = data.pop("name"), data.pop("phone"), data.pop("address")
                    if party:
                        repo.update(int(party["id"]), name_value, phone_value, address_value, **data)
                        message = f"تم تحديث {singular}"
                    else:
                        repo.create(name_value, phone_value, address_value, **data)
                        message = f"تمت إضافة {singular}"
                    close()
                    notify(message, sound_kind="save")
                    refresh()
                except Exception as exc:
                    notify(str(exc), kind="error")

            def save(_=None):
                if party:
                    old = float(party.get("opening_balance") or 0)
                    try:
                        new = payload()["opening_balance"]
                    except Exception:
                        new = old
                    if abs(new - old) > 1e-9:
                        _confirm_opening_change(commit)
                        return
                commit()

            render_form_sheet(
                page, sheet,
                title=f"{'تعديل' if party else 'إضافة'} {singular}",
                fields=[name, phone, address, opening, side, opening_date, party_curr, credit, notes],
                on_close=close, on_save=save,
            )
            page.open(sheet)

        def open_bulk_sheet():
            """Bulk add several customers/suppliers in one editable table."""
            settings = self.ctx.settings
            existing_names = {str(p.get("name") or "").strip().casefold() for p in repo.list()}
            row_defaults = {
                "name": "", "phone": "", "address": "", "opening": 0.0,
                "side": default_side, "currency": "inherit", "credit_limit": 0.0, "notes": "",
            }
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

            def close(_=None):
                page.close(sheet)
                try:
                    grid.attach()
                except Exception:
                    pass

            sheet.on_dismiss = lambda e: grid.attach()

            def formatter(col, value, row):
                if col.key in ("opening", "credit_limit"):
                    return self.money(value, field="price") if value else ""
                if col.key == "side":
                    return "مدين" if str(value or default_side) == "debit" else "دائن"
                if col.key == "currency":
                    return {"inherit": "موروثة", "": "موروثة", "SYP": "ل.س", "USD": "$"}.get(str(value or ""), "موروثة")
                if col.key == "_status":
                    n = str(row.get("name") or "").strip()
                    if not n:
                        return ("ناقص", Colors.WARNING_DARK, Colors.WARNING_BG)
                    if n.casefold() in existing_names:
                        return ("مكرر", Colors.DANGER, Colors.DANGER_BG)
                    return ("جاهز", Colors.SUCCESS_DARK, Colors.SUCCESS_BG)
                return None

            def edit_text(col, value, _row):
                if col.kind == "money":
                    return currency.to_input_text(value, settings)
                return None

            def parse(col, text):
                if col.kind == "money":
                    return currency.parse_display_input(text, settings)
                return (text or "").strip()

            bulk_columns = [
                GridColumn("name", "الاسم", editable=True),
                GridColumn("phone", "الهاتف", width=120, editable=True),
                GridColumn("address", "العنوان", width=170, editable=True),
                GridColumn("opening", "الرصيد الافتتاحي", width=140, align="end", kind="money", editable=True),
                GridColumn("side", "مدين/دائن", width=110, align="center", kind="picker", editable=True, sortable=False),
                GridColumn("currency", "العملة", width=100, align="center", kind="picker", editable=True, sortable=False),
                GridColumn("credit_limit", "سقف الائتمان", width=130, align="end", kind="money", editable=True),
                GridColumn("notes", "ملاحظات", width=170, editable=True),
                GridColumn("_status", "الحالة", width=90, align="center", kind="badge", sortable=False),
            ]
            bulk_density_state = {"compact": settings.get("ui.parties_bulk_density", "comfortable") == "compact"}
            bulk_visibility = ColumnVisibility(
                columns=bulk_columns,
                settings=settings,
                preference_key="ui.parties_bulk_hidden_columns",
                on_change=lambda: (bulk_grid.set_hidden_keys(bulk_visibility.hidden_keys), page.update()),
            )
            bulk_columns_button = bulk_visibility.button()

            bulk_grid = DataGrid(
                columns=bulk_columns,
                rows=[], page=page, row_height=36 if bulk_density_state["compact"] else 48, center_cells=True,
                hidden_keys=bulk_visibility.hidden_keys,
                formatter=formatter, edit_formatter=edit_text, parser=parse,
                picker_options=lambda col, _row: (
                    [("debit", "مدين (عليه)"), ("credit", "دائن (له)")] if col.key == "side"
                    else [("inherit", "موروثة"), ("SYP", "ل.س"), ("USD", "$")] if col.key == "currency"
                    else []
                ),
                on_sort=lambda key, direction: apply_bulk_sort(key, direction),
                on_row_menu=lambda row: bulk_row_menu(row),
                selectable=True,
                on_selection_change=lambda rows: render_bulk_selection(rows),
                empty_text="اضغط «سطر جديد» لإدخال طرف",
            )
            batch_date = SmartDateField(label="تاريخ الأرصدة الافتتاحية", value=date.today().isoformat())
            bulk_bar = ft.Container(visible=False)

            def add_blank(_=None):
                bulk_grid.add_row(dict(row_defaults))
                refresh_bulk_footer()

            def duplicate_rows(rows: list[dict]) -> None:
                for row in rows:
                    bulk_grid.add_row({k: v for k, v in row.items() if k != "_status"})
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
                        spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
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
                        if key in ("opening", "credit_limit"):
                            try:
                                return float(value or 0)
                            except (TypeError, ValueError):
                                return 0.0
                        return str(value or "")
                    bulk_grid.set_rows(sorted(bulk_grid.rows, key=sort_value, reverse=direction == "desc"))
                refresh_bulk_footer()

            def refresh_bulk_footer() -> None:
                rows = bulk_grid.rows
                if not rows:
                    bulk_grid.set_footer(None)
                    return
                ready = sum(1 for row in rows if str(row.get("name") or "").strip())
                opening_usd = sum(float(row.get("opening") or 0) for row in rows if str(row.get("name") or "").strip())
                credit_usd = sum(float(row.get("credit_limit") or 0) for row in rows if str(row.get("name") or "").strip())
                bulk_grid.set_footer({
                    "name": f"{ready} جاهز من {len(rows)} صف",
                    "opening": self.money(opening_usd, field="price") if opening_usd else "",
                    "credit_limit": self.money(credit_usd, field="price") if credit_usd else "",
                })

            def bulk_toggle_density(_=None) -> None:
                compact = not bulk_density_state["compact"]
                bulk_density_state["compact"] = compact
                bulk_grid.set_row_height(36 if compact else 48)
                bulk_density_button.icon = ft.Icons.DENSITY_SMALL if compact else ft.Icons.DENSITY_MEDIUM
                bulk_density_button.tooltip = "عرض مريح" if compact else "عرض مضغوط"
                settings.set("ui.parties_bulk_density", "compact" if compact else "comfortable")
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
                    path = Path(tempfile.gettempdir()) / f"nano_{repo.table}_bulk_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
                    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                        writer = _csv.writer(handle)
                        writer.writerow(["الاسم", "الهاتف", "العنوان", "الرصيد الافتتاحي", "مدين/دائن", "العملة", "سقف الائتمان", "ملاحظات"])
                        for row in rows:
                            writer.writerow([
                                row.get("name") or "", row.get("phone") or "", row.get("address") or "",
                                row.get("opening") or 0,
                                "مدين" if str(row.get("side") or default_side) == "debit" else "دائن",
                                {"inherit": "موروثة", "": "موروثة", "SYP": "ل.س", "USD": "$"}.get(str(row.get("currency") or ""), "موروثة"),
                                row.get("credit_limit") or 0, row.get("notes") or "",
                            ])
                    await self.native_files.share_file(str(path), mime_type="text/csv", subject=f"تصدير {title}")
                    notify("تم تجهيز ملف CSV")
                except Exception as exc:
                    notify(str(exc), kind="error")

            def save_all(_=None):
                rows = [r for r in bulk_grid.rows if str(r.get("name") or "").strip()]
                if not rows:
                    notify("أدخل اسمًا واحدًا على الأقل", kind="warning")
                    return
                created = 0
                errors: list[str] = []
                for row in rows:
                    party_name = str(row.get("name") or "").strip()
                    try:
                        natural = _natural_from(float(row.get("opening") or 0), str(row.get("side") or default_side))
                        row_currency = str(row.get("currency") or "inherit")
                        repo.create(
                            party_name, str(row.get("phone") or ""), str(row.get("address") or ""),
                            opening_balance=natural,
                            opening_balance_date=(batch_date.value or date.today().isoformat()),
                            currency="" if row_currency in ("", "inherit") else row_currency,
                            credit_limit=max(0.0, float(row.get("credit_limit") or 0)),
                            notes=str(row.get("notes") or ""),
                        )
                        created += 1
                    except Exception as exc:
                        errors.append(f"{party_name}: {exc}")
                refresh()
                if errors:
                    notify(f"أُضيف {created} — فشل {len(errors)} (أول خطأ: {errors[0]})", kind="error")
                    return
                close()
                notify(f"تمت إضافة {created} {singular}", sound_kind="save")

            bulk_grid.add_row(dict(row_defaults))
            refresh_bulk_footer()
            add_btn = secondary_button("سطر جديد", icon=ft.Icons.ADD, on_click=add_blank, width=None, size="md")
            save_btn = primary_button("حفظ الكل", icon=ft.Icons.SAVE_OUTLINED, on_click=save_all, width=None, size="md")
            cancel_btn = secondary_button("إلغاء", icon=ft.Icons.CLOSE, on_click=close, width=None, size="md")
            bulk_density_button = ft.IconButton(
                icon=ft.Icons.DENSITY_SMALL if bulk_density_state["compact"] else ft.Icons.DENSITY_MEDIUM,
                tooltip="عرض مريح" if bulk_density_state["compact"] else "عرض مضغوط",
                on_click=bulk_toggle_density,
            )
            bulk_export_button = ft.IconButton(
                icon=ft.Icons.FILE_DOWNLOAD_OUTLINED, tooltip="تصدير الصفوف الجاهزة CSV", on_click=bulk_export_csv,
            )
            sheet.content = ft.Container(
                ft.Column(
                    [
                        ft.Container(width=44, height=5, bgcolor=Colors.BORDER_STRONG, border_radius=10, alignment=ft.alignment.center),
                        ft.Row(
                            [
                                ft.Text(f"إضافة {title} كجدول", size=17, weight=ft.FontWeight.BOLD, expand=True),
                                ft.IconButton(icon=ft.Icons.CLOSE, tooltip="إغلاق", on_click=close),
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        ft.Text(
                            "أضف عدة أطراف دفعة واحدة: الاسم والرصيد الافتتاحي (مدين/دائن) والعملة وسقف الائتمان، ثم احفظ الكل. "
                            "تجاهل الحفظ الصفوف بلا اسم.",
                            size=11, color=Colors.TEXT_SECONDARY,
                        ),
                        # Plain Rows (NOT wrap): a wrapping Row cannot host the
                        # expand spacers -- Flutter renders a blank grey box over
                        # the whole area when it can't lay it out.
                        ft.Row(
                            [ft.Container(batch_date, width=220), add_btn, ft.Container(expand=True),
                             bulk_columns_button, bulk_density_button, bulk_export_button],
                            spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        bulk_bar,
                        ft.Container(bulk_grid, expand=True, border=ft.border.all(1, Colors.BORDER), border_radius=12, clip_behavior=ft.ClipBehavior.HARD_EDGE),
                        ft.Row([ft.Container(expand=True), cancel_btn, save_btn],
                               spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    ],
                    spacing=10, expand=True,
                ),
                width=sheet_w, height=sheet_h,
                padding=ft.padding.only(left=18, right=18, top=12, bottom=16),
                bgcolor=Colors.WHITE,
                border_radius=ft.border_radius.only(top_left=28, top_right=28),
                shadow=Shadow.LG,
                rtl=True,
            )
            page.open(sheet)

        def confirm_delete(party: dict, parent_dialog=None, restore_on_cancel: bool = False):
            # Kept parameter-compatible with the old swipe-to-delete rows
            # (SWIPE_ACTIONS_NOTES.md): the desktop grid now routes deletes
            # through the ⋮ row menu and the bulk bar into this same guarded
            # dialog, which re-reads from `repo` after cancelling or
            # deleting so the list always reflects actual data.
            confirm = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)

            def close(_=None):
                page.close(confirm)
                if restore_on_cancel:
                    refresh()

            def remove(_=None):
                try:
                    repo.delete(int(party["id"]))
                    close()
                    if parent_dialog:
                        try:
                            page.close(parent_dialog)
                        except Exception:
                            pass
                    notify(f"تم حذف {singular}", kind="success", sound_kind="delete")
                    refresh()
                except Exception as exc:
                    close()
                    notify(str(exc), kind="error")

            confirm.title = ft.Text(f"حذف {singular}")
            confirm.content = ft.Text(f"هل تريد حذف «{party['name']}»؟ لن يسمح بالحذف إذا كانت هناك حركات مالية مرتبطة.")
            confirm.actions = [ft.TextButton("إلغاء", on_click=close), danger_button("حذف", icon=ft.Icons.DELETE_FOREVER, on_click=remove)]
            page.open(confirm)

        def show_detail(party: dict):
            try:
                data = repo.activity_summary(int(party["id"]))
            except Exception as exc:
                notify(str(exc), kind="error")
                return
            balance = float(data.get("balance") or 0)
            party_type = "customer" if title == "العملاء" else "supplier"
            try:
                open_rows = [
                    r for r in self.ctx.reports.outstanding_invoices(party_type)
                    if int(r.get("party_id") or 0) == int(party["id"])
                ]
            except Exception:
                open_rows = []
            try:
                rel = grade_party(balance=balance, outstanding_rows=open_rows)
            except Exception as exc:
                notify(str(exc), kind="error")
                return
            grade_color = getattr(Colors, rel["color_token"], Colors.PRIMARY)
            grade_bg = getattr(Colors, rel["bg_token"], Colors.PRIMARY_BG)
            # Numeric trust score (0–100) — richer offline signal
            trust = None
            try:
                trust = self.ctx.party_trust.score(
                    int(party["id"]),
                    party_type="customer" if is_customer else "supplier",
                )
            except Exception:
                trust = None
            recent_rows = []
            for inv in data.get("recent_invoices") or []:
                remaining = float(inv.get("remaining_amount") or 0)
                recent_rows.append({
                    "reference": f"#{inv.get('id')}",
                    "date": str(inv.get("invoice_date") or "—"),
                    "total": money(inv.get("total")),
                    "remaining": "مسددة" if remaining <= 1e-9 else money(remaining),
                    "status": "مسددة" if remaining <= 1e-9 else "متبقٍ",
                })

            # Bottom sheet instead of a centered AlertDialog -- matches the
            # same BottomSheet + drag-handle + rounded-top treatment already
            # used for the item detail view in items_view.py, so customer/
            # supplier detail reads consistently with the rest of the app.
            _panel = getattr(self, "_detail", None)
            use_panel = _panel is not None and _panel.enabled
            detail_sheet, sheet_w = sheets.new_desktop_sheet(page)

            def close(_=None):
                if use_panel:
                    _panel.close()
                else:
                    page.close(detail_sheet)

            def edit(_=None):
                if not use_panel:
                    close()
                open_editor(data)

            party_type = "customer" if is_customer else "supplier"

            def party_card_document_html() -> str:
                return self.ctx.documents.party_card_html(party_type, data)

            async def print_party_card(_=None):
                if self.native_files is None:
                    notify("الطباعة الأصلية غير مهيأة في هذا البناء")
                    return

                async def print_selected(layout: str, width: int) -> None:
                    try:
                        html = apply_print_profile(party_card_document_html(), layout, width)
                        await self.native_files.print_html(
                            html,
                            name=f"nano-party-{data['id']}",
                            paper_layout=layout,
                            roll_width_mm=width,
                        )
                    except Exception as exc:
                        notify(str(exc), kind="error")

                open_print_profile_dialog(
                    page,
                    self.ctx.settings,
                    print_selected,
                    surface="party",
                    native_files=self.native_files,
                    preview_builder=lambda _layout, _width: party_card_document_html(),
                )

            async def share_party_card_pdf(_=None):
                if self.native_files is None:
                    notify("تصدير PDF غير مهيأ في هذا البناء")
                    return

                async def share_selected(layout: str, width: int) -> None:
                    try:
                        html = apply_print_profile(party_card_document_html(), layout, width)
                        await self.native_files.share_pdf(
                            html,
                            filename=f"nano_party_{data['id']}.pdf",
                            paper_layout=layout,
                            roll_width_mm=width,
                        )
                    except Exception as exc:
                        notify(str(exc), kind="error")

                open_print_profile_dialog(
                    page,
                    self.ctx.settings,
                    share_selected,
                    title="تنسيق ملف PDF",
                    surface="party",
                    native_files=self.native_files,
                    preview_builder=lambda _layout, _width: party_card_document_html(),
                )

            # Same explicit-height approach as the item detail sheet: an
            # outer Container height computed from the real screen height,
            # with a scrollable stats/history body and a fixed footer row
            # for حذف/تعديل/إغلاق so the actions stay reachable regardless
            # of how many recent invoices are listed above them.
            total_sheet_h = sheets.sheet_height(page, sheets.DETAIL_HEIGHT_RATIO, min_height=460, max_height=700)
            panel_w, panel_h = _panel.size() if use_panel else (sheet_w, total_sheet_h)

            def _detail_actions():
                actions = [
                    ft.TextButton("حذف", icon=ft.Icons.DELETE_OUTLINE, on_click=lambda _: confirm_delete(data, detail_sheet), expand=True),
                    secondary_button("تعديل", icon=ft.Icons.EDIT_OUTLINED, on_click=edit, expand=True),
                ]
                bal = abs(float(data.get("balance") or 0))
                if title == "العملاء" and self.on_open_receipt and bal > 1e-9:
                    def _receipt(_=None):
                        if not use_panel:
                            close()
                        self.on_open_receipt(
                            customer_id=int(data["id"]),
                            amount=max(0.0, float(data.get("balance") or 0)),
                        )
                    actions.append(
                        primary_button("سند قبض", icon=ft.Icons.PAYMENTS_OUTLINED, on_click=_receipt, expand=True)
                    )
                elif title == "الموردون" and self.on_open_payment and bal > 1e-9:
                    def _pay(_=None):
                        if not use_panel:
                            close()
                        self.on_open_payment(
                            supplier_id=int(data["id"]),
                            amount=max(0.0, float(data.get("balance") or 0)),
                        )
                    actions.append(
                        primary_button("سند صرف", icon=ft.Icons.PAYMENTS_OUTLINED, on_click=_pay, expand=True)
                    )
                if self.on_open_statement is not None:
                    def _statement(_=None):
                        if not use_panel:
                            close()
                        self.on_open_statement(party_type, int(data["id"]))
                    actions.append(
                        secondary_button("كشف الحساب", icon=ft.Icons.DESCRIPTION_OUTLINED, on_click=_statement, expand=True)
                    )
                actions.append(primary_button("إغلاق", on_click=close, expand=True))
                return actions

            balance_role = "danger" if balance > 1e-9 else "success" if balance < -1e-9 else "neutral"
            summary = ft.Row(
                [
                    amount_chip(money(balance), role=balance_role, label="الرصيد الحالي", size=16, icon=ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, expand=True, padding=10),
                    amount_chip(money(data.get("invoice_total")), role="gold", label="إجمالي الفواتير", size=16, icon=ft.Icons.PAID_OUTLINED, expand=True, padding=10),
                    amount_chip(str(int(data.get("invoice_count") or 0)), role="primary", label="عدد الفواتير", size=16, icon=ft.Icons.RECEIPT_LONG_OUTLINED, expand=True, padding=10),
                ],
                spacing=8, wrap=False,
            )
            info_rows = [
                ("النوع", "عميل" if is_customer else "مورد"),
                ("الهاتف", data.get("phone") or "بدون هاتف"),
                ("العنوان", data.get("address") or "—"),
                ("الرصيد الحالي", money(balance)),
                ("إجمالي الفواتير", money(data.get("invoice_total"))),
                ("عدد الفواتير", str(int(data.get("invoice_count") or 0))),
                ("انتظام السداد", rel["label"] + (f" · {rel['max_age_days']}ي" if rel["max_age_days"] else "")),
                ("درجة الثقة", f"{trust.score}/100 · {trust.label}" if trust else "—"),
            ]
            outstanding_rows = []
            for r in open_rows:
                total = float(r.get("total") or 0)
                remaining = r.get("remaining_amount")
                if remaining in (None, ""):
                    remaining = max(0.0, total - float(r.get("paid_as_of") or 0))
                outstanding_rows.append({
                    "reference": f"#{r.get('id')}",
                    "date": str(r.get("invoice_date") or "—"),
                    "total": money(total),
                    "remaining": money(remaining),
                })
            sections = [
                detail_section("معلومات الطرف", detail_kv(info_rows)),
                detail_section(
                    "المبالغ المتبقية",
                    detail_table(
                        [
                            GridColumn("reference", "المرجع", width=90, align="center"),
                            GridColumn("date", "التاريخ", width=110),
                            GridColumn("total", "الإجمالي", width=120, align="end", kind="money"),
                            GridColumn("remaining", "المتبقي", width=120, align="end", kind="money"),
                        ],
                        outstanding_rows or [{"reference": "—", "date": "لا توجد مبالغ متبقية", "total": "", "remaining": ""}],
                        height=220,
                    ),
                ),
                detail_section(
                    "آخر الفواتير",
                    detail_table(
                        [
                            GridColumn("reference", "المرجع", width=90, align="center"),
                            GridColumn("date", "التاريخ", width=110),
                            GridColumn("total", "الإجمالي", width=120, align="end", kind="money"),
                            GridColumn("remaining", "المتبقي", width=120, align="end", kind="money"),
                            GridColumn("status", "الحالة", width=90, align="center"),
                        ],
                        recent_rows or [{"reference": "—", "date": "لا توجد فواتير مرتبطة بعد", "total": "", "remaining": "", "status": ""}],
                        height=220,
                    ),
                )
            ]
            _content = detail_sheet_content(
                title=data["name"],
                subtitle=f"{'عميل' if is_customer else 'مورد'} • {rel['label']}",
                icon=ft.Icons.PERSON if is_customer else ft.Icons.LOCAL_SHIPPING_OUTLINED,
                icon_color=grade_color,
                icon_bg=grade_bg,
                on_close=close,
                trailing=ft.Row(
                    [
                        ft.IconButton(ft.Icons.PRINT_OUTLINED, tooltip="طباعة بطاقة الحساب", on_click=print_party_card),
                        ft.IconButton(ft.Icons.IOS_SHARE, tooltip="مشاركة PDF", on_click=share_party_card_pdf),
                    ],
                    spacing=0, tight=True,
                ),
                summary=summary,
                sections=sections,
                actions=_detail_actions(),
                tabs=dv.tabs(self.ctx.settings),
                width=panel_w,
                height=panel_h,
            )
            if use_panel:
                _panel.open(_content)
            else:
                detail_sheet.content = _content
                page.open(detail_sheet)

        def _outstanding_by_party() -> dict[int, list[dict]]:
            party_type = "customer" if "customer" in str(getattr(repo, "table", "") or getattr(repo, "party_type", "") or title).lower() or title == "العملاء" else "supplier"
            if title == "العملاء":
                party_type = "customer"
            elif title == "الموردون":
                party_type = "supplier"
            try:
                rows = self.ctx.reports.outstanding_invoices(party_type)
            except Exception:
                return {}
            by: dict[int, list[dict]] = {}
            for r in rows:
                pid = r.get("party_id")
                if pid is None:
                    continue
                try:
                    pid = int(pid)
                except Exception:
                    continue
                by.setdefault(pid, []).append(r)
            return by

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
            dialog = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER, title=ft.Text(f"تأكيد حذف {title}"))

            def yes(_ev=None) -> None:
                page.close(dialog)
                deleted = 0
                failures = 0
                for party in chosen:
                    try:
                        repo.delete(int(party.get("id") or 0))
                        deleted += 1
                    except Exception:
                        failures += 1
                grid.clear_selection()
                refresh()
                if failures:
                    notify(f"حُذف {deleted}، وتعذّر حذف {failures} لارتباطها بحركات مالية", kind="warning")
                else:
                    notify(f"تم حذف {deleted}", sound_kind="success")

            def no(_ev=None) -> None:
                page.close(dialog)

            dialog.content = ft.Text(f"سيتم حذف {len(chosen)} من {title}. من لديه حركات مالية مرتبطة لن يُحذف.")
            dialog.actions = [
                ft.TextButton("إلغاء", on_click=no),
                danger_button("حذف", on_click=yes),
            ]
            page.open(dialog)

        def toggle_density(_=None) -> None:
            compact = not density_state["compact"]
            density_state["compact"] = compact
            grid.set_row_height(36 if compact else 48)
            density_button.icon = ft.Icons.DENSITY_SMALL if compact else ft.Icons.DENSITY_MEDIUM
            density_button.tooltip = "عرض مريح" if compact else "عرض مضغوط"
            self.ctx.settings.set("ui.parties_density", "compact" if compact else "comfortable")
            page.update()

        density_button = ft.IconButton(
            icon=ft.Icons.DENSITY_SMALL if density_state["compact"] else ft.Icons.DENSITY_MEDIUM,
            tooltip="عرض مريح" if density_state["compact"] else "عرض مضغوط",
            on_click=toggle_density,
        )
        bulk_bar = ft.Container(visible=False)

        def party_menu(row: dict) -> list:
            items: list = [
                ("فتح الحساب", ft.Icons.OPEN_IN_NEW_ROUNDED, lambda r=row: show_detail(dict(r))),
                ("تعديل", ft.Icons.EDIT_OUTLINED, lambda r=row: open_editor(dict(r))),
            ]
            balance = abs(float(row.get("balance") or 0))
            if is_customer and self.on_open_receipt and balance > 1e-9:
                items.append((
                    "سند قبض", ft.Icons.PAYMENTS_OUTLINED,
                    lambda r=row: self.on_open_receipt(customer_id=int(r["id"]), amount=max(0.0, float(r.get("balance") or 0))),
                ))
            if (not is_customer) and self.on_open_payment and balance > 1e-9:
                items.append((
                    "سند صرف", ft.Icons.PAYMENTS_OUTLINED,
                    lambda r=row: self.on_open_payment(supplier_id=int(r["id"]), amount=max(0.0, float(r.get("balance") or 0))),
                ))
            if self.on_open_statement is not None:
                items.append((
                    "كشف الحساب", ft.Icons.DESCRIPTION_OUTLINED,
                    lambda r=row: self.on_open_statement("customer" if is_customer else "supplier", int(r["id"])),
                ))
            items.append(None)
            items.append(("حذف", ft.Icons.DELETE_OUTLINE, lambda r=row: confirm_delete(dict(r))))
            return items

        grid_height = max(300, min(560, int((page.height or 760) * 0.52)))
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

        grid = DataGrid(
            columns=PARTY_GRID_COLUMNS,
            rows=[],
            page=page,
            row_height=36 if density_state["compact"] else 48,
            viewport_height=grid_height,
            hidden_keys=columns_visibility.hidden_keys,
            on_row_activate=lambda row: show_detail(dict(row)),
            on_sort=apply_grid_sort,
            selectable=True,
            on_selection_change=render_bulk_bar,
            on_row_menu=party_menu,
            row_bg=party_row_bg,
            on_row_expand=(party_expand_panel if dv.row_expand(self.ctx.settings) else None),
            on_search_shortcut=focus_search,
            on_new_shortcut=lambda: open_editor(),
            on_load_more=_scroll_load_more,
            formatter=_grid_formatter,
            boxed=True,
            center_cells=True,
            activate_tooltip="فتح الحساب",
            empty_text="لا توجد نتائج",
        )
        grid_more = ft.Container(visible=False)
        desktop_list = ft.Column([bulk_bar, ft.Container(grid), grid_more], spacing=8)
        list_switch = ft.Container(content=desktop_list)

        def refresh(_=None):
            parties = repo.list(search.value or "")
            all_parties = repo.list()
            disp_map = repo.display_balances()
            for _p in parties:
                _p["_balance_display"] = disp_map.get(int(_p.get("id") or 0))
            for _p in all_parties:
                _p["_balance_display"] = disp_map.get(int(_p.get("id") or 0))
            outstanding_map = _outstanding_by_party()
            total_balance = sum(float(x.get("balance") or 0) for x in all_parties)
            total_balance_disp = sum(float(v or 0) for v in disp_map.values())
            positive = sum(1 for x in all_parties if abs(float(x.get("balance") or 0)) > 1e-9)
            _total_label = (
                privacy.MASK_TEXT if privacy.hidden(self.ctx)
                else currency.format_display_value(total_balance_disp, self.ctx.settings)
            )
            summary_row.controls = metric_controls([
                small_metric(f"عدد {title}", str(len(all_parties)), ft.Icons.GROUP_OUTLINED, Colors.PRIMARY),
                small_metric("إجمالي الأرصدة", _total_label, ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, Colors.SUCCESS if total_balance >= 0 else Colors.DANGER),
                small_metric("حسابات بحركة", str(positive), ft.Icons.SYNC_ALT, Colors.PURPLE),
            ], page=page)
            outstanding_state["map"] = outstanding_map
            if grid_sort["key"]:
                sort_key = grid_sort["key"]
                reverse = grid_sort["dir"] == "desc"

                def sort_value(party):
                    if sort_key == "balance":
                        try:
                            return float(party.get("balance") or 0)
                        except (TypeError, ValueError):
                            return 0.0
                    return str(party.get(sort_key) or "")

                parties.sort(key=sort_value, reverse=reverse)
            export_state["rows"] = parties
            grid.set_hidden_keys(columns_visibility.hidden_keys)
            if not parties:
                grid.set_rows([])
                if all_parties:
                    list_switch.content = empty_state(
                        "لا توجد نتائج مطابقة للبحث",
                        icon=ft.Icons.PERSON_SEARCH,
                        hint="جرّب اسمًا أو رقم هاتف مختلف",
                    )
                else:
                    list_switch.content = empty_state(
                        f"لا يوجد {title} بعد",
                        icon=ft.Icons.PERSON_SEARCH,
                        hint=f"ابدأ بإضافة أول {singular}",
                        action_label=f"إضافة {singular}",
                        on_action=lambda _: open_editor(),
                    )
                page.update()
                return
            shown = parties[: render_limit["n"]]
            grid.set_rows(shown)

            def load_more(_=None) -> None:
                if len(parties) <= render_limit["n"]:
                    return
                render_limit["n"] += 100
                refresh()

            # Infinite scroll replaces the button.
            scroll_gate["fn"] = load_more
            grid_more.visible = False
            list_switch.content = desktop_list
            page.update()

        def refresh_from_search(e=None):
            render_limit["n"] = 100
            refresh()

        search.on_change = refresh_from_search
        summary_visible = {
            "value": self.ctx.settings.get("ui.parties_summary_visible", "true").strip().lower()
            in ("1", "true", "yes", "on")
        }
        summary_row.visible = summary_visible["value"]

        def toggle_summary(_=None):
            summary_visible["value"] = not summary_visible["value"]
            summary_row.visible = summary_visible["value"]
            self.ctx.settings.set("ui.parties_summary_visible", str(summary_visible["value"]).lower())
            summary_button.icon = ft.Icons.VISIBILITY_OFF_OUTLINED if summary_visible["value"] else ft.Icons.INSIGHTS_OUTLINED
            summary_button.tooltip = "إخفاء الملخص" if summary_visible["value"] else "إظهار الملخص"
            page.update()

        summary_button = ft.IconButton(
            icon=ft.Icons.VISIBILITY_OFF_OUTLINED if summary_visible["value"] else ft.Icons.INSIGHTS_OUTLINED,
            tooltip="إخفاء الملخص" if summary_visible["value"] else "إظهار الملخص",
            on_click=toggle_summary,
        )

        # Same sticky_top/scroll_body/bottom_bar treatment as the items and
        # stocktake screens: search stays reachable while scrolling a long
        # party list, and the primary "إضافة" action stays one tap away at
        # the bottom instead of scrolling off with the list.
        sticky_top = ft.Container(
            toolbar_row(self.page,
                [
                    ft.Container(search, width=280),
                    ft.Container(expand=True),
                    summary_button,
                    columns_button,
                    export_button,
                    density_button,
                ],
                spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.padding.only(left=18, right=18, top=12, bottom=10),
            bgcolor=Colors.WHITE,
            border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
        )
        scroll_body = ft.Column([summary_row, list_switch], spacing=12, scroll=ft.ScrollMode.AUTO, expand=True)
        # The primary "add" action lives in the shell's command strip (under
        # the tab), consistent with every other screen -- not a bottom bar.
        if self.on_context_actions is not None:
            self.on_context_actions([
                RibbonAction(
                    "add_party", f"إضافة {singular}", ft.Icons.ADD, accent=True,
                    on_click=lambda _=None: open_editor(),
                ),
                RibbonAction(
                    "bulk_party", "إضافة جدولية", ft.Icons.TABLE_ROWS_OUTLINED,
                    on_click=lambda _=None: open_bulk_sheet(),
                ),
            ])
        self._detail = DetailPanel(page, self.ctx.settings)
        content.content = self._detail.mount(
            ft.Column(
                [
                    sticky_top,
                    ft.Container(scroll_body, padding=ft.padding.only(left=18, right=18, top=14, bottom=10), expand=True),
                ],
                spacing=0,
                expand=True,
            )
        )
        refresh()


__all__ = ["PartyCenter"]
