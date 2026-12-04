"""Module entrypoint enabling ``python -m auracode`` execution."""

from __future__ import annotations

from auracode.cli import main

if __name__ == "__main__":
    main(prog_name="auracode")
