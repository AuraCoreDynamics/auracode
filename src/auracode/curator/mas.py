"""CellSingleton MAS runner for AuraCode Issue-Curator."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from auracode.curator.aggregator import aggregate_issues_to_efforts, run_cross_effort_sweep
from auracode.curator.config import (
    DEFAULT_APP_ID,
    DEFAULT_MAS_ID,
    load_curator_config,
    resolve_curator_storage_root,
)
from auracode.curator.discovery import sync_with_aurasprout
from auracode.curator.poller import poll_all_apps
from auracode.curator.store import CuratorStore
from black_framework.store import BlackStore

logger = logging.getLogger(__name__)


def _ipc_post_json(
    path: str,
    payload: dict[str, Any],
    *,
    ipc_url: str | None = None,
    ipc_token: str | None = None,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    base = (ipc_url or os.environ.get("AURAGRID_LOCAL_URL", "")).strip().rstrip("/")
    if not base:
        return None
    token = (ipc_token or os.environ.get("AURAGRID_IPC_TOKEN", "")).strip()
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["X-AuraGrid-IPC-Token"] = token
    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw.strip() else {}
            return parsed if isinstance(parsed, dict) else None
    except (
        urllib.error.URLError,
        urllib.error.HTTPError,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
    ):
        return None


def run_curator_cycle(
    *,
    storage_root: Path | str | None = None,
    black_home: Path | str | None = None,
    ipc_url: str | None = None,
    ipc_token: str | None = None,
    aurasprout_root: Path | str | None = None,
    providers_by_app: dict[str, Any] | None = None,
    router_fn: Any | None = None,
) -> dict[str, Any]:
    """Execute one full sync -> poll -> aggregate -> vision update -> cross-effort sweep cycle."""
    res = resolve_curator_storage_root(
        app_id=DEFAULT_APP_ID,
        ipc_url=ipc_url,
        ipc_token=ipc_token,
        override_root=storage_root,
    )
    cfg = load_curator_config(res.app_base_path)
    curator_store = CuratorStore(res.app_base_path)
    black_store = BlackStore(black_home)

    sync_res = sync_with_aurasprout(
        curator_store,
        cfg,
        res.app_base_path,
        ipc_url=ipc_url,
        ipc_token=ipc_token,
        aurasprout_root=Path(aurasprout_root) if aurasprout_root else None,
    )
    poll_res = poll_all_apps(
        cfg,
        curator_store,
        black_store,
        providers_by_app=providers_by_app,
    )
    agg_res = aggregate_issues_to_efforts(
        cfg,
        curator_store,
        black_store,
        router_fn=router_fn,
    )
    sweep_res = (
        run_cross_effort_sweep(cfg, curator_store, black_store, router_fn=router_fn)
        if cfg.auto_merge_sweep
        else {"efforts_merged": 0, "merge_groups": []}
    )

    summary = {
        "storage_root": str(res.app_base_path),
        "storage_source": res.source,
        "grid_base_path": str(res.grid_base_path) if res.grid_base_path else None,
        "sync": sync_res,
        "poll": poll_res,
        "aggregate": agg_res,
        "sweep": sweep_res,
    }
    run_id = curator_store.record_run(
        apps_synced=int(sync_res.get("apps_discovered") or 0),
        issues_pulled=int(poll_res.get("issues_pulled") or 0),
        bugs_created=int(poll_res.get("bugs_created") or 0),
        efforts_updated=int(agg_res.get("efforts_created") or 0)
        + int(agg_res.get("efforts_updated") or 0),
        efforts_merged=int(sweep_res.get("efforts_merged") or 0),
        summary=summary,
    )
    summary["run_id"] = run_id
    return summary


class IssueCuratorMas:
    """CellSingleton MAS daemon for continuous issue curation."""

    def __init__(
        self,
        *,
        mas_id: str = DEFAULT_MAS_ID,
        interval_seconds: int = 300,
        storage_root: Path | str | None = None,
        black_home: Path | str | None = None,
        ipc_url: str | None = None,
        ipc_token: str | None = None,
    ) -> None:
        self.mas_id = mas_id
        self.interval_seconds = max(5, int(interval_seconds))
        self.storage_root = storage_root
        self.black_home = black_home
        self.ipc_url = ipc_url
        self.ipc_token = ipc_token
        self._stop_event = threading.Event()
        self._fencing_token: int | None = None

    def _acquire_or_renew_lease(self) -> bool:
        base = (self.ipc_url or os.environ.get("AURAGRID_LOCAL_URL", "")).strip()
        if not base:
            return True  # Standalone local mode
        if self._fencing_token is None:
            resp = _ipc_post_json(
                "/cell/lease/acquire",
                {"masId": self.mas_id, "ttlSeconds": max(60, self.interval_seconds * 2)},
                ipc_url=self.ipc_url,
                ipc_token=self.ipc_token,
            )
            if resp and resp.get("acquired"):
                self._fencing_token = int(resp.get("fencingToken") or 1)
                return True
            return False
        resp = _ipc_post_json(
            "/cell/lease/renew",
            {
                "masId": self.mas_id,
                "fencingToken": self._fencing_token,
                "ttlSeconds": max(60, self.interval_seconds * 2),
            },
            ipc_url=self.ipc_url,
            ipc_token=self.ipc_token,
        )
        return bool(resp and resp.get("renewed", True))

    def _release_lease(self) -> None:
        if self._fencing_token is not None:
            _ipc_post_json(
                "/cell/lease/release",
                {"masId": self.mas_id, "fencingToken": self._fencing_token},
                ipc_url=self.ipc_url,
                ipc_token=self.ipc_token,
            )
            self._fencing_token = None

    def stop(self) -> None:
        self._stop_event.set()

    def run_forever(self) -> None:
        try:
            while not self._stop_event.is_set():
                if self._acquire_or_renew_lease():
                    try:
                        run_curator_cycle(
                            storage_root=self.storage_root,
                            black_home=self.black_home,
                            ipc_url=self.ipc_url,
                            ipc_token=self.ipc_token,
                        )
                    except Exception as exc:
                        logger.exception("IssueCuratorMas cycle failed: %s", exc)
                self._stop_event.wait(self.interval_seconds)
        finally:
            self._release_lease()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AuraCode Issue-Curator MAS")
    parser.add_argument("--once", action="store_true", help="Run a single curation cycle and exit")
    parser.add_argument("--interval", type=int, default=300, help="Polling interval in seconds")
    parser.add_argument("--storage-root", type=Path, default=None, help="Override storage root")
    parser.add_argument("--black-home", type=Path, default=None, help="Override ~/.black home")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    args = parser.parse_args(argv)

    if args.once:
        res = run_curator_cycle(
            storage_root=args.storage_root,
            black_home=args.black_home,
        )
        if args.as_json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"[CURATOR] run={res['run_id']} synced={res['sync']['apps_discovered']} "
                f"pulled={res['poll']['issues_pulled']} bugs={res['poll']['bugs_created']} "
                f"merged={res['sweep']['efforts_merged']}"
            )
        return 0

    mas = IssueCuratorMas(
        interval_seconds=args.interval,
        storage_root=args.storage_root,
        black_home=args.black_home,
    )
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_: mas.stop())
        except (ValueError, OSError):
            pass
    mas.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
