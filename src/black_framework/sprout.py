"""Compatibility shim forwarding ``black_framework.sprout`` to ``auracode.black.sprout``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.sprout")
if __name__ != "__main__":
    sys.modules[__name__] = _target
