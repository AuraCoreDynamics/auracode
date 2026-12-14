"""Compatibility shim forwarding ``black_framework.debt`` to ``auracode.black.debt``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.debt")
if __name__ != "__main__":
    sys.modules[__name__] = _target
