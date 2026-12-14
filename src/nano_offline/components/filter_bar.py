"""Shared one-row filter toolbar + a single period-preset control.

Finance and Reports used to stack search, filters, dates and table tools on
several rows, with two different period pickers. This module gives them one
horizontally-scrollable toolbar row and one preset list so the two screens
read (and behave) the same.
"""

from __future__ import annotations

from datetime import date, timedelta

import flet as ft

from nano_offline.components import SearchSelect

PERIOD_PRESETS: list[tuple[str, str]] = [
    ("today", "اليوم"),
    ("yesterday", "أمس"),
    ("week", "هذا الأسبوع"),
    ("month", "هذا الشهر"),
    ("previous_month", "الشهر الماضي"),
    ("quarter", "هذا الربع"),
    ("year", "هذه السنة"),
    ("all", "كل الفترة"),
    ("custom", "مخصص"),
]

#: Ordered keys whose preset has a computable (start, end); "custom"/unknown
#: leave the dates untouched.
_COMPUTED = {"today", "yesterday", "week", "month", "previous_month", "quarter", "year"}


def period_dates(key: str) -> tuple[date | None, date | None]:
    today = date.today()
    if key == "today":
        return today, today
    if key == "yesterday":
        d = today - timedelta(days=1)
        return d, d
    if key == "week":
        return today - timedelta(days=today.weekday()), today
    if key == "month":
        return today.replace(day=1), today
    if key == "previous_month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end
    if key == "quarter":
        qm = ((today.month - 1) // 3) * 3 + 1
        return today.replace(month=qm, day=1), today
    if key == "year":
        return today.replace(month=1, day=1), today
    return None, None


def preset_select(value: str, on_change, *, label: str = "الفترة") -> SearchSelect:
    """A period-preset dropdown wired to ``on_change(key)``."""
    return SearchSelect(
        label=label,
        choices=list(PERIOD_PRESETS),
        value=value,
        allow_clear=False,
        dropdown=True,
        on_change=lambda e: on_change(e.control.value),
    )


def toolbar_row(page, controls: list[ft.Control], **kwargs) -> ft.Row:
    """Keep desktop spacers, but give phone actions their natural width."""
    from nano_offline.core.platform_capabilities import compact_layout
    if compact_layout(page):
        controls = [c for c in controls if not (isinstance(c, ft.Container) and c.expand and c.content is None)]
        kwargs.update(scroll=ft.ScrollMode.AUTO, wrap=False)
    return ft.Row(controls, **kwargs)


def filter_bar(controls: list[ft.Control], *, spacing: int = 8) -> ft.Container:
    """One horizontally-scrollable toolbar row (never wraps, never narrows)."""
    for control in controls:
        if isinstance(control, SearchSelect) and not control.width:
            control.width = 180
    return ft.Container(
        ft.Row(
            controls,
            spacing=spacing,
            scroll=ft.ScrollMode.AUTO,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        ),
    )


__all__ = ["PERIOD_PRESETS", "period_dates", "preset_select", "filter_bar", "toolbar_row"]
