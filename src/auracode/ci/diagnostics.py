"""Untrusted CI diagnostic ingestion, categorization, and fingerprinting."""

from __future__ import annotations

from auracode.black.diagnostics import DiagnosticExtractor as _BlackDiagnosticExtractor
from auracode.ci.schemas import CiDiagnosticEntry


class DiagnosticExtractor(_BlackDiagnosticExtractor):
    """Extracts structured ``CiDiagnosticEntry`` items via ``auracode.black.diagnostics``."""

    def extract(self, log_content: str) -> list[CiDiagnosticEntry]:
        """Extract and sanitize error diagnostics from raw stdout/stderr."""
        raw_entries = super().extract(log_content)
        return [
            CiDiagnosticEntry(
                file=entry.file,
                line=entry.line,
                rule_id=entry.rule_id,
                message=entry.message,
                category=entry.category,
            )
            for entry in raw_entries
        ]
