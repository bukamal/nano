"""Recover a client connection before mounting the login or accounting UI."""
import asyncio

import flet as ft

from nano_offline.app_context import AppContext
from nano_offline.services.hybrid_context import ClientUnavailable, context_for


def show_recovery(page, db_path, prefs, message, on_ready):
    page.rtl = True
    status = ft.Text(message, text_align=ft.TextAlign.CENTER)
    busy = False
    finished = False

    async def attempt(local=False):
        nonlocal busy, finished
        if busy or finished:
            return
        busy = True
        retry.disabled = local_button.disabled = True
        status.value = "جارٍ فتح البيانات المحلية…" if local else "جارٍ الاتصال بالخادم…"
        page.update()
        try:
            if local:
                ctx = await asyncio.to_thread(AppContext.create, db_path)
            else:
                ctx = await asyncio.to_thread(context_for, db_path, prefs)
        except ClientUnavailable as exc:
            status.value = str(exc)
        except Exception:
            status.value = "تعذّر فتح البيانات. أعد المحاولة."
        else:
            finished = True
            page.clean()
            on_ready(ctx)
            return
        finally:
            busy = False
        retry.disabled = local_button.disabled = False
        page.update()

    async def retry_now(_):
        await attempt()

    async def local_once(_):
        await attempt(local=True)

    async def reconnect():
        while not finished:
            await asyncio.sleep(15)
            await attempt()

    retry = ft.FilledButton("إعادة الاتصال", icon=ft.Icons.REFRESH, on_click=retry_now)
    local_button = ft.OutlinedButton("فتح القاعدة المحلية لهذه المرة", on_click=local_once)
    page.add(ft.SafeArea(ft.ListView([
        ft.Icon(ft.Icons.WIFI_OFF_ROUNDED, size=56),
        ft.Text("خادم المتجر غير متاح", size=21, text_align=ft.TextAlign.CENTER),
        status, retry,
        ft.Text("سنحاول الاتصال تلقائيًا كل 15 ثانية. يمكنك تعديل إعدادات الاتصال من الإدارة بعد الدخول المحلي."),
        ft.Divider(),
        ft.Text("البيانات المحلية منفصلة. لن تنتقل العمليات المسجّلة محليًا إلى الخادم تلقائيًا."),
        local_button,
    ], padding=24, spacing=16, expand=True), expand=True))
    page.run_task(reconnect)
