"""Compatibility shim forwarding ``black_framework.doctor`` to ``auracode.black.doctor``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.doctor")
if __name__ != "__main__":
    sys.modules[__name__] = _target
