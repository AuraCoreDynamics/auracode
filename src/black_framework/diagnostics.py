"""Structured CI & build diagnostic extraction and deterministic fingerprinting."""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass
from typing import Any

_CS_ERROR_REGEX = re.compile(
    r"(?P<file>(?:[a-zA-Z]:[\\/])?[a-zA-Z0-9_\-\./\\]+\.(?:cs|csproj))"
    r"\((?P<line>\d+),\d+\):\s*(?P<category>error|warning)\s*"
    r"(?P<rule>CS\d+|NU\d+|MSB\d+):\s*(?P<msg>[^\r\n]+)"
)

_RUFF_ERROR_REGEX = re.compile(
    r"(?P<file>(?:[a-zA-Z]:[\\/])?[a-zA-Z0-9_\-\./\\]+\.py):"
    r"(?P<line>\d+):\d+:\s*(?P<rule>[A-Z]+\d+)\s*(?P<msg>[^\r\n]+)"
)

_PYTEST_FAILURE_REGEX = re.compile(
    r"FAILED\s+(?P<file>(?:[a-zA-Z]:[\\/])?[a-zA-Z0-9_\-\./\\]+)::(?P<msg>[a-zA-Z0-9_\-]+)"
)


@dataclass(frozen=True)
class DiagnosticEntry:
    """Normalized diagnostic entry extracted from untrusted build/test logs."""

    file: str | None = None
    line: int | None = None
    rule_id: str | None = None
    message: str = ""
    category: str = "error"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class DiagnosticExtractor:
    """Extracts and fingerprints structured diagnostics from raw stdout/stderr."""

    def extract(self, log_content: str) -> list[DiagnosticEntry]:
        """Extract deduplicated diagnostic entries from untrusted log output."""
        if not log_content:
            return []

        entries: list[DiagnosticEntry] = []
        seen_keys: set[str] = set()

        for line in log_content.splitlines():
            sanitized = line.strip()[:500]
            if not sanitized:
                continue

            cs_match = _CS_ERROR_REGEX.search(sanitized)
            if cs_match:
                entry = DiagnosticEntry(
                    file=cs_match.group("file"),
                    line=int(cs_match.group("line")),
                    rule_id=cs_match.group("rule"),
                    message=cs_match.group("msg").strip(),
                    category=cs_match.group("category"),
                )
                key = f"{entry.file}:{entry.line}:{entry.rule_id}"
                if key not in seen_keys:
                    seen_keys.add(key)
                    entries.append(entry)
                continue

            ruff_match = _RUFF_ERROR_REGEX.search(sanitized)
            if ruff_match:
                entry = DiagnosticEntry(
                    file=ruff_match.group("file"),
                    line=int(ruff_match.group("line")),
                    rule_id=ruff_match.group("rule"),
                    message=ruff_match.group("msg").strip(),
                    category="error",
                )
                key = f"{entry.file}:{entry.line}:{entry.rule_id}"
                if key not in seen_keys:
                    seen_keys.add(key)
                    entries.append(entry)
                continue

            pytest_match = _PYTEST_FAILURE_REGEX.search(sanitized)
            if pytest_match:
                entry = DiagnosticEntry(
                    file=pytest_match.group("file"),
                    line=None,
                    rule_id="PYTEST_FAIL",
                    message=pytest_match.group("msg").strip(),
                    category="error",
                )
                key = f"{entry.file}:{entry.rule_id}:{entry.message}"
                if key not in seen_keys:
                    seen_keys.add(key)
                    entries.append(entry)

        return entries

    @staticmethod
    def fingerprint(entries: list[DiagnosticEntry]) -> str:
        """Compute a deterministic SHA-256 fingerprint for a diagnostic set."""
        sorted_keys = sorted(
            f"{e.file or ''}:{e.line or 0}:{e.rule_id or ''}:{e.message}" for e in entries
        )
        payload = "|".join(sorted_keys).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()[:16]
