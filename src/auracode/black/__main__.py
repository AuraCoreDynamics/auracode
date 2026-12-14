"""Allow invoking BLACK CLI via ``python -m auracode.black``."""

from __future__ import annotations

import sys

from auracode.black.cli import main

if __name__ == "__main__":
    sys.exit(main())
