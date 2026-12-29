# BLACK Framework (v1.2.0)

**BLACK** is a product-agnostic, human-AI engineering control plane implemented as a **deterministic Python framework** (`black_framework`) paired with **thin, model-agnostic conversational skills** (`skills/*/SKILL.md`), unified inside **AuraCode v1.2.0**.

Instead of asking language models to remember multi-page prose methodology rules or invent schemas and tracking files ad hoc, deterministic rules, graph algorithms, state transitions, static gates, CI/CD parsers, and persistence live in executable Python modules returning structured `--json` output. Conversational skills act strictly as orchestrating front-ends that call `black <command> --json`, surface phase gates to the human Architect, and translate high-level intent into executable work.

---

## Core Design Principles

1. **Deterministic Core, Conversational Front-End:** Everything reproducible—DAG wave ordering, scoring generation, AST preflight audits, Rule 12/17 test locks, worktree isolation, hybrid DB/disk state, codebase import metrics, and CI/CD triage—runs in `src/black_framework/` (100% Python stdlib).
2. **Human-AI Teaming (In-the-Loop & On-the-Loop):**
   - **Co-Architect (In-the-Loop):** Collaborative planning decisions recorded via `black co-architect`.
   - **Phase Gates (On-the-Loop):** Explicit blocking checkpoints (`black gate`) plus WAL feedback (`black wal`) and non-blocking event streams (`black events`).
3. **Resumable by Progression, Not Transcript Bloat:** `black resume <effort_id> --sync --json` reconstructs compact task-progression capsules from `black.db` and detects out-of-band human edits to `plan.md` / `vision.md`.
4. **Zero-Required-Deps BLACK Engine + Unified AuraCode Fabric:** `src/black_framework/` requires zero external runtime packages, while coexisting seamlessly alongside `src/auracode/` for FMoE model routing, MCP services, and IDE/REPL developer workflows.

---

## Architecture & Module Map

