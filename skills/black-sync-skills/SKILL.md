---
name: black-sync-skills
description: >-
  Deterministic AuraSprout-to-harness skill synchronization. Looks up AuraSprout
  registered applications, resolves their declared skills, and syncs them into
  the active workspace and discovered IDE/agentic harnesses (Antigravity, Claude,
  Gemini CLI, Codex, Cursor).
---

# BLACK Skill Sync (Executable Workflow)

Never manually copy skill folders by hand. Execute `black sync-skills --json` (or `python -m black_framework.skill_sync --json`) to deterministically resolve AuraSprout-registered app skills and update the active workspace and discovered IDEs.

## Sync All Registered App Skills

```bash
black sync-skills --json
```

## Filter by App, Target, or Mode

- **Single app:** `black sync-skills --app aurasprout --json`
- **Workspace only (e.g., `.agents/skills` for Antigravity):** `black sync-skills --target workspace --json`
- **User-home IDEs only (`~/.gemini/antigravity/skills`, `~/.claude/skills`, etc.):** `black sync-skills --target user --json`
- **Preview without writing:** `black sync-skills --dry-run --json`
- **Mode:** `--mode copy` (default; required by Antigravity `.agents/skills`), `--mode junction`, or `--mode auto`.
