from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

import flet as ft

from nano_offline.app_context import AppContext
from nano_offline.core.invoice_signing import verify_payload
from nano_offline.core import public_verify
from nano_offline.core import backup_settings
from nano_offline.core import branding
from nano_offline.core import sound
from nano_offline.core.paths import database_path, migrate_legacy_database
from nano_offline.core.toast import toast, register_modal, unregister_modal
from nano_offline.views.activation_view import ActivationGate
from nano_offline.views.dashboard_view import DashboardCenter
from nano_offline.views.cashboxes_view import CashboxesCenter
from nano_offline.views.reports_view import ReportsCenter, REPORT_TABS
from nano_offline.views.admin_view import AdminCenter, ADMIN_TABS
from nano_offline.views.finance_view import FinanceCenter
from nano_offline.views.invoice_view import InvoiceCenter
from nano_offline.views.items_view import ItemsCenter
from nano_offline.views.login_view import LoginGate
from nano_offline.views.notifications_view import NotificationCenter
from nano_offline.views.parties_view import PartyCenter
from nano_offline.views.pos_view import POSCenter
from nano_offline.views.security_view import SecurityCenter
from nano_offline.views.splash_view import SplashGate
from nano_offline.views.stocktake_view import StocktakeCenter
from nano_offline.components.command_bar import CommandBar, RibbonAction, RibbonMenu, RibbonTab, RibbonGroup  # noqa: F401
from nano_offline.components import sheets
from nano_offline.components import GridColumn
from nano_offline.components.amount_chip import amount_chip
from nano_offline.components.detail_sheet import detail_table
from nano_offline.components.exit_backup import install_exit_backup
from nano_offline.components.new_item_sheet import open_new_item_sheet
from nano_offline.components.command_palette import CommandPalette
from nano_offline.core import theme
from nano_offline.core import theme_settings
from nano_offline.core import font_settings
from nano_offline.core import ui_scale
from nano_offline.core.design import theme_builder
from nano_offline.core.theme import (
    Colors,
    Radius,
    Shadow,
    brand_gradient,
    surface_gradient,
    tile_gradient,
)
from nano_offline.core.platform_capabilities import IS_WINDOWS, supports
from nano_offline.core.platform_native_files import PlatformNativeFiles
from nano_offline.core.shell_routes import ShellNavigation, ShellRouteCoordinator, register_shell_routes
from nano_offline.services.license_service import REVALIDATE_INTERVAL_HOURS

APP_DB = database_path()
LEGACY_APP_DB = next((p for p in [Path(__file__).resolve().parent.parent / "data" / "nano.db", Path(__file__).resolve().parent.parent / "data" / "qeid.db"] if p.exists()), Path(__file__).resolve().parent.parent / "data" / "nano.db")

# Optional bundled Arabic typeface. Fully offline (no external font URLs, to
# respect the app's offline-first design) — activates automatically once the
# .ttf files are placed in assets/fonts/, and is a complete no-op otherwise.
# See assets/fonts/README.md for the two files needed and where to get them.
_FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"
_CUSTOM_FONTS = {
    "Plex": "fonts/IBMPlexSansArabic-Regular.ttf",
    "Plex SemiBold": "fonts/IBMPlexSansArabic-SemiBold.ttf",
}
APP_FONTS = {name: rel for name, rel in _CUSTOM_FONTS.items() if (_FONTS_DIR / Path(rel).name).exists()}
APP_FONT_FAMILY = "Plex" if "Plex" in APP_FONTS else None


def _resolve_and_set_theme(page: ft.Page, ctx: AppContext) -> str:
    """Read the stored night-mode preference/schedule and apply it to ``theme``.

    Returns the resolved mode ("light"/"dark") so callers can tell whether
    anything actually changed. ``page.platform_brightness`` is what Flet
    exposes for "what is the OS currently set to" -- wrapped in try/except
    since it isn't populated on every platform/Flet version, in which case
    "system" preference just degrades to light rather than raising.
    """
    try:
        system_dark = page.platform_brightness == ft.Brightness.DARK
    except Exception:
        system_dark = False
    if getattr(ctx.auth, "is_remote", False):
        # Older hosts expose only the saved preference and schedule. Never
        # substitute Android's brightness for the Windows system preference.
        system_dark = ctx.settings.get("theme_host_brightness", "light") == "dark"
    effective = theme_settings.resolve_effective_mode(ctx.settings, system_is_dark=system_dark)
    theme.set_mode(effective)
    theme.set_brand_accent(ctx.settings.get("invoice_color"))
    theme.set_brand_style(ctx.settings.get("ui.brand_style"))
    return effective


def _apply_theme(page: ft.Page, ctx: AppContext) -> None:
    """Set page.theme/dark_theme with the brand seed and the chosen font family.

    Only the *family* is injected here. Replacing ``Theme.text_theme`` with
    custom styles made several white-on-white sheets/fields lose their text
    colour (the custom styles dropped the theme's resolved colour), so the UI
    keeps Flutter's normal text theme and only the family (which is
    colour-neutral) comes from the admin setting. The base size still applies
    to printed documents via ``DocumentService``.
    """
    family = font_settings.ui_family(ctx.settings, APP_FONT_FAMILY)
    if APP_FONTS:
        page.fonts = APP_FONTS
    # Scale every size-bearing control created from here on (installed once)
    # so the admin font-size setting actually resizes the on-screen UI, not
    # just the printed documents.
    ui_scale.set_scale(font_settings.ui_scale_factor(ctx.settings))
    ui_scale.install()
    page.theme, page.theme_mode = theme_builder.build_page_theme(ctx.settings, family=family)
    page.dark_theme = page.theme


def _apply_rtl_to_sheets(page: ft.Page) -> None:
    """Render every BottomSheet content RTL, like the rest of the app.

    ``page.rtl = True`` only wraps the page's own view: Flet 0.28 pushes
    modal bottom sheets as Navigator routes on top of it, so their content
    is laid out LTR unless the content control itself carries ``rtl``.
    Without this, every Arabic sheet was mirrored -- most visibly the table
    sheets, whose grid columns came out in the opposite order from the RTL
    items/invoices screens. Set it on the content right before opening so
    sheets that replace ``content`` at open time are covered too.
    """
    original_open = page.open
    original_close = page.close

    def open_sheet(control):
        content = getattr(control, "content", None)
        if isinstance(control, ft.BottomSheet) and content is not None:
            content.rtl = True
        try:
            register_modal(page, control)
        except Exception:
            pass
        return original_open(control)

    def close_control(control):
        try:
            unregister_modal(page, control)
        except Exception:
            pass
        # A closing sheet/dialog may have written data; invalidate tab caches.
        try:
            page._nano_data_version = int(getattr(page, "_nano_data_version", 0)) + 1
        except Exception:
            pass
        return original_close(control)

    page.open = open_sheet
    page.close = close_control


