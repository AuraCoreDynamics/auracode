"""Compatibility shim forwarding ``black_framework.context_pack`` to ``auracode.black.context_pack``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.context_pack")
if __name__ != "__main__":
    sys.modules[__name__] = _target
