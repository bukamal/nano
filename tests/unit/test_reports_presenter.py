"""Report presenters: donut breakdown + grouped number formatting."""
from __future__ import annotations

from nano_offline.presenters import money_presenter as mp
from nano_offline.presenters import reports_presenter as rp


def test_number_groups_and_trims():
    assert mp.number(1234.5) == "1,234.5"
    assert mp.number(1000) == "1,000"
    assert mp.number(2.0) == "2"
    assert mp.number(0) == "0"
    assert mp.number(None) == "0"


def test_donut_segments_sorted_positive_with_pct():
    rows = [
        {"cat": "أ", "val": 50},
        {"cat": "ب", "val": 50},
        {"cat": "ج", "val": 0},
        {"cat": "د", "val": -5},
    ]
    segs = rp.donut_segments(rows, label_key="cat", value_key="val")
    assert [s["label"] for s in segs] == ["أ", "ب"]
    assert all(s["pct"] == 50.0 for s in segs)


def test_donut_segments_limits_slices():
    rows = [{"cat": f"c{i}", "val": i + 1} for i in range(10)]
    segs = rp.donut_segments(rows, label_key="cat", value_key="val", max_slices=6)
    assert len(segs) == 6
    assert segs[0]["value"] == 10.0


def test_donut_segments_empty_when_no_positive():
    assert rp.donut_segments([{"cat": "x", "val": 0}], label_key="cat", value_key="val") == []