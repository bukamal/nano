from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Callable, Iterable

import flet as ft

from .text_field import SelectAllTextField
from nano_offline.core.theme import Colors


@dataclass(frozen=True, slots=True)
class SearchChoice:
    key: str
    label: str


class SearchSelect(ft.Column):
    """Text-field based searchable selector.

    It intentionally avoids Dropdown so selection remains usable on Android
    keyboards and long Arabic datasets. The selected machine value is exposed
    through ``value`` while the field shows the human label.
    """

    # Cap (px) for the results dropdown when a query returns many rows; the
    # list scrolls inside this height so showing results never stretches the
    # surrounding form sheet.
    _RESULTS_MAX_HEIGHT = 288

    def __init__(
        self,
        *,
        label: str,
        choices: Iterable[tuple[str, str]] = (),
        value: str | None = None,
        hint_text: str | None = "اكتب للبحث والاختيار",
        allow_clear: bool = True,
        max_results: int = 6,
        on_change: Callable | None = None,
        dropdown: bool = False,
        collapsed_width: int | None = None,
        expanded_width: int | None = None,
    ):
        self._label = label
        self._choices: list[SearchChoice] = []
        self._value: str | None = None
        self._on_change = on_change
        self.allow_clear = allow_clear
        self.max_results = max(1, int(max_results))
        # ``dropdown=True`` renders a plain Dropdown instead of the search
        # field. Use it for *limited* option sets (a handful of fixed
        # choices) where typing to filter is noise; long/dynamic lists
        # (customers, items, printers) keep the searchable selector.
        self._dropdown_mode = bool(dropdown)
        self.dropdown: ft.Dropdown | None = None
        if self._dropdown_mode:
            self.dropdown = ft.Dropdown(label=label, options=[], value=None, on_change=self._dropdown_changed)
        self._collapsed_width = collapsed_width
        self._expanded_width = expanded_width
        self.field = SelectAllTextField(
            label=label,
            hint_text=hint_text,
            prefix_icon=ft.Icons.SEARCH,
            on_change=self._field_changed,
            on_focus=self._field_focused,
            on_blur=self._field_blurred,
            width=collapsed_width if collapsed_width else None,
        )
        self.results = ft.Column(spacing=0, tight=True, scroll=ft.ScrollMode.AUTO)
        self.results_box = ft.Container(
            content=self.results,
            visible=False,
            padding=4,
            border=ft.border.all(1, Colors.BORDER),
            border_radius=10,
            bgcolor=Colors.WHITE,
        )
        # Cache the last rendered query so we skip redundant rebuilds.
        self._last_render_query: str = ""
        self._last_render_controls: list[ft.Control] = []
        controls = [self.dropdown] if self._dropdown_mode else [self.field, self.results_box]
        super().__init__(controls, spacing=3, tight=True)
        self.set_choices(choices, preserve_value=False)
        self.value = value

    @property
    def label(self) -> str:
        return self._label

    @label.setter
    def label(self, value: str) -> None:
        self._label = value
        self.field.label = value
        if self.dropdown is not None:
            self.dropdown.label = value

    @property
    def value(self) -> str | None:
        return self._value

    @value.setter
    def value(self, key: str | None) -> None:
        normalized = str(key) if key not in (None, "") else None
        self._value = normalized
        if self.dropdown is not None:
            self.dropdown.value = normalized
            return
        label = self._label_for(normalized) if normalized else ""
        self.field.value = label or ""
        self.results_box.visible = False

    @property
    def on_change(self):
        return self._on_change

    @on_change.setter
    def on_change(self, callback) -> None:
        # Store the callback only; the Dropdown keeps pointing at our wrapper
        # so ``_value`` is refreshed before the caller's callback runs.
        self._on_change = callback

    def _dropdown_changed(self, _=None) -> None:
        raw = self.dropdown.value if self.dropdown is not None else None
        self._value = str(raw) if raw not in (None, "") else None
        if self._on_change:
            # Mirror a Flet event so call sites that use ``e.control.value``
            # (captured before this dropdown mode existed) keep working.
            self._on_change(SimpleNamespace(control=self.dropdown, data=self._value))

    def set_choices(self, choices: Iterable[tuple[str, str]], *, preserve_value: bool = True) -> None:
        previous = self._value if preserve_value else None
        self._choices = [SearchChoice(str(key), str(label)) for key, label in choices]
        if self.dropdown is not None:
            options = [ft.dropdown.Option(choice.key, choice.label) for choice in self._choices]
            if self.allow_clear:
                options.insert(0, ft.dropdown.Option("", "بدون اختيار"))
            self.dropdown.options = options
            if previous and any(c.key == previous for c in self._choices):
                self.value = previous
            else:
                self._value = None
                self.dropdown.value = "" if self.allow_clear else None
            return
        if previous and any(c.key == previous for c in self._choices):
            self.value = previous
        elif not preserve_value:
            self._value = None
            self.field.value = ""
        elif previous:
            self.value = None
        self._render_results("")

    def select_first(self) -> None:
        if self._choices:
            self.value = self._choices[0].key

    def _label_for(self, key: str | None) -> str | None:
        if key is None:
            return None
        for choice in self._choices:
            if choice.key == str(key):
                return choice.label
        return None

    def _safe_update(self) -> None:
        try:
            self.update()
        except Exception:
            pass

    def _field_focused(self, _=None) -> None:
        if self._expanded_width:
            try:
                if self.field.width != self._expanded_width:
                    self.field.width = self._expanded_width
                    self._safe_update()
            except Exception:
                pass
        self._render_results((self.field.value or "").strip())
        self.results_box.visible = bool(self.results.controls)
        self._safe_update()

    def _field_blurred(self, _=None) -> None:
        if self._collapsed_width:
            try:
                if not (self.field.value or "").strip():
                    self.field.width = self._collapsed_width
                    self._safe_update()
            except Exception:
                pass

    def _field_changed(self, _=None) -> None:
        typed = (self.field.value or "").strip()
        previous = self._value
        # Editing after a selection invalidates the key until a suggestion is chosen.
        if self._value and typed != (self._label_for(self._value) or ""):
            self._value = None
        exact = [c for c in self._choices if c.label.casefold() == typed.casefold()] if typed else []
        if len(exact) == 1:
            self._value = exact[0].key
        self._render_results(typed)
        self.results_box.visible = bool(self.results.controls)
        self._safe_update()
        if previous != self._value and self._on_change:
            self._on_change(None)

    def _render_results(self, query: str) -> None:
        q = (query or "").casefold()
        matches = [c for c in self._choices if not q or q in c.label.casefold()][: self.max_results]
        controls: list[ft.Control] = []
        if self.allow_clear and not q:
            controls.append(
                ft.TextButton(
                    "بدون اختيار",
                    icon=ft.Icons.CLEAR,
                    on_click=lambda _: self._choose(None),
                )
            )
        for choice in matches:
            controls.append(
                ft.ListTile(
                    title=ft.Text(choice.label, size=14, color=Colors.TEXT_PRIMARY),
                    dense=True,
                    on_click=lambda _, c=choice: self._choose(c),
                )
            )
        if q and not matches:
            controls.append(ft.Container(ft.Text("لا توجد نتائج", size=12, color=Colors.TEXT_SECONDARY), padding=8))
        # Skip rebuild when nothing changed (avoids focus loss on arrow‑key nav).
        if controls == self._last_render_controls:
            return
        self.results.controls = controls
        self._last_render_controls = controls
        # Cap the dropdown height so a long result list can never stretch the
        # sheet/container it lives in; the list scrolls inside the cap instead.
        self.results_box.height = self._RESULTS_MAX_HEIGHT if len(controls) > 5 else None

    def _choose(self, choice: SearchChoice | None) -> None:
        self._value = choice.key if choice else None
        self.field.value = choice.label if choice else ""
        self.results_box.visible = False
        self._safe_update()
        if self._on_change:
            self._on_change(None)


__all__ = ["SearchSelect", "SearchChoice"]
