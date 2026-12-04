"""Blocking git pre-push hook installation, dispatch, and bypass audit trail."""

from __future__ import annotations

import json
import os
import platform
import shutil
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from black_framework.preflight_audit import run_preflight
from black_framework.store import resolve_black_home

ZERO_SHA = "0000000000000000000000000000000000000000"


def get_hooks_dir(repo_path: str | Path = ".") -> Path:
    """Discover git hooks directory respecting core.hooksPath and git worktrees."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            p = Path(res.stdout.strip())
            return p if p.is_absolute() else (Path(repo_path) / p).resolve()
    except (subprocess.SubprocessError, OSError):
        pass
    return Path(repo_path).resolve() / ".git" / "hooks"


def verify_hook_installed(repo_path: str | Path = ".") -> bool:
    """Return True if BLACK pre-push hook is installed in git hooks dir."""
    hooks_dir = get_hooks_dir(repo_path)
    hook_file = hooks_dir / "pre-push"
    if not hook_file.is_file():
        return False
    try:
        content = hook_file.read_text(encoding="utf-8", errors="ignore")
        return "hook-dispatch" in content
    except OSError:
        return False


def log_bypass_event(
    repo_path: str | Path,
    commit_sha: str,
    ref: str = "",
    reason: str = "environment_variable",
    black_home: Path | str | None = None,
) -> Path:
    """Append a structured JSONL bypass audit record to ~/.black/audit/bypass.jsonl."""
    home = resolve_black_home(black_home)
    audit_file = home / "audit" / "bypass.jsonl"
    audit_file.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": datetime.now(UTC).isoformat(),
        "user": os.environ.get("USER") or os.environ.get("USERNAME") or "unknown",
        "hostname": platform.node(),
        "repo": str(Path(repo_path).resolve()),
        "ref": ref,
        "sha": commit_sha,
        "reason": reason,
    }
    with audit_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return audit_file


def find_shell() -> str | None:
    """Locate a POSIX shell executable for chaining local pre-push hooks."""
    if sys.platform == "win32":
        for candidate in (
            r"C:\Program Files\Git\bin\sh.exe",
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files (x86)\Git\bin\sh.exe",
        ):
            if Path(candidate).is_file():
                return candidate
        return shutil.which("sh")
    return shutil.which("sh") or shutil.which("bash")


def dispatch_pre_push(
    stdin_content: str,
    remote_name: str = "",
    remote_url: str = "",
    repo_path: str | Path = ".",
    black_home: Path | str | None = None,
) -> int:
    """Run BLACK preflight verification before git push and chain pre-push.local."""
    repo = Path(repo_path).resolve()
    lines = [line.strip() for line in stdin_content.splitlines() if line.strip()]

    if os.environ.get("BLACK_CI_BYPASS") == "1":
        for line in lines:
            parts = line.split()
            if len(parts) >= 2:
                log_bypass_event(
                    repo,
                    commit_sha=parts[1],
                    ref=parts[0],
                    reason="BLACK_CI_BYPASS=1",
                    black_home=black_home,
                )
        sys.stderr.write("[WARN] BLACK: Pre-push verification gate BYPASSED (BLACK_CI_BYPASS=1).\n")
        return 0

    shas_to_verify: list[tuple[str, str]] = []
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[1] != ZERO_SHA:
            shas_to_verify.append((parts[0], parts[1]))

    if shas_to_verify or not lines:
        code, issues, count = run_preflight(repo, phase=1)
        if code != 0:
            sys.stderr.write(
                f"\n[FAIL] BLACK pre-push gate blocked push ({len(issues)} issues across {count} files):\n"
            )
            for issue in issues[:20]:
                sys.stderr.write(f"  - {issue}\n")
            return 1
        sys.stderr.write(f"[OK] BLACK pre-push preflight PASSED ({count} files).\n")

    hooks_dir = get_hooks_dir(repo)
    local_hook = hooks_dir / "pre-push.local"
    if local_hook.is_file():
        sh_bin = find_shell()
        try:
            target_path = local_hook.relative_to(repo).as_posix()
        except ValueError:
            target_path = local_hook.as_posix()

        args = [sh_bin, target_path] if sh_bin else [str(local_hook)]
        if remote_name:
            args.append(remote_name)
        if remote_url:
            args.append(remote_url)
        try:
            proc = subprocess.run(
                args,
                input=stdin_content,
                text=True,
                timeout=300,
                check=False,
                cwd=str(repo),
            )
            return proc.returncode
        except OSError as exc:
            sys.stderr.write(f"[WARN] Could not execute local pre-push hook {local_hook}: {exc}\n")
            return 0

    return 0


def install_pre_push_hook(repo_path: str | Path = ".") -> Path:
    """Install a blocking BLACK pre-push verification hook into a git repository."""
    repo = Path(repo_path).resolve()
    hooks_dir = get_hooks_dir(repo)
    hooks_dir.mkdir(parents=True, exist_ok=True)

    hook_file = hooks_dir / "pre-push"
    if hook_file.exists():
        existing_content = hook_file.read_text(encoding="utf-8", errors="ignore")
        if "BLACK Framework" not in existing_content:
            local_backup = hooks_dir / "pre-push.local"
            idx = 1
            while local_backup.exists():
                local_backup = hooks_dir / f"pre-push.local.{idx}"
                idx += 1
            local_backup.write_text(existing_content, encoding="utf-8")
            try:
                local_backup.chmod(
                    local_backup.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
                )
            except OSError:
                pass

    python_bin = Path(sys.executable).as_posix()
    hook_script = (
        "#!/bin/sh\n"
        "# BLACK Framework Pre-Push Verification Gate\n"
        f'exec "{python_bin}" -m black_framework.cli hook-dispatch "$@"\n'
    )
    hook_file.write_bytes(hook_script.replace("\r\n", "\n").encode("utf-8"))

    try:
        hook_file.chmod(hook_file.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass

    return hook_file
