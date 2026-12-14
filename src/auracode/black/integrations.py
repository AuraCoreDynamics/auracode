"""Pluggable SCM, CI/CD, and Issue Tracker integration providers (suite & piecemeal)."""

from __future__ import annotations

import base64
import io
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


class IntegrationConfigError(RuntimeError):
    """Raised when a required integration provider or credential env var is not configured."""


class IntegrationTransportError(RuntimeError):
    """Raised when a remote SCM, CI, or issue tracker API call fails."""


class IssueStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    RESOLVED = "resolved"
    IN_PROGRESS = "in_progress"


class CiRunStatus(StrEnum):
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class RemoteIssue:
    """Normalized issue/ticket fetched from or created in an issue tracker."""

    issue_id: str
    title: str
    description: str
    url: str = ""
    status: IssueStatus | str = IssueStatus.OPEN
    labels: list[str] = field(default_factory=list)
    provider: str = ""


@dataclass(frozen=True)
class CiRunInfo:
    """Normalized CI run/pipeline/build record and raw console log."""

    run_id: str
    status: CiRunStatus | str
    conclusion: str
    branch: str = ""
    commit_sha: str = ""
    url: str = ""
    logs: str = ""
    provider: str = ""


@runtime_checkable
class IssueTrackerProvider(Protocol):
    """Protocol for remote issue/ticket tracking integrations."""

    @property
    def provider_name(self) -> str: ...

    def fetch_issue(self, issue_id: str) -> RemoteIssue: ...

    def list_issues(
        self, state: str = "open", since: str | None = None, limit: int = 50
    ) -> list[RemoteIssue]: ...

    def create_issue(
        self, title: str, body: str, labels: list[str] | None = None
    ) -> RemoteIssue: ...

    def comment_issue(self, issue_id: str, body: str) -> dict[str, Any]: ...


@runtime_checkable
class CiProvider(Protocol):
    """Protocol for remote CI/CD run status and log retrieval."""

    @property
    def provider_name(self) -> str: ...

    def fetch_run(self, run_id: str) -> CiRunInfo: ...


@runtime_checkable
class ScmProvider(Protocol):
    """Protocol for source control metadata (commit/branch/PR context)."""

    @property
    def provider_name(self) -> str: ...

    def fetch_commit(self, ref: str) -> dict[str, Any]: ...


_SUITE_DEFAULTS: dict[str, dict[str, dict[str, str]]] = {
    "github": {
        "scm": {
            "provider": "github",
            "base_url": "https://api.github.com",
            "token_env": "GITHUB_TOKEN",
        },
        "ci": {
            "provider": "github_actions",
            "base_url": "https://api.github.com",
            "token_env": "GITHUB_TOKEN",
        },
        "issues": {
            "provider": "github_issues",
            "base_url": "https://api.github.com",
            "token_env": "GITHUB_TOKEN",
        },
    },
    "gitlab": {
        "scm": {
            "provider": "gitlab",
            "base_url": "https://gitlab.com/api/v4",
            "token_env": "GITLAB_TOKEN",
        },
        "ci": {
            "provider": "gitlab_ci",
            "base_url": "https://gitlab.com/api/v4",
            "token_env": "GITLAB_TOKEN",
        },
        "issues": {
            "provider": "gitlab_issues",
            "base_url": "https://gitlab.com/api/v4",
            "token_env": "GITLAB_TOKEN",
        },
    },
    "atlassian": {
        "scm": {
            "provider": "bitbucket",
            "base_url": "https://api.bitbucket.org",
            "token_env": "BITBUCKET_TOKEN",
        },
        "ci": {
            "provider": "bitbucket_pipelines",
            "base_url": "https://api.bitbucket.org",
            "token_env": "BITBUCKET_TOKEN",
        },
        "issues": {
            "provider": "jira",
            "base_url": "",
            "token_env": "JIRA_API_TOKEN",
            "user_env": "JIRA_USER",
        },
    },
}


