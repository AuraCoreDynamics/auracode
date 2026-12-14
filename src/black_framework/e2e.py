"""Compatibility shim forwarding ``black_framework.e2e`` to ``auracode.black.e2e``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.e2e")
if __name__ != "__main__":
    sys.modules[__name__] = _target
