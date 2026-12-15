from __future__ import annotations

from pathlib import Path
from datetime import datetime
import asyncio
import base64
import re
import shutil
import tempfile

import flet as ft

from nano_offline.core.toast import toast

from nano_offline.components.tab_strip import make_tab_item
from nano_offline.components import SearchSelect, SegmentedToggle, SegmentOption, SelectAllTextField, DataGrid, GridColumn, SmartDateField
from nano_offline.components.buttons import danger_button, primary_button, secondary_button
from nano_offline.components.sections_sheet import open_sections_sheet
from nano_offline.components.restaurant_boards import open_kitchen_board
from nano_offline.components.tables_admin import open_tables_admin
from nano_offline.components.column_visibility import ColumnVisibility
from nano_offline.components.restore_flow import RestoreFlow
from nano_offline.components.init_flow import InitDatabaseFlow
from nano_offline.services.auth_service import CAPABILITIES, ROLE_LABELS, ROLE_PERMISSIONS
from nano_offline.services import lan_api_server, lan_price_server, remote_client
from nano_offline.version import APP_VERSION
from nano_offline.core.theme import (
    BRAND_PRESETS,
    Colors,
    Radius,
    Shadow,
    brand_gradient,
    normalize_brand_accent,
    normalize_brand_style,
    set_brand_accent,
    set_brand_style,
    shade,
    tile_gradient,
    tint,
)
from nano_offline.core import theme_settings
from nano_offline.core import currency
from nano_offline.core import font_settings
from nano_offline.core import grid_settings
from nano_offline.core import detail_view_settings as dv
from nano_offline.core import precision_settings
from nano_offline.core import barcode_settings
from nano_offline.core import branding
from nano_offline.core import business_profile
from nano_offline.core import invoice_settings
from nano_offline.core import lan_settings
from nano_offline.core import api_settings
from nano_offline.core import remote_settings
from nano_offline.core import pos_settings
from nano_offline.core import restaurant_settings
from nano_offline.core import appearance_settings
from nano_offline.core import backup_settings
from nano_offline.core import reporting_settings
from nano_offline.core import sound_settings
from nano_offline.core import sound as sound_engine
from nano_offline.core import barcode_quality
from nano_offline.core.barcode128 import code128b_bars


# Single source of truth for the admin tabs, shared by the screen and the top
# menu bar (so the "الإدارة" menu mirrors the screen and never drifts).
ADMIN_TABS: list[tuple[str, str, str]] = [
    ("appearance", "المظهر", ft.Icons.DARK_MODE_OUTLINED),
    ("users", "المستخدمون", ft.Icons.PEOPLE_ALT_OUTLINED),
    ("backup", "النسخ الاحتياطي", ft.Icons.BACKUP_OUTLINED),
    ("license", "الترخيص", ft.Icons.VERIFIED_USER_OUTLINED),
    ("branding", "الهوية والعملة", ft.Icons.PALETTE_OUTLINED),
    ("updates", "التحديثات", ft.Icons.SYSTEM_UPDATE_ALT),
    ("crisis", "الطوارئ الاقتصادي", ft.Icons.WARNING_AMBER_ROUNDED),
    ("barcode", "الباركود", ft.Icons.QR_CODE_2_OUTLINED),
    ("invoice", "الفواتير", ft.Icons.RECEIPT_LONG_OUTLINED),
    ("pos", "نقطة البيع", ft.Icons.POINT_OF_SALE_OUTLINED),
    ("restaurant", "المطعم", ft.Icons.RESTAURANT_OUTLINED),
    ("lan", "شاشة الأسعار", ft.Icons.STOREFRONT_OUTLINED),
    ("server", "الخادم والعميل", ft.Icons.CLOUD_OUTLINED),
    ("stocktake", "الجرد", ft.Icons.FACT_CHECK_OUTLINED),
    ("sound", "الصوت", ft.Icons.VOLUME_UP_OUTLINED),
    ("notifications", "الإشعارات", ft.Icons.NOTIFICATIONS_ACTIVE_OUTLINED),
    ("voice", "الذاكرة الصوتية", ft.Icons.RECORD_VOICE_OVER_OUTLINED),
    ("reports", "التقارير", ft.Icons.BAR_CHART_OUTLINED),
    ("audit", "سجل التدقيق", ft.Icons.HISTORY),
]