def resolve_project_integrations(raw_cfg: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Expand suite + piecemeal overrides into normalized {scm, ci, issues} configuration."""
    cfg = dict(raw_cfg or {})
    suite_name = str(cfg.get("suite", "")).strip().lower()
    resolved: dict[str, dict[str, Any]] = {"scm": {}, "ci": {}, "issues": {}}

    if suite_name:
        if suite_name not in _SUITE_DEFAULTS:
            raise IntegrationConfigError(
                f"Unknown integration suite '{suite_name}'. Supported: {sorted(_SUITE_DEFAULTS)}"
            )
        shared = {
            k: v
            for k, v in cfg.items()
            if k in ("repo", "base_url", "token_env", "user_env", "project_key", "job") and v
        }
        for sub_key, defaults in _SUITE_DEFAULTS[suite_name].items():
            merged = dict(defaults)
            merged.update(shared)
            resolved[sub_key] = merged

    for sub_key in ("scm", "ci", "issues"):
        override = cfg.get(sub_key)
        if isinstance(override, dict) and override:
            merged = dict(resolved[sub_key])
            merged.update({k: v for k, v in override.items() if v is not None and v != ""})
            resolved[sub_key] = merged

    return resolved


def _resolve_token(cfg: dict[str, Any], *, required: bool = False) -> str | None:
    env_name = str(cfg.get("token_env", "")).strip()
    if not env_name:
        if required:
            raise IntegrationConfigError("Missing 'token_env' in provider configuration.")
        return None
    token = os.environ.get(env_name, "").strip()
    if required and not token:
        raise IntegrationConfigError(f"Credential environment variable '{env_name}' is not set.")
    return token or None


def _request_bytes(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> bytes:
    req_headers = {"User-Agent": "black-framework/2.4", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data_bytes = None
    if json_body is not None:
        data_bytes = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        raise IntegrationTransportError(
            f"HTTP {exc.code} calling {method} {url}: {detail}"
        ) from exc
    except Exception as exc:
        raise IntegrationTransportError(f"Failed calling {method} {url}: {exc}") from exc


def _request_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> Any:
    raw = _request_bytes(url, method=method, headers=headers, json_body=json_body, timeout=timeout)
    return json.loads(raw.decode("utf-8"))


class GitHubProvider:
    """GitHub REST API provider covering Issues, Actions CI, and SCM commits."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.base_url = str(cfg.get("base_url") or "https://api.github.com").rstrip("/")
        self.repo = str(cfg.get("repo") or "").strip()
        if not self.repo:
            raise IntegrationConfigError("GitHub provider requires 'repo' (owner/name).")
        self.cfg = cfg

    @property
    def provider_name(self) -> str:
        return "github"

    def _headers(self) -> dict[str, str]:
        hdrs = {"Accept": "application/vnd.github+json"}
        token = _resolve_token(self.cfg, required=False)
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        return hdrs

    def fetch_issue(self, issue_id: str) -> RemoteIssue:
        data = _request_json(
            f"{self.base_url}/repos/{self.repo}/issues/{urllib.parse.quote(str(issue_id))}",
            headers=self._headers(),
        )
        labels = [str(lb.get("name", "")) for lb in data.get("labels", []) if isinstance(lb, dict)]
        return RemoteIssue(
            issue_id=str(data.get("number", issue_id)),
            title=str(data.get("title", "")),
            description=str(data.get("body") or ""),
            url=str(data.get("html_url") or ""),
            status=str(data.get("state") or "open"),
            labels=labels,
            provider="github",
        )

    def list_issues(
        self, state: str = "open", since: str | None = None, limit: int = 50
    ) -> list[RemoteIssue]:
        params: dict[str, str] = {
            "state": state,
            "per_page": str(max(1, min(int(limit), 100))),
            "sort": "updated",
            "direction": "desc",
        }
        if since:
            params["since"] = since
        qs = urllib.parse.urlencode(params)
        data = _request_json(
            f"{self.base_url}/repos/{self.repo}/issues?{qs}",
            headers=self._headers(),
        )
        items = data if isinstance(data, list) else []
        results: list[RemoteIssue] = []
        for item in items:
            if not isinstance(item, dict) or "pull_request" in item:
                continue
            labels = [
                str(lb.get("name", "")) for lb in item.get("labels", []) if isinstance(lb, dict)
            ]
            results.append(
                RemoteIssue(
                    issue_id=str(item.get("number", "")),
                    title=str(item.get("title", "")),
                    description=str(item.get("body") or ""),
                    url=str(item.get("html_url") or ""),
                    status=str(item.get("state") or state),
                    labels=labels,
                    provider="github",
                )
            )
            if len(results) >= limit:
                break
        return results

    def create_issue(self, title: str, body: str, labels: list[str] | None = None) -> RemoteIssue:
        payload: dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = list(labels)
        data = _request_json(
            f"{self.base_url}/repos/{self.repo}/issues",
            method="POST",
            headers=self._headers(),
            json_body=payload,
        )
        return RemoteIssue(
            issue_id=str(data.get("number", data.get("id", ""))),
            title=str(data.get("title", title)),
            description=str(data.get("body") or body),
            url=str(data.get("html_url") or ""),
            status=str(data.get("state") or "open"),
            labels=list(labels or []),
            provider="github",
        )

    def comment_issue(self, issue_id: str, body: str) -> dict[str, Any]:
        return _request_json(
            f"{self.base_url}/repos/{self.repo}/issues/{urllib.parse.quote(str(issue_id))}/comments",
            method="POST",
            headers=self._headers(),
            json_body={"body": body},
        )

    def fetch_run(self, run_id: str) -> CiRunInfo:
        run_data = _request_json(
            f"{self.base_url}/repos/{self.repo}/actions/runs/{urllib.parse.quote(str(run_id))}",
            headers=self._headers(),
        )
        logs_text = ""
        try:
            raw_logs = _request_bytes(
                f"{self.base_url}/repos/{self.repo}/actions/runs/{urllib.parse.quote(str(run_id))}/logs",
                headers=self._headers(),
            )
            if raw_logs[:2] == b"PK":
                chunks: list[str] = []
                with zipfile.ZipFile(io.BytesIO(raw_logs)) as zf:
                    for info in zf.infolist():
                        if info.is_dir() or ".." in info.filename:
                            continue
                        chunks.append(zf.read(info).decode("utf-8", errors="replace"))
                logs_text = "\n".join(chunks)
            else:
                logs_text = raw_logs.decode("utf-8", errors="replace")
        except IntegrationTransportError:
            logs_text = ""

        return CiRunInfo(
            run_id=str(run_data.get("id", run_id)),
            status=str(run_data.get("status", "completed")),
            conclusion=str(run_data.get("conclusion") or "failure"),
            branch=str(run_data.get("head_branch") or ""),
            commit_sha=str(run_data.get("head_sha") or ""),
            url=str(run_data.get("html_url") or ""),
            logs=logs_text,
            provider="github_actions",
        )

    def fetch_commit(self, ref: str) -> dict[str, Any]:
        return _request_json(
            f"{self.base_url}/repos/{self.repo}/commits/{urllib.parse.quote(ref)}",
            headers=self._headers(),
        )


class GitLabProvider:
    """GitLab REST API v4 provider covering Issues, Pipelines, and SCM commits."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.base_url = str(cfg.get("base_url") or "https://gitlab.com/api/v4").rstrip("/")
        self.repo = str(cfg.get("repo") or "").strip()
        if not self.repo:
            raise IntegrationConfigError("GitLab provider requires 'repo' (group/project).")
        self.project_enc = urllib.parse.quote(self.repo, safe="")
        self.cfg = cfg

    @property
    def provider_name(self) -> str:
        return "gitlab"

    def _headers(self) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        token = _resolve_token(self.cfg, required=False)
        if token:
            hdrs["PRIVATE-TOKEN"] = token
        return hdrs

    def fetch_issue(self, issue_id: str) -> RemoteIssue:
        data = _request_json(
            f"{self.base_url}/projects/{self.project_enc}/issues/{urllib.parse.quote(str(issue_id))}",
            headers=self._headers(),
        )
        return RemoteIssue(
            issue_id=str(data.get("iid", issue_id)),
            title=str(data.get("title", "")),
            description=str(data.get("description") or ""),
            url=str(data.get("web_url") or ""),
            status=str(data.get("state") or "opened"),
            labels=[str(x) for x in data.get("labels", [])],
            provider="gitlab",
        )

    def list_issues(
        self, state: str = "open", since: str | None = None, limit: int = 50
    ) -> list[RemoteIssue]:
        gl_state = "opened" if state == "open" else state
        params: dict[str, str] = {
            "state": gl_state,
            "per_page": str(max(1, min(int(limit), 100))),
            "order_by": "updated_at",
            "sort": "desc",
        }
        if since:
            params["updated_after"] = since
        qs = urllib.parse.urlencode(params)
        data = _request_json(
            f"{self.base_url}/projects/{self.project_enc}/issues?{qs}",
            headers=self._headers(),
        )
        items = data if isinstance(data, list) else []
        results: list[RemoteIssue] = []
        for item in items[:limit]:
            if not isinstance(item, dict):
                continue
            results.append(
                RemoteIssue(
                    issue_id=str(item.get("iid", item.get("id", ""))),
                    title=str(item.get("title", "")),
                    description=str(item.get("description") or ""),
                    url=str(item.get("web_url") or ""),
                    status=str(item.get("state") or gl_state),
                    labels=[str(x) for x in item.get("labels", [])],
                    provider="gitlab",
                )
            )
        return results

    def create_issue(self, title: str, body: str, labels: list[str] | None = None) -> RemoteIssue:
        payload: dict[str, Any] = {"title": title, "description": body}
        if labels:
            payload["labels"] = ",".join(labels)
        data = _request_json(
            f"{self.base_url}/projects/{self.project_enc}/issues",
            method="POST",
            headers=self._headers(),
            json_body=payload,
        )
        return RemoteIssue(
            issue_id=str(data.get("iid", data.get("id", ""))),
            title=str(data.get("title", title)),
            description=str(data.get("description") or body),
            url=str(data.get("web_url") or ""),
            status=str(data.get("state") or "opened"),
            labels=list(labels or []),
            provider="gitlab",
        )

    def comment_issue(self, issue_id: str, body: str) -> dict[str, Any]:
        return _request_json(
            f"{self.base_url}/projects/{self.project_enc}/issues/{urllib.parse.quote(str(issue_id))}/notes",
            method="POST",
            headers=self._headers(),
            json_body={"body": body},
        )

    def fetch_run(self, run_id: str) -> CiRunInfo:
        pipe = _request_json(
            f"{self.base_url}/projects/{self.project_enc}/pipelines/{urllib.parse.quote(str(run_id))}",
            headers=self._headers(),
        )
        logs_chunks: list[str] = []
        try:
            jobs = _request_json(
                f"{self.base_url}/projects/{self.project_enc}/pipelines/{urllib.parse.quote(str(run_id))}/jobs",
                headers=self._headers(),
            )
            if isinstance(jobs, list):
                for j in jobs:
                    if str(j.get("status", "")).lower() == "failed" and j.get("id") is not None:
                        raw = _request_bytes(
                            f"{self.base_url}/projects/{self.project_enc}/jobs/{j['id']}/trace",
                            headers=self._headers(),
                        )
                        logs_chunks.append(raw.decode("utf-8", errors="replace"))
        except IntegrationTransportError:
            pass

        return CiRunInfo(
            run_id=str(pipe.get("id", run_id)),
            status="completed",
            conclusion=str(pipe.get("status") or "failed"),
            branch=str(pipe.get("ref") or ""),
            commit_sha=str(pipe.get("sha") or ""),
            url=str(pipe.get("web_url") or ""),
            logs="\n".join(logs_chunks),
            provider="gitlab_ci",
        )

    def fetch_commit(self, ref: str) -> dict[str, Any]:
        return _request_json(
            f"{self.base_url}/projects/{self.project_enc}/repository/commits/{urllib.parse.quote(ref)}",
            headers=self._headers(),
        )


class JiraIssueProvider:
    """Atlassian Jira REST API v3 issue tracker provider."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.base_url = str(cfg.get("base_url") or "").rstrip("/")
        if not self.base_url:
            raise IntegrationConfigError("Jira provider requires 'base_url'.")
        self.project_key = str(cfg.get("project_key") or "").strip()
        self.cfg = cfg

    @property
    def provider_name(self) -> str:
        return "jira"

    def _headers(self) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        token = _resolve_token(self.cfg, required=False)
        user_env = str(self.cfg.get("user_env", "")).strip()
        user = os.environ.get(user_env, "").strip() if user_env else ""
        if user and token:
            b64 = base64.b64encode(f"{user}:{token}".encode()).decode("ascii")
            hdrs["Authorization"] = f"Basic {b64}"
        elif token:
            hdrs["Authorization"] = f"Bearer {token}"
        return hdrs

    def fetch_issue(self, issue_id: str) -> RemoteIssue:
        data = _request_json(
            f"{self.base_url}/rest/api/3/issue/{urllib.parse.quote(str(issue_id))}",
            headers=self._headers(),
        )
        fields = data.get("fields", {})
        desc = fields.get("description") or ""
        if isinstance(desc, dict):
            desc = json.dumps(desc)
        status = (fields.get("status") or {}).get("name", "open")
        return RemoteIssue(
            issue_id=str(data.get("key", issue_id)),
            title=str(fields.get("summary", "")),
            description=str(desc),
            url=f"{self.base_url}/browse/{data.get('key', issue_id)}",
            status=str(status),
            labels=[str(x) for x in fields.get("labels", [])],
            provider="jira",
        )

    def list_issues(
        self, state: str = "open", since: str | None = None, limit: int = 50
    ) -> list[RemoteIssue]:
        clauses: list[str] = []
        if self.project_key:
            clauses.append(f'project = "{self.project_key}"')
        if state == "open":
            clauses.append("statusCategory != Done")
        if since:
            clauses.append(f'updated >= "{since[:10]}"')
        jql = (
            " AND ".join(clauses) + " ORDER BY updated DESC" if clauses else "ORDER BY updated DESC"
        )
        qs = urllib.parse.urlencode({"jql": jql, "maxResults": str(max(1, min(int(limit), 100)))})
        data = _request_json(
            f"{self.base_url}/rest/api/3/search?{qs}",
            headers=self._headers(),
        )
        results: list[RemoteIssue] = []
        for item in data.get("issues", [])[:limit]:
            if not isinstance(item, dict):
                continue
            fields = item.get("fields", {})
            desc = fields.get("description") or ""
            if isinstance(desc, dict):
                desc = json.dumps(desc)
            st = (fields.get("status") or {}).get("name", "open")
            key = str(item.get("key", ""))
            results.append(
                RemoteIssue(
                    issue_id=key,
                    title=str(fields.get("summary", "")),
                    description=str(desc),
                    url=f"{self.base_url}/browse/{key}",
                    status=str(st),
                    labels=[str(x) for x in fields.get("labels", [])],
                    provider="jira",
                )
            )
        return results

    def create_issue(self, title: str, body: str, labels: list[str] | None = None) -> RemoteIssue:
        if not self.project_key:
            raise IntegrationConfigError("Jira create_issue requires 'project_key'.")
        payload = {
            "fields": {
                "project": {"key": self.project_key},
                "summary": title,
                "description": body,
                "issuetype": {"name": str(self.cfg.get("issue_type") or "Bug")},
                "labels": list(labels or []),
            }
        }
        data = _request_json(
            f"{self.base_url}/rest/api/3/issue",
            method="POST",
            headers=self._headers(),
            json_body=payload,
        )
        key = str(data.get("key", data.get("id", "")))
        return RemoteIssue(
            issue_id=key,
            title=title,
            description=body,
            url=f"{self.base_url}/browse/{key}",
            status="open",
            labels=list(labels or []),
            provider="jira",
        )

    def comment_issue(self, issue_id: str, body: str) -> dict[str, Any]:
        return _request_json(
            f"{self.base_url}/rest/api/3/issue/{urllib.parse.quote(str(issue_id))}/comment",
            method="POST",
            headers=self._headers(),
            json_body={"body": body},
        )


class BitbucketProvider:
    """Atlassian Bitbucket Cloud / Pipelines REST API provider."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.base_url = str(cfg.get("base_url") or "https://api.bitbucket.org").rstrip("/")
        self.repo = str(cfg.get("repo") or "").strip()
        if not self.repo:
            raise IntegrationConfigError("Bitbucket provider requires 'repo' (workspace/slug).")
        self.cfg = cfg

    @property
    def provider_name(self) -> str:
        return "bitbucket"

    def _headers(self) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        token = _resolve_token(self.cfg, required=False)
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        return hdrs

    def fetch_run(self, run_id: str) -> CiRunInfo:
        pipe = _request_json(
            f"{self.base_url}/2.0/repositories/{self.repo}/pipelines/{urllib.parse.quote(str(run_id))}",
            headers=self._headers(),
        )
        target = pipe.get("target") or {}
        commit = target.get("commit") or {}
        state = pipe.get("state") or {}
        result = state.get("result") or {}
        return CiRunInfo(
            run_id=str(pipe.get("uuid", run_id)),
            status=str(state.get("name", "COMPLETED")).lower(),
            conclusion=str(result.get("name", "FAILED")).lower(),
            branch=str(target.get("ref_name") or ""),
            commit_sha=str(commit.get("hash") or ""),
            url=str(((pipe.get("links") or {}).get("html") or {}).get("href") or ""),
            logs=str(pipe.get("logs") or ""),
            provider="bitbucket_pipelines",
        )

    def fetch_commit(self, ref: str) -> dict[str, Any]:
        return _request_json(
            f"{self.base_url}/2.0/repositories/{self.repo}/commit/{urllib.parse.quote(ref)}",
            headers=self._headers(),
        )


class JenkinsCiProvider:
    """Jenkins CI REST API provider for piecemeal CI integration."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.base_url = str(cfg.get("base_url") or "").rstrip("/")
        self.job = str(cfg.get("job") or "").strip()
        if not self.base_url or not self.job:
            raise IntegrationConfigError("Jenkins provider requires 'base_url' and 'job'.")
        self.cfg = cfg

    @property
    def provider_name(self) -> str:
        return "jenkins"

    def _headers(self) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        token = _resolve_token(self.cfg, required=False)
        user_env = str(self.cfg.get("user_env", "")).strip()
        user = os.environ.get(user_env, "").strip() if user_env else ""
        if user and token:
            b64 = base64.b64encode(f"{user}:{token}".encode()).decode("ascii")
            hdrs["Authorization"] = f"Basic {b64}"
        elif token:
            hdrs["Authorization"] = f"Bearer {token}"
        return hdrs

    def fetch_run(self, run_id: str) -> CiRunInfo:
        job_path = "/job/".join(urllib.parse.quote(seg) for seg in self.job.split("/") if seg)
        meta = _request_json(
            f"{self.base_url}/job/{job_path}/{urllib.parse.quote(str(run_id))}/api/json",
            headers=self._headers(),
        )
        console = _request_bytes(
            f"{self.base_url}/job/{job_path}/{urllib.parse.quote(str(run_id))}/consoleText",
            headers=self._headers(),
        ).decode("utf-8", errors="replace")

        commit_sha = ""
        branch = ""
        for action in meta.get("actions", []):
            if isinstance(action, dict) and "lastBuiltRevision" in action:
                rev = action["lastBuiltRevision"]
                commit_sha = str(rev.get("SHA1") or "")
                branches = rev.get("branch") or []
                if branches and isinstance(branches[0], dict):
                    branch = str(branches[0].get("name") or "")

        return CiRunInfo(
            run_id=str(meta.get("id", run_id)),
            status="in_progress" if meta.get("building") else "completed",
            conclusion=str(meta.get("result") or "FAILURE").lower(),
            branch=branch,
            commit_sha=commit_sha,
            url=str(meta.get("url") or ""),
            logs=console,
            provider="jenkins",
        )


class RedmineIssueProvider:
    """Redmine REST API provider for piecemeal issue tracking."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.base_url = str(cfg.get("base_url") or "").rstrip("/")
        if not self.base_url:
            raise IntegrationConfigError("Redmine provider requires 'base_url'.")
        self.project_key = str(cfg.get("project_key") or "").strip()
        self.cfg = cfg

    @property
    def provider_name(self) -> str:
        return "redmine"

    def _headers(self) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        token = _resolve_token(self.cfg, required=False)
        if token:
            hdrs["X-Redmine-API-Key"] = token
        return hdrs

    def fetch_issue(self, issue_id: str) -> RemoteIssue:
        data = _request_json(
            f"{self.base_url}/issues/{urllib.parse.quote(str(issue_id))}.json",
            headers=self._headers(),
        )
        issue = data.get("issue", data)
        return RemoteIssue(
            issue_id=str(issue.get("id", issue_id)),
            title=str(issue.get("subject", "")),
            description=str(issue.get("description") or ""),
            url=f"{self.base_url}/issues/{issue.get('id', issue_id)}",
            status=str((issue.get("status") or {}).get("name", "open")),
            labels=[],
            provider="redmine",
        )

    def list_issues(
        self, state: str = "open", since: str | None = None, limit: int = 50
    ) -> list[RemoteIssue]:
        params: dict[str, str] = {
            "status_id": "open" if state == "open" else "*",
            "limit": str(max(1, min(int(limit), 100))),
            "sort": "updated_on:desc",
        }
        if self.project_key:
            params["project_id"] = self.project_key
        qs = urllib.parse.urlencode(params)
        data = _request_json(
            f"{self.base_url}/issues.json?{qs}",
            headers=self._headers(),
        )
        results: list[RemoteIssue] = []
        for issue in data.get("issues", [])[:limit]:
            if not isinstance(issue, dict):
                continue
            iid = str(issue.get("id", ""))
            results.append(
                RemoteIssue(
                    issue_id=iid,
                    title=str(issue.get("subject", "")),
                    description=str(issue.get("description") or ""),
                    url=f"{self.base_url}/issues/{iid}",
                    status=str((issue.get("status") or {}).get("name", "open")),
                    labels=[],
                    provider="redmine",
                )
            )
        return results

    def create_issue(self, title: str, body: str, labels: list[str] | None = None) -> RemoteIssue:
        if not self.project_key:
            raise IntegrationConfigError("Redmine create_issue requires 'project_key'.")
        payload = {
            "issue": {
                "project_id": self.project_key,
                "subject": title,
                "description": body,
            }
        }
        data = _request_json(
            f"{self.base_url}/issues.json",
            method="POST",
            headers=self._headers(),
            json_body=payload,
        )
        issue = data.get("issue", data)
        iid = str(issue.get("id", ""))
        return RemoteIssue(
            issue_id=iid,
            title=str(issue.get("subject", title)),
            description=str(issue.get("description") or body),
            url=f"{self.base_url}/issues/{iid}",
            status="open",
            labels=list(labels or []),
            provider="redmine",
        )

    def comment_issue(self, issue_id: str, body: str) -> dict[str, Any]:
        return _request_json(
            f"{self.base_url}/issues/{urllib.parse.quote(str(issue_id))}.json",
            method="PUT",
            headers=self._headers(),
            json_body={"issue": {"notes": body}},
        )


def build_issue_provider(integrations: dict[str, Any]) -> IssueTrackerProvider:
    """Instantiate the configured IssueTrackerProvider from project integrations."""
    resolved = resolve_project_integrations(integrations)
    cfg = resolved.get("issues", {})
    provider = str(cfg.get("provider", "")).strip().lower()
    if not provider:
        raise IntegrationConfigError("No issue tracker provider configured for project.")
    if provider in ("github", "github_issues"):
        return GitHubProvider(cfg)
    if provider in ("gitlab", "gitlab_issues"):
        return GitLabProvider(cfg)
    if provider == "jira":
        return JiraIssueProvider(cfg)
    if provider == "redmine":
        return RedmineIssueProvider(cfg)
    raise IntegrationConfigError(f"Unsupported issue tracker provider: '{provider}'")


def build_ci_provider(integrations: dict[str, Any]) -> CiProvider:
    """Instantiate the configured CiProvider from project integrations."""
    resolved = resolve_project_integrations(integrations)
    cfg = resolved.get("ci", {})
    provider = str(cfg.get("provider", "")).strip().lower()
    if not provider:
        raise IntegrationConfigError("No CI provider configured for project.")
    if provider in ("github", "github_actions"):
        return GitHubProvider(cfg)
    if provider in ("gitlab", "gitlab_ci"):
        return GitLabProvider(cfg)
    if provider in ("bitbucket", "bitbucket_pipelines"):
        return BitbucketProvider(cfg)
    if provider == "jenkins":
        return JenkinsCiProvider(cfg)
    raise IntegrationConfigError(f"Unsupported CI provider: '{provider}'")


def build_scm_provider(integrations: dict[str, Any]) -> ScmProvider:
    """Instantiate the configured ScmProvider from project integrations."""
    resolved = resolve_project_integrations(integrations)
    cfg = resolved.get("scm", {})
    provider = str(cfg.get("provider", "")).strip().lower()
    if not provider:
        raise IntegrationConfigError("No SCM provider configured for project.")
    if provider == "github":
        return GitHubProvider(cfg)
    if provider == "gitlab":
        return GitLabProvider(cfg)
    if provider == "bitbucket":
        return BitbucketProvider(cfg)
    raise IntegrationConfigError(f"Unsupported SCM provider: '{provider}'")
