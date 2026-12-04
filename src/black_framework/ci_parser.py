"""CI workflow discovery and parsing for GitHub Actions and GitLab CI."""

from __future__ import annotations

import itertools
import re
import subprocess
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any


class UnsupportedActionError(Exception):
    """Raised when a workflow uses an unapproved action (fail-closed policy)."""


_SECRET_PATTERN = re.compile(r"\$\{\{\s*secrets\.[a-zA-Z0-9_-]+\s*\}\}", re.IGNORECASE)
_EXPRESSION_PATTERN = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")

_EXCLUDED_WORKFLOW_PATTERNS = {
    "release",
    "publish",
    "deploy",
    "labeler",
    "stale",
    "greetings",
    "dependabot",
}

_SUPPORTED_ACTIONS = {
    "actions/checkout",
    "actions/setup-python",
    "actions/setup-dotnet",
    "actions/upload-artifact",
    "actions/download-artifact",
    "actions/cache",
    "aquasecurity/trivy-action",
    "pypa/gh-action-pip-audit",
    "github/codeql-action",
    "ossf/scorecard-action",
}


@dataclass(frozen=True)
class CiStep:
    """Atomic build or test step parsed from a CI workflow."""

    name: str
    run: str
    shell: str = "bash"
    timeout_sec: int = 300
    if_expr: str | None = None
    continue_on_error: bool = False
    working_directory: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CiJobDefinition:
    """Expanded CI job definition ready for local verification planning."""

    name: str
    runs_on: str
    steps: list[CiStep] = field(default_factory=list)
    environment: dict[str, str] = field(default_factory=dict)
    matrix: dict[str, list[Any]] = field(default_factory=dict)
    needs: list[str] = field(default_factory=list)
    requires_secrets: bool = False
    job_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "runs_on": self.runs_on,
            "steps": [s.to_dict() for s in self.steps],
            "environment": dict(self.environment),
            "matrix": dict(self.matrix),
            "needs": list(self.needs),
            "requires_secrets": self.requires_secrets,
            "job_key": self.job_key,
        }


def _require_yaml():
    try:
        import yaml  # type: ignore[import-untyped]

        return yaml
    except ImportError as exc:
        raise RuntimeError(
            "PyYAML is required for CI workflow parsing. "
            "Install with: pip install 'black-framework[ci]'"
        ) from exc


def _sanitize_secrets(val: str) -> tuple[str, bool]:
    has_secret = bool(_SECRET_PATTERN.search(val))
    sanitized = _SECRET_PATTERN.sub("[SECRET_REDACTED]", val)
    return sanitized, has_secret


def _evaluate_expressions(text: str, context: dict[str, dict[str, Any]]) -> str:
    def replacer(match: re.Match[str]) -> str:
        expr = match.group(1).strip()
        parts = expr.split(".", 1)
        if len(parts) == 2:
            ctx_name, ctx_key = parts[0].strip(), parts[1].strip()
            if ctx_name in context and ctx_key in context[ctx_name]:
                return str(context[ctx_name][ctx_key])

        if expr == "always()":
            return "true"
        if expr in ("success()", "failure()", "cancelled()"):
            return expr

        return match.group(0)

    return _EXPRESSION_PATTERN.sub(replacer, text)


