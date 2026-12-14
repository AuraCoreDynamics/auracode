"""Allow invoking BLACK CLI via ``python -m black_framework``."""

from __future__ import annotations

from auracode.black.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
