"""Compatibility shim forwarding ``black_framework.diagnostics`` to ``auracode.black.diagnostics``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.diagnostics")
if __name__ != "__main__":
    sys.modules[__name__] = _target