class WorkflowParser:
    """Parses .github/workflows/*.yml files into concrete CiJobDefinition objects."""

    def is_test_or_build_workflow(self, workflow_name: str, doc: dict[str, Any]) -> bool:
        """Return True for push/PR build/test workflows; exclude release/publish/deploy."""
        lower_name = workflow_name.lower()
        for pat in _EXCLUDED_WORKFLOW_PATTERNS:
            if pat in lower_name:
                return False

        triggers = doc.get("on")
        if triggers is None:
            triggers = doc.get(True)

        if triggers is None:
            return False

        if isinstance(triggers, list):
            triggers_set = set(triggers)
        elif isinstance(triggers, dict):
            triggers_set = set(triggers.keys())
        elif isinstance(triggers, str):
            triggers_set = {triggers}
        else:
            triggers_set = set()

        return bool(triggers_set.intersection({"push", "pull_request"}))

    def parse_file(self, workflow_path: Path | str) -> list[CiJobDefinition]:
        """Parse a single GitHub Actions workflow file into expanded jobs."""
        yaml = _require_yaml()
        path = Path(workflow_path)
        if not path.is_file():
            return []

        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, AttributeError):
            return []

        if not isinstance(doc, dict) or not self.is_test_or_build_workflow(path.stem, doc):
            return []

        global_requires_secrets = False
        global_env: dict[str, str] = {}
        raw_global_env = doc.get("env") or {}
        if isinstance(raw_global_env, dict):
            for k, v in raw_global_env.items():
                if isinstance(v, str | int | bool):
                    sanitized, had_sec = _sanitize_secrets(str(v))
                    if had_sec:
                        global_requires_secrets = True
                    global_env[str(k)] = sanitized

        jobs_dict = doc.get("jobs", {})
        if not isinstance(jobs_dict, dict):
            return []

        job_defs: list[CiJobDefinition] = []
        for job_id, job_data in jobs_dict.items():
            if not isinstance(job_data, dict):
                continue

            runs_on = str(job_data.get("runs-on", "ubuntu-latest"))
            job_name = str(job_data.get("name", job_id))
            needs = job_data.get("needs", [])
            if isinstance(needs, str):
                needs = [needs]

            job_requires_secrets = global_requires_secrets
            job_env = dict(global_env)
            if isinstance(job_data.get("env"), dict):
                for k, v in job_data["env"].items():
                    if isinstance(v, str | int | bool):
                        sanitized, had_sec = _sanitize_secrets(str(v))
                        if had_sec:
                            job_requires_secrets = True
                        job_env[str(k)] = sanitized

            matrix_config: dict[str, list[Any]] = {}
            matrix_includes: list[dict[str, Any]] = []
            matrix_excludes: list[dict[str, Any]] = []
            strategy = job_data.get("strategy")
            if isinstance(strategy, dict) and isinstance(strategy.get("matrix"), dict):
                for m_key, m_val in strategy["matrix"].items():
                    if m_key == "include" and isinstance(m_val, list):
                        matrix_includes = m_val
                    elif m_key == "exclude" and isinstance(m_val, list):
                        matrix_excludes = m_val
                    elif isinstance(m_val, list):
                        matrix_config[str(m_key)] = m_val

            raw_steps = job_data.get("steps", [])
            base_job = CiJobDefinition(
                name=job_name,
                runs_on=runs_on,
                steps=[],
                environment=job_env,
                matrix=matrix_config,
                needs=list(needs),
                requires_secrets=job_requires_secrets,
                job_key=f"{path.stem}:{job_id}",
            )

            for expanded_job in self.expand_matrix_with_includes(
                base_job, matrix_config, matrix_includes, matrix_excludes
            ):
                job_steps: list[CiStep] = []
                eval_context = {
                    "matrix": {k.lower(): v for k, v in expanded_job.environment.items()},
                    "env": expanded_job.environment,
                    "github": {
                        "workspace": ".",
                        "ref": "refs/heads/main",
                        "sha": "HEAD",
                    },
                }
                step_requires_secrets = False

                for idx, raw_step in enumerate(raw_steps):
                    if not isinstance(raw_step, dict):
                        continue

                    step_name = str(raw_step.get("name", f"Step {idx + 1}"))
                    run_cmd = raw_step.get("run")
                    uses_action = raw_step.get("uses")
                    step_if = raw_step.get("if")
                    continue_on_error = bool(raw_step.get("continue-on-error", False))
                    working_dir = raw_step.get("working-directory")
                    eval_step_name = _evaluate_expressions(step_name, eval_context)

                    if run_cmd:
                        eval_run = _evaluate_expressions(str(run_cmd).strip(), eval_context)
                        sanitized_run, had_sec = _sanitize_secrets(eval_run)
                        if had_sec:
                            step_requires_secrets = True
                        job_steps.append(
                            CiStep(
                                name=eval_step_name,
                                run=sanitized_run,
                                shell=str(raw_step.get("shell", "bash")),
                                continue_on_error=continue_on_error,
                                working_directory=working_dir,
                                if_expr=step_if,
                                id=raw_step.get("id"),
                            )
                        )
                    elif uses_action:
                        action_str = str(uses_action).strip()
                        action_base = action_str.split("@")[0].lower()
                        if action_base not in _SUPPORTED_ACTIONS:
                            raise UnsupportedActionError(
                                f"Unsupported action '{action_str}' in step '{step_name}'."
                            )
                        job_steps.append(
                            CiStep(
                                name=eval_step_name,
                                run=f"echo '[action:{action_base}]'",
                                shell="bash",
                                continue_on_error=continue_on_error,
                            )
                        )

                job_defs.append(
                    replace(
                        expanded_job,
                        steps=job_steps,
                        requires_secrets=expanded_job.requires_secrets or step_requires_secrets,
                    )
                )

        return job_defs

    def expand_matrix_with_includes(
        self,
        base_job: CiJobDefinition,
        matrix_config: dict[str, list[Any]],
        includes: list[dict[str, Any]],
        excludes: list[dict[str, Any]],
    ) -> list[CiJobDefinition]:
        """Expand matrix variables with include/exclude rules."""
        if not matrix_config and not includes:
            return [base_job]

        keys = list(matrix_config.keys())
        value_lists = [matrix_config[k] for k in keys]
        combinations: list[dict[str, Any]] = []
        if keys:
            for comb in itertools.product(*value_lists):
                combinations.append(dict(zip(keys, comb, strict=False)))
        else:
            combinations.append({})

        filtered: list[dict[str, Any]] = []
        for comb in combinations:
            if any(all(comb.get(k) == v for k, v in exc.items()) for exc in excludes):
                continue
            filtered.append(comb)

        for inc in includes:
            matched = False
            for comb in filtered:
                if all(comb.get(k) == v for k, v in inc.items() if k in comb):
                    comb.update(inc)
                    matched = True
            if not matched:
                filtered.append(dict(inc))

        results: list[CiJobDefinition] = []
        for comb in filtered:
            suffix_parts = [f"{k}={v}" for k, v in comb.items()]
            expanded_name = (
                f"{base_job.name} ({', '.join(suffix_parts)})" if suffix_parts else base_job.name
            )
            new_env = dict(base_job.environment)
            for k, v in comb.items():
                new_env[k.upper().replace("-", "_")] = str(v)
                new_env[k] = str(v)

            results.append(
                CiJobDefinition(
                    name=expanded_name,
                    runs_on=base_job.runs_on,
                    steps=[],
                    environment=new_env,
                    matrix={},
                    needs=base_job.needs,
                    requires_secrets=base_job.requires_secrets,
                    job_key=f"{base_job.job_key}:{','.join(suffix_parts)}",
                )
            )
        return results

    def discover_workflows(self, repo_path: Path | str) -> list[Path]:
        """Discover .github/workflows/*.yml and *.yaml files in repo root."""
        root = self.discover_repo_root(repo_path)
        workflows_dir = root / ".github" / "workflows"
        if not workflows_dir.is_dir():
            return []
        files: list[Path] = []
        for ext in ("*.yml", "*.yaml"):
            files.extend(workflows_dir.glob(ext))
        return sorted(files)

    @staticmethod
    def discover_repo_root(start_path: Path | str) -> Path:
        """Resolve git repository root (supports worktrees)."""
        try:
            res = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=str(start_path),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                return Path(res.stdout.strip())
        except (subprocess.SubprocessError, OSError):
            pass

        p = Path(start_path).resolve()
        while p != p.parent:
            if (p / ".git").exists():
                return p
            p = p.parent
        return Path(start_path).resolve()