def build_shell(page: ft.Page, ctx: AppContext, *, on_logout, native_files: PlatformNativeFiles, on_theme_changed):
    from nano_offline.core.platform_capabilities import compact_layout
    from nano_offline.services.client_auth import ClientAuth
    mobile = compact_layout(page)
    page.title = branding.APP_BRAND
    page.rtl = True
    _apply_theme(page, ctx)
    page.padding = 0
    page.bgcolor = Colors.BACKGROUND

    async def _auto_backup_if_overdue():
        # Best-effort, fire-and-forget, same pattern as the background
        # notification sync in main() below -- runs once per login/session
        # open (build_shell is only ever called from there), never blocks
        # the shell from rendering, and does nothing unless the admin has
        # explicitly opted in via backup_settings.auto_backup_enabled.
        try:
            if not backup_settings.auto_backup_enabled(ctx.settings):
                return
            cfg = ctx.notifications.get_config().get("backup", {})
            if not bool(cfg.get("enabled", True)):
                return
            remind_after = int(cfg.get("remind_after_days", 7))
            last_raw = ctx.notifications.settings.get("last_backup_at", "")
            if last_raw:
                days_since = (datetime.now().astimezone() - datetime.fromisoformat(last_raw).astimezone()).days
                if days_since < remind_after:
                    return
            backups_dir = ctx.db.path.parent / "backups"
            backups_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            target = backups_dir / f"auto_backup_{stamp}.nanobackup"
            await asyncio.to_thread(ctx.backup.create_backup, target)
            ctx.notifications.record_backup_completed()
            keep = backup_settings.retention_count(ctx.settings)
            if keep > 0:
                await asyncio.to_thread(ctx.backup.prune_backups, backups_dir, keep)
        except Exception:
            pass

    page.run_task(_auto_backup_if_overdue)

    content = ft.Container(
        expand=True,
        padding=ft.padding.only(left=18, right=18, top=14, bottom=18),
        opacity=1,
        animate_opacity=180,
    )

    # Domain events -> keep cached UI in sync. Subscribed once per page; any
    # create/update/delete (including writes made over LAN) bumps the tab-cache
    # data version and refreshes the notification badge.
    from nano_offline.core import event_bus as _event_bus

    _event_bus.attach_page_invalidation(page)

    header_title = ft.Text("الرئيسية", size=22, weight=ft.FontWeight.BOLD, color=Colors.TEXT_PRIMARY)
    header_subtitle = ft.Text("نظرة عامة على أداء عملك", size=12, color=Colors.TEXT_SECONDARY)

    def set_header(title: str, subtitle: str = "") -> None:
        header_title.value = title
        header_subtitle.value = subtitle

    def notify(text: str, kind: str | None = None):
        toast(page, text, kind=kind)

    notification_center = NotificationCenter(
        page, ctx, content, native_files=native_files, on_title_change=set_header,
        on_navigate=lambda key: navigate(key),
        on_open_settings=lambda: open_admin_section("notifications"),
    )
    # Latest badge refresher for the event bus (updated on every rebuild so a
    # theme-driven rebuild doesn't leave it pointing at a stale center).
    try:
        page._nano_notification_refresh = notification_center.refresh_badge
    except Exception:
        pass

    bell_button = ft.Container(
        ft.Stack(
            [
                ft.Container(
                    ft.Icon(ft.Icons.NOTIFICATIONS_NONE_ROUNDED, color=Colors.TEXT_SECONDARY, size=22),
                    width=42, height=42, alignment=ft.alignment.center,
                ),
                ft.Container(notification_center.badge, right=4, top=4),
            ],
        ),
        width=42,
        height=42,
        alignment=ft.alignment.center,
        border=ft.border.all(1, Colors.BORDER),
        border_radius=14,
        bgcolor=Colors.WHITE,
        shadow=Shadow.SM,
        ink=True,
        on_click=notification_center.open_panel,
    )

    # Filled after VoiceSessionController is created (see below). Both the
    # notifications bell and the voice button live next to the user/logout in
    # the command bar's top row (the old per-section identity card was removed).
    voice_header_slot = ft.Container(width=42, height=42, visible=False)

    invoice_center = InvoiceCenter(
        page, ctx, content, native_files=native_files, on_title_change=set_header,
        on_create_item=lambda value, on_saved, as_name: _open_new_item_table(value, on_saved, as_name),
        on_open_invoice_editor=lambda kind, invoice_id=None: _open_invoice_editor_tab(kind or "sale", invoice_id),
        build_item_table=lambda initial, on_saved, on_close: items_center.build_bulk_add_control(
            initial_row=initial, on_saved=on_saved, on_close=on_close,
        ),
    )
    pos_center = POSCenter(
        page, ctx, content, native_files=native_files, on_title_change=set_header,
        on_create_item=lambda code: _open_new_item_table(code, _pos_add_saved, False),
        on_create_item_name=lambda name: _open_new_item_table(name, _pos_add_saved, True),
        build_item_table=lambda initial, on_saved, on_close: items_center.build_bulk_add_control(
            initial_row=initial, on_saved=on_saved, on_close=on_close,
        ),
        on_fullscreen_enter=lambda: pos_fullscreen_enter(),
        on_fullscreen_exit=lambda: pos_fullscreen_exit(),
        on_toggle_fullscreen=lambda: pos_toggle_fullscreen(),
        on_open_invoice=invoice_center.show_editor,
    )
    # set_context_actions is defined a little further below -- wrap it in a
    # late-bound lambda so the name resolves when finance publishes its
    # ribbon actions (at render time), not here.
    finance_center = FinanceCenter(page, ctx, content, native_files=native_files, on_title_change=set_header, on_open_invoice=invoice_center.show_invoice_detail, on_context_actions=lambda actions: set_context_actions(actions))
    cashboxes_center = CashboxesCenter(page, ctx, content, native_files=native_files, on_title_change=set_header)

    def open_statement(party_type: str, party_id: int | None = None) -> None:
        # Land on the Finance shell, then open the matching party
        # statement with the account preselected -- same shape as
        # open_purchase_draft above (navigate first, then drive the
        # destination center directly).
        navigate("finance")
        finance_center.show_statements(party_type, party_id)

    reports_center = ReportsCenter(
        page, ctx, content, native_files=native_files, on_title_change=set_header,
        on_open_statement=open_statement, on_open_invoice=invoice_center.show_invoice_detail,
        on_context_actions=lambda actions: set_context_actions(actions),
    )
    admin_center = AdminCenter(
        page, ctx, content, on_logout=on_logout, native_files=native_files,
        on_theme_changed=on_theme_changed, on_context_actions=lambda actions: set_context_actions(actions),
        notification_center=notification_center,
    )
    party_center = PartyCenter(
        page, ctx, content,
        native_files=native_files,
        on_title_change=set_header,
        on_open_receipt=lambda customer_id=None, amount=None: open_receipt(customer_id, amount),
        on_open_payment=lambda supplier_id=None, amount=None: open_supplier_payment(supplier_id, amount),
        on_open_statement=open_statement,
        on_context_actions=lambda actions: set_context_actions(actions),
    )
    # Lets the active view publish its own contextual ribbon actions (e.g.
    # items offers "مادة جديدة" backed by its internal editor). Guarded
    # because the command bar widget itself is built later in this function;
    # an early call just no-ops rather than crashing on the unbound name.
    context_actions_cache: dict[str, list] = {}

    def set_context_actions(actions):
        # Remember per-section so a cached tab can restore the same strip
        # (a cache hit skips the view render that would have published it).
        try:
            context_actions_cache[selected_key["value"]] = list(actions or [])
        except Exception:
            pass
        try:
            command_bar.set_actions(actions)
        except NameError:
            pass

    items_center = ItemsCenter(
        page, ctx, content, native_files=native_files, on_title_change=set_header,
        on_open_stocktake=lambda: navigate("stocktake"),
        on_context_actions=set_context_actions,
        on_verify_invoice=lambda: open_verify_invoice(),
    )
    stocktake_center = StocktakeCenter(
        page, ctx, content, native_files=native_files, on_title_change=set_header,
        on_exit=lambda: navigate("items"),
    )
    security_center = SecurityCenter(page, ctx, content, on_title_change=set_header)
    # DashboardCenter needs navigate()/open_sale()/open_purchase(), which are
    # defined further below in this same function. The lambdas below only
    # resolve those names at click-time, once the whole shell is built — the
    # same late-binding the previous inline closures relied on.
    def open_purchase_draft(lines=None, supplier_id=None):
        # Open the dedicated purchases surface, then the purchase editor with
        # the suggested lines.
        navigate("purchases")
        prefill = []
        for line in lines or []:
            prefill.append(
                {
                    "item_id": line.get("item_id"),
                    "quantity": line.get("suggested_qty") or 1,
                    "unit_price": line.get("purchase_price") or line.get("average_cost") or 0,
                    "description": line.get("name") or "",
                }
            )
        invoice_center.show_editor(
            None, "purchase", prefill_lines=prefill, party_id=supplier_id
        )

    def _refresh_parties_if_visible():
        """After a voucher settles a party, redraw the customers/suppliers list
        that may be sitting behind the (now closed) voucher dialog."""
        try:
            cur = router.current
        except Exception:
            return
        try:
            if cur == "customers":
                party_center.show_center(ctx.customers, "العملاء")
            elif cur == "suppliers":
                party_center.show_center(ctx.suppliers, "الموردون")
        except Exception:
            pass

    def open_receipt(customer_id=None, amount=None):
        if not session.can("finance"):
            notify("لا تملك صلاحية المالية", kind="error")
            return
        seed = {"voucher_type": "receipt"}
        if customer_id is not None:
            try:
                seed["customer_id"] = int(customer_id)
            except Exception:
                pass
        if amount is not None:
            seed["amount"] = amount
        finance_center.show_voucher_dialog(
            voucher_type="receipt",
            initial_data=seed,
            refresh_vouchers=router.current == "finance" and finance_center.is_vouchers_view,
            on_saved=_refresh_parties_if_visible,
        )

    def open_supplier_payment(supplier_id=None, amount=None):
        if not session.can("finance"):
            notify("لا تملك صلاحية المالية", kind="error")
            return
        seed = {"voucher_type": "payment"}
        if supplier_id is not None:
            try:
                seed["supplier_id"] = int(supplier_id)
            except Exception:
                pass
        if amount is not None:
            seed["amount"] = amount
        finance_center.show_voucher_dialog(
            voucher_type="payment",
            initial_data=seed,
            refresh_vouchers=router.current == "finance" and finance_center.is_vouchers_view,
            on_saved=_refresh_parties_if_visible,
        )

    def open_admin_section(section: str = "backup"):
        navigate("admin")
        admin_center.show_center(section=section)

    def open_report_tab(key: str) -> None:
        navigate("reports")
        reports_center.show_report(key)

    dashboard_center = DashboardCenter(
        page, ctx, content,
        on_title_change=set_header,
        on_navigate=lambda key: navigate(key),
        on_open_sale=lambda: open_table_invoice("sale"),
        on_open_purchase=lambda: open_table_invoice("purchase"),
        on_open_notifications=notification_center.open_panel,
        on_open_purchase_draft=lambda lines, supplier_id=None: open_purchase_draft(lines, supplier_id),
        on_open_receipt=lambda customer_id=None, amount=None: open_receipt(customer_id, amount),
        on_open_admin_section=lambda section="backup": open_admin_section(section),
        native_files=native_files,
    )
    session = ctx.auth.current()
    if session is None:
        raise RuntimeError("لا توجد جلسة مستخدم")

    page_meta = {
        "dashboard": ("الرئيسية", "نظرة عامة على أداء عملك"),
        "items": ("المواد", "إدارة المخزون والخدمات والتصنيفات والوحدات"),
        "customers": ("العملاء", "إدارة العملاء والذمم المدينة"),
        "suppliers": ("الموردون", "إدارة الموردين والذمم الدائنة"),
        "sales": ("المبيعات", "فواتير البيع وحالات السداد"),
        "purchases": ("المشتريات", "فواتير الشراء وحالات السداد"),
        "finance": ("المالية", "السندات والمصروفات والحركات المالية"),
        "cashboxes": ("الصناديق", "إدارة صناديق النقد وأرصدتها ومطابقتها"),
        "reports": ("التقارير", "التقارير المالية والمخزون والربحية"),
        "security": ("الأمان والدخول", "كلمة مرور حساب الخادم" if getattr(ctx.auth, "is_remote", False) else "PIN والنمط والجلسات المحفوظة"),
        "admin": ("الإدارة", "المستخدمون والنسخ الاحتياطية والترخيص"),
    }

    actions = {
        "dashboard": dashboard_center.show_center,
        "items": items_center.show_center,
        "customers": lambda: party_center.show_center(ctx.customers, "العملاء"),
        "suppliers": lambda: party_center.show_center(ctx.suppliers, "الموردون"),
        "sales": lambda: invoice_center.show_center(initial_type="sale", locked=True),
        "purchases": lambda: invoice_center.show_center(initial_type="purchase", locked=True),
        "finance": finance_center.show_center,
        "cashboxes": cashboxes_center.show_center,
        "reports": reports_center.show_center,
        "security": security_center.show_center,
        "admin": admin_center.show_center,
    }

    icon_map = {
        "dashboard": ft.Icons.HOME_OUTLINED,
        "items": ft.Icons.INVENTORY_2_OUTLINED,
        "customers": ft.Icons.PEOPLE_OUTLINE,
        "suppliers": ft.Icons.LOCAL_SHIPPING_OUTLINED,
        "sales": ft.Icons.SHOPPING_CART_CHECKOUT,
        "purchases": ft.Icons.ADD_SHOPPING_CART,
        "finance": ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED,
        "cashboxes": ft.Icons.SAVINGS_OUTLINED,
        "reports": ft.Icons.QUERY_STATS_OUTLINED,
        "security": ft.Icons.LOCK_OUTLINE,
        "admin": ft.Icons.ADMIN_PANEL_SETTINGS_OUTLINED,
    }
    label_map = {k: v[0] for k, v in page_meta.items()}
    allowed_keys = [k for k in actions if session.can(k)]

    def _module_tile(icon, label: str, on_click, accent: str | None = None) -> ft.Control:
        accent = accent or Colors.PRIMARY
        return ft.Container(
            content=ft.Column(
                [
                    ft.Container(
                        ft.Icon(icon, size=26, color=Colors.WHITE),
                        width=46, height=46, alignment=ft.alignment.center,
                        bgcolor=ft.Colors.with_opacity(0.20, ft.Colors.WHITE), border_radius=14,
                    ),
                    ft.Text(label, size=12.5, weight=ft.FontWeight.W_700, color=Colors.WHITE, text_align=ft.TextAlign.CENTER),
                ],
                spacing=8,
                tight=True,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                alignment=ft.MainAxisAlignment.CENTER,
            ),
            bgcolor=accent,
            gradient=tile_gradient(accent),
            border_radius=16,
            padding=14,
            height=112,
            ink=True,
            on_click=on_click,
            alignment=ft.alignment.center,
            col={"xs": 6, "sm": 6, "md": 4},
            shadow=Shadow.MD,
        )

    def _render_module_board() -> None:
        from datetime import date as _date

        from nano_offline.components import SegmentOption, SegmentedToggle
        from nano_offline.core import currency as _currency
        from nano_offline.core import privacy as _privacy

        set_header("الوحدات", "اختصارات سريعة لكل الأقسام")

        tiles: list[ft.Control] = []
        shortcuts = [
            ("فاتورة مبيعات", ft.Icons.SHOPPING_CART_CHECKOUT, lambda: open_table_invoice("sale")),
            ("فاتورة مشتريات", ft.Icons.ADD_SHOPPING_CART, lambda: open_table_invoice("purchase")),
            ("المواد", icon_map["items"], lambda: navigate("items")),
            ("نقطة البيع", ft.Icons.POINT_OF_SALE, open_pos),
            ("المبيعات", ft.Icons.RECEIPT_LONG_OUTLINED, lambda: navigate("sales")),
            ("المشتريات", ft.Icons.LOCAL_SHIPPING_OUTLINED, lambda: navigate("purchases")),
        ]
        # Unified, brand-harmonised tile palette (the board used to mix
        # green/purple/orange/crimson) so the launcher reads as one system.
        tile_accents = (Colors.PRIMARY, Colors.PRIMARY_DARK)
        for index, (label, icon, cb) in enumerate(shortcuts):
            accent = tile_accents[index % len(tile_accents)]
            tiles.append(_module_tile(icon, label, (lambda _e=None, c=cb: c()), accent))

        def _money(value) -> str:
            try:
                return _currency.format_amount(float(value or 0), ctx.settings)
            except Exception:
                return "—"

        def _private(value) -> str:
            try:
                return _privacy.money_ctx(float(value or 0), ctx)
            except Exception:
                return "—"

        def _display_money(value) -> str:
            # Movement totals arrive already in the DISPLAY currency (each
            # cash movement converted at its own historical rate), so format
            # them without another conversion; still mask them in safe mode.
            if _privacy.hidden(ctx):
                return _privacy.MASK_TEXT
            try:
                return _currency.format_display_value(float(value or 0), ctx.settings)
            except Exception:
                return "—"

