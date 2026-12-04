---
name: black-ci-and-repair
description: >-
  Deterministic local CI workflow parsing, blocking pre-push hooks, remote SCM/CI/issue-tracker
  integration (GitHub, GitLab, Atlassian/Jira, Jenkins, Redmine), effort entry from issues or CI
  failures (including human re-open triage vs. auto-issue creation), and repair guardrails.
---

# BLACK CI/CD Integration & Repair Guard (Executable Workflow)

Never hand-construct remote API calls or manually parse CI logs. Execute these commands with `--json` and present triage choices clearly to the human Architect:

---

## 1. Configure Remote Project Integrations (`project.json`)

Supports **aggregate suites** (`github`, `gitlab`, `atlassian`) or **piecemeal overrides** (e.g., GitHub SCM + Jenkins CI + Redmine issues). Never store raw tokens on disk—reference env var names (`--token-env`).

```bash
# Aggregate suite
black project configure --project <slug> --suite github --repo-slug owner/repo --token-env GITHUB_TOKEN --json

# Piecemeal mixed setup
black project configure --project <slug> \
  --scm-json '{"provider":"github","repo":"owner/repo","token_env":"GITHUB_TOKEN"}' \
  --ci-json '{"provider":"jenkins","base_url":"https://ci.example","job":"main","user_env":"JENKINS_USER","token_env":"JENKINS_TOKEN"}' \
  --issues-json '{"provider":"redmine","base_url":"https://issues.example","project_key":"app","token_env":"REDMINE_API_KEY"}' \
  --json
```

---

## 2. Effort Entry Points & CI Failure Re-Open Triage

1. **Start Effort from Remote Issue(s):**
   ```bash
   black effort-from-issue --project <slug> --issue <id> [--issue <id2>] --json
   ```
2. **Ingest Remote CI Failure:**
   ```bash
   black ci-ingest --project <slug> --run-id <run_id> [--branch <br>] [--commit <sha>] --json
   ```
   - If a completed/pushed effort matches and `--decision prompt` (default): creates a `PENDING_HUMAN` triage. Ask the human whether to **re-open the existing effort** or **file a new issue**, then run:
     ```bash
     black ci-triage <triage_id> --decision reopen|new-issue|new-effort|dismiss --json
     ```
   - If no effort matches (noticed later) or human does not decide before expiry (`black ci-triage-expire --max-age-hours 24 --json`): BLACK **automatically creates a remote issue** (idempotent per `run_id`) so the dev can run `black effort-from-issue` later.
3. **Post Status / Closure Summary Back to Linked Issues:**
   ```bash
   black ci-notify --effort <effort_id> [--message "..."] --json
   ```

---

## 3. Local CI Parity, Pre-Push Hooks & Repair Guardrails

```bash
black ci-plan --root "<repo_path>" --json
black cve-scan --root "<repo_path>" [--offline] [--require-ci-scan] --json
black install-hooks --root "<repo_path>"
black repair-check --root "<repo_path>" --fix
black repair-check --diff-file "<patch.diff>"
black git-poller --repo "<repo_path>" [--no-preflight] --json
black synthesize-commit --repo "<repo_path>" [--all] --json
```

---

## 4. Continuous Runtime Telemetry (`ops.*`) & Supervisory Bug Triage

Ingest canonical `ops.logs.error`, `ops.lifecycle.crash`, `ops.perf.anomaly`, and `ops.audit.security` payloads identically from Tier-2 IPC (`AURAGRID_LOCAL_URL`) or `.sprout/events/events.sqlite`:

```bash
black ops-ingest --project <slug> [--repo <path>] [--ipc-url <url>] [--sprout-db <db>] [--events-file <events.jsonl>] [--policy SUPERVISED|BOUNDED_AUTONOMOUS] --json
black ops-anomalies [--project <slug>] [--status PENDING_HUMAN|PROMOTED|AUTO_REMEDIATING] --json
black ops-triage --anomaly <anomaly_id> --decision promote|dismiss|resolve [--reviewer <name>] --json
```

---

## 5. Workspace Health, Self-Repair & AuraSprout Deployment

```bash
# Verify environment and auto-repair workspace health
black doctor --root "<repo_path>" [--repair]

# AuraSprout zero-privilege application deployment & packaging
black deploy [--package] [--install] [--editable]
black sprout status
```
