"""Compatibility shim forwarding ``black_framework.repair_guard`` to ``auracode.black.repair_guard``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.repair_guard")
if __name__ != "__main__":
    sys.modules[__name__] = _target
