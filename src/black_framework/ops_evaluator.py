"""Compatibility shim forwarding ``black_framework.ops_evaluator`` to ``auracode.black.ops_evaluator``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.ops_evaluator")
if __name__ != "__main__":
    sys.modules[__name__] = _target
