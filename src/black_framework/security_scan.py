"""Compatibility shim forwarding ``black_framework.security_scan`` to ``auracode.black.security_scan``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.security_scan")
if __name__ != "__main__":
    sys.modules[__name__] = _target
