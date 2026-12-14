import flet as ft

from nano_offline.core import font_settings, theme
from nano_offline.core.design.theme_builder import build_page_theme


def test_ui_bold_setting_default_and_toggle():
    assert font_settings.ui_bold({}) is False
    assert font_settings.ui_bold({font_settings.SETTING_BOLD: "1"}) is True
    assert font_settings.ui_bold({font_settings.SETTING_BOLD: "0"}) is False


def test_bold_setting_weights_the_text_theme():
    built, _mode = build_page_theme({
        font_settings.SETTING_FAMILY: "Arial",
        font_settings.SETTING_SIZE: "13",
        font_settings.SETTING_BOLD: "1",
    })
    try:
        assert built.text_theme.body_medium.weight == ft.FontWeight.W_700
        assert built.text_theme.title_large.weight == ft.FontWeight.W_700
    finally:
        theme.set_ui_bold(False)


def test_theme_weight_follows_global_bold():
    try:
        theme.set_ui_bold(False)
        assert theme.weight(ft.FontWeight.W_600) == ft.FontWeight.W_600
        theme.set_ui_bold(True)
        assert theme.weight(ft.FontWeight.W_600) == ft.FontWeight.W_700
        assert theme.weight(None) == ft.FontWeight.W_700
    finally:
        theme.set_ui_bold(False)