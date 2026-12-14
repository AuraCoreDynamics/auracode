"""Compatibility shim forwarding ``black_framework.graph`` to ``auracode.black.graph``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.graph")
if __name__ != "__main__":
    sys.modules[__name__] = _target
