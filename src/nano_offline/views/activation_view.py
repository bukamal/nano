from __future__ import annotations

import asyncio

import flet as ft

from nano_offline.core.toast import toast
from nano_offline.core import branding
from nano_offline.core.qr_gen import qr_png_base64

from nano_offline.components import SelectAllTextField, auth_scaffold
from nano_offline.version import APP_VERSION
from nano_offline.core.theme import Colors, Radius, Shadow, STATUS_STYLES as _STATUS_STYLES


class ActivationGate:
    """First-run and invalid-license gate for Cashir."""

    def __init__(self, page: ft.Page, ctx, *, on_success):
        self.page = page
        self.ctx = ctx
        self.on_success = on_success

        # -- responsive sizing, mirrored from LoginGate: the card caps at
        # 420 but shrinks if the window is narrower, and every fixed-width
        # child below derives from the same value so nothing overflows. --
        self._card_width = min(420, page.width - 32) if page.width else 420
        self._content_width = max(240, self._card_width - 52)

        self.key = SelectAllTextField(
            label="مفتاح الترخيص",
            hint_text="XXXX-XXXX-XXXX-XXXX",
            password=True,
            can_reveal_password=True,
            text_align=ft.TextAlign.CENTER,
            border_radius=Radius.MD,
            border_color=Colors.BORDER,
            focused_border_color=Colors.PRIMARY,
            bgcolor=Colors.BACKGROUND_ALT,
            filled=True,
            prefix_icon=ft.Icons.VPN_KEY_ROUNDED,
            width=self._content_width,
        )

        # -- status pill (icon + text; recolors per state instead of a bare Text) --
        self._status_icon = ft.Icon(ft.Icons.INFO_OUTLINE_ROUNDED, size=16, color=Colors.TEXT_SECONDARY)
        self._status_text = ft.Text("", size=12, text_align=ft.TextAlign.CENTER, expand=True)
        self.status = ft.Container(
            ft.Row(
                [self._status_icon, self._status_text],
                spacing=6,
                alignment=ft.MainAxisAlignment.CENTER,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.padding.symmetric(horizontal=12, vertical=8),
            border_radius=Radius.SM,
            bgcolor=Colors.BACKGROUND_ALT,
            border=ft.border.all(1, Colors.BORDER),
            width=self._content_width,
            animate=ft.Animation(200, ft.AnimationCurve.EASE_OUT),
        )

        self.progress = ft.ProgressBar(
            width=self._content_width,
            visible=False,
            color=Colors.PRIMARY,
            bgcolor=Colors.PRIMARY_BG,
            border_radius=20,
        )

        # -- CTA: a gradient "button" container (FilledButton can't carry a
        # gradient fill), matching the gradient language used by the brand
        # panel in components/auth_layout.py. --
        self._activate_icon = ft.Icon(ft.Icons.VERIFIED_USER_ROUNDED, color=Colors.WHITE, size=20)
        self._activate_label = ft.Text("تفعيل الآن", color=Colors.WHITE, weight=ft.FontWeight.BOLD, size=15)
        self.activate_button = ft.Container(
            ft.Row(
                [self._activate_icon, self._activate_label],
                spacing=8,
                alignment=ft.MainAxisAlignment.CENTER,
            ),
            width=self._content_width,
            height=50,
            border_radius=Radius.MD,
            gradient=ft.LinearGradient(
                colors=[Colors.BRAND_START, Colors.BRAND_MID, Colors.BRAND_CYAN],
                begin=ft.alignment.center_left,
                end=ft.alignment.center_right,
            ),
            shadow=ft.BoxShadow(blur_radius=18, spread_radius=0, color=Colors.PRIMARY_BORDER, offset=ft.Offset(0, 6)),
            alignment=ft.alignment.center,
            ink=True,
            on_click=self._activate,
            animate_opacity=200,
        )

        # Telegram-assisted activation: a request/approval flow for customers
        # who do not have a license key yet. The QR + link are revealed only
        # after they start a request.
        self._busy = False
        self._done = False
        self._support_url = ""
        self._tg_button = ft.TextButton(
            "لم تجد مفتاحًا؟ اطلب تفعيلًا عبر تيليجرام",
            icon=ft.Icons.SEND_ROUNDED,
            on_click=self._request_via_telegram,
        )
        self.support_button = ft.TextButton(
            "الدعم الفني",
            icon=ft.Icons.SUPPORT_AGENT_ROUNDED,
            on_click=self._open_support,
        )
        # Optional contact shown to support in the request card (name/phone).
        self.contact = SelectAllTextField(
            label="اسمك/هاتفك للدعم (اختياري)",
            hint_text="مثال: أحمد — 09xxxxxxxx",
            text_align=ft.TextAlign.CENTER,
            border_radius=Radius.MD,
            border_color=Colors.BORDER,
            focused_border_color=Colors.PRIMARY,
            bgcolor=Colors.BACKGROUND_ALT,
            filled=True,
            prefix_icon=ft.Icons.BADGE_OUTLINED,
            width=self._content_width,
        )
        self._pending_qr = ft.Image(width=168, height=168, visible=False, border_radius=Radius.SM)
        self._pending_hint = ft.Text("", size=10, color=Colors.TEXT_SECONDARY, text_align=ft.TextAlign.CENTER)
        self._pending_panel = ft.Container(
            ft.Column(
                [self._pending_qr, self._pending_hint],
                spacing=6,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            visible=False,
            padding=ft.padding.symmetric(vertical=6),
        )

        # entrance-animated wrapper for the whole card
        self._card: ft.Container | None = None

    def _set_status(self, kind: str, text: str) -> None:
        icon, color, bgcolor, border = _STATUS_STYLES.get(kind, _STATUS_STYLES["info"])
        self._status_icon.name = icon
        self._status_icon.color = color
        self._status_text.value = text
        self._status_text.color = color
        self.status.bgcolor = bgcolor
        self.status.border = ft.border.all(1, border)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.progress.visible = busy
        self.key.disabled = busy
        self.activate_button.disabled = busy
        self._tg_button.disabled = busy
        self.activate_button.opacity = 0.6 if busy else 1
        self._activate_icon.name = ft.Icons.HOURGLASS_TOP_ROUNDED if busy else ft.Icons.VERIFIED_USER_ROUNDED
        self._activate_label.value = "جارٍ التفعيل..." if busy else "تفعيل الآن"
        self.page.update()

    async def _activate(self, _):
        self._set_busy(True)
        try:
            status = await asyncio.to_thread(self.ctx.license.activate_online, self.key.value or "", APP_VERSION)
            if not status.valid:
                raise RuntimeError(status.reason or "فشل التفعيل")
            self._set_status("success", "تم التفعيل بنجاح. سيعمل التطبيق الآن أوفلاين.")
            self.page.update()
            await asyncio.sleep(0.15)
            self.on_success()
        except Exception as exc:
            self._set_status("error", str(exc))
            self._set_busy(False)

    def _copy_device_id(self, device: str):
        def handler(_=None):
            self.page.set_clipboard(device)
            toast(self.page, "تم نسخ معرّف الجهاز", kind="success", duration=1400)

        return handler

    async def _load_support(self) -> None:
        if self._support_url:
            return
        try:
            url = await asyncio.to_thread(self.ctx.license.support_bot_url)
        except Exception:
            return
        if url:
            self._support_url = url

    async def _open_support(self, _=None):
        url = self._support_url
        if not url:
            try:
                url = await asyncio.to_thread(self.ctx.license.support_bot_url)
            except Exception:
                url = ""
            self._support_url = url
        if url:
            try:
                self.page.launch_url(url)
            except Exception:
                pass
        else:
            toast(self.page, "تعذّر تحديد رابط الدعم — تحقق من الاتصال", kind="warning", duration=2200)

    def _show_pending_panel(self, url: str, request_id: str) -> None:
        try:
            self._pending_qr.src_base64 = qr_png_base64(url, size=168)
            self._pending_qr.visible = True
        except Exception:
            self._pending_qr.visible = False
        self._pending_hint.value = f"امسح الرمز بكاميرا هاتفك، أو افتح البوت • الطلب {request_id}"
        self._pending_panel.visible = True
        try:
            self.page.update()
        except Exception:
            pass

    async def _request_via_telegram(self, _=None):
        if self._busy:
            return
        self._set_status("info", "جارٍ إنشاء طلب التفعيل…")
        self._set_busy(True)
        try:
            info = await asyncio.to_thread(
                self.ctx.license.request_activation, "", self.contact.value or ""
            )
        except Exception as exc:
            self._set_status("error", str(exc))
            self._set_busy(False)
            return
        self._set_busy(False)
        request_id = str(info.get("requestId") or "")
        bot = str(info.get("botUsername") or "")
        if not request_id:
            self._set_status("error", "تعذر إنشاء طلب التفعيل")
            return
        if not bot:
            self._set_status("info", f"أُنشئ الطلب {request_id}. تواصل مع الدعم لإتمام التفعيل.")
            return
        try:
            url = self.ctx.license.activation_bot_url(request_id, bot)
        except Exception:
            self._set_status("error", "معلومات بوت التفعيل غير مكتملة")
            return
        try:
            self.page.launch_url(url)
        except Exception:
            pass
        self._show_pending_panel(url, request_id)
        self._set_status("info", "بانتظار موافقة الإدارة… سيُفعَّل التطبيق تلقائيًا عند الموافقة.")
        try:
            self.page.run_task(self._poll_request, request_id)
        except Exception:
            pass

    async def _poll_request(self, request_id: str) -> None:
        for _ in range(120):  # ~6 minutes at 3s per poll
            if self._done:
                return
            await asyncio.sleep(3)
            try:
                info = await asyncio.to_thread(self.ctx.license.request_status, request_id)
            except Exception:
                continue
            status = str(info.get("status") or "")
            if status == "rejected":
                self._set_status("error", "رُفض طلب التفعيل. تواصل مع الدعم.")
                try:
                    self.page.update()
                except Exception:
                    pass
                return
            if status != "approved":
                continue
            code = str(info.get("licenseCode") or "")
            if not code:
                self._set_status("error", "تمت الموافقة لكن تعذّر استلام المفتاح. أعد المحاولة.")
                try:
                    self.page.update()
                except Exception:
                    pass
                return
            self.key.value = code
            try:
                self.key.update()
            except Exception:
                pass
            try:
                result = await asyncio.to_thread(self.ctx.license.activate_online, code, APP_VERSION)
            except Exception as exc:
                self._set_status("error", str(exc))
                try:
                    self.page.update()
                except Exception:
                    pass
                return
            if result.valid:
                self._done = True
                self._set_status("success", "تم التفعيل بنجاح عبر تيليجرام.")
                try:
                    self.page.update()
                except Exception:
                    pass
                await asyncio.sleep(0.15)
                self.on_success()
            return

    def show(self) -> None:
        details = self.ctx.license.safe_details()
        if details["valid"]:
            self.on_success()
            return
        device = details["device_id"]
        reason = details["message"]
        if details["activated"]:
            self._set_status("error", reason)
        else:
            self._set_status("info", "أدخل مفتاح الترخيص للمتابعة")

        icon_badge = ft.Container(
            ft.Container(
                ft.Image(src="icon.png", width=64, height=64, fit=ft.ImageFit.CONTAIN),
                width=96,
                height=96,
                alignment=ft.alignment.center,
                bgcolor=Colors.WHITE,
                border_radius=28,
                shadow=ft.BoxShadow(blur_radius=14, spread_radius=0, color=Colors.BORDER, offset=ft.Offset(0, 4)),
            ),
            width=112,
            height=112,
            alignment=ft.alignment.center,
            border_radius=32,
            gradient=ft.LinearGradient(
                colors=[Colors.BRAND_START, Colors.BRAND_MID, Colors.BRAND_CYAN],
                begin=ft.alignment.top_left,
                end=ft.alignment.bottom_right,
            ),
            shadow=ft.BoxShadow(blur_radius=28, spread_radius=2, color=Colors.PRIMARY_BORDER, offset=ft.Offset(0, 10)),
        )

        device_row = ft.Container(
            ft.Row(
                [
                    ft.Icon(ft.Icons.PERM_DEVICE_INFORMATION_ROUNDED, size=14, color=Colors.TEXT_FAINT),
                    ft.Text(f"معرّف الجهاز: {device[:12]}…{device[-8:]}", size=11, color=Colors.TEXT_SECONDARY, selectable=True),
                    ft.IconButton(
                        icon=ft.Icons.COPY_ROUNDED,
                        icon_size=14,
                        icon_color=Colors.TEXT_FAINT,
                        tooltip="نسخ معرّف الجهاز",
                        on_click=self._copy_device_id(device),
                        width=24,
                        height=24,
                    ),
                ],
                spacing=4,
                alignment=ft.MainAxisAlignment.CENTER,
            ),
        )

        card = ft.Container(
            ft.Column(
                [
                    icon_badge,
                    ft.Text(f"تفعيل {branding.APP_BRAND}", size=24, weight=ft.FontWeight.BOLD, color=Colors.PRIMARY_DARK),
                    device_row,
                    ft.Container(height=2),
                    self.key,
                    self.activate_button,
                    self.progress,
                    self.status,
                    self.contact,
                    ft.Row(
                        [self._tg_button, self.support_button],
                        alignment=ft.MainAxisAlignment.CENTER,
                        spacing=4,
                        wrap=True,
                    ),
                    self._pending_panel,
                    ft.Text(f"الإصدار {APP_VERSION}", size=10, color=Colors.TEXT_FAINT),
                ],
                spacing=12,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            # Responsive width computed once in __init__ (self._card_width);
            # every field/status/button inside derives from the same value.
            width=self._card_width,
            padding=ft.padding.only(left=26, right=26, top=30, bottom=26),
            border_radius=Radius.XL + 4,
            bgcolor=Colors.WHITE,
            shadow=Shadow.LG,
            opacity=0,
            scale=0.96,
            animate_opacity=ft.Animation(360, ft.AnimationCurve.EASE_OUT),
            animate_scale=ft.Animation(360, ft.AnimationCurve.EASE_OUT),
        )
        self._card = card

        # Same responsive scaffold as LoginGate: stacked card on phones,
        # brand-panel + form split on wide/desktop windows.
        self.page.add(ft.SafeArea(auth_scaffold(self.page, card), expand=True))
        self.page.update()
        # trigger the entrance transition on the next frame
        card.opacity = 1
        card.scale = 1
        self.page.update()
        try:
            self.page.run_task(self._load_support)
        except Exception:
            pass


__all__ = ["ActivationGate"]
