"""Map AuraCode request intents to AuraRouter roles and capability profiles."""

from __future__ import annotations

from typing import Any

from auracode.models.context import FileContext, SessionContext
from auracode.models.request import (
    ExecutionMode,
    ExecutionPolicy,
    LatencyBudget,
    RequestIntent,
    RetrievalMode,
    RetrievalPolicy,
    RoutingPreference,
    SovereigntyEnforcement,
    SovereigntyPolicy,
)
from black_framework.fmoe_bridge import map_black_scoring_to_policy

_MAX_FILE_CHARS = 8_000  # Truncation limit per file in context prompt
_MAX_CONTEXT_CHARS = 80_000  # Hard cap on total context prompt length

DIFF_THRESHOLD_CHARS = 6_000  # ~1500 tokens at ~4 chars/token

INTENT_ROLE_MAP: dict[RequestIntent, str] = {
    RequestIntent.GENERATE_CODE: "coder",
    RequestIntent.EDIT_CODE: "coder",
    RequestIntent.COMPLETE_CODE: "coder",
    RequestIntent.EXPLAIN_CODE: "reasoning",
    RequestIntent.REVIEW: "reasoning",
    RequestIntent.CHAT: "reasoning",
    RequestIntent.PLAN: "reasoning",
    RequestIntent.REFACTOR: "coder",
    RequestIntent.REVIEW_DIFF: "reasoning",
    RequestIntent.SECURITY_REVIEW: "reasoning",
    RequestIntent.GENERATE_TESTS: "coder",
    RequestIntent.CROSS_FILE_EDIT: "coder",
    RequestIntent.ARCHITECTURE_TRACE: "reasoning",
    RequestIntent.OPS_TRIAGE: "reasoning",
    RequestIntent.REMEDIATE: "coder",
}

# Capability profile per intent — what backend features the intent benefits from.
INTENT_CAPABILITY_MAP: dict[RequestIntent, list[str]] = {
    RequestIntent.GENERATE_CODE: ["code_generation"],
    RequestIntent.EDIT_CODE: ["code_generation", "diff_aware"],
    RequestIntent.COMPLETE_CODE: ["code_completion", "low_latency"],
    RequestIntent.EXPLAIN_CODE: ["reasoning", "context_analysis"],
    RequestIntent.REVIEW: ["reasoning", "security_analysis"],
    RequestIntent.CHAT: ["reasoning"],
    RequestIntent.PLAN: ["reasoning", "architecture"],
    RequestIntent.REFACTOR: ["code_generation", "diff_aware", "cross_file"],
    RequestIntent.REVIEW_DIFF: ["reasoning", "diff_aware"],
    RequestIntent.SECURITY_REVIEW: ["reasoning", "security_analysis"],
    RequestIntent.GENERATE_TESTS: ["code_generation", "test_aware"],
    RequestIntent.CROSS_FILE_EDIT: ["code_generation", "cross_file"],
    RequestIntent.ARCHITECTURE_TRACE: ["reasoning", "architecture", "cross_file"],
    RequestIntent.OPS_TRIAGE: ["reasoning", "context_analysis", "diagnostics"],
    RequestIntent.REMEDIATE: ["code_generation", "diff_aware", "test_aware"],
}


def policy_from_black_scoring(
    scoring_data: dict[str, Any],
    tg_id: str | None = None,
) -> tuple[RequestIntent, ExecutionPolicy, dict[str, Any]]:
    """Deterministically map a BLACK scoring.json Task Group into AuraCode FMoE policy."""
    mapped = map_black_scoring_to_policy(scoring_data, tg_id=tg_id)
    intent = RequestIntent(mapped["intent"])
    policy = ExecutionPolicy(
        mode=ExecutionMode(mapped["execution_mode"]),
        routing=RoutingPreference(mapped["routing_preference"]),
        sovereignty=SovereigntyPolicy(
            enforcement=SovereigntyEnforcement(mapped["sovereignty_enforcement"]),
            sensitivity_label=mapped["sensitivity_label"],
            audit_labels=list(mapped["audit_labels"]),
            allow_cloud=bool(mapped["allow_cloud"]),
        ),
        retrieval=RetrievalPolicy(
            mode=RetrievalMode(mapped["retrieval_mode"]),
            require_citations=bool(mapped["require_citations"]),
            anchor_preferences=list(mapped["risk_flags"]),
        ),
        latency=LatencyBudget(prefer_fast=(mapped["complexity"] == "low")),
    )
    return intent, policy, mapped


