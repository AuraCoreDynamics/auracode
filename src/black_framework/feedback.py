"""Compatibility shim forwarding ``black_framework.feedback`` to ``auracode.black.feedback``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.feedback")
if __name__ != "__main__":
    sys.modules[__name__] = _target
