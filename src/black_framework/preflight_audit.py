"""Compatibility shim forwarding ``black_framework.preflight_audit`` to ``auracode.black.preflight_audit``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.preflight_audit")
if __name__ != "__main__":
    sys.modules[__name__] = _target
