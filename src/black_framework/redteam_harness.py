"""Compatibility shim forwarding ``black_framework.redteam_harness`` to ``auracode.black.redteam_harness``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.redteam_harness")
if __name__ != "__main__":
    sys.modules[__name__] = _target