def classify_modification_type(file_ctx: FileContext) -> str:
    """Return ``'unified_diff'`` for large files, ``'full_rewrite'`` for small.

    The decision is based on a simple character-length heuristic
    (see :data:`DIFF_THRESHOLD_CHARS`).  This is O(1) per file — no
    tokenizer calls, just ``len(content)``.
    """
    if file_ctx.content is None:
        return "full_rewrite"  # no content to diff against
    if len(file_ctx.content) > DIFF_THRESHOLD_CHARS:
        return "unified_diff"
    return "full_rewrite"


def build_file_constraints(context: SessionContext | None) -> list[dict[str, str]]:
    """Build per-file modification type preferences.

    Returns an empty list when *context* is ``None`` or has no files.
    """
    if context is None:
        return []
    return [
        {
            "path": f.path,
            "preferred_modification": classify_modification_type(f),
        }
        for f in context.files
    ]


ROLE_FALLBACK_ALIASES: dict[str, str] = {
    "coder": "coding",
    "coding": "coder",
    "slm_fast": "router",
    "slm_sidecar": "router",
}


def map_intent_to_role(intent: RequestIntent) -> str:
    """Return the AuraRouter role name for *intent*.

    Falls back to ``"reasoning"`` for unknown intents.
    """
    return INTENT_ROLE_MAP.get(intent, "reasoning")


def resolve_role_with_fallback(role: str, get_role_chain: Any) -> str:
    """Resolve *role* against a ``ConfigLoader.get_role_chain`` callable.

    - If ``role`` has a non-empty chain, return ``role``.
    - If ``role == "coder"`` and ``"coder"`` is empty, fall back to ``"coding"``.
    - If ``role in ("slm_fast", "slm_sidecar")`` and empty, fall back to ``"router"``.
    """
    try:
        if get_role_chain(role):
            return role
    except Exception:
        pass
    fallback = ROLE_FALLBACK_ALIASES.get(role)
    if fallback:
        try:
            if get_role_chain(fallback):
                return fallback
        except Exception:
            pass
        if role in ("coder", "slm_fast", "slm_sidecar"):
            return fallback
    return role


def map_intent_to_capabilities(intent: RequestIntent) -> list[str]:
    """Return the capability profile for *intent*."""
    return INTENT_CAPABILITY_MAP.get(intent, [])


def _format_file(fc: FileContext) -> str:
    """Format a single ``FileContext`` for inclusion in a prompt."""
    header = f"--- {fc.path}"
    if fc.language:
        header += f" ({fc.language})"
    if fc.selection:
        header += f" [lines {fc.selection[0]}-{fc.selection[1]}]"
    header += " ---"

    if fc.content is None:
        return header + "\n(no content available)\n"

    body = fc.content
    if len(body) > _MAX_FILE_CHARS:
        body = body[:_MAX_FILE_CHARS] + "\n... (truncated)"

    return f"{header}\n{body}\n"


def build_context_prompt(
    context: SessionContext | None,
    repo_map: str | None = None,
) -> str:
    """Build a prompt prefix from session context (files, history, repo map).

    Returns an empty string when *context* is ``None`` and *repo_map* is empty.
    The total output is hard-capped at :data:`_MAX_CONTEXT_CHARS`
    to prevent unbounded prompt growth.
    """
    if context is None and not repo_map:
        return ""

    parts: list[str] = []

    # Inject codebase architecture map if available
    if repo_map:
        parts.append(f"## Architecture Map\n{repo_map}")

    if context is not None:
        # Context semantics — project/sensitivity/diff hints
        sem_parts: list[str] = []
        if context.project_id:
            sem_parts.append(f"Project: {context.project_id}")
        if context.sensitivity_label:
            sem_parts.append(f"Sensitivity: {context.sensitivity_label}")
        if context.changed_files:
            sem_parts.append(f"Changed files: {', '.join(context.changed_files[:20])}")
        if context.diff_summary:
            sem_parts.append(f"Diff summary: {context.diff_summary[:500]}")
        if context.retrieval_hints:
            sem_parts.append(f"Retrieval hints: {', '.join(context.retrieval_hints[:10])}")
        if sem_parts:
            parts.append("## Context\n" + "\n".join(sem_parts))

        # File contents
        if context.files:
            parts.append("## Active Files\n")
            for fc in context.files:
                parts.append(_format_file(fc))

    # Recent conversation history
    if context is not None and context.history:
        parts.append("## Conversation History\n")
        for msg in context.history:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            parts.append(f"[{role}]: {content}")

    if not parts:
        return ""

    result = "\n".join(parts) + "\n\n"

    # Enforce hard cap on total context length.
    if len(result) > _MAX_CONTEXT_CHARS:
        result = result[:_MAX_CONTEXT_CHARS] + "\n... (context truncated)\n\n"

    return result
