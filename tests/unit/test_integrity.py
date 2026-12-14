from nano_offline.core import integrity


def test_setting_enabled_toggle():
    assert integrity.setting_enabled({}) is False
    assert integrity.setting_enabled({integrity._SETTING_VERIFY: "1"}) is True


def test_verify_never_raises_and_returns_tristate():
    result = integrity.verify_running_executable()
    assert result in (True, False, None)


def test_status_labels():
    assert "صالح" in integrity.status_label(True)
    assert "غير" in integrity.status_label(False)
    assert integrity.status_label(None)
