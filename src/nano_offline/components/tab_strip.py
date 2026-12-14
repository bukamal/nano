"""Embedded underline tabs used for in-screen section navigation.

The Finance, Reports and Admin screens used to switch sections with pill
*buttons*; these helpers render the same navigation as a proper tab strip
(active tab underlined in the accent colour) that sits directly under the
page header. Kept tiny on purpose: callers own the section state and rebuild
or call :func:`set_tab_active` in place.
"""

from __future__ import annotations

import flet as ft

from nano_offline.core.theme import Colors

_UNDERLINE = 2


def make_tab_item(label: str, icon, *, active: bool, on_click, size: float = 12.5) -> ft.Container:
    children: list[ft.Control] = []
    if icon is not None:
        children.append(ft.Icon(icon, size=15, color=Colors.PRIMARY if active else Colors.TEXT_SECONDARY))
    children.append(
        ft.Text(
            label,
            size=size,
            weight=ft.FontWeight.BOLD if active else ft.FontWeight.W_500,
            color=Colors.PRIMARY if active else Colors.TEXT_SECONDARY,
            max_lines=1,
        )
    )
    return ft.Container(
        content=ft.Row(children, spacing=6, tight=True),
        padding=ft.padding.symmetric(horizontal=14, vertical=10),
        border=ft.border.only(
            bottom=ft.BorderSide(_UNDERLINE, Colors.PRIMARY if active else ft.Colors.TRANSPARENT)
        ),
        ink=True,
        on_click=lambda _: on_click(),
    )


def set_tab_active(tab: ft.Container, active: bool) -> None:
    row = tab.content
    text = None
    for child in row.controls:
        if isinstance(child, ft.Text):
            text = child
        elif isinstance(child, ft.Icon):
            child.color = Colors.PRIMARY if active else Colors.TEXT_SECONDARY
    if text is not None:
        text.color = Colors.PRIMARY if active else Colors.TEXT_SECONDARY
        text.weight = ft.FontWeight.BOLD if active else ft.FontWeight.W_500
    tab.border = ft.border.only(
        bottom=ft.BorderSide(_UNDERLINE, Colors.PRIMARY if active else ft.Colors.TRANSPARENT)
    )


def tab_bar(tabs: list[ft.Control], *, spacing: int = 2) -> ft.Container:
    return ft.Container(
        ft.Row(
            tabs,
            spacing=spacing,
            scroll=ft.ScrollMode.AUTO,
            vertical_alignment=ft.CrossAxisAlignment.END,
        ),
        border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
    )


__all__ = ["make_tab_item", "set_tab_active", "tab_bar"]