"""Headless build-smoke for every major screen.

Constructs each view center against a real (temporary) AppContext and calls
its ``show_center()``, asserting it builds a control tree without raising.
This is the layer pytest was missing: it catches construct/parameter/layout
regressions (the kind that caused the recent tab-cache and button bugs)
without a running Flet app.

Fixture-free so it also runs under the standalone runner.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import flet as ft

from nano_offline.app_context import AppContext


class FakePage:
    """Minimal stand-in for ``ft.Page`` -- only what a screen touches."""

    def __init__(self) -> None:
        self.overlay: list = []
        self.width = 1280
        self.height = 800
        self.padding = None
        self.bgcolor = None
        self.rtl = True
        self.theme = None
        self.dark_theme = None
        self.theme_mode = None
        self.fonts = None
        self.title = ""
        self.on_keyboard_event = None
        self.on_resize = None
        self.updated = 0
        self.opened: list = []

    def update(self, *args, **kwargs):
        self.updated += 1

    def open(self, control):
        self.opened.append(control)
        try:
            control.open = True
        except Exception:
            pass

    @staticmethod
    def close(control):
        try:
            control.open = False
        except Exception:
            pass

    def run_task(self, handler, *args, **kwargs):
        # Execute nothing, but drain a returned coroutine so Python never warns
        # about an un-awaited async call made during a screen build.
        try:
            result = handler(*args, **kwargs)
        except Exception:
            return
        close = getattr(result, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                pass

    def run_thread(self, handler, *args, **kwargs):
        try:
            handler(*args, **kwargs)
        except Exception:
            pass

    def add(self, *controls, **kwargs):
        pass

    def scroll_to(self, **kwargs):
        pass

    def clean(self):
        pass


def _ctx() -> tuple[AppContext, str]:
    tmp = tempfile.mkdtemp(prefix="nano-ui-")
    ctx = AppContext.create(Path(tmp) / "nano.db")
    ctx.auth.create_initial_admin("admin", "المدير", "StrongPass1")
    ctx.auth.login("admin", "StrongPass1")
    return ctx, tmp


def test_android_hybrid_admin_builds_after_lan_login():
    from nano_offline.services.hybrid_context import build_hybrid_context
    from nano_offline.services.lan_api_server import LanApiServer
    from nano_offline.views.admin_view import AdminCenter

    host, tmp = _ctx()
    server = LanApiServer(host, host="127.0.0.1", port=0)
    try:
        server.start()
        ctx = build_hybrid_context(Path(tmp) / "mobile.db", f"http://127.0.0.1:{server.port}")
        ctx.auth.login("admin", "StrongPass1")
        page, content = FakePage(), ft.Container()
        page.width, page.platform = 360, "android"
        _assert_built(AdminCenter(page, ctx, content, on_logout=lambda: None), content)
    finally:
        server.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_android_login_and_security_options_follow_account_type():
    from types import SimpleNamespace
    from nano_offline.services.client_auth import ClientAuth
    from nano_offline.views.login_view import LoginGate
    from nano_offline.views.security_view import SecurityCenter

    local, tmp = _ctx()
    try:
        # An unavailable server must never lead to local admin creation.
        remote = SimpleNamespace(auth=ClientAuth(None))
        remote.auth._session = local.auth.current()
        for ctx in (local, remote):
            page, content = FakePage(), ft.Container()
            page.width, page.platform = 360, "android"
            gate = LoginGate(page, ctx, on_success=lambda: None)
            gate.show()
            assert not gate.first_run
            login = str(gate._body._build_add_commands())
            assert ("تذكر اسم المستخدم" in login) == (ctx is local)
            assert ("البقاء مسجلاً" in login) == (ctx is local)
            SecurityCenter(page, ctx, content).show_center()
            security = str(content._build_add_commands())
            assert "تغيير كلمة المرور" in security
            assert ("إعداد نمط الدخول" in security) == (ctx is local)
            assert ("إعداد الدخول بـ PIN" in security) == (ctx is local)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _assert_built(center, content):
    center.show_center()
    assert content.content is not None, "screen built no content"


def test_android_update_download_verification_permission_and_install(monkeypatch, tmp_path):
    import asyncio
    import hashlib
    from types import SimpleNamespace
    from nano_offline.core import paths, updater
    from nano_offline.views.admin_view import AdminCenter

    page = FakePage()
    page.width, page.platform = 360, "android"
    tasks = []
    page.run_task = lambda handler, *args: tasks.append((handler, args))
    info = updater.UpdateInfo("99.0.0", "https://github.com/bukamal/nano/releases/download/v99.0.0/Cashir.apk",
                              hashlib.sha256(b"apk bytes").hexdigest(), size=9, filename="Cashir.apk")
    monkeypatch.setattr(updater, "android_release", lambda _current: info)
    monkeypatch.setattr(paths, "app_data_dir", lambda: tmp_path)
    downloads, installations = [], []

    def download(_info, dest, *, on_progress, cancel):
        assert not cancel()
        downloads.append(dest)
        dest.mkdir(parents=True, exist_ok=True)
        path = dest / "Cashir.apk"
        path.write_bytes(b"apk bytes")
        on_progress(9, 9)
        return path

    async def install(path):
        assert Path(path).read_bytes() == b"apk bytes"
        installations.append(path)
        return "permission_required" if len(installations) == 1 else "ok"

    monkeypatch.setattr(updater, "download_update", download)
    ctx = SimpleNamespace(auth=SimpleNamespace())
    center = AdminCenter(page, ctx, ft.Container(), on_logout=lambda: None,
                         native_files=SimpleNamespace(install_apk=install))
    center._notify = lambda *args, **kwargs: None
    controls = center._updates_panel()
    check, install_button, cancel_button = controls[4].controls

    def click(button):
        button.on_click(None)
        handler, args = tasks.pop()
        asyncio.run(handler(*args))

    click(check)
    assert install_button.visible
    click(install_button)
    assert len(downloads) == 1 and len(installations) == 1
    assert "فعّل السماح" in controls[2].value
    assert controls[5].visible
    assert not check.disabled and not install_button.disabled and not cancel_button.visible
    click(install_button)
    assert len(downloads) == 1 and len(installations) == 2
    assert "وافق على تحديث" in controls[2].value
    # Even retained downloads are checked again before reopening the installer.
    Path(installations[-1]).write_bytes(b"tampered!")
    click(install_button)
    assert len(installations) == 2
    assert not Path(installations[-1]).exists()
    assert "فشل التحقق" in controls[2].value


def test_dashboard_and_items_screens_build():
    from nano_offline.views.items_view import ItemsCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        center = ItemsCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        _assert_built(center, content)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_invoice_screen_builds():
    from nano_offline.views.invoice_view import InvoiceCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        center = InvoiceCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        _assert_built(center, content)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_phone_finance_reports_and_tabbed_details():
    from nano_offline.components import DataGrid
    from nano_offline.views.finance_view import FinanceCenter
    from nano_offline.views.reports_view import ReportsCenter
    from nano_offline.views.cashboxes_view import CashboxesCenter

    def grids(control):
        if isinstance(control, DataGrid):
            yield control
        else:
            for child in control._get_children():
                yield from grids(child)

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container()
        page.width, page.height, page.platform = 320, 640, "android"
        ctx.settings.set_many({"ui.detail_view_mode": "tabs", "ui.detail_panel_width": "760"})
        finance = FinanceCenter(page, ctx, content)
        reports = ReportsCenter(page, ctx, content)
        for build, count in ((finance.show_overview, 3), (finance.show_ledger, 1),
                             (lambda: reports.show_report("balance"), 3)):
            build()
            if count == 3 and reports._report_key == "balance":
                reports.body.controls = reports._render_balance(ctx.reports.balance_sheet())
            tables = list(grids(content))
            assert len(tables) == count
            for grid in tables:
                viewport = grid.controls[0]
                assert viewport.scroll == ft.ScrollMode.AUTO
                assert viewport.controls[0].width > page.width
            assert page.on_keyboard_event is None
        boxes = CashboxesCenter(page, ctx, content)
        boxes.show_center()
        boxes.show_detail(ctx.cashboxes.list_boxes()[0])
        sheet = page.opened[-1]
        assert isinstance(sheet, ft.BottomSheet)
        assert sheet.content.width <= page.width and sheet.content.height <= page.height
        assert sheet.content.content.controls[-1].scroll == ft.ScrollMode.AUTO
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_finance_screen_builds():
    from nano_offline.views.finance_view import FinanceCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        center = FinanceCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        _assert_built(center, content)
        for build_section in (
            center.show_overview,
            center.show_vouchers,
            center.show_expenses,
            lambda: center.show_statements("customer"),
            lambda: center.show_statements("supplier"),
            center.show_ledger,
        ):
            build_section()
            assert content.content is not None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_reports_screen_builds():
    from nano_offline.views.reports_view import ReportsCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        center = ReportsCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        _assert_built(center, content)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_parties_screens_build():
    from nano_offline.views.parties_view import PartyCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        center = PartyCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        center.show_center(ctx.customers, "العملاء")
        assert content.content is not None
        content.content = None
        center.show_center(ctx.suppliers, "الموردون")
        assert content.content is not None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_security_screen_builds():
    from nano_offline.views.security_view import SecurityCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        center = SecurityCenter(page, ctx, content, on_title_change=lambda *a: None)
        _assert_built(center, content)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_admin_screen_builds():
    from nano_offline.views.admin_view import AdminCenter
    from nano_offline.views.notifications_view import NotificationCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        notifications = NotificationCenter(
            page,
            ctx,
            content,
            native_files=None,
            on_title_change=lambda *a: None,
            on_navigate=lambda *a: None,
        )
        center = AdminCenter(
            page, ctx, content, on_logout=lambda: None, native_files=None,
            on_theme_changed=lambda: None, on_context_actions=lambda *a: None,
            notification_center=notifications,
        )
        _assert_built(center, content)
        for section in ("users", "backup", "audit", "appearance", "reports", "notifications"):
            center.show_center(section=section)
            assert content.content is not None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_pos_screen_builds():
    from nano_offline.views.pos_view import POSCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        center = POSCenter(
            page, ctx, content, native_files=None, on_title_change=lambda *a: None,
            on_create_item=lambda *a: None, on_fullscreen_enter=lambda: None,
            on_fullscreen_exit=lambda: None, on_toggle_fullscreen=lambda: True,
        )
        _assert_built(center, content)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_stocktake_screen_builds():
    from nano_offline.views.stocktake_view import StocktakeCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        center = StocktakeCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        _assert_built(center, content)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def _last_opened_sheet(page):
    assert page.opened, "no sheet was opened"
    return page.opened[-1]


def test_invoice_table_sheet_builds_for_sale_and_purchase():
    from nano_offline.views.invoice_view import InvoiceCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        center = InvoiceCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        for kind in ("sale", "purchase"):
            center.show_table_invoice_sheet(kind)
            sheet = _last_opened_sheet(page)
            assert getattr(sheet, "content", None) is not None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_new_invoice_paged_sheet_builds():
    from nano_offline.views.invoice_view import InvoiceCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        center = InvoiceCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        center.show_new_invoice_sheet("sale")
        sheet = _last_opened_sheet(page)
        assert getattr(sheet, "content", None) is not None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_invoice_editor_builds_for_existing_invoice():
    from nano_offline.views.invoice_view import InvoiceCenter
    from nano_offline.services.invoice_service import InvoiceLineInput

    ctx, tmp = _ctx()
    try:
        unit = ctx.definitions.create_unit("قطعة", "ق")
        customer = ctx.customers.create("عميل")
        item = ctx.items.create(name="مادة", purchase_price=2.0, selling_price=3.0, quantity=10.0, base_unit_id=unit, barcode="UIE-1")
        ctx.invoices.convert_opening_balances(item_ids=[item], reference="أول المدة")
        sale = ctx.invoices.create_invoice(
            invoice_type="sale", customer_id=customer, paid_amount=0,
            lines=[InvoiceLineInput(description="x", item_id=item, quantity=1, unit_price=3.0, unit_id=unit)],
        )

        page, content = FakePage(), ft.Container(expand=True)
        center = InvoiceCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        center.show_editor(sale, "sale")
        sheet = _last_opened_sheet(page)
        assert getattr(sheet, "content", None) is not None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_items_bulk_sheet_builds_for_add_and_edit():
    from nano_offline.views.items_view import ItemsCenter

    ctx, tmp = _ctx()
    try:
        page, content = FakePage(), ft.Container(expand=True)
        center = ItemsCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        center.show_center()

        center.show_bulk_sheet()
        assert page.opened and getattr(page.opened[-1], "content", None) is not None

        unit = ctx.definitions.create_unit("كيلو", "كغ")
        item = ctx.items.create(
            name="مادة", purchase_price=2.0, selling_price=3.0, quantity=0.0,
            base_unit_id=unit, barcode="BULK-1",
        )
        center.show_bulk_sheet(edit_item=ctx.items.get(item))
        assert getattr(page.opened[-1], "content", None) is not None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_pos_grid_renders_only_a_page_of_tiles():
    # Windowing guard: opening POS with many items must NOT build a tile per
    # item (that was ~15s at 3000 items). Only the first page is materialised.
    from nano_offline.views.pos_view import POSCenter

    ctx, tmp = _ctx()
    try:
        unit = ctx.definitions.create_unit("قطعة", "ق")
        for i in range(150):
            ctx.items.create(
                name=f"مادة {i:03d}", item_type="مخزون", purchase_price=1.0,
                selling_price=2.0, quantity=10.0, base_unit_id=unit,
            )
        page, content = FakePage(), ft.Container(expand=True)
        center = POSCenter(
            page, ctx, content, native_files=None, on_title_change=lambda *a: None,
            on_create_item=lambda *a: None, on_fullscreen_enter=lambda: None,
            on_fullscreen_exit=lambda: None, on_toggle_fullscreen=lambda: True,
        )
        center.show_center()
        assert len(getattr(center, "_tile_cache", {})) <= 60
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_items_bulk_sheets_page_queries_instead_of_loading_all():
    # Windowing guard for the bulk-edit / bulk-barcode sheets: opening them on a
    # large catalog must query a bounded page, never ``items.list()` with no
    # limit (which used to pull every item and build a widget per row).
    from nano_offline.views.items_view import ItemsCenter

    ctx, tmp = _ctx()
    try:
        unit = ctx.definitions.create_unit("قطعة", "ق")
        for i in range(150):
            ctx.items.create(
                name=f"مادة {i:03d}", purchase_price=1.0, selling_price=2.0,
                quantity=5.0, base_unit_id=unit, barcode=f"BC-{i:03d}",
            )

        page, content = FakePage(), ft.Container(expand=True)
        actions: dict = {}
        center = ItemsCenter(
            page, ctx, content, native_files=None, on_title_change=lambda *a: None,
            on_context_actions=lambda acts: actions.update({a.key: a for a in acts}),
        )
        center.show_center()

        calls: list = []
        original = ctx.items.list

        def recording(*args, **kwargs):
            calls.append((args, kwargs))
            return original(*args, **kwargs)

        ctx.items.list = recording
        try:
            for key in ("bulk_barcode", "bulk_edit"):
                calls.clear()
                actions[key].on_click(None)
                assert page.opened and getattr(page.opened[-1], "content", None) is not None
                assert calls, f"{key} did not query items"
                for args, kwargs in calls:
                    limit = args[1] if len(args) > 1 else kwargs.get("limit")
                    assert limit is not None and limit <= 60, (key, args, kwargs)
        finally:
            ctx.items.list = original
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_items_barcode_assign_sheet_opens():
    from nano_offline.views.items_view import ItemsCenter

    ctx, tmp = _ctx()
    try:
        unit = ctx.definitions.create_unit("قطعة", "ق")
        for i in range(5):
            ctx.items.create(
                name=f"مادة {i}", purchase_price=1.0, selling_price=2.0,
                quantity=1.0, base_unit_id=unit,
            )
        page, content = FakePage(), ft.Container(expand=True)
        actions: dict = {}
        center = ItemsCenter(
            page, ctx, content, native_files=None, on_title_change=lambda *a: None,
            on_context_actions=lambda acts: actions.update({a.key: a for a in acts}),
        )
        center.show_center()
        actions["assign_barcodes"].on_click(None)
        assert page.opened and getattr(page.opened[-1], "content", None) is not None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_new_item_table_sheet_builds_with_barcode_and_escape_hook():
    from nano_offline.components.new_item_sheet import open_new_item_sheet

    ctx, tmp = _ctx()
    try:
        page = FakePage()
        saved: list[int] = []
        open_new_item_sheet(
            page, ctx, barcode="NEW-BC-1",
            notify=lambda *a, **k: None, on_saved=saved.append,
        )
        assert page.opened and getattr(page.opened[-1], "content", None) is not None
        sheet = page.opened[-1]
        assert callable(getattr(sheet, "_nano_escape_close", None))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_items_open_new_item_table_off_screen_keeps_content():
    # POS/invoice call this to open the SAME bulk-add table sheet without
    # navigating to Materials; the visible content container must not change.
    from nano_offline.views.items_view import ItemsCenter

    ctx, tmp = _ctx()
    try:
        ctx.definitions.create_unit("قطعة", "ق")
        page, content = FakePage(), ft.Container(expand=True)
        center = ItemsCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        before = center.content
        ok = center.open_new_item_table(initial_row={"barcode": "NEWX-1"}, on_saved=lambda ids: None)
        assert ok is True
        assert center.content is before  # never mounted the Materials screen
        assert page.opened and getattr(page.opened[-1], "content", None) is not None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_items_build_bulk_add_control_embedded_returns_control_without_sheet():
    from nano_offline.views.items_view import ItemsCenter

    ctx, tmp = _ctx()
    try:
        ctx.definitions.create_unit("قطعة", "ق")
        page, content = FakePage(), ft.Container(expand=True)
        center = ItemsCenter(page, ctx, content, native_files=None, on_title_change=lambda *a: None)
        before = center.content
        opened_before = len(page.opened)
        ctrl = center.build_bulk_add_control(
            initial_row={"barcode": "EMB-1"}, on_saved=lambda ids: None, on_close=lambda: None,
        )
        assert ctrl is not None
        assert center.content is before
        # Embedded build must NOT open a second BottomSheet.
        assert len(page.opened) == opened_before
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_pos_receive_new_item_adds_to_cart_and_catalog():
    from nano_offline.views.pos_view import POSCenter

    ctx, tmp = _ctx()
    try:
        unit = ctx.definitions.create_unit("قطعة", "ق")
        page, content = FakePage(), ft.Container(expand=True)
        center = POSCenter(
            page, ctx, content, native_files=None, on_title_change=lambda *a: None,
            on_create_item=lambda *a: None, on_fullscreen_enter=lambda: None,
            on_fullscreen_exit=lambda: None, on_toggle_fullscreen=lambda: True,
        )
        center.show_center()
        item = ctx.items.create(
            name="مادة جديدة", purchase_price=1, selling_price=2,
            quantity=5, base_unit_id=unit, barcode="NEWPOS-1",
        )
        before = len(center.cart_order)
        center.receive_new_item(item)
        assert int(item) in center.item_map
        assert len(center.cart_order) == before + 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
