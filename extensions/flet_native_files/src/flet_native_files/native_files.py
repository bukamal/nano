from __future__ import annotations

import json
from typing import Any, Iterable

from flet.core.control import Control

# Control.invoke_method()/invoke_method_async() in this Flet version default
# to wait_timeout=5 (seconds) -- fine for calls the native side answers
# immediately, but every method below waits on a real person: picking a
# file, aiming a camera at a barcode, or dismissing the OS share sheet.
# Flet's own bundled controls use exactly this override for the same reason
# (see PermissionHandler.check_permission_async's wait_timeout=25, and
# FilePicker's timeout=3600) -- a fixed 5s budget for a human interaction is
# an easy way to lose the result silently: the native side can finish and
# return its answer well after Python has already given up waiting for it.
_INTERACTIVE_TIMEOUT = 600.0  # 10 minutes -- effectively "wait for the user"
# schedule/cancel just (re)register a WorkManager task -- no human involved,
# so a short generous budget is enough and a hang there shouldn't block the
# rest of app startup for 10 minutes like a stuck file dialog might.
_QUICK_TIMEOUT = 15.0

#: Sentinel returned by ``create_pdf`` on platforms whose ``printing`` plugin
#: never implemented ``convertHtml`` (Windows/Linux). Those builds cannot turn
#: the document HTML into PDF bytes at all, so the bridge instead writes the
#: document to a temp `.html` file and opens it in the default browser, where
#: the user prints it or uses the browser's "Save as PDF". ``share_pdf``
#: recognises this and reports success without trying to share a path that
#: does not exist.
PDF_OPENED_IN_BROWSER = "browser"


