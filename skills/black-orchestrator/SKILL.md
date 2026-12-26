---
name: black-orchestrator
description: >-
  Conversational front-end for the BLACK Staff Engineer Python framework (v1.0).
  Use when starting, resuming, gating, or closing a software engineering effort,
  collaborating in-the-loop as Co-Architect, resolving DesignExceptionReports,
  discovering skills/MCPs via `black discover`, or running framework feedback/retrospectives.
---

# BLACK Orchestrator (Conversational Front-End)

**Rule:** Never perform deterministic work in prose when a `black` CLI command exists. Run the executable command with `--json`, inspect its structured result, and present clear decisions to the human Architect.

---

## 1. Effort Lifecycle Commands (Always Execute, Never Improvise)

| Step | Executable Command | When to Run |
| :--- | :--- | :--- |
| **Discover Ecosystem Tools** | `black discover --json` | Before planning, when `BLACK_DISCOVERY_URL` or `AURAROUTER_URL` is configured |
| **Import Existing Codebase** | `black import-project --repo <path> [--project <slug>] [--endpoint <url>] --json` | Onboarding an existing repo -> generates `project.json`, `vision.md`, and backlogged disparity debt |
| **Work Off Backlog Debt** | `black backlog list --project <slug> --json` / `black backlog start-effort --project <slug> --item <id> --json` | Convert code-vs-doc disparities or harvested debt into tracked efforts |
| **Configure Project SCM/CI/Issues** | `black project configure --project <slug> [--suite github\|gitlab\|atlassian] [--repo-slug owner/repo] [--json]` | Optional suite or piecemeal (`--scm-json`, `--ci-json`, `--issues-json`) setup |
| **Start Effort** | `black init-effort --project <slug> --title "<title>" --repo <path> [--plan plan.md] --json` | Starting a new project/effort in `~/.black` (`black.db` + effort folders) |
| **Start Effort from Issue(s)** | `black effort-from-issue --project <slug> --issue <id> [--issue <id2>] --json` | Seed a new effort directly from remote tracker issue(s) |
| **Ingest Remote CI Failure** | `black ci-ingest --project <slug> --run-id <id> [--decision prompt\|auto\|reopen\|new-issue\|new-effort] --json` | Match CI failure to effort (re-open triage) or auto-create remote issue |
| **Runtime Ops Telemetry Triage** | `black ops-ingest --project <slug> [--policy SUPERVISED\|BOUNDED_AUTONOMOUS] --json` / `black ops-anomalies --json` / `black ops-triage --anomaly <id> --decision promote\|dismiss\|resolve --json` | Fingerprint `ops.*` runtime anomalies onto AST symbols, deduplicate bugs, and promote test-first remediation efforts |
| **Resume Effort** | `black resume <effort_id> --sync --json` | Resuming across sessions/models (loads compact task-progression capsule, never cold transcripts) |
| **Sync Effort & Worktrees** | `black sync --effort <id> --json` | Force-synchronize effort metadata and worktree tracking state |
| **Co-Architect Decision** | `black co-architect --effort <id> --topic "<topic>" --decision "<decision>" --rationale "..." --json` | Every settled in-the-loop design choice |
| **Propose Scope Amendment** | `black co-architect propose --effort <id> --title "<title>" --workstreams-json '[...]' --json` | Propose a mid-flight scope amendment for unexecuted Task Groups |
| **Decision Packets** | `black decision-packet list [--effort <id>] [--status OPEN] --json` / `black decision-packet resolve --packet <id> --option <opt> --json` | List or resolve structured Co-Architect DecisionPackets |
| **FMoE Intent & Sovereignty Route** | `black route-intent [--scoring scoring.json] [--tg <TG>] [--prompt "..."] [--sovereignty auto\|none\|warn\|enforce] --json` | Deterministically map Task Group complexity/security/sovereignty into AuraRouter role & retry budget |
| **Verify & Record Agent Turn** | `black verify-turn --effort <id> --tg <TG> --attempt <N> --json` *(or `black record-turn --er er.json`)* | After each worker turn (synthesizes compliant ER/VR deterministically) |
| **Bounded Remediation Check** | `black remediate --effort <id> --tg <TG> --repo <path> --cmd "<verify_cmd>" --attempt <N> --max-attempts 3 --json` | Execute bounded self-healing verification gate + auto-emit DER on exhaustion |
| **Export Context Pack** | `black context-pack --repo <path> [--include-glob <glob>] [--include-tests] [--config-file <path>] [--cli-probe "<cmd>"] [--format txt\|md\|json] [--max-kb 80] [--out <path>] [--json]` | Build secret-redacted, signature-only handoff pack (`.txt`/`.md`/`.json`; `.yaml`/`.yml` rejected) |
| **Wave Handoff** | `black handoff --effort <id> --wave <W> --summary "..." --artifact "..." --json` | After a wave merges cleanly |
| **Phase Gate (On-the-Loop)** | `black gate open --effort <id> --phase <label> --item "..." --json` / `black gate approve --gate-id <id> --json` | At phase transitions requiring human sign-off |
| **Back-Pressure Exception** | `black exception emit --effort <id> --tg <TG> --trigger <T> --constraint "..." --alternative "..." --justification "..." --json` | On architectural conflicts or after 3 failed remediation attempts |
| **Status / GUI Feed** | `black status [--project <slug>] --json` / `black events --since <seq> --json` | Checking effort state or streaming progress |
| **Architecture Graph & SBOM** | `black graph [--project <slug>] [--root <path>] [--html <out.html>] [--format summary\|mermaid\|cytoscape\|json]` | Query system topology, detect cycle/grounding collisions, export interactive canvas |
| **Workbench Dashboard** | `auracode ui [--port 8765]` / `black ui [--project <slug>] [--root <path>] [--desktop] [--port 8765]` | Launch Unified AuraCode \| BLACK Supervisory Oversight Workbench or native pywebview window |

---

## 2. Phase N+1 Closure & Self-Improvement Back-Pressure

1. **Harvest Debt Deterministically:**
   `black debt-harvest --repo <path> --effort <effort_id> --json`
2. **Capture Manual Friction / Feedback (WAL):**
   `black wal add --category <false-positive|missing-gate|pack-gap|model-fitness|workflow-friction> --effort <effort_id> --target "<file_or_rule>" --note "..." --json`
3. **Mine Automatic Cross-Effort Signals:**
   `black retro [--effort <effort_id>] --write-proposals --json`
   Present proposals to the human; after resolution, record `black retro-resolve --proposal-id <id> --status ACCEPTED|DISMISSED --json` and `black wal reconcile --wal-id <id> --resolution "..." --json`.

---

## 3. Companion Skills

- `black-plan-and-score`: `recon`, `context-pack`, `compile-plan`, `waves`, `scaffold-scoring`, `inject-packs`, `route-intent`, `lint-plan`, `diff-contracts`, `redteam --phase pre-dispatch`.
- `black-preflight-and-redteam`: `worktree create/verify/merge`, `lock-tests`, `verify-lock`, `preflight`, `remediate`, `parity`, `self-test`, `test-e2e`, `validate-record`, `verify-turn`, `record-turn`, `redteam --phase post-delivery`.
- `black-ci-and-repair`: `ci-plan`, `install-hooks`, `repair-check`, `git-poller`, `synthesize-commit`, `ops-ingest`, `ops-anomalies`, `ops-triage`, `doctor`, `deploy`, `sprout`.
