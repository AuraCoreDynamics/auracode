"""Tests for project import (direct code + git + router intent) and backlog debt workflow."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parent.parent / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from black_framework.cli import main
from black_framework.importer import import_project
from black_framework.store import BlackStore


def _create_sample_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "config", "user.email", "dev@example.com"],
        cwd=repo,
        capture_output=True,
        timeout=15,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Dev"],
        cwd=repo,
        capture_output=True,
        timeout=15,
        check=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/acme/widget-engine.git"],
        cwd=repo,
        capture_output=True,
        timeout=15,
        check=True,
    )
    (repo / "pyproject.toml").write_text(
        """[project]
name = "widget-engine"
version = "0.4.0"
description = "Widget processing engine"
dependencies = ["pydantic>=2.0"]

[project.scripts]
widget-cli = "widget_engine.cli:main"
widget-missing = "widget_engine.missing:run"
""",
        encoding="utf-8",
    )
    (repo / "README.md").write_text(
        """# Widget Engine

Processes widgets cleanly. See `src/widget_engine/ghost_module.py` for streaming details.
""",
        encoding="utf-8",
    )
    pkg = repo / "src" / "widget_engine"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cli.py").write_text(
        "def main() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (pkg / "processor.py").write_text(
        "def process_batch(items: list[str]) -> bool:\n    return True\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, timeout=15, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: initial widget engine"],
        cwd=repo,
        capture_output=True,
        timeout=15,
        check=True,
    )


def test_import_project_offline_direct_disparities_and_backlog_workoff(tmp_path: Path) -> None:
    """Import repo offline, detect deterministic disparities, and convert backlog into an effort."""
    repo = tmp_path / "widget-engine"
    _create_sample_repo(repo)
    bhome = tmp_path / "bhome"

    res = import_project([repo], use_router=False, black_home=bhome)
    assert res["project_slug"] == "widget-engine"
    assert res["router_derivation"]["used"] is False
    assert res["integrations"] == {"suite": "github", "repo": "acme/widget-engine"}

    vision_text = Path(res["vision_path"]).read_text(encoding="utf-8")
    assert "Widget processing engine" in vision_text
    assert "pydantic>=2.0" in vision_text

    store = BlackStore(bhome)
    backlog = store.list_backlog_items("widget-engine", status="OPEN")
    titles = "\n".join(b["title"] for b in backlog)
    assert "widget-missing" in titles
    assert "src/widget_engine/ghost_module.py" in titles
    assert "0 test files" in titles
    assert "behavioral-stub" in titles
    assert (bhome / "projects" / "widget-engine" / "backlog.md").is_file()

    # Work off first two backlog items into a new effort, then resolve one
    chosen = [backlog[0]["item_id"], backlog[1]["item_id"]]
    eff = store.start_effort_from_backlog("widget-engine", chosen)
    assert eff["backlog_items"] == chosen
    charter = (Path(eff["effort_dir"]) / "co_architect" / "charter.md").read_text(encoding="utf-8")
    assert backlog[0]["title"] in charter

    in_effort = store.list_backlog_items("widget-engine", status="IN_EFFORT")
    assert len(in_effort) == 2

    resolved = store.resolve_backlog_item(chosen[0], status="RESOLVED")
    assert resolved["status"] == "RESOLVED"


def test_import_project_with_live_router_intent_and_disparities(tmp_path: Path, capsys) -> None:
    """Verify router MCP route_task derives vision, intents, and semantic disparities."""
    repo = tmp_path / "widget-engine"
    _create_sample_repo(repo)
    bhome = tmp_path / "bhome"
    captured_requests: list[dict] = []

    class RouterHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            req_json = json.loads(self.rfile.read(length).decode("utf-8"))
            captured_requests.append(req_json)

            derived_payload = {
                "vision_summary": "Event-driven widget CLI and batch processing library.",
                "derived_intents": ["cli-tooling", "batch-processing"],
                "architecture_highlights": ["src/widget_engine/cli.py entrypoint"],
                "disparities": [
                    {
                        "title": "README claims streaming support absent from processor.py",
                        "severity": "high",
                        "doc_claim": "Supports streaming widget pipelines",
                        "code_reality": "process_batch() is a constant True stub",
                    }
                ],
            }
            rpc_out = {
                "jsonrpc": "2.0",
                "id": req_json.get("id"),
                "result": {"content": [{"type": "text", "text": json.dumps(derived_payload)}]},
            }
            body = json.dumps(rpc_out).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), RouterHandler)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        rc = main(
            [
                "--black-home",
                str(bhome),
                "import-project",
                "--repo",
                str(repo),
                "--endpoint",
                f"http://{host}:{port}",
                "--json",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["router_derivation"]["used"] is True
        assert out["router_derivation"]["derived_intents"] == ["cli-tooling", "batch-processing"]

        assert len(captured_requests) == 1
        args = captured_requests[0]["params"]["arguments"]
        assert "widget-engine" in args["context"]

        vision_text = Path(out["vision_path"]).read_text(encoding="utf-8")
        assert "Event-driven widget CLI and batch processing library." in vision_text
        assert "cli-tooling" in vision_text

        rc_bl = main(
            [
                "--black-home",
                str(bhome),
                "backlog",
                "list",
                "--project",
                "widget-engine",
                "--json",
            ]
        )
        assert rc_bl == 0
        bl_items = json.loads(capsys.readouterr().out)
        assert any(
            "README claims streaming support absent from processor.py" in item["title"]
            for item in bl_items
        )
    finally:
        server.shutdown()
        server.server_close()


def test_code_doc_parity_catalog_scanner(tmp_path: Path, capsys) -> None:
    """Verify deterministic Code-vs-Docs Capability Catalog scanner detects count, schema, and module map drift."""
    repo = tmp_path / "sample-parity-repo"
    _create_sample_repo(repo)
    bhome = tmp_path / "bhome"

    # Add CLI subcommands and conflicting doc claims
    (repo / "src" / "widget_engine" / "cli.py").write_text(
        "import argparse\n"
        "def main() -> int:\n"
        '    p = argparse.ArgumentParser(description="Widget CLI (v0.3)")\n'
        '    sub = p.add_subparsers(dest="cmd")\n'
        '    sub.add_parser("run", help="Run widgets")\n'
        '    sub.add_parser("check", help="Check widgets")\n'
        "    return 0\n",
        encoding="utf-8",
    )
    (repo / "BLACK.md").write_text(
        "# Widget Docs (v0.4.0)\n\n"
        "Provides a unified 1-command `widget` CLI.\n\n"
        "## Architecture & Module Map\n\n"
        "| Layer | Modules |\n"
        "|---|---|\n"
        "| CLI | `cli.py` |\n",
        encoding="utf-8",
    )

    rc = main(
        [
            "--black-home",
            str(bhome),
            "parity",
            "--root",
            str(repo),
            "--project",
            "widget-engine",
            "--record-backlog",
            "--json",
        ]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["disparities_count"] >= 3
    titles = "\n".join(d["title"] for d in out["disparities"])
    assert "CLI subcommand count disparity" in titles
    assert "Version header drift" in titles
    assert "processor.py" in titles
    assert Path(out["catalog_path"]).is_file()