| Layer | Modules (`src/auracode/black/` & `src/auracode/`) | Responsibility |
| :--- | :--- | :--- |
| **Control Plane & State** | `store.py`, `registry.py`, `validators.py` | Hybrid SQLite (`~/.black/black.db`) + markdown/JSON artifact store, schema validation (`schemas/*.schema.json`), `framework_registry.yaml` single-source registry & parity checks |
| **Phase -1 to Phase 0** | `recon.py`, `context_pack.py`, `planner.py`, `taskgroup_linter.py` | AST/workspace seam discovery (`seam_inventory.json`), secret-redacted contract-only handoff pack builder (`black context-pack`), Kahn topological wave computation, automatic `scoring.json` scaffolding, Markdown Task Group & OpenAPI route linting |
| **Execution Isolation** | `worktrees.py` | Per-wave isolated `git worktree` lifecycle (`create`/`verify`/`land`/`cleanup`) and Rule 12/17 SHA-256 test lock verification |
| **Verification & Red-Team** | `preflight_audit.py`, `redteam_harness.py`, `repair_guard.py`, `security_scan.py`, `doctor.py`, `parity.py` | Polyglot AST stub/placeholder/security scanner, fake-pass & transport-mock test audit, patch diff hygiene, cross-cutting dependency & CVE hygiene (`black cve-scan`), workspace health & self-repair (`black doctor`), Code-vs-Docs Capability Catalog and WAL parity verification (`black parity`) |
| **Deployment & Sprout** | `sprout.py`, `skill_sync.py` | Zero-privilege user-space application packaging, distribution, local MAS hosting via AuraSprout (`black sprout`, `black deploy`), and AuraSprout-to-harness skill synchronization (`black sync-skills`) |
| **Phase N+1 & Self-Improvement** | `debt.py`, `feedback.py` | Post-wave AST debt harvester, 10-slot WAL correction capture, bypass/retro mining into improvement proposals (`retro`, `retro-resolve`) |
| **Architecture & Dependency Graph** | `graph.py`, `ui.py` | AST/SBOM codebase graph extraction, Tarjan cycle detection, Kahn topological sort, CPM, forward-modeled grounding & collision check, standalone Cytoscape/Mermaid HTML reports, zero-CDN `black ui` local server & pywebview desktop window |
| **CI/CD & Issue Integrations** | `ci_parser.py`, `diagnostics.py`, `hooks.py`, `integrations.py`, `cicd.py`, `ops_evaluator.py` | `.github/workflows` & `.gitlab-ci.yml` parsing, structured diagnostic codes, blocking `pre-push` git hook, GitHub/GitLab/Atlassian suite + Jenkins/Redmine/Jira adapters, `effort-from-issue`, `ci-ingest` reopen-vs-auto-issue triage, continuous `ops.*` runtime telemetry ingestion, AST anomaly fingerprinting & supervisory triage (`ops-ingest`, `ops-anomalies`, `ops-triage`) |
| **Cross-Project Epics & Testing** | `epic.py`, `e2e.py`, `importer.py`, `discovery.py`, `fmoe_bridge.py`, `cli.py` | Multi-repo Epic orchestration & cross-project DAG compilation (`black epic`), deterministic end-to-end multi-project lifecycle verification & mock agent turn engine (`black test-e2e`), existing repo `.git`/AST/doc import into metadata + `vision.md` + `project_backlog` debt items, HTTP/CLI router skill/MCP/model discovery, deterministic FMoE routing/git/commit/remediation harness bridge (`route-intent`, `git-poller`, `synthesize-commit`, `remediate`), unified 61-command `black` CLI |
| **AuraCode Engine & Models** | `app.py`, `core.py`, `agent_loop.py`, `compactor.py`, `decision_tree.py`, `phase_runner.py`, `p0_graph_compact.py`, `p1_slm_enrich.py`, `p2_sidecar.py`, `p3_preflight_guard.py`, `p4_consolidate_sync.py`, `repo_map.py`, `session.py`, `preferences.py`, `config.py`, `context.py`, `fmoe.py`, `request.py`, `verification.py`, `messages.py`, `errors.py`, `telemetry_config.py`, `logging.py`, `journal.py`, `fleet_manager.py`, `introspection.py`, `resume.py` | AuraCode FMoE orchestration engine, PhaseRunner (Phases 0-4) & dynamic decision tree, signature-first structural compactor, bounded self-healing agent loop, AST repo-map, session/preferences state, transactional file journal, multi-workspace fleet management, and deterministic secret-redacted introspection |
| **AuraCode Adapters, REPL & IDE** | `base.py`, `loader.py`, `adapter.py`, `formatter.py`, `console.py`, `commands.py`, `spyder_bridge.py`, `ide_protocol.py`, `ide_state.py`, `ide_tools.py`, `ide_websocket.py`, `workspace_provider.py` | OpenCode, Claude Code, Copilot, Aider, Codestral, and OpenAI-shim adapters, interactive REPL console (`/profile`, `/decision`, `/trace`), and real-time IDE WebSocket/Spyder bridges |
| **AuraCode Routing, Grid & MCP** | `embedded.py`, `profiles.py`, `intent_map.py`, `artifacts.py`, `auraassist_hook.py`, `auraxlm_hook.py`, `mcp_catalog.py`, `mcp_server.py`, `catalog_registration.py`, `client.py`, `failover.py`, `lifecycle_client.py`, `mas_agent.py`, `grid_mirror.py`, `server.py`, `event_bus.py`, `ui_endpoints.py`, `openai_compat.py`, `models_endpoint.py`, `middleware.py`, `manifest.py`, `packager.py` | AuraRouter FMoE-first routing & strategy presets, AuraXLM hooks, Reverse-MCP server, AuraGrid gRPC delegation & failover, OpenAI-compatible HTTP shim, and `.aurabundle` packaging |
| **AuraCode Issue Curator & Git/CI** | `aggregator.py`, `mas.py`, `mirror_service.py`, `poller.py`, `conflict_resolver.py`, `commit_synthesizer.py`, `parser.py`, `normalization.py`, `protocols.py`, `schemas.py`, `serializer.py`, `signer.py`, `repair.py`, `github.py`, `gitlab.py`, `local_grid.py` | Issue-Curator MAS & effort aggregation, distributed bare Git mirrors, pre-flight poller, AI 3-way conflict resolution, conventional commit synthesis, and sandboxed container CI runner |

---

## Declarative Single Sources of Truth (No Prose Duplication)

- **Registry (`src/auracode/black/framework_registry.yaml`):** Authoritative definitions of the 6-rank precedence hierarchy, 12 Universal Golden Rules, 11 worker profiles (`allowed_write_globs`), 7 Domain Rule Packs (`trigger_tags`, `validation_lens`), and 9 JSON Schemas.
- **JSON Schemas (`src/auracode/black/schemas/`):** `context_pack.v1.schema.json`, `decision-packet.schema.json`, `design-exception-report.schema.json`, `epic.schema.json`, `execution-record.schema.json`, `scope-amendment.schema.json`, `scoring.schema.json`, `taskgroup.schema.json`, `validation-result.schema.json`.
- **Domain Rule Packs (`src/auracode/black/packs/`):** Lazy-loaded only when matching risk tags appear in `scoring.json`:
  - `ui-wire-sync.md`, `distributed-shared-fs.md`, `loopback-and-ipc.md`, `windows-userspace.md`, `python-and-polyglot-packaging.md`, `financial-and-scientific-math.md`, `graph-and-projection.md`.
- **Portable Skills (`skills/`):**
  - `black/SKILL.md` *(Socratic non-engineer entry point)*
  - `black-epic-orchestrator/SKILL.md`
  - `black-orchestrator/SKILL.md`
  - `black-plan-and-score/SKILL.md`
  - `black-preflight-and-redteam/SKILL.md`
  - `black-ci-and-repair/SKILL.md`
  - `black-sync-skills/SKILL.md`

---

## Verification

```bash
# Verify framework integrity & unit suite
black self-test

# Verify code-vs-docs capability catalog and WAL parity
black parity --root . --json

# Run BLACK's own preflight gate
black preflight --root src/black_framework --phase 1
```
