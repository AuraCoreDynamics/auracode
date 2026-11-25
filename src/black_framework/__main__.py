"""Allow invoking BLACK CLI via ``python -m black_framework``."""

from __future__ import annotations

import sys

from black_framework.cli import main

if __name__ == "__main__":
    sys.exit(main())
