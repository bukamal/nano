"""Top ribbon: the app's single navigation surface.

Layout (top to bottom), mirroring a classic desktop ERP:

* **menu bar** -- one button per section (icon over label). Clicking a button
  opens a **dropdown** of that section's commands (the section entry itself +
  its contextual actions) instead of navigating immediately.
* **document tabs** -- every section you open appears as a tab (with a close
  button) under the menu bar; clicking a tab re-activates that section.
* **command strip** -- the contextual command buttons for the active tab.

The standalone "secondary" buttons that used to live in a second ribbon row are
now folded into each section's dropdown.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import flet as ft

from nano_offline.core import branding
from nano_offline.core.theme import Colors, Shadow, brand_gradient, weight as themed_weight
from nano_offline.core.design.tokens import radius_for


@dataclass
class RibbonAction:
    key: str
    label: str
    icon: str
    on_click: Callable | None = None
    # Submenu entries: (label, icon, on_click)
    items: list[tuple[str, str, Callable]] | None = None
    # Primary-accented action (the one obvious "do the thing" button).
    accent: bool = False
    tooltip: str | None = None


@dataclass
class RibbonTab:
    key: str
    label: str
    icon: str


@dataclass
class RibbonMenu:
    """A top menu button.

    ``items`` entries are, in order:
      * ``(label, icon, on_click)``          -- a command row
      * ``(label, icon, on_click, shortcut)``-- command row with a shortcut hint
      * ``str``                              -- a section header
      * ``None``                             -- a divider
    """

    key: str
    label: str
    icon: str
    items: list = field(default_factory=list)


@dataclass
class RibbonGroup:
    """A nested submenu inside a top menu (one level deep).

    ``items`` uses the same entry shapes as :class:`RibbonMenu`
    (``(label, icon, on_click[, shortcut])`` / ``str`` header / ``None``).
    On the MenuBar path it renders as a real cascading submenu (hover/tap);
    on the PopupMenuButton fallback it degrades to a header + flat rows.
    """

    label: str
    icon: str | None = None
    items: list = field(default_factory=list)


class CommandBar(ft.Container):
    def __init__(
        self,
        *,
        page: ft.Page | None = None,
        menus: list[RibbonMenu] | None = None,
        tabs: list[RibbonTab] | None = None,
        titles: dict | None = None,
        on_open: Callable | None = None,
        on_close: Callable | None = None,
        on_request_close: Callable | None = None,
        brand_title: str = branding.APP_BRAND,
        brand_subtitle: str = branding.APP_TAGLINE,
        user_name: str = "",
        user_sub: str = "",
        on_logout: Callable | None = None,
        on_search: Callable | None = None,
        extra: list[ft.Control] | None = None,
    ):
        # ``tabs`` is kept for backward compatibility (a menu with no items).
        self.menus = list(menus or [])
        self._titles: dict[str, tuple[str, str]] = dict(
            titles or {t.key: (t.label, t.icon) for t in (tabs or [])}
        )
        self.on_open = on_open
        self.on_close = on_close
        # Intercepts the tab's × button (lets a surface confirm first). Falls
        # back to a plain close_tab when not provided.
        self.on_request_close = on_request_close
        self.brand_title = brand_title
        self.brand_subtitle = brand_subtitle
        self.user_name = user_name
        self.user_sub = user_sub
        self.on_logout = on_logout
        self.on_search = on_search
        self.extra = list(extra or [])

        self._active = {"key": None}
        self._docs: dict[str, ft.Container] = {}
        self._tab_history: list[str] = []

        self._actions_row = ft.Row([], spacing=6, scroll=ft.ScrollMode.AUTO, vertical_alignment=ft.CrossAxisAlignment.CENTER, wrap=False)
        self._actions_wrap = ft.Container(self._actions_row, visible=False)
        self._docs_row = ft.Row([], spacing=2, scroll=ft.ScrollMode.AUTO, vertical_alignment=ft.CrossAxisAlignment.END)
        # Document tabs sit on the same brand gradient as the top menu strip
        # (one continuous coloured header) with white labels; a thin top
        # hairline separates the two strips.
        self._docs_wrap = ft.Container(
            self._docs_row,
            visible=False,
            padding=ft.padding.only(top=5, left=4, right=4),
            bgcolor=Colors.PRIMARY,
            gradient=brand_gradient(),
            border=ft.border.only(
                top=ft.BorderSide(1, ft.Colors.with_opacity(0.28, ft.Colors.WHITE)),
                bottom=ft.BorderSide(1, Colors.BORDER),
            ),
            border_radius=ft.border_radius.only(bottom_left=radius_for("md"), bottom_right=radius_for("md")),
        )

        # A real MenuBar when it builds, otherwise the PopupMenuButton row.
        # Wrapped in a bounded container so it can never collapse the top row.
        from nano_offline.core.platform_capabilities import compact_layout
        mobile = compact_layout(page)
        self._menu_row = None if mobile else self._build_menus()

        avatar_text = "".join(p[:1] for p in (self.user_name or "N").split()[:2]).upper() or "N"
        brand = ft.Row(
            [
                ft.Image(src="icon.png", width=36, height=36, fit=ft.ImageFit.CONTAIN),
                ft.Column(
                    [
                        ft.Text(self.brand_title, size=15, weight=ft.FontWeight.BOLD, color=Colors.TEXT_PRIMARY),
                        ft.Text(self.brand_subtitle, size=9, color=Colors.TEXT_SECONDARY),
                    ],
                    spacing=0,
                ),
            ],
            spacing=10,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )

        top = ft.Row(
            [
                brand,
                ft.VerticalDivider(width=1, thickness=1, color=Colors.BORDER),
                self._menu_row,
                self._search_button(),
                *self.extra,
                ft.VerticalDivider(width=1, thickness=1, color=Colors.BORDER),
                ft.Container(
                    ft.Text(avatar_text, color=Colors.WHITE, weight=ft.FontWeight.BOLD, size=12),
                    width=34, height=34, alignment=ft.alignment.center, bgcolor=Colors.PRIMARY, border_radius=11,
                ),
                ft.Column(
                    [
                        ft.Text(self.user_name, size=11, weight=ft.FontWeight.BOLD, color=Colors.TEXT_PRIMARY),
                        ft.Text(self.user_sub, size=9, color=Colors.TEXT_SECONDARY),
                    ],
                    spacing=0,
                ),
                ft.IconButton(icon=ft.Icons.LOGOUT, tooltip="تسجيل الخروج", icon_size=19,
                              icon_color=Colors.TEXT_SECONDARY, on_click=lambda _: self.on_logout and self.on_logout()),
            ],
            spacing=10,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )

        if mobile:
            top.controls = [
                ft.PopupMenuButton(icon=ft.Icons.MENU, tooltip="الأقسام", items=[
                    item for menu in self.menus for item in self._popup_controls([menu.label, *menu.items])
                ]),
                ft.Container(expand=True), self._search_button(), *self.extra, top.controls[-1],
            ]
            top.spacing = 2
        super().__init__(
            content=ft.Column([top, self._docs_wrap, self._actions_wrap], spacing=0),
            bgcolor=Colors.WHITE,
            # A very light brand wash so the command bar reads as part of the
            # new gradient language instead of a flat white strip.
            gradient=brand_gradient(soft=True),
            padding=4 if mobile else ft.padding.symmetric(horizontal=14, vertical=8),
            border=ft.border.only(bottom=ft.BorderSide(1, Colors.BORDER)),
            shadow=Shadow.SM,
        )
        self.set_active(self._active["key"])

    # ----------------------------------------------------------- menu buttons
    def _build_menus(self) -> ft.Control:
        """The main interface tabs (المواد/المالية/التقارير/الإدارة...).

        Keeps the native ``ft.MenuBar`` so the menus keep their nested
        submenus, but sits on the brand-gradient strip with white labels
        (only the colour changed, not the menu structure). Falls back to the
        popup-button row only if the MenuBar cannot be constructed
        (``CASHIR_MENUBAR=0`` forces the fallback).
        """
        import os

        use_menu_bar = str(os.environ.get("CASHIR_MENUBAR", "1")).strip().lower() not in ("0", "false", "off", "no")
        try:
            # NOTE: do NOT set a MenuStyle on the MenuBar -- on this pinned
            # Flet build it leaves the whole shell body unpainted (grey, no
            # data). The per-tab colour is applied on the SubmenuButton's own
            # ButtonStyle instead (see _submenu), which is safe and keeps the
            # white labels legible on the primary-coloured tabs.
            bar = (
                ft.MenuBar(controls=[self._submenu(m) for m in self.menus])
                if (self.menus and use_menu_bar)
                else None
            )
        except Exception:
            bar = None
        if bar is None:
            content: ft.Control = ft.Row(
                [self._menu_button(m) for m in self.menus],
                spacing=4,
                alignment=ft.MainAxisAlignment.CENTER,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            )
        else:
            content = ft.Container(bar, alignment=ft.alignment.center)
        # No background on this wrapper: the MenuBar keeps its default surface
        # (setting a MenuStyle bgcolor breaks the whole shell body on this
        # build); the tabs themselves are coloured primary via their own
        # ButtonStyle, so the white labels stay legible.
        return ft.Container(
            content,
            expand=True,
            padding=ft.padding.symmetric(horizontal=4, vertical=2),
            alignment=ft.alignment.center,
        )

    # -- shared menu-entry builders (MenuBar path) --------------------------
    def _menu_divider(self) -> ft.MenuItemButton:
        return ft.MenuItemButton(content=ft.Container(height=1, bgcolor=Colors.BORDER), height=9, disabled=True)

    def _menu_header(self, text: str) -> ft.MenuItemButton:
        return ft.MenuItemButton(
            content=ft.Text(text, size=11, weight=ft.FontWeight.BOLD, color=Colors.TEXT_FAINT),
            disabled=True,
        )

    def _menu_leaf(self, entry) -> ft.MenuItemButton:
        shortcut = None
        if len(entry) == 4:
            label, item_icon, cb, shortcut = entry
        else:
            label, item_icon, cb = entry
        return ft.MenuItemButton(
            leading=ft.Icon(item_icon, size=18) if item_icon else None,
            content=ft.Text(label, size=13),
            trailing=ft.Text(shortcut, size=11, color=Colors.TEXT_FAINT) if shortcut else None,
            height=44,
            on_click=(lambda _, c=cb: c()) if cb is not None else None,
        )

    def _menu_controls(self, entries) -> list[ft.Control]:
        controls: list[ft.Control] = []
        for entry in entries:
            if entry is None:
                controls.append(self._menu_divider())
            elif isinstance(entry, str):
                controls.append(self._menu_header(entry))
            elif isinstance(entry, RibbonGroup):
                controls.append(self._group_submenu(entry))
            else:
                controls.append(self._menu_leaf(entry))
        return controls

    def _group_submenu(self, group: RibbonGroup) -> ft.SubmenuButton:
        return ft.SubmenuButton(
            leading=ft.Icon(group.icon, size=18) if group.icon else None,
            content=ft.Text(group.label, size=13, weight=ft.FontWeight.W_600),
            controls=self._menu_controls(group.items),
        )

    def _submenu(self, menu: RibbonMenu) -> ft.SubmenuButton:
        """One top-level menu (tab) on the gradient strip: white label + icon."""
        return ft.SubmenuButton(
            leading=ft.Icon(menu.icon, size=19, color=Colors.WHITE),
            content=ft.Text(menu.label, size=14, weight=themed_weight(ft.FontWeight.W_600), color=Colors.WHITE),
            controls=self._menu_controls(menu.items),
            # Colour the tab itself too so the white label is legible even if
            # the bar surface keeps its default colour.
            style=ft.ButtonStyle(
                bgcolor=Colors.PRIMARY,
                color=Colors.WHITE,
                overlay_color=ft.Colors.with_opacity(0.14, ft.Colors.WHITE),
            ),
        )

    def _popup_leaf(self, entry) -> ft.PopupMenuItem:
        shortcut = None
        if len(entry) == 4:
            label, item_icon, cb, shortcut = entry
        else:
            label, item_icon, cb = entry
        row = ft.Row(
            [
                ft.Icon(item_icon, size=18, color=Colors.TEXT_SECONDARY) if item_icon else ft.Container(width=18),
                ft.Text(label, size=13, color=Colors.TEXT_PRIMARY),
                ft.Container(expand=True),
                ft.Text(shortcut, size=11, color=Colors.TEXT_FAINT) if shortcut else ft.Container(width=0),
            ],
            spacing=10,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        return ft.PopupMenuItem(
            content=row, height=44,
            on_click=(lambda _, c=cb: c()) if cb is not None else None,
        )

    def _popup_controls(self, entries) -> list[ft.Control]:
        """PopupMenuButton fallback: groups degrade to a header + flat rows."""
        out: list[ft.Control] = []
        for entry in entries:
            if entry is None:
                out.append(ft.PopupMenuItem(content=ft.Container(height=1, bgcolor=Colors.BORDER), height=9, disabled=True))
            elif isinstance(entry, str):
                out.append(ft.PopupMenuItem(content=ft.Text(entry, size=11, weight=ft.FontWeight.BOLD, color=Colors.TEXT_FAINT), height=32, disabled=True))
            elif isinstance(entry, RibbonGroup):
                out.append(ft.PopupMenuItem(
                    content=ft.Text(entry.label, size=11, weight=ft.FontWeight.BOLD, color=Colors.TEXT_SECONDARY),
                    height=32, disabled=True,
                ))
                for sub in entry.items:
                    if sub is None or isinstance(sub, str):
                        continue
                    out.append(self._popup_leaf(sub))
            else:
                out.append(self._popup_leaf(entry))
        return out

    def _menu_button(self, menu: RibbonMenu) -> ft.Control:
        """A top menu button (icon + name) opening a large, real-looking
        dropdown: wide, tall items (icon + label + optional shortcut), section
        headers and dividers.

        Built on PopupMenuButton (verified against the pinned Flet 0.28.3
        API) because ft.MenuBar left the shell body unpainted on this build.
        """
        box = ft.Container(
            ft.Row(
                [
                    ft.Icon(menu.icon, size=20, color=Colors.WHITE),
                    ft.Text(menu.label, size=14, weight=themed_weight(ft.FontWeight.W_600), color=Colors.WHITE),
                    ft.Icon(ft.Icons.ARROW_DROP_DOWN, size=18, color=ft.Colors.with_opacity(0.8, ft.Colors.WHITE)),
                ],
                spacing=6,
                tight=True,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.padding.symmetric(horizontal=12, vertical=9),
            border_radius=radius_for("sm"),
            ink=True,
        )
        items = self._popup_controls(menu.items)
        return ft.PopupMenuButton(
            content=box,
            tooltip=menu.label,
            items=items,
            size_constraints=ft.BoxConstraints(min_width=280),
            shape=ft.RoundedRectangleBorder(radius=10),
            menu_padding=ft.padding.symmetric(vertical=4),
        )

    # ------------------------------------------------------- document tabs
    def register_title(self, key: str, label: str, icon: str | None = None) -> None:
        """Register a title for a dynamically-opened document tab (e.g. an
        invoice editor tab) so ``open_tab`` accepts it."""
        self._titles[key] = (label, icon or ft.Icons.RECEIPT_LONG_OUTLINED)

    def set_tab_label(self, key: str, label: str) -> None:
        box = self._docs.get(key)
        if box is None:
            self._titles[key] = (label, self._titles.get(key, (label, ""))[1])
            return
        try:
            row = box.content
            for child in row.controls:
                if isinstance(child, ft.Text):
                    child.value = label
            self._safe_update(box)
        except Exception:
            pass

    def open_tab(self, key: str) -> None:
        """Show/activate the tab for a route (no-op for unknown routes)."""
        if key not in self._titles:
            return
        if key not in self._docs:
            label_text, icon_name = self._titles[key]
            icon = ft.Icon(icon_name, size=18, color=ft.Colors.with_opacity(0.75, ft.Colors.WHITE))
            label = ft.Text(label_text, size=14, weight=themed_weight(ft.FontWeight.W_600), color=ft.Colors.with_opacity(0.75, ft.Colors.WHITE))
            close = ft.Container(
                ft.Icon(ft.Icons.CLOSE, size=15, color=ft.Colors.with_opacity(0.6, ft.Colors.WHITE)),
                width=22,
                height=22,
                alignment=ft.alignment.center,
                border_radius=radius_for("sm"),
                on_click=lambda _, k=key: (self.on_request_close(k) if self.on_request_close else self.close_tab(k)),
                ink=True,
            )
            box = ft.Container(
                ft.Row([icon, label, close], spacing=7, tight=True, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                padding=ft.padding.only(left=14, right=8, top=8, bottom=7),
                border_radius=ft.border_radius.only(top_left=9, top_right=9),
                on_click=lambda _, k=key: self._activate(k),
                ink=True,
            )
            self._docs[key] = box
            self._docs_row.controls.append(box)
            self._docs_wrap.visible = True
        self.set_active(key)

    def close_tab(self, key: str, *, silent: bool = False) -> None:
        box = self._docs.pop(key, None)
        if box is None:
            return
        was_active = self._active.get("key") == key
        try:
            self._docs_row.controls.remove(box)
        except Exception:
            pass
        self._docs_wrap.visible = bool(self._docs_row.controls)
        self._tab_history = [tab for tab in self._tab_history if tab != key and tab in self._docs]
        if was_active:
            next_tab = self._tab_history[-1] if self._tab_history else next(reversed(self._docs), None)
            self.set_active(next_tab)
            if next_tab and self.on_open and not silent:
                try:
                    self.on_open(next_tab)
                except Exception:
                    pass
            elif next_tab is None and self.on_close and not silent:
                try:
                    self.on_close(key)
                except Exception:
                    pass
        self._safe_update(self)

    def close_all_tabs(self) -> None:
        self._docs.clear()
        self._tab_history.clear()
        self._docs_row.controls = []
        self._docs_wrap.visible = False
        self._safe_update(self)

    def _activate(self, key: str) -> None:
        # Tapping the tab that is already open must not re-render (and
        # re-build) the section -- matching the Materials tab, which just
        # stays put. Only an actual tab change triggers navigation.
        already_active = self._active.get("key") == key and key in self._docs
        self.open_tab(key)
        if already_active:
            return
        if self.on_open:
            try:
                self.on_open(key)
            except Exception:
                pass

    def set_active(self, key: str | None) -> None:
        self._active["key"] = key
        if key in self._docs:
            self._tab_history = [tab for tab in self._tab_history if tab != key]
            self._tab_history.append(key)
        for k, box in self._docs.items():
            active = k == key
            row = box.content
            icon, label = row.controls[0], row.controls[1]
            box.gradient = None
            if active:
                # Active: translucent white pill with a white bottom indicator.
                box.bgcolor = ft.Colors.with_opacity(0.18, ft.Colors.WHITE)
                box.border = ft.border.only(bottom=ft.BorderSide(2, ft.Colors.WHITE))
            else:
                box.bgcolor = None
                box.border = None
            icon.color = Colors.WHITE if active else ft.Colors.with_opacity(0.75, ft.Colors.WHITE)
            label.color = Colors.WHITE if active else ft.Colors.with_opacity(0.75, ft.Colors.WHITE)
            label.weight = themed_weight(ft.FontWeight.BOLD if active else ft.FontWeight.W_600)
        self._safe_update(self)

    # -------------------------------------------------------- contextual strip
    def set_actions(self, actions: list[RibbonAction]) -> None:
        self._actions_row.controls = [self._action_button(a) for a in actions]
        self._actions_wrap.visible = bool(actions)
        self._safe_update(self)

    def _action_button(self, action: RibbonAction) -> ft.Control:
        icon_color = Colors.WHITE if action.accent else Colors.TEXT_MUTED_DARK
        text_color = Colors.WHITE if action.accent else Colors.TEXT_PRIMARY
        inner = ft.Row(
            [
                ft.Icon(action.icon, size=18, color=icon_color),
                ft.Text(action.label, size=13.5, weight=themed_weight(ft.FontWeight.W_600), color=text_color),
                *([ft.Icon(ft.Icons.ARROW_DROP_DOWN, size=18, color=icon_color)] if action.items else []),
            ],
            spacing=6,
            tight=True,
        )
        box = ft.Container(
            inner,
            padding=ft.padding.symmetric(horizontal=12, vertical=7),
            border_radius=radius_for("sm"),
            border=ft.border.all(1, Colors.PRIMARY if action.accent else Colors.BORDER),
            bgcolor=Colors.PRIMARY if action.accent else Colors.WHITE,
            ink=True,
        )
        if action.items:
            return ft.PopupMenuButton(
                content=box,
                tooltip=action.tooltip or action.label,
                items=[
                    ft.PopupMenuItem(text=label, icon=icon, on_click=(lambda _, cb=cb: cb()) if cb else None)
                    for (label, icon, cb) in action.items
                ],
            )
        return ft.Container(
            box,
            on_click=lambda _, cb=action.on_click: cb() if cb else None,
            tooltip=action.tooltip or action.label,
        )

    def _search_button(self) -> ft.Control:
        return ft.Container(
            ft.Icon(ft.Icons.SEARCH, size=18, color=Colors.TEXT_SECONDARY),
            width=38,
            height=38,
            alignment=ft.alignment.center,
            border=ft.border.all(1, Colors.BORDER),
            border_radius=radius_for("sm"),
            ink=True,
            tooltip="بحث سريع (Ctrl+K)",
            on_click=lambda _: self.on_search and self.on_search(),
        )

    @staticmethod
    def _safe_update(control: ft.Control) -> None:
        try:
            control.update()
        except Exception:
            pass


__all__ = ["CommandBar", "RibbonTab", "RibbonAction", "RibbonMenu", "RibbonGroup"]