class GitLabCiParser:
    """Parses .gitlab-ci.yml configurations into CiJobDefinition objects."""

    def detect(self, repo_path: str | Path) -> bool:
        return (Path(repo_path) / ".gitlab-ci.yml").is_file()

    def parse_workflows(self, repo_path: str | Path) -> list[CiJobDefinition]:
        yaml = _require_yaml()
        ci_file = Path(repo_path) / ".gitlab-ci.yml"
        if not ci_file.is_file():
            return []

        try:
            data = yaml.safe_load(ci_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, AttributeError):
            return []

        if not isinstance(data, dict):
            return []

        job_defs: list[CiJobDefinition] = []
        global_image = str(data.get("image", "ubuntu-latest"))
        for key, val in data.items():
            if key in ("stages", "variables", "default", "include") or key.startswith("."):
                continue
            if isinstance(val, dict) and "script" in val:
                raw_scripts = val["script"]
                if isinstance(raw_scripts, str):
                    script_lines = [raw_scripts]
                elif isinstance(raw_scripts, list):
                    script_lines = [str(line) for line in raw_scripts]
                else:
                    script_lines = []

                steps = [
                    CiStep(name=f"{key}-step-{idx + 1}", run=line, shell="bash")
                    for idx, line in enumerate(script_lines)
                ]
                job_defs.append(
                    CiJobDefinition(
                        name=key,
                        runs_on=str(val.get("image", global_image)),
                        steps=steps,
                        job_key=f"gitlab:{key}",
                    )
                )
        return job_defs


def discover_ci_jobs(repo_path: Path | str) -> list[CiJobDefinition]:
    """Discover and parse all CI jobs (GitHub Actions + GitLab CI) for a repo."""
    repo = Path(repo_path).resolve()
    jobs: list[CiJobDefinition] = []
    gh = WorkflowParser()
    for wf in gh.discover_workflows(repo):
        jobs.extend(gh.parse_file(wf))

    gl = GitLabCiParser()
    if gl.detect(repo):
        jobs.extend(gl.parse_workflows(repo))
    return jobs
