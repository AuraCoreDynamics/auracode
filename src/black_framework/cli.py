"""Compatibility shim forwarding ``black_framework.cli`` to ``auracode.black.cli``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.cli")
if __name__ == "__main__":
    raise SystemExit(_target.main())
sys.modules[__name__] = _target
