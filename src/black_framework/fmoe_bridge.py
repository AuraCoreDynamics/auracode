"""Compatibility shim forwarding ``black_framework.fmoe_bridge`` to ``auracode.black.fmoe_bridge``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.fmoe_bridge")
if __name__ != "__main__":
    sys.modules[__name__] = _target
