from nano_offline.core import detail_view_settings as dv


class _Settings:
    def __init__(self, data=None):
        self.data = dict(data or {})

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


def test_defaults_are_sheet_with_right_overlay_and_row_expand():
    s = _Settings()
    assert dv.mode(s) == "sheet"
    assert dv.placement(s) == "right"
    assert dv.layout(s) == "overlay"
    assert dv.width(s) == 460
    assert dv.row_expand(s) is True


def test_invalid_values_fall_back_and_width_is_clamped():
    s = _Settings({
        dv.MODE_KEY: "nonsense",
        dv.PLACEMENT_KEY: "up",
        dv.LAYOUT_KEY: "fly",
        dv.WIDTH_KEY: "9999",
        dv.ROW_EXPAND_KEY: "0",
    })
    assert dv.mode(s) == "sheet"
    assert dv.placement(s) == "right"
    assert dv.layout(s) == "overlay"
    assert dv.width(s) == 760
    assert dv.row_expand(s) is False
    s.set(dv.WIDTH_KEY, "100")
    assert dv.width(s) == 320


def test_explicit_values_round_trip():
    s = _Settings()
    for key, value in (
        (dv.MODE_KEY, "panel"),
        (dv.PLACEMENT_KEY, "left"),
        (dv.LAYOUT_KEY, "split"),
        (dv.WIDTH_KEY, "520"),
        (dv.ROW_EXPAND_KEY, "0"),
    ):
        s.set(key, value)
    assert dv.mode(s) == "panel"
    assert dv.placement(s) == "left"
    assert dv.layout(s) == "split"
    assert dv.width(s) == 520
    assert dv.row_expand(s) is False