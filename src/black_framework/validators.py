"""Compatibility shim forwarding ``black_framework.validators`` to ``auracode.black.validators``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.validators")
if __name__ != "__main__":
    sys.modules[__name__] = _target
