"""Deterministic zero-vector AST repository map generator backed by CodeGraphCache."""

from __future__ import annotations

import re
from pathlib import Path

import structlog

from auracode.black.graph import CodeGraphCache, Node, NodeKind

log = structlog.get_logger()

_DEFAULT_IGNORED_DIRS = {
    ".git",
    ".ruff_cache",
    ".pytest_cache",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "dist",
    "build",
    ".claude",
    ".benchmarks",
    ".auracode",
}

_PRIORITY_FILENAMES = {
    "__init__.py",
    "app.py",
    "main.py",
    "cli.py",
    "core.py",
    "server.py",
    "index.ts",
    "Program.cs",
}

_POLYGLOT_SUFFIXES = {".cs", ".ts", ".js", ".rs", ".go"}


class RepoMapBuilder:
    """Thin <2 KB structural projection over CodeGraphCache (zero-vector)."""

    def __init__(
        self,
        root_dir: str = ".",
        max_chars: int = 2048,
        cache: CodeGraphCache | None = None,
    ) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.max_chars = max_chars
        self._cache = cache

    def _get_cache(self) -> CodeGraphCache:
        if self._cache is None:
            self._cache = CodeGraphCache(
                self.root_dir,
                include_tests=True,
                include_docs=False,
            )
        return self._cache

    def build(self) -> str:
        """Project cached graph symbols into a <2 KB indented outline."""
        lines: list[str] = ["[Codebase Architecture Map]"]
        file_symbols = self._collect_all_file_symbols()

        for rel_path, symbols in file_symbols:
            lines.append(f"{rel_path}:")
            for sym in symbols:
                lines.append(f"  {sym}")

        rendered = "\n".join(lines)
        if len(rendered) > self.max_chars:
            suffix = (
                "\n... [truncated. Connect AuraXLM on AuraGrid for full-codebase neural indexing.]"
            )
            max_head = max(0, self.max_chars - len(suffix))
            cutoff = rendered[:max_head].rfind("\n")
            if cutoff > 0:
                rendered = rendered[:cutoff] + suffix
            else:
                rendered = rendered[:max_head] + suffix

        return rendered

    def count_symbols(self) -> tuple[int, int]:
        """Return (file_count, symbol_count) discovered in the workspace."""
        file_symbols = self._collect_all_file_symbols()
        file_count = len(file_symbols)
        symbol_count = sum(len(syms) for _, syms in file_symbols)
        return file_count, symbol_count

    def _collect_all_file_symbols(self) -> list[tuple[str, list[str]]]:
        if not self.root_dir.is_dir():
            return []

        by_file: dict[str, list[str]] = {}

        cache = self._get_cache()
        cache.update()
        graph = cache.load_graph()

        py_nodes_by_file: dict[str, list[Node]] = {}
        for node in graph.nodes(NodeKind.SYMBOL):
            if not node.path or not node.path.endswith(".py"):
                continue
            rel = node.path.replace("\\", "/")
            py_nodes_by_file.setdefault(rel, []).append(node)

        for rel, nodes in py_nodes_by_file.items():
            nodes.sort(key=lambda n: (int(n.metadata.get("start_line") or 0), n.id))
            formatted: list[str] = []
            for node in nodes:
                sig = str(node.metadata.get("signature") or node.name)
                if node.metadata.get("symbol_type") == "method":
                    sig = re.sub(r"\(\s*self\s*,?\s*", "(", sig, count=1)
                    formatted.append(f"  {sig}")
                else:
                    formatted.append(sig)
            if formatted:
                by_file[rel] = formatted

        for path in self._collect_polyglot_files():
            rel = path.relative_to(self.root_dir).as_posix()
            syms = self._extract_regex_symbols(path)
            if syms:
                by_file[rel] = syms

        def _sort_key(item: tuple[str, list[str]]) -> tuple[int, str]:
            rel = item[0]
            priority = 0 if Path(rel).name in _PRIORITY_FILENAMES else 1
            return priority, rel

        return sorted(by_file.items(), key=_sort_key)

    def _collect_polyglot_files(self) -> list[Path]:
        discovered: list[Path] = []
        for path in self.root_dir.rglob("*"):
            if any(part in _DEFAULT_IGNORED_DIRS for part in path.parts):
                continue
            if path.is_file() and path.suffix in _POLYGLOT_SUFFIXES:
                if path.stat().st_size <= 500_000:
                    discovered.append(path)
        return discovered

    def _extract_regex_symbols(self, file_path: Path) -> list[str]:
        symbols: list[str] = []
        try:
            content = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return symbols

        pattern = re.compile(
            r"^\s*(public|private|protected|export|fn)?\s*"
            r"(class|interface|struct|enum|def|func|fn)\s+([A-Za-z0-9_]+)",
            re.MULTILINE,
        )
        for match in pattern.finditer(content):
            kind = match.group(2)
            name = match.group(3)
            symbols.append(f"{kind} {name}")
            if len(symbols) >= 12:
                break
        return symbols
