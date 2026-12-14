"""Compatibility shim forwarding ``black_framework.cicd`` to ``auracode.black.cicd``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.cicd")
if __name__ != "__main__":
    sys.modules[__name__] = _target
