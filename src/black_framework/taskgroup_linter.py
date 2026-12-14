"""Compatibility shim forwarding ``black_framework.taskgroup_linter`` to ``auracode.black.taskgroup_linter``."""

from __future__ import annotations

import importlib
import sys

_target = importlib.import_module("auracode.black.taskgroup_linter")
if __name__ != "__main__":
    sys.modules[__name__] = _target