# ---- quick inquiry (material by barcode or name) ----
        qi_result = ft.Column([], spacing=8)
        qi_field = ft.TextField(hint_text="باركود أو اسم مادة...", dense=True, expand=True)

        def _qi_run(_=None):
            query = (qi_field.value or "").strip()
            if not query:
                qi_result.controls = []
            else:
                try:
                    item = ctx.items.find_by_barcode(query)
                    if item is None:
                        found = ctx.items.list(search=query, limit=1)
                        item = found[0] if found else None
                    if item is None:
                        qi_result.controls = [ft.Text("لا يوجد منتج مطابق", size=12, color=Colors.DANGER_DARK)]
                    else:
                        qty = float(item.get("quantity") or 0)
                        unit = str(item.get("unit_name") or "").strip()
                        qty_text = f"{qty:g}" + (f" {unit}" if unit else "")
                        is_stock = str(item.get("item_type") or "مخزون") == "مخزون"
                        low = is_stock and qty < 5
                        qi_result.controls = [
                            detail_table(
                                [
                                    GridColumn("name", "المادة", width=190),
                                    GridColumn("qty", "الكمية", width=90, align="end", kind="number"),
                                    GridColumn("sell", "سعر البيع", width=110, align="end", kind="money"),
                                    GridColumn("buy", "سعر الشراء", width=110, align="end", kind="money"),
                                    GridColumn("barcode", "الباركود", width=150),
                                ],
                                [
                                    {
                                        "name": item.get("name") or "—",
                                        "qty": ("منخفض" if low else qty_text) if is_stock else "خدمة",
                                        "sell": _private(item.get("selling_price")),
                                        "buy": _private(item.get("purchase_price")),
                                        "barcode": str(item.get("barcode") or "—"),
                                    }
                                ],
                                height=110,
                            )
                        ]
                except Exception as exc:
                    qi_result.controls = [ft.Text(str(exc), size=12, color=Colors.DANGER_DARK)]
            try:
                qi_result.update()
            except Exception:
                try:
                    page.update()
                except Exception:
                    pass

        qi_field.on_submit = _qi_run
        quick_inquiry = ft.Container(
            ft.Column(
                [
                    ft.Row(
                        [
                            ft.Container(
                                ft.Icon(ft.Icons.SEARCH, size=15, color=Colors.WHITE),
                                width=30, height=30, alignment=ft.alignment.center,
                                bgcolor=Colors.PRIMARY, gradient=brand_gradient(), border_radius=9,
                            ),
                            ft.Text("الاستعلام السريع عن مادة", size=12.5, weight=ft.FontWeight.W_700),
                        ],
                        spacing=8,
                    ),
                    ft.Row(
                        [qi_field, ft.FilledButton("استعلام", icon=ft.Icons.SEARCH, on_click=_qi_run)],
                        spacing=8,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    qi_result,
                ],
                spacing=8,
            ),
            bgcolor=Colors.WHITE,
            gradient=surface_gradient(),
            border=ft.border.all(1, Colors.BORDER),
            border_radius=14,
            padding=14,
            shadow=Shadow.SM,
        )

        # ---- right info panel (company + day/overall movement + summary) ----
        metrics_box = ft.Column(spacing=8)
        scope = {"v": "today"}
        try:
            _home_boxes = ctx.cashboxes.list_boxes(include_inactive=False)
        except Exception:
            _home_boxes = []
        # Default the movement panel to the default cash box (not "all").
        _default_home_box = next(
            (int(b["id"]) for b in _home_boxes if b.get("is_default")),
            (int(_home_boxes[0]["id"]) if _home_boxes else None),
        )
        box_state = {"v": _default_home_box}

        def _refresh_metrics():
            try:
                if scope["v"] == "today":
                    today = _date.today().isoformat()
                    # Historical per-movement rates: the received/paid/net
                    # totals no longer change when the global rate changes.
                    mv = ctx.reports.cash_movement_display(
                        date_from=today, date_to=today, cashbox_id=box_state["v"]
                    )
                else:
                    mv = ctx.reports.cash_movement_display(cashbox_id=box_state["v"])
                rows = [
                    ("المقبوض", mv.get("receipts"), "success", ft.Icons.SOUTH_WEST_ROUNDED),
                    ("المدفوع", mv.get("payments"), "due", ft.Icons.NORTH_EAST_ROUNDED),
                    ("الصافي", mv.get("net_movement"), "auto", ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED),
                ]
            except Exception:
                rows = [
                    ("المقبوض", 0, "success", ft.Icons.SOUTH_WEST_ROUNDED),
                    ("المدفوع", 0, "due", ft.Icons.NORTH_EAST_ROUNDED),
                    ("الصافي", 0, "auto", ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED),
                ]
            controls = []
            for label, value, role, icon in rows:
                if role == "auto":
                    try:
                        role = "success" if float(value or 0) >= 0 else "due"
                    except (TypeError, ValueError):
                        role = "primary"
                # Only the number sits inside the coloured box; the label stays
                # outside it.
                controls.append(
                    ft.Row(
                        [
                            ft.Text(label, size=11, weight=ft.FontWeight.W_600, color=Colors.TEXT_SECONDARY),
                            ft.Container(expand=True),
                            amount_chip(_display_money(value), role=role, icon=icon, size=16),
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    )
                )
            metrics_box.controls = controls
            try:
                metrics_box.update()
            except Exception:
                pass

        scope_toggle = SegmentedToggle(
            options=[SegmentOption("today", "حركة اليوم"), SegmentOption("all", "الحركة العامة")],
            value="today",
        )

        def _scope_change(_):
            scope["v"] = scope_toggle.value or "today"
            _refresh_metrics()

        scope_toggle.on_change = _scope_change

        from nano_offline.components import SearchSelect

        def _box_change(_e=None):
            raw = box_dd.value
            box_state["v"] = int(raw) if raw and raw != "all" else None
            _refresh_metrics()

        box_dd = SearchSelect(
            label="الصندوق",
            choices=[("all", "كل الصناديق")]
            + [(str(b["id"]), b["name"]) for b in _home_boxes],
            value=str(_default_home_box) if _default_home_box is not None else "all",
            allow_clear=False, dropdown=True, on_change=_box_change,
        )
        _refresh_metrics()

        currency_toggle = SegmentedToggle(
            options=[
                SegmentOption(_currency.DISPLAY_CURRENCY_SYP, "ل.س"),
                SegmentOption(_currency.DISPLAY_CURRENCY_USD, "$"),
            ],
            value=_currency.get_display_currency(ctx.settings),
        )

        def _currency_change(_):
            try:
                code = currency_toggle.value or _currency.DEFAULT_DISPLAY_CURRENCY
                _currency.set_display_currency(ctx.settings, code)
            except Exception:
                pass
            # Rebuild the current home surface immediately (same as the status
            # bar's currency popover) so every amount switches currency without
            # needing an app restart. Fall back to refreshing just the metrics.
            try:
                navigate(selected_key["value"])
            except Exception:
                _refresh_metrics()
                _qi_run()

        currency_toggle.on_change = _currency_change

        rate_field = ft.TextField(
            value=f"{_currency.get_exchange_rate(ctx.settings):.0f}",
            dense=True,
            width=110,
            text_align=ft.TextAlign.CENTER,
            keyboard_type=ft.KeyboardType.NUMBER,
            hint_text="سعر الصرف",
        )

        def _save_rate(_=None):
            raw = (rate_field.value or "").replace(",", "").strip()
            try:
                value = float(raw)
            except ValueError:
                value = 0
            if value <= 0:
                notify("سعر الصرف يجب أن يكون رقمًا أكبر من صفر", kind="error")
                return
            try:
                _currency.set_exchange_rate(ctx.settings, value)
            except Exception:
                try:
                    ctx.settings.set(_currency.EXCHANGE_RATE_KEY, str(value))
                except Exception:
                    pass
            notify("تم تحديث سعر الصرف", kind="success")
            try:
                navigate(selected_key["value"])
            except Exception:
                _refresh_metrics()
                _qi_run()

        rate_row = ft.Row(
            [
                ft.Text("سعر الصرف", size=11, color=Colors.TEXT_SECONDARY),
                rate_field,
                ft.IconButton(icon=ft.Icons.CHECK, tooltip="تحديث سعر الصرف", on_click=_save_rate),
            ],
            spacing=6,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )

        try:
            company_name = str(ctx.settings.get("company_name", "") or "").strip() or branding.APP_NAME_AR
        except Exception:
            company_name = branding.APP_NAME_AR

        # ---- "الشركة" card (middle): logo + name
        try:
            _logo = str(ctx.settings.get("company_logo") or "").strip()
        except Exception:
            _logo = ""
        hero_logo = (
            ft.Image(src_base64=_logo.split(",", 1)[1], width=112, height=112, fit=ft.ImageFit.CONTAIN)
            if _logo and "," in _logo
            else ft.Image(src="icon.png", width=112, height=112, fit=ft.ImageFit.CONTAIN)
        )
        company_card = ft.Container(
            ft.Column(
                [
                    ft.Container(
                        hero_logo,
                        width=136,
                        height=136,
                        alignment=ft.alignment.center,
                        bgcolor=Colors.WHITE,
                        border_radius=28,
                        border=ft.border.all(1, Colors.BORDER),
                        shadow=Shadow.SM,
                    ),
                    ft.Text(company_name, size=18, weight=ft.FontWeight.BOLD, color=Colors.TEXT_PRIMARY, text_align=ft.TextAlign.CENTER),
                    ft.Container(
                        ft.Row(
                            [
                                ft.Icon(ft.Icons.POINT_OF_SALE_OUTLINED, size=14, color=Colors.PRIMARY),
                                ft.Text(branding.APP_TAGLINE, size=10, color=Colors.PRIMARY_DARK, text_align=ft.TextAlign.CENTER),
                            ],
                            spacing=6,
                            tight=True,
                            alignment=ft.MainAxisAlignment.CENTER,
                        ),
                        padding=ft.padding.symmetric(horizontal=10, vertical=6),
                        bgcolor=Colors.PRIMARY_BG,
                        border_radius=20,
                    ),
                ],
                spacing=8,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            bgcolor=Colors.WHITE,
            gradient=surface_gradient(),
            border=ft.border.all(1, Colors.BORDER),
            border_radius=16,
            padding=16,
            shadow=Shadow.SM,
        )

        # ---- "صندوق الحركات" (right): scope + currency + rate + movement
        movements_panel = ft.Container(
            ft.Column(
                [
                    ft.Row(
                        [
                            ft.Container(
                                ft.Icon(ft.Icons.ACCOUNT_BALANCE_WALLET_OUTLINED, size=15, color=Colors.WHITE),
                                width=30, height=30, alignment=ft.alignment.center,
                                bgcolor=Colors.PRIMARY, gradient=brand_gradient(), border_radius=9,
                            ),
                            ft.Text(company_name, size=13, weight=ft.FontWeight.W_700),
                        ],
                        spacing=8,
                    ),
                    scope_toggle,
                    box_dd,
                    ft.Text("العملة المعروضة", size=11, color=Colors.TEXT_SECONDARY),
                    currency_toggle,
                    rate_row,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    metrics_box,
                    ft.TextButton(
                        "استعراض التفاصيل",
                        icon=ft.Icons.QUERY_STATS_OUTLINED,
                        on_click=lambda _: navigate("reports"),
                    ),
                ],
                spacing=10,
            ),
            bgcolor=Colors.WHITE,
            gradient=surface_gradient(),
            border=ft.border.all(1, Colors.BORDER),
            border_radius=14,
            padding=14,
            shadow=Shadow.SM,
        )

        # ---- "الاختصارات" (left): 6 shortcut cards (3x2) + quick inquiry
        shortcuts_col = ft.Column(
            [
                ft.ResponsiveRow(tiles, spacing=12, run_spacing=12),
                quick_inquiry,
                dashboard_center.day_close_card(),
                ft.Text(
                    "اختصارات سريعة لأهم العمليات في متجرك.",
                    size=11,
                    color=Colors.TEXT_SECONDARY,
                ),
            ],
            spacing=16,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )

        if mobile:
            content.content = ft.ListView([shortcuts_col, movements_panel, company_card], spacing=14, expand=True)
            return
        content.content = ft.Container(
            ft.Row(
                [
                    ft.Container(movements_panel, width=300),
                    ft.Container(company_card, width=340),
                    ft.Container(shortcuts_col, expand=True),
                ],
                spacing=14,
                vertical_alignment=ft.CrossAxisAlignment.START,
            ),
            padding=ft.padding.only(top=6, bottom=6),
            expand=True,
        )

    def _scene_enabled() -> bool:
        # The smart-store scene is opt-in; the flat units board is the
        # default home again.
        try:
            return str(ctx.settings.get("ui.home_scene", "0")).strip().lower() in {"1", "true", "on", "yes"}
        except Exception:
            return False

    def _reduce_motion() -> bool:
        try:
            return str(ctx.settings.get("ui.reduce_motion", "0")).strip().lower() in {"1", "true", "on", "yes"}
        except Exception:
            return False

    def _render_scene_home() -> None:
        from nano_offline.components.store_scene import render_store_scene
        from nano_offline.core import currency as _currency
        from nano_offline.core import privacy as _privacy

        def _fmt(value) -> str:
            try:
                return _privacy.money_ctx(float(value or 0), ctx)
            except Exception:
                try:
                    return _currency.format_amount(float(value or 0), ctx.settings)
                except Exception:
                    return "—"

        def _on_select(key: str) -> None:
            if key == "pos":
                open_pos()
            elif key == "purchase":
                navigate("purchases")
            else:
                navigate(key)

        def _on_action(action_id: str) -> None:
            if action_id == "new_sale":
                open_table_invoice("sale")
            elif action_id == "last_sales":
                navigate("sales")
            elif action_id == "stocktake":
                navigate("stocktake")
            elif action_id == "new_purchase":
                open_table_invoice("purchase")
            elif action_id == "open_suppliers":
                navigate("suppliers")
            elif action_id == "receipt":
                open_receipt()
            elif action_id == "payment":
                open_supplier_payment()
            elif action_id == "statement":
                open_statement("customer")

        surface = render_store_scene(
            page,
            ctx,
            fmt=_fmt,
            on_select=_on_select,
            on_action=_on_action,
            can=session.can,
            reduce_motion=_reduce_motion(),
            open_command_palette=open_command_palette,
        )
        set_header("الرئيسية الذكية", "متجرك في مشهد تفاعلي — اختر منطقة للبدء")
        content.content = surface
        try:
            page.update()
        except Exception:
            pass

    def show_home() -> None:
        if _scene_enabled():
            try:
                _render_scene_home()
                return
            except Exception:
                import logging

                logging.getLogger("nano.home").warning("store scene failed; using flat board", exc_info=True)
        _render_module_board()

    actions["dashboard"] = show_home
    selected_key = {"value": "dashboard"}
    sidebar_buttons: dict[str, ft.Container] = {}

    # ---------------- central Router (v0.18: real back-stack) ----------------
    # The old shell re-rendered sections from a hand-rolled navigate()
    # closure with no history at all, so the Android back button could only
    # ever "jump to dashboard" (see the old prevent_close workaround). All
    # navigation now flows through nano_offline.core.router.Router: tab taps
    # (reset) make the destination the new root, in-app transitions push,
    # and hardware back pops the stack properly. Router itself is pure
    # Python (no flet import) and unit-tested under tests/unit/test_router.py;
    # the render callback below keeps the exact cross-fade + header + badge
    # behavior the old navigate() had.
    from nano_offline.core.router import Router

    def refresh_navigation_state() -> None:
        current = selected_key["value"]
        for key, button in sidebar_buttons.items():
            active = key == current
            button.bgcolor = Colors.PRIMARY_BG if active else None
            button.border = ft.border.all(1, Colors.PRIMARY_BORDER) if active else None
            row = button.content
            if isinstance(row, ft.Row):
                for ctrl in row.controls:
                    if isinstance(ctrl, ft.Icon):
                        ctrl.color = Colors.PRIMARY if active else Colors.TEXT_SECONDARY
                    elif isinstance(ctrl, ft.Text):
                        ctrl.color = Colors.PRIMARY if active else Colors.TEXT_MUTED_DARK
        try:
            if current == "dashboard":
                # The home is the base interface: no tab, no command strip.
                command_bar.set_active(None)
                command_bar.set_actions([])
            else:
                command_bar.open_tab(current)
                command_bar.set_active(current)
                command_bar.set_actions(_section_actions(current))
        except NameError:
            # command_bar / _section_actions are defined later in build_shell;
            # this method is only ever *called* after they exist, but guard the
            # definition-order edge just in case.
            pass

    # NOTE: adapt_navigation / _pos_fullscreen are defined further below,
    # next to the voice-session block they depend on. They are only *called*
    # from render_route / pos_chrome_restore closures, i.e. at click time,
    # once the whole shell (including them) exists.

    route_coordinator = ShellRouteCoordinator(
        active_key=lambda key: selected_key.__setitem__("value", key),
        keyboard_handler=lambda: _shell_key,
        set_header=set_header,
        refresh_navigation=refresh_navigation_state,
        notify=notify,
        refresh_badge=notification_center.refresh_badge,
    )

    def render_sale(_=None) -> None:
        invoice_center.show_editor(None, "sale")

    def render_purchase(_=None) -> None:
        invoice_center.show_editor(None, "purchase")

    def pos_chrome_restore(_key: str = "", _kwargs: dict | None = None) -> None:
        # Registered as the POS route's on_leave: any way out of fullscreen
        # POS (tab tap, hardware back, POS's own exit button) restores the
        # shell chrome exactly once, before the next screen renders.
        _pos_fullscreen["value"] = False
        _pos_fullscreen["window_fs"] = False
        _set_os_fullscreen(False)
        # POS writes sales; invalidate the section tab caches on the way out.
        try:
            page._nano_data_version = int(getattr(page, "_nano_data_version", 0)) + 1
        except Exception:
            pass
        # POS is a transient surface: drop its document tab on the way out.
        try:
            command_bar.close_tab("pos", silent=True)
        except Exception:
            pass
        try:
            command_bar.set_actions([])
        except Exception:
            pass
        try:
            if voice_session is not None:
                voice_header_slot.visible = True
        except Exception:
            pass
        adapt_navigation()

    # ---------------- tab surface cache (fast tab switching) ----------------
    # Re-building a whole section's control tree on every tab tap is what made
    # navigation feel heavy. We snapshot the last surface each section showed
    # and restore it instantly on return -- invalidated whenever a sheet/dialog
    # closes or POS is left (i.e. whenever data may have changed). Toggle with
    # the ``ui.tab_cache`` setting (default on).
    section_keys = set(page_meta)
    # Sales/Purchases (and the legacy combined invoices fallback) pin the list
    # to one type via a render argument, so they must never be served from the
    # surface cache with a stale mode -- always rebuild them on entry.
    uncached_sections = {"sales", "purchases", "invoices"}
    tab_cache: dict[str, tuple] = {}

    def _tab_cache_enabled() -> bool:
        try:
            return str(ctx.settings.get("ui.tab_cache", "1")).strip().lower() not in {"0", "false", "off", "no"}
        except Exception:
            return True

    def _data_version() -> int:
        try:
            return int(getattr(page, "_nano_data_version", 0))
        except Exception:
            return 0

    def _snapshot_current_section() -> None:
        """Cache the currently-shown section surface before leaving it via a
        non-router path (an invoice editor tab). Mirrors render_route's snapshot
        so returning to that section restores it and never caches the editor
        under a section key."""
        if not _tab_cache_enabled():
            return
        prev = selected_key["value"]
        if prev in section_keys and prev not in uncached_sections and content.content is not None:
            try:
                tab_cache[prev] = (
                    content.content,
                    _data_version(),
                    list(context_actions_cache.get(prev) or []),
                    header_title.value,
                    header_subtitle.value,
                    getattr(page, "on_keyboard_event", None),
                )
            except Exception:
                pass

    def render_route(key: str, kwargs: dict) -> None:
        # Persist the live invoice-editor draft before leaving it for another
        # surface (so returning to its tab shows the same lines).
        try:
            if _find_editor_tab(key) is None:
                _capture_current_editor()
                _active_editor["key"] = None
        except Exception:
            pass
        enabled = _tab_cache_enabled()
        prev = selected_key["value"]
        if enabled and prev in section_keys and prev != key and prev not in uncached_sections and content.content is not None:
            # Snapshot the surface plus the chrome the view published (header +
            # contextual ribbon actions), since a cache hit skips rendering.
            tab_cache[prev] = (
                content.content,
                _data_version(),
                list(context_actions_cache.get(prev) or []),
                header_title.value,
                header_subtitle.value,
                getattr(page, "on_keyboard_event", None),
            )
        if enabled and key in section_keys and key not in uncached_sections and not kwargs:
            hit = tab_cache.get(key)
            if hit is not None and hit[1] == _data_version():
                content.content = hit[0]
                route_coordinator.render(router, page, content, key, kwargs, skip_render=True)
                # A cache hit skips the view's render(), so a DataGrid inside the
                # restored surface never re-runs attach(). Restore the keyboard
                # handler captured with the snapshot so grid navigation (arrows,
                # Enter, shortcuts) keeps working after returning to the screen.
                saved_handler = hit[5] if len(hit) > 5 else None
                if saved_handler is not None:
                    page.on_keyboard_event = saved_handler
                try:
                    if key == "dashboard":
                        # Home is the base surface: no tab, no command strip.
                        header_title.value, header_subtitle.value = hit[3], hit[4]
                        command_bar.set_active(None)
                        command_bar.set_actions([])
                    else:
                        header_title.value, header_subtitle.value = hit[3], hit[4]
                        command_bar.set_actions(hit[2] if hit[2] else _section_actions(key))
                except NameError:
                    pass
                return
        route_coordinator.render(router, page, content, key, kwargs)

    router = Router(
        home="dashboard",
        render=render_route,
        can_render=lambda route: session.can(route.permission or route.key),
        on_denied=route_coordinator.on_denied,
    )
    register_shell_routes(
        router,
        page_meta=page_meta,
        actions=actions,
        icon_map=icon_map,
        pos_render=pos_center.show_center,
        sale_render=render_sale,
        purchase_render=render_purchase,
        stocktake_render=stocktake_center.show_center,
        pos_on_leave=pos_chrome_restore,
    )
    # Legacy combined "invoices" route kept for internal links (dashboard
    # "الفواتير" / notifications / purchase-draft flows) without showing a
    # third tab: the dedicated Sales and Purchases screens are the tabs now.
    router.register(
        "invoices",
        label="الفواتير",
        subtitle="المبيعات والمشتريات وحالات السداد",
        permission="invoices",
        render=lambda: invoice_center.show_center(initial_type=None, locked=True),
    )

    shell_navigation = ShellNavigation(
        router,
        set(actions),
        open_notifications=notification_center.open_panel,
        on_notification_error=lambda exc: notify(str(exc), kind="error"),
    )
    navigate = shell_navigation.navigate

    # Thin wrappers kept for the existing call-sites (sidebar buttons, the
    # ribbon actions, dashboard quick actions). All of them delegate to the
    # Router instead of re-implementing the opacity/header dance themselves.
    def open_pos(_=None) -> None:
        navigate("pos")

    def open_sale(_=None) -> None:
        navigate("sale")

    def open_purchase(_=None) -> None:
        navigate("purchase")

    def _pos_add_saved(item_id: int) -> None:
        try:
            pos_center._add_item(int(item_id))
        except Exception:
            pass

    def _open_new_item_table(value: str, on_saved, as_name: bool) -> bool:
        """Open the SAME Materials bulk-add table sheet over the current screen
        (POS or an invoice sheet), pre-filled, and report the created item id
        back. Falls back to the compact table sheet, then to navigation."""
        initial = {"name": value} if as_name else {"barcode": value}

        def _wrapped(ids) -> None:
            try:
                if on_saved is not None and ids:
                    on_saved(int(ids[0]))
            except Exception:
                pass

        try:
            if items_center.open_new_item_table(initial_row=initial, on_saved=_wrapped):
                return True
        except Exception:
            pass
        try:
            kwargs = {"name": value} if as_name else {"barcode": value}
            def _notify(text, kind=None, sound_kind=None):
                toast(page, text, kind=kind, sound_kind=sound_kind)
            open_new_item_sheet(page, ctx, notify=_notify, on_saved=_wrapped, **kwargs)
            return True
        except Exception:
            return False

    def open_items_for_new(barcode_code: str) -> None:
        # Open the shared add-item TABLE sheet over the current screen (POS)
        # with the scanned barcode pre-filled, instead of navigating away to
        # the Materials wizard. On save the new item drops straight into POS.
        _open_new_item_table((barcode_code or "").strip(), _pos_add_saved, False)

    # Invoice editor tabs: when ui.invoice_editor_mode == "tabs" the table
    # invoice editor opens as a full document tab (like the Materials screen)
    # instead of a bottom sheet. Each invoice gets its own tab; editing an
    # already-open invoice reuses its tab. Only one editor is live at a time
    # (the grid owns the page keyboard handler), so activating a tab rebuilds
    # its editor page from the persisted draft.
    invoice_editor_tabs: list[dict] = []
    _invoice_tab_seq = {"n": 0}
    _active_editor = {"key": None}

    def _invoice_editor_mode() -> str:
        try:
            return str(ctx.settings.get("ui.invoice_editor_mode", "sheet")).strip().lower()
        except Exception:
            return "sheet"

    def _invoice_tab_title(kind: str, invoice_id=None) -> str:
        kind_label = "شراء" if kind == "purchase" else "بيع"
        return f"فاتورة {kind_label} جديدة" if not invoice_id else f"فاتورة {kind_label} #{invoice_id}"

    def _find_editor_tab(key: str):
        return next((t for t in invoice_editor_tabs if t["key"] == key), None)

    def _capture_current_editor() -> None:
        """Persist the live editor draft into its tab before leaving it."""
        key = _active_editor["key"]
        if not key:
            return
        tab = _find_editor_tab(key)
        if tab is None:
            return
        capture = getattr(invoice_center, "capture_invoice_state", None)
        if callable(capture):
            try:
                tab["draft"] = capture()
            except Exception:
                pass

    def _render_invoice_editor(tab: dict) -> None:
        _active_editor["key"] = tab["key"]
        # Declare the editor tab as the current context so the shell's section
        # identity, header and contextual ribbon follow it (otherwise the
        # previous section's actions stayed drawn under/inside the tab).
        try:
            selected_key["value"] = tab["key"]
            command_bar.set_actions([])
            command_bar.set_active(tab["key"])
        except Exception:
            pass
        try:
            set_header(_invoice_tab_title(tab.get("type"), tab.get("id")), "محرّر فاتورة")
        except Exception:
            pass
        invoice_center.show_table_invoice_page(
            tab.get("type"), tab.get("id"),
            page_close=lambda: _finalize_close_editor(tab["key"]),
            page_title=lambda label: (
                command_bar.set_tab_label(tab["key"], label),
                set_header(label, "محرّر فاتورة"),
            ),
            initial_draft=tab.get("draft"),
        )

    def _activate_invoice_editor(key: str) -> None:
        if _active_editor["key"] != key:
            _capture_current_editor()
            _snapshot_current_section()
        tab = _find_editor_tab(key)
        if tab is None:
            navigate("dashboard")
            return
        _render_invoice_editor(tab)

    def _open_invoice_editor_tab(kind: str, invoice_id=None) -> None:
        _capture_current_editor()
        _snapshot_current_section()
        icon = icon_map["purchases"] if kind == "purchase" else icon_map["sales"]
        if invoice_id is not None:
            key = f"inv_{int(invoice_id)}"
            tab = _find_editor_tab(key)
            if tab is None:
                tab = {"key": key, "type": kind, "id": int(invoice_id)}
                invoice_editor_tabs.append(tab)
                command_bar.register_title(key, _invoice_tab_title(kind, invoice_id), icon)
        else:
            _invoice_tab_seq["n"] += 1
            key = f"inv_new_{_invoice_tab_seq['n']}"
            tab = {"key": key, "type": kind, "id": None}
            invoice_editor_tabs.append(tab)
            command_bar.register_title(key, _invoice_tab_title(kind, None), icon)
        command_bar.open_tab(key)
        _render_invoice_editor(tab)

    def _finalize_close_editor(key: str) -> None:
        was_active = _active_editor["key"] == key or selected_key["value"] == key
        invoice_editor_tabs[:] = [t for t in invoice_editor_tabs if t["key"] != key]
        if _active_editor["key"] == key:
            _active_editor["key"] = None
        try:
            command_bar.close_tab(key, silent=True)
        except Exception:
            pass
        if not was_active:
            return
        if not invoice_editor_tabs:
            try:
                navigate("dashboard")
            except Exception:
                pass
        else:
            _activate_invoice_editor(invoice_editor_tabs[-1]["key"])

    def _close_invoice_editor(key: str) -> None:
        # Route through the editor's guarded close (unsaved-lines confirm) when
        # this is the live editor; otherwise just remove the tab.
        request = getattr(invoice_center, "request_invoice_close", None)
        if _active_editor["key"] == key and callable(request):
            try:
                request()
                return
            except Exception:
                pass
        _finalize_close_editor(key)

    def open_table_invoice(kind: str) -> None:
        if _invoice_editor_mode() == "tabs":
            _open_invoice_editor_tab(kind)
            return
        # Sheet mode: open the single-table invoice sheet directly, WITHOUT
        # navigating to the invoices screen -- so no document tab is created
        # and the user stays on the current screen after closing the sheet.
        invoice_center.show_table_invoice_sheet(kind)

    # ---------------- desktop ribbon (replaces the old sidebar) ----------------
    def _section_actions(key: str) -> list[RibbonAction]:
        """Default contextual ribbon actions per section.

        A view may override these by calling ``set_context_actions`` while it
        renders (the items screen does, to expose its own editor). These are
        the shell-level fallbacks for every other section.
        """
        # New invoices are created from the sales/purchases menus and the
        # sidebar; the invoices ribbon no longer offers the buy/sell buttons or
        # the invoice-verify button (verify moved to the materials screen).
        invoice_actions: list[RibbonAction] = []
        if key == "dashboard":
            # POS is a dashboard-first surface: keep its ribbon entry only
            # here, not on the invoices screen where it duplicated the
            # sidebar shortcut and crowded the invoice actions.
            return [
                RibbonAction("pos", "نقطة البيع", ft.Icons.POINT_OF_SALE, on_click=lambda _=None: open_pos()),
            ] + invoice_actions
        if key in ("invoices", "sales", "purchases", "sale", "purchase", "pos"):
            return invoice_actions
        if key == "finance":
            return [
                RibbonAction("receipt", "سند قبض", ft.Icons.PAYMENTS_OUTLINED, on_click=lambda _=None: open_receipt()),
                RibbonAction("payment", "سند صرف", ft.Icons.REQUEST_QUOTE_OUTLINED, on_click=lambda _=None: open_supplier_payment()),
            ]
        return []

    session_for_bar = session

    def _menu_items_for(key: str):
        """Flatten a section's contextual actions into dropdown entries."""
        rows: list = []
        for action in _section_actions(key):
            if action.items:
                rows.extend(action.items)
            else:
                rows.append((action.label, action.icon, action.on_click))
        return rows

    def _menus() -> list:
        """Curated top menu bar (the home is not a menu; invoices -> sales/purchases).

        Each menu renders as a large dropdown: a section header per group,
        dividers (``None``) and tall icon+label rows.
        """
        out: list = []
        if session.can("items"):
            out.append(RibbonMenu("items", "المواد", icon_map["items"], [
                RibbonGroup("المخزون", ft.Icons.INVENTORY_2_OUTLINED, [
                    ("قائمة المواد", icon_map["items"], lambda: navigate("items")),
                    ("جرد المخزون", ft.Icons.FACT_CHECK_OUTLINED, lambda: navigate("stocktake")),
                ]),
            ]))
        if session.can("customers"):
            out.append(RibbonMenu("customers", "العملاء", icon_map["customers"], [
                "السجل",
                ("قائمة العملاء", icon_map["customers"], lambda: navigate("customers")),
                "الحسابات",
                ("كشوف الحسابات", ft.Icons.DESCRIPTION_OUTLINED, lambda: open_statement("customer")),
                ("سند قبض", ft.Icons.PAYMENTS_OUTLINED, lambda: open_receipt()),
            ]))
        if session.can("suppliers"):
            out.append(RibbonMenu("suppliers", "الموردين", icon_map["suppliers"], [
                "السجل",
                ("قائمة الموردين", icon_map["suppliers"], lambda: navigate("suppliers")),
                "الحسابات",
                ("كشوف الحسابات", ft.Icons.DESCRIPTION_OUTLINED, lambda: open_statement("supplier")),
                ("سند صرف", ft.Icons.REQUEST_QUOTE_OUTLINED, lambda: open_supplier_payment()),
            ]))
        if session.can("invoices_purchases"):
            out.append(RibbonMenu("purchases", "المشتريات", ft.Icons.ADD_SHOPPING_CART, [
                "المشتريات",
                ("فتح المشتريات", ft.Icons.RECEIPT_LONG_OUTLINED, lambda: navigate("purchases")),
                ("فاتورة مشتريات جديدة", ft.Icons.ADD_SHOPPING_CART, lambda: open_table_invoice("purchase")),
                "السداد",
                ("سند صرف", ft.Icons.REQUEST_QUOTE_OUTLINED, lambda: open_supplier_payment()),
            ]))
        if session.can("invoices_sales"):
            out.append(RibbonMenu("sales", "المبيعات", ft.Icons.SHOPPING_CART_CHECKOUT, [
                "المبيعات",
                ("فتح المبيعات", ft.Icons.RECEIPT_LONG_OUTLINED, lambda: navigate("sales")),
                ("فاتورة مبيعات جديدة", ft.Icons.SHOPPING_CART_CHECKOUT, lambda: open_table_invoice("sale")),
                "التحصيل",
                ("سند قبض", ft.Icons.PAYMENTS_OUTLINED, lambda: open_receipt()),
            ]))
        if session.can("finance"):
            out.append(RibbonMenu("finance", "المالية", icon_map["finance"], [
                RibbonGroup("عام", ft.Icons.ACCOUNT_BALANCE_OUTLINED, [
                    ("فتح المالية", icon_map["finance"], lambda: navigate("finance")),
                    ("دفتر اليومية", ft.Icons.MENU_BOOK_OUTLINED, lambda: navigate("finance")),
                ]),
                RibbonGroup("السندات", ft.Icons.RECEIPT_LONG_OUTLINED, [
                    ("سند قبض", ft.Icons.PAYMENTS_OUTLINED, lambda: open_receipt()),
                    ("سند دفع", ft.Icons.REQUEST_QUOTE_OUTLINED, lambda: open_supplier_payment()),
                ]),
                RibbonGroup("الحسابات", ft.Icons.DESCRIPTION_OUTLINED, [
                    ("كشوف العملاء", ft.Icons.PEOPLE_ALT_OUTLINED, lambda: open_statement("customer")),
                    ("كشوف الموردين", ft.Icons.LOCAL_SHIPPING_OUTLINED, lambda: open_statement("supplier")),
                ]),
            ]))
        if session.can("cashboxes"):
            out.append(RibbonMenu("cashboxes", "الصناديق", icon_map["cashboxes"], [
                ("الصناديق", icon_map["cashboxes"], lambda: navigate("cashboxes")),
                "النقد",
                ("تحويل نقدي", ft.Icons.SWAP_HORIZ_ROUNDED, lambda: navigate("cashboxes")),
            ]))
        if session.can("reports"):
            out.append(RibbonMenu("reports", "التقارير", icon_map["reports"], [
                (label, icon, (lambda k=key: open_report_tab(k)))
                for key, label, icon in REPORT_TABS
            ]))
        if session.can("admin") or session.can("security"):
            can_users = session.can("admin_users")
            can_backup = session.can("admin_backup")
            _admin_meta = {key: (label, icon) for key, label, icon in ADMIN_TABS}

            def _admin_item(key, fallback_icon=None):
                label, icon = _admin_meta.get(key, (key, fallback_icon))
                return (label, icon, (lambda k=key: open_admin_section(k)))

            general = [_admin_item("appearance"), _admin_item("branding"), _admin_item("updates")]
            if session.can("security"):
                general.append(("الأمان والدخول", icon_map["security"], lambda: navigate("security")))
            operations = [
                _admin_item("invoice"), _admin_item("pos"), _admin_item("restaurant"),
                _admin_item("stocktake"), _admin_item("crisis"), _admin_item("lan"), _admin_item("server"),
            ]
            system: list = []
            if can_users:
                system.append(_admin_item("users"))
            if can_backup:
                system.append(_admin_item("backup"))
            system += [
                _admin_item("license"), _admin_item("barcode"), _admin_item("sound"),
                _admin_item("notifications"), _admin_item("voice"),
                _admin_item("reports"), _admin_item("audit"),
            ]
            out.append(RibbonMenu("admin", "الإدارة", icon_map["admin"], [
                ("فتح الإدارة", icon_map["admin"], lambda: navigate("admin")),
                RibbonGroup("عام", ft.Icons.TUNE_ROUNDED, general),
                RibbonGroup("العمليات", ft.Icons.APPS_ROUNDED, operations),
                RibbonGroup("النظام", ft.Icons.SETTINGS_SUGGEST_OUTLINED, system),
            ]))
        return out

    titles = {k: (label_map[k], icon_map[k]) for k in allowed_keys if k != "dashboard"}
    titles.update({
        "pos": ("نقطة البيع", ft.Icons.POINT_OF_SALE),
        "sale": ("فاتورة مبيعات", ft.Icons.SHOPPING_CART_CHECKOUT),
        "purchase": ("فاتورة مشتريات", ft.Icons.ADD_SHOPPING_CART),
        "stocktake": ("الجرد", ft.Icons.FACT_CHECK_OUTLINED),
    })

    command_bar = CommandBar(
        page=page,
        menus=_menus(),
        titles=titles,
        on_open=lambda k: (_activate_invoice_editor(k) if _find_editor_tab(k) is not None else navigate(k)),
        on_close=lambda k: (_close_invoice_editor(k) if _find_editor_tab(k) is not None else navigate("dashboard")),
        on_request_close=lambda k: (_close_invoice_editor(k) if _find_editor_tab(k) is not None else command_bar.close_tab(k)),
        user_name=session_for_bar.full_name or session_for_bar.username,
        user_sub=session_for_bar.username,
        on_logout=lambda: on_logout(),
        on_search=None,
        extra=[voice_header_slot, bell_button],
    )
    command_bar.visible = False

    # The window's close (X) button closes the app normally -- the Android
    # hardware-back interception (prevent_close + os._exit) is gone with the
    # mobile shell. In-app navigation uses the Router directly.

    def nav_button(key: str, label: str, icon, on_click):
        icon_ctrl = ft.Icon(icon, size=21, color=Colors.TEXT_SECONDARY)
        text_ctrl = ft.Text(label, size=13, weight=ft.FontWeight.W_600, color=Colors.TEXT_MUTED_DARK, expand=True)
        box = ft.Container(
            ft.Row([icon_ctrl, text_ctrl, ft.Icon(ft.Icons.CHEVRON_LEFT, size=15, color=Colors.BORDER_STRONG)], spacing=12),
            padding=ft.padding.symmetric(horizontal=14, vertical=12),
            border_radius=14,
            on_click=on_click,
            ink=True,
        )
        if key in actions:
            sidebar_buttons[key] = box
        return box

    sidebar_controls: list[ft.Control] = []
    for key in allowed_keys:
        sidebar_controls.append(nav_button(key, label_map[key], icon_map[key], lambda _, k=key: navigate(k)))
        if key == "items" and session.can("invoices"):
            sidebar_controls.append(nav_button("pos", "نقطة البيع", ft.Icons.POINT_OF_SALE, open_pos))
            sidebar_controls.append(nav_button("sale", "فاتورة بيع", ft.Icons.SHOPPING_CART_CHECKOUT, open_sale))
            sidebar_controls.append(nav_button("purchase", "فاتورة شراء", ft.Icons.ADD_SHOPPING_CART, open_purchase))

    avatar_text = "".join(part[:1] for part in (session.full_name or session.username).split()[:2]).upper() or "N"
    sidebar = ft.Container(
        ft.Column(
            [
                ft.Container(
                    ft.Row(
                        [
                            ft.Image(src="icon.png", width=48, height=48, fit=ft.ImageFit.CONTAIN),
                            ft.Column([ft.Text(branding.APP_BRAND, size=19, weight=ft.FontWeight.BOLD, color=Colors.TEXT_PRIMARY), ft.Text(branding.APP_TAGLINE, size=10, color=Colors.TEXT_SECONDARY)], spacing=1, expand=True),
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    padding=ft.padding.only(left=18, right=18, top=18, bottom=14),
                    border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
                ),
                ft.Container(ft.Column(sidebar_controls, spacing=5, scroll=ft.ScrollMode.AUTO), padding=12, expand=True),
                ft.Container(
                    ft.Row(
                        [
                            ft.Container(ft.Text(avatar_text, color=Colors.WHITE, weight=ft.FontWeight.BOLD), width=40, height=40, alignment=ft.alignment.center, bgcolor=Colors.PRIMARY, border_radius=14),
                            ft.Column([ft.Text(session.full_name, size=12, weight=ft.FontWeight.BOLD), ft.Text(session.username, size=10, color=Colors.TEXT_SECONDARY)], spacing=1, expand=True),
                            ft.IconButton(icon=ft.Icons.LOGOUT, tooltip="تسجيل الخروج", icon_color=Colors.TEXT_SECONDARY, on_click=lambda _: on_logout()),
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    padding=12,
                    border=ft.border.only(top=ft.BorderSide(1, Colors.BORDER)),
                ),
            ],
            spacing=0,
            expand=True,
        ),
        width=280,
        bgcolor=Colors.WHITE,
        border=ft.border.only(left=ft.BorderSide(1, Colors.BORDER)),
        shadow=Shadow.LG,
        visible=False,
    )

    # The desktop ribbon sits above the section header; the old branded
    # sidebar is no longer used -- the ribbon is the one navigation surface.
    def _open_currency_popover(_=None):
        """One unified place to switch display currency and edit the rate.

        Applies through :mod:`core.currency` setters, which notify every
        subscribed surface (status bar, home, lists) so they never drift.
        """
        from nano_offline.components import (
            SegmentedToggle,
            SegmentOption,
            new_form_sheet,
            render_form_sheet,
        )
        from nano_offline.components.text_field import SelectAllTextField
        from nano_offline.core import currency as _currency

        # Same labels/controls as the home «الوحدات» panel so the two currency
        # surfaces read identically.
        toggle = SegmentedToggle(
            options=[
                SegmentOption(_currency.DISPLAY_CURRENCY_SYP, "ل.س"),
                SegmentOption(_currency.DISPLAY_CURRENCY_USD, "$"),
            ],
            value=_currency.get_display_currency(ctx.settings),
        )
        rate_field = SelectAllTextField(
            label="سعر الصرف",
            value=f"{_currency.get_exchange_rate(ctx.settings):.0f}",
            keyboard_type=ft.KeyboardType.NUMBER,
        )

        def _nudge(step):
            def handler(_):
                try:
                    base = float((rate_field.value or "0").replace(",", "") or 0)
                except ValueError:
                    base = 0.0
                rate_field.value = f"{max(0.0, base + step):.0f}"
                try:
                    rate_field.update()
                except Exception:
                    pass
            return handler

        sheet = new_form_sheet()

        def close(_=None):
            page.close(sheet)

        def save(_=None):
            try:
                _currency.set_display_currency(ctx.settings, toggle.value)
                _currency.set_exchange_rate(ctx.settings, rate_field.value)
            except Exception as exc:
                notify(str(exc), kind="error")
                return
            close()
            notify("تم تحديث العملة المعروضة وسعر الصرف", kind="success", sound_kind="save")
            try:
                navigate(selected_key["value"])
            except Exception:
                pass

        render_form_sheet(
            page, sheet,
            title="العملة المعروضة وسعر الصرف",
            fields=[
                ft.Text("تُطبَّق على كل الشاشات والقوائم وحقول الفواتير فورًا.", size=11, color=Colors.TEXT_SECONDARY),
                ft.Text("العملة المعروضة", size=12, weight=ft.FontWeight.W_600),
                toggle,
                rate_field,
                ft.Row(
                    [
                        ft.Text("تعديل سريع:", size=11, color=Colors.TEXT_FAINT),
                        *[
                            ft.Container(
                                ft.Text(label, size=12, weight=ft.FontWeight.W_600, color=Colors.PRIMARY),
                                padding=ft.padding.symmetric(horizontal=12, vertical=7),
                                bgcolor=Colors.PRIMARY_BG, border_radius=Radius.MD,
                                on_click=_nudge(step), ink=True,
                            )
                            for label, step in (("-100", -100), ("+100", 100), ("+500", 500), ("+1000", 1000))
                        ],
                    ],
                    spacing=6, wrap=True,
                ),
            ],
            on_close=close, on_save=save,
            save_label="حفظ", save_icon=ft.Icons.CHECK_ROUNDED,
        )
        page.open(sheet)

    def _status_item(icon, text) -> ft.Control:
        return ft.Row(
            [ft.Icon(icon, size=13, color=Colors.TEXT_SECONDARY), ft.Text(text, size=11, color=Colors.TEXT_SECONDARY)],
            spacing=5,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )

    def _build_status_bar() -> ft.Container:
        from nano_offline.core import currency as _currency
        from nano_offline.services.auth_service import ROLE_LABELS as _ROLE_LABELS
        from nano_offline.version import APP_VERSION as _APP_VERSION

        weekdays = {0: "الاثنين", 1: "الثلاثاء", 2: "الأربعاء", 3: "الخميس", 4: "الجمعة", 5: "السبت", 6: "الأحد"}
        now = datetime.now()
        date_text = f"{weekdays.get(now.weekday(), '')} {now:%Y-%m-%d}"
        currency_rate_text = ft.Text("", size=11, color=Colors.TEXT_SECONDARY)

        def _refresh_currency_status() -> None:
            try:
                rate = _currency.get_exchange_rate(ctx.settings)
                symbol = _currency.get_display_symbol(ctx.settings)
                currency_rate_text.value = f"1$ = {rate:,.0f} ل.س · العرض {symbol}"
            except Exception:
                currency_rate_text.value = "—"

        _refresh_currency_status()

        def _on_currency_changed() -> None:
            _refresh_currency_status()
            try:
                currency_btn.update()
            except Exception:
                pass
            # Make the bottom status bar repaint immediately (the rate text
            # lives inside currency_btn, but a full page update guarantees the
            # new symbol/rate is visible without navigating or restarting).
            try:
                page.update()
            except Exception:
                pass
            # A rate/currency change alters every displayed amount, so -- like
            # toggling safe mode -- it must invalidate each cached section and
            # bump the data version. The surface that changed the rate then
            # re-renders (dashboard home, shell popover, theme rebuild), and
            # every other tab rebuilds on next visit instead of serving a
            # stale snapshot.
            try:
                tab_cache.clear()
            except Exception:
                pass
            try:
                page._nano_data_version = int(getattr(page, "_nano_data_version", 0)) + 1
            except Exception:
                pass

        currency_btn = ft.Container(
            ft.Row(
                [
                    ft.Container(
                        ft.Icon(ft.Icons.CURRENCY_EXCHANGE, size=13, color=Colors.WHITE),
                        width=22, height=22, alignment=ft.alignment.center,
                        bgcolor=Colors.PRIMARY, gradient=brand_gradient(), border_radius=7,
                    ),
                    currency_rate_text,
                ],
                spacing=6,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.padding.symmetric(horizontal=9, vertical=4),
            border_radius=20,
            bgcolor=Colors.PRIMARY_BG,
            border=ft.border.all(1, Colors.PRIMARY_BORDER),
            ink=True,
            on_click=_open_currency_popover,
            tooltip="العملة المعروضة وسعر الصرف",
        )
        # Replace any listener from a previous shell build (theme rebuild).
        previous_listener = getattr(page, "_nano_currency_listener", None)
        if previous_listener is not None:
            _currency.off_change(previous_listener)
        _currency.on_change(_on_currency_changed)
        page._nano_currency_listener = _on_currency_changed
        try:
            sess = ctx.auth.current()
            if sess is not None:
                role = _ROLE_LABELS.get(sess.role, sess.role)
                user_text = f"{sess.full_name or sess.username} ({role})"
            else:
                user_text = "—"
        except Exception:
            sess = None
            user_text = "—"

        from nano_offline.core import privacy as _privacy

        safe_role = getattr(sess, "role", None) if sess is not None else None
        safe_forced = _privacy.is_forced(safe_role)

        def _safe_on() -> bool:
            return _privacy.effective_safe_mode(ctx.settings, safe_role)

        safe_icon = ft.Icon(ft.Icons.LOCK_OUTLINED if _safe_on() else ft.Icons.LOCK_OPEN_OUTLINED, size=13, color=Colors.TEXT_SECONDARY)
        safe_label = ft.Text("الوضع الآمن: مفعّل" if _safe_on() else "الوضع الآمن: متوقف", size=11, color=Colors.TEXT_SECONDARY)

        def _refresh_safe(_=None):
            on = _safe_on()
            safe_icon.name = ft.Icons.LOCK_OUTLINED if on else ft.Icons.LOCK_OPEN_OUTLINED
            safe_icon.color = Colors.SUCCESS_DARK if on else Colors.TEXT_SECONDARY
            safe_label.value = "الوضع الآمن: مفعّل" if on else "الوضع الآمن: متوقف"
            safe_label.color = Colors.SUCCESS_DARK if on else Colors.TEXT_SECONDARY
            safe_btn.bgcolor = Colors.SUCCESS_BG if on else Colors.BACKGROUND_ALT
            safe_btn.border = ft.border.all(1, Colors.SUCCESS if on else Colors.BORDER)
            try:
                safe_btn.update()
            except Exception:
                pass

        def _toggle_safe(_=None):
            if safe_forced:
                notify("الوضع الآمن مفعّل دائمًا لهذا الدور", kind="info")
                return
            _privacy.set_safe_mode(ctx.settings, not _privacy.is_safe_mode(ctx.settings))
            _refresh_safe()
            # Safe mode changes what every view renders, so the tab cache must
            # not serve a pre-toggle snapshot of the current surface.
            try:
                tab_cache.clear()
            except Exception:
                pass
            try:
                navigate(selected_key["value"])
            except Exception:
                pass

        safe_btn = ft.Container(
            ft.Row([safe_icon, safe_label], spacing=5, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            padding=ft.padding.symmetric(horizontal=10, vertical=5),
            border_radius=20,
            border=ft.border.all(1, Colors.BORDER),
            ink=not safe_forced,
            on_click=_toggle_safe,
            tooltip="إخفاء/إظهار الأرصدة والأرباح والتكاليف عن أعين الزبائن",
        )
        _refresh_safe()

        return ft.Container(
            ft.Row(
                [
                    _status_item(ft.Icons.LAN if isinstance(ctx.auth, ClientAuth) else ft.Icons.STORAGE,
                                 "عميل الشبكة" if isinstance(ctx.auth, ClientAuth) else "محلي"),
                    currency_btn,
                    safe_btn,
                    _status_item(ft.Icons.SCHEDULE, date_text),
                    _status_item(ft.Icons.PERSON_OUTLINE, user_text),
                    _status_item(ft.Icons.INFO_OUTLINE, f"v{_APP_VERSION}"),
                ],
                spacing=14,
                scroll=ft.ScrollMode.AUTO,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.padding.symmetric(horizontal=16, vertical=7),
            border=ft.border.only(top=ft.BorderSide(1, Colors.BORDER)),
            bgcolor=Colors.WHITE,
            gradient=surface_gradient(),
            shadow=Shadow.SM,
        )

    status_bar = _build_status_bar()

    def show_sections(_):
        sheet = ft.BottomSheet(ft.Container(), is_scroll_controlled=True)

        def choose(key):
            page.close(sheet)
            navigate(key)

        sheet.content = ft.Container(ft.ListView([
            ft.ListTile(leading=ft.Icon(icon_map[key]), title=ft.Text(label_map[key]),
                        on_click=lambda _, k=key: choose(k)) for key in allowed_keys
        ], spacing=2), height=int((page.height or 720) * 0.7), padding=8)
        page.open(sheet)

    def mobile_item(key, label, icon, callback=None):
        return ft.Container(ft.Column([
            ft.Icon(icon, size=22, color=Colors.PRIMARY),
            ft.Text(label, size=10, max_lines=1, color=Colors.TEXT_PRIMARY),
        ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=2, tight=True),
            expand=True, padding=6, alignment=ft.alignment.center, ink=True,
            on_click=callback or (lambda _: navigate(key)))

    sale_fab = ft.FilledButton("بيع", icon=ft.Icons.POINT_OF_SALE, on_click=open_pos,
                               visible=session.can("invoices_sales"), height=46)
    quick_nav = ft.Row([
        mobile_item("dashboard", "الرئيسية", icon_map["dashboard"]),
        *([mobile_item("items", "المواد", icon_map["items"])] if session.can("items") else []),
        sale_fab,
        *([mobile_item("invoices", "الفواتير", ft.Icons.RECEIPT_LONG_OUTLINED,
                       lambda _: navigate("sales" if session.can("invoices_sales") else "purchases"))]
          if session.can("invoices_sales") or session.can("invoices_purchases") else []),
        mobile_item("more", "المزيد", ft.Icons.APPS_ROUNDED, show_sections),
    ], spacing=0, visible=mobile)
    if mobile:
        command_bar.content.controls[0].controls.insert(0, ft.IconButton(
            icon=ft.Icons.ARROW_FORWARD, tooltip="رجوع",
            on_click=lambda _: router.back() if router.can_go_back() else navigate("dashboard"),
        ))
    body = ft.Column([command_bar, content, status_bar, quick_nav], spacing=0, expand=True)

    def _show_verify_result(is_valid: bool, reason: str) -> None:
        # Same dismiss-it-yourself AlertDialog pattern used elsewhere in the
        # app (see admin_view._notify_error) -- a tamper warning must not be
        # missable behind an auto-dismissing SnackBar.
        result_dialog = ft.AlertDialog(
            modal=True,
            icon=ft.Icon(
                ft.Icons.CHECK_CIRCLE if is_valid else ft.Icons.ERROR_OUTLINE,
                color=Colors.SUCCESS if is_valid else Colors.DANGER,
                size=42,
            ),
            title=ft.Text(
                "الفاتورة أصلية" if is_valid else "تحذير تلاعب",
                text_align=ft.TextAlign.CENTER,
            ),
            content=ft.Text(reason, text_align=ft.TextAlign.CENTER),
            actions=[ft.FilledButton("حسنًا", on_click=lambda _: page.close(result_dialog))],
            actions_alignment=ft.MainAxisAlignment.CENTER,
        )
        page.open(result_dialog)

    async def _verify_invoice_scan() -> None:
        # Hands off to the native camera scanner right after the verify sheet
        # is closed. A brief pause lets the sheet's close animation land
        # before the native scanner activity steals focus; otherwise the
        # close update can be dropped and the sheet still looks open on
        # return, forcing the user to tap again.
        await asyncio.sleep(0.25)
        try:
            payload = await native_files.scan_barcode()
        except RuntimeError as e:
            toast(page, str(e))
            return
        if not payload:
            return  # user backed out of the scanner -- not an error
        is_valid, reason = verify_payload(ctx.db, payload)
        _show_verify_result(is_valid, reason)

    def _manual_verify_dialog() -> None:
        inv_field = ft.TextField(
            label="رقم الفاتورة (كما على الورقة)",
            hint_text="مثال: 12 أو INV-00012",
            width=320, dense=True,
        )
        token_field = ft.TextField(
            label="رمز التحقق (من أسفل الورقة)",
            hint_text="6 أحرف — مثال: 4K7M2Q",
            width=320, dense=True, max_length=12,
        )

        def run_manual(_) -> None:
            ok_manual, reason_manual, _invoice_row = public_verify.verify_manual(
                ctx.db, inv_field.value or "", token_field.value or ""
            )
            page.close(manual_dialog)
            _show_verify_result(ok_manual, reason_manual)

        manual_dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("تحقق يدوي من الفاتورة", text_align=ft.TextAlign.CENTER),
            content=ft.Column(
                [inv_field, token_field],
                tight=True, spacing=12, horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            actions=[
                ft.FilledButton("تحقق", on_click=run_manual),
                ft.TextButton("إلغاء", on_click=lambda _: page.close(manual_dialog)),
            ],
            actions_alignment=ft.MainAxisAlignment.CENTER,
        )
        page.open(manual_dialog)

    def open_verify_invoice(_=None) -> None:
        # Two ways to check a printed invoice: scan its QR with the camera,
        # or type the printed number + the 6-character public token (which
        # works even when the device has no camera/scanner at hand). Both
        # verify fully offline against this database -- no network needed.
        verify_sheet = ft.BottomSheet(
            ft.Container(
                ft.Column(
                    [
                        ft.Container(width=44, height=5, bgcolor=Colors.BORDER_STRONG, border_radius=10, alignment=ft.alignment.center),
                        ft.Text("التحقق من فاتورة", size=20, weight=ft.FontWeight.BOLD),
                        ft.Text("تأكد من أن الأرقام المطبوعة لم تُعدَّل بعد الطباعة", size=11, color=Colors.TEXT_SECONDARY),
                        *(
                            [
                                ft.Container(
                                    ft.Row(
                                        [
                                            ft.Container(ft.Icon(ft.Icons.QR_CODE_SCANNER_OUTLINED, color=Colors.PRIMARY, size=24), width=46, height=46, alignment=ft.alignment.center, bgcolor=Colors.PRIMARY_BG, border_radius=15),
                                            ft.Column([ft.Text("مسح رمز QR بالكاميرا", size=14, weight=ft.FontWeight.W_600), ft.Text("يفتح الكاميرا ويقرأ رمز الفاتورة", size=11, color=Colors.TEXT_SECONDARY)], spacing=2, expand=True),
                                            ft.Icon(ft.Icons.CHEVRON_LEFT, size=16, color=Colors.BORDER_STRONG),
                                        ],
                                        spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                    ),
                                    padding=ft.padding.symmetric(horizontal=14, vertical=12),
                                    border_radius=14, ink=True,
                                    on_click=lambda _: (page.close(verify_sheet), page.run_task(_verify_invoice_scan)),
                                )
                            ]
                            if supports("barcode_camera_scan")
                            else []
                        ),
                        ft.Container(
                            ft.Row(
                                [
                                    ft.Container(ft.Icon(ft.Icons.KEYBOARD_OUTLINED, color=Colors.PURPLE, size=24), width=46, height=46, alignment=ft.alignment.center, bgcolor=Colors.PURPLE_BG, border_radius=15),
                                    ft.Column([ft.Text("إدخال يدوي", size=14, weight=ft.FontWeight.W_600), ft.Text("رقم الفاتورة + رمز التحقق المطبوع", size=11, color=Colors.TEXT_SECONDARY)], spacing=2, expand=True),
                                    ft.Icon(ft.Icons.CHEVRON_LEFT, size=16, color=Colors.BORDER_STRONG),
                                ],
                                spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                            padding=ft.padding.symmetric(horizontal=14, vertical=12),
                            border_radius=14, ink=True,
                            on_click=lambda _: (page.close(verify_sheet), _manual_verify_dialog()),
                        ),
                    ],
                    spacing=12, horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                padding=ft.padding.only(left=18, right=18, top=12, bottom=24),
                bgcolor=Colors.WHITE,
                border_radius=ft.border_radius.only(top_left=28, top_right=28),
                shadow=Shadow.LG,
            )
        )
        verify_sheet.is_scroll_controlled = True
        verify_w = sheets.sheet_width(page)
        sheets.constrain_width(verify_sheet, verify_w)
        verify_sheet.content.width = verify_w
        page.open(verify_sheet)

    root = ft.Row([sidebar, body], expand=True, spacing=0)
    page.add(ft.SafeArea(root, expand=True))
    # Desktop: intercept the window close and offer a smart backup prompt.
    if not mobile:
        install_exit_backup(page, ctx, native_files=native_files)

    # In-app voice «call» session — survives section switches, not a true
    # OS background service. Floating banner + FAB hang over the shell.
    voice_session = None
    if supports("speech_recognition"):
        try:
            from nano_offline.core.voice_session import VoiceSessionController
            voice_session = VoiceSessionController(
                page,
                ctx,
                navigate=navigate,
                notify=lambda t, **kw: toast(page, t, **kw),
                get_section=lambda: selected_key.get("value") or "dashboard",
                native_files=native_files,
                tts_enabled=True,
            )
            # Floating draggable bubble (positioned by VoiceSessionController)
            page.overlay.append(voice_session.banner)
            # Call control lives in the top bar so it never covers the content.
            voice_header_slot.content = voice_session.header_btn
            voice_header_slot.visible = True
            page.floating_action_button = None
            ctx._voice_session = voice_session  # type: ignore[attr-defined]
            page.update()
        except Exception:
            voice_session = None

    _pos_fullscreen = {"value": False}

    def adapt_navigation(_=None):
        if _pos_fullscreen["value"]:
            # A window resize mid-sale must not pop the ribbon back over the
            # sale screen -- leaving POS is the Router's on_leave path
            # (pos_chrome_restore below), which clears this flag first. Hand
            # the resize to POS (via the hook POSCenter._build installs) so
            # the sale screen can still reflow instead of staying stuck.
            hook = getattr(page, "_nano_pos_relayout", None)
            if callable(hook):
                try:
                    hook()
                except Exception:
                    pass
            return
        quick_nav.visible = mobile
        status_bar.visible = True
        sidebar.visible = False
        command_bar.visible = True
        content.padding = 8 if mobile else ft.padding.only(left=24, right=24, top=18, bottom=24)
        page.update()

    # POS fullscreen: hides *every* piece of the app's own chrome (top header,
    # ribbon) so the sale screen owns the whole viewport edge-to-edge,
    # kiosk-style. adapt_navigation() re-derives the chrome, so exiting just
    # re-runs it instead of duplicating that logic here.
    def _set_os_fullscreen(on: bool) -> None:
        if mobile:
            if native_files and "android" in str(page.platform).lower():
                page.run_task(native_files.pos_fullscreen, on)
            page.update()
            return
        # Real OS fullscreen (covers the taskbar and the window title bar on
        # Windows) rather than only hiding our own chrome. Every field is
        # guarded so an unsupported platform never breaks entering/leaving POS.
        for attr, value in (("full_screen", on), ("title_bar_hidden", on), ("title_bar_buttons_hidden", on)):
            try:
                setattr(page.window, attr, value)
            except Exception:
                pass
        try:
            page.update()
        except Exception:
            pass

    def pos_toggle_fullscreen() -> bool:
        fs = not bool(_pos_fullscreen.get("window_fs", False))
        _pos_fullscreen["window_fs"] = fs
        _set_os_fullscreen(fs)
        return fs

    def pos_fullscreen_enter():
        _pos_fullscreen["value"] = True
        _pos_fullscreen["window_fs"] = not mobile
        sidebar.visible = False
        command_bar.visible = False
        quick_nav.visible = status_bar.visible = False
        content.padding = ft.padding.all(0)
        # Keep the call banner; hide the header control so it does not cover
        # the POS pay bar.
        try:
            voice_header_slot.visible = False
        except Exception:
            pass
        _set_os_fullscreen(not mobile)

    def pos_fullscreen_exit():
        # Leaving POS is a navigation: routing out fires the POS route's
        # on_leave hook (pos_chrome_restore), which clears the fullscreen
        # flag and re-derives the chrome for the current width. So here we
        # only pick the destination -- back to where POS was opened from if
        # there's history, otherwise home.
        if router.can_go_back():
            router.back()
        else:
            navigate("dashboard")

    # ---------------- Ctrl+K command palette + global shortcuts ----------------
    from nano_offline.core import undo as undo_engine

    def _palette_select(key: str) -> None:
        if key in ("undo", "redo"):
            label = undo_engine.undo() if key == "undo" else undo_engine.redo()
            verb = "التراجع" if key == "undo" else "الإعادة"
            notify(f"تم {verb}: {label}" if label else f"لا يوجد إجراء ل{verb}")
            return
        navigate(key)

    command_palette = CommandPalette(
        page,
        [(key, label_map[key], icon_map[key]) for key in allowed_keys]
        + [("undo", "تراجع", ft.Icons.UNDO), ("redo", "إعادة", ft.Icons.REDO)],
        on_select=_palette_select,
    )
    open_command_palette = command_palette.open

    def _escape_home() -> bool:
        """ESC: close the top-most open sheet/dialog first, else go home.

        A sheet can opt into a custom escape action (e.g. a "save changes?"
        confirmation for editable tables) by setting ``_nano_escape_close`` on
        itself; otherwise ESC simply closes it.
        """
        try:
            overlays = [c for c in getattr(page, "overlay", ()) if bool(getattr(c, "open", False))]
        except Exception:
            overlays = []
        if overlays:
            top = overlays[-1]
            closer = getattr(top, "_nano_escape_close", None)
            try:
                if callable(closer):
                    closer()
                else:
                    page.close(top)
                page.update()
            except Exception:
                pass
            return True
        try:
            navigate("dashboard")
        except Exception:
            return False
        return True

    def _shell_key(e: ft.KeyboardEvent) -> None:
        norm = (e.key or "").strip().lower().replace(" ", "")
        if command_palette.handle_key(norm):
            return
        if getattr(e, "ctrl", False) and norm == "k":
            open_command_palette()
            return
        if norm in {"escape", "esc"}:
            _escape_home()

    # Expose the palette to the DataGrid (it reads this off the page so its
    # own key handler can honour Ctrl+K without importing the shell).
    try:
        page._nano_open_command_palette = open_command_palette
    except Exception:
        pass
    # Expose ESC-to-home so the DataGrid (which takes over the page keyboard
    # handler) can delegate an ESC it did not consume instead of swallowing it.
    try:
        page._nano_shell_escape = _escape_home
    except Exception:
        pass

    command_bar.on_search = open_command_palette
    page.on_keyboard_event = _shell_key

    page.on_resize = adapt_navigation
    restore_route = getattr(page, "_nano_shell_route_after_rebuild", None)
    try:
        del page._nano_shell_route_after_rebuild
    except Exception:
        pass
    if restore_route == "admin":
        navigate("admin")
    else:
        # Drop a stale section marker so a later manual admin visit starts at
        # the default tab instead of jumping to an old one.
        try:
            del page._nano_admin_section_after_rebuild
        except Exception:
            pass
        navigate("dashboard")
    adapt_navigation()



def main(page: ft.Page):
    from nano_offline.core.logging_config import setup_logging

    setup_logging()
    # Voice command hook: default is StubVoiceEngine (UI works, no STT yet).
    # To plug a real on-device Arabic model or platform STT:
    #   from nano_offline.core.voice_command import set_engine, YourEngine
    #   set_engine(YourEngine(...))
    migrate_legacy_database(LEGACY_APP_DB, APP_DB)
    # Local (default) or client mode. Client mode routes the shared business
    # data to a central LAN server (services.hybrid_context.context_for); it is
    # off unless this device opted in, so local behaviour is unchanged when off.
    from nano_offline.core.local_prefs import LocalPrefs
    from nano_offline.services.hybrid_context import ClientUnavailable, context_for
    prefs = LocalPrefs(APP_DB.parent / "local_prefs.json")
    try:
        ctx = context_for(APP_DB, prefs)
    except ClientUnavailable as exc:
        from nano_offline.components.client_recovery import show_recovery
        show_recovery(page, APP_DB, prefs, str(exc), lambda connected: _start_app(page, connected))
        return
    _start_app(page, ctx)


def _start_app(page: ft.Page, ctx: AppContext):
    from nano_offline.core.logging_config import get_logger
    _log = get_logger("nano.startup")
    native_files = PlatformNativeFiles()
    page.overlay.append(native_files)

    # System (Windows) station printers: route section tickets through the OS
    # print pipeline on the app thread (the socket path handles network ones).
    async def _ui_station_print(html: str, printer_name: str) -> None:
        try:
            await native_files.print_html(
                html, name="nano-station-ticket", direct=True, printer_name=printer_name
            )
        except Exception:
            _log.warning("system station print failed", exc_info=True)

    def _schedule_ui_print(html: str, printer_name: str) -> None:
        try:
            page.run_task(_ui_station_print, html, printer_name)
        except Exception:
            pass

    try:
        ctx.section_print.set_ui_printer(_schedule_ui_print)
    except Exception:
        pass

    # Built-in LAN price-check server for customer screens: started here so
    # it shares the app's data/settings. Best-effort and a no-op unless the
    # admin enabled it in the "شاشة الأسعار" tab; never blocks app startup.
    try:
        from nano_offline.services import lan_price_server

        lan_price_server.start_if_enabled(ctx)
    except Exception:
        _log.warning("LAN price server startup failed", exc_info=True)

    # Read-only LAN API server (client/server data plane, phase 1): same
    # best-effort, gated by its own admin setting, never blocks startup.
    try:
        from nano_offline.services import lan_api_server

        lan_api_server.start_if_enabled(ctx)
    except Exception:
        _log.warning("LAN API server startup failed", exc_info=True)

    # Voice: prefer Android on-device SpeechRecognizer when available.
    try:
        from nano_offline.core import voice_command as _voice
        plat = str(getattr(page, "platform", "") or "").lower()
        if plat in ("android", "android_phone", "android_tablet") or "android" in plat:
            _voice.set_engine(_voice.AndroidNativeVoiceEngine(native_files, page=page))
    except Exception:
        pass
    # Lets core/sound.py's play() -- invoked from inside toast(), which only
    # ever receives `page` -- read sound settings and reach the native
    # AudioPool bridge (native_files.play_sound) without threading them
    # through every one of the ~50 existing toast()/notify() call sites.
    # Set once here, before login/activation screens even build, so every
    # toast in the app (including pre-login ones) gets sound from the start.
    # Must come after `native_files` exists -- attach_context() stores that
    # exact instance, and it needs to already be mounted in page.overlay
    # for invoke_method_async to reach anything on the Dart side.
    sound.attach_context(page, ctx, native_files)

    # Session undo/redo (invoices today) fed by the domain event bus.
    try:
        from nano_offline.core import undo as undo_engine

        undo_engine.install(ctx)
    except Exception:
        pass

    async def _preload_sound_pools():
        # Best-effort: warms up the four native AudioPools (see
        # extensions/flet_native_files' sound_pool.dart) so the very first
        # toast of the session doesn't pay the one-time asset-decode delay
        # before it can play its tone. Never blocks or fails app startup --
        # sound.play() itself triggers the same load lazily if this hasn't
        # finished yet by the time the first toast fires.
        try:
            await native_files.init_sound()
        except Exception:
            pass

    page.run_task(_preload_sound_pools)

    async def _sync_background_notifications():
        # Best-effort: registers/refreshes the Android WorkManager check that
        # can alert the user while Nano itself isn't running (see
        # NotificationService.native_schedule_payload and
        # flet_native_files' schedule_notifications). Never blocks or fails
        # app startup -- the in-app bell/alerts already work independently
        # of this, on iOS/desktop/web this call is just a no-op.
        try:
            await native_files.schedule_notifications(**ctx.notifications.native_schedule_payload())
        except Exception:
            pass
        # PHASE9 fix: on Android 13+ a notification is silently dropped
        # unless the POST_NOTIFICATIONS runtime permission was granted. The
        # settings screen asks for it, but a user who never opens that
        # screen got no external notifications at all -- so request it here
        # too, right after the background check is registered, so the
        # system prompt appears on first launch and closed-app alerts can
        # actually be delivered. Best-effort like the rest of this task.
        try:
            await native_files.request_notification_permission()
        except Exception:
            pass

    page.run_task(_sync_background_notifications)

    async def _dispatch_external_alerts():
        # PHASE11: fan out any pending smart alerts through the external
        # channels the admin enabled (Telegram / email / webhook) on
        # startup, so a condition first detected while the app was closed
        # still reaches the owner. Best-effort -- external delivery must
        # never block or break app startup.
        try:
            await ctx.external_notifications.dispatch_async()
        except Exception:
            pass

    page.run_task(_dispatch_external_alerts)

    # Windows system notifications (app-open only): the rules engine calls
    # hooks from its own worker thread, so capture the Flet event loop here
    # and hop back onto it for each alert. Android keeps using WorkManager
    # (closed-app) + flutter_local_notifications; there is no desktop
    # equivalent for a closed app, which is why background_notifications is
    # reported as off:app-open-only in platform_capabilities.
    desktop_alert_loop_started = {"value": False}
    desktop_shell_active = {"value": False}
    desktop_system_dispatch = {"fn": None}
    if IS_WINDOWS:
        async def _show_desktop_alert(alert):
            try:
                await native_files.show_system_notification(title=alert.title, body=alert.body)
            except Exception:
                pass

        async def _register_desktop_notifications():
            loop = asyncio.get_running_loop()

            def _dispatch(alerts):
                for alert in alerts:
                    try:
                        asyncio.run_coroutine_threadsafe(_show_desktop_alert(alert), loop)
                    except Exception:
                        pass

            # Store only; open_shell arms it after a successful login so no
            # business toast can appear on the splash/activation/login gates.
            # The flag covers the rare case where the login gate is already
            # gone by the time this task first runs.
            desktop_system_dispatch["fn"] = _dispatch
            if desktop_shell_active["value"]:
                ctx.notifications.set_system_hook(_dispatch)

        page.run_task(_register_desktop_notifications)

        async def _desktop_alert_loop():
            # The in-app engine normally runs on navigation. While Nano is
            # open (possibly minimized) on Windows, refresh it every five
            # minutes so a condition that appears after login still reaches
            # the Action Center without the user clicking anything.
            while True:
                await asyncio.sleep(300)
                if not desktop_shell_active["value"]:
                    continue
                try:
                    # Same throttled/daemon-thread path navigation uses, so
                    # this can never race a navigation-triggered pass on
                    # the SQLite transaction.
                    ctx.notifications.sync_in_background(min_interval=0.0)
                except Exception:
                    pass

    page.title = branding.APP_BRAND
    page.rtl = True
    _apply_rtl_to_sheets(page)
    _resolve_and_set_theme(page, ctx)
    _apply_theme(page, ctx)
    page.padding = 0
    page.bgcolor = Colors.BACKGROUND

    # Which top-level screen is currently mounted -- only "shell" needs a
    # full teardown/rebuild when the theme changes mid-session (the other
    # screens are gates that already call reset_page(), which re-syncs the
    # theme, on their own next transition).
    current_screen = {"value": "splash"}

    def reset_page():
        _resolve_and_set_theme(page, ctx)
        _apply_theme(page, ctx)
        page.controls.clear()
        page.navigation_bar = None
        page.update()

    def open_shell():
        current_screen["value"] = "shell"
        if IS_WINDOWS:
            # Re-arm desktop toasts after a logout cleared them, and start
            # the periodic refresh only once the user is past activation/
            # login -- no business alert should pop up on the splash or
            # login screen. Theme rebuilds call open_shell again; the flag
            # keeps them from stacking a second loop.
            desktop_shell_active["value"] = True
            if desktop_system_dispatch["fn"] is not None:
                ctx.notifications.set_system_hook(desktop_system_dispatch["fn"])
            if not desktop_alert_loop_started["value"]:
                desktop_alert_loop_started["value"] = True
                page.run_task(_desktop_alert_loop)
        reset_page()
        try:
            build_shell(page, ctx, on_logout=logout, native_files=native_files, on_theme_changed=open_shell)
        except Exception as exc:
            # Never leave the user on a blank/gray page: build_shell failing
            # used to be silent (controls already cleared by reset_page).
            # Surface the real cause, keep a retry, and record it in the
            # on-device log + crash log (not just stderr).
            _log.exception("build_shell failed: %s", exc)

            def retry(_=None):
                page.close(err_dialog)
                open_shell()

            err_dialog = ft.AlertDialog(
                modal=True,
                icon=ft.Icon(ft.Icons.ERROR_OUTLINE, color=Colors.DANGER, size=40),
                title=ft.Text("تعذر تحميل الواجهة", text_align=ft.TextAlign.CENTER),
                content=ft.Column(
                    [
                        ft.Text(str(exc) or exc.__class__.__name__, selectable=True),
                        ft.Text("جرّب إعادة التشغيل. إن تكررت المشكلة أبلغ الدعم بهذه الرسالة.", size=11, color=Colors.TEXT_SECONDARY),
                    ],
                    tight=True,
                    width=320,
                ),
                actions=[ft.FilledButton("إعادة المحاولة", on_click=retry)],
                actions_alignment=ft.MainAxisAlignment.CENTER,
            )
            page.open(err_dialog)
            page.update()

    def handle_brightness_change(_=None):
        # Best-effort: only matters at all for users on "تلقائي حسب النظام"
        # (system) with no active dark schedule -- resolve_effective_mode()
        # already ignores this for an explicit light/dark preference or a
        # schedule window in effect. Only pay for a full shell rebuild if
        # the resolved mode actually flipped.
        before = theme.get_mode()
        after = _resolve_and_set_theme(page, ctx)
        if after == before:
            return
        _apply_theme(page, ctx)
        if current_screen["value"] == "shell":
            open_shell()
        else:
            page.update()

    try:
        page.on_platform_brightness_change = handle_brightness_change
    except Exception:
        pass

    def logout():
        # The undo/redo history is per session: never let the next user replay
        # the previous user's actions.
        try:
            from nano_offline.core import undo as _undo
            _undo.manager().clear()
        except Exception:
            pass
        ctx.auth.logout()
        show_auth()

    def notify(text: str):
        toast(page, text)

    def show_activation():
        current_screen["value"] = "activation"
        if IS_WINDOWS:
            desktop_shell_active["value"] = False
            ctx.notifications.set_system_hook(None)
        reset_page()
        ActivationGate(page, ctx, on_success=show_auth).show()

    def show_auth():
        current_screen["value"] = "auth"
        if IS_WINDOWS:
            desktop_shell_active["value"] = False
            ctx.notifications.set_system_hook(None)
        reset_page()
        LoginGate(page, ctx, on_success=open_shell).show()

    def route_after_splash():
        # Decided here, once the splash's minimum on-screen beat has
        # elapsed, rather than before showing it -- so the very first
        # thing painted is always the branded splash, and *then* it hands
        # off to whichever of activation/login/shell actually applies,
        # never the other way around.
        reset_page()
        if ctx.license.status().valid:
            if ctx.auth.has_users() and ctx.auth.restore_saved_session() is not None:
                open_shell()
            else:
                show_auth()
        else:
            show_activation()

    async def _license_heartbeat_loop():
        # Re-validate the license online periodically so a key that is disabled
        # or expired in the Telegram bot takes effect without waiting for a
        # manual re-activation. Offline devices keep working inside the grace
        # window enforced by LicenseService.status(), so this never blocks a
        # shop that has no connection.
        await asyncio.sleep(15)
        while True:
            try:
                status = await asyncio.to_thread(ctx.license.revalidate)
                if status.activated and not status.valid and current_screen["value"] in ("shell", "auth"):
                    show_activation()
            except Exception:
                pass
            await asyncio.sleep(REVALIDATE_INTERVAL_HOURS * 3600)

    page.run_task(_license_heartbeat_loop)

    SplashGate(page, on_ready=route_after_splash).show()



# NOTE: keep this call unconditional and module-level. The Android Flet
# runtime imports this file as a regular module (not __main__) and relies
# on the embedded ft.app() call to start the app -- a __main__ guard here
# ships an APK that starts and then renders nothing (gray screen).
ft.app(target=main)
