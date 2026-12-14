"""Reusable side detail panel.

A screen mounts its main control through :meth:`DetailPanel.mount`; the panel is
either floating over the content (``overlay``) or docked as a resizable split
(``split``) — both configured in ``detail_view_settings`` with the bottom sheet
as the default. Opening a row swaps only the panel body, so the list control is
never re-parented. When the feature is disabled the mount returns the main
control untouched, so the classic bottom sheet keeps working.
"""

from __future__ import annotations

import flet as ft

from nano_offline.core import detail_view_settings as dv
from nano_offline.core.platform_capabilities import compact_layout
from nano_offline.core.theme import Colors, Radius


class DetailPanel:
    def __init__(self, page, settings, *, min_height: int = 360):
        self.page = page
        self.settings = settings
        _mode = dv.mode(settings)
        # On phones the caller opens the same tabbed content in a bounded
        # bottom sheet instead of reserving desktop split-panel width.
        self.enabled = _mode in ("panel", "tabs") and not compact_layout(page)
        # The tabbed panel is always a docked, resizable split.
        self.layout = "split" if _mode == "tabs" else dv.layout(settings)
        self.placement = dv.placement(settings)
        self.min_height = min_height
        self.body = ft.Container(expand=True)
        self.card = ft.Container(
            content=self.body,
            width=dv.width(settings),
            height=self._default_height(),
            bgcolor=Colors.WHITE,
            border_radius=Radius.LG,
            border=ft.border.all(1, Colors.BORDER),
            shadow=ft.BoxShadow(
                blur_radius=24,
                color=ft.Colors.with_opacity(0.18, ft.Colors.BLACK),
                offset=ft.Offset(-4, 6),
            ),
            visible=False,
        )
        self.overlay: ft.Container | None = None
        self._resizer: ft.GestureDetector | None = None

    # -- geometry ---------------------------------------------------------
    def _default_height(self) -> int:
        try:
            screen = int(self.page.height or 820)
        except Exception:
            screen = 820
        return max(self.min_height, screen - 150)

    def size(self) -> tuple[int, int]:
        return dv.width(self.settings), self._default_height()

    # -- mounting ---------------------------------------------------------
    def mount(self, main: ft.Control) -> ft.Control:
        if not self.enabled:
            return main
        if self.layout == "split":
            self._resizer = ft.GestureDetector(
                content=ft.Container(width=8, bgcolor=Colors.BORDER),
                on_horizontal_drag_update=self._resize,
                on_horizontal_drag_end=self._persist_width,
                mouse_cursor=ft.MouseCursor.RESIZE_COLUMN,
            )
            return ft.Row(
                [ft.Container(main, expand=True), self._resizer, self.card],
                spacing=0, expand=True,
            )
        self.overlay = ft.Container(
            visible=False,
            expand=True,
            content=ft.Row(
                [self.card, ft.Container(expand=True)]
                if self.placement == "left"
                else [ft.Container(expand=True), self.card],
                spacing=0,
                vertical_alignment=ft.MainAxisAlignment.START,
            ),
        )
        return ft.Stack([main, self.overlay], expand=True)

    # -- open/close -------------------------------------------------------
    def open(self, control: ft.Control) -> bool:
        if not self.enabled:
            return False
        self.body.content = control
        self.card.visible = True
        if self.overlay is not None:
            self.overlay.visible = True
            self._update(self.overlay)
        self._update(self.card)
        self._update(self.body)
        return True

    def close(self, _=None) -> None:
        if not self.enabled:
            return
        self.card.visible = False
        if self.overlay is not None:
            self.overlay.visible = False
            self._update(self.overlay)
        self._update(self.card)

    # -- resizing ---------------------------------------------------------
    def _resize(self, e) -> None:
        delta = getattr(e, "primary_delta", None)
        if delta is None:
            delta = getattr(e, "delta_x", 0) or 0
        try:
            new_width = max(320, min(760, int(self.card.width) - int(delta)))
        except Exception:
            return
        if new_width == int(self.card.width):
            return
        self.card.width = new_width
        self._update(self.card)

    def _persist_width(self, _=None) -> None:
        try:
            self.settings.set(dv.WIDTH_KEY, str(int(self.card.width)))
        except Exception:
            pass

    @staticmethod
    def _update(control) -> None:
        try:
            control.update()
        except Exception:
            pass


__all__ = ["DetailPanel"]
