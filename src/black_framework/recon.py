"""Compatibility shim forwarding ``black_framework.recon`` to ``auracode.black.recon``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.recon")
if __name__ != "__main__":
    sys.modules[__name__] = _target
