"""Compatibility shim forwarding ``black_framework.registry`` to ``auracode.black.registry``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.registry")
if __name__ != "__main__":
    sys.modules[__name__] = _target