class NativeFiles(Control):
    """Non-visual bridge for Android/iOS file picker, share sheet and printing.

    Flet 0.28.3's Android ``FilePicker.save_file`` can return a document URI
    that Python cannot reliably write to. Nano therefore shares already-created
    local files through the native share sheet and imports a selected file into
    the app from the native picker cache path.
    """

    def __init__(self, *, tooltip: str | None = None, visible: bool | None = None, data: Any = None):
        super().__init__(tooltip=tooltip, visible=visible, data=data)

    def _get_control_name(self):
        return "flet_native_files"

    async def pick_file(
        self,
        *,
        extensions: Iterable[str] | None = None,
        dialog_title: str = "اختر ملفًا",
    ) -> dict | None:
        cleaned = [str(x).lower().lstrip(".") for x in (extensions or []) if str(x).strip()]
        raw = await self.invoke_method_async(
            "pick_file",
            {
                "extensions": json.dumps(cleaned, ensure_ascii=False),
                "dialog_title": dialog_title,
            },
            wait_for_result=True,
            wait_timeout=_INTERACTIVE_TIMEOUT,
        )
        if not raw or raw == "cancelled":
            return None
        if str(raw).startswith("error:"):
            raise RuntimeError(str(raw)[6:])
        try:
            value = json.loads(str(raw))
            return dict(value) if value else None
        except Exception as exc:
            raise RuntimeError("تعذر قراءة نتيجة اختيار الملف") from exc

    async def save_file(
        self,
        path: str,
        *,
        filename: str = "",
        dialog_title: str = "حفظ الملف",
        initial_directory: str = "",
    ) -> dict | None:
        """Ask the OS to save an existing local ``path`` where the user chooses.

        Returns ``{"path": ..., "name": ...}`` or ``None`` when cancelled.
        """
        raw = await self.invoke_method_async(
            "save_file",
            {
                "path": str(path),
                "filename": filename,
                "dialog_title": dialog_title,
                "initial_directory": initial_directory,
            },
            wait_for_result=True,
            wait_timeout=_INTERACTIVE_TIMEOUT,
        )
        if not raw or raw == "cancelled":
            return None
        if str(raw).startswith("error:"):
            raise RuntimeError(str(raw)[6:])
        try:
            value = json.loads(str(raw))
            return dict(value) if value else None
        except Exception as exc:
            raise RuntimeError("تعذر قراءة نتيجة حفظ الملف") from exc

    async def share_file(
        self,
        path: str,
        *,
        mime_type: str = "application/octet-stream",
        text: str = "",
        subject: str = "",
    ) -> bool:
        raw = await self.invoke_method_async(
            "share_file",
            {"path": str(path), "mime_type": mime_type, "text": text, "subject": subject},
            wait_for_result=True,
            wait_timeout=_INTERACTIVE_TIMEOUT,
        )
        if str(raw).startswith("error:"):
            raise RuntimeError(str(raw)[6:])
        return raw == "ok"

    async def install_apk(self, path: str) -> str:
        """Open Android's installer, or its per-app install permission screen.

        ``permission_required`` means the caller should retain the verified
        download and offer installation again after the user returns.
        """
        raw = await self.invoke_method_async(
            "install_apk", {"path": str(path)},
            wait_for_result=True, wait_timeout=_INTERACTIVE_TIMEOUT,
        )
        result = str(raw or "")
        if result.startswith("error:"):
            raise RuntimeError(result[6:])
        if result not in ("ok", "permission_required"):
            raise RuntimeError("تعذر فتح مثبت أندرويد")
        return result

    async def print_html(
        self,
        html: str,
        *,
        name: str = "nano-report",
        paper_layout: str = "sheet",
        roll_width_mm: int = 80,
        direct: bool = True,
        printer_name: str | None = None,
    ) -> bool:
        """Print an HTML document through the native bridge.

        ``direct=True`` bypasses the print dialog on Windows: the document is
        rendered to PDF with headless Edge/Chrome and sent to the printer
        (``printer_name`` when given, else the default). This is the default so
        every "print" action (invoice/report/voucher/label/statement dialogs'
        continue button, the printer test, POS F12) prints silently;
        ``create_pdf``/preview keep their own path. Other platforms keep their
        normal print UI.
        """
        payload = {
            "html": html,
            "name": name,
            "paper_layout": paper_layout,
            "roll_width_mm": int(roll_width_mm),
            "direct": "1" if direct else "0",
        }
        if printer_name:
            payload["printer_name"] = str(printer_name)
        raw = await self.invoke_method_async(
            "print_html",
            payload,
            wait_for_result=True,
            wait_timeout=_INTERACTIVE_TIMEOUT,
        )
        if str(raw).startswith("error:"):
            raise RuntimeError(str(raw)[6:])
        return raw == "ok"

    async def list_printers(self) -> list[str]:
        """Names of printers available to this platform (Windows/macOS/Linux)."""
        import json

        raw = await self.invoke_method_async(
            "list_printers",
            {},
            wait_for_result=True,
            wait_timeout=_INTERACTIVE_TIMEOUT,
        )
        text = str(raw or "")
        if text.startswith("error:"):
            raise RuntimeError(text[6:])
        try:
            names = json.loads(text) if text else []
        except Exception:
            names = []
        return [str(n) for n in names if str(n).strip()]

    async def create_pdf(
        self,
        html: str,
        *,
        filename: str = "nano-report.pdf",
        paper_layout: str = "sheet",
        roll_width_mm: int = 80,
    ) -> str:
        """Render ``html`` to a real PDF and return its path.

        On Windows/Linux the ``printing`` plugin has no native HTML->PDF
        conversion, so the bridge opens the document in the default browser
        instead and this returns :data:`PDF_OPENED_IN_BROWSER` (never a path
        in that case).
        """
        if not filename.lower().endswith(".pdf"):
            filename += ".pdf"
        raw = await self.invoke_method_async(
            "create_pdf",
            {
                "html": html,
                "filename": filename,
                "paper_layout": paper_layout,
                "roll_width_mm": int(roll_width_mm),
            },
            wait_for_result=True,
            wait_timeout=_INTERACTIVE_TIMEOUT,
        )
        if str(raw).startswith("error:"):
            raise RuntimeError(str(raw)[6:])
        if str(raw).strip() == PDF_OPENED_IN_BROWSER:
            return PDF_OPENED_IN_BROWSER
        path = str(raw or "").strip()
        if not path:
            raise RuntimeError("تعذر إنشاء ملف PDF")
        return path

    async def capture_receipt(self, *, filename: str = "receipt.jpg") -> dict | None:
        """Open the system camera to photograph an expense receipt (PHASE10 wave2, B4).

        Returns a dict with ``bytes`` (base64-encoded downscaled JPEG from
        the native camera flow, capped around 1600px by the picker) plus
        ``name``/``extension``, or None if the user backs out. Raises
        RuntimeError on native-side failure (including this build having no
        camera flow). The bytes travel base64 inside the method result so
        the backend can store the shot straight into the expense row's BLOB
        column with no temp file to clean up.
        """
        raw = await self.invoke_method_async(
            "capture_receipt",
            {"filename": str(filename)},
            wait_for_result=True,
            wait_timeout=_INTERACTIVE_TIMEOUT,
        )
        if not raw or raw == "cancelled":
            return None
        if str(raw).startswith("error:"):
            raise RuntimeError(str(raw)[6:])
        try:
            value = json.loads(str(raw))
        except Exception as exc:
            raise RuntimeError("تعذر قراءة صورة الإيصال") from exc
        return dict(value) if value else None

    async def pos_fullscreen(self, enabled: bool) -> None:
        await self.invoke_method_async("pos_fullscreen", {"enabled": "1" if enabled else "0"}, wait_for_result=True)

    async def scan_barcode(self) -> str | None:
        """Open a full-screen camera scanner and return the decoded code.

        Returns None if the user backs out of the scanner without a read
        (cancelled, or denied camera permission). Raises RuntimeError for
        any other native-side failure.

        wait_for_result/wait_timeout are explicit here on purpose: this is
        the call most exposed to the default-5-second timeout bug described
        above, since aiming a camera and getting a clean read realistically
        takes longer than that.
        """
        raw = await self.invoke_method_async(
            "scan_barcode", {}, wait_for_result=True, wait_timeout=_INTERACTIVE_TIMEOUT
        )
        if not raw or raw == "cancelled":
            return None
        if str(raw).startswith("error:"):
            raise RuntimeError(str(raw)[6:])
        return str(raw)

    async def schedule_notifications(
        self,
        *,
        db_path: str,
        config_json: str,
        interval_minutes: int = 360,
        initial_delay_minutes: int = 0,
    ) -> bool:
        """(Re)register the Android background check for closed-app alerts.

        Cancels and re-registers on every call (see the Dart side), so this
        is safe to call again whenever the config changes -- the previous
        schedule is always replaced, never stacked. No-op on iOS/desktop/web.
        """
        raw = await self.invoke_method_async(
            "schedule_notifications",
            {
                "db_path": db_path,
                "config_json": config_json,
                "interval_minutes": str(int(interval_minutes)),
                "initial_delay_minutes": str(max(0, int(initial_delay_minutes))),
            },
            wait_for_result=True,
            wait_timeout=_QUICK_TIMEOUT,
        )
        if str(raw).startswith("error:"):
            raise RuntimeError(str(raw)[6:])
        return raw == "ok"

    async def cancel_notifications(self) -> bool:
        raw = await self.invoke_method_async(
            "cancel_notifications", {}, wait_for_result=True, wait_timeout=_QUICK_TIMEOUT
        )
        return raw == "ok"

    async def request_notification_permission(self) -> bool:
        """Ask for Android 13+'s POST_NOTIFICATIONS runtime permission.

        Best called from a moment the user is already engaging with
        notification settings, not silently at every app launch -- an
        unexplained system permission dialog on first open is exactly the
        kind of prompt people reflexively deny.
        """
        raw = await self.invoke_method_async(
            "request_notification_permission", {}, wait_for_result=True, wait_timeout=_INTERACTIVE_TIMEOUT
        )
        return raw == "ok"

    async def show_system_notification(
        self,
        *,
        title: str = "",
        body: str = "",
    ) -> bool:
        """Post one real OS-level notification on desktop (Windows/Linux/macOS).

        Used by the app's smart-alert engine while Nano is open (see the
        system hook wired in main.py) and by the settings-screen test button.
        On Android/iOS this returns False -- those platforms use
        flutter_local_notifications instead. Returns False rather than
        raising when the desktop notifier cannot be initialised (e.g. no
        Start Menu access on Windows), so callers can report a truthful
        failure without treating it as a crash.
        """
        raw = await self.invoke_method_async(
            "show_system_notification",
            {"title": title, "body": body},
            wait_for_result=True,
            wait_timeout=_QUICK_TIMEOUT,
        )
        if str(raw).startswith("error:"):
            return False
        return raw == "ok"

    async def send_test_notification(
        self,
        *,
        title: str = "",
        body: str = "",
    ) -> bool:
        """Fire one real system notification right now, through the same
        channel real alerts use (Android notification channel or desktop
        local_notifier).

        Purely a "does the pipe work" check -- unlike schedule_notifications,
        nothing here touches WorkManager or the on-disk database, so it's
        safe to call directly from a settings-screen button. Returns False
        on iOS, which has no notification bridge in this extension.

        Fires while the app is still open/foregrounded -- it does not prove
        anything about delivery once the app is closed. For that, use
        :meth:`schedule_test_notification` on Android instead.
        """
        raw = await self.invoke_method_async(
            "send_test_notification",
            {"title": title, "body": body},
            wait_for_result=True,
            wait_timeout=_QUICK_TIMEOUT,
        )
        if str(raw).startswith("error:"):
            raise RuntimeError(str(raw)[6:])
        return raw == "ok"

    async def schedule_test_notification(
        self,
        *,
        delay_seconds: int,
        title: str = "",
        body: str = "",
    ) -> bool:
        """Register a one-off WorkManager task that fires a real Android
        notification after ``delay_seconds`` -- the actual "close the app
        and wait" test. Unlike schedule_notifications' periodic task
        (clamped to a 15-minute floor by WorkManager), a one-off task's
        initial delay is not clamped that way, so short waits (seconds to
        a few minutes) genuinely test whether a notification lands while
        the app is fully closed, not just backgrounded for an instant.

        Only registers the task -- this call returns immediately once
        WorkManager has accepted the schedule; it does not wait for the
        notification to actually fire. Returns False on iOS/desktop/web,
        where WorkManager (and therefore closed-app delivery) does not
        exist; the settings screen only offers this option where it can
        actually work.
        """
        raw = await self.invoke_method_async(
            "schedule_test_notification",
            {
                "delay_seconds": str(max(1, int(delay_seconds))),
                "title": title,
                "body": body,
            },
            wait_for_result=True,
            wait_timeout=_QUICK_TIMEOUT,
        )
        if str(raw).startswith("error:"):
            raise RuntimeError(str(raw)[6:])
        return raw == "ok"

    async def cancel_test_notification(self) -> bool:
        """Cancel a pending delayed test scheduled via
        schedule_test_notification, e.g. if the admin changes their mind
        before leaving the app."""
        raw = await self.invoke_method_async(
            "cancel_test_notification", {}, wait_for_result=True, wait_timeout=_QUICK_TIMEOUT
        )
        return raw == "ok"

    async def init_sound(self) -> bool:
        """Warm up the four bundled sound-cue AudioPools (see
        sound_pool.dart) once, ideally right at app startup, so the very
        first toast of the session doesn't pay the one-time asset-decode
        delay before it can play its tone.

        Best-effort like everything else in this bridge: returns False on
        any native-side failure (including a completely missing Dart
        implementation on an older built APK) instead of raising --
        play_sound() below re-runs the same load lazily anyway, so a
        failed/skipped warm-up here never means sound stays broken for the
        rest of the session, just that the first play() call pays the
        decode cost play_preview()/play() calls after it won't.
        """
        try:
            raw = await self.invoke_method_async(
                "init_sound", {}, wait_for_result=True, wait_timeout=_QUICK_TIMEOUT
            )
        except Exception:
            return False
        return raw == "ok"

    async def play_sound(self, *, kind: str, volume: float) -> None:
        """Fire-and-forget playback of one bundled tone (success/error/
        warning/info) through the native AudioPool for ``kind``.

        Deliberately swallows every failure -- an unknown kind, an
        AudioPool that failed to load, a native playback error, or this
        method being called against an older built APK that predates it
        entirely. Sound is always a best-effort enhancement layered on top
        of the toast that already conveys the same information visually
        (see core/sound.py's play()), never something worth surfacing to
        the user or the flow that triggered it.
        """
        try:
            await self.invoke_method_async(
                "play_sound",
                {"kind": kind, "volume": f"{max(0.0, min(1.0, volume)):.3f}"},
                wait_for_result=True,
                wait_timeout=_QUICK_TIMEOUT,
            )
        except Exception:
            pass

    async def diagnose_sound(self, *, retry: bool = False) -> dict | None:
        """Backs the admin "تشخيص المشكلة" button (see views/admin_view.py).

        Unlike play_sound()/init_sound(), this one is *not* best-effort --
        a failure here (older APK predating this method, no native bridge
        reachable at all, malformed response) is meaningful diagnostic
        information in itself, so it's returned as ``None`` for the caller
        to report as its own diagnosis line rather than being swallowed.

        ``retry=True`` asks the native side to re-attempt any tone that
        failed to load earlier in this session (see sound_pool.dart's
        ensureSoundPoolsLoaded) instead of only re-reporting the same
        cached failure.
        """
        try:
            raw = await self.invoke_method_async(
                "diagnose_sound",
                {"retry": "1" if retry else "0"},
                wait_for_result=True,
                wait_timeout=_QUICK_TIMEOUT,
            )
        except Exception as exc:
            return {"bridge_error": repr(exc)}
        if raw is None or str(raw).startswith("error:"):
            return {"bridge_error": str(raw)}
        try:
            return json.loads(raw)
        except (TypeError, ValueError) as exc:
            return {"bridge_error": f"malformed response: {exc!r} raw={raw!r}"}

    async def share_pdf(
        self,
        html: str,
        *,
        filename: str = "nano-report.pdf",
        paper_layout: str = "sheet",
        roll_width_mm: int = 80,
    ) -> bool:
        """Create a real PDF file, then share it through share_file/shareXFiles.

        Backups and PDFs therefore use the same Android share-sheet code path.

        On Windows/Linux there is no native HTML->PDF conversion, so the
        document is opened in the default browser instead (see
        :data:`PDF_OPENED_IN_BROWSER`). That still counts as delivered -- the
        document is on screen for the user to print/save -- so this returns
        True rather than letting the caller report a failed/dismissed share.
        """
        path = await self.create_pdf(
            html,
            filename=filename,
            paper_layout=paper_layout,
            roll_width_mm=roll_width_mm,
        )
        if path == PDF_OPENED_IN_BROWSER:
            return True
        return await self.share_file(
            path,
            mime_type="application/pdf",
            subject=filename if filename.lower().endswith(".pdf") else f"{filename}.pdf",
        )

    async def diagnose_home_widget(self) -> dict | None:
        """Backs the admin "تشخيص ودجت الشاشة الرئيسية" button (see views/admin_view.py).

        Same not-best-effort contract as diagnose_sound(): a failure here
        (older APK predating this method, no native bridge, malformed
        response, non-Android platform) is itself meaningful diagnostic
        information, so it comes back as a dict with a descriptive key for
        the caller to render as its own line rather than being swallowed.
        """
        try:
            raw = await self.invoke_method_async(
                "diagnose_home_widget",
                {},
                wait_for_result=True,
                wait_timeout=_QUICK_TIMEOUT,
            )
        except Exception as exc:
            return {"bridge_error": repr(exc)}
        if raw is None or str(raw).startswith("error:"):
            return {"bridge_error": str(raw)}
        try:
            return json.loads(raw)
        except (TypeError, ValueError) as exc:
            return {"bridge_error": f"malformed response: {exc!r} raw={raw!r}"}

    async def push_home_widget(self, snapshot: dict) -> None:
        """Immediate home-screen-widget refresh (PHASE10), app-open path.

        Call this right after a sale/receipt/payment posts, from whichever
        service already has the fresh numbers in memory (DashboardService/
        InvoiceService) -- this intentionally does not re-query anything
        itself. No-op on iOS/desktop/web, and never raises: a widget that
        fails to refresh must not interrupt the accounting flow that
        triggered it. The closed-app fallback (periodic WorkManager pass,
        same DB path used by schedule_notifications) keeps the widget fresh
        the rest of the time without any further calls from here.
        """
        try:
            await self.invoke_method_async(
                "push_home_widget",
                {"snapshot_json": json.dumps(snapshot, ensure_ascii=False)},
                wait_for_result=False,
                wait_timeout=_QUICK_TIMEOUT,
            )
        except Exception:
            pass


    async def speech_is_available(self) -> bool:
        """True when Android on-device SpeechRecognizer is available."""
        try:
            raw = await self.invoke_method_async(
                "speech_is_available",
                {},
                wait_for_result=True,
                wait_timeout=_QUICK_TIMEOUT,
            )
            return str(raw).strip() == "1"
        except Exception:
            return False

    async def speech_listen(
        self,
        *,
        language: str = "ar-SY",
        timeout_ms: int = 8000,
    ) -> str:
        """Capture one utterance. Returns transcript or raises RuntimeError."""
        raw = await self.invoke_method_async(
            "speech_listen",
            {
                "language": language or "ar-SY",
                "timeout_ms": str(int(timeout_ms)),
            },
            wait_for_result=True,
            wait_timeout=max(_QUICK_TIMEOUT, (timeout_ms / 1000.0) + 5.0),
        )
        text = "" if raw is None else str(raw)
        if text.startswith("error:"):
            raise RuntimeError(text[6:].strip() or "تعذّر التعرّف على الكلام")
        return text.strip()

    async def speech_cancel(self) -> None:
        """Abort an in-flight speech_listen, if any."""
        try:
            await self.invoke_method_async(
                "speech_cancel",
                {},
                wait_for_result=True,
                wait_timeout=_QUICK_TIMEOUT,
            )
        except Exception:
            pass


    async def speech_speak(self, text: str, *, language: str = "ar") -> None:
        """Speak Arabic text via Android TTS and wait until utterance finishes."""
        try:
            # ~90ms/char estimate + margin; capped so a hang cannot block forever
            approx = max(4.0, min(45.0, (len(text or "") * 0.14) + 2.5))
            raw = await self.invoke_method_async(
                "speech_speak",
                {"text": text or "", "language": language or "ar"},
                wait_for_result=True,
                wait_timeout=approx,
            )
            if raw and str(raw).startswith("error:"):
                raise RuntimeError(str(raw)[6:])
        except Exception:
            # TTS is enhancement only — never break the command flow.
            pass

    async def speech_stop_speak(self) -> None:
        try:
            await self.invoke_method_async(
                "speech_stop_speak",
                {},
                wait_for_result=True,
                wait_timeout=_QUICK_TIMEOUT,
            )
        except Exception:
            pass
