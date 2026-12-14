from __future__ import annotations

import flet as ft

from nano_offline.views.admin_view import AdminCenter


def test_admin_settings_use_responsive_two_column_layout():
    description = ft.Text("description")
    toggle = ft.Switch(label="setting")
    field = ft.TextField(label="field")
    divider = ft.Divider()
    options = ft.ResponsiveRow()
    controls = [description, toggle, field, divider, options]

    layout = AdminCenter._settings_columns(controls)

    assert isinstance(layout, ft.ResponsiveRow)
    assert layout.rtl is True
    assert [item.col for item in layout.controls] == [
        {"xs": 12, "md": 12},
        {"xs": 12, "md": 6},
        {"xs": 12, "md": 6},
        {"xs": 12, "md": 12},
        {"xs": 12, "md": 12},
    ]
    assert [item.content for item in layout.controls] == controls


def test_embedded_notification_section_avoids_nested_responsive_wrap():
    controls = [ft.Text("description"), ft.Column([ft.Text("embedded settings")])]
    admin = AdminCenter.__new__(AdminCenter)

    section = admin._section("الإشعارات والتنبيهات", controls, responsive=False)
    body = section.content.controls[2]

    assert isinstance(body, ft.Column)
    assert body.controls == controls


def test_settings_groups_render_as_responsive_cards_and_consume_separators():
    first = ft.Text("first group")
    second = ft.Switch(label="second group")

    layout = AdminCenter._settings_groups(
        [first, ft.Divider(), second, ft.Divider()]
    )

    assert isinstance(layout, ft.ResponsiveRow)
    assert len(layout.controls) == 2
    assert [card.col for card in layout.controls] == [
        {"xs": 12, "md": 6},
        {"xs": 12, "md": 6},
    ]
    assert layout.controls[0].content.controls[0].content is first
    assert layout.controls[1].content.controls[0].content is second


class _FakePage:
    def __init__(self):
        self.updated = 0

    def update(self):
        self.updated += 1


def _bare_admin() -> AdminCenter:
    admin = AdminCenter.__new__(AdminCenter)
    admin.page = _FakePage()
    admin._save_states = {}
    return admin


def test_settings_save_action_tracks_dirty_and_saved_state():
    admin = _bare_admin()
    switch = ft.Switch(label="setting")
    calls: list[int] = []

    def save(_=None):
        calls.append(1)
        return True

    admin._settings_save_action("k", "حفظ", [switch], save)
    button, status = admin._save_states["k"]

    assert button.disabled is True
    switch.on_change(None)
    assert button.disabled is False
    assert status.value == "تغييرات غير محفوظة"

    button.on_click(None)
    assert calls == [1]
    assert button.disabled is True
    assert status.value == "تم الحفظ"


def test_settings_save_action_keeps_button_enabled_after_failed_save():
    admin = _bare_admin()
    switch = ft.Switch(label="setting")
    admin._settings_save_action("k", "حفظ", [switch], lambda _=None: False)
    button, status = admin._save_states["k"]

    switch.on_change(None)
    button.on_click(None)

    assert button.disabled is False
    assert status.value.startswith("تعذّر الحفظ")


def test_settings_save_action_preserves_existing_text_field_handler():
    from nano_offline.components import SelectAllTextField

    admin = _bare_admin()
    seen: list = []
    field = SelectAllTextField(label="field", on_change=lambda e: seen.append(e))
    field.update = lambda *a, **kw: None
    admin._settings_save_action("k", "حفظ", [field], lambda _=None: True)

    field.on_change(None)

    assert seen == [None]
    assert admin._save_states["k"][0].disabled is False
