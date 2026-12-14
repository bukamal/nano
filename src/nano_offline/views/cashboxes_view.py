"""Cash boxes screen (الصناديق): list, setup/opening balances, bulk edit,
type/location management, transfer, and the barcode-assignment-style
"reconcile & close all boxes" sheet.

All balances come from the ledger via :class:`CashboxService`; the UI only
collects input (counts, opening balances, transfers).
"""

from __future__ import annotations

import flet as ft

from nano_offline.components.detail_panel import DetailPanel
from nano_offline.components.detail_sheet import detail_section, detail_sheet_content
from nano_offline.components import DataGrid, GridColumn, SearchSelect, SelectAllTextField, metric_row
from nano_offline.components import sheets
from nano_offline.components.column_visibility import ColumnVisibility
from nano_offline.components.buttons import primary_button, secondary_button
from nano_offline.core import currency
from nano_offline.core import privacy
from nano_offline.core import detail_view_settings as dv
from nano_offline.core.theme import Colors, Radius, Shadow
from nano_offline.services import cashbox_service as cashboxes_mod
from nano_offline.core.toast import toast

_BOX_TYPES = list(cashboxes_mod.BOX_TYPES)


class CashboxesCenter:
    def __init__(self, page: ft.Page, ctx, content: ft.Container, *, native_files=None, on_title_change=None):
        self.page = page
        self.ctx = ctx
        self.content = content
        self.native_files = native_files
        self.on_title_change = on_title_change
        self._grid: DataGrid | None = None

    # ---------------------------------------------------------------- utils
    def _set_header(self, title: str, subtitle: str = "") -> None:
        if self.on_title_change:
            self.on_title_change(title, subtitle)

    def notify(self, text: str, kind: str | None = None, sound_kind: str | None = None) -> None:
        toast(self.page, text, kind=kind, sound_kind=sound_kind)

    def money(self, value) -> str:
        try:
            return currency.format_amount(float(value or 0), self.ctx.settings)
        except Exception:
            return f"{float(value or 0):,.2f}"

    @staticmethod
    def _bubble(icon: str, *, color: str = Colors.PRIMARY, bgcolor: str = Colors.PRIMARY_BG) -> ft.Container:
        return ft.Container(
            ft.Icon(icon, color=color, size=22), width=46, height=46,
            alignment=ft.alignment.center, bgcolor=bgcolor, border_radius=14,
        )

    def _kpi(self, label: str, value: str, icon, accent: str) -> ft.Container:
        return ft.Container(
            ft.Row(
                [
                    ft.Container(ft.Icon(icon, size=18, color=accent), width=38, height=38,
                                 alignment=ft.alignment.center, bgcolor=Colors.BACKGROUND_ALT, border_radius=11),
                    ft.Column([ft.Text(label, size=10, color=Colors.TEXT_SECONDARY),
                               ft.Text(value, size=15, weight=ft.FontWeight.BOLD, color=Colors.TEXT_PRIMARY)], spacing=0, expand=True),
                ],
                spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=12, bgcolor=Colors.WHITE, border=ft.border.all(1, Colors.BORDER),
            border_radius=Radius.MD, shadow=Shadow.SM, expand=True,
        )

    def _column_visibility(self, columns, key: str):
        """A ColumnVisibility bound to a grid created afterwards (holder)."""
        holder: dict = {}

        def _changed():
            g = holder.get("g")
            if g is not None:
                g.set_hidden_keys(vis.hidden_keys)
                try:
                    self.page.update()
                except Exception:
                    pass

        vis = ColumnVisibility(
            columns=columns, settings=self.ctx.settings,
            preference_key=key, on_change=_changed,
        )
        return vis, holder

    # -------------------------------------------------------------- screen
    def show_center(self) -> None:
        self._set_header("الصناديق", "إدارة صناديق النقد وأرصدتها ومطابقتها")
        boxes = self.ctx.cashboxes.list_boxes()
        _disp = self.ctx.cashboxes.display_balances()
        for _b in boxes:
            _b["_balance_display"] = _disp.get(int(_b["id"]))
        total_disp = sum(float(v2 or 0) for v2 in _disp.values())
        default_name = next((b["name"] for b in boxes if b.get("is_default")), "—")

        main_columns = [
            GridColumn("name", "الصندوق", width=200),
            GridColumn("box_type", "النوع", width=110, align="center"),
            GridColumn("location", "الموقع", width=140, align="center"),
            GridColumn("responsible", "المسؤول", width=140, align="center"),
            GridColumn("balance", "الرصيد", width=140, align="end", kind="money"),
            GridColumn("is_default", "افتراضي", width=90, align="center"),
            GridColumn("is_active", "نشط", width=90, align="center"),
        ]
        main_vis = ColumnVisibility(
            columns=main_columns, settings=self.ctx.settings,
            preference_key="ui.cashboxes_hidden_columns",
            on_change=lambda: (grid.set_hidden_keys(main_vis.hidden_keys), self.page.update()),
        )
        grid = DataGrid(
            columns=main_columns,
            hidden_keys=main_vis.hidden_keys,
            rows=[dict(b) for b in boxes],
            page=self.page,
            center_cells=True,
            formatter=lambda col, value, row: (
                (currency.format_display_value(row["_balance_display"], self.ctx.settings)
                 if row.get("_balance_display") is not None and not privacy.hidden(self.ctx)
                 else privacy.MASK_TEXT if row.get("_balance_display") is not None
                 else self.money(value)) if col.key == "balance" else
                "نعم" if col.key in ("is_default", "is_active") and int(value or 0) else
                "لا" if col.key in ("is_default", "is_active") else value
            ),
            on_row_activate=lambda row: self.show_detail(row),
            on_row_menu=lambda row: [
                ("تفاصيل وحركات", ft.Icons.VISIBILITY_OUTLINED, lambda r=row: self.show_detail(r)),
                ("تحويل", ft.Icons.SWAP_HORIZ_ROUNDED, lambda r=row: self._open_transfer_sheet(from_id=int(r["id"]))),
                ("مطابقة وإغلاق", ft.Icons.CHECK_CIRCLE_OUTLINE, lambda r=row: self._open_reconcile_sheet(only_box=int(r["id"]))),
                ("تعيين افتراضي", ft.Icons.STAR_OUTLINE_ROUNDED, lambda r=row: self._set_default(int(r["id"]))),
                ("تعطيل", ft.Icons.BLOCK_OUTLINED, lambda r=row: self._deactivate(int(r["id"]))),
            ],
            viewport_height=420, boxed=True, empty_text="لا توجد صناديق",
        )
        self._grid = grid
        from nano_offline.components.filter_bar import toolbar_row
        self._detail = DetailPanel(self.page, self.ctx.settings)
        self.content.content = self._detail.mount(ft.Column(
            [
                metric_row([
                    self._kpi("إجمالي النقد", (privacy.MASK_TEXT if privacy.hidden(self.ctx) else currency.format_display_value(total_disp, self.ctx.settings)), ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, Colors.SUCCESS),
                    self._kpi("عدد الصناديق", str(len([b for b in boxes if b.get('is_active')])), ft.Icons.SAVINGS_OUTLINED, Colors.PRIMARY),
                    self._kpi("الصندوق الافتراضي", default_name, ft.Icons.STAR_ROUNDED, Colors.WARNING),
                ], spacing=10, page=self.page),
                toolbar_row(self.page,
                    [
                        primary_button("صندوق جديد / تهيئة", icon=ft.Icons.ADD_CIRCLE_OUTLINE, on_click=lambda _: self._open_setup_sheet(), width=None, size="md"),
                        secondary_button("أرصدة افتتاحية", icon=ft.Icons.SAVINGS_OUTLINED, on_click=lambda _: self._open_setup_sheet(openings=True), width=None, size="md"),
                        secondary_button("مطابقة وإغلاق الكل", icon=ft.Icons.CHECK_CIRCLE_OUTLINE, on_click=lambda _: self._open_reconcile_sheet(), width=None, size="md"),
                        secondary_button("تعديل جماعي", icon=ft.Icons.EDIT_NOTE_OUTLINED, on_click=lambda _: self._open_bulk_edit_sheet(), width=None, size="md"),
                        secondary_button("الأنواع والمواقع", icon=ft.Icons.CATEGORY_OUTLINED, on_click=lambda _: self._open_types_sheet(), width=None, size="md"),
                        secondary_button("تحويل نقدي", icon=ft.Icons.SWAP_HORIZ_ROUNDED, on_click=lambda _: self._open_transfer_sheet(), width=None, size="md"),
                        secondary_button("سجل التحويلات", icon=ft.Icons.SWAP_VERT_ROUNDED, on_click=lambda _: self._open_transfers_sheet(), width=None, size="md"),
                        main_vis.button(),
                    ],
                    spacing=8, wrap=True,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                ft.Container(grid, expand=True, border=ft.border.all(1, Colors.BORDER), border_radius=Radius.MD, clip_behavior=ft.ClipBehavior.HARD_EDGE),
            ],
            spacing=12, expand=True,
        ))
        self.page.update()

    # -------------------------------------------------------------- detail
    def show_detail(self, box: dict) -> None:
        box_id = int(box["id"])
        data = self.ctx.cashboxes.get_box(box_id) or box
        movements = self.ctx.cashboxes.movements(box_id)
        _panel = getattr(self, "_detail", None)
        use_panel = _panel is not None and _panel.enabled
        sheet, w = sheets.new_desktop_sheet(self.page)

        def close(_=None):
            if use_panel:
                _panel.close()
            else:
                self.page.close(sheet)

        def refresh():
            if not use_panel:
                close()
            self.show_center()

        grid = DataGrid(
            columns=[
                GridColumn("entry_date", "التاريخ", width=110),
                GridColumn("description", "البيان"),
                GridColumn("debit", "قبض", width=120, align="end", kind="money"),
                GridColumn("credit", "صرف", width=120, align="end", kind="money"),
            ],
            rows=[dict(m) for m in movements],
            viewport_height=300, boxed=True, center_cells=True,
            formatter=lambda col, value, _row: (
                self.money(value) if col.key in ("debit", "credit") else value
            ),
        )
        actions = [
            secondary_button("تحويل", icon=ft.Icons.SWAP_HORIZ_ROUNDED, on_click=lambda _: ((close() if not use_panel else None), self._open_transfer_sheet(from_id=box_id)), width=None, size="md"),
            secondary_button("مطابقة وإغلاق", icon=ft.Icons.CHECK_CIRCLE_OUTLINE, on_click=lambda _: ((close() if not use_panel else None), self._open_reconcile_sheet(only_box=box_id)), width=None, size="md"),
        ]
        if not int(data.get("is_default") or 0):
            actions.append(secondary_button("تعيين افتراضي", icon=ft.Icons.STAR_OUTLINE_ROUNDED, on_click=lambda _: (self._set_default(box_id), refresh()), width=None, size="md"))
        actions.append(primary_button("إغلاق", on_click=close, width=None, size="md"))

        summary = ft.Row([
            self._kpi("الرصيد الحالي", self.money(data.get("balance")), ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, Colors.SUCCESS),
            self._kpi("المسؤول", data.get("responsible") or "—", ft.Icons.PERSON_OUTLINE, Colors.PRIMARY),
        ], spacing=10)
        panel_w, panel_h = (
            _panel.size() if use_panel
            else (w, sheets.sheet_height(self.page, sheets.DETAIL_HEIGHT_RATIO, min_height=480, max_height=720))
        )
        content = detail_sheet_content(
            title=data["name"],
            subtitle=f"{data.get('box_type') or 'نقدي'} • {data.get('location') or 'بلا موقع'}",
            icon=ft.Icons.SAVINGS_OUTLINED,
            on_close=close,
            summary=summary,
            sections=[detail_section("الحركات", grid)],
            actions=actions,
            tabs=dv.tabs(self.ctx.settings),
            width=panel_w,
            height=panel_h,
        )
        if use_panel:
            _panel.open(content)
        else:
            sheet.content = content
            self.page.open(sheet)

    # ------------------------------------------------------------- actions
    def _set_default(self, box_id: int) -> None:
        try:
            self.ctx.cashboxes.set_default(box_id)
            self.notify("تم تعيين الصندوق الافتراضي", kind="success")
        except Exception as exc:
            self.notify(str(exc), kind="error")
        self.show_center()

    def _deactivate(self, box_id: int) -> None:
        try:
            self.ctx.cashboxes.deactivate(box_id)
            self.notify("تم تعطيل الصندوق", kind="success")
        except Exception as exc:
            self.notify(str(exc), kind="error")
        self.show_center()

    # ------------------------------------------------------------- sheets
    def _sheet_shell(self, title: str, subtitle: str, body: ft.Control, on_close):
        sheet, w = sheets.new_desktop_sheet(self.page)
        sheet.content = sheets.sheet_frame(
            ft.Column(
                [
                    sheets.sheet_handle(),
                    sheets.sheet_header(title=title, subtitle=subtitle, icon=ft.Icons.SAVINGS_OUTLINED, on_close=on_close),
                    body,
                ],
                spacing=10, expand=True,
            ),
            width=w, height=sheets.sheet_height(self.page, sheets.TABLE_HEIGHT_RATIO, min_height=480, max_height=760),
        )
        return sheet

    def _open_setup_sheet(self, *, openings: bool = False) -> None:
        rows = []
        for b in self.ctx.cashboxes.list_boxes():
            rows.append({
                "id": int(b["id"]), "name": b["name"], "box_type": b.get("box_type") or "نقدي",
                "location": b.get("location") or "", "responsible": b.get("responsible") or "",
                # Opening balances are stored in USD but shown at the rate/
                # currency they were entered with (their snapshot), so changing
                # today's rate never reprices an existing opening balance.
                "opening": currency.to_input_text(
                    self.ctx.cashboxes.opening_balance(int(b["id"])),
                    currency.opening_settings(b, self.ctx.settings),
                ),
            })
        state = {"rows": rows, "new": []}

        def add_row(_=None):
            state["new"].append({"name": "", "box_type": "نقدي", "location": "", "responsible": "", "opening": 0.0})
            render()

        def render():
            grid.set_rows([dict(r) for r in (state["rows"] + state["new"])])
            try:
                self.page.update()
            except Exception:
                pass

        setup_cols = [
            GridColumn("name", "اسم الصندوق", width=200, editable=True),
            GridColumn("box_type", "النوع", width=130, align="center", editable=True),
            GridColumn("location", "الموقع", width=150, align="center", editable=True),
            GridColumn("responsible", "المسؤول", width=150, align="center", editable=True),
            GridColumn("opening", "الرصيد الافتتاحي", width=160, align="end", kind="number", editable=True),
        ]
        setup_vis, setup_holder = self._column_visibility(setup_cols, "ui.cashbox_setup_hidden_columns")
        grid = DataGrid(
            columns=setup_cols,
            hidden_keys=setup_vis.hidden_keys,
            rows=[dict(r) for r in state["rows"]],
            page=self.page, viewport_height=380, boxed=True, center_cells=True,
            empty_text="اضغط «إضافة صندوق»",
        )
        setup_holder["g"] = grid

        def save(_=None):
            try:
                # Read the live grid rows: edits typed into the cells (including
                # the freshly added rows) live there, not in the seed dicts.
                boxes = {int(b["id"]): b for b in self.ctx.cashboxes.list_boxes()}
                for r in grid.rows:
                    name = str(r.get("name") or "").strip()
                    if not name:
                        continue
                    if r.get("id"):
                        bid = int(r["id"])
                        box = boxes.get(bid)
                        open_settings = (
                            currency.opening_settings(box, self.ctx.settings) if box else self.ctx.settings
                        )
                    else:
                        bid = None
                        open_settings = self.ctx.settings
                    opening = currency.parse_display_input(r.get("opening"), open_settings)
                    box_type = r.get("box_type") or "نقدي"
                    location = r.get("location") or ""
                    responsible = r.get("responsible") or ""
                    if r.get("id"):
                        self.ctx.cashboxes.update_box(
                            bid, name=name, box_type=box_type,
                            location=location, responsible=responsible,
                            code="", is_active=True,
                        )
                        self.ctx.cashboxes.set_opening_balance(
                            bid, opening,
                            rate=currency.get_exchange_rate(open_settings),
                            code=currency.get_display_currency(open_settings),
                        )
                    else:
                        self.ctx.cashboxes.create_box(
                            name, box_type=box_type,
                            location=location, responsible=responsible,
                            opening_balance=opening,
                        )
            except Exception as exc:
                self.notify(str(exc), kind="error")
                return
            self.notify("تم حفظ الصناديق والأرصدة الافتتاحية", kind="success")
            self.page.close(sheet)
            self.show_center()

        def close(_=None):
            self.page.close(sheet)

        sheet = self._sheet_shell(
            "تهيئة الصناديق والأرصدة الافتتاحية" if not openings else "أرصدة افتتاحية للصناديق",
            "أضف الصناديق وحدّد أرصدتها الافتتاحية؛ تُرحَّل كقيود نقد/حقوق ملكية.",
            ft.Column(
                [
                    ft.Container(grid, expand=True),
                    ft.Row([ft.OutlinedButton("إضافة صندوق", icon=ft.Icons.ADD_CIRCLE_OUTLINE, on_click=add_row),
                            setup_vis.button(),
                            ft.Container(expand=True),
                            ft.TextButton("إلغاء", on_click=close),
                            primary_button("حفظ", icon=ft.Icons.SAVE_OUTLINED, on_click=save, width=None, size="md")], spacing=8),
                ],
                spacing=10, expand=True,
            ),
            close,
        )
        self.page.open(sheet)

    def _open_reconcile_sheet(self, *, only_box: int | None = None) -> None:
        boxes = self.ctx.cashboxes.list_boxes()
        if only_box is not None:
            boxes = [b for b in boxes if int(b["id"]) == only_box]
        rows = [{"id": int(b["id"]), "name": b["name"], "book": float(b.get("balance") or 0), "counted": ""} for b in boxes]
        reconcile_cols = [
            GridColumn("name", "الصندوق", width=220, align="center"),
            GridColumn("book", "رصيد الدفتر", width=160, align="end", kind="money"),
            GridColumn("counted", "المبلغ المعدود", width=170, align="end", kind="number", editable=True),
            GridColumn("diff", "الفرق", width=150, align="end", kind="money"),
        ]
        reconcile_vis, reconcile_holder = self._column_visibility(reconcile_cols, "ui.cashbox_reconcile_hidden_columns")
        grid = DataGrid(
            columns=reconcile_cols,
            hidden_keys=reconcile_vis.hidden_keys,
            rows=[dict(r) for r in rows],
            page=self.page,
            formatter=lambda col, value, row: (
                self.money(
                    currency.parse_display_input(row.get("counted"), self.ctx.settings)
                    - float(row.get("book") or 0)
                )
                if col.key == "diff" and str(row.get("counted") or "") != "" else
                self.money(value) if col.key == "book" else value
            ),
            viewport_height=380, boxed=True, center_cells=True,
            empty_text="لا توجد صناديق",
        )
        reconcile_holder["g"] = grid

        def save(_=None):
            done = 0
            total_var = 0.0
            try:
                for r in grid.rows:
                    if str(r.get("counted") or "") == "":
                        continue
                    res = self.ctx.cashboxes.reconcile(int(r["id"]), currency.parse_display_input(r["counted"], self.ctx.settings))
                    total_var += float(res.get("variance") or 0)
                    done += 1
            except Exception as exc:
                self.notify(str(exc), kind="error")
                return
            self.notify(f"تمت مطابقة {done} صندوق · صافي الفرق {self.money(total_var)}", kind="success")
            self.page.close(sheet)
            self.show_center()

        def close(_=None):
            self.page.close(sheet)

        sheet = self._sheet_shell(
            "مطابقة وإغلاق الصناديق",
            "أدخل المبلغ المعدود لكل صندوق ثم احفظ؛ يُرحَّل فرق المطابقة تلقائيًا (فائض/عجز).",
            ft.Column(
                [
                    ft.Container(grid, expand=True),
                    ft.Row([reconcile_vis.button(), ft.Container(expand=True), ft.TextButton("إلغاء", on_click=close),
                            primary_button("حفظ المطابقة", icon=ft.Icons.CHECK_CIRCLE_OUTLINE, on_click=save, width=None, size="md")], spacing=8),
                ],
                spacing=10, expand=True,
            ),
            close,
        )
        self.page.open(sheet)

    def _open_bulk_edit_sheet(self) -> None:
        boxes = self.ctx.cashboxes.list_boxes()
        rows = [{"id": int(b["id"]), "name": b["name"], "box_type": b.get("box_type") or "نقدي",
                 "location": b.get("location") or "", "responsible": b.get("responsible") or "",
                 "is_active": int(b.get("is_active") or 0)} for b in boxes]
        edit_cols = [
            GridColumn("name", "اسم الصندوق", width=200, editable=True),
            GridColumn("box_type", "النوع", width=130, align="center", editable=True),
            GridColumn("location", "الموقع", width=150, align="center", editable=True),
            GridColumn("responsible", "المسؤول", width=150, align="center", editable=True),
            GridColumn("is_active", "نشط (1/0)", width=120, align="center", editable=True, kind="number"),
        ]
        edit_vis, edit_holder = self._column_visibility(edit_cols, "ui.cashbox_bulkedit_hidden_columns")
        grid = DataGrid(
            columns=edit_cols, hidden_keys=edit_vis.hidden_keys,
            rows=[dict(r) for r in rows], page=self.page, viewport_height=380, boxed=True, center_cells=True,
        )
        edit_holder["g"] = grid

        def save(_=None):
            try:
                for r in grid.rows:
                    self.ctx.cashboxes.update_box(
                        int(r["id"]), name=r.get("name") or "", box_type=r.get("box_type") or "نقدي",
                        location=r.get("location") or "", responsible=r.get("responsible") or "",
                        code="", is_active=bool(int(r.get("is_active") or 0)),
                    )
            except Exception as exc:
                self.notify(str(exc), kind="error")
                return
            self.notify("تم حفظ تعديلات الصناديق", kind="success")
            self.page.close(sheet)
            self.show_center()

        def close(_=None):
            self.page.close(sheet)

        sheet = self._sheet_shell(
            "تعديل جماعي للصناديق", "عدّل الاسم/النوع/الموقع/المسؤول وحالة النشاط لكل الصفوف ثم احفظ.",
            ft.Column([
                ft.Container(grid, expand=True),
                ft.Row([edit_vis.button(), ft.Container(expand=True), ft.TextButton("إلغاء", on_click=close),
                        primary_button("حفظ", icon=ft.Icons.SAVE_OUTLINED, on_click=save, width=None, size="md")], spacing=8),
            ], spacing=10, expand=True),
            close,
        )
        self.page.open(sheet)

    def _open_transfers_sheet(self) -> None:
        raw = self.ctx.cashboxes.transfers()
        table_rows = []
        for r in raw:
            debit = float(r.get("debit") or 0)
            credit = float(r.get("credit") or 0)
            table_rows.append({
                "date": str(r.get("entry_date") or "—"),
                "box": r.get("box_name") or "—",
                "direction": "وارد" if debit > 0 else "صادر",
                "amount": debit if debit > 0 else credit,
                "note": str(r.get("description") or ""),
            })
        grid = DataGrid(
            columns=[
                GridColumn("date", "التاريخ", width=120, align="center"),
                GridColumn("box", "الصندوق"),
                GridColumn("direction", "الاتجاه", width=100, align="center"),
                GridColumn("amount", "المبلغ", width=150, align="end", kind="money"),
                GridColumn("note", "البيان", width=180, align="center"),
            ],
            rows=table_rows, center_cells=True, boxed=True, viewport_height=420,
            empty_text="لا توجد تحويلات نقدية",
            formatter=lambda col, value, _row: (
                self.money(value) if col.key == "amount" else value
            ),
        )

        def close(_=None):
            self.page.close(sheet)

        sheet = self._sheet_shell(
            "سجل التحويلات النقدية", "كل حركات التحويل بين الصناديق (وارد/صادر).",
            ft.Container(grid, expand=True), close,
        )
        self.page.open(sheet)

    def _open_types_sheet(self) -> None:
        settings = self.ctx.settings

        def current(key, default):
            try:
                raw = settings.get(key, default) or default
            except Exception:
                raw = default
            return [x.strip() for x in str(raw).split(",") if x.strip()]

        types_field = SelectAllTextField(label="أنواع الصناديق (افصل بفاصلة)", value=", ".join(current("cashboxes.types", ", ".join(_BOX_TYPES))))
        locs_field = SelectAllTextField(label="المواقع/الفروع (افصل بفاصلة)", value=", ".join(current("cashboxes.locations", "")))

        def save(_=None):
            settings.set_many({
                "cashboxes.types": ", ".join(x.strip() for x in str(types_field.value or "").split(",") if x.strip()),
                "cashboxes.locations": ", ".join(x.strip() for x in str(locs_field.value or "").split(",") if x.strip()),
            })
            self.notify("تم حفظ الأنواع والمواقع", kind="success")
            self.page.close(sheet)

        def close(_=None):
            self.page.close(sheet)

        sheet = self._sheet_shell(
            "أنواع الصناديق والمواقع",
            "تُستخدم هذه القوائم في شيتات التهيئة والتعديل الجماعي لتسريع الإدخال.",
            ft.Column([
                types_field, locs_field,
                ft.Row([ft.Container(expand=True), ft.TextButton("إلغاء", on_click=close),
                        primary_button("حفظ", icon=ft.Icons.SAVE_OUTLINED, on_click=save, width=None, size="md")], spacing=8),
            ], spacing=12, tight=True),
            close,
        )
        self.page.open(sheet)

    def _open_transfer_sheet(self, *, from_id: int | None = None) -> None:
        boxes = self.ctx.cashboxes.list_boxes(include_inactive=False)
        if len(boxes) < 2:
            self.notify("تحتاج صندوقين على الأقل للتحويل", kind="warning")
            return
        options = [(str(int(b["id"])), f"{b['name']} — {self.money(b.get('balance'))}") for b in boxes]
        from_dd = SearchSelect(
            label="من صندوق", choices=options,
            value=str(from_id) if from_id else options[0][0], allow_clear=False, dropdown=True,
        )
        to_dd = SearchSelect(
            label="إلى صندوق", choices=options,
            value=options[1][0], allow_clear=False, dropdown=True,
        )
        amount = SelectAllTextField(
            label=currency.amount_field_label("المبلغ", self.ctx.settings),
            keyboard_type=ft.KeyboardType.NUMBER,
        )
        notes = SelectAllTextField(label="ملاحظات (اختياري)")

        def save(_=None):
            try:
                value = currency.parse_display_input(amount.value, self.ctx.settings)
                self.ctx.cashboxes.transfer(int(from_dd.value), int(to_dd.value), value, notes=notes.value or "")
            except Exception as exc:
                self.notify(str(exc), kind="error")
                return
            self.notify("تم التحويل بين الصناديق", kind="success", sound_kind="save")
            self.page.close(sheet)
            self.show_center()

        def close(_=None):
            self.page.close(sheet)

        sheet = self._sheet_shell(
            "تحويل نقدي", "تحويل مبلغ من صندوق إلى آخر (قيدان متوازنان).",
            ft.Column([
                from_dd, to_dd, amount, notes,
                ft.Row([ft.Container(expand=True), ft.TextButton("إلغاء", on_click=close),
                        primary_button("تحويل", icon=ft.Icons.SWAP_HORIZ_ROUNDED, on_click=save, width=None, size="md")], spacing=8),
            ], spacing=12, tight=True),
            close,
        )
        self.page.open(sheet)


__all__ = ["CashboxesCenter"]
