---
name: black-preflight-and-redteam
description: >-
  Execute isolated git worktree sandboxes, Rule 12/17 test locking, AST preflight checks,
  schema validation of ExecutionRecord/ValidationResult files, and post-delivery Red-Team audits.
  Use before dispatching workers, after every worker turn, and before merging waves.
---

# BLACK Worktrees, Preflight & Red-Team (Executable Workflow)

Enforce separation of duties via executable gates rather than prompt reminders:

1. **Provision Isolated Worktree + Snapshot Rule 12/17 Test Locks:**
   ```bash
   black worktree create --repo "<repo_path>" --effort "<effort_id>" --tg "<TG_ID>" --json
   ```
   *(Or lock standalone via `black lock-tests --root "<repo_path>" --out "<lock.json>"`.)*

2. **Inject Only Tag-Matched Domain Rule Packs:**
   ```bash
   black inject-packs --scoring "<scoring.json>" --json
   ```

3. **Post-Turn Verification (Lock Integrity + Write-Mask + AST Preflight):**
   ```bash
   black worktree verify --effort "<effort_id>" --tg "<TG_ID>" [--allowed-write-globs "src/**"] --json
   # Or standalone lock & preflight:
   black verify-lock --root "<repo_path>" --lock "<lock.json>"
   black preflight --root "<repo_path>" --phase 1 --remediation-mode --verify-lock "<lock.json>"
   # Verify code-vs-docs capability catalog and WAL parity:
   black parity --root "<repo_path>" --json
   # Self-test framework integrity:
   black self-test
   # Deterministic end-to-end multi-project lifecycle verification with mock agents:
   black test-e2e --json
   ```

4. **Synthesize & Persist Turn Records & Bounded Remediation (Deterministic-First):**
   ```bash
   # Preferred deterministic turn synthesis (no manual JSON authoring needed):
   black verify-turn --effort "<effort_id>" --tg "<TG_ID>" --attempt <N> --json

   # Bounded remediation gate (verifies command + locks + preflight, records ER/VR, emits DER on exhaustion):
   black remediate --effort "<effort_id>" --tg "<TG_ID>" --repo "<repo_path>" --cmd "<verify_cmd>" --attempt <N> --max-attempts 3 --json

   # Or manual record-turn when using pre-authored JSON files:
   black validate-record --kind er --file "<er.json>" --json
   black record-turn --effort "<effort_id>" --tg "<TG_ID>" --attempt <N> --wave <W> --er "<er.json>" [--vr "<vr.json>"] --json
   ```

5. **Merge Passing Worktree & Run Post-Delivery Red-Team:**
   ```bash
   black worktree merge --repo "<repo_path>" --effort "<effort_id>" --tg "<TG_ID>" --json
   black redteam "<scoring.json>" --phase post-delivery --root "<repo_path>" --min-assertions 3
   ```
