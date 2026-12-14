"""Compatibility shim forwarding ``black_framework.integrations`` to ``auracode.black.integrations``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.integrations")
if __name__ != "__main__":
    sys.modules[__name__] = _target
