"""Compatibility shim forwarding ``auracode.util.logging`` to ``auracode.utils.logging``."""

from auracode.utils.logging import configure_logging

__all__ = ["configure_logging"]
