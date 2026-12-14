"""Compatibility shim forwarding ``black_framework.discovery`` to ``auracode.black.discovery``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.discovery")
if __name__ != "__main__":
    sys.modules[__name__] = _target
