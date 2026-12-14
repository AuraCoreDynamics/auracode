"""Compatibility shim forwarding ``black_framework.skill_sync`` to ``auracode.black.skill_sync``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.skill_sync")
if __name__ != "__main__":
    sys.modules[__name__] = _target
