"""Compatibility shim forwarding ``black_framework.planner`` to ``auracode.black.planner``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.planner")
if __name__ != "__main__":
    sys.modules[__name__] = _target
