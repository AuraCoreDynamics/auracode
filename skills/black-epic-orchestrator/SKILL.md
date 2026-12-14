---
name: black-epic-orchestrator
description: >-
  High-tier cross-project orchestrator for the BLACK Framework (v1.0).
  Use when coordinating multi-repository efforts across projects, compiling
  cross-project dependency DAGs, enforcing sync barriers, and managing
  multi-repo parity and phase gates.
---

# BLACK Epic Orchestrator (Multi-Project Front-End)

**Rule:** Never coordinate multi-repository efforts through ad-hoc manual sequences. Use `black epic` CLI commands with `--json`, enforce cross-project topological DAG waves and sync barriers, and present high-level decisions to the human Architect.

---

## 1. Epic Lifecycle Commands

| Lifecycle Step | Executable Command | When to Run |
| :--- | :--- | :--- |
| **Create Epic** | `black epic create --slug <slug> --title "<title>" [--lead-project <proj>] [--charter <path>] --json` | Starting a new cross-project initiative |
| **List Epics** | `black epic list [--status PLANNING\|ACTIVE\|COMPLETED] --json` | Overview of all active multi-repo epics |
| **Inspect Epic Details** | `black epic show --epic <id_or_slug> --json` | Reviewing epic charter, lead project, and metadata |
| **Create Child Effort** | `black epic create-effort --epic <id> --project <proj> --title "<title>" [--repo <path>] [--order <int>] [--barrier <tag>] --json` | Initializing and linking a child effort in a target project |
| **Link Existing Effort** | `black epic add-effort --epic <id> --effort <eff_id> --project <proj> [--order <int>] [--barrier <tag>]` | Attaching an existing project effort into an epic |
| **Inject Scope Amendment** | `black epic inject --effort <id> --amendment <amd_id> --json` | Re-weave an approved ScopeAmendmentProposal into unexecuted Task Groups |
| **Cross-Project Status** | `black epic status --epic <id> --json` | Aggregated progress across all member efforts, task groups, and gates |
| **Compile & Export DAG** | `black epic graph --epic <id> [--out <path.mmd>]` | Render cross-project Mermaid dependency DAG with sync barriers |
| **Multi-Repo Parity Scan**| `black epic parity --epic <id> --json` | Verify 0 code-vs-doc disparities across all member project repositories |
| **Epic Phase Gates** | `black epic gate --epic <id> --gate-action create --phase "<phase>" --json` / `black epic gate --epic <id> --gate <gate_id> --reviewer "<name>" --json` | Create or approve epic-level phase gates |

---

## 2. Multi-Project Orchestration Rules

1. **Topological Kahn Wave Scheduling:**
   Child efforts must define dependency orders (`--order <N>`) or explicit dependencies in `manifest.json`. The Epic Orchestrator resolves waves across projects so that upstream interface providers complete before downstream consumers execute.

2. **Sync Barriers:**
   When multiple projects converge at an architectural boundary (e.g. shared IPC, MCP protocol freeze, or common manifest schema), assign a named `--barrier <tag>`. Neither project may proceed to its delivery gate until the sync barrier is released.

3. **Cross-Project Handoffs:**
   Before releasing a sync barrier, compile a formal handoff contract in `~/.black/epics/<slug>/handoffs/handoff_<from>_to_<to>_<date>.json`.

4. **Multi-Repo Delivery Gate:**
   Prior to closing an Epic, execute `black epic parity --epic <id>`. All member repositories must achieve 0 code-vs-doc disparities and pass local test suites.
