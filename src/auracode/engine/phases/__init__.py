"""Built-in Phase 0-4 plugins for AuraCode v2.0."""

from __future__ import annotations

from auracode.engine.phase_runner import PhaseRegistry
from auracode.engine.phases.p0_graph_compact import SPEC as P0_SPEC
from auracode.engine.phases.p0_graph_compact import run as run_p0
from auracode.engine.phases.p1_slm_enrich import SPEC as P1_SPEC
from auracode.engine.phases.p1_slm_enrich import run as run_p1
from auracode.engine.phases.p2_sidecar import SPEC as P2_SIDECAR_SPEC
from auracode.engine.phases.p2_sidecar import run as run_p2_sidecar
from auracode.engine.phases.p3_preflight_guard import (
    DETERMINISTIC_SPEC as P3_DET_SPEC,
)
from auracode.engine.phases.p3_preflight_guard import (
    SLM_SPEC as P3_SLM_SPEC,
)
from auracode.engine.phases.p3_preflight_guard import (
    run_deterministic as run_p3_det,
)
from auracode.engine.phases.p3_preflight_guard import (
    run_slm_sanity as run_p3_slm,
)
from auracode.engine.phases.p4_consolidate_sync import (
    DETERMINISTIC_SPEC as P4_DET_SPEC,
)
from auracode.engine.phases.p4_consolidate_sync import (
    SLM_SPEC as P4_SLM_SPEC,
)
from auracode.engine.phases.p4_consolidate_sync import (
    run_deterministic as run_p4_det,
)
from auracode.engine.phases.p4_consolidate_sync import (
    run_slm_doc_sync as run_p4_slm,
)


def register_builtin_phases(registry: PhaseRegistry) -> None:
    """Register all built-in Phase 0-4 plugins on the given PhaseRegistry."""
    registry.register(P0_SPEC, run_p0)
    registry.register(P1_SPEC, run_p1)
    registry.register(P2_SIDECAR_SPEC, run_p2_sidecar)
    registry.register(P3_DET_SPEC, run_p3_det)
    registry.register(P3_SLM_SPEC, run_p3_slm)
    registry.register(P4_DET_SPEC, run_p4_det)
    registry.register(P4_SLM_SPEC, run_p4_slm)
