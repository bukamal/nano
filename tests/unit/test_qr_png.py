"""The offline QR PNG encoder used by the activation screen's Telegram panel."""
from __future__ import annotations

import struct

from nano_offline.core.qr_gen import qr_png_base64, qr_png_bytes


def test_qr_png_is_a_valid_square_rgb_png():
    png = qr_png_bytes("https://t.me/cashir_bot?start=abcdef123456", size=180)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", png[16:24])
    assert width == height
    assert width >= 21  # smallest QR is 21 modules
    # base64 helper returns an ASCII string
    assert isinstance(qr_png_base64("x"), str)
    assert qr_png_base64("x").isascii()
