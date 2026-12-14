"""Unit tests for ContextCompactor and CodeGraphCache-backed RepoMapBuilder."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from auracode.black.graph import CodeGraphCache
from auracode.engine.compactor import ContextCompactor
from auracode.engine.repo_map import RepoMapBuilder
from auracode.models.fmoe import RouteBudgetProfile
from auracode.models.request import RetrievalMode
from auracode.routing.auraxlm_hook import AuraXlmRetrievalClient


def _make_budget(
    *,
    available_input_budget: int = 8000,
    per_lane_input_budget: int = 8000,
    compaction_bias: str = "balanced",
    unbounded: bool = False,
) -> RouteBudgetProfile:
    return RouteBudgetProfile(
        available_input_budget=available_input_budget,
        effective_context_limit=available_input_budget,
        remaining_input_headroom=available_input_budget,
        per_lane_input_budget=per_lane_input_budget,
        headroom_score=0.5,
        compaction_bias=compaction_bias,  # type: ignore[arg-type]
        unbounded=unbounded,
    )


def _create_sample_project(root: Path) -> None:
    pkg = root / "app"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")

    (pkg / "service.py").write_text(
        "from app.repo import fetch_user\n\n"
        "def process_order(user_id: int) -> str:\n"
        '    """Process an incoming order."""\n'
        "    user = fetch_user(user_id)\n"
        "    return f'order:{user}'\n\n"
        "def helper_pure(x: int) -> int:\n"
        '    """Pure helper that should remain signature-only."""\n'
        "    return x + 1\n",
        encoding="utf-8",
    )

    (pkg / "repo.py").write_text(
        "def fetch_user(user_id: int) -> str:\n"
        '    """Fetch user via SQL query."""\n'
        "    sql = 'SELECT name FROM users WHERE id = ?'\n"
        "    return sql\n\n"
        "def format_label(name: str) -> str:\n"
        '    """Pure formatting helper."""\n'
        "    return name.strip()\n",
        encoding="utf-8",
    )

    (pkg / "deep.py").write_text(
        "from app.repo import format_label\n\n"
        "async def distant_async_job(name: str) -> str:\n"
        '    """Async job at 2+ hops from process_order."""\n'
        "    return format_label(name)\n",
        encoding="utf-8",
    )

    (root / "ARCHITECTURE.md").write_text(
        "# Order Processing\n\n"
        "The `process_order` entrypoint delegates user lookup to `fetch_user`.\n",
        encoding="utf-8",
    )


class _StubStore:
    def get_effort(self, effort_id: str) -> dict[str, Any] | None:
        if effort_id != "eff-123":
            return None
        return {
            "effort": {"effort_id": "eff-123", "effort_dir": ""},
            "task_groups": [
                {
                    "tg_id": "TG5",
                    "wave": 2,
                    "status": "IN_PROGRESS",
                    "profile": "domain-builder",
                    "write_globs": ["app/service.py"],
                    "produces": ["process_order"],
                }
            ],
        }


def test_signature_first_and_per_symbol_escalation_edit_scope(tmp_path: Path) -> None:
    """Only edit_symbols are escalated to full body; sibling symbols stay signature-only."""
    _create_sample_project(tmp_path)
    cache = CodeGraphCache(tmp_path)
    compactor = ContextCompactor(cache)

    result = compactor.compact(
        _make_budget(),
        explicit_files=["app/service.py"],
        edit_symbols=["helper_pure"],
        max_hops=0,
    )

    assert "def helper_pure(x: int) -> int" in result.stable_prefix
    assert "def process_order(user_id: int) -> str" in result.stable_prefix
    assert "return x + 1" in result.volatile_tail
    assert "user = fetch_user(user_id)" not in result.volatile_tail
    assert any("helper_pure" in s for s in result.escalated_symbols)
    assert not any("process_order" in s for s in result.escalated_symbols)


def test_escalation_on_traceback_and_risk_tag_within_one_hop(tmp_path: Path) -> None:
    """Traceback frames and high-risk symbols within 1 hop escalate; 2-hop risk does not."""
    _create_sample_project(tmp_path)
    cache = CodeGraphCache(tmp_path)
    compactor = ContextCompactor(cache)

    tb = (
        "Traceback (most recent call last):\n"
        f'  File "{tmp_path / "app" / "service.py"}", line 5, in process_order\n'
        "    user = fetch_user(user_id)\n"
    )
    result = compactor.compact(
        _make_budget(),
        traceback_text=tb,
        max_hops=2,
    )

    # process_order escalated by traceback; fetch_user escalated by sql risk tag at hop 1
    assert any("process_order" in s for s in result.escalated_symbols)
    assert any("fetch_user" in s for s in result.escalated_symbols)
    assert "SELECT name FROM users" in result.volatile_tail
    # helper_pure has no risk tag and is not in traceback
    assert not any("helper_pure" in s for s in result.escalated_symbols)


def test_escalation_on_dynamic_call_and_mega_context(tmp_path: Path) -> None:
    """Unresolved dynamic calls and mega_context headroom trigger symbol escalation."""
    (tmp_path / "dyn.py").write_text(
        "def dispatch(obj, name: str):\n"
        "    fn = getattr(obj, name)\n"
        "    return fn()\n\n"
        "def plain(x: int) -> int:\n"
        "    return x * 2\n",
        encoding="utf-8",
    )
    cache = CodeGraphCache(tmp_path)
    compactor = ContextCompactor(cache)

    balanced = compactor.compact(
        _make_budget(compaction_bias="balanced"),
        explicit_files=["dyn.py"],
        max_hops=0,
    )
    assert any("dispatch" in s for s in balanced.escalated_symbols)
    assert not any("plain" in s for s in balanced.escalated_symbols)

    mega = compactor.compact(
        _make_budget(compaction_bias="mega_context"),
        explicit_files=["dyn.py"],
        max_hops=0,
    )
    assert any("dispatch" in s for s in mega.escalated_symbols)
    assert any("plain" in s for s in mega.escalated_symbols)
    assert "return x * 2" in mega.volatile_tail


def test_stable_prefix_volatile_tail_effort_overlay_and_focus_symbols(
    tmp_path: Path,
) -> None:
    """Verify clean split of stable_prefix (overlay + skeleton + docs) and volatile_tail."""
    _create_sample_project(tmp_path)
    cache = CodeGraphCache(tmp_path)
    compactor = ContextCompactor(cache)

    result = compactor.compact(
        _make_budget(),
        prompt="Fix order lookup bug",
        diff_paths=["app/service.py"],
        diff_text="--- a/app/service.py\n+++ b/app/service.py\n@@ -1 +1 @@",
        store=_StubStore(),
        effort_id="eff-123",
        max_hops=1,
    )

    assert "[Live Effort Overlay: eff-123]" in result.stable_prefix
    assert "TG5" in result.stable_prefix
    assert "[Graph Skeleton]" in result.stable_prefix
    assert "[Linked Documentation Constraints]" in result.stable_prefix
    assert "ARCHITECTURE.md" in result.stable_prefix

    assert "[Escalated Symbols]" in result.volatile_tail
    assert "[Active Diff]" in result.volatile_tail
    assert "[User Prompt]" in result.volatile_tail
    assert "Fix order lookup bug" in result.volatile_tail

    assert len(result.focus_symbols) > 0
    assert any("process_order" in s for s in result.focus_symbols)
    assert len(result.linked_docs) > 0


def test_slice_cache_hit_and_file_change_invalidation(tmp_path: Path) -> None:
    """Repeated compact() hits cache; editing a file invalidates and recomputes."""
    _create_sample_project(tmp_path)
    cache = CodeGraphCache(tmp_path)
    compactor = ContextCompactor(cache)
    budget = _make_budget()

    first = compactor.compact(
        budget,
        explicit_files=["app/service.py"],
        edit_symbols=["process_order"],
        max_hops=1,
    )

    with patch.object(
        compactor, "_assemble_sections", side_effect=AssertionError("Should hit cache")
    ):
        second = compactor.compact(
            budget,
            explicit_files=["app/service.py"],
            edit_symbols=["process_order"],
            max_hops=1,
        )

    assert second.slice_sha256 == first.slice_sha256

    # Modify file on disk -> cache must invalidate
    svc = tmp_path / "app" / "service.py"
    svc.write_text(
        svc.read_text(encoding="utf-8").replace("order:{user}", "updated:{user}"),
        encoding="utf-8",
    )
    third = compactor.compact(
        budget,
        explicit_files=["app/service.py"],
        edit_symbols=["process_order"],
        max_hops=1,
    )

    assert third.slice_sha256 != first.slice_sha256
    assert "updated:{user}" in third.volatile_tail


def test_repo_map_builder_backed_by_code_graph_cache(tmp_path: Path) -> None:
    """RepoMapBuilder stays <2 KB and preserves build()/count_symbols() API."""
    _create_sample_project(tmp_path)
    builder = RepoMapBuilder(root_dir=str(tmp_path), max_chars=2048)

    rendered = builder.build()
    file_count, symbol_count = builder.count_symbols()

    assert len(rendered) <= 2048
    assert "[Codebase Architecture Map]" in rendered
    assert "app/service.py:" in rendered
    assert "def process_order(user_id: int) -> str" in rendered
    assert file_count >= 3
    assert symbol_count >= 5


def test_offline_auraxlm_degradation_notice_when_truncated(tmp_path: Path) -> None:
    """When slice is truncated and AuraXLM is offline, record DegradationNotice."""
    _create_sample_project(tmp_path)
    cache = CodeGraphCache(tmp_path)
    client = AuraXlmRetrievalClient(endpoint=None)
    compactor = ContextCompactor(cache, auraxlm_client=client)

    tiny_budget = _make_budget(available_input_budget=20, per_lane_input_budget=20)
    result = compactor.compact(
        tiny_budget,
        explicit_files=["app/service.py"],
        retrieval_mode=RetrievalMode.REQUIRED,
        max_hops=2,
    )

    assert result.truncated is True
    assert len(result.degradations) == 1
    assert "neural_retrieval" in result.degradations[0]
    assert "AuraXLM semantic retrieval not configured" in result.degradations[0]
