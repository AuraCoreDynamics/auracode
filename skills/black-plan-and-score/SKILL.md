---
name: black-plan-and-score
description: >-
  Deterministic Phase -1 reconnaissance, Kahn DAG wave calculation, scoring.json scaffolding,
  pack resolution, plan linting, and Phase 0 contract diffing. Use whenever drafting, scoring,
  or validating a Task Group plan or checking OpenAPI wire drift.
---

# BLACK Plan & Score (Executable Workflow)

Do **not** manually count tests, guess wave ordering, or hand-assemble `scoring.json` rollups. Run these deterministic commands in order:

1. **Phase -1 Seam Reconnaissance (`seam_inventory.json`):**
   ```bash
   black recon --repo "<repo_path>" [--effort "<effort_id>"] --json
   ```

2. **Compile Plan to Deterministic Manifest & Compute Waves:**
   ```bash
   black compile-plan --plan "<plan.md>" --out "<manifest.json>"
   black waves --plan "<plan.md>" --json
   ```

3. **Scaffold & Validate `scoring.json` + Resolve Rule Packs:**
   ```bash
   black scaffold-scoring --plan "<plan.md>" --out "<scoring.json>" --json
   black validate-record --kind scoring --file "<scoring.json>" --json
   black inject-packs --scoring "<scoring.json>" --json
   ```
   Read **only** the Domain Rule Pack files returned by `black inject-packs`.

4. **Pre-Dispatch Linter & Red-Team Gates:**
   ```bash
   black lint-plan --taskgroup "<plan.md>" --scoring "<scoring.json>"
   black redteam "<scoring.json>" --phase pre-dispatch
   ```

5. **Phase 0 Contract Drift Check:**
   ```bash
   black diff-contracts --root "<repo_path>" --openapi "<openapi.json>"
   ```

6. **Deterministic FMoE Intent, Role & Sovereignty Policy Routing:**
   ```bash
   black route-intent --scoring "<scoring.json>" [--tg "<TG_ID>"] [--prompt "<prompt>"] [--sovereignty auto|none|warn|enforce] --json
   ```

7. **Out-of-Band Co-Architect Context Pack (Redacted, Contract-Only):**
   ```bash
   black context-pack --repo "<repo_path>" [--include-glob "*config*.py"] [--include-tests] [--config-file "<path>"] [--cli-probe "<cmd>"] [--format txt|md|json] [--max-kb 80] [--out "<handoff.txt>"] [--json]
   ```
   Exports Drive-safe `.txt`, `.md`, or `.json` packs only (`.yaml`/`.yml` paths are rejected).