class AdminCenter:
    def __init__(self, page: ft.Page, ctx, content: ft.Container, *, on_logout, native_files=None, on_theme_changed=None, on_context_actions=None, notification_center=None):
        self.page = page
        self.ctx = ctx
        self.content = content
        self.on_logout = on_logout
        self.native_files = native_files
        # Lets the admin publish its own section buttons into the shell's
        # command strip (under the الإدارة tab), the same mechanism the items
        # screen uses, so its navigation matches the rest of the app.
        self.on_context_actions = on_context_actions
        self.notification_center = notification_center
        # Called after the night-mode preference/schedule is saved so the
        # whole app can be torn down and rebuilt with the new palette right
        # away (see main.py's build_shell/open_shell) -- optional purely so
        # this view stays constructible in isolation (e.g. future tests).
        self.on_theme_changed = on_theme_changed or (lambda: None)
        # Single, guarded restore/import window (never opens a second one).
        self._restore_flow = RestoreFlow(
            page, ctx, native_files,
            notify=self._notify,
            on_logout=self.on_logout,
        )
        # Single, guarded "تهيئة قاعدة البيانات" window (advanced, horizontal).
        # A LAN session cannot authorize resetting the device's local database.
        verify_password = getattr(self.ctx.auth, "verify_current_password", None)
        self._init_flow = InitDatabaseFlow(
            page, ctx,
            verify_password=verify_password,
            notify=self._notify,
            on_done=self.on_logout,
        ) if callable(verify_password) else None
        # Backup-list validation runs lazily in the background and is cached
        # per (size, mtime) so opening the backup section never blocks on a
        # large archive.
        self._backup_validation_cache: dict[str, tuple[tuple[float, float], str]] = {}
        self._backup_validation_inflight: set[str] = set()
        self._save_states: dict[str, tuple[ft.Control, ft.Text]] = {}

    def _mark_settings_dirty(self, key: str) -> None:
        state = self._save_states.get(key)
        if state is None:
            return
        button, status = state
        button.disabled = False
        status.value = "تغييرات غير محفوظة"
        status.color = Colors.WARNING_DARK
        try:
            self.page.update()
        except Exception:
            pass

    def _mark_settings_saved(self, key: str) -> None:
        state = self._save_states.get(key)
        if state is None:
            return
        button, status = state
        button.disabled = True
        status.value = "تم الحفظ"
        status.color = Colors.SUCCESS_DARK
        try:
            self.page.update()
        except Exception:
            pass

    def _settings_save_action(
        self,
        key: str,
        label: str,
        controls: list[ft.Control],
        on_click,
    ) -> ft.Control:
        """Wire a grouped settings form to a visible dirty/saved indicator."""
        status = ft.Text("لا توجد تغييرات غير محفوظة", size=11, color=Colors.TEXT_FAINT)
        def save_and_mark(event=None):
            button.disabled = True
            status.value = "جارٍ الحفظ…"
            status.color = Colors.TEXT_SECONDARY
            try:
                self.page.update()
            except Exception:
                pass
            try:
                result = on_click(event)
            except Exception as exc:
                self._notify(str(exc), kind="error")
                button.disabled = False
                status.value = "تعذّر الحفظ — راجع البيانات وحاول مجددًا"
                status.color = Colors.DANGER
                try:
                    self.page.update()
                except Exception:
                    pass
                return
            if result is not False:
                self._mark_settings_saved(key)
            else:
                button.disabled = False
                status.value = "تعذّر الحفظ — راجع البيانات وحاول مجددًا"
                status.color = Colors.DANGER
                try:
                    self.page.update()
                except Exception:
                    pass

        button = primary_button(
            label,
            icon=ft.Icons.SAVE_OUTLINED,
            on_click=save_and_mark,
            width=None,
            size="md",
            disabled=True,
        )
        self._save_states[key] = (button, status)
        pending = list(controls)
        seen: set[int] = set()
        while pending:
            control = pending.pop()
            if id(control) in seen:
                continue
            seen.add(id(control))
            if isinstance(control, SelectAllTextField):
                previous = control._also_on_change

                def changed(event=None, callback=previous, section_key=key):
                    if callback:
                        callback(event)
                    self._mark_settings_dirty(section_key)

                control._also_on_change = changed
                continue

            if isinstance(control, (SearchSelect, SegmentedToggle)):
                previous = control.on_change

                def changed(event=None, callback=previous, section_key=key):
                    if callback:
                        callback(event)
                    self._mark_settings_dirty(section_key)

                control.on_change = changed
                continue

            children = getattr(control, "controls", None)
            if children:
                pending.extend(children)
            child = getattr(control, "content", None)
            if isinstance(child, ft.Control):
                pending.append(child)

            previous = getattr(control, "on_change", None)

            def changed(event=None, callback=previous, section_key=key):
                if callback:
                    callback(event)
                self._mark_settings_dirty(section_key)

            try:
                control.on_change = changed
            except Exception:
                pass
        return ft.Row([button, status], spacing=10, wrap=True, vertical_alignment=ft.CrossAxisAlignment.CENTER)

    def _settings_save_button(
        self,
        key: str,
        label: str,
        controls: list[ft.Control],
        on_click,
    ) -> ft.Control:
        return self._settings_save_action(key, label, controls, on_click)

    def _apply_theme_changed(self) -> None:
        try:
            self.page._nano_admin_section_after_rebuild = getattr(
                self, "_active_admin_section", "appearance"
            )
            self.page._nano_shell_route_after_rebuild = "admin"
        except Exception:
            pass
        self.on_theme_changed()

    def _notify(self, text: str, kind: str | None = None, sound_kind: str | None = None):
        toast(self.page, text, kind=kind, sound_kind=sound_kind)

    def _toggle_restaurant_mode(self, e) -> None:
        try:
            restaurant_settings.set_enabled(self.ctx.settings, bool(e.control.value))
            self._notify("تم تحديث وضع المطاعم", kind="success")
        except Exception as exc:
            self._notify_error(str(exc))

    def _toggle_use_tables(self, e) -> None:
        try:
            restaurant_settings.set_use_tables(self.ctx.settings, bool(e.control.value))
            self._notify("تم تحديث خيار الطاولات", kind="success")
        except Exception as exc:
            self._notify_error(str(exc))

    def _set_restaurant_flag(self, key: str, value: bool) -> None:
        try:
            restaurant_settings.set_flag(self.ctx.settings, key, bool(value))
            self._notify("تم الحفظ", kind="success")
        except Exception as exc:
            self._notify_error(str(exc))

    def _save_appearance(self, setter, value) -> None:
        try:
            setter(self.ctx.settings, value)
            self._apply_theme_changed()
            self._notify("تم حفظ إعدادات المظهر", kind="success")
        except Exception as exc:
            self._notify_error(str(exc))

    def _save_detail_view(self, key, value) -> None:
        try:
            self.ctx.settings.set(key, str(value).strip() if value is not None else "")
            self._notify("تم حفظ إعدادات عرض التفاصيل", kind="success")
        except Exception as exc:
            self._notify_error(str(exc))

    def _restaurant_flag_row(self, label: str, key: str, subtitle: str = "") -> ft.Control:
        lines: list[ft.Control] = [ft.Text(label, size=13, weight=ft.FontWeight.W_600)]
        if subtitle:
            lines.append(ft.Text(subtitle, size=10, color=Colors.TEXT_SECONDARY))
        return ft.Container(
            ft.Row(
                [
                    ft.Icon(ft.Icons.TUNE_ROUNDED, size=18, color=Colors.TEXT_SECONDARY),
                    ft.Column(lines, spacing=1, expand=True, tight=True),
                    ft.Switch(
                        value=restaurant_settings.flag(self.ctx.settings, key),
                        on_change=lambda e, k=key: self._set_restaurant_flag(k, e.control.value),
                    ),
                ],
                spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.padding.all(10),
            bgcolor=Colors.WHITE,
            border=ft.border.all(1, Colors.BORDER_ALT),
            border_radius=Radius.MD,
        )

    def _validate_backup_status(self, path: Path) -> str:
        """Blocking validation helper (runs on a worker thread)."""
        try:
            self.ctx.backup.validate_backup(path)
            return "سليمة"
        except Exception:
            return "تالفة"

    def _notify_error(self, text: str):
        # A SnackBar is easy to miss: it auto-dismisses on its own timer and
        # can be visually subtle. Restore/validation failures are exactly
        # the kind of message a user must not miss -- if they do, "restore"
        # looks like it silently did nothing. Use the same
        # dismiss-it-yourself AlertDialog pattern already used for the
        # restore *success* message, so failures get equal visibility.
        # This dialog is built by hand instead of going through toast(), so
        # it used to skip the sound-cue system entirely -- a restore/
        # validation failure landed as a silent dialog with no matching
        # tone even when every other error in the app already had one.
        sound_engine.play(self.page, "error")
        error_dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("تعذّر تنفيذ العملية"),
            content=ft.Text(text),
            actions=[primary_button("حسنًا", on_click=lambda _: self.page.close(error_dialog), width=None, size="md")],
        )
        self.page.open(error_dialog)

    @staticmethod
    def _settings_columns(controls: list[ft.Control]) -> ft.ResponsiveRow:
        full_width_types = (ft.Text, ft.Divider, ft.ResponsiveRow, ft.Column, ft.Container)
        columns = [
            ft.Container(
                content=control,
                col={"xs": 12, "md": 12 if isinstance(control, full_width_types) else 6},
            )
            for control in controls
        ]
        return ft.ResponsiveRow(columns, spacing=12, run_spacing=10, rtl=True)

    @staticmethod
    def _settings_groups(controls: list[ft.Control]) -> ft.Control:
        """Turn existing visual separators into responsive, titled-setting cards."""
        groups: list[list[ft.Control]] = []
        current: list[ft.Control] = []
        for control in controls:
            if isinstance(control, ft.Divider):
                if current:
                    groups.append(current)
                    current = []
                continue
            current.append(control)
        if current:
            groups.append(current)

        if len(groups) < 2:
            return AdminCenter._settings_columns(controls)

        cards = []
        for group in groups:
            cards.append(
                ft.Container(
                    AdminCenter._settings_columns(group),
                    col={"xs": 12, "md": 6},
                    padding=10,
                    border=ft.border.all(1, Colors.BORDER_ALT),
                    border_radius=Radius.MD,
                    bgcolor=Colors.BACKGROUND_ALT,
                )
            )
        return ft.ResponsiveRow(cards, spacing=10, run_spacing=10, rtl=True)

    def _updates_panel(self) -> list[ft.Control]:
        """Admin > التحديثات: check GitHub releases, download + verify + install."""
        from nano_offline.core import paths, updater
        from nano_offline.version import APP_VERSION, BUILD_NUMBER

        from nano_offline.core.platform_capabilities import IS_ANDROID
        android = IS_ANDROID or 'android' in str(getattr(self.page, 'platform', '')).lower()
        state: dict = {"info": None, "cancel": False, "busy": False, "path": None}

        def _human(value: float) -> str:
            value = float(value or 0)
            for unit in ("B", "KB", "MB", "GB"):
                if value < 1024 or unit == "GB":
                    return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
                value /= 1024
            return f"{value:.1f} GB"

        status = ft.Text(
            "جاهز للفحص",
            size=13, weight=ft.FontWeight.W_600, color=Colors.TEXT_PRIMARY,
        )
        detail = ft.Text(
            "اضغط «فحص الآن» للبحث عن تحديث جديد على GitHub.",
            size=11, color=Colors.TEXT_SECONDARY,
        )
        notes = ft.Text("", size=11, color=Colors.TEXT_MUTED, selectable=True)
        progress = ft.ProgressBar(value=0, visible=False, color=Colors.PRIMARY, bgcolor=Colors.BACKGROUND_ALT)
        progress_text = ft.Text("", size=10, color=Colors.TEXT_FAINT)
        check_btn = primary_button("فحص الآن", icon=ft.Icons.SEARCH, width=None, size="md")
        install_btn = primary_button("تنزيل وتثبيت", icon=ft.Icons.SYSTEM_UPDATE_ALT, width=None, size="md")
        install_btn.visible = False
        cancel_btn = ft.TextButton("إلغاء", visible=False)

        async def _check(_=None):
            if state["busy"]:
                return
            state["busy"] = True
            check_btn.disabled = True
            state["path"] = None
            state["info"] = None
            install_btn.visible = False
            notes.value = ""
            progress.visible = False
            progress_text.value = ""
            status.value = "جارٍ الفحص..."
            detail.value = "نتصل بـ GitHub للبحث عن أحدث إصدار..."
            _chip("جارٍ الفحص…", "info")
            notes_card.visible = False
            progress_card.visible = False
            self.page.update()
            try:
                if android:
                    info = await asyncio.to_thread(updater.android_release, APP_VERSION)
                else:
                    repo = (self.ctx.settings.get("updates.repo") or "").strip() or None
                    info = await asyncio.to_thread(updater.check_for_update, APP_VERSION, repo=repo)
            except Exception as exc:  # noqa: BLE001
                status.value = "تعذّر الفحص"
                detail.value = str(exc)
                _chip("خطأ", "error")
                self.page.update()
                self._notify(str(exc), kind="error")
                return
            finally:
                state["busy"] = False
                check_btn.disabled = False
                self.page.update()
            if info is None:
                status.value = f"أنت على أحدث إصدار ({APP_VERSION})"
                detail.value = "لا توجد تحديثات منشورة أحدث من إصدارك الحالي."
                _chip("محدّث", "success")
                notes_card.visible = False
                self.page.update()
                return
            state["info"] = info
            status.value = f"يتوفّر تحديث جديد: {info.version}"
            size_text = f" · الحجم: {_human(info.size)}" if info.size else ""
            date_text = f" · نُشر: {info.published_at[:10]}" if info.published_at else ""
            detail.value = f"الإصدار الحالي {APP_VERSION} → {info.version}" + size_text + date_text
            notes.value = info.notes or ""
            _chip("يتوفّر تحديث", "warning")
            notes_card.visible = bool(info.notes)
            install_btn.visible = True
            self.page.update()

        async def _install(_=None):
            info = state["info"]
            if info is None or state["busy"]:
                return
            state["busy"] = True
            state["cancel"] = False
            check_btn.disabled = True
            install_btn.disabled = True
            cancel_btn.visible = True
            progress.visible = True
            progress_card.visible = True
            progress.value = 0
            progress_text.value = "بدء التنزيل..."
            _chip("جارٍ التنزيل", "info")
            self.page.update()
            loop = asyncio.get_running_loop()
            last = {"t": 0.0}

            def _on_progress(done: float, total: float) -> None:
                now = loop.time()
                if total and done < total and now - last["t"] < 0.15:
                    return
                last["t"] = now
                ratio = (done / total) if total else None
                label = f"{_human(done)} / {_human(total)}" if total else _human(done)

                def _apply() -> None:
                    progress.value = ratio
                    progress_text.value = label
                    try:
                        self.page.update()
                    except Exception:
                        pass

                loop.call_soon_threadsafe(_apply)

            dest = paths.app_data_dir() / "updates" / f"v{info.version}"
            try:
                if android and (self.native_files is None or not hasattr(self.native_files, "install_apk")):
                    raise updater.UpdaterError("جسر تثبيت أندرويد غير متاح")
                path = state["path"] if android else None
                if path is None or not path.is_file():
                    path = await asyncio.to_thread(
                        updater.download_update, info, dest,
                        on_progress=_on_progress,
                        cancel=lambda: state["cancel"],
                    )
                if state["cancel"]:
                    raise updater.UpdaterError("أُلغي التنزيل")
                cancel_btn.visible = False
                progress_text.value = "جارٍ التحقق من البصمة والتوقيع..."
                self.page.update()
                verifier = updater.verify_android_update if android else updater.verify_update
                ok = await asyncio.to_thread(verifier, path, info)
                if not ok:
                    state["path"] = None
                    path.unlink(missing_ok=True)
                    progress.visible = False
                    progress_card.visible = False
                    progress_text.value = ""
                    detail.value = "فشل التحقق من سلامة الحزمة أو توقيعها — أُلغي التثبيت."
                    _chip("فشل التحقق", "error")
                    self._notify("فشل التحقق من التحديث", kind="error")
                    self.page.update()
                    return
                if android:
                    state["path"] = path
                    progress.value = 1
                    progress_text.value = "اكتمل التنزيل والتحقق من الملف"
                    result = await self.native_files.install_apk(str(path))
                    if result == "permission_required":
                        status.value = "يلزم السماح بتثبيت تحديثات Cashir"
                        detail.value = "فعّل السماح من هذه الصفحة، ثم عُد واضغط «تنزيل وتثبيت» مجددًا. الملف محفوظ ولن يُنزّل مرة أخرى."
                        _chip("إذن التثبيت", "warning")
                    else:
                        status.value = "التحديث جاهز للتثبيت"
                        detail.value = "وافق على تحديث Cashir في شاشة أندرويد. يمكنك الضغط مجددًا لفتح المثبّت دون إعادة التنزيل."
                        _chip("جاهز للتثبيت", "success")
                    return
                progress_text.value = "التحديث موثّق. جارٍ تشغيل المثبّت الصامت..."
                self.page.update()
                await asyncio.to_thread(updater.install_update, path)
                detail.value = (
                    "بدأ المثبّت الصامت. سيُغلق التطبيق تلقائيًا ويُعاد فتحه على الإصدار الجديد. "
                    "قد يطلب Windows صلاحية المسؤول إن كان التثبيت في Program Files."
                )
                self.page.update()
                self._notify("بدأ تثبيت التحديث", kind="success")
                # The detached installer will close/replace the app; exit so it
                # can swap files, then its [Run] step relaunches Nano.
                try:
                    await asyncio.sleep(1.0)
                    self.page.window.close()
                except Exception:
                    pass
            except Exception as exc:  # noqa: BLE001
                progress.visible = False
                progress_card.visible = False
                progress_text.value = ""
                detail.value = str(exc)
                _chip("خطأ", "error")
                self._notify(str(exc), kind="error")
                self.page.update()
            finally:
                state["busy"] = False
                check_btn.disabled = False
                install_btn.disabled = False
                cancel_btn.visible = False
                self.page.update()

        def _cancel(_=None):
            state["cancel"] = True
            progress_text.value = "جارٍ الإلغاء..."
            self.page.update()

        check_btn.on_click = lambda e: self.page.run_task(_check)
        install_btn.on_click = lambda e: self.page.run_task(_install)
        cancel_btn.on_click = _cancel

        status_chip = ft.Container(
            ft.Text("جاهز", size=11, weight=ft.FontWeight.W_700, color=Colors.PRIMARY),
            padding=ft.padding.symmetric(horizontal=12, vertical=5),
            bgcolor=Colors.PRIMARY_BG, border_radius=20,
        )

        def _chip(text: str, kind: str = "info") -> None:
            palette = {
                "info": (Colors.PRIMARY_BG, Colors.PRIMARY),
                "success": (Colors.SUCCESS_BG, Colors.SUCCESS_DARK),
                "warning": (Colors.WARNING_BG, Colors.WARNING_DARKER),
                "error": (Colors.DANGER_BG, Colors.DANGER_DARKER),
            }
            bg, fg = palette.get(kind, palette["info"])
            status_chip.content.value = text
            status_chip.content.color = fg
            status_chip.bgcolor = bg
            try:
                status_chip.update()
            except Exception:
                pass

        notes_card = ft.Container(
            ft.Column(
                [
                    ft.Row(
                        [
                            ft.Icon(ft.Icons.NOTES_ROUNDED, size=16, color=Colors.PRIMARY),
                            ft.Text("ملاحظات الإصدار", size=12, weight=ft.FontWeight.W_700),
                        ],
                        spacing=6,
                    ),
                    notes,
                ],
                spacing=6, tight=True,
            ),
            padding=12,
            bgcolor=Colors.BACKGROUND_ALT,
            border_radius=Radius.MD,
            visible=False,
        )
        progress_card = ft.Container(
            ft.Column([progress, progress_text], spacing=6, tight=True),
            padding=12,
            bgcolor=Colors.BACKGROUND_ALT,
            border_radius=Radius.MD,
            visible=False,
        )
        header_card = ft.Container(
            ft.Row(
                [
                    ft.Container(
                        ft.Icon(ft.Icons.SYSTEM_UPDATE_ALT, size=26, color=Colors.WHITE),
                        width=54, height=54, alignment=ft.alignment.center,
                        bgcolor=Colors.PRIMARY, gradient=brand_gradient(),
                        border_radius=16, shadow=Shadow.GLOW,
                    ),
                    ft.Column(
                        [
                            ft.Text("تحديثات البرنامج", size=18, weight=ft.FontWeight.BOLD, color=Colors.WHITE),
                            ft.Text(
                                f"الإصدار المثبّت {APP_VERSION} · بناء {BUILD_NUMBER}",
                                size=12, color=ft.Colors.with_opacity(0.92, Colors.WHITE),
                            ),
                        ],
                        spacing=3, expand=True,
                    ),
                    ft.Container(
                        ft.Icon(ft.Icons.CLOUD_DOWNLOAD_OUTLINED, size=24, color=Colors.WHITE),
                        width=44, height=44, alignment=ft.alignment.center,
                        bgcolor=ft.Colors.with_opacity(0.18, Colors.WHITE), border_radius=14,
                    ),
                ],
                spacing=14, vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=18,
            border_radius=Radius.LG,
            gradient=brand_gradient(),
            shadow=Shadow.MD,
        )

        if android:
            status.expand = True
            return [
                ft.Text(f"Cashir · Android Release {APP_VERSION} · بناء {BUILD_NUMBER}", weight=ft.FontWeight.BOLD),
                ft.Row([status_chip, status]), detail, notes_card,
                ft.Row([check_btn, install_btn, cancel_btn], wrap=True),
                progress_card,
                ft.Text("يُنزَّل التحديث داخل Cashir وتُفحص بصمته وتوقيعه، ثم تؤكد التثبيت في شاشة أندرويد.", size=12),
            ]

        integrity_text = ft.Text("", size=11, color=Colors.TEXT_SECONDARY)

        async def _check_integrity(_=None):
            from nano_offline.core import integrity

            integrity_text.value = "جارٍ فحص توقيع التطبيق..."
            self.page.update()
            result = await asyncio.to_thread(integrity.verify_running_executable)
            integrity_text.value = integrity.status_label(result)
            self.page.update()

        integrity_btn = ft.OutlinedButton(
            "فحص توقيع التطبيق", icon=ft.Icons.VERIFIED_USER_OUTLINED,
            on_click=lambda e: self.page.run_task(_check_integrity),
        )

        return [
            header_card,
            ft.Container(
                ft.Column(
                    [
                        ft.Row(
                            [status_chip, status],
                            spacing=10,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        detail,
                    ],
                    spacing=8,
                    tight=True,
                ),
                padding=14,
                bgcolor=Colors.WHITE,
                border=ft.border.all(1, Colors.BORDER),
                border_radius=Radius.LG,
                shadow=Shadow.SM,
            ),
            notes_card,
            ft.Row(
                [check_btn, install_btn, cancel_btn],
                spacing=8,
                wrap=True,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            progress_card,
            ft.Container(
                ft.Column(
                    [
                        ft.Row(
                            [
                                ft.Icon(ft.Icons.SHIELD_OUTLINED, size=16, color=Colors.TEXT_SECONDARY),
                                ft.Text("التحقق من التوقيع الرقمي للتطبيق", size=12, weight=ft.FontWeight.W_600),
                            ],
                            spacing=6,
                        ),
                        ft.Row(
                            [integrity_btn, integrity_text],
                            spacing=10,
                            wrap=True,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                    ],
                    spacing=8,
                    tight=True,
                ),
                padding=12,
                bgcolor=Colors.BACKGROUND_ALT,
                border_radius=Radius.MD,
            ),
            ft.Container(
                ft.Row(
                    [
                        ft.Icon(ft.Icons.VERIFIED_USER_OUTLINED, size=16, color=Colors.SUCCESS_DARK),
                        ft.Text(
                            "أمان: لا يُثبَّت أي تحديث إلا بعد مطابقة SHA-256 (وتوقيع Ed25519 عند توفّره) "
                            "من الـRelease الرسمي فقط. يُنصح بأخذ نسخة احتياطية قبل التحديث.",
                            size=11,
                            color=Colors.TEXT_MUTED,
                            expand=True,
                        ),
                    ],
                    spacing=6,
                ),
                padding=12,
                bgcolor=Colors.SUCCESS_BG,
                border_radius=Radius.MD,
            ),
        ]

    def _section(
        self,
        title: str,
        controls: list[ft.Control],
        *,
        responsive: bool = True,
    ) -> ft.Container:
        section_icons = (
            ("المظهر", ft.Icons.DARK_MODE_OUTLINED),
            ("المستخدمون", ft.Icons.PEOPLE_ALT_OUTLINED),
            ("نسخ", ft.Icons.BACKUP_OUTLINED),
            ("التفعيل", ft.Icons.VERIFIED_USER_OUTLINED),
            ("هوية", ft.Icons.PALETTE_OUTLINED),
            ("التدقيق", ft.Icons.HISTORY),
            ("باركود", ft.Icons.QR_CODE_2_OUTLINED),
            ("الفواتير", ft.Icons.RECEIPT_LONG_OUTLINED),
            ("البيع", ft.Icons.POINT_OF_SALE_OUTLINED),
            ("المطعم", ft.Icons.RESTAURANT_OUTLINED),
            ("الجرد", ft.Icons.FACT_CHECK_OUTLINED),
            ("الصوت", ft.Icons.VOLUME_UP_OUTLINED),
            ("التقارير", ft.Icons.BAR_CHART_OUTLINED),
            ("الطوارئ", ft.Icons.WARNING_AMBER_ROUNDED),
        )
        icon = next((value for label, value in section_icons if label in title), ft.Icons.TUNE_ROUNDED)
        return ft.Container(
            ft.Column(
                [
                    ft.Row(
                        [
                            ft.Container(
                                ft.Icon(icon, size=19, color=Colors.WHITE),
                                width=40,
                                height=40,
                                alignment=ft.alignment.center,
                                bgcolor=Colors.PRIMARY,
                                gradient=brand_gradient(),
                                border_radius=13,
                                shadow=Shadow.GLOW,
                            ),
                            ft.Text(title, size=17, weight=ft.FontWeight.BOLD, expand=True),
                        ],
                        spacing=10,
                    ),
                    ft.Container(
                        height=2,
                        gradient=brand_gradient(diagonal=False),
                        border_radius=2,
                        opacity=0.30,
                    ),
                    (
                        self._settings_groups(controls)
                        if responsive
                        else ft.Column(controls, spacing=10)
                    ),
                ],
                spacing=10,
            ),
            padding=12,
            border=ft.border.all(1, Colors.BORDER_ALT),
            border_radius=16,
            bgcolor=Colors.WHITE,
            shadow=Shadow.SM,
        )

    def show_center(self, section: str | None = None):
        self.ctx.auth.require("admin")
        self._save_states = {}
        self._pending_section = section or getattr(
            self.page, "_nano_admin_section_after_rebuild", None
        )
        try:
            del self.page._nano_admin_section_after_rebuild
        except Exception:
            pass
        backups_dir = self.ctx.backup.default_dir()
        backups_dir.mkdir(parents=True, exist_ok=True)

        username = SelectAllTextField(label="اسم المستخدم")
        full_name = SelectAllTextField(label="الاسم الكامل")
        password = SelectAllTextField(label="كلمة المرور", password=True, can_reveal_password=True)
        confirm_password = SelectAllTextField(
            label="تأكيد كلمة المرور", password=True, can_reveal_password=True
        )
        role = SearchSelect(
            label="الدور",
            value="accountant",
            choices=[(k, v) for k, v in ROLE_LABELS.items()],
            allow_clear=False,
            dropdown=True,
        )
        must_change = ft.Switch(
            label="إجبار المستخدم على تغيير كلمة المرور عند أول دخول",
            value=False,
            active_color=Colors.PRIMARY,
        )
        users_search = SelectAllTextField(
            label="بحث في المستخدمين",
            hint_text="الاسم أو اسم المستخدم",
            prefix_icon=ft.Icons.SEARCH,
            border_radius=16,
            on_focus=lambda e: users_grid.disarm(),
            on_change=lambda _: refresh_users(),
        )
        permission_switches: dict[str, ft.Switch] = {}
        for cap_key, (cap_label, _group) in CAPABILITIES.items():
            permission_switches[cap_key] = ft.Switch(
                label=cap_label, value=False, active_color=Colors.PRIMARY
            )

        def apply_role_preset(role_key: str | None = None, granted=None) -> None:
            caps = granted if granted is not None else ROLE_PERMISSIONS.get(
                str(role_key or role.value or "accountant"), frozenset()
            )
            for cap_key, switch in permission_switches.items():
                switch.value = cap_key in caps

        def role_changed(_=None) -> None:
            apply_role_preset(role.value)
            self.page.update()

        role.on_change = role_changed

        access_switches = [
            sw for key, (_l, group) in CAPABILITIES.items()
            if group == "access" for sw in [permission_switches[key]]
        ]
        sensitive_switches = [
            sw for key, (_l, group) in CAPABILITIES.items()
            if group == "sensitive" for sw in [permission_switches[key]]
        ]

        def permissions_panel() -> ft.Control:
            def group(title: str, icon: str, switches: list[ft.Control]) -> ft.Control:
                return ft.Container(
                    ft.Column(
                        [
                            ft.Row(
                                [
                                    ft.Icon(icon, size=15, color=Colors.TEXT_SECONDARY),
                                    ft.Text(
                                        title, size=12,
                                        weight=ft.FontWeight.W_600,
                                        color=Colors.TEXT_SECONDARY,
                                    ),
                                ],
                                spacing=6,
                            ),
                            ft.ResponsiveRow(
                                [ft.Container(sw, col={"xs": 12, "md": 6}) for sw in switches],
                                spacing=4,
                                run_spacing=0,
                            ),
                        ],
                        spacing=6,
                    ),
                    padding=ft.padding.symmetric(horizontal=12, vertical=8),
                    border=ft.border.all(1, Colors.BORDER),
                    border_radius=Radius.MD,
                )

            return ft.Column(
                [
                    ft.Row(
                        [
                            ft.Text("الصلاحيات", size=12, weight=ft.FontWeight.W_600, color=Colors.TEXT_SECONDARY),
                            ft.Container(expand=True),
                            ft.TextButton(
                                "إرجاع صلاحيات الدور",
                                icon=ft.Icons.RESTART_ALT,
                                on_click=lambda _: (apply_role_preset(role.value), self.page.update()),
                            ),
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    group("صلاحيات الوصول", ft.Icons.KEY_OUTLINED, access_switches),
                    group("صلاحيات حساسة", ft.Icons.SHIELD_OUTLINED, sensitive_switches),
                ],
                spacing=8,
            )

        user_columns = [
            GridColumn("full_name", "الاسم", tooltip="الاسم الكامل للمستخدم"),
            GridColumn("username", "اسم المستخدم", width=160, tooltip="اسم الدخول"),
            GridColumn("role_label", "الدور", width=130, align="center", tooltip="قالب الصلاحيات"),
            GridColumn("status_label", "الحالة", width=100, align="center", kind="badge"),
            GridColumn("last_login_label", "آخر دخول", width=170, align="center"),
        ]
        users_visibility = ColumnVisibility(
            columns=user_columns,
            settings=self.ctx.settings,
            preference_key="ui.users_hidden_columns",
            auto_hidden={"last_login_label"} if (self.page.width or 1280) < 760 else set(),
            on_change=lambda: (
                users_grid.set_hidden_keys(users_visibility.hidden_keys),
                self.page.update(),
            ),
        )
        users_density = {"compact": self.ctx.settings.get("ui.users_density", "comfortable") == "compact"}

        def toggle_users_density(_=None) -> None:
            compact = not users_density["compact"]
            users_density["compact"] = compact
            users_grid.set_row_height(36 if compact else 48)
            density_button.icon = ft.Icons.DENSITY_SMALL if compact else ft.Icons.DENSITY_MEDIUM
            density_button.tooltip = "عرض مريح" if compact else "عرض مضغوط"
            self.ctx.settings.set("ui.users_density", "compact" if compact else "comfortable")
            self.page.update()

        density_button = ft.IconButton(
            icon=ft.Icons.DENSITY_SMALL if users_density["compact"] else ft.Icons.DENSITY_MEDIUM,
            tooltip="عرض مريح" if users_density["compact"] else "عرض مضغوط",
            on_click=toggle_users_density,
        )
        def focus_users_search() -> None:
            users_grid.disarm()
            try:
                users_search.focus()
            except Exception:
                pass

        users_grid_height = max(300, min(560, int((self.page.height or 760) * 0.52)))
        users_grid = DataGrid(
            columns=user_columns,
            rows=[],
            page=self.page,
            row_height=36 if users_density["compact"] else 48,
            viewport_height=users_grid_height,
            hidden_keys=users_visibility.hidden_keys,
            empty_text="لا يوجد مستخدمون بعد — أضف أول مستخدم.",
            activate_tooltip="تعديل المستخدم",
            on_row_activate=lambda row: open_user_sheet(row),
            on_row_menu=lambda row: user_row_menu(row),
            on_sort=lambda key, direction: sort_users(key, direction),
            on_search_shortcut=focus_users_search,
            on_new_shortcut=lambda: open_create_user_sheet(),
            formatter=lambda col, value, row: (
                (str(value), Colors.SUCCESS_DARK, Colors.SUCCESS_BG)
                if col.key == "status_label" and value == "نشط"
                else (str(value), Colors.DANGER_DARK, Colors.DANGER_BG)
                if col.key == "status_label"
                else None
            ),
            boxed=True,
            center_cells=True,
        )

        def _last_login_label(value) -> str:
            text = str(value or "").replace("T", " ").strip()
            return text[:16] if text else "—"

        def _user_rows() -> list[dict]:
            term = (users_search.value or "").strip().casefold()
            rows = []
            try:
                users = self.ctx.auth.list_users()
            except PermissionError:
                return []
            for user in users:
                haystack = f"{user.get('full_name') or ''} {user.get('username') or ''}".casefold()
                if term and term not in haystack:
                    continue
                rows.append({
                    **user,
                    "role_label": ROLE_LABELS.get(str(user["role"]), str(user["role"])),
                    "status_label": "نشط" if bool(user["is_active"]) else "موقوف",
                    "last_login_label": _last_login_label(user.get("last_login_at")),
                })
            return rows

        def _render_user_rows(rows: list[dict]) -> None:
            users_grid.set_rows(rows)
            if rows:
                active = sum(1 for row in rows if row.get("is_active"))
                users_grid.set_footer({
                    "full_name": f"{len(rows)} مستخدم",
                    "status_label": f"{active} نشط",
                })
            else:
                users_grid.set_footer(None)

        def sort_users(key: str | None, direction: str | None):
            rows = _user_rows()
            if key:
                rows.sort(
                    key=lambda row: str(row.get(key) or "").casefold(),
                    reverse=direction == "desc",
                )
            _render_user_rows(rows)

        def refresh_users():
            _render_user_rows(_user_rows())

        users_toolbar = ft.ResponsiveRow(
            [
                ft.Container(users_search, col={"xs": 12, "md": 6}),
                ft.Container(
                    ft.Row(
                        [
                            users_visibility.button(),
                            density_button,
                            primary_button(
                                "مستخدم جديد",
                                icon=ft.Icons.PERSON_ADD,
                                on_click=lambda _=None: open_create_user_sheet(),
                                width=None,
                                size="md",
                            ),
                        ],
                        spacing=8,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    col={"xs": 12, "md": 6},
                ),
            ],
            spacing=8,
            run_spacing=8,
        )

        editing_user: dict = {"user": None}
        user_sheet: dict = {"control": None}

        def open_user_sheet(user: dict | None = None):
            from nano_offline.components import sheets

            editing_user["user"] = user
            is_edit = user is not None
            if is_edit:
                username.value = str(user.get("username") or "")
                username.disabled = True
                full_name.value = str(user.get("full_name") or "")
                role.value = str(user.get("role") or "accountant")
                apply_role_preset(role.value, set(user.get("permissions") or ()))
                must_change.value = bool(user.get("must_change_password"))
                password.label = "كلمة مرور جديدة (اتركها فارغة للإبقاء على الحالية)"
            else:
                username.value = ""
                username.disabled = False
                full_name.value = ""
                role.value = "accountant"
                apply_role_preset("accountant")
                must_change.value = False
                password.label = "كلمة المرور"
            password.value = ""
            confirm_password.value = ""

            title = "تعديل المستخدم" if is_edit else "مستخدم جديد"
            submit_label = "حفظ التعديلات" if is_edit else "إنشاء المستخدم"

            sheet, _width = sheets.new_desktop_sheet(self.page)
            user_sheet["control"] = sheet

            def close(_=None):
                self.page.close(sheet)

            def save(_=None):
                try:
                    granted = [key for key, switch in permission_switches.items() if switch.value]
                    raw_password = password.value or ""
                    raw_confirm = confirm_password.value or ""
                    if raw_password or raw_confirm:
                        if raw_password != raw_confirm:
                            raise ValueError("تأكيد كلمة المرور غير مطابق")
                    if is_edit:
                        self.ctx.auth.update_user(
                            int(user["id"]),
                            full_name=full_name.value or "",
                            role=str(role.value or "accountant"),
                            permissions=granted,
                        )
                        if raw_password:
                            self.ctx.auth.reset_password(
                                int(user["id"]), raw_password,
                                force_change=bool(must_change.value),
                            )
                    else:
                        if not raw_password:
                            raise ValueError("كلمة المرور مطلوبة")
                        self.ctx.auth.create_user(
                            username=username.value or "",
                            full_name=full_name.value or "",
                            password=raw_password,
                            role=str(role.value or "accountant"),
                            permissions=granted,
                            must_change_password=bool(must_change.value),
                        )
                    close()
                    refresh_users()
                    self._notify("تم حفظ المستخدم", sound_kind="save")
                    self.page.update()
                except Exception as exc:
                    self._notify(str(exc), kind="error")

            sheet_w = sheets.sheet_width(self.page, cap=980)
            sheets.constrain_width(sheet, sheet_w)
            sheet_h = sheets.sheet_height(
                self.page, sheets.DETAIL_HEIGHT_RATIO, min_height=480, max_height=680
            )
            body = ft.Column(
                [
                    ft.Text("بيانات الحساب", size=12, weight=ft.FontWeight.W_600, color=Colors.TEXT_SECONDARY),
                    ft.ResponsiveRow(
                        [
                            ft.Container(full_name, col={"xs": 12, "md": 6}),
                            ft.Container(username, col={"xs": 12, "md": 6}),
                            ft.Container(role, col={"xs": 12, "md": 6}),
                            ft.Container(password, col={"xs": 12, "md": 3}),
                            ft.Container(confirm_password, col={"xs": 12, "md": 3}),
                        ],
                        spacing=10,
                        run_spacing=8,
                    ),
                    must_change,
                    ft.Divider(height=1, color=Colors.BORDER_ALT),
                    permissions_panel(),
                ],
                spacing=12,
                scroll=ft.ScrollMode.AUTO,
                expand=True,
            )
            sheet.content = sheets.sheet_frame(
                ft.Column(
                    [
                        sheets.sheet_handle(),
                        sheets.sheet_header(
                            title=title,
                            subtitle="أنشئ حسابًا وحدد صلاحياته" if not is_edit else "عدّل البيانات والدور والصلاحيات",
                            icon=ft.Icons.PERSON_ADD if not is_edit else ft.Icons.EDIT_OUTLINED,
                            on_close=close,
                        ),
                        ft.Container(body, expand=True),
                        ft.Row(
                            [
                                ft.TextButton("إلغاء", on_click=close),
                                primary_button(
                                    submit_label,
                                    icon=ft.Icons.SAVE_OUTLINED if is_edit else ft.Icons.PERSON_ADD,
                                    on_click=save,
                                    width=None,
                                ),
                            ],
                            alignment=ft.MainAxisAlignment.END,
                            spacing=8,
                        ),
                    ],
                    spacing=12,
                ),
                width=sheet_w,
                height=sheet_h,
            )
            self.page.open(sheet)

        def open_create_user_sheet(_=None):
            open_user_sheet(None)

        def reset_password_dialog(user: dict):
            from nano_offline.components import sheets

            new_field = SelectAllTextField(
                label="كلمة المرور الجديدة", password=True, can_reveal_password=True
            )
            confirm_field = SelectAllTextField(
                label="تأكيد كلمة المرور", password=True, can_reveal_password=True
            )
            force_switch = ft.Switch(
                label="إجبار التغيير عند أول دخول", value=True, active_color=Colors.PRIMARY
            )
            sheet, sheet_w = sheets.new_desktop_sheet(self.page, cap=620)
            user_sheet["control"] = sheet

            def close(_=None):
                self.page.close(sheet)

            def reset(_=None):
                try:
                    if (new_field.value or "") != (confirm_field.value or ""):
                        raise ValueError("تأكيد كلمة المرور غير مطابق")
                    self.ctx.auth.reset_password(
                        int(user["id"]), new_field.value or "",
                        force_change=bool(force_switch.value),
                    )
                    close()
                    refresh_users()
                    self._notify("تم إعادة تعيين كلمة المرور")
                    self.page.update()
                except Exception as exc:
                    self._notify(str(exc), kind="error")

            sheet.content = sheets.sheet_frame(
                ft.Column(
                    [
                        sheets.sheet_handle(),
                        sheets.sheet_header(
                            title="إعادة تعيين كلمة المرور",
                            subtitle=str(user.get("full_name") or user.get("username") or ""),
                            icon=ft.Icons.LOCK_RESET,
                            on_close=close,
                        ),
                        new_field, confirm_field, force_switch,
                        ft.Row(
                            [
                                ft.TextButton("إلغاء", on_click=close),
                                primary_button("إعادة التعيين", icon=ft.Icons.LOCK_RESET,
                                               on_click=reset, width=None),
                            ],
                            alignment=ft.MainAxisAlignment.END,
                            spacing=8,
                        ),
                    ],
                    spacing=12,
                ),
                width=sheet_w,
            )
            self.page.open(sheet)

        def confirm_delete_user(user: dict) -> None:
            name = str(user.get("full_name") or user.get("username") or "")
            dialog = ft.AlertDialog(
                modal=True,
                title=ft.Text("حذف المستخدم"),
                content=ft.Text(
                    f"سيتم حذف حساب «{name}» نهائيًا. سجلات التدقيق تبقى محفوظة، "
                    "ولا يمكن التراجع عن الحذف."
                ),
            )

            def close(_=None):
                self.page.close(dialog)

            def do_delete(_=None):
                try:
                    self.ctx.auth.delete_user(int(user["id"]))
                    close()
                    refresh_users()
                    self._notify("تم حذف المستخدم", sound_kind="delete")
                    self.page.update()
                except Exception as exc:
                    self._notify(str(exc), kind="error")

            dialog.actions = [
                ft.TextButton("إلغاء", on_click=close),
                danger_button("حذف نهائي", icon=ft.Icons.DELETE_FOREVER, on_click=do_delete),
            ]
            self.page.open(dialog)

        def user_row_menu(user: dict) -> list:
            user_id = int(user["id"])
            active = bool(user.get("is_active"))
            session = self.ctx.auth.current()

            def toggle_user():
                try:
                    self.ctx.auth.set_active(user_id, not active)
                    refresh_users()
                    self._notify("تم تفعيل المستخدم" if not active else "تم إيقاف المستخدم")
                    self.page.update()
                except Exception as exc:
                    self._notify(str(exc), kind="error")

            def unlock_user():
                try:
                    self.ctx.auth.unlock_user(user_id)
                    refresh_users()
                    self._notify("تم فكّ قفل الحساب")
                    self.page.update()
                except Exception as exc:
                    self._notify(str(exc), kind="error")

            items: list = [
                ("تعديل المستخدم", ft.Icons.EDIT_OUTLINED, lambda: open_user_sheet(user)),
                ("إعادة تعيين كلمة المرور", ft.Icons.LOCK_RESET,
                 lambda: reset_password_dialog(user)),
            ]
            if user.get("locked_until"):
                items.append(("فكّ قفل الحساب", ft.Icons.LOCK_OPEN, unlock_user))
            items.extend([
                None,
                ("إيقاف المستخدم" if active else "تفعيل المستخدم",
                 ft.Icons.BLOCK if active else ft.Icons.CHECK_CIRCLE_OUTLINE, toggle_user),
            ])
            if not session or int(session.id) != user_id:
                items.extend([
                    None,
                    ("حذف المستخدم", ft.Icons.DELETE_OUTLINE,
                     lambda: confirm_delete_user(user)),
                ])
            return items

        refresh_users()

        backup_name = SelectAllTextField(label="اسم النسخة", value="nano_backup")
        backup_info = ft.Text("", size=12, color=Colors.TEXT_SECONDARY)
        backup_grid = DataGrid(
            columns=[
                GridColumn("name", "اسم النسخة"),
                GridColumn("modified", "آخر تحديث", width=190),
                GridColumn("size", "الحجم", width=110, align="end"),
                GridColumn("status", "سلامة النسخة", width=120, align="center", kind="badge"),
            ],
            rows=[],
            viewport_height=330,
            boxed=True,
            center_cells=True,
            empty_text="لا توجد نسخ احتياطية بعد",
            activate_tooltip="إجراءات النسخة",
            # Constructor args (not post-assignment): DataGrid only reads its
            # handlers from __init__, so assigning attributes later silently
            # did nothing.
            on_sort=lambda key, direction: sort_backup_rows(key, direction),
            on_row_menu=lambda row: backup_row_menu(row),
            on_row_activate=lambda row: (
                backup_row_menu(row)[0][2]() if backup_row_menu(row) else None
            ),
            formatter=lambda col, value, row: (
                (str(value), Colors.SUCCESS_DARK, Colors.SUCCESS_BG)
                if col.key == "status" and value == "سليمة"
                else (str(value), Colors.DANGER_DARK, Colors.DANGER_BG)
                if col.key == "status" and value == "تالفة"
                else (str(value), Colors.WARNING_DARK, Colors.WARNING_BG_ALT)
                if col.key == "status"
                else None
            ),
        )
        backup_paths: dict[str, Path] = {}
        backup_rows_data: list[dict] = []

        def sort_backup_rows(key: str | None, direction: str | None):
            rows = list(backup_rows_data)
            if key:
                rows.sort(
                    key=lambda row: str(row.get(key) or "").casefold(),
                    reverse=direction == "desc",
                )
            backup_grid.set_rows(rows)

        backup_grid.on_sort = sort_backup_rows
        backup_warning_banner = ft.Container(visible=False, padding=10, border_radius=10, bgcolor=Colors.WARNING_BG, border=ft.border.all(1, Colors.WARNING))

        def _human_when(mtime: float) -> str:
            dt = datetime.fromtimestamp(mtime)
            delta = datetime.now() - dt
            if delta.days <= 0:
                hours = int(delta.total_seconds() // 3600)
                return "الآن" if hours <= 0 else f"قبل {hours} ساعة"
            if delta.days == 1:
                return "أمس"
            return f"قبل {delta.days} يوم"

        def _human_size(num_bytes: int) -> str:
            if num_bytes < 1024:
                return f"{num_bytes} B"
            kb = num_bytes / 1024
            if kb < 1024:
                return f"{kb:.0f} KB"
            return f"{kb / 1024:.1f} MB"

        def backup_row_menu(row: dict) -> list:
            path = backup_paths.get(str(row.get("name") or ""))
            if path is None:
                return []

            def restore():
                # A file still being validated in the background is fine to
                # restore: the descriptor validates it fully before any swap.
                if row.get("status") == "تالفة":
                    self._notify("لا يمكن استعادة نسخة تالفة", kind="error")
                    return
                open_restore_dialog(path)

            async def share():
                if self.native_files is None:
                    self._notify("مشاركة الملفات الأصلية غير مهيأة في هذا البناء")
                    return
                try:
                    self.ctx.backup.validate_backup(path)
                    await self.native_files.share_file(
                        str(path), mime_type="application/zip",
                        text=f"نسخة احتياطية من {branding.APP_BRAND}", subject=path.name,
                    )
                except Exception as exc:
                    self._notify(str(exc), kind="error")

            def delete():
                def confirm_delete(_=None):
                    self.page.close(dialog)
                    try:
                        path.unlink(missing_ok=True)
                        self._notify(f"تم حذف {path.name}", kind="success", sound_kind="delete")
                        refresh_backups()
                        self.page.update()
                    except Exception as exc:
                        self._notify(str(exc), kind="error")

                dialog = ft.AlertDialog(
                    modal=True,
                    title=ft.Text("حذف النسخة الاحتياطية"),
                    content=ft.Text(f"سيتم حذف {path.name} نهائيًا من هذا الجهاز. لا يمكن التراجع."),
                    actions=[
                        ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dialog)),
                        danger_button(
                            "حذف",
                            icon=ft.Icons.DELETE_OUTLINE,
                            on_click=confirm_delete,
                        ),
                    ],
                )
                self.page.open(dialog)

            return [
                ("استعادة", ft.Icons.RESTORE, restore),
                ("مشاركة", ft.Icons.SHARE_OUTLINED, share),
                None,
                ("حذف", ft.Icons.DELETE_OUTLINE, delete),
            ]

        backup_grid.activate_tooltip = "استعادة النسخة"

        def _schedule_backup_validation(pending: list[tuple[Path, tuple]]) -> None:
            """Validate new/changed backups off the UI thread, one at a time."""
            pending = [
                (path, key) for path, key in pending
                if path.name not in self._backup_validation_inflight
            ]
            if not pending:
                return
            for path, _key in pending:
                self._backup_validation_inflight.add(path.name)

            async def _validate_all() -> None:
                try:
                    for path, key in pending:
                        status = await asyncio.to_thread(self._validate_backup_status, path)
                        self._backup_validation_cache[path.name] = (key, status)
                        if len(self._backup_validation_cache) > 40:
                            for name in list(self._backup_validation_cache)[:-40]:
                                self._backup_validation_cache.pop(name, None)
                        for entry in backup_rows_data:
                            if entry.get("name") == path.name:
                                entry["status"] = status
                        try:
                            backup_grid.set_rows(list(backup_rows_data))
                            self.page.update()
                        except Exception:
                            pass
                finally:
                    for path, _key in pending:
                        self._backup_validation_inflight.discard(path.name)

            try:
                self.page.run_task(_validate_all)
            except Exception:
                for path, _key in pending:
                    self._backup_validation_inflight.discard(path.name)

        def refresh_backups():
            files = sorted(
                list(backups_dir.glob("*.nanobackup")) + list(backups_dir.glob("*.qeidbackup")),
                key=lambda p: p.stat().st_mtime if p.exists() else 0,
                reverse=True,
            )
            backup_paths.clear()
            rows = []
            pending: list[tuple[Path, tuple]] = []
            for path in files:
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                key = (float(stat.st_size), float(int(stat.st_mtime)))
                cached = self._backup_validation_cache.get(path.name)
                if cached is not None and cached[0] == key:
                    status = cached[1]
                else:
                    status = "قيد الفحص"
                    pending.append((path, key))
                backup_paths[path.name] = path
                rows.append({
                    "name": path.name,
                    "modified": _human_when(stat.st_mtime),
                    "size": _human_size(stat.st_size),
                    "status": status,
                })
            backup_rows_data[:] = rows
            backup_grid.set_rows(rows)
            _schedule_backup_validation(pending)

            cfg = self.ctx.notifications.get_config()
            backup_cfg = cfg.get("backup", {})
            remind_after = int(backup_cfg.get("remind_after_days", 7))
            last_raw = self.ctx.notifications.settings.get("last_backup_at", "")
            if not last_raw and files:
                # Covers backups that already existed before this setting was
                # introduced, or a settings reset -- fall back to the newest
                # file's own timestamp instead of wrongly claiming "never".
                last_raw = datetime.fromtimestamp(files[0].stat().st_mtime).astimezone().isoformat(timespec="seconds")
            overdue_days = None
            if bool(backup_cfg.get("enabled", True)) and last_raw:
                try:
                    overdue_days = (datetime.now().astimezone() - datetime.fromisoformat(last_raw)).days
                except ValueError:
                    overdue_days = None

            if overdue_days is not None and overdue_days >= remind_after:
                backup_warning_banner.content = ft.Row(
                    [
                        ft.Icon(ft.Icons.WARNING_AMBER_ROUNDED, color=Colors.WARNING_DARK, size=18),
                        ft.Text(f"مرّ {overdue_days} يومًا منذ آخر نسخة احتياطية — يُستحسن إنشاء نسخة جديدة.", size=12, color=Colors.WARNING_DARKER, expand=True),
                    ],
                    spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                )
                backup_warning_banner.visible = True
            else:
                backup_warning_banner.visible = False

        def _backup_target(directory: Path | None = None) -> Path:
            stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (backup_name.value or "nano_backup")).strip()
            stem = stem[:80].strip(" .") or "nano_backup"
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            return (directory or backups_dir) / f"{stem}_{stamp}.nanobackup"

        def _backup_summary(path: Path, validation) -> str:
            return (
                f"تم إنشاء {path.name} • schema {validation.schema_version} • "
                f"البصمة {validation.db_sha256[:12]}…"
            )

        async def _build_backup_file(target: Path) -> tuple[Path, object]:
            from nano_offline.components.task_progress import BACKUP_STEPS, ProgressSection

            stage_map = {
                "safety_backup": "snapshot",
                "integrity": "verify",
                "backup_hash": "verify",
                "backup_zip": "pack",
                "cleanup": "prune",
            }
            section = ProgressSection(orientation="vertical", steps=BACKUP_STEPS)
            status = ft.Text("جارٍ تجهيز النسخة الاحتياطية...", size=11, color=Colors.TEXT_SECONDARY)
            try:
                available = int(getattr(self.page, "width", 0) or 0)
            except Exception:
                available = 0
            width = 560 if available <= 0 else max(340, min(560, available - 48))
            dialog = ft.AlertDialog(
                modal=True,
                content=ft.Container(
                    ft.Column(
                        [
                            ft.Container(
                                ft.Row([
                                    ft.Container(ft.Icon(ft.Icons.CLOUD_DONE_OUTLINED,
                                                         color=Colors.WHITE, size=22),
                                                 width=44, height=44, alignment=ft.alignment.center,
                                                 bgcolor=ft.Colors.with_opacity(0.22, ft.Colors.WHITE), border_radius=14),
                                    ft.Column([
                                        ft.Text("إنشاء نسخة احتياطية", size=17, weight=ft.FontWeight.BOLD, color=Colors.WHITE),
                                        ft.Text(target.name, size=11, color=ft.Colors.with_opacity(0.9, ft.Colors.WHITE),
                                                max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                                    ], spacing=1, expand=True, tight=True),
                                ], spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                                padding=ft.padding.symmetric(horizontal=16, vertical=14),
                                gradient=ft.LinearGradient(colors=[Colors.BRAND_START, Colors.BRAND_MID, Colors.BRAND_CYAN],
                                                           begin=ft.alignment.top_left, end=ft.alignment.bottom_right),
                                border_radius=ft.border_radius.only(top_left=18, top_right=18),
                            ),
                            ft.Container(
                                ft.Row(
                                    [
                                        ft.Icon(ft.Icons.FOLDER_OPEN_OUTLINED, size=14, color=Colors.TEXT_SECONDARY),
                                        ft.Text(
                                            str(target), size=10, color=Colors.TEXT_FAINT,
                                            selectable=True, max_lines=2, overflow=ft.TextOverflow.ELLIPSIS,
                                            expand=True,
                                        ),
                                    ],
                                    spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                ),
                                padding=ft.padding.only(left=16, right=16, top=10),
                            ),
                            ft.Container(section.control, padding=ft.padding.only(left=16, right=16, top=10)),
                            ft.Container(status, padding=ft.padding.only(left=16, right=16, top=2, bottom=12)),
                        ],
                        spacing=0,
                    ),
                    width=width, bgcolor=Colors.WHITE, border_radius=18, shadow=Shadow.LG, rtl=True,
                ),
                content_padding=0,
            )
            state = {"ratio": 0.0, "stage": "snapshot", "detail": "لقطة القاعدة", "metric": "", "done": False, "error": None,
                     "_last_done": 0.0, "_last_t": 0.0}

            def _cb(stage, done, total, unit, detail=""):
                try:
                    state["stage"] = stage_map.get(str(stage), state["stage"])
                    if total and float(total) > 0:
                        state["ratio"] = max(0.0, min(1.0, float(done) / float(total)))
                    import time as _t
                    now = _t.monotonic()
                    prev_done = float(state.get("_last_done") or 0); prev_t = float(state.get("_last_t") or now)
                    dt = max(now - prev_t, 1e-6)
                    if float(done) >= prev_done and unit == "bytes":
                        speed = (float(done) - prev_done) / dt
                        if speed > 0:
                            state["metric"] = f"{speed/1048576:.1f} MB/ث"
                    state["_last_done"] = float(done); state["_last_t"] = now
                    state["detail"] = detail or ""
                except Exception:
                    pass

            async def _pump() -> None:
                import asyncio as _a
                while not state["done"] and state["error"] is None and getattr(dialog, "open", True):
                    section.render(
                        ratio=float(state["ratio"]),
                        indeterminate=state["ratio"] <= 0 and state["error"] is None,
                        stage_key=str(state["stage"]),
                        title=next((l for k, l, _i in BACKUP_STEPS if k == state["stage"]), "جارٍ العمل..."),
                        detail=str(state["detail"]), metric=str(state["metric"]),
                    )
                    try:
                        self.page.update()
                    except Exception:
                        pass
                    await _a.sleep(0.12)

            self.page.open(dialog)
            self.page.run_task(_pump)
            try:
                result = await asyncio.to_thread(
                    self.ctx.backup.create_backup, target, progress=_cb
                )
                state["stage"] = "verify"
                state["detail"] = "التحقق من سلامة النسخة..."
                validation = await asyncio.to_thread(self.ctx.backup.validate_backup, result)
                state.update({"done": True, "ratio": 1.0})
                section.render(
                    ratio=1.0, stage_key="prune",
                    title="تم إنشاء النسخة الاحتياطية",
                    detail="اكتملت العملية بنجاح", metric="",
                    states={key: "done" for key, _l, _i in BACKUP_STEPS},
                )
                status.value = "تم ✓"
                status.color = Colors.SUCCESS_DARK
                try:
                    self.page.update()
                except Exception:
                    pass
                await asyncio.sleep(1.1)
                return result, validation
            except Exception as exc:
                state.update({"error": str(exc), "done": True})
                section.render(
                    ratio=float(state["ratio"]), indeterminate=False,
                    stage_key="snapshot", title="تعذّر إنشاء النسخة", detail=str(exc), metric="",
                    states={"snapshot": "error", "verify": "pending", "pack": "pending", "prune": "pending"},
                )
                status.value = str(exc)
                status.color = Colors.DANGER_DARK
                try:
                    self.page.update()
                except Exception:
                    pass
                await asyncio.sleep(2.0)
                raise
            finally:
                try:
                    self.page.close(dialog)
                except Exception:
                    pass

        async def _finalize_backup() -> None:
            keep = backup_settings.retention_count(self.ctx.settings)
            if keep > 0:
                await asyncio.to_thread(self.ctx.backup.prune_backups, backups_dir, keep)
            # Resets the "لم يتم إنشاء نسخة احتياطية" / "حان وقت نسخة جديدة"
            # smart-notification rule so it doesn't immediately re-fire.
            self.ctx.notifications.record_backup_completed()
            refresh_backups()
            self.page.update()

        async def _create_backup_file() -> Path:
            result, validation = await _build_backup_file(_backup_target())
            await _finalize_backup()
            backup_info.value = _backup_summary(result, validation)
            self.page.update()
            return result

        async def make_backup(_):
            if self.native_files is None:
                try:
                    await _create_backup_file()
                    self._notify("تم إنشاء النسخة الاحتياطية بنجاح")
                except Exception as exc:
                    self._notify(str(exc), kind="error")
                return

            try:
                temp_dir = Path(tempfile.mkdtemp(prefix="nano_backup_save_"))
            except Exception as exc:
                self._notify(str(exc), kind="error")
                return
            try:
                result, validation = await _build_backup_file(_backup_target(temp_dir))
                picked = await self.native_files.save_file(
                    str(result),
                    filename=result.name,
                    dialog_title="حفظ النسخة الاحتياطية",
                    initial_directory=str(backups_dir),
                )
                if not picked:
                    self._notify("تم إلغاء حفظ النسخة الاحتياطية", kind="warning")
                    return
                saved_name = str(picked.get("name") or result.name)
                saved_path = str(picked.get("path") or "")
                if saved_path and "://" not in saved_path:
                    validation = await asyncio.to_thread(
                        self.ctx.backup.validate_backup, Path(saved_path)
                    )
                await _finalize_backup()
                backup_info.value = (
                    f"تم حفظ {saved_name} • schema {validation.schema_version} • "
                    f"البصمة {validation.db_sha256[:12]}…"
                )
                self.page.update()
                self._notify("تم حفظ النسخة الاحتياطية بنجاح")
            except Exception as exc:
                self._notify(str(exc), kind="error")
            finally:
                await asyncio.to_thread(shutil.rmtree, temp_dir, True)

        async def make_and_share_backup(_):
            try:
                result = await _create_backup_file()
                if self.native_files is None:
                    self._notify(f"تم إنشاء النسخة محليًا: {result.name}")
                    return
                shared = await self.native_files.share_file(
                    str(result),
                    mime_type="application/zip",
                    text=f"نسخة احتياطية من {branding.APP_BRAND}",
                    subject=result.name,
                )
                if not shared:
                    self._notify(f"تم إنشاء النسخة محليًا: {result.name}")
            except Exception as exc:
                self._notify(str(exc), kind="error")

        def open_restore_dialog(path: str | Path, *, external_name: str | None = None):
            # The unified flow window handles validation, the safety backup,
            # the swap and the accounting rebuild with live progress.
            self._restore_flow.open(path, external_name=external_name)

        async def import_external_backup(_):
            if self._restore_flow.active:
                self._notify("يوجد استيراد/استرجاع قيد التنفيذ بالفعل", kind="warning")
                return
            if self.native_files is None:
                self._notify("استيراد الملفات الأصلي غير مهيأ في هذا البناء")
                return
            try:
                # Android document providers are inconsistent with custom file
                # extensions, so open all files and let the flow validate the
                # container itself while copying it into local storage.
                picked = await self.native_files.pick_file(
                    extensions=None,
                    dialog_title=f"اختر النسخة الاحتياطية لـ {branding.APP_NAME_AR}",
                )
                if not picked:
                    return
                source = Path(str(picked["path"]))
                original_name = str(picked.get("name") or source.name or "imported_backup")
                self._restore_flow.open(source, external_name=original_name, copy_source=True)
            except Exception as exc:
                self._notify_error(str(exc))

        # License details are private and masked by default. The key stays
        # hidden, and the full device ID is only shown on explicit reveal.
        license_key = SelectAllTextField(label="مفتاح الترخيص", password=True, can_reveal_password=True)
        license_state = ft.Text("", size=12)
        license_days = ft.Text("", size=11, color=Colors.TEXT_SECONDARY)
        license_device = ft.Text("", size=11, color=Colors.TEXT_SECONDARY, selectable=False)
        activation_progress = ft.ProgressBar(visible=False)
        activation_button = primary_button("تفعيل الترخيص", icon=ft.Icons.VERIFIED_USER, width=None, size="md")

        _license_raw = {"device": ""}
        _license_reveal = {"on": False}

        def _mask_secret(value: str) -> str:
            if not value:
                return ""
            if len(value) <= 10:
                return "•" * len(value)
            return f"{value[:4]}••••••••{value[-4:]}"

        def _apply_license_visibility():
            revealed = _license_reveal["on"]
            device = _license_raw["device"]
            license_device.value = "معرّف الجهاز: " + (device if revealed else _mask_secret(device))
            license_device.selectable = revealed
            license_reveal_button.icon = ft.Icons.VISIBILITY_OFF_OUTLINED if revealed else ft.Icons.VISIBILITY_OUTLINED
            license_reveal_button.tooltip = "إخفاء بيانات الترخيص" if revealed else "إظهار بيانات الترخيص (خاصة)"

        def toggle_license_reveal(_):
            _license_reveal["on"] = not _license_reveal["on"]
            _apply_license_visibility()
            self.page.update()

        license_reveal_button = ft.IconButton(
            icon=ft.Icons.VISIBILITY_OUTLINED,
            icon_size=16,
            icon_color=Colors.TEXT_FAINT,
            tooltip="إظهار بيانات الترخيص (خاصة)",
            on_click=toggle_license_reveal,
            width=28,
            height=28,
        )

        def refresh_license():
            status = self.ctx.license.status()
            _license_raw["device"] = status.device_id or ""
            if status.valid:
                license_state.value = f"ترخيص كاشير مفعل • {status.edition or 'standard'} • الانتهاء {status.expires_at or 'دائم/غير محدد'}"
                license_state.color = Colors.SUCCESS_DARK
            else:
                license_state.value = f"غير صالح/غير مفعل • {status.reason or ''}"
                license_state.color = Colors.DANGER_DARKER
            try:
                exp = (status.expires_at or "")[:10]
                if status.valid and exp:
                    days = (datetime.fromisoformat(exp).date() - datetime.now().date()).days
                    if days < 0:
                        license_days.value = "انتهى الترخيص"
                        license_days.color = Colors.DANGER_DARKER
                    else:
                        license_days.value = f"متبقٍ {days} يومًا على انتهاء الترخيص"
                        license_days.color = Colors.WARNING_DARKER if days <= 30 else Colors.TEXT_SECONDARY
                elif status.valid:
                    license_days.value = "ترخيص دائم/غير محدد"
                    license_days.color = Colors.TEXT_SECONDARY
                else:
                    license_days.value = ""
            except Exception:
                license_days.value = ""
            _apply_license_visibility()

        async def activate(_):
            activation_button.disabled = True
            activation_progress.visible = True
            self.page.update()
            try:
                status = await asyncio.to_thread(self.ctx.license.activate_online, license_key.value or "", APP_VERSION)
                refresh_license()
                self._notify("تم تفعيل كاشير بنجاح" if status.valid else (status.reason or "فشل التفعيل"))
            except Exception as exc:
                self._notify(str(exc), kind="error")
            finally:
                activation_button.disabled = False
                activation_progress.visible = False
                self.page.update()

        activation_button.on_click = activate
        refresh_license()

        async def revalidate_online(_=None):
            try:
                status = await asyncio.to_thread(self.ctx.license.revalidate)
                refresh_license()
                if status.valid:
                    self._notify("تم التحقق من الترخيص عبر الإنترنت")
                else:
                    self._notify(status.reason or "الترخيص غير صالح", kind="error")
            except Exception as exc:
                self._notify(str(exc), kind="error")
            self.page.update()

        async def open_support(_=None):
            try:
                url = await asyncio.to_thread(self.ctx.license.support_bot_url)
            except Exception:
                url = ""
            if url:
                try:
                    self.page.launch_url(url)
                except Exception:
                    pass
            else:
                self._notify("تعذّر تحديد رابط الدعم", kind="warning")

        # --- Branding: company name/currency + logo + shared brand accent.
        # Printed documents (invoices, statements, barcode labels) all read
        # these from the `settings` table via DocumentService._shell(), so
        # saving here changes every future printed/PDF document immediately
        # -- no restart needed.
        brand_settings = self.ctx.settings.get_all()
        brand_state = {
            "color": normalize_brand_accent(brand_settings.get("invoice_color")),
            "logo": brand_settings.get("company_logo") or "",
            "style": normalize_brand_style(brand_settings.get("ui.brand_style")),
        }
        brand_presets = list(BRAND_PRESETS)
        if brand_state["color"].upper() not in {color for color, _label in brand_presets}:
            brand_presets.append((brand_state["color"], "اللون المحفوظ"))

        company_name_field = SelectAllTextField(label="اسم الشركة/المتجر", value=brand_settings.get("company_name") or branding.DEFAULT_COMPANY_NAME)
        currency_field = SelectAllTextField(label="العملة المخزَّنة (الأساس)", value=brand_settings.get("currency") or "USD", read_only=True, tooltip="كل الأسعار تُخزَّن داخليًا بهذه العملة، ولا يمكن تغييرها من هنا")
        display_currency_value = currency.get_display_currency(self.ctx.settings)
        SYMBOL_BY_DISPLAY_CURRENCY = {
            currency.DISPLAY_CURRENCY_SYP: currency.DEFAULT_DISPLAY_SYMBOL,
            currency.DISPLAY_CURRENCY_USD: currency.DEFAULT_USD_DISPLAY_SYMBOL,
        }
        display_currency_field = SegmentedToggle(
            options=[
                SegmentOption(currency.DISPLAY_CURRENCY_SYP, "الليرة السورية", ft.Icons.CURRENCY_EXCHANGE),
                SegmentOption(currency.DISPLAY_CURRENCY_USD, "الدولار الأمريكي", ft.Icons.ATTACH_MONEY),
            ],
            value=display_currency_value,
        )
        # The symbol is no longer a separate field the admin types in --
        # each currency has one conventional symbol, so picking the
        # currency above picks its symbol automatically. This just shows
        # which one will be used.
        symbol_preview = ft.Text(
            f"سيظهر بجانب المبالغ الرمز: {SYMBOL_BY_DISPLAY_CURRENCY[display_currency_value]}",
            size=11, color=Colors.TEXT_FAINT,
        )
        display_currency_group = ft.Column(
            [
                ft.Text("العملة المعروضة في الشاشات والفواتير", size=12, color=Colors.TEXT_MUTED_DARK, weight=ft.FontWeight.W_600),
                display_currency_field,
                symbol_preview,
            ],
            spacing=6,
        )
        exchange_rate_field = SelectAllTextField(
            label="سعر صرف الدولار (ل.س لكل 1$)",
            value=brand_settings.get(currency.EXCHANGE_RATE_KEY) or str(int(currency.DEFAULT_EXCHANGE_RATE)),
            keyboard_type=ft.KeyboardType.NUMBER,
            hint_text="مثال: 13500",
            visible=display_currency_value == currency.DISPLAY_CURRENCY_SYP,
        )

        def _decimals_dropdown(label: str, field: str) -> ft.Dropdown:
            return ft.Dropdown(
                label=label,
                value=precision_settings.raw(brand_settings, field),
                options=[ft.dropdown.Option(key, text) for key, text in precision_settings.CHOICES],
                filled=True,
                bgcolor=Colors.BACKGROUND_ALT,
            )

        price_decimals_field = _decimals_dropdown("مراتب الكسر — سعر الوحدة", "price")
        qty_decimals_field = _decimals_dropdown("مراتب الكسر — الكمية", "qty")
        total_decimals_field = _decimals_dropdown("مراتب الكسر — الإجمالي", "total")
        business_type_field = ft.Dropdown(
            label="نوع النشاط",
            value=business_profile.business_type(brand_settings),
            options=[
                ft.dropdown.Option(key, data["label"])
                for key, data in business_profile.BUSINESS_TYPES.items()
            ],
            filled=True,
            bgcolor=Colors.BACKGROUND_ALT,
        )
        business_phone_field = SelectAllTextField(
            label="هاتف المتجر (اختياري)",
            value=brand_settings.get(business_profile.BUSINESS_PHONE_KEY) or "",
        )
        business_address_field = SelectAllTextField(
            label="عنوان المتجر (اختياري)",
            value=brand_settings.get(business_profile.BUSINESS_ADDRESS_KEY) or "",
        )
        business_tax_number_field = SelectAllTextField(
            label="الرقم الضريبي / السجل التجاري (اختياري)",
            value=brand_settings.get(business_profile.BUSINESS_TAX_NUMBER_KEY) or "",
        )
        business_profile_preview = ft.Text("", size=11, color=Colors.TEXT_FAINT)

        def refresh_business_profile_preview(_=None):
            labels = business_profile.labels_for_type(business_type_field.value)
            business_profile_preview.value = (
                f"سيظهر: {labels['sale_title']} · عمود البنود: {labels['item_label']} · "
                f"الكمية: {labels['quantity_label']} · {labels['customer_label']} · "
                f"{labels['reference_label']}"
            )
            if _ is not None:
                self.page.update()

        business_type_field.on_change = refresh_business_profile_preview
        refresh_business_profile_preview()

        def display_currency_changed(_):
            is_syp = display_currency_field.value == currency.DISPLAY_CURRENCY_SYP
            exchange_rate_field.visible = is_syp
            symbol_preview.value = f"سيظهر بجانب المبالغ الرمز: {SYMBOL_BY_DISPLAY_CURRENCY[display_currency_field.value]}"
            self._mark_settings_dirty("branding")
            self.page.update()

        display_currency_field.on_change = display_currency_changed
        logo_preview = ft.Container(
            content=ft.Image(src_base64=brand_state["logo"].split(",", 1)[1], fit=ft.ImageFit.CONTAIN) if brand_state["logo"] and "," in brand_state["logo"] else ft.Icon(ft.Icons.IMAGE_OUTLINED, color=Colors.TEXT_FAINT, size=28),
            width=90, height=60, alignment=ft.alignment.center, bgcolor=Colors.BACKGROUND, border=ft.border.all(1, Colors.BORDER_ALT), border_radius=10,
        )
        swatch_boxes: dict[str, tuple[ft.Container, ft.Container, ft.Text]] = {}
        brand_preview_name = ft.Text("", size=13, weight=ft.FontWeight.BOLD, color=Colors.TEXT_PRIMARY)
        brand_preview_primary = ft.Container(
            ft.Text("إجراء أساسي", size=11, weight=ft.FontWeight.BOLD, color=Colors.WHITE),
            padding=ft.padding.symmetric(horizontal=14, vertical=8),
            border_radius=Radius.MD,
        )
        brand_preview_selected = ft.Container(
            ft.Text("عنصر محدد", size=11, weight=ft.FontWeight.W_600),
            padding=ft.padding.symmetric(horizontal=12, vertical=7),
            border_radius=Radius.MD,
        )
        brand_style_toggle = SegmentedToggle(
            options=[
                SegmentOption("gradient", "متدرّج"),
                SegmentOption("solid", "مشبع (لون صريح)"),
            ],
            value=brand_state["style"],
        )

        def update_brand_preview():
            accent = brand_state["color"]
            selected_name = next(
                (label for color, label in brand_presets if color.upper() == accent.upper()),
                "لون مخصص",
            )
            style_label = "مشبع" if brand_state["style"] == "solid" else "متدرّج"
            brand_preview_name.value = f"معاينة الهوية — {selected_name} · {style_label}"
            # Live preview reflects the *picked* accent + style (not the saved
            # one) using the same helpers as every real surface.
            brand_preview_primary.gradient = tile_gradient(accent, style=brand_state["style"])
            brand_preview_primary.bgcolor = None if brand_state["style"] == "solid" else accent
            brand_preview_selected.bgcolor = tint(accent, 0.90)
            brand_preview_selected.border = ft.border.all(1, tint(accent, 0.68))
            brand_preview_selected.content.color = shade(accent, 0.20)

        def on_brand_style_change(_=None):
            brand_state["style"] = normalize_brand_style(brand_style_toggle.value)
            update_brand_preview()
            self._mark_settings_dirty("branding")
            self.page.update()

        brand_style_toggle.on_change = on_brand_style_change

        def update_swatch_styles():
            for hexcode, (box, marker, label) in swatch_boxes.items():
                selected = hexcode == brand_state["color"]
                box.border = ft.border.all(2 if selected else 1, hexcode if selected else Colors.BORDER_ALT)
                box.bgcolor = Colors.BACKGROUND_ALT if selected else Colors.WHITE
                marker.content = ft.Icon(ft.Icons.CHECK, color=Colors.WHITE, size=14) if selected else None
                label.weight = ft.FontWeight.BOLD if selected else ft.FontWeight.W_500

        def pick_color(hexcode: str):
            def handler(_):
                brand_state["color"] = hexcode
                update_swatch_styles()
                update_brand_preview()
                self._mark_settings_dirty("branding")
                self.page.update()
            return handler

        def swatch(hexcode: str, label: str) -> ft.Container:
            marker = ft.Container(
                width=30,
                height=30,
                alignment=ft.alignment.center,
                bgcolor=hexcode,
                border_radius=15,
            )
            label_text = ft.Text(label, size=11, color=Colors.TEXT_PRIMARY, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
            box = ft.Container(
                ft.Row([marker, label_text], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                padding=8,
                border_radius=Radius.MD,
                tooltip=label,
                ink=True,
                on_click=pick_color(hexcode),
            )
            swatch_boxes[hexcode] = (box, marker, label_text)
            return box

        async def pick_logo(_):
            if self.native_files is None:
                self._notify("اختيار الشعار غير مهيأ في هذا البناء")
                return
            try:
                picked = await self.native_files.pick_file(extensions=["png", "jpg", "jpeg"], dialog_title="اختر شعار الشركة")
                if not picked:
                    return
                source = Path(str(picked["path"]))
                raw = await asyncio.to_thread(source.read_bytes)
                if len(raw) > 900_000:
                    self._notify("الصورة كبيرة جدًا (الحد 900 كيلوبايت) — اختر صورة أصغر")
                    return
                ext = source.suffix.lower().lstrip(".") or "png"
                mime = "image/png" if ext == "png" else "image/jpeg"
                b64 = base64.b64encode(raw).decode("ascii")
                brand_state["logo"] = f"data:{mime};base64,{b64}"
                logo_preview.content = ft.Image(src_base64=b64, fit=ft.ImageFit.CONTAIN)
                self._mark_settings_dirty("branding")
                self.page.update()
            except Exception as exc:
                self._notify(str(exc), kind="error")

        def clear_logo(_):
            brand_state["logo"] = ""
            logo_preview.content = ft.Icon(ft.Icons.IMAGE_OUTLINED, color=Colors.TEXT_FAINT, size=28)
            self._mark_settings_dirty("branding")
            self.page.update()

        def save_branding(_):
            try:
                if not (company_name_field.value or "").strip():
                    self._notify("أدخل اسم الشركة")
                    return False
                rate_text = (exchange_rate_field.value or "").replace(",", "").strip()
                try:
                    rate_value = float(rate_text)
                except ValueError:
                    rate_value = 0
                if rate_value <= 0:
                    self._notify("سعر الصرف يجب أن يكون رقمًا أكبر من صفر")
                    return False
                self.ctx.settings.set_many({
                    "company_name": (company_name_field.value or branding.DEFAULT_COMPANY_NAME).strip(),
                    "currency": (currency_field.value or "USD").strip(),
                    currency.DISPLAY_CURRENCY_KEY: display_currency_field.value or currency.DEFAULT_DISPLAY_CURRENCY,
                    currency.EXCHANGE_RATE_KEY: str(rate_value),
                    currency.DISPLAY_SYMBOL_KEY: currency.DEFAULT_DISPLAY_SYMBOL,
                    currency.USD_DISPLAY_SYMBOL_KEY: currency.DEFAULT_USD_DISPLAY_SYMBOL,
                    precision_settings.SETTING_PRICE: price_decimals_field.value or precision_settings.AUTO,
                    precision_settings.SETTING_QTY: qty_decimals_field.value or precision_settings.AUTO,
                    precision_settings.SETTING_TOTAL: total_decimals_field.value or precision_settings.AUTO,
                    "invoice_color": brand_state["color"],
                    "ui.brand_style": brand_state["style"],
                    "company_logo": brand_state["logo"] or None,
                    business_profile.BUSINESS_TYPE_KEY: (
                        business_type_field.value or business_profile.DEFAULT_BUSINESS_TYPE
                    ),
                    business_profile.BUSINESS_PHONE_KEY: (business_phone_field.value or "").strip(),
                    business_profile.BUSINESS_ADDRESS_KEY: (business_address_field.value or "").strip(),
                    business_profile.BUSINESS_TAX_NUMBER_KEY: (business_tax_number_field.value or "").strip(),
                })
                exchange_rate_field.value = str(rate_value)
                # Emit the change through the single-source setters so the
                # status bar and every live surface update immediately.
                try:
                    currency.set_display_currency(
                        self.ctx.settings,
                        display_currency_field.value or currency.DEFAULT_DISPLAY_CURRENCY,
                    )
                    currency.set_exchange_rate(self.ctx.settings, rate_value)
                except Exception:
                    pass
                set_brand_accent(brand_state["color"])
                set_brand_style(brand_state["style"])
                self._notify("تم حفظ الهوية وتطبيق لونها على الواجهة والمستندات", kind="success")
                self._mark_settings_saved("branding")
                self._apply_theme_changed()
                return True
            except Exception as exc:
                self._notify(str(exc), kind="error")
                return False

        update_swatch_styles()
        update_brand_preview()

        # --- Barcode/QR system: generation defaults, validation strictness,
        # printed-label layout, and POS scan feedback -- all admin-tunable
        # and read via core.barcode_settings everywhere else in the app
        # (item editor, label printing, POS scanning), so a change here
        # takes effect immediately with no restart.
        bset = self.ctx.settings

        barcode_kind_field = SegmentedToggle(
            options=[SegmentOption(k, v) for k, v in barcode_settings.KIND_LABELS.items()],
            value=barcode_settings.default_kind(bset),
        )
        barcode_prefix_field = SelectAllTextField(
            label="بادئة داخلية لأكواد EAN-13 المولّدة (اختياري)",
            value=barcode_settings.internal_prefix(bset),
            hint_text="مثال: 20 — الأرقام 20-29 محجوزة عادة للاستخدام الداخلي",
            keyboard_type=ft.KeyboardType.NUMBER,
        )
        barcode_auto_generate_switch = ft.Switch(
            label="توليد باركود تلقائيًا عند حفظ مادة بلا باركود",
            value=barcode_settings.auto_generate_enabled(bset),
        )
        barcode_similar_switch = ft.Switch(
            label="تنبيه عند تشابه الباركود مع مادة أخرى",
            value=barcode_settings.similar_warning_enabled(bset),
        )
        barcode_checksum_switch = ft.Switch(
            label="تنبيه عند خطأ رقم التحقق (checksum) لأكواد EAN/UPC",
            value=barcode_settings.checksum_warning_enabled(bset),
        )
        barcode_layout_field = SegmentedToggle(
            options=[SegmentOption(k, v) for k, v in barcode_settings.LABEL_LAYOUT_LABELS.items()],
            value=barcode_settings.label_layout(bset),
        )
        barcode_roll_width_field = SegmentedToggle(
            options=[SegmentOption(k, v) for k, v in barcode_settings.LABEL_ROLL_WIDTH_LABELS.items()],
            value=barcode_settings.label_roll_width(bset),
        )
        barcode_columns_field = SegmentedToggle(
            options=[SegmentOption(str(n), f"{n} أعمدة") for n in barcode_settings.VALID_LABEL_COLUMNS],
            value=str(barcode_settings.label_columns(bset)),
        )
        barcode_size_field = SegmentedToggle(
            options=[SegmentOption(k, v) for k, v in barcode_settings.LABEL_SIZE_LABELS.items()],
            value=barcode_settings.label_size(bset),
        )
        barcode_show_price_switch = ft.Switch(
            label="إظهار سعر البيع داخل الملصق افتراضيًا",
            value=barcode_settings.label_show_price(bset),
        )
        barcode_show_company_switch = ft.Switch(
            label="إظهار اسم الشركة داخل كل ملصق افتراضيًا",
            value=barcode_settings.label_show_company(bset),
        )
        # Sheet-only controls (columns/size) hide when the roll profile is
        # selected -- a thermal roll is always one continuous strip, so
        # "columns" and a fixed sticker size don't apply to it.
        barcode_sheet_only_box = ft.Column(
            [
                ft.Text("عدد الأعمدة", size=11, color=Colors.TEXT_SECONDARY),
                barcode_columns_field,
                ft.Text("حجم الملصق", size=11, color=Colors.TEXT_SECONDARY),
                barcode_size_field,
            ],
            spacing=8, visible=barcode_layout_field.value == "sheet",
        )
        barcode_roll_only_box = ft.Column(
            [
                ft.Text("عرض اللفة", size=11, color=Colors.TEXT_SECONDARY),
                barcode_roll_width_field,
            ],
            spacing=8, visible=barcode_layout_field.value == "roll",
        )

        def on_barcode_layout_change(_=None) -> None:
            barcode_sheet_only_box.visible = barcode_layout_field.value == "sheet"
            barcode_roll_only_box.visible = barcode_layout_field.value == "roll"
            barcode_sheet_only_box.update()
            barcode_roll_only_box.update()

        barcode_layout_field.on_change = on_barcode_layout_change
        barcode_show_text_switch = ft.Switch(
            label="إظهار الرقم أسفل شريط الباركود",
            value=barcode_settings.label_show_text(bset),
        )
        barcode_price_qr_switch = ft.Switch(
            label="تفعيل رمز QR للسعر افتراضيًا عند الطباعة",
            value=barcode_settings.label_price_qr_default(bset),
        )
        barcode_scan_feedback_field = SegmentedToggle(
            options=[SegmentOption(k, v) for k, v in barcode_settings.SCAN_FEEDBACK_LABELS.items()],
            value=barcode_settings.scan_feedback_mode(bset),
        )
        barcode_scan_gap_field = SegmentedToggle(
            options=[
                SegmentOption("40", "سريع (40ms)"),
                SegmentOption("60", "عادي (60ms)"),
                SegmentOption("90", "بطيء (90ms)"),
                SegmentOption("130", "بطيء جدًا (130ms)"),
            ],
            value=str(grid_settings.scan_gap_ms(bset)),
        )

        barcode_preview = ft.Container(
            padding=10, bgcolor=Colors.BACKGROUND, border=ft.border.all(1, Colors.BORDER_ALT), border_radius=10,
            alignment=ft.alignment.center,
        )

        def _bars_preview(data: str, width: int, height: int, show_text: bool) -> ft.Control:
            # Rendered with plain Flet Container "rects" (not the SVG string
            # from core.barcode128, which is print-HTML output only) --
            # Flet's Image control has no built-in SVG renderer, so this
            # redraws the same bar-width table as thin colored bars for an
            # honest live in-app preview.
            bars = code128b_bars(data)
            total_units = sum(w for w, _ in bars) or 1
            unit = width / total_units
            text_h = 14 if show_text else 0
            bar_h = height - text_h
            bar_controls = []
            for w, is_bar in bars:
                px_w = max(0.4, w * unit)
                bar_controls.append(
                    ft.Container(width=px_w, height=bar_h, bgcolor=Colors.TEXT_PRIMARY if is_bar else "transparent")
                )
            column_children: list[ft.Control] = [ft.Row(bar_controls, spacing=0, tight=True)]
            if show_text:
                column_children.append(ft.Text(data, size=10, font_family="monospace", color=Colors.TEXT_PRIMARY))
            return ft.Container(
                ft.Column(column_children, spacing=2, horizontal_alignment=ft.CrossAxisAlignment.CENTER, tight=True),
                width=width, bgcolor=Colors.WHITE, padding=4,
            )

        def refresh_barcode_preview() -> None:
            width, height = barcode_settings.LABEL_SIZE_DIMENSIONS.get(barcode_size_field.value or "medium", (210, 54))
            sample = barcode_quality.generate_barcode_value(
                barcode_kind_field.value or "EAN13",
                prefix=(barcode_prefix_field.value or "") if barcode_kind_field.value == "EAN13" else None,
            )
            if barcode_kind_field.value == "QR":
                code_preview = ft.Column(
                    [ft.Icon(ft.Icons.QR_CODE_2, size=48, color=Colors.TEXT_SECONDARY), ft.Text(sample, size=11, color=Colors.TEXT_SECONDARY)],
                    spacing=4, horizontal_alignment=ft.CrossAxisAlignment.CENTER, tight=True,
                )
            else:
                code_preview = _bars_preview(sample, width, height, bool(barcode_show_text_switch.value))
            preview_parts: list[ft.Control] = []
            if barcode_show_company_switch.value:
                preview_parts.append(
                    ft.Text(
                        (company_name_field.value or branding.DEFAULT_COMPANY_NAME).strip(),
                        size=8, color=Colors.TEXT_SECONDARY, max_lines=1,
                    )
                )
            preview_parts.extend([
                ft.Text("مادة تجريبية", size=10, weight=ft.FontWeight.W_600, color=Colors.TEXT_PRIMARY),
                code_preview,
            ])
            if barcode_show_price_switch.value:
                preview_parts.append(
                    ft.Text(
                        currency.format_amount(
                            1250,
                            rate=currency.get_exchange_rate(self.ctx.settings),
                            symbol=currency.get_display_symbol(self.ctx.settings),
                            decimals=0,
                        ),
                        size=10, weight=ft.FontWeight.BOLD, color=Colors.PRIMARY,
                    )
                )
            barcode_preview.content = ft.Container(
                ft.Column(
                    preview_parts,
                    spacing=2,
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    tight=True,
                ),
                width=width + 20,
                padding=8,
                bgcolor=Colors.WHITE,
                border=ft.border.all(1, Colors.BORDER),
                border_radius=8,
            )
            if barcode_preview.page is not None:
                barcode_preview.update()

        def barcode_control_changed(_=None) -> None:
            refresh_barcode_preview()
            self.page.update()

        barcode_kind_field.on_change = barcode_control_changed
        barcode_prefix_field.on_change = barcode_control_changed
        barcode_size_field.on_change = barcode_control_changed
        barcode_show_text_switch.on_change = barcode_control_changed
        barcode_show_price_switch.on_change = barcode_control_changed
        barcode_show_company_switch.on_change = barcode_control_changed
        company_name_field.on_change = barcode_control_changed
        refresh_barcode_preview()

        def save_barcode_settings(_):
            try:
                self.ctx.settings.set_many({
                    barcode_settings.KIND_KEY: barcode_kind_field.value or barcode_settings.DEFAULT_KIND,
                    barcode_settings.PREFIX_KEY: (barcode_prefix_field.value or "").strip(),
                    barcode_settings.AUTO_GENERATE_KEY: "1" if barcode_auto_generate_switch.value else "0",
                    barcode_settings.SIMILAR_WARNING_KEY: "1" if barcode_similar_switch.value else "0",
                    barcode_settings.CHECKSUM_WARNING_KEY: "1" if barcode_checksum_switch.value else "0",
                    barcode_settings.LABEL_LAYOUT_KEY: barcode_layout_field.value or barcode_settings.DEFAULT_LABEL_LAYOUT,
                    barcode_settings.LABEL_ROLL_WIDTH_KEY: barcode_roll_width_field.value or barcode_settings.DEFAULT_LABEL_ROLL_WIDTH,
                    barcode_settings.LABEL_COLUMNS_KEY: barcode_columns_field.value or str(barcode_settings.DEFAULT_LABEL_COLUMNS),
                    barcode_settings.LABEL_SIZE_KEY: barcode_size_field.value or barcode_settings.DEFAULT_LABEL_SIZE,
                    barcode_settings.LABEL_SHOW_TEXT_KEY: "1" if barcode_show_text_switch.value else "0",
                    barcode_settings.LABEL_PRICE_QR_KEY: "1" if barcode_price_qr_switch.value else "0",
                    barcode_settings.LABEL_SHOW_PRICE_KEY: "1" if barcode_show_price_switch.value else "0",
                    barcode_settings.LABEL_SHOW_COMPANY_KEY: "1" if barcode_show_company_switch.value else "0",
                    barcode_settings.SCAN_FEEDBACK_KEY: barcode_scan_feedback_field.value or barcode_settings.DEFAULT_SCAN_FEEDBACK,
                    grid_settings.SCAN_GAP_KEY: barcode_scan_gap_field.value or str(grid_settings.DEFAULT_SCAN_GAP_MS),
                })
                self._notify("تم حفظ إعدادات الباركود — تُطبَّق فورًا في المواد ونقطة البيع والطباعة")
                self.page.update()
                return True
            except Exception as exc:
                self._notify(str(exc), kind="error")
                return False

        # --- Invoice document system: numbering display, due-date/overdue
        # tracking, printed footer terms, and sign/verify boxes -- all
        # admin-tunable and read via core.invoice_settings everywhere else
        # (invoice list, invoice print/PDF), so a change here applies
        # immediately and retroactively without touching stored invoices.
        iset = self.ctx.settings

        invoice_prefix_field = SelectAllTextField(
            label="بادئة رقم الفاتورة المعروض (اختياري)",
            value=invoice_settings.number_prefix(iset),
            hint_text="مثال: INV- — لا يغيّر الرقم الداخلي أو الباركود، فقط العرض والطباعة",
        )
        invoice_padding_labels = {0: "بدون", 4: "4 أرقام", 5: "5 أرقام", 6: "6 أرقام"}
        invoice_padding_field = SegmentedToggle(
            options=[SegmentOption(str(n), invoice_padding_labels[n]) for n in invoice_settings.VALID_NUMBER_PADDING],
            value=str(invoice_settings.number_padding(iset)),
        )
        invoice_due_days_field = SelectAllTextField(
            label="أيام الاستحقاق الظاهرة في طباعة الفاتورة",
            value=str(invoice_settings.default_due_days(iset)),
            hint_text="يُحسب تاريخ الطباعة من تاريخ الفاتورة؛ 0 = عدم إظهاره",
            keyboard_type=ft.KeyboardType.NUMBER,
        )
        invoice_overdue_days_field = SelectAllTextField(
            label="عدد الأيام من تاريخ الفاتورة لاعتبارها متأخرة",
            value=str(invoice_settings.overdue_days(iset)),
            keyboard_type=ft.KeyboardType.NUMBER,
        )
        invoice_footer_field = SelectAllTextField(
            label="نص ثابت أسفل كل فاتورة مطبوعة (شروط، ملاحظة، ...)",
            value=invoice_settings.footer_text(iset),
            multiline=True,
            min_lines=2,
            max_lines=4,
        )
        invoice_show_number_switch = ft.Switch(
            label="إظهار رقم الفاتورة في الطباعة",
            value=invoice_settings.show_invoice_number(iset),
        )
        invoice_show_barcode_switch = ft.Switch(
            label="إظهار باركود رقم الفاتورة",
            value=invoice_settings.show_invoice_barcode(iset),
        )
        invoice_show_exchange_rate_switch = ft.Switch(
            label="إظهار سعر الصرف ومعادل الدولار",
            value=invoice_settings.show_exchange_rate(iset),
        )
        invoice_show_progress_switch = ft.Switch(
            label="إظهار شريط نسبة السداد",
            value=invoice_settings.show_payment_progress(iset),
        )
        invoice_show_remaining_switch = ft.Switch(
            label="إظهار المبلغ المتبقي في الطباعة",
            value=invoice_settings.show_remaining(iset),
        )
        invoice_show_unit_equiv_switch = ft.Switch(
            label="إظهار معادل الوحدة في الطباعة (مثال: القطعة ≈ كذا كرتونة)",
            value=invoice_settings.show_unit_equiv(iset),
        )
        invoice_verify_qr_switch = ft.Switch(
            label="إظهار رمز التحقق (QR) من صحة الفاتورة عند الطباعة",
            value=invoice_settings.show_verify_qr(iset),
        )
        invoice_negative_stock_switch = ft.Switch(
            label="السماح بحفظ فاتورة بيع بكمية أكبر من المخزون (مخزون سالب)",
            value=invoice_settings.allow_negative_stock(iset),
        )
        invoice_show_stock_badge_switch = ft.Switch(
            label="إظهار تنبيه المخزون المنخفض داخل محرر الفاتورة",
            value=invoice_settings.show_stock_badge(iset),
        )
        invoice_edit_total_price_switch = ft.Switch(
            label="تفعيل: تعديل الإجمالي (بعملة العرض) يغيّر السعر ويثبّت الكمية",
            value=invoice_settings.edit_total_changes_price(iset),
        )
        invoice_edit_total_qty_switch = ft.Switch(
            label="تفعيل: تعديل الإجمالي (بالعملة الإضافية) يغيّر الكمية ويثبّت السعر",
            value=invoice_settings.edit_total_changes_qty(iset),
        )

        def save_invoice_settings(_):
            try:
                try:
                    due_days = int((invoice_due_days_field.value or "0").strip())
                    if due_days < 0:
                        self._notify("أيام الاستحقاق لا يمكن أن تكون سالبة")
                        return False
                except ValueError:
                    self._notify("أدخل عددًا صحيحًا لأيام الاستحقاق")
                    return False
                try:
                    overdue_after = int((invoice_overdue_days_field.value or "").strip())
                    if overdue_after < 1:
                        self._notify("عدد أيام التأخر يجب أن يكون أكبر من صفر")
                        return False
                except ValueError:
                    self._notify("أدخل عدد أيام صحيحًا لاعتبار الفاتورة متأخرة")
                    return False
                self.ctx.settings.set_many({
                    invoice_settings.NUMBER_PREFIX_KEY: (invoice_prefix_field.value or "").strip(),
                    invoice_settings.NUMBER_PADDING_KEY: invoice_padding_field.value or str(invoice_settings.DEFAULT_NUMBER_PADDING),
                    invoice_settings.DEFAULT_DUE_DAYS_KEY: str(due_days),
                    invoice_settings.OVERDUE_DAYS_KEY: str(overdue_after),
                    invoice_settings.FOOTER_TEXT_KEY: (invoice_footer_field.value or "").strip(),
                    invoice_settings.SHOW_NUMBER_KEY: "1" if invoice_show_number_switch.value else "0",
                    invoice_settings.SHOW_BARCODE_KEY: "1" if invoice_show_barcode_switch.value else "0",
                    invoice_settings.SHOW_EXCHANGE_RATE_KEY: "1" if invoice_show_exchange_rate_switch.value else "0",
                    invoice_settings.SHOW_PROGRESS_KEY: "1" if invoice_show_progress_switch.value else "0",
                    invoice_settings.SHOW_REMAINING_KEY: "1" if invoice_show_remaining_switch.value else "0",
                    invoice_settings.SHOW_UNIT_EQUIV_KEY: "1" if invoice_show_unit_equiv_switch.value else "0",
                    invoice_settings.SHOW_VERIFY_QR_KEY: "1" if invoice_verify_qr_switch.value else "0",
                    invoice_settings.ALLOW_NEGATIVE_STOCK_KEY: "1" if invoice_negative_stock_switch.value else "0",
                    invoice_settings.SHOW_STOCK_BADGE_KEY: "1" if invoice_show_stock_badge_switch.value else "0",
                    invoice_settings.EDIT_TOTAL_PRICE_KEY: "1" if invoice_edit_total_price_switch.value else "0",
                    invoice_settings.EDIT_TOTAL_QTY_KEY: "1" if invoice_edit_total_qty_switch.value else "0",
                })
                invoice_due_days_field.value = str(due_days)
                invoice_overdue_days_field.value = str(overdue_after)
                self._notify("تم حفظ إعدادات الفواتير — تُطبَّق فورًا في القائمة والطباعة")
                self.page.update()
                return True
            except Exception as exc:
                self._notify(str(exc), kind="error")
                return False

        # --- Point of sale: payment-sheet defaults and quick-cash button
        # count -- admin-tunable and read via core.pos_settings each time
        # the POS screen builds its payment sheet, so a change here applies
        # the next time any cashier opens POS (no restart needed).
        pset = self.ctx.settings

        pos_auto_print_switch = ft.Switch(
            label="تشغيل \"طباعة تلقائية بعد الدفع\" افتراضيًا في كل عملية بيع",
            value=pos_settings.auto_print_default(pset),
        )
        pos_quick_cash_field = SegmentedToggle(
            options=[SegmentOption(str(n), f"{n} أزرار") for n in pos_settings.VALID_QUICK_CASH_COUNT],
            value=str(pos_settings.quick_cash_count(pset)),
        )
        pos_negative_stock_switch = ft.Switch(
            label="السماح بالبيع بكمية أكبر من المخزون (مخزون سالب)",
            value=pos_settings.allow_negative_stock(pset),
        )
        pos_show_stock_switch = ft.Switch(
            label="إظهار الكمية المتوفرة في سلة البيع السريع",
            value=pos_settings.show_stock_in_cart(pset),
        )
        pos_f12_print_switch = ft.Switch(
            label="تفعيل اختصار F12 لطباعة آخر فاتورة في نقطة البيع",
            value=pos_settings.f12_print_enabled(pset),
        )

        def save_pos_settings(_):
            try:
                self.ctx.settings.set_many({
                    pos_settings.AUTO_PRINT_DEFAULT_KEY: "1" if pos_auto_print_switch.value else "0",
                    pos_settings.QUICK_CASH_COUNT_KEY: pos_quick_cash_field.value or str(pos_settings.DEFAULT_QUICK_CASH_COUNT),
                    pos_settings.ALLOW_NEGATIVE_STOCK_KEY: "1" if pos_negative_stock_switch.value else "0",
                    pos_settings.SHOW_STOCK_IN_CART_KEY: "1" if pos_show_stock_switch.value else "0",
                    pos_settings.F12_PRINT_ENABLED_KEY: "1" if pos_f12_print_switch.value else "0",
                })
                self._notify("تم حفظ إعدادات نقطة البيع — تُطبَّق في المرة القادمة لفتح نقطة البيع")
                self.page.update()
                return True
            except Exception as exc:
                self._notify(str(exc), kind="error")
                return False

        # --- Stocktake: continuous-scan cooldown and sound feedback --
        # admin-tunable and read via core.barcode_settings each time the
        # stocktake screen's scan loop runs, so a change here applies the
        # next time anyone opens "جرد بالمسح المستمر" (no restart needed).
        stkset = self.ctx.settings
        STOCKTAKE_COOLDOWN_CHOICES = [500, 800, 1200, 2000, 3000]

        stocktake_cooldown_field = SegmentedToggle(
            options=[SegmentOption(str(n), f"{n} مل.ث") for n in STOCKTAKE_COOLDOWN_CHOICES],
            value=str(barcode_settings.stocktake_cooldown_ms(stkset)),
        )
        stocktake_sound_switch = ft.Switch(
            label="تنبيه صوتي عند كل مسح ناجح",
            value=barcode_settings.stocktake_sound_enabled(stkset),
        )

        def save_stocktake_settings(_):
            try:
                self.ctx.settings.set_many({
                    barcode_settings.STOCKTAKE_COOLDOWN_KEY: (
                        stocktake_cooldown_field.value or str(barcode_settings.DEFAULT_STOCKTAKE_COOLDOWN_MS)
                    ),
                    barcode_settings.STOCKTAKE_SOUND_KEY: "1" if stocktake_sound_switch.value else "0",
                })
                self._notify("تم حفظ إعدادات الجرد — تُطبَّق في المرة القادمة لفتح شاشة الجرد")
                self.page.update()
                return True
            except Exception as exc:
                self._notify(str(exc), kind="error")
                return False

        # --- App-wide sound system: master switch, volume, and per-category
        # (success/error/warning/info) toggles -- admin-tunable and read via
        # core.sound_settings from core/sound.py, which is hooked into the
        # single toast() choke point every notify() in the app already goes
        # through. A change here applies to the very next toast, anywhere in
        # the app, with no restart needed.
        sset = self.ctx.settings

        sound_enabled_switch = ft.Switch(
            label="تفعيل النظام الصوتي",
            value=sound_settings.sound_enabled(sset),
        )
        sound_volume_field = ft.Slider(
            min=0, max=100, divisions=10, round=0,
            value=sound_settings.sound_volume_percent(sset),
            label="{value}%",
        )
        sound_kind_success_switch = ft.Switch(
            label="صوت عند النجاح (حفظ، إتمام عملية، مسح ناجح...)",
            value=sound_settings.kind_enabled(sset, "success"),
        )
        sound_kind_error_switch = ft.Switch(
            label="صوت عند الخطأ (فشل عملية، تحقق مرفوض...)",
            value=sound_settings.kind_enabled(sset, "error"),
        )
        sound_kind_warning_switch = ft.Switch(
            label="صوت عند التنبيه (حقل ناقص، تأكيد مطلوب...)",
            value=sound_settings.kind_enabled(sset, "warning"),
        )
        sound_kind_info_switch = ft.Switch(
            label="صوت عند الإشعارات العادية",
            value=sound_settings.kind_enabled(sset, "info"),
        )
        sound_kind_scan_switch = ft.Switch(
            label="صوت عند مسح الباركود (نغمة مخصصة سريعة)",
            value=sound_settings.kind_enabled(sset, "scan"),
        )
        sound_kind_save_switch = ft.Switch(
            label="صوت عند حفظ فاتورة أو دفعة (نغمة مخصصة)",
            value=sound_settings.kind_enabled(sset, "save"),
        )
        sound_kind_delete_switch = ft.Switch(
            label="صوت عند حذف فاتورة/مادة/طرف (نغمة مخصصة منخفضة)",
            value=sound_settings.kind_enabled(sset, "delete"),
        )
        sound_kind_login_switch = ft.Switch(
            label="صوت عند تسجيل الدخول (نغمة ترحيب)",
            value=sound_settings.kind_enabled(sset, "login"),
        )
        sound_kind_notify_switch = ft.Switch(
            label="صوت عند وصول تنبيه جديد لمركز الإشعارات",
            value=sound_settings.kind_enabled(sset, "notify"),
        )
        sound_kind_barcode_error_switch = ft.Switch(
            label="صوت عند مسح باركود غير موجود (نغمة مختلفة عن الخطأ العام)",
            value=sound_settings.kind_enabled(sset, "barcode_error"),
        )
        sound_kind_line_add_switch = ft.Switch(
            label="صوت عند إضافة بند/صف في الفواتير",
            value=sound_settings.kind_enabled(sset, "line_add"),
        )
        sound_kind_pick_switch = ft.Switch(
            label="صوت عند اختيار مادة من المنتقي",
            value=sound_settings.kind_enabled(sset, "pick"),
        )
        sound_kind_cell_switch = ft.Switch(
            label="صوت عند تعديل أي خلية في الجداول (نقرة قوية)",
            value=sound_settings.kind_enabled(sset, "cell"),
        )

        def preview_sound(kind: str):
            # Plays directly at whatever the volume slider is set to right
            # now, bypassing the enabled/kind switches entirely -- so an
            # admin can audition a tone while adjusting it, even before
            # saving or if that kind is currently switched off. See
            # sound.play_preview()'s docstring.
            def _handler(_=None):
                sound_engine.play_preview(self.page, kind, int(sound_volume_field.value))
            return _handler

        def save_sound_settings(_):
            try:
                self.ctx.settings.set_many({
                    sound_settings.ENABLED_KEY: "1" if sound_enabled_switch.value else "0",
                    sound_settings.VOLUME_KEY: str(int(sound_volume_field.value)),
                    sound_settings.KIND_SUCCESS_KEY: "1" if sound_kind_success_switch.value else "0",
                    sound_settings.KIND_ERROR_KEY: "1" if sound_kind_error_switch.value else "0",
                    sound_settings.KIND_WARNING_KEY: "1" if sound_kind_warning_switch.value else "0",
                    sound_settings.KIND_INFO_KEY: "1" if sound_kind_info_switch.value else "0",
                    sound_settings.KIND_SCAN_KEY: "1" if sound_kind_scan_switch.value else "0",
                    sound_settings.KIND_SAVE_KEY: "1" if sound_kind_save_switch.value else "0",
                    sound_settings.KIND_DELETE_KEY: "1" if sound_kind_delete_switch.value else "0",
                    sound_settings.KIND_LOGIN_KEY: "1" if sound_kind_login_switch.value else "0",
                    sound_settings.KIND_NOTIFY_KEY: "1" if sound_kind_notify_switch.value else "0",
                    sound_settings.KIND_BARCODE_ERROR_KEY: "1" if sound_kind_barcode_error_switch.value else "0",
                    sound_settings.KIND_LINE_ADD_KEY: "1" if sound_kind_line_add_switch.value else "0",
                    sound_settings.KIND_PICK_KEY: "1" if sound_kind_pick_switch.value else "0",
                    sound_settings.KIND_CELL_KEY: "1" if sound_kind_cell_switch.value else "0",
                })
                self._notify("تم حفظ إعدادات الصوت — تُطبَّق فورًا في كل أنحاء التطبيق")
                self.page.update()
                return True
            except Exception as exc:
                self._notify(str(exc), kind="error")
                return False

        # --- Sound diagnostics panel -------------------------------------
        # Walks the exact same failure points listed in core/sound.py's
        # play() (settings gate, missing native bridge) plus what only the
        # native side can see (asset load / playback-start errors per
        # tone, captured by sound_pool.dart's diagnoseSoundPools) -- so an
        # admin stuck on "the sound just doesn't play" gets a concrete
        # reason instead of having to pull adb logcat themselves.
        _KIND_LABELS_AR = {
            "success": "نجاح", "error": "خطأ", "warning": "تنبيه", "info": "عادي",
            "scan": "مسح باركود", "save": "حفظ فاتورة/دفعة", "delete": "حذف",
            "login": "تسجيل دخول", "notify": "تنبيه جديد بمركز الإشعارات", "barcode_error": "باركود غير موجود",
        }

        def _diag_row(ok: bool | None, text: str) -> ft.Row:
            # ok=None -> neutral/info line (grey dot), not a pass/fail check.
            icon = ft.Icons.CHECK_CIRCLE if ok else (ft.Icons.CANCEL if ok is False else ft.Icons.CIRCLE)
            color = Colors.SUCCESS if ok else (Colors.DANGER if ok is False else Colors.TEXT_SECONDARY)
            return ft.Row(
                [ft.Icon(icon, color=color, size=16), ft.Text(text, size=12, expand=True, selectable=True)],
                vertical_alignment=ft.CrossAxisAlignment.START, spacing=8,
            )

        async def build_diagnosis(retry: bool) -> list[ft.Control]:
            rows: list[ft.Control] = []
            sset_now = self.ctx.settings
            enabled = sound_settings.sound_enabled(sset_now)
            volume_pct = sound_settings.sound_volume_percent(sset_now)
            rows.append(_diag_row(enabled, "المفتاح الرئيسي للنظام الصوتي: " + ("مفعّل" if enabled else "مُعطَّل — لن يُشغَّل أي صوت تلقائي حتى لو كان الجهاز سليمًا")))
            rows.append(_diag_row(volume_pct > 0, f"مستوى الصوت في الإعدادات: {volume_pct}%" + ("" if volume_pct > 0 else " — صفر يعني صمت حتى مع كل شيء آخر سليم")))
            for kind, label in _KIND_LABELS_AR.items():
                k_on = sound_settings.kind_enabled(sset_now, kind)
                rows.append(_diag_row(k_on, f"نوع «{label}»: " + ("مفعّل" if k_on else "مُعطَّل من إعدادات هذا التبويب")))

            if self.native_files is None:
                rows.append(_diag_row(False, "جسر التشغيل الأصلي (native bridge) غير متاح في هذا البناء — النسخة قد تكون بُنيت قبل إضافة نظام الأصوات."))
                return rows

            diag = await self.native_files.diagnose_sound(retry=retry)
            if not diag or diag.get("bridge_error") is not None:
                rows.append(_diag_row(False, "تعذّر الوصول لجسر التشغيل الأصلي: " + str((diag or {}).get("bridge_error") or "لا استجابة — قد تكون تُجرّب نسخة APK قديمة لا تحتوي هذه الميزة بعد.")))
                return rows

            rows.append(_diag_row(True, f"جسر التشغيل الأصلي متصل (المنصّة: {diag.get('platform', '?')})."))
            kinds = diag.get("kinds") or {}
            for kind, label in _KIND_LABELS_AR.items():
                info = kinds.get(kind) or {}
                loaded = info.get("loaded")
                if not loaded:
                    rows.append(_diag_row(False, f"صوت «{label}» ({info.get('asset', '?')}): فشل التحميل — {info.get('load_error') or 'سبب غير معروف'}"))
                    continue
                play_err = info.get("play_error")
                if play_err:
                    rows.append(_diag_row(False, f"صوت «{label}»: تحمّل بنجاح لكن فشل التشغيل الفعلي — {play_err}"))
                else:
                    rows.append(_diag_row(True, f"صوت «{label}»: محمّل وجاهز، واختبار تشغيل صامت نجح."))
            return rows

        async def refresh_diagnosis(body: ft.Column, retry: bool):
            body.controls = [ft.Row([ft.ProgressRing(width=16, height=16), ft.Text("يفحص الآن...", size=12)])]
            self.page.update()
            try:
                rows = await build_diagnosis(retry)
            except Exception as exc:
                rows = [_diag_row(False, f"تعذّر إتمام الفحص: {exc!r}")]
            body.controls = rows
            self.page.update()

        async def open_sound_diagnosis(_):
            body = ft.Column(spacing=10, tight=True, scroll=ft.ScrollMode.AUTO)
            diag_dialog = ft.AlertDialog(
                title=ft.Text("تشخيص النظام الصوتي"),
                content=ft.Container(body, width=380, height=360),
                actions=[
                    # Re-fills the same dialog's body rather than opening a
                    # second AlertDialog on top -- see the "never open a
                    # second AlertDialog" note elsewhere in this file.
                    ft.TextButton("إعادة الفحص", on_click=lambda e: self.page.run_task(refresh_diagnosis, body, True)),
                    primary_button("حسنًا", on_click=lambda e: self.page.close(diag_dialog), width=None, size="md"),
                ],
            )
            self.page.open(diag_dialog)
            await refresh_diagnosis(body, False)

        # --- Backups: automatic creation on login when overdue, and local
        # retention pruning -- admin-tunable and read via core.backup_settings
        # (auto-check happens once per login in main.py; retention pruning
        # happens right after every backup, manual or automatic).
        bkset = self.ctx.settings

        backup_auto_switch = ft.Switch(
            label="إنشاء نسخة احتياطية تلقائيًا عند تسجيل الدخول إذا تجاوزت الموعد المحدد في إعدادات الإشعارات",
            value=backup_settings.auto_backup_enabled(bkset),
        )
        backup_retention_field = SegmentedToggle(
            options=[
                SegmentOption(str(n), "بلا حد" if n == 0 else f"آخر {n}")
                for n in backup_settings.VALID_RETENTION_COUNTS
            ],
            value=str(backup_settings.retention_count(bkset)),
        )
        backup_exit_ask_switch = ft.Switch(
            label="السؤال عن إنشاء نسخة احتياطية عند إغلاق البرنامج",
            value=backup_settings.exit_ask(bkset),
        )
        backup_exit_auto_switch = ft.Switch(
            label="إنشاء نسخة احتياطية تلقائيًا عند الإغلاق (دون سؤال)",
            value=backup_settings.exit_auto(bkset),
        )

        def save_backup_settings(_):
            try:
                self.ctx.settings.set_many({
                    backup_settings.AUTO_BACKUP_ENABLED_KEY: "1" if backup_auto_switch.value else "0",
                    backup_settings.RETENTION_COUNT_KEY: backup_retention_field.value or str(backup_settings.DEFAULT_RETENTION_COUNT),
                    backup_settings.EXIT_ASK_KEY: "1" if backup_exit_ask_switch.value else "0",
                    backup_settings.EXIT_AUTO_KEY: "1" if backup_exit_auto_switch.value else "0",
                })
                self._notify("تم حفظ إعدادات النسخ الاحتياطي")
                self.page.update()
                return True
            except Exception as exc:
                self._notify(str(exc), kind="error")
                return False

        def prune_backups_now(_):
            try:
                keep = backup_settings.retention_count(self.ctx.settings)
                removed = self.ctx.backup.prune_backups(self.ctx.backup.default_dir(), keep)
                refresh_backups()
                self._notify(f"تم حذف {len(removed)} نسخة قديمة" if removed else "لا توجد نسخ قديمة للحذف")
                self.page.update()
            except Exception as exc:
                self._notify(str(exc), kind="error")

        def reset_settings_guarded(_):
            """Danger zone: reset every setting to its default.

            Business data is untouched; requires the admin password and takes a
            safety backup first, so a mis-tap can always be undone."""
            if self._init_flow is None:
                return
            password_field = SelectAllTextField(
                label="كلمة مرور المدير", password=True, can_reveal_password=True, autofocus=True
            )
            status_line = ft.Text("", size=11, color=Colors.DANGER_DARKER)
            confirm = ft.AlertDialog(modal=True, actions_alignment=ft.MainAxisAlignment.CENTER)

            def do_confirm(_ev=None):
                try:
                    self.ctx.auth.verify_current_password(password_field.value or "")
                except Exception as exc:
                    status_line.value = str(exc)
                    self.page.update()
                    return
                try:
                    self.ctx.backup.create_backup(self.ctx.backup.default_dir())
                    removed = self.ctx.settings.clear()
                    self.page.close(confirm)
                    self._notify(f"تم تصفير الإعدادات ({removed} مفتاحًا) مع الاحتفاظ بالبيانات")
                    self.show_center()
                except Exception as exc:
                    status_line.value = str(exc)
                    self.page.update()

            confirm.title = ft.Text("تصفير الإعدادات")
            confirm.content = ft.Column(
                [
                    ft.Text(
                        "سيتم حذف كل الإعدادات وإرجاعها للافتراضي، مع الاحتفاظ بالبيانات "
                        "(الفواتير/المواد/العملاء/الموردين). تُنشأ نسخة احتياطية تلقائيًا قبل التنفيذ.",
                        size=12,
                    ),
                    password_field,
                    status_line,
                ],
                tight=True,
                width=360,
            )
            confirm.actions = [
                ft.TextButton("إلغاء", on_click=lambda _: self.page.close(confirm)),
                danger_button("تصفير الإعدادات", icon=ft.Icons.RESTART_ALT, on_click=do_confirm),
            ]
            self.page.open(confirm)

        def initialize_database_guarded(_):
            # Advanced, horizontal window in the restore/import visual language
            # (password gate + real stage progress) instead of the old stacked
            # two-line confirmation dialog.
            if self._init_flow is not None:
                self._init_flow.open()

        # --- Reports center: which report and date range are pre-selected
        # the moment it opens -- admin-tunable and read via
        # core.reporting_settings each time ReportsCenter.show_center()
        # builds its filter row.
        rset = self.ctx.settings

        reports_default_type_field = SegmentedToggle(
            options=[SegmentOption(k, v) for k, v in reporting_settings.REPORT_TYPE_LABELS.items()],
            value=reporting_settings.default_report(rset),
        )
        reports_default_range_field = SegmentedToggle(
            options=[SegmentOption(k, v) for k, v in reporting_settings.RANGE_LABELS.items()],
            value=reporting_settings.default_range(rset),
        )

        def save_reporting_settings(_):
            try:
                self.ctx.settings.set_many({
                    reporting_settings.DEFAULT_REPORT_KEY: reports_default_type_field.value or reporting_settings.DEFAULT_REPORT_TYPE,
                    reporting_settings.DEFAULT_RANGE_KEY: reports_default_range_field.value or reporting_settings.DEFAULT_RANGE,
                })
                self._notify("تم حفظ إعدادات التقارير — تُطبَّق في المرة القادمة لفتح مركز التقارير")
                self.page.update()
                return True
            except Exception as exc:
                self._notify(str(exc), kind="error")
                return False

        audit_rows_view = DataGrid(
            columns=[
                GridColumn("created_at", "التاريخ", width=185),
                GridColumn("action_label", "العملية", width=150, kind="badge"),
                GridColumn("entity_label", "العنصر", width=150),
                GridColumn("username", "المنفذ", width=140),
                GridColumn("details", "التفاصيل"),
            ],
            rows=[],
            viewport_height=420,
            boxed=True,
            center_cells=True,
            empty_text="لا توجد أحداث مطابقة",
            activate_tooltip="تفاصيل سجل التدقيق",
        )
        audit_search = SelectAllTextField(
            label="بحث في السجل",
            hint_text="إجراء، نوع، مستخدم، تفاصيل…",
            prefix_icon=ft.Icons.SEARCH,
        )
        audit_from_field = SmartDateField(label="من تاريخ", hint_text="YYYY-MM-DD")
        audit_to_field = SmartDateField(label="إلى تاريخ", hint_text="YYYY-MM-DD")
        audit_entity_dd = ft.Dropdown(
            label="النوع",
            value="all",
            options=[
                ft.dropdown.Option("all", "الكل"),
                ft.dropdown.Option("item", "مواد"),
                ft.dropdown.Option("user", "مستخدمون"),
                ft.dropdown.Option("customer", "عملاء"),
                ft.dropdown.Option("supplier", "موردون"),
                ft.dropdown.Option("invoice", "فواتير"),
                ft.dropdown.Option("payment", "دفعات"),
                ft.dropdown.Option("voucher", "سندات"),
                ft.dropdown.Option("expense", "مصروفات"),
                ft.dropdown.Option("settings", "إعدادات"),
            ],
            filled=True,
            bgcolor=Colors.BACKGROUND_ALT,
            width=160,
        )
        audit_count_label = ft.Text("", size=11, color=Colors.TEXT_FAINT)
        audit_page_size = 60
        audit_data = {"rows": [], "offset": 0, "has_more": True}
        audit_has_more = {"value": False}
        audit_filtered_rows: list[dict] = []
        audit_load_more = ft.OutlinedButton(
            "تحميل المزيد",
            icon=ft.Icons.EXPAND_MORE_ROUNDED,
            visible=False,
        )

        _ACTION_AR = {
            "create": "إنشاء",
            "update": "تعديل",
            "delete": "حذف",
            "password_reset": "إعادة تعيين كلمة المرور",
            "password_change": "تغيير كلمة المرور",
            "unlock": "فكّ قفل الحساب",
            "quick_auth_set": "تفعيل الدخول السريع",
            "quick_auth_clear": "إلغاء الدخول السريع",
            "login": "تسجيل دخول",
            "logout": "تسجيل خروج",
            "restore": "استعادة نسخة",
            "backup": "نسخة احتياطية",
            "day_close": "إغلاق يوم الصندوق",
            "print": "طباعة",
        }
        _ENTITY_AR = {
            "item": "مادة",
            "user": "مستخدم",
            "customer": "عميل",
            "supplier": "مورد",
            "invoice": "فاتورة",
            "payment": "دفعة",
            "voucher": "سند",
            "expense": "مصروف",
            "settings": "إعدادات",
            "stocktake": "جرد",
            "cash": "صندوق",
        }
        _ACTION_COLOR = {
            "create": Colors.SUCCESS,
            "update": Colors.PRIMARY,
            "delete": Colors.DANGER,
            "password_reset": Colors.WARNING_DARK,
            "login": Colors.PURPLE_LIGHT,
            "logout": Colors.TEXT_SECONDARY,
        }

        def _audit_action_label(action: str) -> str:
            return _ACTION_AR.get(str(action or ""), str(action or "—"))

        def _audit_entity_label(entity: str) -> str:
            return _ENTITY_AR.get(str(entity or ""), str(entity or "—"))

        def sort_audit_rows(key: str | None, direction: str | None):
            rows = list(audit_filtered_rows)
            if key:
                rows.sort(
                    key=lambda row: str(row.get(key) or "").casefold(),
                    reverse=direction == "desc",
                )
            audit_rows_view.set_rows(rows)

        audit_rows_view.on_sort = sort_audit_rows
        audit_rows_view.formatter = lambda col, value, row: (
            (str(value), _ACTION_COLOR.get(str(row.get("action") or ""), Colors.TEXT_SECONDARY),
             Colors.BACKGROUND_ALT)
            if col.key == "action_label" else None
        )

        def open_audit_details(row: dict):
            from nano_offline.components import sheets

            sheet, _width = sheets.new_desktop_sheet(self.page)
            sheet.content = sheets.sheet_frame(
                ft.Column(
                    [
                        sheets.sheet_handle(),
                        ft.Text("تفاصيل سجل التدقيق", size=18, weight=ft.FontWeight.BOLD),
                        ft.Text(f"الوقت: {row.get('created_at') or '—'}"),
                        ft.Text(f"العملية: {_audit_action_label(str(row.get('action') or ''))}"),
                        ft.Text(f"العنصر: {_audit_entity_label(str(row.get('entity_type') or ''))} #{row.get('entity_id') or '—'}"),
                        ft.Text(f"المنفذ: {row.get('username') or 'النظام'}"),
                        ft.Text(
                            str(row.get("details") or "لا توجد تفاصيل إضافية"),
                            selectable=True,
                        ),
                        ft.Row(
                            [
                                ft.OutlinedButton(
                                    "إغلاق", on_click=lambda _: self.page.close(sheet)
                                )
                            ],
                            alignment=ft.MainAxisAlignment.END,
                        ),
                    ],
                    spacing=12,
                ),
                width=720,
            )
            self.page.open(sheet)

        audit_rows_view.on_row_activate = open_audit_details
        audit_rows_view.on_row_menu = lambda row: [
            ("عرض التفاصيل", ft.Icons.OPEN_IN_NEW_ROUNDED, lambda r=row: open_audit_details(r))
        ]

        def render_audit():
            q = (audit_search.value or "").strip().casefold()
            ent = audit_entity_dd.value or "all"
            start = (audit_from_field.value or "").strip()
            end = (audit_to_field.value or "").strip()
            filtered_rows = []
            for row in audit_data["rows"]:
                entity = str(row.get("entity_type") or "")
                if ent != "all" and entity != ent:
                    continue
                event_date = str(row.get("created_at") or "")[:10]
                if start and event_date < start:
                    continue
                if end and event_date > end:
                    continue
                action = str(row.get("action") or "")
                actor = row.get("username") or "النظام"
                details = str(row.get("details") or "")
                hay = " ".join([action, entity, actor, details, str(row.get("entity_id") or "")]).casefold()
                if q and q not in hay:
                    continue
                filtered_rows.append({
                    **row,
                    "action_label": _audit_action_label(action),
                    "entity_label": _audit_entity_label(entity) + (
                        f" #{row.get('entity_id')}" if row.get("entity_id") not in (None, "") else ""
                    ),
                    "username": row.get("username") or "النظام",
                })

            audit_filtered_rows[:] = filtered_rows
            audit_rows_view.set_rows(filtered_rows)

            audit_has_more["value"] = audit_data["has_more"]
            audit_load_more.visible = audit_has_more["value"]
            audit_count_label.value = f"المعروض: {len(filtered_rows)} • تم تحميل {len(audit_data['rows'])} سجل"
            self.page.update()

        def fetch_audit_page(*, reset: bool = False):
            if reset:
                audit_data["rows"] = []
                audit_data["offset"] = 0
                audit_data["has_more"] = True
            try:
                rows = self.ctx.auth.audit_entries(
                    audit_page_size,
                    offset=audit_data["offset"],
                )
            except Exception as exc:
                if not audit_data["rows"]:
                    audit_rows_view.controls = [
                        ft.Container(
                            ft.Text(str(exc), color=Colors.DANGER, size=12),
                            padding=16,
                        )
                    ]
                    audit_count_label.value = ""
                else:
                    self._notify(str(exc), kind="error")
                audit_has_more["value"] = False
                audit_load_more.visible = False
                self.page.update()
                return
            audit_data["rows"].extend(rows)
            audit_data["offset"] += len(rows)
            audit_data["has_more"] = len(rows) == audit_page_size
            render_audit()

        def refresh_audit(_=None):
            fetch_audit_page(reset=True)

        def set_audit_period(period: str):
            today_value = datetime.now().date()
            if period == "month":
                audit_from_field.value = today_value.replace(day=1).isoformat()
                audit_to_field.value = today_value.isoformat()
            elif period == "30":
                from datetime import timedelta
                audit_from_field.value = (today_value - timedelta(days=29)).isoformat()
                audit_to_field.value = today_value.isoformat()
            else:
                audit_from_field.value = ""
                audit_to_field.value = ""
            refresh_audit_from_filter()

        def load_more_audit(_=None):
            if not audit_has_more["value"]:
                return
            fetch_audit_page()

        audit_load_more.on_click = load_more_audit

        def refresh_audit_from_filter(_=None):
            fetch_audit_page(reset=True)

        audit_search.on_change = refresh_audit_from_filter
        audit_entity_dd.on_change = refresh_audit_from_filter
        audit_from_field.on_change = refresh_audit_from_filter
        audit_to_field.on_change = refresh_audit_from_filter
        refresh_audit()

        # --- Modern layout: one focused section at a time behind a
        # scrollable pill tab bar, instead of 5 cards permanently expanded
        # and stacked (the old layout, which meant constant scrolling just
        # to reach "سجل التدقيق"). A slim status strip up top gives an
        # at-a-glance read (users/license/backup/company) without opening
        # anything. None of the section content, handlers, or variables
        # above this point changed -- only how they're arranged and shown.
        try:
            all_users_now = self.ctx.auth.list_users()
        except PermissionError:
            all_users_now = []
        active_users_count = sum(1 for u in all_users_now if u["is_active"])
        total_users_count = len(all_users_now)
        license_status_now = self.ctx.license.status()
        backup_files_now = sorted(
            list(backups_dir.glob("*.nanobackup")) + list(backups_dir.glob("*.qeidbackup")),
            key=lambda path: path.stat().st_mtime if path.exists() else 0,
            reverse=True,
        )
        last_backup_label = backup_files_now[0].name if backup_files_now else "لا توجد بعد"
        if len(last_backup_label) > 22:
            last_backup_label = last_backup_label[:20] + "…"

        def _stat_chip(icon: str, label: str, value: str, value_color: str = Colors.TEXT_PRIMARY) -> ft.Container:
            return ft.Container(
                ft.Row(
                    [
                        ft.Icon(icon, size=16, color=Colors.TEXT_SECONDARY),
                        ft.Column(
                            [
                                ft.Text(label, size=10, color=Colors.TEXT_FAINT, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                                ft.Text(value, size=13, weight=ft.FontWeight.BOLD, color=value_color, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                            ],
                            spacing=0,
                            tight=True,
                            # Bounds the label/value so a long value (a backup
                            # filename, a long company name) truncates with an
                            # ellipsis instead of spilling out past the chip's
                            # rounded border once it's wider than the pill.
                            width=128,
                        ),
                    ],
                    spacing=8,
                    tight=True,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                padding=ft.padding.symmetric(horizontal=12, vertical=9),
                bgcolor=Colors.WHITE,
                border=ft.border.all(1, Colors.BORDER_ALT),
                border_radius=12,
            )

        status_strip = ft.Row(
            [
                _stat_chip(ft.Icons.PEOPLE_ALT_OUTLINED, "المستخدمون النشطون", f"{active_users_count}/{total_users_count}"),
                _stat_chip(
                    ft.Icons.VERIFIED_USER_OUTLINED,
                    "الترخيص",
                    "مفعل" if license_status_now.valid else "غير مفعل",
                    Colors.SUCCESS_DARK if license_status_now.valid else Colors.DANGER_DARKER,
                ),
                _stat_chip(ft.Icons.BACKUP_OUTLINED, "آخر نسخة احتياطية", last_backup_label),
                _stat_chip(ft.Icons.STOREFRONT_OUTLINED, "الشركة", company_name_field.value or branding.DEFAULT_COMPANY_NAME),
                # Trailing spacer: without it the last chip sits flush
                # against the scroll viewport's edge with zero breathing
                # room, which -- combined with no fade/shadow cue -- reads
                # as the row being cut off rather than intentionally
                # scrollable.
                ft.Container(width=8),
            ],
            spacing=8,
            scroll=ft.ScrollMode.AUTO,
        )

        # --- Appearance / night mode ------------------------------------#
        # Two independent knobs (see core/theme_settings.py):
        #   1. mode: فاتح / داكن / تلقائي حسب النظام
        #   2. an optional smart schedule that forces dark mode between two
        #      hours regardless of (1) -- the "modern" touch on top of a
        #      plain toggle, since it activates on its own on a timer.
        # Saving rebuilds the whole app shell immediately via
        # ``on_theme_changed`` so the new palette is visible without a
        # restart, the same "tear down and rebuild everything" pattern
        # already used elsewhere in this app after a backup restore.
        theme_mode_toggle = SegmentedToggle(
            options=[
                SegmentOption(theme_settings.MODE_LIGHT, theme_settings.MODE_LABELS[theme_settings.MODE_LIGHT], ft.Icons.LIGHT_MODE_OUTLINED),
                SegmentOption(theme_settings.MODE_DARK, theme_settings.MODE_LABELS[theme_settings.MODE_DARK], ft.Icons.DARK_MODE_OUTLINED),
                SegmentOption(theme_settings.MODE_SYSTEM, theme_settings.MODE_LABELS[theme_settings.MODE_SYSTEM], ft.Icons.BRIGHTNESS_AUTO_OUTLINED),
            ],
            value=theme_settings.get_mode_preference(sset),
        )

        _hour_choices = [(f"{h:02d}", f"{h:02d}:00") for h in range(24)]
        _sched_start, _sched_end = theme_settings.schedule_hours(sset)

        theme_schedule_switch = ft.Switch(
            label="تفعيل الوضع الليلي تلقائيًا حسب الوقت",
            value=theme_settings.schedule_enabled(sset),
        )
        theme_schedule_start_field = SearchSelect(
            label="من الساعة", value=f"{_sched_start:02d}", choices=_hour_choices, allow_clear=False, dropdown=True,
        )
        theme_schedule_end_field = SearchSelect(
            label="إلى الساعة", value=f"{_sched_end:02d}", choices=_hour_choices, allow_clear=False, dropdown=True,
        )
        theme_schedule_row = ft.Row(
            [theme_schedule_start_field, theme_schedule_end_field], spacing=10,
        )

        def _sync_schedule_row_visibility(_=None):
            theme_schedule_row.visible = bool(theme_schedule_switch.value)
            self.page.update()

        theme_schedule_switch.on_change = _sync_schedule_row_visibility
        theme_schedule_row.visible = theme_schedule_switch.value

        # --- UI typography (screen) + Print typography (documents), separate -#
        font_family_field = ft.Dropdown(
            label="خط الواجهة",
            value=font_settings.family(sset),
            options=[ft.dropdown.Option(key, label) for key, label in font_settings.FAMILIES],
            filled=True,
            bgcolor=Colors.BACKGROUND_ALT,
        )
        font_size_field = SegmentedToggle(
            options=[SegmentOption(str(px), label) for px, label in font_settings.SIZES],
            value=str(font_settings.font_size(sset)),
        )
        print_family_field = ft.Dropdown(
            label="خط الطباعة",
            value=str(sset.get(font_settings.SETTING_PRINT_FAMILY, "") or ""),
            options=[ft.dropdown.Option("", "مثل الواجهة")]
            + [ft.dropdown.Option(key, label) for key, label in font_settings.FAMILIES],
            filled=True,
            bgcolor=Colors.BACKGROUND_ALT,
        )
        print_size_field = SegmentedToggle(
            options=[SegmentOption(str(px), label) for px, label in font_settings.SIZES],
            value=str(font_settings.print_font_size(sset)),
        )
        bold_font_switch = ft.Switch(
            label="خط عريض في كامل الواجهة (يُطبَّق على الخط المختار أعلاه)",
            value=font_settings.ui_bold(sset),
        )
        fit_width_switch = ft.Switch(
            label="ملاءمة عرض أعمدة الجداول للشاشة تلقائيًا (توزيع نسبي بلا فيض)",
            value=grid_settings.fit_width(sset),
        )
        vertical_lines_switch = ft.Switch(
            label="إظهار الخطوط العمودية الفاصلة بين أعمدة الجداول",
            value=grid_settings.vertical_lines(sset),
        )
        dark_lines_switch = ft.Switch(
            label="خطوط جداول داكنة وواضحة (بدل الرمادي الباهت)",
            value=grid_settings.dark_lines(sset),
        )
        column_tint_switch = ft.Switch(
            label="تلوين أعمدة الجداول دلاليًا (المبالغ ذهبية، الكميات زرقاء، الإجماليات خضراء...)",
            value=grid_settings.column_tint(sset),
        )

        from nano_offline.core.platform_capabilities import compact_layout
        phone_layout = compact_layout(self.page)
        if phone_layout:
            for toggle in (theme_mode_toggle, font_size_field, print_size_field):
                toggle.scroll = ft.ScrollMode.AUTO
                for chip in toggle.controls:
                    chip.expand = False
        remote_theme = getattr(self.ctx.auth, "is_remote", False)
        if remote_theme:
            theme_mode_toggle.disabled = True
            theme_schedule_switch.disabled = True
            theme_schedule_row.disabled = True

        def save_theme_settings(_):
            if remote_theme:
                self._notify("تُعدّل إعدادات المظهر على الخادم")
                return False
            theme_settings.set_mode_preference(sset, theme_mode_toggle.value)
            theme_settings.set_schedule(
                sset,
                enabled=bool(theme_schedule_switch.value),
                start_hour=int(theme_schedule_start_field.value or theme_settings.DEFAULT_SCHEDULE_START),
                end_hour=int(theme_schedule_end_field.value or theme_settings.DEFAULT_SCHEDULE_END),
            )
            sset.set_many({
                font_settings.SETTING_FAMILY: font_family_field.value or font_settings.DEFAULT_FAMILY,
                font_settings.SETTING_SIZE: font_size_field.value or str(font_settings.DEFAULT_SIZE),
                font_settings.SETTING_PRINT_FAMILY: print_family_field.value or "",
                font_settings.SETTING_PRINT_SIZE: print_size_field.value or str(font_settings.print_font_size(sset)),
                font_settings.SETTING_BOLD: "1" if bold_font_switch.value else "0",
                grid_settings.FIT_WIDTH_KEY: "1" if fit_width_switch.value else "0",
                grid_settings.VERTICAL_LINES_KEY: "1" if vertical_lines_switch.value else "0",
                grid_settings.DARK_LINES_KEY: "1" if dark_lines_switch.value else "0",
                grid_settings.COLUMN_TINT_KEY: "1" if column_tint_switch.value else "0",
            })
            self._notify("تم حفظ إعدادات المظهر والخط", kind="success")
            self._mark_settings_saved("appearance")
            self._apply_theme_changed()
            return True


        # ---- Crisis / Economic Emergency Mode (priority #2) ---------------
        crisis_status_text = ft.Text("", size=13, weight=ft.FontWeight.W_600)
        crisis_suggestions_list = ft.Column(spacing=6)
        crisis_toggle_btn = ft.FilledButton("تفعيل وضع الطوارئ", icon=ft.Icons.WARNING_AMBER_ROUNDED)

        def _refresh_crisis_ui():
            st = self.ctx.crisis_mode.status()
            if st["active"]:
                rate = st.get("frozen_rate") or st.get("current_rate") or 0
                crisis_status_text.value = f"⚠ مفعّل — سعر الصرف مجمّد عند {rate:,.0f} ل.س/$"
                crisis_status_text.color = Colors.DANGER
                crisis_toggle_btn.text = "إلغاء وضع الطوارئ"
                crisis_toggle_btn.icon = ft.Icons.CHECK_CIRCLE_OUTLINE
                crisis_toggle_btn.bgcolor = Colors.SUCCESS
            else:
                crisis_status_text.value = "وضع الطوارئ غير مفعّل — الأسعار تتحرك مع سعر الصرف الحالي."
                crisis_status_text.color = Colors.TEXT_SECONDARY
                crisis_toggle_btn.text = "تفعيل وضع الطوارئ"
                crisis_toggle_btn.icon = ft.Icons.WARNING_AMBER_ROUNDED
                crisis_toggle_btn.bgcolor = Colors.DANGER

        def toggle_crisis(_e=None):
            if self.ctx.crisis_mode.is_active():
                self.ctx.crisis_mode.deactivate()
                self._notify("تم إلغاء وضع الطوارئ الاقتصادي", kind="success")
            else:
                self.ctx.crisis_mode.activate(freeze_current_rate=True)
                self._notify("تم تفعيل وضع الطوارئ وتجميد سعر الصرف", kind="warning", sound_kind="warning")
            _refresh_crisis_ui()
            refresh_crisis_suggestions()
            self.page.update()

        crisis_toggle_btn.on_click = toggle_crisis

        def refresh_crisis_suggestions(_e=None):
            crisis_suggestions_list.controls.clear()
            try:
                suggestions = self.ctx.crisis_mode.reprice_suggestions(assumed_rate_increase_pct=15.0, limit=8)
            except Exception:
                suggestions = []
            if not suggestions:
                crisis_suggestions_list.controls.append(
                    ft.Text("لا توجد اقتراحات حالياً (أضف مواد بمخزون وأسعار).", size=12, color=Colors.TEXT_MUTED)
                )
            else:
                for s in suggestions:
                    crisis_suggestions_list.controls.append(
                        ft.Container(
                            ft.Column(
                                [
                                    ft.Text(s.name, size=13, weight=ft.FontWeight.W_600),
                                    ft.Text(
                                        f"الحالي: {currency.format_display_value(s.current_selling, self.ctx.settings)}  →  المقترح: {currency.format_display_value(s.suggested_selling, self.ctx.settings)}  |  {s.reason}",
                                        size=11, color=Colors.TEXT_SECONDARY,
                                    ),
                                ],
                                spacing=2,
                            ),
                            padding=10,
                            bgcolor=Colors.BACKGROUND_ALT,
                            border_radius=10,
                        )
                    )
            self.page.update()

        _refresh_crisis_ui()
        refresh_crisis_suggestions()


        # ---- Voice learning memory (self-expanding assistant) ----
        voice_stats_text = ft.Text("", size=12, color=Colors.TEXT_SECONDARY)
        voice_phrases_list = ft.Column(spacing=6)
        voice_aliases_list = ft.Column(spacing=6)
        voice_unknowns_list = ft.Column(spacing=6)

        def refresh_voice_memory(_e=None):
            learn = getattr(self.ctx, "voice_learning", None)
            voice_phrases_list.controls.clear()
            voice_aliases_list.controls.clear()
            voice_unknowns_list.controls.clear()
            if learn is None:
                voice_stats_text.value = "خدمة الذاكرة الصوتية غير مهيأة."
                self.page.update()
                return
            st = learn.stats()
            voice_stats_text.value = (
                f"{st.get('phrases', 0)} عبارة أوامر · "
                f"{st.get('item_aliases', 0)} اسماً بديلاً · "
                f"{st.get('unknowns', 0)} غير مفهومة"
            )
            phrases = learn.list_phrases(80)
            if not phrases:
                voice_phrases_list.controls.append(
                    ft.Text("لا عبارات بعد. استخدم المساعد الصوتي ليبدأ التعلم.", size=12, color=Colors.TEXT_MUTED)
                )
            for row in phrases:
                rid = int(row["id"])
                def _del_p(_e=None, i=rid):
                    try:
                        self.ctx.voice_learning.delete_phrase(i)
                        refresh_voice_memory()
                        self._notify("حُذفت العبارة", kind="info")
                    except Exception as exc:
                        self._notify_error(str(exc))
                voice_phrases_list.controls.append(
                    ft.Container(
                        ft.Row(
                            [
                                ft.Column(
                                    [
                                        ft.Text(str(row.get("phrase_raw") or row.get("phrase_norm") or ""), size=13, weight=ft.FontWeight.W_600),
                                        ft.Text(
                                            f"{row.get('action')} → {row.get('target') or '—'} · {int(row.get('hits') or 1)} مرة",
                                            size=11, color=Colors.TEXT_SECONDARY,
                                        ),
                                    ],
                                    expand=True, spacing=2,
                                ),
                                ft.IconButton(ft.Icons.DELETE_OUTLINE, icon_color=Colors.DANGER, tooltip="حذف", on_click=_del_p),
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        padding=10, border=ft.border.all(1, Colors.BORDER), border_radius=10, bgcolor=Colors.BACKGROUND_ALT,
                    )
                )
            aliases = learn.list_aliases(80)
            if not aliases:
                voice_aliases_list.controls.append(
                    ft.Text("لا أسماء بديلة بعد. علّم المساعد: تعلّم أن … تعني …", size=12, color=Colors.TEXT_MUTED)
                )
            for row in aliases:
                rid = int(row["id"])
                def _del_a(_e=None, i=rid):
                    try:
                        self.ctx.voice_learning.delete_alias(i)
                        refresh_voice_memory()
                        self._notify("حُذف الاسم البديل", kind="info")
                    except Exception as exc:
                        self._notify_error(str(exc))
                voice_aliases_list.controls.append(
                    ft.Container(
                        ft.Row(
                            [
                                ft.Column(
                                    [
                                        ft.Text(f"«{row.get('alias_raw')}» → {row.get('item_name')}", size=13, weight=ft.FontWeight.W_600),
                                        ft.Text(f"معرف {row.get('item_id')} · {int(row.get('hits') or 1)} مرة", size=11, color=Colors.TEXT_SECONDARY),
                                    ],
                                    expand=True, spacing=2,
                                ),
                                ft.IconButton(ft.Icons.DELETE_OUTLINE, icon_color=Colors.DANGER, tooltip="حذف", on_click=_del_a),
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        padding=10, border=ft.border.all(1, Colors.BORDER), border_radius=10, bgcolor=Colors.BACKGROUND_ALT,
                    )
                )
            unknowns = learn.top_unknowns(30)
            if not unknowns:
                voice_unknowns_list.controls.append(ft.Text("لا عبارات معلّقة.", size=12, color=Colors.TEXT_MUTED))
            for row in unknowns:
                raw_phrase = str(row.get("phrase_raw") or "")
                def _promote_unknown(_e=None, r=raw_phrase):
                    # Promotion (audit item #5): turn a recurring unknown
                    # phrase into a real command instead of only viewing it.
                    act_dd = ft.Dropdown(
                        label="الإجراء",
                        options=[ft.dropdown.Option(k) for k in (
                            "navigate", "pos_add", "pos_pay", "pos_clear",
                            "pos_remove_last", "pos_cart_summary", "today_sales",
                            "cash_status", "item_create", "tts_mute", "tts_unmute",
                        )],
                        value="navigate",
                    )
                    target_field = SelectAllTextField(label="الهدف (للتنقل: pos, items, finance…)")
                    phrase_field = SelectAllTextField(label="العبارة", value=r)
                    def _confirm_promote(_ev=None):
                        try:
                            learn.teach_phrase(
                                (phrase_field.value or r).strip(),
                                action=(act_dd.value or "navigate"),
                                target=(target_field.value or "").strip() or None,
                            )
                            self.page.close(dlg2)
                            refresh_voice_memory()
                            self._notify(f"حوّلت «{r}» إلى أمر دائم", kind="success")
                        except Exception as exc:
                            self._notify_error(str(exc))
                    dlg2 = ft.AlertDialog(
                        modal=True,
                        title=ft.Text("تحويل عبارة غير مفهومة إلى أمر"),
                        content=ft.Column([phrase_field, act_dd, target_field], spacing=10, tight=True),
                        actions=[
                            ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dlg2)),
                            primary_button("حفظ الأمر", on_click=_confirm_promote, width=None, size="md"),
                        ],
                    )
                    self.page.open(dlg2)
                def _delete_unknown(_e=None, r=raw_phrase):
                    try:
                        self.ctx.voice_learning.delete_unknown(r)
                        refresh_voice_memory()
                    except Exception as exc:
                        self._notify_error(str(exc))
                voice_unknowns_list.controls.append(
                    ft.Container(
                        ft.Row(
                            [
                                ft.Text(
                                    f"• {raw_phrase} ({int(row.get('hits') or 1)}×)"
                                    + (f" — {row.get('section')}" if row.get("section") else ""),
                                    size=12, color=Colors.TEXT_SECONDARY, expand=True,
                                ),
                                ft.IconButton(ft.Icons.BOLT_ROUNDED, icon_color=Colors.PRIMARY, tooltip="تحويل إلى أمر", on_click=_promote_unknown),
                                ft.IconButton(ft.Icons.DELETE_OUTLINE, icon_color=Colors.DANGER, tooltip="حذف", on_click=_delete_unknown),
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        padding=6, border=ft.border.all(1, Colors.BORDER), border_radius=8,
                    )
                )
            self.page.update()

        def clear_voice_unknowns(_e=None):
            learn = getattr(self.ctx, "voice_learning", None)
            if not learn:
                return
            n = learn.clear_unknowns()
            refresh_voice_memory()
            self._notify(f"تم مسح {n} عبارة غير مفهومة", kind="info")

        def clear_voice_all(_e=None):
            learn = getattr(self.ctx, "voice_learning", None)
            if not learn:
                return
            def confirm(_ev=None):
                try:
                    learn.clear_all_memory()
                    self.page.close(dlg)
                    refresh_voice_memory()
                    self._notify("تم مسح الذاكرة الصوتية بالكامل", kind="warning")
                except Exception as exc:
                    self._notify_error(str(exc))
            dlg = ft.AlertDialog(
                modal=True,
                title=ft.Text("مسح الذاكرة الصوتية؟"),
                content=ft.Text("سيُحذف كل ما تعلّمه المساعد على هذا الجهاز (عبارات وأسماء بديلة)."),
                actions=[
                    ft.TextButton("إلغاء", on_click=lambda _: self.page.close(dlg)),
                    danger_button("مسح الكل", on_click=confirm),
                ],
            )
            self.page.open(dlg)

        refresh_voice_memory()

        # --- LAN price-check server (customer price screens) -----------
        lan_iset = self.ctx.settings.get_all()
        lan_enabled_switch = ft.Switch(
            label="تشغيل خادم الاستعلام عن الأسعار على الشبكة المحلية",
            value=lan_settings.enabled(lan_iset),
        )
        lan_port_field = SelectAllTextField(
            label="المنفذ",
            value=str(lan_settings.port(lan_iset)),
            width=160,
            keyboard_type=ft.KeyboardType.NUMBER,
        )
        lan_title_field = SelectAllTextField(
            label="عنوان الشاشة (اختياري)",
            value=str(lan_settings.title(lan_iset)),
            width=280,
        )
        lan_idle_field = SelectAllTextField(
            label="مهلة العودة للخمول (ثانية)",
            value=str(lan_settings.idle_seconds(lan_iset)),
            width=220,
            keyboard_type=ft.KeyboardType.NUMBER,
        )
        lan_subnets_field = SelectAllTextField(
            label="قائمة السماح — CIDR مفصولة بمسافة (فارغة = الكل)",
            value=str(self.ctx.settings.get(lan_settings.ALLOWED_SUBNETS_KEY, "") or ""),
            width=380,
        )
        lan_https_switch = ft.Switch(
            label="تقديم الصفحة عبر HTTPS (يلزم لعمل كاميرا الباركود ومنع إطفاء الشاشة)",
            value=lan_settings.https_enabled(lan_iset),
        )
        lan_status_text = ft.Text("", size=12, color=Colors.TEXT_SECONDARY)
        lan_url_text = ft.Text("", size=12, color=Colors.TEXT_SECONDARY, selectable=True)

        def _render_lan_status():
            server = lan_price_server.current()
            if server is not None and server.running:
                lan_status_text.value = "الخادم يعمل الآن — اقرأ فقط."
                lan_status_text.color = Colors.SUCCESS_DARK
                lan_url_text.value = f"رابط شاشات الزبائن: {server.url}"
            else:
                lan_status_text.value = "الخادم متوقف."
                lan_status_text.color = Colors.TEXT_SECONDARY
                lan_url_text.value = ""

        def save_lan_settings(_):
            try:
                try:
                    port = int((lan_port_field.value or "").strip())
                except ValueError:
                    self._notify("أدخل رقم منفذ صحيحًا")
                    return False
                if not (lan_settings.MIN_PORT <= port <= lan_settings.MAX_PORT):
                    self._notify(
                        f"رقم المنفذ يجب أن يكون بين {lan_settings.MIN_PORT} و{lan_settings.MAX_PORT}"
                    )
                    return False
                try:
                    idle = int((lan_idle_field.value or "").strip())
                except ValueError:
                    self._notify("أدخل مهلة خمول صحيحة بالثواني")
                    return False
                if not (lan_settings.MIN_IDLE_SECONDS <= idle <= lan_settings.MAX_IDLE_SECONDS):
                    self._notify(
                        f"مهلة الخمول يجب أن تكون بين {lan_settings.MIN_IDLE_SECONDS} و{lan_settings.MAX_IDLE_SECONDS} ثانية"
                    )
                    return False
                self.ctx.settings.set_many({
                    lan_settings.ENABLED_KEY: "1" if lan_enabled_switch.value else "0",
                    lan_settings.PORT_KEY: str(port),
                    lan_settings.TITLE_KEY: (lan_title_field.value or "").strip(),
                    lan_settings.IDLE_SECONDS_KEY: str(idle),
                    lan_settings.ALLOWED_SUBNETS_KEY: (lan_subnets_field.value or "").strip(),
                    lan_settings.HTTPS_KEY: "1" if lan_https_switch.value else "0",
                })
                lan_port_field.value = str(port)
                lan_idle_field.value = str(idle)
                try:
                    lan_price_server.restart(self.ctx)
                except Exception:
                    pass
                _render_lan_status()
                self._notify("تم حفظ إعدادات شاشة الأسعار")
                self.page.update()
                return True
            except Exception as exc:
                self._notify(str(exc), kind="error")
                return False

        _render_lan_status()

        # --- LAN API server (client/server) + client config -------------
        api_iset = self.ctx.settings.get_all()
        from nano_offline.core.local_prefs import LocalPrefs

        _client_prefs = LocalPrefs(self.ctx.database_path().parent / "local_prefs.json")
        api_enabled_switch = ft.Switch(
            label="تشغيل خادم الـAPI (وضع الخادم) على الشبكة المحلية",
            value=api_settings.enabled(api_iset),
        )
        api_port_field = SelectAllTextField(
            label="منفذ الـAPI",
            value=str(api_settings.port(api_iset)),
            width=170,
            keyboard_type=ft.KeyboardType.NUMBER,
        )
        api_token_field = SelectAllTextField(
            label="رمز الخادم (اختياري)",
            value=api_settings.token(api_iset),
            width=240,
            password=True,
            can_reveal_password=True,
        )
        api_status_text = ft.Text("", size=12, color=Colors.TEXT_SECONDARY)
        api_url_text = ft.Text("", size=12, color=Colors.TEXT_SECONDARY, selectable=True)

        client_mode_switch = ft.Switch(
            label="تشغيل هذا الجهاز كعميل (يتصل بالخادم المركزي)",
            value=remote_settings.client_mode(_client_prefs),
        )
        client_url_field = SelectAllTextField(
            label="عنوان الخادم المركزي (وضع العميل)",
            hint_text="192.168.1.10:8760",
            value=remote_settings.server_url(_client_prefs),
            width=320,
        )
        client_token_field = SelectAllTextField(
            label="رمز العميل (اختياري)",
            value=remote_settings.server_token(_client_prefs),
            width=240,
            password=True,
            can_reveal_password=True,
        )
        client_save_status = ft.Text(
            "تُحفظ التغييرات تلقائيًا", size=11, color=Colors.TEXT_FAINT
        )

        def _persist_client_settings(_=None):
            # Device-local client config is saved immediately (not only via the
            # server "save" button) so toggling the switch is never lost.
            try:
                _client_prefs.set_many({
                    remote_settings.MODE_KEY: "1" if client_mode_switch.value else "0",
                    remote_settings.SERVER_URL_KEY: remote_settings.normalize_url(client_url_field.value),
                    remote_settings.SERVER_TOKEN_KEY: (client_token_field.value or "").strip(),
                })
                return True
            except Exception as exc:
                self._notify(f"تعذّر حفظ إعدادات العميل: {exc}", kind="error")
                return False

        def persist_client_settings_and_mark(event=None):
            saved = _persist_client_settings(event)
            client_save_status.value = (
                "تُحفظ التغييرات تلقائيًا" if saved else "تعذّر الحفظ"
            )
            client_save_status.color = Colors.SUCCESS_DARK if saved else Colors.DANGER
            try:
                self.page.update()
            except Exception:
                pass

        client_mode_switch.on_change = persist_client_settings_and_mark
        client_url_field._also_on_change = persist_client_settings_and_mark
        client_token_field._also_on_change = persist_client_settings_and_mark
        client_test_status = ft.Text("", size=12, color=Colors.TEXT_SECONDARY)

        def _render_api_status():
            server = lan_api_server.current()
            if server is not None and server.running:
                api_status_text.value = "خادم الـAPI يعمل — قراءة + كتابة مُصرّح بها."
                api_status_text.color = Colors.SUCCESS_DARK
                api_url_text.value = f"عنوان الخادم للعملاء: {server.url}"
            else:
                api_status_text.value = "خادم الـAPI متوقف."
                api_status_text.color = Colors.TEXT_SECONDARY
                api_url_text.value = ""

        def save_api_settings(_):
            try:
                # Keep device-local client config in sync even when the user
                # goes straight from editing it to this save button.
                _persist_client_settings()
                try:
                    port = int((api_port_field.value or "").strip())
                except ValueError:
                    self._notify("أدخل رقم منفذ API صحيحًا")
                    return False
                if not (api_settings.MIN_PORT <= port <= api_settings.MAX_PORT):
                    self._notify(
                        f"رقم منفذ API يجب أن يكون بين {api_settings.MIN_PORT} و{api_settings.MAX_PORT}"
                    )
                    return False
                self.ctx.settings.set_many({
                    api_settings.ENABLED_KEY: "1" if api_enabled_switch.value else "0",
                    api_settings.PORT_KEY: str(port),
                    api_settings.TOKEN_KEY: (api_token_field.value or "").strip(),
                })
                api_port_field.value = str(port)
                try:
                    lan_api_server.restart(self.ctx)
                except Exception:
                    pass
                _render_api_status()
                self._notify("تم حفظ إعدادات الخادم/العميل")
                self.page.update()
                return True
            except Exception as exc:
                self._notify(str(exc), kind="error")
                return False

        async def test_connection(_):
            import asyncio
            url = remote_settings.normalize_url(client_url_field.value)
            if not url:
                client_test_status.value = "أدخل عنوان الخادم أولًا."
                client_test_status.color = Colors.DANGER
                self.page.update()
                return
            client_test_status.value = "جارٍ اختبار الاتصال..."
            client_test_status.color = Colors.TEXT_SECONDARY
            self.page.update()
            try:
                info = await asyncio.to_thread(remote_client.probe, url, token=(client_token_field.value or "").strip())
                client_test_status.value = f"تم الاتصال — إصدار الخادم {info.get('version', '?')}."
                client_test_status.color = Colors.SUCCESS_DARK
            except Exception as exc:
                client_test_status.value = f"تعذر الاتصال: {exc}"
                client_test_status.color = Colors.DANGER
            self.page.update()

        _render_api_status()

        section_panels: dict[str, ft.Container] = {
            "restaurant": self._section(
                "المطعم",
                [
                    ft.Container(
                        ft.Row(
                            [
                                ft.Icon(ft.Icons.RESTAURANT_OUTLINED, size=18, color=Colors.PRIMARY),
                                ft.Column(
                                    [
                                        ft.Text("وضع المطاعم (الطلب قبل الدفع)", size=13, weight=ft.FontWeight.W_600),
                                        ft.Text(
                                            "عند التفعيل: احفظ الطلب غير مدفوع من نقطة البيع وتُطبع تذاكر الأقسام فورًا.",
                                            size=10, color=Colors.TEXT_SECONDARY,
                                        ),
                                    ],
                                    spacing=1, expand=True, tight=True,
                                ),
                                ft.Switch(
                                    value=restaurant_settings.enabled(self.ctx.settings),
                                    on_change=self._toggle_restaurant_mode,
                                ),
                            ],
                            spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        padding=ft.padding.all(10),
                        bgcolor=Colors.PRIMARY_BG,
                        border_radius=Radius.MD,
                    ),
                    ft.Container(
                        ft.Row(
                            [
                                ft.Icon(ft.Icons.APPS_ROUNDED, size=18, color=Colors.PRIMARY),
                                ft.Column(
                                    [
                                        ft.Text("استخدام الطاولات", size=13, weight=ft.FontWeight.W_600),
                                        ft.Text(
                                            "عند الإطفاء: يُسمّى كل طلب برقم تلقائي ولا تظهر الطاولات (للطلبات السريعة/التيك أواي).",
                                            size=10, color=Colors.TEXT_SECONDARY,
                                        ),
                                    ],
                                    spacing=1, expand=True, tight=True,
                                ),
                                ft.Switch(
                                    value=restaurant_settings.use_tables(self.ctx.settings),
                                    on_change=self._toggle_use_tables,
                                ),
                            ],
                            spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        padding=ft.padding.all(10),
                        bgcolor=Colors.BACKGROUND_ALT,
                        border_radius=Radius.MD,
                    ),
                    ft.Container(
                        ft.Column(
                            [
                                ft.Text("إعدادات نقطة بيع المطعم", size=13, weight=ft.FontWeight.BOLD, color=Colors.TEXT_PRIMARY),
                                self._restaurant_flag_row(
                                    "السماح بالدفع الجزئي", restaurant_settings.ALLOW_PARTIAL_KEY,
                                    "إدخال مبلغ أقل من المتبقي وإبقاء الطلب مفتوحًا",
                                ),
                                self._restaurant_flag_row(
                                    "السماح بالإكرامية", restaurant_settings.ALLOW_TIP_KEY,
                                    "إظهار حقل الإكرامية في شيت الدفع",
                                ),
                                self._restaurant_flag_row(
                                    "السماح بإلغاء الطلب", restaurant_settings.ALLOW_CANCEL_KEY,
                                    "إتاحة إلغاء طلب مفتوح (بصلاحية)",
                                ),
                                self._restaurant_flag_row(
                                    "طباعة إلغاء للمطبخ عند الإلغاء", restaurant_settings.CANCEL_PRINT_VOID_KEY,
                                    "إرسال تذكرة إلغاء لكل الأقسام",
                                ),
                            ],
                            spacing=8, tight=True,
                        ),
                    ),
                    ft.Row(
                        [
                            primary_button(
                                "الأقسام والطابعات",
                                icon=ft.Icons.PRINT_OUTLINED,
                                width=None,
                                size="md",
                                on_click=lambda _=None: open_sections_sheet(
                                    self.page,
                                    self.ctx,
                                    self._notify,
                                    lambda v: currency.format_display_value(v, self.ctx.settings),
                                    self.native_files,
                                ),
                            ),
                            secondary_button(
                                "الطاولات",
                                icon=ft.Icons.APPS_ROUNDED,
                                width=None,
                                size="md",
                                on_click=lambda _=None: open_tables_admin(
                                    self.page, self.ctx, self._notify
                                ),
                            ),
                            secondary_button(
                                "شاشة المطبخ",
                                icon=ft.Icons.RECEIPT_LONG_OUTLINED,
                                width=None,
                                size="md",
                                on_click=lambda _=None: open_kitchen_board(
                                    self.page, self.ctx, self._notify
                                ),
                            ),
                        ],
                        spacing=8, wrap=True,
                    ),
                ],
            ),
            "appearance": self._section(
                "المظهر والوضع الليلي",
                [
                    ft.Text(
                        "يتبع الهاتف مظهر الخادم عند تسجيل الدخول. عدّل المظهر من جهاز الخادم." if remote_theme else
                        "اختر مظهر التطبيق، أو اتركه يتبع النظام تلقائيًا. يمكن أيضًا "
                        "تفعيل وضع ليلي ذكي يعمل تلقائيًا خلال ساعات محددة من اليوم "
                        "بغض النظر عن الاختيار أعلاه — مثاليًا للعمل المسائي دون إجهاد للعين.",
                        size=12, color=Colors.TEXT_SECONDARY,
                    ),
                    ft.Text("مظهر التطبيق", size=12, weight=ft.FontWeight.W_600),
                    theme_mode_toggle,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("خط الواجهة وحجمه", size=12, weight=ft.FontWeight.W_600),
                    ft.Text(
                        "يُطبَّق على كل شاشات التطبيق (لا يؤثر على الطباعة).",
                        size=11, color=Colors.TEXT_FAINT,
                    ),
                    font_family_field,
                    ft.Text("حجم خط الواجهة", size=11, color=Colors.TEXT_SECONDARY),
                    font_size_field,
                    bold_font_switch,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("الطباعة (الفواتير وملفات PDF)", size=12, weight=ft.FontWeight.W_600),
                    ft.Text(
                        "خط وحجم المستندات المطبوعة وملفات PDF فقط. «مثل الواجهة» يتبع خط الواجهة.",
                        size=11, color=Colors.TEXT_FAINT,
                    ),
                    print_family_field,
                    ft.Text("حجم خط الطباعة", size=11, color=Colors.TEXT_SECONDARY),
                    print_size_field,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("الشكل والكثافة والحركة", size=12, weight=ft.FontWeight.W_600),
                    ft.Text(
                        "تتحكم في انحناء الحواف، تباعد العناصر، وسلاسة الانتقالات في كل الشاشات.",
                        size=11, color=Colors.TEXT_FAINT,
                    ),
                    ft.ResponsiveRow(
                        [
                            ft.Container(
                                SearchSelect(
                                    label="الشكل",
                                    choices=appearance_settings.SHAPES,
                                    value=appearance_settings.shape(self.ctx.settings),
                                    allow_clear=False,
                                    dropdown=True,
                                    on_change=lambda e: self._save_appearance(appearance_settings.set_shape, e.control.value),
                                ),
                                col={"xs": 12, "md": 4},
                            ),
                            ft.Container(
                                SearchSelect(
                                    label="الكثافة",
                                    choices=appearance_settings.DENSITIES,
                                    value=appearance_settings.density(self.ctx.settings),
                                    allow_clear=False,
                                    dropdown=True,
                                    on_change=lambda e: self._save_appearance(appearance_settings.set_density, e.control.value),
                                ),
                                col={"xs": 12, "md": 4},
                            ),
                            ft.Container(
                                SearchSelect(
                                    label="التباين",
                                    choices=appearance_settings.CONTRASTS,
                                    value=appearance_settings.contrast(self.ctx.settings),
                                    allow_clear=False,
                                    dropdown=True,
                                    on_change=lambda e: self._save_appearance(appearance_settings.set_contrast, e.control.value),
                                ),
                                col={"xs": 12, "md": 4},
                            ),
                        ],
                        spacing=7, run_spacing=7,
                    ),
                    ft.Switch(
                        label="الحركة والانتقالات",
                        value=appearance_settings.motion_enabled(self.ctx.settings),
                        on_change=lambda e: self._save_appearance(appearance_settings.set_motion, e.control.value),
                    ),
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("عرض التفاصيل", size=12, weight=ft.FontWeight.W_600),
                    ft.Text(
                        "تفتح التفاصيل على الهاتف في نافذة بعرض الشاشة، مع إبقاء التبويبات عند اختيارها." if phone_layout else
                        "طريقة فتح تفاصيل الصف عند النقر عليه. «لوحة جانبية» تفتح التفاصيل "
                        "بجانب القائمة عائمةً فوقها أو كتقسيم قابل للسحب.",
                        size=11, color=Colors.TEXT_FAINT,
                    ),
                    SearchSelect(
                        label="النمط",
                        choices=[("sheet", "شيت من الأسفل"), ("panel", "لوحة جانبية"), ("tabs", "لوحة بتبويبات" if phone_layout else "لوحة بتبويبات (ثابتة)")],
                        value=dv.mode(self.ctx.settings),
                        allow_clear=False, dropdown=True,
                        on_change=lambda e: self._save_detail_view(dv.MODE_KEY, e.control.value),
                    ),
                    *([] if phone_layout else [SearchSelect(
                        label="موضع اللوحة",
                        choices=[("right", "يمين"), ("left", "يسار")],
                        value=dv.placement(self.ctx.settings),
                        allow_clear=False, dropdown=True,
                        on_change=lambda e: self._save_detail_view(dv.PLACEMENT_KEY, e.control.value),
                    ),
                    SearchSelect(
                        label="طريقة اللوحة",
                        choices=[("overlay", "عائمة فوق المحتوى"), ("split", "تقسيم قابل للسحب")],
                        value=dv.layout(self.ctx.settings),
                        allow_clear=False, dropdown=True,
                        on_change=lambda e: self._save_detail_view(dv.LAYOUT_KEY, e.control.value),
                    ),
                    SelectAllTextField(
                        label="عرض اللوحة (بكسل)",
                        value=str(dv.width(self.ctx.settings)),
                        keyboard_type=ft.KeyboardType.NUMBER,
                        on_change=lambda e: self._save_detail_view(dv.WIDTH_KEY, e.control.value),
                    )]),
                    ft.Switch(
                        label="توسيع الصف داخل الجدول",
                        value=dv.row_expand(self.ctx.settings),
                        on_change=lambda e: self._save_detail_view(
                            dv.ROW_EXPAND_KEY, "1" if e.control.value else "0"
                        ),
                    ),
                    SearchSelect(
                        label="فتح محرر الفاتورة",
                        choices=[("sheet", "شيت من الأسفل"), ("tabs", "تبويب صفحة")],
                        value=str(self.ctx.settings.get("ui.invoice_editor_mode", "sheet")).strip().lower() or "sheet",
                        allow_clear=False, dropdown=True,
                        on_change=lambda e: self._save_detail_view("ui.invoice_editor_mode", e.control.value),
                    ),
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("الجداول", size=12, weight=ft.FontWeight.W_600),
                    fit_width_switch,
                    vertical_lines_switch,
                    dark_lines_switch,
                    column_tint_switch,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    theme_schedule_switch,
                    theme_schedule_row,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("خيارات تُحفظ تلقائيًا", size=11, weight=ft.FontWeight.W_600, color=Colors.TEXT_SECONDARY),
                    ft.Text("الشكل والكثافة والتباين والحركة وطريقة عرض التفاصيل تُحفظ فور تغييرها.", size=10, color=Colors.TEXT_FAINT),
                    self._settings_save_button(
                        "appearance", "حفظ إعدادات المظهر",
                        [theme_mode_toggle, theme_schedule_switch, theme_schedule_start_field,
                         theme_schedule_end_field, font_family_field, font_size_field,
                         print_family_field, print_size_field, bold_font_switch,
                         fit_width_switch, vertical_lines_switch, dark_lines_switch,
                         column_tint_switch], save_theme_settings,
                    ),
                ],
            ),
            "users": self._section(
                "المستخدمون المحليون",
                [users_toolbar, users_grid],
                responsive=False,
            ),
            "backup": self._section(
                "النسخ الاحتياطي والاسترجاع",
                [
                    ft.Text("النسخة تحتوي البيانات والمستخدمين، ولا تحتوي ترخيص الجهاز. يمكن مشاركتها عبر Android واستيراد ملف .nanobackup أو .qeidbackup من أي مزود مستندات. النسخة غير مشفرة؛ احفظها في مكان آمن.", size=12, color=Colors.WARNING_DARKER),
                    ft.Container(
                        ft.Row(
                            [
                                ft.Icon(ft.Icons.FOLDER_OPEN_OUTLINED, size=16, color=Colors.TEXT_SECONDARY),
                                ft.Column(
                                    [
                                        ft.Text("مجلد النسخ على هذا الجهاز", size=10, color=Colors.TEXT_SECONDARY),
                                        ft.Text(
                                            str(backups_dir), size=11, color=Colors.TEXT_PRIMARY,
                                            selectable=True, max_lines=2, overflow=ft.TextOverflow.ELLIPSIS,
                                        ),
                                    ],
                                    spacing=1, expand=True, tight=True,
                                ),
                            ],
                            spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        padding=10, bgcolor=Colors.BACKGROUND_ALT,
                        border=ft.border.all(1, Colors.BORDER), border_radius=Radius.MD,
                    ),
                    backup_warning_banner,
                    ft.ResponsiveRow(
                        [
                            ft.Container(backup_name, col={"xs": 12, "md": 5}),
                            ft.Container(
                                primary_button("إنشاء ومشاركة نسخة", icon=ft.Icons.BACKUP, on_click=make_and_share_backup, width=None, size="md"),
                                col={"xs": 12, "md": 4},
                            ),
                            ft.Container(
                                secondary_button("إنشاء محليًا", icon=ft.Icons.SAVE_OUTLINED, on_click=make_backup, width=None, size="md"),
                                col={"xs": 12, "md": 3},
                            ),
                        ]
                    ),
                    primary_button("استيراد نسخة من الجهاز", icon=ft.Icons.UPLOAD_FILE, on_click=import_external_backup, width=None, size="md"),
                    ft.Text("النسخ المحفوظة", size=13, weight=ft.FontWeight.BOLD, color=Colors.TEXT_SECONDARY),
                    backup_grid,
                    backup_info,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("إعدادات النسخ الاحتياطي", size=13, weight=ft.FontWeight.BOLD, color=Colors.TEXT_SECONDARY),
                    backup_auto_switch,
                    backup_exit_ask_switch,
                    backup_exit_auto_switch,
                    ft.Text("الاحتفاظ بآخر عدد من النسخ محليًا (يُحذف الأقدم تلقائيًا)", size=12, color=Colors.TEXT_SECONDARY),
                    backup_retention_field,
                    self._settings_save_button(
                        "backup", "حفظ إعدادات النسخ الاحتياطي",
                        [backup_auto_switch, backup_exit_ask_switch,
                         backup_exit_auto_switch, backup_retention_field],
                        save_backup_settings,
                    ),
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("منطقة الخطر", size=13, weight=ft.FontWeight.BOLD, color=Colors.DANGER_DARKER),
                    ft.Text(
                        "تصفير الإعدادات وتهيئة قاعدة البيانات يتطلبان كلمة مرور المدير ونسخة احتياطية."
                        if self._init_flow is not None else "لتصفير الإعدادات أو تهيئة قاعدة البيانات، استخدم الخادم.",
                        size=11, color=Colors.TEXT_SECONDARY,
                    ),
                    ft.OutlinedButton(
                        "تنظيف النسخ القديمة الآن",
                        icon=ft.Icons.DELETE_SWEEP,
                        on_click=prune_backups_now,
                    ),
                    ft.OutlinedButton(
                        "تصفير الإعدادات (يُبقي البيانات)",
                        icon=ft.Icons.RESTART_ALT,
                        style=ft.ButtonStyle(color=Colors.DANGER),
                        on_click=reset_settings_guarded,
                        visible=self._init_flow is not None,
                    ),
                    ft.OutlinedButton(
                        "تهيئة قاعدة البيانات",
                        icon=ft.Icons.RESTART_ALT,
                        style=ft.ButtonStyle(color=Colors.DANGER),
                        on_click=initialize_database_guarded,
                        visible=self._init_flow is not None,
                    ),
                ],
            ),
            "license": self._section(
                "ترخيص كاشير",
                [
                    ft.Text(
                        f"يُستخدم مفتاح الترخيص ومعرّف الجهاز للتحقق من صلاحية نسخة {branding.APP_NAME_AR}. "
                        "لا تُرسل بيانات العمل مثل الفواتير أو العملاء أو الموردين أو المخزون، "
                        "ويمكنك متابعة العمل دون اتصال بعد التفعيل.",
                        size=12,
                        color=Colors.TEXT_MUTED,
                    ),
                    ft.Row(
                        [
                            ft.Text("معرّف الجهاز (بيانات خاصة)", size=11, color=Colors.TEXT_SECONDARY),
                            license_reveal_button,
                        ],
                        spacing=4,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    license_device,
                    ft.ResponsiveRow(
                        [
                            ft.Container(license_key, col={"xs": 12, "md": 8}),
                            ft.Container(activation_button, col={"xs": 12, "md": 4}),
                        ]
                    ),
                    activation_progress,
                    license_state,
                    ft.Row(
                        [
                            license_days,
                            ft.Container(expand=True),
                            ft.OutlinedButton(
                                "تحديث الحالة",
                                icon=ft.Icons.REFRESH,
                                on_click=lambda _: (refresh_license(), self.page.update()),
                            ),
                            ft.OutlinedButton(
                                "إعادة التحقق",
                                icon=ft.Icons.CLOUD_SYNC_OUTLINED,
                                on_click=lambda _: self.page.run_task(revalidate_online),
                            ),
                            ft.OutlinedButton(
                                "الدعم الفني",
                                icon=ft.Icons.SUPPORT_AGENT_ROUNDED,
                                on_click=lambda _: self.page.run_task(open_support),
                            ),
                        ],
                        spacing=8,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                ],
            ),
            "branding": self._section(
                "هوية الشركة والفواتير",
                [
                    ft.Text(
                        "اختر لون الهوية ليوحّد مظهر كاشير والمستندات. تُشتق درجات متناسقة تلقائيًا للوضعين النهاري والليلي، "
                        "مع الحفاظ على ألوان النجاح والتحذير والخطأ.",
                        size=12,
                        color=Colors.TEXT_SECONDARY,
                    ),
                    ft.ResponsiveRow(
                        [
                            ft.Container(company_name_field, col={"xs": 12, "md": 6}),
                            ft.Container(currency_field, col={"xs": 12, "md": 6}),
                            ft.Container(display_currency_group, col={"xs": 12, "md": 6}),
                            ft.Container(exchange_rate_field, col={"xs": 12, "md": 6}),
                            ft.Container(price_decimals_field, col={"xs": 12, "md": 4}),
                            ft.Container(qty_decimals_field, col={"xs": 12, "md": 4}),
                            ft.Container(total_decimals_field, col={"xs": 12, "md": 4}),
                        ]
                    ),
                    ft.Text(
                        "كل الأسعار محفوظة داخليًا بالدولار دائمًا؛ اختيار \"الليرة السورية\" يعرض المبالغ مضروبة بسعر الصرف، واختيار \"الدولار الأمريكي\" يعرضها كما هي مخزَّنة دون تحويل. تغيير أي من هذين الخيارين لا يُعيد حساب أي بيانات قديمة — إنه تغيير في العرض فقط.",
                        size=11, color=Colors.TEXT_FAINT,
                    ),
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("الملف التجاري", size=12, weight=ft.FontWeight.W_600),
                    ft.Text(
                        "يغيّر عناوين الفاتورة وعمود البنود والمرجع حسب نشاطك. تُحفظ هذه الاختيارات مع كل فاتورة جديدة، فلا تتغيّر إعادة طباعة الفواتير القديمة.",
                        size=11, color=Colors.TEXT_FAINT,
                    ),
                    ft.ResponsiveRow(
                        [
                            ft.Container(business_type_field, col={"xs": 12, "md": 6}),
                            ft.Container(business_phone_field, col={"xs": 12, "md": 6}),
                            ft.Container(business_address_field, col={"xs": 12, "md": 6}),
                            ft.Container(business_tax_number_field, col={"xs": 12, "md": 6}),
                        ]
                    ),
                    business_profile_preview,
                    ft.Text("شعار الشركة", size=12, weight=ft.FontWeight.W_600),
                    ft.Row(
                        [
                            logo_preview,
                            ft.Column(
                                [
                                    ft.OutlinedButton("رفع شعار", icon=ft.Icons.UPLOAD_OUTLINED, on_click=pick_logo),
                                    ft.TextButton("إزالة الشعار", icon=ft.Icons.DELETE_OUTLINE, on_click=clear_logo),
                                ],
                                spacing=2,
                            ),
                        ],
                        spacing=12,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Text("ثيمات الهوية", size=12, weight=ft.FontWeight.W_600),
                    ft.Text(
                        "اختر من 12 لونًا متناسقًا. يظهر الثيم في الأزرار والتبويبات والعناصر المحددة، "
                        "ويُستخدم أيضًا في الفواتير والتقارير المطبوعة.",
                        size=11,
                        color=Colors.TEXT_FAINT,
                    ),
                    ft.ResponsiveRow(
                        [
                            ft.Container(swatch(color, label), col={"xs": 6, "sm": 4, "md": 3})
                            for color, label in brand_presets
                        ],
                        spacing=8,
                        run_spacing=8,
                        rtl=True,
                    ),
                    ft.Text("نمط لون الهوية", size=12, weight=ft.FontWeight.W_600),
                    ft.Text(
                        "«متدرّج» يمنح الأسطح البارزة تدرّجًا لونيًا، و«مشبع» يجعلها لونًا صريحًا "
                        "مسطّحًا بالكامل — جرّب المعاينة بالأسفل ثم احفظ.",
                        size=11, color=Colors.TEXT_FAINT,
                    ),
                    brand_style_toggle,
                    ft.Container(
                        # No wrap=True: Flutter's Wrap can't host the
                        # expand=True column below, so this theme preview used
                        # to paint as a gray box (same class as the dashboard
                        # day-close card fix / segmented_toggle.py).
                        ft.Row(
                            [
                                ft.Column(
                                    [
                                        brand_preview_name,
                                        ft.Text("معاينة الزر والعنصر المحدد قبل الحفظ", size=10, color=Colors.TEXT_FAINT),
                                    ],
                                    spacing=3,
                                    expand=True,
                                ),
                                brand_preview_selected,
                                brand_preview_primary,
                            ],
                            spacing=10,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        padding=12,
                        bgcolor=Colors.WHITE,
                        border=ft.border.all(1, Colors.BORDER),
                        border_radius=Radius.LG,
                    ),
                    self._settings_save_button(
                        "branding", "حفظ الهوية",
                        [company_name_field, currency_field, display_currency_field,
                         exchange_rate_field, price_decimals_field, qty_decimals_field,
                         total_decimals_field, business_type_field, business_phone_field,
                         business_address_field, business_tax_number_field,
                         brand_style_toggle], save_branding,
                    ),
                ],
            ),
            "audit": self._section(
                "سجل التدقيق",
                [
                    ft.Text(
                        "سجل موحّد للأنشطة الإدارية والتغييرات المهمة، يوضح وقت العملية ونوعها والمنفذ والتفاصيل، مع البحث والتصفية.",
                        size=12,
                        color=Colors.TEXT_SECONDARY,
                    ),
                    ft.Row(
                        [
                            ft.Container(audit_search, width=280),
                            audit_entity_dd,
                            audit_from_field,
                            audit_to_field,
                            ft.OutlinedButton("هذا الشهر", on_click=lambda _: set_audit_period("month")),
                            ft.OutlinedButton("آخر 30 يومًا", on_click=lambda _: set_audit_period("30")),
                            ft.OutlinedButton("كل الفترة", on_click=lambda _: set_audit_period("all")),
                            ft.Container(expand=True),
                            ft.OutlinedButton("تحديث", icon=ft.Icons.REFRESH, on_click=refresh_audit),
                        ],
                        spacing=8,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Row(
                        [
                            ft.Text("سجل العمليات", size=13, weight=ft.FontWeight.BOLD),
                            ft.Container(expand=True),
                            audit_count_label,
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Container(
                        audit_rows_view,
                        height=420,
                        padding=8,
                        bgcolor=Colors.WHITE,
                        border=ft.border.all(1, Colors.BORDER),
                        border_radius=Radius.LG,
                    ),
                    ft.Row(
                        [audit_load_more],
                        alignment=ft.MainAxisAlignment.CENTER,
                    ),
                ],
            ),
            "barcode": self._section(
                "إعدادات الباركود",
                [
                    ft.Text("تُطبَّق فورًا على المواد ونقطة البيع وملصقات الطباعة دون إعادة تشغيل.", size=12, color=Colors.TEXT_SECONDARY),
                    ft.Row([barcode_preview], alignment=ft.MainAxisAlignment.CENTER),
                    ft.Text("نوع الباركود الافتراضي عند التوليد", size=12, weight=ft.FontWeight.W_600),
                    barcode_kind_field,
                    barcode_prefix_field,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("التحقق والتنبيهات", size=12, weight=ft.FontWeight.W_600),
                    barcode_auto_generate_switch,
                    barcode_similar_switch,
                    barcode_checksum_switch,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("ملصقات الطباعة", size=12, weight=ft.FontWeight.W_600),
                    ft.Text("نوع الطابعة", size=11, color=Colors.TEXT_SECONDARY),
                    barcode_layout_field,
                    barcode_sheet_only_box,
                    barcode_roll_only_box,
                    ft.Text("محتوى كل ملصق", size=11, color=Colors.TEXT_SECONDARY),
                    barcode_show_price_switch,
                    barcode_show_company_switch,
                    ft.Text(
                        "اسم الشركة داخل الملصق مستقل عن ترويسة صفحة A4.",
                        size=10, color=Colors.TEXT_SECONDARY,
                    ),
                    barcode_show_text_switch,
                    barcode_price_qr_switch,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("تنبيه المسح في نقطة البيع", size=12, weight=ft.FontWeight.W_600),
                    barcode_scan_feedback_field,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("سرعة التقاط الباركود من الماسح الضوئي", size=12, weight=ft.FontWeight.W_600),
                    ft.Text(
                        "مهلة الفراغ بين أحرف الماسح. إن كان الماسح يسقط أحرفًا فاختر «بطيء» أو «بطيء جدًا».",
                        size=11, color=Colors.TEXT_FAINT,
                    ),
                    barcode_scan_gap_field,
                    self._settings_save_button(
                        "barcode", "حفظ إعدادات الباركود",
                        [barcode_kind_field, barcode_prefix_field,
                         barcode_auto_generate_switch, barcode_similar_switch,
                         barcode_checksum_switch, barcode_layout_field,
                         barcode_roll_width_field, barcode_columns_field,
                         barcode_size_field, barcode_show_text_switch,
                         barcode_price_qr_switch, barcode_show_price_switch,
                         barcode_show_company_switch, barcode_scan_feedback_field,
                         barcode_scan_gap_field], save_barcode_settings,
                    ),
                ],
            ),
            "invoice": self._section(
                "إعدادات الفواتير",
                [
                    ft.Text("تُطبَّق فورًا على قائمة الفواتير والطباعة/PDF لكل الفواتير القديمة والجديدة.", size=12, color=Colors.TEXT_SECONDARY),
                    ft.Text("رقم الفاتورة المعروض", size=12, weight=ft.FontWeight.W_600),
                    invoice_prefix_field,
                    ft.Text("عدد الأرقام", size=11, color=Colors.TEXT_SECONDARY),
                    invoice_padding_field,
                    invoice_show_number_switch,
                    invoice_show_barcode_switch,
                    ft.Text("رقم الفاتورة والباركود مخفيان افتراضيًا في الطباعة، ويظهران فقط عند تفعيلهما.", size=11, color=Colors.TEXT_SECONDARY),
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("الاستحقاق والتأخر", size=12, weight=ft.FontWeight.W_600),
                    ft.ResponsiveRow(
                        [
                            ft.Container(invoice_due_days_field, col={"xs": 12, "md": 6}),
                            ft.Container(invoice_overdue_days_field, col={"xs": 12, "md": 6}),
                        ]
                    ),
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("محتوى الطباعة", size=12, weight=ft.FontWeight.W_600),
                    invoice_show_exchange_rate_switch,
                    invoice_show_progress_switch,
                    invoice_show_remaining_switch,
                    invoice_show_unit_equiv_switch,
                    invoice_verify_qr_switch,
                    ft.Text("سعر الصرف ومعادل الدولار وشريط السداد والمبلغ المتبقي ومعادل الوحدة وQR مخفية افتراضيًا.", size=11, color=Colors.TEXT_SECONDARY),
                    invoice_footer_field,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("سياسة المخزون", size=12, weight=ft.FontWeight.W_600),
                    invoice_negative_stock_switch,
                    invoice_show_stock_badge_switch,
                    invoice_edit_total_price_switch,
                    invoice_edit_total_qty_switch,
                    ft.Text("يُحفظ إذن المخزون السالب مع كل فاتورة، فلا تتأثر الفواتير القديمة بتغيير الإعداد لاحقًا.", size=11, color=Colors.TEXT_SECONDARY),
                    self._settings_save_button(
                        "invoice", "حفظ إعدادات الفواتير",
                        [invoice_prefix_field, invoice_padding_field,
                         invoice_due_days_field, invoice_overdue_days_field,
                         invoice_footer_field, invoice_show_number_switch,
                         invoice_show_barcode_switch, invoice_show_exchange_rate_switch,
                         invoice_show_progress_switch, invoice_show_remaining_switch,
                         invoice_show_unit_equiv_switch, invoice_verify_qr_switch,
                         invoice_negative_stock_switch, invoice_show_stock_badge_switch,
                         invoice_edit_total_price_switch, invoice_edit_total_qty_switch],
                        save_invoice_settings,
                    ),
                ],
            ),
            "pos": self._section(
                "إعدادات نقطة البيع",
                [
                    ft.Text("تُطبَّق في المرة القادمة التي يفتح فيها أي مستخدم نقطة البيع.", size=12, color=Colors.TEXT_SECONDARY),
                    pos_auto_print_switch,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("عدد أزرار المبالغ الجاهزة في شاشة الدفع", size=12, weight=ft.FontWeight.W_600),
                    pos_quick_cash_field,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("سياسة المخزون في السلة", size=12, weight=ft.FontWeight.W_600),
                    pos_negative_stock_switch,
                    pos_show_stock_switch,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("اختصارات لوحة المفاتيح", size=12, weight=ft.FontWeight.W_600),
                    pos_f12_print_switch,
                    self._settings_save_button(
                        "pos", "حفظ إعدادات نقطة البيع",
                        [pos_auto_print_switch, pos_quick_cash_field,
                         pos_negative_stock_switch, pos_show_stock_switch,
                         pos_f12_print_switch], save_pos_settings,
                    ),
                ],
            ),
            "stocktake": self._section(
                "إعدادات الجرد",
                [
                    ft.Text("تُطبَّق في المرة القادمة التي يفتح فيها أي مستخدم شاشة الجرد بالمسح المستمر.", size=12, color=Colors.TEXT_SECONDARY),
                    ft.Text("مهلة تجاهل إعادة مسح نفس الباركود", size=12, weight=ft.FontWeight.W_600),
                    stocktake_cooldown_field,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    stocktake_sound_switch,
                    self._settings_save_button(
                        "stocktake", "حفظ إعدادات الجرد",
                        [stocktake_cooldown_field, stocktake_sound_switch],
                        save_stocktake_settings,
                    ),
                ],
            ),
            "notifications": self._section(
                "الإشعارات والتنبيهات",
                [
                    ft.Text(
                        "إدارة قواعد التنبيه وقنوات التوصيل وساعات الهدوء، مع سجل موحّد للتنبيهات ومحاولات الإرسال.",
                        size=12,
                        color=Colors.TEXT_SECONDARY,
                    ),
                    self.notification_center.show_settings(embedded=True)
                    if self.notification_center
                    else ft.Text("إعدادات الإشعارات غير متاحة.", color=Colors.TEXT_MUTED),
                ],
                responsive=False,
            ),
            "sound": self._section(
                "النظام الصوتي",
                [
                    ft.Text(
                        "نغمات قصيرة تصاحب كل رسالة نجاح/خطأ/تنبيه في التطبيق تلقائيًا "
                        "(نقطة البيع، الجرد، الفواتير، تسجيل الدخول، إلخ)، بالإضافة إلى ست نغمات "
                        "مخصصة لأكثر الأحداث تكرارًا: مسح الباركود، حفظ الفاتورة/الدفعة، حذف "
                        "فاتورة/مادة/طرف، تسجيل الدخول، تنبيه جديد بمركز الإشعارات، وباركود غير "
                        "موجود — تُطبَّق فورًا دون إعادة تشغيل.",
                        size=12, color=Colors.TEXT_SECONDARY,
                    ),
                    sound_enabled_switch,
                    ft.Text("مستوى الصوت", size=12, weight=ft.FontWeight.W_600),
                    sound_volume_field,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("تفعيل حسب نوع الرسالة", size=12, weight=ft.FontWeight.W_600),
                    sound_kind_success_switch,
                    sound_kind_error_switch,
                    sound_kind_warning_switch,
                    sound_kind_info_switch,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("نغمات مخصصة لأحداث معينة", size=12, weight=ft.FontWeight.W_600),
                    sound_kind_scan_switch,
                    sound_kind_save_switch,
                    sound_kind_delete_switch,
                    sound_kind_login_switch,
                    sound_kind_notify_switch,
                    sound_kind_barcode_error_switch,
                    sound_kind_line_add_switch,
                    sound_kind_pick_switch,
                    sound_kind_cell_switch,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("معاينة", size=12, weight=ft.FontWeight.W_600),
                    ft.Row(
                        [
                            ft.OutlinedButton("نجاح", icon=ft.Icons.CHECK_CIRCLE_OUTLINE, on_click=preview_sound("success")),
                            ft.OutlinedButton("خطأ", icon=ft.Icons.ERROR_OUTLINE, on_click=preview_sound("error")),
                            ft.OutlinedButton("تنبيه", icon=ft.Icons.WARNING_AMBER_OUTLINED, on_click=preview_sound("warning")),
                            ft.OutlinedButton("عادي", icon=ft.Icons.INFO_OUTLINE, on_click=preview_sound("info")),
                            ft.OutlinedButton("مسح باركود", icon=ft.Icons.QR_CODE_SCANNER, on_click=preview_sound("scan")),
                            ft.OutlinedButton("حفظ", icon=ft.Icons.SAVE_OUTLINED, on_click=preview_sound("save")),
                            ft.OutlinedButton("حذف", icon=ft.Icons.DELETE_OUTLINE, on_click=preview_sound("delete")),
                            ft.OutlinedButton("تسجيل دخول", icon=ft.Icons.LOGIN_ROUNDED, on_click=preview_sound("login")),
                            ft.OutlinedButton("تنبيه جديد", icon=ft.Icons.NOTIFICATIONS_ACTIVE_OUTLINED, on_click=preview_sound("notify")),
                            ft.OutlinedButton("باركود غير موجود", icon=ft.Icons.QR_CODE_2_OUTLINED, on_click=preview_sound("barcode_error")),
                            ft.OutlinedButton("إضافة بند", icon=ft.Icons.PLAYLIST_ADD, on_click=preview_sound("line_add")),
                            ft.OutlinedButton("اختيار مادة", icon=ft.Icons.CHECKLIST, on_click=preview_sound("pick")),
                            ft.OutlinedButton("تعديل خلية", icon=ft.Icons.GRID_ON, on_click=preview_sound("cell")),
                        ],
                        spacing=8, wrap=True,
                    ),
                    ft.Row(
                        [
                            self._settings_save_button(
                                "sound", "حفظ إعدادات الصوت",
                                [sound_enabled_switch, sound_volume_field,
                                 sound_kind_success_switch, sound_kind_error_switch,
                                 sound_kind_warning_switch, sound_kind_info_switch,
                                 sound_kind_scan_switch, sound_kind_save_switch,
                                 sound_kind_delete_switch, sound_kind_login_switch,
                                 sound_kind_notify_switch, sound_kind_barcode_error_switch,
                                 sound_kind_line_add_switch, sound_kind_pick_switch,
                                 sound_kind_cell_switch], save_sound_settings,
                            ),
                            ft.OutlinedButton("تشخيص المشكلة", icon=ft.Icons.HEALTH_AND_SAFETY_OUTLINED, on_click=open_sound_diagnosis),
                        ],
                        spacing=8, wrap=True,
                    ),
                ],
                responsive=False,
            ),
            "reports": self._section(
                "إعدادات التقارير",
                [
                    ft.Text("تُطبَّق في المرة القادمة التي يفتح فيها أي مستخدم مركز التقارير.", size=12, color=Colors.TEXT_SECONDARY),
                    ft.Text("التقرير الافتراضي عند الفتح", size=12, weight=ft.FontWeight.W_600),
                    reports_default_type_field,
                    ft.Text("المدى الزمني الافتراضي", size=12, weight=ft.FontWeight.W_600),
                    reports_default_range_field,
                    self._settings_save_button(
                        "reports", "حفظ إعدادات التقارير",
                        [reports_default_type_field, reports_default_range_field],
                        save_reporting_settings,
                    ),
                ],
            ),

            "crisis": self._section(
                "وضع الطوارئ الاقتصادي",
                [
                    ft.Text(
                        "عند تقلب سعر الصرف أو عدم استقرار السوق، فعّل وضع الطوارئ لتجميد سعر الصرف الحالي "
                        "والحصول على اقتراحات لإعادة تسعير المواد التي سيتأثر هامشها.",
                        size=12, color=Colors.TEXT_SECONDARY,
                    ),
                    crisis_status_text,
                    crisis_toggle_btn,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("اقتراحات إعادة التسعير (افتراض ارتفاع الدولار 15%)", size=12, weight=ft.FontWeight.W_600),
                    crisis_suggestions_list,
                    ft.OutlinedButton("تحديث الاقتراحات", icon=ft.Icons.REFRESH, on_click=refresh_crisis_suggestions),
                ],
            ),


            "voice": self._section(
                "الذاكرة الصوتية (التعلم الذاتي)",
                [
                    ft.Text(
                        "هنا العبارات وأسماء المواد التي تعلّمها المساعد على هذا الجهاز. "
                        "يمكنك حذف أي بند خاطئ. التعليم الصوتي: «تعلّم أن بيبسي تعني …».",
                        size=12, color=Colors.TEXT_SECONDARY,
                    ),
                    voice_stats_text,
                    ft.Row(
                        [
                            ft.OutlinedButton("تحديث", icon=ft.Icons.REFRESH, on_click=lambda e: refresh_voice_memory()),
                            ft.OutlinedButton("مسح غير المفهوم", icon=ft.Icons.CLEAR_ALL, on_click=clear_voice_unknowns),
                            ft.OutlinedButton("مسح كل الذاكرة", icon=ft.Icons.DELETE_FOREVER_OUTLINED, on_click=clear_voice_all),
                        ],
                        spacing=8,
                        wrap=True,
                    ),
                    ft.Text("العبارات المتعلَّمة", size=13, weight=ft.FontWeight.W_600),
                    voice_phrases_list,
                    ft.Text("أسماء المواد البديلة", size=13, weight=ft.FontWeight.W_600),
                    voice_aliases_list,
                    ft.Text("عبارات لم تُفهم (الأكثر تكراراً)", size=13, weight=ft.FontWeight.W_600),
                    voice_unknowns_list,
                ],
                responsive=False,
            ),
            "lan": self._section(
                "شاشة الأسعار على الشبكة المحلية",
                [
                    ft.Text(
                        "يُشغّل هذا خادمًا محليًا للقراءة فقط، فتعرض شاشات الزبائن (متصفح + قارئ باركود) "
                        "سعر أي منتج بمسح باركوده عبر الشبكة المحلية.",
                        size=12, color=Colors.TEXT_SECONDARY,
                    ),
                    lan_enabled_switch,
                    lan_title_field,
                    ft.Row(
                        [lan_port_field, lan_idle_field],
                        spacing=12,
                        wrap=True,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    lan_subnets_field,
                    lan_https_switch,
                    ft.Row(
                        [
                            self._settings_save_button(
                                "lan", "حفظ وتشغيل",
                                [lan_enabled_switch, lan_title_field, lan_port_field,
                                 lan_idle_field, lan_subnets_field, lan_https_switch],
                                save_lan_settings,
                            ),
                        ],
                    ),
                    lan_status_text,
                    lan_url_text,
                    ft.Text(
                        "قراءة فقط — لا تُعرض أي بيانات بيع أو إدارة على شاشة الزبائن.",
                        size=11, color=Colors.TEXT_FAINT,
                    ),
                ],
            ),
            "server": self._section(
                "الخادم والعميل (شبكة محلية)",
                [
                    ft.Text(
                        "وضع الخادم: جهاز مركزي يملك البيانات ويخدم بقية الأجهزة عبر الـAPI. "
                        "وضع العميل: أجهزة تتصل بالخادم (العنوان أدناه).",
                        size=12, color=Colors.TEXT_SECONDARY,
                    ),
                    api_enabled_switch,
                    ft.Row(
                        [api_port_field, api_token_field],
                        spacing=12,
                        wrap=True,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    self._settings_save_button(
                        "api", "حفظ وتشغيل الخادم",
                        [api_enabled_switch, api_port_field, api_token_field],
                        save_api_settings,
                    ),
                    api_status_text,
                    api_url_text,
                    ft.Divider(height=1, color=Colors.BACKGROUND_ALT),
                    ft.Text("العميل: عنوان الخادم المركزي", size=12, weight=ft.FontWeight.W_600),
                    client_mode_switch,
                    client_url_field,
                    client_token_field,
                    client_save_status,
                    ft.Row([
                        ft.OutlinedButton("اختبار الاتصال", icon=ft.Icons.REFRESH, on_click=test_connection),
                    ]),
                    client_test_status,
                    ft.Text(
                        "يُحفظ المفتاح والعنوان فورًا، ويتفعّل وضع العميل بعد إعادة تشغيل التطبيق "
                        "بشرط تشغيل الخادم على الجهاز الرئيسي. عند تعذّر الاتصال يمكنك إعادة المحاولة أو اختيار العمل محليًا.",
                        size=11, color=Colors.TEXT_FAINT,
                    ),
                ],
            ),
            "updates": self._section("تحديثات البرنامج", self._updates_panel()),
        }

        TABS = list(ADMIN_TABS)
        session_now = self.ctx.auth.current()
        can_users = bool(session_now and session_now.can("admin_users"))
        can_backup = bool(session_now and session_now.can("admin_backup"))
        TABS = [
            tab for tab in TABS
            if (tab[0] == "backup" and can_backup) or (tab[0] != "backup" and can_users)
        ]
        allowed_tab_keys = {tab[0] for tab in TABS}
        initial = getattr(self, "_pending_section", None)
        if initial not in allowed_tab_keys:
            initial = TABS[0][0] if TABS else "users"
        self._pending_section = None
        self._active_admin_section = initial
        tab_state = {"active": initial}
        section_nav = ft.Row(spacing=2, scroll=ft.ScrollMode.AUTO, vertical_alignment=ft.CrossAxisAlignment.END)

        for key, panel in section_panels.items():
            panel.visible = key == tab_state["active"]

        def _render_section_nav() -> None:
            section_nav.controls = []
            for key, label, icon in TABS:
                active = key == tab_state["active"]
                section_nav.controls.append(
                    make_tab_item(
                        label, icon, active=active, size=11,
                        on_click=lambda section=key: switch_section(section),
                    )
                )

        def switch_section(key: str):
            if key == tab_state["active"] or key not in section_panels:
                return
            tab_state["active"] = key
            self._active_admin_section = key
            for k, panel in section_panels.items():
                panel.visible = k == key
            _render_section_nav()
            self.page.update()

        _render_section_nav()
        if self.on_context_actions:
            self.on_context_actions([])

        self.content.content = ft.Column(
            [
                status_strip,
                ft.Container(
                    section_nav,
                    border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
                ),
                ft.Container(
                    ft.Column(list(section_panels.values()), spacing=12, scroll=ft.ScrollMode.AUTO, expand=True),
                    expand=True,
                ),
            ],
            spacing=14,
            expand=True,
        )
        self.page.update()
