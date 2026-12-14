"""Compatibility shim forwarding ``black_framework.epic`` to ``auracode.black.epic``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.epic")
if __name__ != "__main__":
    sys.modules[__name__] = _target
