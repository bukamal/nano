import asyncio
from unittest.mock import AsyncMock

import pytest

from flet_native_files import NativeFiles


@pytest.mark.parametrize("result", ["ok", "permission_required"])
def test_android_installer_bridge_preserves_permission_result(result):
    bridge = NativeFiles()
    bridge.invoke_method_async = AsyncMock(return_value=result)
    assert asyncio.run(bridge.install_apk("/private/updates/Cashir.apk")) == result
    bridge.invoke_method_async.assert_awaited_once_with(
        "install_apk", {"path": "/private/updates/Cashir.apk"},
        wait_for_result=True, wait_timeout=600.0,
    )


@pytest.mark.parametrize("result", ["error:توقيع التحديث غير مطابق", "", None])
def test_android_installer_bridge_does_not_report_failed_install_as_success(result):
    bridge = NativeFiles()
    bridge.invoke_method_async = AsyncMock(return_value=result)
    with pytest.raises(RuntimeError):
        asyncio.run(bridge.install_apk("/private/updates/Cashir.apk"))
