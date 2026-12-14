from __future__ import annotations

from datetime import date, datetime
from typing import Callable

import flet as ft

from nano_offline.components.text_field import SelectAllTextField
from nano_offline.core.theme import Colors


class SmartDateField(SelectAllTextField):
    """A :class:`SelectAllTextField` specialised for date entry.

    Every date field in the app used to be a bare text box where the
    user had to type an ISO date (``YYYY-MM-DD``) by hand -- easy to
    mistype (day/month swapped, wrong separator) with nothing catching
    it before it hits storage/reports. This adds a calendar-icon button
    that opens the native date picker and writes the chosen date back in
    the same ``YYYY-MM-DD`` format every call site already expects, so
    no downstream parsing changes. Typing a date by hand still works
    exactly as before -- the picker is an addition, not a replacement.

    Takes over the field's suffix slot for the calendar button (like
    :class:`SmartAmountField`, this intentionally skips the base class's
    auto clear button -- re-opening the picker and choosing a different
    date is the natural way to change a date field).
    """

    def __init__(
        self,
        *args,
        on_change: Callable | None = None,
        first_date: date | None = None,
        last_date: date | None = None,
        **kwargs,
    ):
        self._user_on_change = on_change
        self._picker = ft.DatePicker(
            on_change=self._date_picked,
            first_date=first_date or date(2015, 1, 1),
            last_date=last_date or date(2035, 12, 31),
        )
        self._picker_mounted = False
        kwargs["suffix"] = ft.IconButton(
            icon=ft.Icons.CALENDAR_MONTH_ROUNDED,
            icon_size=18,
            icon_color=Colors.PRIMARY,
            on_click=self._open_picker,
            width=32,
            height=32,
            tooltip="اختيار من التقويم",
        )
        kwargs.setdefault("keyboard_type", ft.KeyboardType.DATETIME)
        super().__init__(*args, on_change=self._forward_change, **kwargs)

    def _forward_change(self, e: ft.ControlEvent) -> None:
        if self._user_on_change:
            self._user_on_change(e)

    def _open_picker(self, _=None) -> None:
        if not self._picker_mounted:
            self.page.overlay.append(self._picker)
            self._picker_mounted = True
            # The client doesn't know this control exists until a page.update()
            # actually pushes it down -- calling page.open() right after
            # overlay.append() sets open=True on a control the client hasn't
            # received yet, so nothing appears. It only shows up later once
            # some unrelated update (e.g. switching tabs) finally syncs the
            # full tree. Force that sync here, before opening, so the picker
            # shows on the very first tap.
            self.page.update()
        try:
            self._picker.value = date.fromisoformat((self.value or "")[:10])
        except ValueError:
            pass
        self.page.open(self._picker)

    def _date_picked(self, _=None) -> None:
        picked = self._picker.value
        if picked is None:
            return
        picked_date = picked.date() if isinstance(picked, datetime) else picked
        self.value = picked_date.isoformat()
        # self.update() alone leaves the field showing its old value until
        # something else (like switching tabs) forces a full page refresh --
        # the DatePicker overlay closing seems to race with a lone control
        # update. page.update() is what every other refresh path in this
        # app already relies on, and it reliably repaints the field right
        # after a date is picked.
        self.page.update()
        if self._user_on_change:
            self._user_on_change(None)


class DateChip(ft.Container):
    """A compact date picker "chip": a calendar icon + the chosen date.

    Replaces the wide date text boxes in the Finance/Reports toolbars. Same
    ``.value`` contract (ISO ``YYYY-MM-DD``) so existing refresh code keeps
    working; empty shows the label as a muted placeholder. Tapping opens the
    native date picker.
    """

    def __init__(
        self,
        value: str = "",
        *,
        label: str = "",
        on_change: Callable | None = None,
        width: int = 150,
        first_date: date | None = None,
        last_date: date | None = None,
    ):
        self._user_on_change = on_change
        self._label = label
        self._value = (str(value) if value else "").strip()
        self._picker = ft.DatePicker(
            on_change=self._picked,
            first_date=first_date or date(2015, 1, 1),
            last_date=last_date or date(2035, 12, 31),
        )
        self._picker_mounted = False
        self._text = ft.Text(
            self._display(), size=12, weight=ft.FontWeight.W_600,
            color=Colors.TEXT_PRIMARY if self._value else Colors.TEXT_MUTED,
            max_lines=1, overflow=ft.TextOverflow.ELLIPSIS,
        )
        super().__init__(
            content=ft.Row(
                [
                    ft.Icon(ft.Icons.CALENDAR_MONTH_ROUNDED, size=16, color=Colors.PRIMARY),
                    self._text,
                ],
                spacing=6, tight=True,
            ),
            padding=ft.padding.symmetric(horizontal=10, vertical=8),
            border=ft.border.all(1, Colors.BORDER),
            border_radius=10,
            bgcolor=Colors.WHITE,
            ink=True,
            on_click=self._open,
            tooltip=label or "اختيار تاريخ",
            width=width,
            alignment=ft.alignment.center_left,
        )

    def _display(self) -> str:
        return self._value or (self._label or "اختر التاريخ")

    @property
    def value(self) -> str:
        return self._value

    @value.setter
    def value(self, v) -> None:
        self._value = (str(v) if v else "").strip()
        try:
            self._text.value = self._display()
            self._text.color = Colors.TEXT_PRIMARY if self._value else Colors.TEXT_MUTED
            self._text.update()
        except Exception:
            pass

    def _open(self, _=None) -> None:
        try:
            if not self._picker_mounted:
                self.page.overlay.append(self._picker)
                self._picker_mounted = True
                self.page.update()
            try:
                self._picker.value = date.fromisoformat(self._value[:10])
            except Exception:
                pass
            self.page.open(self._picker)
        except Exception:
            pass

    def _picked(self, _=None) -> None:
        picked = self._picker.value
        if picked is None:
            return
        picked_date = picked.date() if isinstance(picked, datetime) else picked
        self.value = picked_date.isoformat()
        try:
            self.update()
        except Exception:
            pass
        if self._user_on_change:
            self._user_on_change(None)


__all__ = ["SmartDateField", "DateChip"]
