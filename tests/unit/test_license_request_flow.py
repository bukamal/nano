"""Telegram-assisted activation: request + status client contract.

The app creates a request and polls for the admin decision; on approval it
receives a license code and then uses the normal signed /activate. These
checks pin the wire contract (URLs + body shape) without any network.
"""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from pathlib import Path

from nano_offline.app_context import AppContext
from nano_offline.core.fsutil import tempdir
from nano_offline.services.license_service import (
    HAWAA_CONFIG_URL,
    HAWAA_REQUEST_STATUS_URL,
    HAWAA_REQUEST_URL,
)


class _FakeResponse:
    status = 200

    def __init__(self, payload: dict):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self.payload


def test_request_activation_and_status_contract(monkeypatch):
    with tempdir(prefix="nano_lic_req_") as td:
        ctx = AppContext.create(Path(td) / "nano.db")
        calls: list[tuple[str, dict]] = []

        def fake_urlopen(request, timeout=0):
            calls.append((request.full_url, json.loads(request.data.decode("utf-8"))))
            if request.full_url == HAWAA_REQUEST_URL:
                return _FakeResponse({"ok": True, "requestId": "REQ123", "botUsername": "cashir_bot"})
            if request.full_url == HAWAA_REQUEST_STATUS_URL:
                return _FakeResponse({"ok": True, "status": "approved", "licenseCode": "ABC-123"})
            raise AssertionError(f"unexpected url {request.full_url}")

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        info = ctx.license.request_activation("مرحبا")
        assert info["requestId"] == "REQ123"
        assert info["botUsername"] == "cashir_bot"

        status = ctx.license.request_status("REQ123")
        assert status["status"] == "approved"
        assert status["licenseCode"] == "ABC-123"

        # Only the device fingerprint reaches the server (never business data).
        url0, body0 = calls[0]
        assert url0 == HAWAA_REQUEST_URL
        assert set(body0) == {"fingerprint", "note", "customer"}
        assert body0["fingerprint"] == ctx.license.device_id()
        url1, body1 = calls[1]
        assert url1 == HAWAA_REQUEST_STATUS_URL
        assert set(body1) == {"requestId", "fingerprint"}
        assert body1["requestId"] == "REQ123"

        assert (
            ctx.license.activation_bot_url("REQ123", "@cashir_bot")
            == "https://t.me/cashir_bot?start=REQ123"
        )


def test_request_status_requires_an_id():
    with tempdir(prefix="nano_lic_req2_") as td:
        ctx = AppContext.create(Path(td) / "nano.db")
        try:
            ctx.license.request_status("")
        except ValueError:
            pass
        else:  # pragma: no cover - the call must raise
            raise AssertionError("empty request id must raise ValueError")


def test_request_status_surfaces_server_error(monkeypatch):
    with tempdir(prefix="nano_lic_req3_") as td:
        ctx = AppContext.create(Path(td) / "nano.db")

        def fake_404(request, timeout=0):
            raise urllib.error.HTTPError(
                request.full_url, 404, "Not Found", {}, io.BytesIO(b"Not found")
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_404)
        try:
            ctx.license.request_status("missing")
        except RuntimeError as exc:
            assert str(exc)
        else:  # pragma: no cover - the call must raise
            raise AssertionError("a 404 must surface as RuntimeError")


def test_config_and_support_bot_url(monkeypatch):
    with tempdir(prefix="nano_lic_cfg_") as td:
        ctx = AppContext.create(Path(td) / "nano.db")

        def fake_urlopen(request, timeout=0):
            if request.full_url == HAWAA_CONFIG_URL:
                return _FakeResponse({"ok": True, "botUsername": "@cashieractivation_bot"})
            raise AssertionError(f"unexpected url {request.full_url}")

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        assert ctx.license.config()["botUsername"] == "@cashieractivation_bot"
        assert ctx.license.support_bot_url() == "https://t.me/cashieractivation_bot"


def test_support_bot_url_offline(monkeypatch):
    with tempdir(prefix="nano_lic_cfg2_") as td:
        ctx = AppContext.create(Path(td) / "nano.db")

        def offline(request, timeout=0):
            raise urllib.error.URLError("down")

        monkeypatch.setattr(urllib.request, "urlopen", offline)
        assert ctx.license.support_bot_url() == ""
