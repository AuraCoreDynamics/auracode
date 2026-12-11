"""Click CLI commands for `auracode curator`."""

from __future__ import annotations

import json
from pathlib import Path

import click

from black_framework.store import BlackStore, _slugify

from auracode.curator.aggregator import aggregate_issues_to_efforts, run_cross_effort_sweep
from auracode.curator.config import (
    DEFAULT_APP_ID,
    MonitoredAppConfig,
    load_curator_config,
    resolve_curator_storage_root,
    save_curator_config,
)
from auracode.curator.discovery import infer_repo_provider_and_slug, sync_with_aurasprout
from auracode.curator.mas import IssueCuratorMas, run_curator_cycle
from auracode.curator.poller import poll_all_apps
from auracode.curator.store import CuratorStore


@click.group("curator")
@click.option("--storage-root", type=click.Path(), default=None, help="Override curator storage root")
@click.option("--black-home", type=click.Path(), default=None, help="Override BLACK home directory")
@click.pass_context
def curator(ctx: click.Context, storage_root: str | None, black_home: str | None) -> None:
    """Manage the AuraCode Issue-Curator MAS, AuraSprout sync, and effort aggregation."""
    ctx.ensure_object(dict)
    ctx.obj["curator_storage_root"] = storage_root
    ctx.obj["curator_black_home"] = black_home


def _open_stores(ctx: click.Context) -> tuple[Path, CuratorStore, BlackStore]:
    res = resolve_curator_storage_root(
        app_id=DEFAULT_APP_ID,
        override_root=ctx.obj.get("curator_storage_root"),
    )
    return (
        res.app_base_path,
        CuratorStore(res.app_base_path),
        BlackStore(ctx.obj.get("curator_black_home")),
    )


@curator.command("sync-apps")
@click.option("--json", "as_json", is_flag=True, help="Output JSON")
@click.pass_context
def sync_apps_cmd(ctx: click.Context, as_json: bool) -> None:
    """Sync with AuraSprout (standalone and inside AuraGrid) to discover deployed/deployable apps."""
    root, c_store, _ = _open_stores(ctx)
    cfg = load_curator_config(root)
    res = sync_with_aurasprout(c_store, cfg, root)
    if as_json:
        click.echo(json.dumps(res, indent=2))
    else:
        click.echo(
            f"Synced {res['apps_discovered']} app(s) "
            f"(deployed={res['deployed_count']}, deployable={res['deployable_count']})"
        )


@curator.command("configure-app")
@click.argument("app_id")
@click.option("--repo-url", default="", help="Git repository URL")
@click.option("--repo-slug", default="", help="Provider repo slug (e.g. owner/repo)")
@click.option("--provider", default="", help="Issue provider (github, gitlab, jira, redmine)")
@click.option("--token-env", default="", help="Environment variable holding API token")
@click.option("--source-path", default="", help="Local checkout path for AST code-area mapping")
@click.option("--route", default="", help="AuraRouter route name for aggregation")
@click.option("--role", default="", help="AuraRouter role for aggregation")
@click.option("--enable/--disable", default=True, help="Enable or disable monitoring for this app")
@click.option("--json", "as_json", is_flag=True, help="Output JSON")
@click.pass_context
def configure_app_cmd(
    ctx: click.Context,
    app_id: str,
    repo_url: str,
    repo_slug: str,
    provider: str,
    token_env: str,
    source_path: str,
    route: str,
    role: str,
    enable: bool,
    as_json: bool,
) -> None:
    """Configure an AuraGrid-compatible app for issue monitoring & effort curation."""
    root, _, _ = _open_stores(ctx)
    cfg = load_curator_config(root)
    existing = cfg.apps.get(app_id)
    inferred_prov, inferred_slug = infer_repo_provider_and_slug(repo_url)
    eff_provider = provider or (existing.provider if existing else inferred_prov)
    eff_slug = repo_slug or (existing.repo_slug if existing else inferred_slug)
    eff_token = token_env or (
        existing.token_env
        if existing
        else ("GITLAB_TOKEN" if eff_provider == "gitlab" else "GITHUB_TOKEN")
    )

    app_cfg = MonitoredAppConfig(
        app_id=app_id,
        project_slug=_slugify(app_id),
        repo_slug=eff_slug,
        provider=eff_provider,
        token_env=eff_token,
        repository_url=repo_url or (existing.repository_url if existing else ""),
        source_path=source_path or (existing.source_path if existing else ""),
        enabled=enable,
        aurarouter_route=route or (existing.aurarouter_route if existing else cfg.aurarouter_route),
        aurarouter_role=role or (existing.aurarouter_role if existing else cfg.aurarouter_role),
    )
    cfg.apps[app_id] = app_cfg
    save_curator_config(root, cfg)
    if as_json:
        click.echo(json.dumps(app_cfg.to_dict(), indent=2))
    else:
        click.echo(f"Configured app '{app_id}' ({app_cfg.provider}: {app_cfg.repo_slug})")


