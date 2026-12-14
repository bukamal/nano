"""Guard: the ``presenters`` package must stay free of ``flet``.

Keeping the extracted data/formatting logic importable without a Flet runtime
is the whole point of the package, so this pins it.
"""
from __future__ import annotations

import pathlib
import re

import nano_offline.presenters as presenters

_FLET_IMPORT = re.compile(r"^\s*(?:import\s+flet|from\s+flet\b)", re.M)


def test_presenters_do_not_import_flet():
    root = pathlib.Path(presenters.__file__).parent
    offenders = [str(f) for f in root.rglob("*.py") if _FLET_IMPORT.search(f.read_text(encoding="utf-8"))]
    assert not offenders, f"presenters must not import flet: {offenders}"
