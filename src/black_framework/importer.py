"""Compatibility shim forwarding ``black_framework.importer`` to ``auracode.black.importer``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.importer")
if __name__ != "__main__":
    sys.modules[__name__] = _target