@curator.command("list-apps")
@click.option("--json", "as_json", is_flag=True, help="Output JSON")
@click.pass_context
def list_apps_cmd(ctx: click.Context, as_json: bool) -> None:
    """List discovered and configured apps."""
    root, c_store, _ = _open_stores(ctx)
    cfg = load_curator_config(root)
    payload = {
        "storage_root": str(root),
        "discovered_apps": c_store.list_apps(),
        "configured_apps": {k: v.to_dict() for k, v in sorted(cfg.apps.items())},
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo(f"Storage root: {root}")
        click.echo(f"Discovered: {len(payload['discovered_apps'])}, Configured: {len(cfg.apps)}")


@curator.command("poll")
@click.option("--json", "as_json", is_flag=True, help="Output JSON")
@click.pass_context
def poll_cmd(ctx: click.Context, as_json: bool) -> None:
    """Pull remote issues as BLACK bugs and aggregate into non-executed auto- efforts."""
    root, c_store, b_store = _open_stores(ctx)
    cfg = load_curator_config(root)
    poll_res = poll_all_apps(cfg, c_store, b_store)
    agg_res = aggregate_issues_to_efforts(cfg, c_store, b_store)
    payload = {"poll": poll_res, "aggregate": agg_res}
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo(
            f"Polled {poll_res['issues_pulled']} issue(s), "
            f"aggregated {agg_res['issues_aggregated']} into efforts."
        )


@curator.command("sweep")
@click.option("--project", default=None, help="Optional project slug filter")
@click.option("--json", "as_json", is_flag=True, help="Output JSON")
@click.pass_context
def sweep_cmd(ctx: click.Context, project: str | None, as_json: bool) -> None:
    """Run cross-effort merge sweep to consolidate overlapping non-executed efforts into a DAG."""
    root, c_store, b_store = _open_stores(ctx)
    cfg = load_curator_config(root)
    res = run_cross_effort_sweep(cfg, c_store, b_store, project_slug=project)
    if as_json:
        click.echo(json.dumps(res, indent=2))
    else:
        click.echo(f"Merged {res['efforts_merged']} effort(s) across {len(res['merge_groups'])} group(s).")


@curator.command("status")
@click.option("--json", "as_json", is_flag=True, help="Output JSON")
@click.pass_context
def status_cmd(ctx: click.Context, as_json: bool) -> None:
    """Show curator storage location, recent runs, and tracked issues."""
    root, c_store, _ = _open_stores(ctx)
    payload = {
        "storage_root": str(root),
        "apps": c_store.list_apps(),
        "issues_count": len(c_store.list_issues()),
        "recent_runs": c_store.list_runs(limit=10),
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo(
            f"Curator root: {root} | apps={len(payload['apps'])} | "
            f"issues={payload['issues_count']} | runs={len(payload['recent_runs'])}"
        )


@curator.command("run")
@click.option("--once", is_flag=True, help="Run one cycle and exit")
@click.option("--interval", type=int, default=300, help="Daemon polling interval in seconds")
@click.option("--json", "as_json", is_flag=True, help="Output JSON (with --once)")
@click.pass_context
def run_cmd(ctx: click.Context, once: bool, interval: int, as_json: bool) -> None:
    """Run the Issue-Curator MAS (single cycle with --once or continuous CellSingleton daemon)."""
    s_root = ctx.obj.get("curator_storage_root")
    b_home = ctx.obj.get("curator_black_home")
    if once:
        res = run_curator_cycle(storage_root=s_root, black_home=b_home)
        if as_json:
            click.echo(json.dumps(res, indent=2))
        else:
            click.echo(
                f"Run {res['run_id']}: synced={res['sync']['apps_discovered']} "
                f"pulled={res['poll']['issues_pulled']} merged={res['sweep']['efforts_merged']}"
            )
        return
    mas = IssueCuratorMas(interval_seconds=interval, storage_root=s_root, black_home=b_home)
    mas.run_forever()

