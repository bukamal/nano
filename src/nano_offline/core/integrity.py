"""Best-effort binary integrity / Authenticode signature checks (Windows).

This is deliberately defensive: every entry point returns ``None`` when the
check is unsupported or fails to run, and never raises, so it can never take
the app down. On Windows it asks the OS (``WinVerifyTrust``) whether the
running executable carries a valid, trusted Authenticode signature — i.e. the
binary was not tampered with after signing.

Enable the startup check with the ``security.verify_binary_signature`` setting
(default off), or run it on demand from Admin > التحديثات.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_SETTING_VERIFY = "security.verify_binary_signature"
_WTD_UI_NONE = 2
_WTD_REVOKE_NONE = 0
_WTD_CHOICE_FILE = 1
_WTD_STATEACTION_VERIFY = 1
_WTD_STATEACTION_CLOSE = 2
_WTD_REVOCATION_CHECK_NONE = 0x10
_WTD_CACHE_ONLY_URL_RETRIEVAL = 0x1000


def setting_enabled(settings) -> bool:
    try:
        return str(settings.get(_SETTING_VERIFY, "0")).strip() == "1"
    except Exception:
        return False


def app_executable_path() -> str:
    """Path of the *process* image (the Flutter runner exe on Windows)."""
    if sys.platform.startswith("win"):
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            buffer = ctypes.create_unicode_buffer(wintypes.MAX_PATH + 1024)
            if kernel32.GetModuleFileNameW(0, buffer, len(buffer)):
                return buffer.value
        except Exception:
            pass
    try:
        return str(Path(sys.executable).resolve())
    except Exception:
        return ""


def verify_executable(path: str | None = None) -> bool | None:
    """True if the file has a valid trusted Authenticode signature.

    Returns ``None`` when not on Windows / the check could not run.
    """
    if not sys.platform.startswith("win"):
        return None
    target = path or app_executable_path()
    if not target or not os.path.isfile(target):
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class WINTRUST_FILE_INFO(ctypes.Structure):
            _fields_ = [
                ("cbStruct", wintypes.DWORD),
                ("pcwszFilePath", wintypes.LPCWSTR),
                ("hFile", wintypes.HANDLE),
                ("pgKnownSubject", ctypes.POINTER(GUID)),
            ]

        class WINTRUST_DATA(ctypes.Structure):
            _fields_ = [
                ("cbStruct", wintypes.DWORD),
                ("pPolicyCallbackData", ctypes.c_void_p),
                ("pSIPClientData", ctypes.c_void_p),
                ("dwUIChoice", wintypes.DWORD),
                ("fdwRevocationChecks", wintypes.DWORD),
                ("dwUnionChoice", wintypes.DWORD),
                ("pFile", ctypes.POINTER(WINTRUST_FILE_INFO)),
                ("dwStateAction", wintypes.DWORD),
                ("hWVTStateData", wintypes.HANDLE),
                ("pwszURLReference", wintypes.LPCWSTR),
                ("dwProvFlags", wintypes.DWORD),
                ("dwUIContext", wintypes.DWORD),
                ("pSignatureSettings", ctypes.c_void_p),
            ]

        # WINTRUST_ACTION_GENERIC_VERIFY_V2
        action = GUID(
            0x00AAC56B, 0xCD44, 0x11D0,
            (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE),
        )
        file_info = WINTRUST_FILE_INFO(
            cbStruct=ctypes.sizeof(WINTRUST_FILE_INFO),
            pcwszFilePath=target,
            hFile=None,
            pgKnownSubject=None,
        )
        trust = WINTRUST_DATA(
            cbStruct=ctypes.sizeof(WINTRUST_DATA),
            pPolicyCallbackData=None,
            pSIPClientData=None,
            dwUIChoice=_WTD_UI_NONE,
            fdwRevocationChecks=_WTD_REVOKE_NONE,
            dwUnionChoice=_WTD_CHOICE_FILE,
            pFile=ctypes.pointer(file_info),
            dwStateAction=_WTD_STATEACTION_VERIFY,
            hWVTStateData=None,
            pwszURLReference=None,
            dwProvFlags=_WTD_REVOCATION_CHECK_NONE | _WTD_CACHE_ONLY_URL_RETRIEVAL,
            dwUIContext=0,
            pSignatureSettings=None,
        )
        wintrust = ctypes.windll.wintrust
        result = wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(trust))
        # Close the verification state (release the handle).
        trust.dwStateAction = _WTD_STATEACTION_CLOSE
        try:
            wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(trust))
        except Exception:
            pass
        return result == 0
    except Exception:
        return None


def verify_running_executable() -> bool | None:
    return verify_executable(app_executable_path())


def status_label(result: bool | None) -> str:
    if result is True:
        return "موقّع وموثوق (توقيع صالح)"
    if result is False:
        return "غير موقّع أو التوقيع غير صالح"
    return "تعذّر التحقق على هذا النظام"


__all__ = [
    "_SETTING_VERIFY",
    "setting_enabled",
    "app_executable_path",
    "verify_executable",
    "verify_running_executable",
    "status_label",
]