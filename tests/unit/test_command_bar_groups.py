import flet as ft

from nano_offline.components.command_bar import CommandBar, RibbonGroup


def _bare_bar():
    # Skip __init__ (which needs a page); the menu-entry builders are pure.
    return object.__new__(CommandBar)


def test_ribbon_group_renders_as_nested_submenu():
    bar = _bare_bar()
    group = RibbonGroup("عام", ft.Icons.TUNE_ROUNDED, [("عنصر", ft.Icons.CIRCLE, lambda: None)])
    controls = bar._menu_controls([group])
    assert len(controls) == 1
    assert isinstance(controls[0], ft.SubmenuButton)
    assert len(controls[0].controls) == 1


def test_ribbon_group_falls_back_to_header_plus_flat_rows():
    bar = _bare_bar()
    group = RibbonGroup("عام", None, [("عنصر", None, lambda: None)])
    popup = bar._popup_controls([group])
    # A header row then the flattened leaf.
    assert len(popup) == 2
