"""Autonomous self-healing agent execution loop with BLACK deterministic verification gates."""

from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from auracode.black.fmoe_bridge import build_turn_records
from auracode.black.preflight_audit import (
    discover_source_files,
    is_test_path,
    run_preflight,
    verify_test_locks,
)
from auracode.black.store import BlackStore
from auracode.engine.decision_tree import evaluate_execution_plan
from auracode.engine.phase_runner import PhaseContext, PhaseRunner, PhaseStage
from auracode.models.fmoe import FabricTelemetrySnapshot, RouteBudgetProfile
from auracode.models.request import (
    EngineRequest,
    EngineResponse,
    ExecutionMetadata,
    RequestIntent,
)
from auracode.models.verification import (
    AgentLoopResult,
    RemediationBudget,
    RemediationStep,
    VerificationCommand,
    VerificationResult,
)
from auracode.routing.artifacts import execute_modifications, parse_artifact_payload
from auracode.utils.journal import FileJournal

if TYPE_CHECKING:
    from auracode.engine.core import AuraCodeEngine

log = structlog.get_logger()


def _snapshot_py_mtimes(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    if not root.is_dir():
        return snap
    for src in discover_source_files(root):
        if src.suffix.lower() == ".py":
            try:
                st = src.stat()
                snap[src.relative_to(root).as_posix()] = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue
    return snap


class AgenticExecutionLoop:
    """Coordinates autonomous code generation, verification, and self-healing retries."""

    def __init__(
        self,
        engine: AuraCodeEngine,
        journal: FileJournal | None = None,
        event_bus: Any | None = None,
        *,
        effort_id: str | None = None,
        tg_id: str | None = None,
        black_home: Path | None = None,
        enforce_black_preflight: bool = True,
        test_lock_manifest: Path | None = None,
        phase_runner: PhaseRunner | None = None,
    ) -> None:
        self.engine = engine
        self.journal = journal or getattr(engine, "_journal", None) or FileJournal()
        self.engine._journal = self.journal
        self.event_bus = event_bus or getattr(engine, "event_bus", None)
        self.effort_id = effort_id
        self.tg_id = tg_id
        self.black_home = black_home
        self.enforce_black_preflight = enforce_black_preflight
        self.test_lock_manifest = test_lock_manifest
        self.phase_runner = phase_runner or getattr(engine, "_phase_runner", None) or PhaseRunner()

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.event_bus:
            try:
                self.event_bus.broadcast(event_type, payload)
            except Exception as exc:
                log.debug("agent_loop.event_broadcast_failed", error=str(exc))

    async def run(
        self,
        request: EngineRequest,
        verification: VerificationCommand | None = None,
        budget: RemediationBudget | None = None,
        *,
        effort_id: str | None = None,
        tg_id: str | None = None,
        black_home: Path | None = None,
        enforce_black_preflight: bool | None = None,
        test_lock_manifest: Path | None = None,
    ) -> AgentLoopResult:
        """Run the autonomous agent loop with verification and bounded self-healing."""
        eff_id = effort_id if effort_id is not None else self.effort_id
        tg_val = tg_id if tg_id is not None else self.tg_id
        b_home = black_home if black_home is not None else self.black_home
        do_preflight = (
            self.enforce_black_preflight
            if enforce_black_preflight is None
            else enforce_black_preflight
        )
        lock_manifest = (
            Path(test_lock_manifest)
            if test_lock_manifest is not None
            else (Path(self.test_lock_manifest) if self.test_lock_manifest is not None else None)
        )

        budget_state = RemediationBudget(
            max_attempts=(budget.max_attempts if budget else 3),
            current_attempt=0,
        )
        snapshot_id = self.journal.create_snapshot(tag=f"req_{request.request_id}")
        self._emit(
            "journal.snapshot_created",
            {"snapshot_id": snapshot_id, "request_id": request.request_id},
        )
        remediations: list[RemediationStep] = []

        if verification is not None and not self.engine.config.permissions.allow_shell_commands:
            log.warn("agent_loop.permission_denied", reason="allow_shell_commands=False")
            self._emit(
                "agent.step_completed",
                {"request_id": request.request_id, "status": "permission_denied", "attempt": 0},
            )
            return AgentLoopResult(
                status="permission_denied",
                snapshot_id=snapshot_id,
                rollback_available=True,
            )

        initial_options = dict(request.options or {})
        initial_options["_preserve_journal"] = True
        current_req = EngineRequest(
            request_id=request.request_id,
            intent=request.intent,
            prompt=request.prompt,
            context=request.context,
            adapter_name=request.adapter_name,
            options=initial_options,
            execution_policy=request.execution_policy,
        )
        if request.context and request.context.working_directory:
            work_dir = request.context.working_directory
        elif verification is not None and verification.working_directory != ".":
            work_dir = verification.working_directory
        else:
            work_dir = "."

        work_path = Path(work_dir).resolve()
        cwd_resolved = Path.cwd().resolve()
        baseline_mtimes = _snapshot_py_mtimes(work_path) if work_path == cwd_resolved else {}
        modified_src_files: set[str] = set()
        modified_test_files: set[str] = set()

        store: BlackStore | None = None
        project_id = "proj_auracode"
        if eff_id and tg_val:
            store = BlackStore(b_home)
            try:
                with store._connect(write=False) as conn:
                    eff_row = store._get_effort_row(conn, eff_id)
                    project_id = str(eff_row["project_id"])
            except KeyError:
                init_info = store.init_effort(
                    project_slug="auracode",
                    title=f"AgentLoop {eff_id}",
                    repos=[str(work_path)],
                    effort_id=eff_id,
                )
                with store._connect(write=False) as conn:
                    eff_row = store._get_effort_row(conn, init_info["effort_id"])
                    project_id = str(eff_row["project_id"])

        last_response: EngineResponse | None = None

        while budget_state.current_attempt <= budget_state.max_attempts:
            attempt_num = budget_state.current_attempt + 1
            self._emit(
                "agent.step_started",
                {
                    "request_id": request.request_id,
                    "attempt": attempt_num,
                    "intent": current_req.intent.value,
                },
            )
            current_req = current_req.model_copy(
                update={
                    "options": {
                        **(current_req.options or {}),
                        "_defer_artifact_execution": True,
                    }
                }
            )
            phase_ctx: PhaseContext | None = None
            if request.options.get("_enable_phased_pipeline"):
                limit = max(1, int(getattr(self.engine.config, "local_context_limit", 100_000)))
                p_budget = RouteBudgetProfile(
                    available_input_budget=limit,
                    effective_context_limit=limit,
                    remaining_input_headroom=limit,
                    per_lane_input_budget=limit,
                    headroom_score=1.0,
                    route_profile=getattr(self.engine.config, "route_profile", "standard"),
                )
                p_tel = FabricTelemetrySnapshot(
                    route_profile=getattr(self.engine.config, "route_profile", "standard"),
                )
                p_plan = evaluate_execution_plan(
                    current_req,
                    current_req.execution_policy,
                    {"file_count": len(modified_src_files) + 1},
                    p_tel,
                    p_budget,
                    route_profile=getattr(self.engine.config, "route_profile", "standard"),
                )
                phase_ctx = PhaseContext(
                    request=current_req,
                    policy=current_req.execution_policy,
                    plan=p_plan,
                    budget=p_budget,
                    telemetry=p_tel,
                    router=self.engine.router,
                    workspace_root=work_path,
                    effort_id=eff_id,
                    tg_id=tg_val,
                    black_store=store,
                )
                await self.phase_runner.run_stage(PhaseStage.PHASE_0, phase_ctx)
                await self.phase_runner.run_stage(PhaseStage.PHASE_1, phase_ctx)
                await self.phase_runner.run_stage(PhaseStage.PHASE_2_SIDECAR, phase_ctx)

            last_response = await self.engine.execute(current_req)
            if last_response.error:
                self._emit(
                    "agent.step_completed",
                    {
                        "request_id": request.request_id,
                        "status": "error",
                        "attempt": attempt_num,
                    },
                )
                return AgentLoopResult(
                    status="error",
                    final_response=last_response,
                    remediations=remediations,
                    snapshot_id=snapshot_id,
                    rollback_available=True,
                )

            # Parse and apply structured modifications
            payload = parse_artifact_payload(last_response.content)
            if payload is not None:
                if not self.engine.config.permissions.allow_file_write:
                    log.warn("agent_loop.permission_denied", reason="allow_file_write=False")
                    return AgentLoopResult(
                        status="permission_denied",
                        final_response=last_response,
                        remediations=remediations,
                        snapshot_id=snapshot_id,
                        rollback_available=True,
                    )

                before_map: dict[str, str | None] = {}
                for mod in payload.modifications:
                    target_p = (work_path / mod.file_path).resolve()
                    try:
                        target_p.relative_to(work_path)
                    except ValueError:
                        continue
                    if target_p.is_file():
                        before_map[mod.file_path] = target_p.read_text(
                            encoding="utf-8", errors="replace"
                        )
                    else:
                        before_map[mod.file_path] = None

                results = execute_modifications(payload, str(work_path))
                if any(not r.success for r in results):
                    log.error("agent_loop.artifact_failed", results=[r.__dict__ for r in results])
                else:
                    for mod in payload.modifications:
                        target_p = (work_path / mod.file_path).resolve()
                        after_content = (
                            target_p.read_text(encoding="utf-8", errors="replace")
                            if target_p.is_file()
                            else None
                        )
                        rel_mod = mod.file_path.replace("\\", "/")
                        if is_test_path(rel_mod):
                            modified_test_files.add(rel_mod)
                        else:
                            modified_src_files.add(rel_mod)
                        self.journal.record(
                            path=str(target_p),
                            action=mod.modification_type,
                            before_content=before_map.get(mod.file_path),
                            after_content=after_content,
                        )
                    if phase_ctx is not None:
                        phase_ctx.modified_files = sorted(modified_src_files | modified_test_files)
                        await self.phase_runner.cancel_sidecars(phase_ctx, reason="symbol_mutated")
                        await self.phase_runner.run_stage(PhaseStage.PHASE_3, phase_ctx)
                        await self.phase_runner.run_stage(PhaseStage.PHASE_4, phase_ctx)

            # Detect modified .py files in workspace
            has_modified_py = any(f.endswith(".py") for f in modified_src_files)
            if not has_modified_py and do_preflight:
                if work_path != cwd_resolved:
                    py_sources = [
                        p for p in discover_source_files(work_path) if p.suffix.lower() == ".py"
                    ]
                    if py_sources:
                        has_modified_py = True
                        for p in py_sources:
                            modified_src_files.add(p.relative_to(work_path).as_posix())
                else:
                    curr_mtimes = _snapshot_py_mtimes(work_path)
                    for rel_py, sig in curr_mtimes.items():
                        if baseline_mtimes.get(rel_py) != sig:
                            has_modified_py = True
                            modified_src_files.add(rel_py)

            # Fast path when no verification, locks, preflight targets, or BLACK tracking
            if (
                verification is None
                and lock_manifest is None
                and not (do_preflight and has_modified_py)
                and store is None
            ):
                self._emit(
                    "agent.step_completed",
                    {
                        "request_id": request.request_id,
                        "status": "success",
                        "attempt": attempt_num,
                    },
                )
                return AgentLoopResult(
                    status="success",
                    final_response=last_response,
                    remediations=remediations,
                    snapshot_id=snapshot_id,
                    rollback_available=True,
                )

            # 1. Run shell verification command if provided
            if verification is not None:
                self._emit(
                    "verification.executed",
                    {
                        "command": verification.command,
                        "attempt": attempt_num,
                    },
                )
                verif_result = await self._run_verification(verification)
            else:
                verif_result = VerificationResult(
                    command="black-preflight",
                    exit_code=0,
                    stdout="",
                    stderr="",
                    passed=True,
                    duration_ms=0,
                )

            # 2. Enforce Rule 12/17 test lock manifest if provided
            gate_diagnostics: list[str] = []
            lock_ok = True
            if lock_manifest is not None:
                lock_ok, lock_issues = verify_test_locks(work_path, lock_manifest)
                if not lock_ok:
                    gate_diagnostics.extend(lock_issues)

            # 3. Enforce BLACK AST preflight when enabled and modified .py files exist
            pf_scanned = 0
            if do_preflight and has_modified_py:
                pf_code, pf_issues, pf_scanned = run_preflight(
                    work_path,
                    phase=1,
                    verify_lock_in=lock_manifest if lock_manifest is not None else None,
                    verbose=False,
                )
                pf_blocking = [i for i in pf_issues if not i.startswith("[WARNING]")]
                if pf_code != 0 or pf_blocking:
                    for err in pf_blocking:
                        if err not in gate_diagnostics:
                            gate_diagnostics.append(err)

            if gate_diagnostics:
                diag_block = "\n".join(gate_diagnostics)
                combined_stderr = (
                    f"{verif_result.stderr}\n[BLACK GATE BLOCKED]\n{diag_block}".strip()
                )
                verif_result = VerificationResult(
                    command=verif_result.command,
                    exit_code=verif_result.exit_code if verif_result.exit_code != 0 else 1,
                    stdout=verif_result.stdout,
                    stderr=combined_stderr,
                    passed=False,
                    duration_ms=verif_result.duration_ms,
                )

            self._emit(
                "verification.result",
                {
                    "command": verif_result.command,
                    "passed": verif_result.passed,
                    "returncode": verif_result.exit_code,
                    "attempt": attempt_num,
                },
            )
            diagnosis_text = (
                "Passed"
                if verif_result.passed
                else (
                    f"BLACK gate failed: {'; '.join(gate_diagnostics[:3])}"
                    if gate_diagnostics
                    else "Verification failed"
                )
            )
            step = RemediationStep(
                attempt=attempt_num,
                verification=verif_result,
                diagnosis=diagnosis_text,
            )
            remediations.append(step)

            # 4. Record turn in BlackStore when effort_id and tg_id are provided
            if store is not None and eff_id and tg_val:
                rec_diags = list(gate_diagnostics)
                if not verif_result.passed and not rec_diags:
                    tail_msg = (verif_result.stderr or verif_result.stdout).strip()[-300:]
                    rec_diags.append(
                        f"Verification `{verif_result.command}` "
                        f"exited {verif_result.exit_code}: {tail_msg}"
                    )
                turn_mode = (
                    "remediation"
                    if attempt_num > 1 or lock_manifest is not None
                    else "initial-build"
                )
                er, vr = build_turn_records(
                    effort_id=eff_id,
                    tg_id=tg_val,
                    project_id=project_id,
                    attempt=attempt_num,
                    passed=verif_result.passed,
                    mode=turn_mode,
                    agent_model=last_response.model_used or "",
                    src_files_modified=sorted(modified_src_files),
                    test_files_modified=sorted(modified_test_files),
                    scanned_files=max(1, pf_scanned or len(modified_src_files) or 1),
                    rule17_lock_verified=lock_ok,
                    diagnostic_messages=rec_diags,
                    agent_log=f"AuraCode AgenticExecutionLoop attempt {attempt_num}",
                )
                store.record_turn(
                    eff_id,
                    tg_val,
                    attempt_num,
                    er,
                    validation_result=vr,
                    worktree_path=str(work_path),
                )

            if verif_result.passed:
                enriched_response = self._attach_verification_metadata(
                    last_response, outcome="passed"
                )
                self._emit(
                    "agent.step_completed",
                    {
                        "request_id": request.request_id,
                        "status": "success",
                        "attempt": attempt_num,
                    },
                )
                return AgentLoopResult(
                    status="success",
                    final_response=enriched_response,
                    remediations=remediations,
                    snapshot_id=snapshot_id,
                    rollback_available=True,
                )

            budget_state = RemediationBudget(
                max_attempts=budget_state.max_attempts,
                current_attempt=budget_state.current_attempt + 1,
            )

            if budget_state.current_attempt >= budget_state.max_attempts:
                if store is not None and eff_id and tg_val:
                    store.emit_exception(
                        effort_id=eff_id,
                        tg_id=tg_val,
                        trigger="REMEDIATION_BUDGET_EXHAUSTED_3_ATTEMPTS",
                        conflicting_constraint=(
                            f"Verification failed after {budget_state.current_attempt} attempts: "
                            f"{diagnosis_text[:300]}"
                        ),
                        proposed_alternative=(
                            "Review recorded ExecutionRecord/ValidationResult diagnostics and "
                            "amend Task Group plan or decompose changes."
                        ),
                        justification=(
                            "AgenticExecutionLoop exhausted "
                            f"max_attempts={budget_state.max_attempts} for {tg_val}."
                        ),
                        remediation_attempts_used=min(3, max(0, budget_state.current_attempt)),
                    )
                    store.open_decision_packet(
                        effort_id=eff_id,
                        trigger="REMEDIATION_EXHAUSTED",
                        summary=(
                            f"Remediation exhausted after {budget_state.current_attempt} "
                            f"attempts for {tg_val}."
                        ),
                        options=[
                            {
                                "option_id": "amend_scope",
                                "label": "Propose mid-flight scope amendment",
                                "recommended": True,
                            },
                            {"option_id": "abort", "label": "Abort Task Group"},
                        ],
                        task_group_id=tg_val,
                        context={"diagnosis": diagnosis_text[:300]},
                    )
                enriched_response = self._attach_verification_metadata(
                    last_response, outcome="remediation_exhausted"
                )
                self._emit(
                    "agent.step_completed",
                    {
                        "request_id": request.request_id,
                        "status": "remediation_exhausted",
                        "attempt": budget_state.current_attempt,
                    },
                )
                return AgentLoopResult(
                    status="remediation_exhausted",
                    final_response=enriched_response,
                    remediations=remediations,
                    snapshot_id=snapshot_id,
                    rollback_available=True,
                )

            effective_verif = verification or VerificationCommand(
                command="black-preflight",
                working_directory=str(work_path),
            )
            current_req = self._build_remediation_request(
                original_request=request,
                attempt=budget_state.current_attempt,
                verification=effective_verif,
                result=verif_result,
            )

        self._emit(
            "agent.step_completed",
            {
                "request_id": request.request_id,
                "status": "remediation_exhausted",
                "attempt": budget_state.current_attempt,
            },
        )
        return AgentLoopResult(
            status="remediation_exhausted",
            final_response=last_response,
            remediations=remediations,
            snapshot_id=snapshot_id,
            rollback_available=True,
        )

    async def rollback(self, snapshot_id: str) -> list[str]:
        """Roll back filesystem modifications to the specified snapshot checkpoint."""
        restored = self.journal.rollback_snapshot(snapshot_id)
        self._emit(
            "journal.rollback_executed",
            {"snapshot_id": snapshot_id, "restored_count": len(restored)},
        )
        return restored

    async def _run_verification(self, verif: VerificationCommand) -> VerificationResult:
        """Run verification command in a worker thread."""
        return await asyncio.to_thread(self._execute_command_sync, verif)

    def _execute_command_sync(self, verif: VerificationCommand) -> VerificationResult:
        t0 = time.perf_counter()
        raw_tokens = shlex.split(verif.command, posix=(os.name != "nt"))
        cmd_args = [
            tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'") else tok
            for tok in raw_tokens
        ]
        if not cmd_args:
            return VerificationResult(
                command=verif.command,
                exit_code=2,
                stdout="",
                stderr="Empty verification command",
                passed=False,
                duration_ms=0,
            )

        try:
            proc = subprocess.run(
                cmd_args,
                shell=False,
                stdin=subprocess.DEVNULL,
                cwd=verif.working_directory,
                capture_output=True,
                text=True,
                timeout=verif.timeout_seconds,
            )
            dur_ms = int((time.perf_counter() - t0) * 1000)
            return VerificationResult(
                command=verif.command,
                exit_code=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                passed=(proc.returncode == 0),
                duration_ms=dur_ms,
            )
        except subprocess.TimeoutExpired:
            dur_ms = int((time.perf_counter() - t0) * 1000)
            return VerificationResult(
                command=verif.command,
                exit_code=-1,
                stdout="",
                stderr=f"Command timed out after {verif.timeout_seconds}s",
                passed=False,
                duration_ms=dur_ms,
            )
        except Exception as exc:
            log.debug("agent_loop.verification_command_error", error=str(exc))
            dur_ms = int((time.perf_counter() - t0) * 1000)
            return VerificationResult(
                command=verif.command,
                exit_code=-1,
                stdout="",
                stderr=str(exc),
                passed=False,
                duration_ms=dur_ms,
            )

    def _build_remediation_request(
        self,
        original_request: EngineRequest,
        attempt: int,
        verification: VerificationCommand,
        result: VerificationResult,
    ) -> EngineRequest:
        tail_out = result.stdout[-1500:] if result.stdout else ""
        tail_err = result.stderr[-1500:] if result.stderr else ""
        prompt = (
            f"The previous implementation failed verification command `{verification.command}` "
            f"(exit code: {result.exit_code}).\n"
            f"STDOUT:\n{tail_out}\n"
            f"STDERR:\n{tail_err}\n\n"
            "Diagnose the failure and provide targeted code modifications to fix the errors."
        )
        rem_options = dict(original_request.options or {})
        rem_options["_preserve_journal"] = True
        return EngineRequest(
            request_id=f"{original_request.request_id}_remed_{attempt}",
            intent=RequestIntent.REMEDIATE,
            prompt=prompt,
            context=original_request.context,
            adapter_name=original_request.adapter_name,
            options=rem_options,
            execution_policy=original_request.execution_policy,
        )

    def _attach_verification_metadata(
        self, response: EngineResponse, outcome: str
    ) -> EngineResponse:
        base_meta = response.execution_metadata or ExecutionMetadata()
        new_meta = ExecutionMetadata(
            analyzer_used=base_meta.analyzer_used,
            execution_mode_used=base_meta.execution_mode_used,
            sovereignty_outcome=base_meta.sovereignty_outcome,
            retrieval_summary=base_meta.retrieval_summary,
            trace_id=base_meta.trace_id,
            verification_outcome=outcome,
            degradations=base_meta.degradations,
            backend_warnings=base_meta.backend_warnings,
            routing_context=base_meta.routing_context,
            deterministic_first=(
                base_meta.deterministic_first if base_meta.deterministic_first is not None else True
            ),
            execution_plan=base_meta.execution_plan,
            phase_telemetry=base_meta.phase_telemetry,
        )
        return EngineResponse(
            request_id=response.request_id,
            content=response.content,
            model_used=response.model_used,
            usage=response.usage,
            artifacts=response.artifacts,
            error=response.error,
            execution_metadata=new_meta,
        )


AgentLoop = AgenticExecutionLoop


async def run_agent_loop(
    engine: AuraCodeEngine,
    request: EngineRequest,
    verification: VerificationCommand | None = None,
    budget: RemediationBudget | None = None,
    *,
    effort_id: str | None = None,
    tg_id: str | None = None,
    black_home: Path | None = None,
    enforce_black_preflight: bool = True,
    test_lock_manifest: Path | None = None,
) -> AgentLoopResult:
    """Convenience runner executing AgenticExecutionLoop with BLACK deterministic gates."""
    loop = AgenticExecutionLoop(
        engine,
        effort_id=effort_id,
        tg_id=tg_id,
        black_home=black_home,
        enforce_black_preflight=enforce_black_preflight,
        test_lock_manifest=test_lock_manifest,
    )
    return await loop.run(
        request,
        verification=verification,
        budget=budget,
        effort_id=effort_id,
        tg_id=tg_id,
        black_home=black_home,
        enforce_black_preflight=enforce_black_preflight,
        test_lock_manifest=test_lock_manifest,
    )
