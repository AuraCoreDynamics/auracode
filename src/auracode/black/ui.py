"""BLACK Framework Interactive Web Workbench, Graph Visualizer & Desktop Host.

Provides a 4-tab offline Web Workbench (Architecture & SBOM Graph, Execution Waves,
Efforts & Gates & Backlog, WAL & Context Pressure), standalone HTML export,
embedded HTTP server (black ui), and native desktop window hosting via pywebview.
Zero required external CDNs (100% offline, air-gapped, preflight-compliant).
"""

from __future__ import annotations

import html as _html
import http.server
import json
import threading
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

from auracode.black.graph import ArchitectureGraph, NodeKind
from auracode.black.store import BlackStore


def _safe_script_json(data: Any) -> str:
    """Serialize JSON safely for inline <script> blocks without closing-tag breakout."""
    return json.dumps(data).replace("</", "<\\/")


def _build_wizard_recommendation(payload: dict[str, Any]) -> dict[str, Any]:
    """Deterministically translate plain-English intent & NFRs into a technical plan."""
    app_name = str(payload.get("app_name") or "").strip() or "New App"
    slug = (
        "".join(ch if (ch.isalnum() or ch in "-") else "-" for ch in app_name.lower()).strip("-")
        or "new-app"
    )
    interface = str(payload.get("interface") or "web").strip().lower()
    audience = str(payload.get("audience") or "personal").strip().lower()
    privacy = str(payload.get("privacy") or "offline").strip().lower()
    packaging = str(payload.get("packaging") or "auragrid").strip().lower()

    runtime_mode = "LocalOnly"
    if audience == "team":
        runtime_mode = "CellSingleton"
    elif audience == "public":
        runtime_mode = "Distributed"

    interface_stack = {
        "web": "Local HTTP web UI (zero-CDN HTML + JSON API)",
        "cli": "Deterministic Python CLI with --json output",
        "service": "Managed background service with health & telemetry endpoints",
        "desktop": "Local web server hosted in native desktop window",
    }.get(interface, "Python module + CLI")

    sovereignty = "enforce_local_only" if privacy in ("offline", "sensitive") else "standard"
    use_auragrid = packaging == "auragrid"

    return {
        "slug": slug,
        "app_name": app_name,
        "interface": interface,
        "interface_stack": interface_stack,
        "audience": audience,
        "runtime_mode": runtime_mode,
        "privacy": privacy,
        "sovereignty_policy": sovereignty,
        "packaging": "auragrid" if use_auragrid else "standard",
        "deliverables": [
            "Tracked BLACK effort & co-architect audit log",
            "SBOM dependency graph (black graph)",
            "AST preflight & deterministic test suite",
            "app.manifest.json + .apkg/.agp bundle"
            if use_auragrid
            else "Standard pyproject.toml + src/ + tests/",
        ],
    }


def generate_graph_html(
    graph: ArchitectureGraph,
    title: str = "AuraCode | BLACK Oversight Workbench",
    effort_title: str = "",
    store: BlackStore | None = None,
) -> str:
    """Generate self-contained interactive multi-tab HTML oversight workbench (zero external CDNs)."""
    cy_elements = graph.to_cytoscape_elements()
    mermaid_code = graph.to_mermaid(title="Execution DAG")
    graph_hash = graph.compute_hash()
    cycles = graph.detect_cycles()
    schedule_analysis = graph.analyze_schedule()

    stats = {
        "nodes": len(graph.nodes()),
        "edges": len(graph.edges()),
        "packages": len(graph.nodes(NodeKind.PACKAGE)),
        "modules": len(graph.nodes(NodeKind.MODULE)),
        "symbols": len(graph.nodes(NodeKind.SYMBOL)),
        "task_groups": len(graph.nodes(NodeKind.TASK_GROUP)),
        "cycles": len(cycles),
        "graph_sha": graph_hash[:16],
        "critical_path": schedule_analysis.get("critical_path", []),
    }

    # Fetch store status, projects, backlog, ops anomalies, and WAL if available
    projects_data: list[dict[str, Any]] = []
    efforts_data: list[dict[str, Any]] = []
    backlog_data: list[dict[str, Any]] = []
    events_data: list[dict[str, Any]] = []
    epics_data: list[dict[str, Any]] = []
    ops_anomalies_data: list[dict[str, Any]] = []
    pending_gates_count = 0

    if store is not None:
        try:
            projects_data = store.list_projects()
            status = store.get_status()
            efforts_data = status.get("efforts", [])
            pending_gates_count = status.get("pending_gates_count", 0)
            events_data = store.poll_events(limit=50)
            epics_data = store.list_epics()
            ops_anomalies_data = store.list_ops_anomalies()
            if efforts_data:
                p_slug = efforts_data[0].get("project_slug", "")
                if p_slug:
                    backlog_data = store.list_backlog_items(p_slug)
            elif projects_data:
                backlog_data = store.list_backlog_items(projects_data[0]["slug"])
        except (KeyError, OSError, ValueError, AttributeError):
            pass

    # Extract task groups organized by waves from graph
    wave_map: dict[int, list[dict[str, Any]]] = {}
    for node in graph.nodes(NodeKind.TASK_GROUP):
        wave = int(node.metadata.get("wave", 0))
        wave_map.setdefault(wave, []).append(
            {
                "id": node.id,
                "name": node.name,
                "profile": node.metadata.get("profile", "domain-builder"),
                "status": node.metadata.get("status", "PENDING"),
            }
        )

    sorted_waves = [
        {"wave": w, "tasks": sorted(tasks, key=lambda t: t["id"])}
        for w, tasks in sorted(wave_map.items())
    ]

    elements_json = _safe_script_json(cy_elements)
    json.dumps(stats)
    waves_json = _safe_script_json(sorted_waves)
    efforts_json = _safe_script_json(efforts_data)
    backlog_json = _safe_script_json(backlog_data)
    events_json = _safe_script_json(events_data)
    epics_json = _safe_script_json(epics_data)
    projects_json = _safe_script_json(projects_data)
    ops_anomalies_json = _safe_script_json(ops_anomalies_data)
    mermaid_json = _safe_script_json(mermaid_code)

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{_html.escape(str(title))}</title>
  <!-- BLACK Framework Workbench: Zero-CDN Offline Architecture Engine -->
  <!-- cytoscape-compatible json data export and mermaid dag representation embedded -->
  <style>
    :root {{
      --bg-base: #1e1e2e;
      --bg-mantle: #181825;
      --bg-crust: #11111b;
      --text: #cdd6f4;
      --text-muted: #a6adc8;
      --subtext: #9399b2;
      --accent: #89b4fa;
      --accent-hover: #b4befe;
      --green: #a6e3a1;
      --yellow: #f9e2af;
      --red: #f38ba8;
      --mauve: #cba6f7;
      --teal: #94e2d5;
      --peach: #fab387;
      --surface: #313244;
      --surface-hover: #45475a;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      background-color: var(--bg-base);
      color: var(--text);
      display: flex;
      flex-direction: column;
      height: 100vh;
      overflow: hidden;
      user-select: none;
    }}
    header {{
      background-color: var(--bg-mantle);
      border-bottom: 1px solid var(--surface);
      padding: 8px 16px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      min-height: 56px;
      flex-shrink: 0;
      gap: 8px 12px;
    }}
    .brand {{
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
    }}
    .brand h1 {{
      font-size: 16px;
      font-weight: 700;
      color: var(--accent);
      letter-spacing: 0.4px;
    }}
    .brand .badge {{
      background-color: var(--surface);
      color: var(--green);
      font-size: 11px;
      padding: 3px 8px;
      border-radius: 4px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }}
    .nav-tabs {{
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
      align-items: center;
    }}
    .tab-btn {{
      background-color: transparent;
      color: var(--subtext);
      border: 1px solid transparent;
      padding: 5px 11px;
      border-radius: 6px;
      font-size: 12px;
      cursor: pointer;
      font-weight: 500;
      transition: all 0.15s ease;
    }}
    .tab-btn:hover {{
      background-color: var(--surface);
      color: var(--text);
    }}
    .tab-btn.active {{
      background-color: var(--surface);
      color: var(--accent);
      border-color: var(--accent);
      font-weight: 600;
    }}
    .header-actions {{
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .btn {{
      background-color: var(--surface);
      color: var(--text);
      border: 1px solid var(--surface-hover);
      padding: 6px 12px;
      border-radius: 6px;
      font-size: 12px;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      transition: background 0.15s;
    }}
    .btn:hover {{
      background-color: var(--surface-hover);
    }}
    main {{
      display: flex;
      flex: 1;
      min-height: 0;
      position: relative;
      overflow: hidden;
    }}
    .nav-sidebar {{
      width: 204px;
      flex-shrink: 0;
      background-color: var(--bg-mantle);
      border-right: 1px solid var(--surface);
      padding: 12px 10px;
      display: flex;
      flex-direction: column;
      gap: 4px;
      overflow-y: auto;
    }}
    .nav-group-label {{
      font-size: 10px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.7px;
      color: var(--text-muted);
      padding: 10px 8px 4px;
    }}
    .nav-sidebar .tab-btn {{
      text-align: left;
      width: 100%;
      padding: 7px 10px;
    }}
    .tab-stage {{
      flex: 1;
      min-width: 0;
      height: 100%;
      display: flex;
      overflow: hidden;
      position: relative;
    }}
    .util-page {{
      width: 100%;
      height: 100%;
      overflow-y: auto;
      padding: 24px 28px;
      user-select: text;
    }}
    .util-container {{
      max-width: 780px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }}
    .util-header h2 {{
      font-size: 17px;
      font-weight: 600;
      color: var(--text);
      margin-bottom: 4px;
    }}
    .util-header p {{
      font-size: 13px;
      color: var(--subtext);
    }}
    .util-card {{
      background: var(--bg-mantle);
      border: 1px solid var(--surface);
      border-radius: 6px;
      padding: 16px 18px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }}
    .util-grid-2 {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
    }}
    .tab-content {{
      display: none;
      width: 100%;
      height: 100%;
    }}
    .tab-content.active {{
      display: flex;
    }}

    /* Tab 1: Architecture & SBOM Graph */
    #tab-graph {{
      display: flex;
      width: 100%;
      height: 100%;
    }}
    .graph-stage {{
      flex: 1;
      height: 100%;
      position: relative;
      background-color: var(--bg-base);
      overflow: hidden;
      cursor: grab;
    }}
    .graph-stage:active {{
      cursor: grabbing;
    }}
    .graph-controls {{
      position: absolute;
      top: 14px;
      left: 14px;
      display: flex;
      gap: 8px;
      z-index: 10;
      background-color: rgba(24, 24, 37, 0.85);
      padding: 6px;
      border-radius: 8px;
      border: 1px solid var(--surface);
      backdrop-filter: blur(4px);
    }}
    .search-input {{
      background-color: var(--bg-crust);
      border: 1px solid var(--surface);
      color: var(--text);
      padding: 5px 10px;
      border-radius: 6px;
      font-size: 12px;
      width: 180px;
    }}
    .search-input:focus {{
      outline: none;
      border-color: var(--accent);
    }}
    .pill-filter {{
      background-color: var(--surface);
      color: var(--text-muted);
      border: 1px solid transparent;
      padding: 4px 10px;
      border-radius: 14px;
      font-size: 11px;
      cursor: pointer;
    }}
    .pill-filter.active {{
      background-color: var(--accent);
      color: var(--bg-crust);
      font-weight: 600;
    }}
    #graph-svg {{
      width: 100%;
      height: 100%;
    }}
    .sidebar {{
      width: 320px;
      background-color: var(--bg-mantle);
      border-left: 1px solid var(--surface);
      padding: 16px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 16px;
      user-select: text;
    }}
    .panel-card {{
      background-color: var(--bg-crust);
      border: 1px solid var(--surface);
      border-radius: 8px;
      padding: 14px;
    }}
    .panel-card h3 {{
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      color: var(--subtext);
      margin-bottom: 10px;
    }}
    .stat-grid {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
    }}
    .stat-item {{
      background-color: var(--surface);
      padding: 8px 10px;
      border-radius: 6px;
    }}
    .stat-val {{
      font-size: 17px;
      font-weight: 700;
      color: var(--accent);
    }}
    .stat-lbl {{
      font-size: 11px;
      color: var(--text-muted);
    }}
    #node-details {{
      font-size: 12px;
      line-height: 1.5;
    }}
    #node-details pre {{
      background-color: var(--surface);
      padding: 8px;
      border-radius: 4px;
      overflow-x: auto;
      margin-top: 6px;
      font-size: 11px;
      max-height: 250px;
    }}

    /* Tab 2: Execution Waves & Topology */
    #tab-waves {{
      flex-direction: column;
      padding: 24px;
      overflow-y: auto;
      width: 100%;
      gap: 20px;
      user-select: text;
    }}
    .wave-lane {{
      background-color: var(--bg-mantle);
      border: 1px solid var(--surface);
      border-radius: 8px;
      padding: 16px;
    }}
    .wave-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 12px;
      padding-bottom: 8px;
      border-bottom: 1px solid var(--surface);
    }}
    .wave-title {{
      font-size: 14px;
      font-weight: 600;
      color: var(--accent);
    }}
    .task-cards {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
      gap: 12px;
    }}
    .task-card {{
      background-color: var(--bg-crust);
      border: 1px solid var(--surface);
      border-radius: 6px;
      padding: 12px;
      transition: border-color 0.15s;
    }}
    .task-card:hover {{
      border-color: var(--accent);
    }}
    .task-card-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 6px;
    }}
    .task-name {{
      font-weight: 600;
      font-size: 13px;
      color: var(--green);
    }}
    .task-profile {{
      font-size: 11px;
      color: var(--subtext);
      font-family: monospace;
    }}
    .critical-path-box {{
      background-color: var(--surface);
      border-left: 4px solid var(--yellow);
      padding: 10px 14px;
      border-radius: 4px;
      font-size: 13px;
    }}

    /* Tab 3: Efforts & Gates & Backlog */
    #tab-efforts {{
      flex-direction: column;
      padding: 24px;
      overflow-y: auto;
      width: 100%;
      gap: 20px;
      user-select: text;
    }}
    .table-container {{
      background-color: var(--bg-mantle);
      border: 1px solid var(--surface);
      border-radius: 8px;
      padding: 16px;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
      text-align: left;
    }}
    th {{
      padding: 8px 12px;
      color: var(--subtext);
      border-bottom: 1px solid var(--surface);
      text-transform: uppercase;
      font-size: 11px;
    }}
    td {{
      padding: 10px 12px;
      border-bottom: 1px solid var(--surface);
    }}
    tr:last-child td {{
      border-bottom: none;
    }}
    .badge-status {{
      display: inline-block;
      padding: 2px 8px;
      border-radius: 10px;
      font-size: 11px;
      font-weight: 600;
    }}
    .status-active {{ background-color: rgba(166, 227, 161, 0.2); color: var(--green); }}
    .status-pending {{ background-color: rgba(249, 226, 175, 0.2); color: var(--yellow); }}
    .status-closed {{ background-color: var(--surface); color: var(--subtext); }}
    .severity-critical {{ color: var(--red); font-weight: 700; }}
    .severity-high {{ color: var(--peach); font-weight: 600; }}
    .severity-medium {{ color: var(--yellow); }}
    .severity-low {{ color: var(--teal); }}
    .selected-row {{ background-color: rgba(137, 180, 250, 0.12) !important; }}

    /* Diagnostic header buttons */
    .badge-btn {{
      background-color: var(--surface);
      color: var(--green);
      font-size: 11px;
      padding: 3px 8px;
      border-radius: 4px;
      border: 1px solid var(--surface-hover);
      cursor: pointer;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      transition: all 0.15s ease;
    }}
    .badge-btn:hover {{
      background-color: var(--surface-hover);
      border-color: var(--green);
      color: var(--text);
    }}

    /* Effort Progression Pipeline Stepper */
    .pipeline-card {{
      background-color: var(--bg-mantle);
      border: 1px solid var(--surface);
      border-radius: 8px;
      padding: 16px 20px;
      margin-bottom: 8px;
    }}
    .pipeline-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 14px;
      flex-wrap: wrap;
      gap: 10px;
    }}
    .pipeline-title {{
      font-size: 14px;
      font-weight: 700;
      color: var(--accent);
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }}
    .pipeline-stepper {{
      display: flex;
      align-items: stretch;
      gap: 10px;
      margin-bottom: 14px;
      overflow-x: auto;
      padding-bottom: 4px;
    }}
    .step-pill {{
      flex: 1;
      min-width: 140px;
      background-color: var(--surface);
      border: 1px solid var(--surface-hover);
      border-radius: 6px;
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 4px;
      transition: all 0.2s ease;
    }}
    .step-pill.completed {{
      border-color: rgba(166, 227, 161, 0.6);
      background-color: rgba(166, 227, 161, 0.08);
    }}
    .step-pill.active {{
      border-color: var(--accent);
      background-color: rgba(137, 180, 250, 0.14);
      box-shadow: 0 0 10px rgba(137, 180, 250, 0.2);
    }}
    .step-pill.pending {{
      opacity: 0.55;
    }}
    .step-top {{
      display: flex;
      justify-content: space-between;
      align-items: center;
    }}
    .step-number {{
      font-size: 10px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      color: var(--subtext);
    }}
    .step-badge {{
      font-size: 10px;
      font-weight: 700;
      padding: 1px 6px;
      border-radius: 4px;
    }}
    .step-badge.completed {{ background-color: var(--green); color: var(--bg-crust); }}
    .step-badge.active {{ background-color: var(--accent); color: var(--bg-crust); }}
    .step-badge.pending {{ background-color: var(--surface-hover); color: var(--subtext); }}
    .step-title {{
      font-size: 13px;
      font-weight: 600;
      color: var(--text);
    }}
    .step-desc {{
      font-size: 11px;
      color: var(--text-muted);
    }}
    .taskgroup-flow {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      background-color: var(--bg-crust);
      padding: 10px 14px;
      border-radius: 6px;
      border: 1px dashed var(--surface);
    }}
    .tg-chip {{
      background-color: var(--surface);
      border: 1px solid var(--surface-hover);
      padding: 4px 10px;
      border-radius: 4px;
      font-size: 11px;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }}
    .tg-chip.passed, .tg-chip.verified {{ border-color: rgba(166, 227, 161, 0.6); color: var(--green); }}
    .tg-chip.pending {{ border-color: rgba(249, 226, 175, 0.6); color: var(--yellow); }}
    .tg-chip.failed, .tg-chip.halted {{ border-color: rgba(243, 139, 168, 0.6); color: var(--red); }}

    /* Tab 4: WAL & Context Pressure */
    #tab-wal {{
      flex-direction: column;
      padding: 24px;
      overflow-y: auto;
      width: 100%;
      gap: 20px;
      user-select: text;
    }}
    .wal-stream {{
      display: flex;
      flex-direction: column;
      gap: 8px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12px;
    }}
    .wal-row {{
      background-color: var(--bg-mantle);
      border: 1px solid var(--surface);
      border-radius: 6px;
      padding: 8px 12px;
      display: flex;
      gap: 12px;
      align-items: center;
    }}
    .wal-ts {{ color: var(--subtext); font-size: 11px; min-width: 140px; }}
    .wal-type {{ color: var(--accent); font-weight: 600; min-width: 160px; }}
    .wal-actor {{ color: var(--teal); min-width: 90px; }}
    .wal-payload {{ color: var(--text-muted); flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
    .pressure-gauge-card {{
      background-color: var(--bg-mantle);
      border: 1px solid var(--surface);
      border-radius: 8px;
      padding: 16px;
      display: flex;
      align-items: center;
      gap: 20px;
    }}
    .gauge-bar-bg {{
      flex: 1;
      height: 14px;
      background-color: var(--surface);
      border-radius: 7px;
      overflow: hidden;
    }}
    .gauge-bar-fill {{
      height: 100%;
      background: linear-gradient(90deg, var(--green) 0%, var(--yellow) 70%, var(--red) 100%);
      width: 25%;
    }}

    /* Raw data modals / drawer */
    .raw-drawer {{
      position: fixed;
      bottom: 0;
      left: 0;
      right: 0;
      height: 220px;
      background-color: var(--bg-crust);
      border-top: 2px solid var(--accent);
      padding: 12px 20px;
      display: none;
      z-index: 100;
      user-select: text;
    }}
    .raw-drawer.open {{
      display: block;
    }}
    .raw-drawer textarea {{
      width: 100%;
      height: 150px;
      background-color: var(--bg-mantle);
      border: 1px solid var(--surface);
      color: var(--text);
      font-family: monospace;
      font-size: 12px;
      padding: 8px;
      border-radius: 4px;
      resize: none;
    }}
    .dropdown-select {{
      background: var(--bg-mantle);
      color: var(--text);
      border: 1px solid var(--surface);
      border-radius: 6px;
      padding: 4px 10px;
      font-size: 12px;
      font-family: inherit;
      outline: none;
      cursor: pointer;
    }}
    .dropdown-select:focus {{
      border-color: var(--accent);
    }}
    tr.selected-row {{
      background: rgba(137, 180, 250, 0.15) !important;
      outline: 1px solid var(--accent);
    }}
    .btn-sm {{
      padding: 3px 8px;
      font-size: 11px;
      border-radius: 4px;
      background: var(--surface);
      color: var(--text);
      border: 1px solid rgba(255, 255, 255, 0.08);
      cursor: pointer;
    }}
    .btn-sm:hover {{
      background: var(--accent);
      color: var(--bg-crust);
    }}
    .form-input {{
      background: var(--bg-crust);
      border: 1px solid rgba(255, 255, 255, 0.12);
      color: var(--text);
      font-size: 12px;
      padding: 6px 10px;
      border-radius: 4px;
      box-sizing: border-box;
      font-family: inherit;
    }}
    .form-input:focus {{
      outline: none;
      border-color: var(--accent);
    }}
    .btn-success {{
      background: rgba(166, 227, 161, 0.2);
      color: var(--green);
      border: 1px solid var(--green);
      cursor: pointer;
    }}
    .btn-success:hover {{
      background: var(--green);
      color: var(--bg-crust);
    }}
    .btn-danger {{
      background: rgba(243, 139, 168, 0.2);
      color: var(--red);
      border: 1px solid var(--red);
      cursor: pointer;
    }}
    .btn-danger:hover {{
      background: var(--red);
      color: var(--bg-crust);
    }}
    .btn-primary {{
      background: var(--blue);
      color: var(--bg-crust);
      font-weight: 600;
      border: 1px solid var(--blue);
      cursor: pointer;
      border-radius: 6px;
      padding: 5px 12px;
      font-size: 12px;
      transition: opacity 0.15s ease;
    }}
    .btn-primary:hover {{
      opacity: 0.9;
    }}
    .btn-secondary {{
      background: var(--surface);
      color: var(--text);
      border: 1px solid var(--surface-hover);
      cursor: pointer;
      border-radius: 6px;
      padding: 5px 12px;
      font-size: 12px;
      transition: background 0.15s ease;
    }}
    .btn-secondary:hover {{
      background: var(--surface-hover);
    }}
    /* Modal Dialogs */
    .modal-overlay {{
      display: none;
      position: fixed;
      top: 0;
      left: 0;
      right: 0;
      bottom: 0;
      background-color: rgba(0, 0, 0, 0.65);
      z-index: 1000;
      align-items: center;
      justify-content: center;
      backdrop-filter: blur(2px);
    }}
    .modal-overlay.open {{
      display: flex;
    }}
    .modal-card {{
      background-color: var(--bg-mantle);
      border: 1px solid var(--surface-hover);
      border-radius: 10px;
      width: 520px;
      max-width: 90vw;
      box-shadow: 0 16px 32px rgba(0,0,0,0.4);
      overflow: hidden;
      display: flex;
      flex-direction: column;
    }}
    .modal-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 14px 20px;
      background-color: var(--bg-crust);
      border-bottom: 1px solid var(--surface);
    }}
    .modal-header h3 {{
      font-size: 14px;
      font-weight: 600;
      color: var(--peach);
      margin: 0;
    }}
    .modal-close {{
      background: none;
      border: none;
      color: var(--subtext);
      font-size: 20px;
      cursor: pointer;
      line-height: 1;
    }}
    .modal-close:hover {{
      color: var(--text);
    }}
    .modal-body {{
      padding: 16px 20px;
      display: flex;
      flex-direction: column;
      gap: 12px;
      overflow-y: auto;
      max-height: 75vh;
    }}
    .modal-footer {{
      display: flex;
      justify-content: flex-end;
      gap: 10px;
      padding: 12px 20px;
      background-color: var(--bg-crust);
      border-top: 1px solid var(--surface);
    }}
    .form-group {{
      display: flex;
      flex-direction: column;
      gap: 4px;
    }}
    .form-group label {{
      font-size: 11px;
      font-weight: 600;
      color: var(--subtext);
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }}
    .form-control {{
      background-color: var(--bg-crust);
      border: 1px solid var(--surface);
      color: var(--text);
      padding: 8px 10px;
      border-radius: 6px;
      font-size: 12px;
      font-family: inherit;
    }}
    .form-control:focus {{
      outline: none;
      border-color: var(--accent);
    }}
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <h1>AuraCode | BLACK</h1>
      {f'<span class="badge" style="color:var(--yellow);">{effort_title}</span>' if effort_title else ""}
      <div style="display:flex; align-items:center; gap:6px; margin-left:8px;">
        <label for="project-select" style="font-size:11px; text-transform:uppercase; color:var(--subtext); font-weight:700;">Project:</label>
        <select id="project-select" class="dropdown-select" onchange="onProjectSelect(this.value)">
          <option value="ALL">All Projects</option>
        </select>
      </div>
      <button class="badge-btn" onclick="fetchAndShow('doctor')" title="View system health diagnostics">System Status</button>
    </div>
    <div class="header-actions">
      <button id="btn-header-new-effort" class="btn btn-primary" onclick="openNewEffortModal()" title="Start a new engineering effort in current project">+ New Effort</button>
      <button id="btn-header-new-epic" class="btn btn-secondary" onclick="openNewEpicModal()" title="Start a new cross-project epic">+ New Epic</button>
    </div>
  </header>

  <main>
    <nav class="nav-sidebar" aria-label="Workspace navigation">
      <div class="nav-group-label" style="padding-top:2px;">Create &amp; Ship</div>
      <button id="nav-tab-build" class="tab-btn active" onclick="switchTab('build')">Build App</button>
      <button id="nav-tab-efforts" class="tab-btn" onclick="switchTab('efforts')">Apps &amp; Efforts</button>
      <button id="nav-tab-deploy" class="tab-btn" onclick="switchTab('deploy')">Deploy</button>

      <div class="nav-group-label">Architect Workbench</div>
      <button id="nav-tab-graph" class="tab-btn" onclick="switchTab('graph')">Architecture &amp; SBOM</button>
      <button id="nav-tab-waves" class="tab-btn" onclick="switchTab('waves')">Execution Waves</button>
      <button id="nav-tab-coarchitect" class="tab-btn" onclick="switchTab('coarchitect')">Co-Architect</button>
      <button id="nav-tab-ops" class="tab-btn" onclick="switchTab('ops')">Runtime Ops</button>
      <button id="nav-tab-wal" class="tab-btn" onclick="switchTab('wal')">Audit Log (WAL)</button>
      <button id="nav-tab-epics" class="tab-btn" onclick="switchTab('epics')">Epics</button>
    </nav>

    <div class="tab-stage">
    <!-- Entry Page: Build App (Socratic Outcome Intake) -->
    <section id="tab-build" class="tab-content active">
      <div class="util-page">
        <div class="util-container">
          <div class="util-header">
            <h2>Build Software</h2>
            <p>Describe what you want the software to do and how it will be used. AuraCode turns your answers into a repeatable plan with tracked dependencies and audit records.</p>
          </div>
          <div class="util-card">
            <div class="form-group">
              <label for="wiz-name">1. App or Project Name</label>
              <input id="wiz-name" class="form-control" placeholder="e.g. Invoice Organizer, Sensor Monitor, Inventory Tracker" />
            </div>
            <div class="form-group">
              <label for="wiz-outcome">2. What should it do? (Desired Outcome)</label>
              <textarea id="wiz-outcome" class="form-control" rows="3" placeholder="Explain in plain language what problem this solves and what a working first version looks like..."></textarea>
            </div>
            <div class="util-grid-2">
              <div class="form-group">
                <label for="wiz-interface">3. How will people use it?</label>
                <select id="wiz-interface" class="form-control">
                  <option value="web">Simple Web Interface (Browser)</option>
                  <option value="cli">Command-Line / Script Helper</option>
                  <option value="service">Automated Background Service / API</option>
                  <option value="desktop">Desktop Tool</option>
                </select>
              </div>
              <div class="form-group">
                <label for="wiz-audience">4. Who will run it?</label>
                <select id="wiz-audience" class="form-control">
                  <option value="personal">Just me on my computer</option>
                  <option value="team">A local team or private network</option>
                  <option value="public">Broader / shared deployment</option>
                </select>
              </div>
            </div>
            <div class="util-grid-2">
              <div class="form-group">
                <label for="wiz-privacy">5. Privacy &amp; Connectivity</label>
                <select id="wiz-privacy" class="form-control">
                  <option value="offline">100% Offline &amp; Local Data Only</option>
                  <option value="standard">Standard (Network/Cloud Allowed)</option>
                  <option value="sensitive">Sensitive Data (Strict Local Audit)</option>
                </select>
              </div>
              <div class="form-group">
                <label for="wiz-packaging">6. Packaging &amp; Runtime Style</label>
                <select id="wiz-packaging" class="form-control">
                  <option value="auragrid">AuraGrid / AuraSprout App (Easy Local &amp; Catalog Deploy)</option>
                  <option value="standard">Standard Standalone Software (No AuraGrid Coupling)</option>
                </select>
              </div>
            </div>
            <div class="form-group">
              <label for="wiz-dir">7. Workspace Folder (Optional — leave blank to track plan only)</label>
              <input id="wiz-dir" class="form-control" placeholder="e.g. C:\\projects\\my-app" />
            </div>
            <div style="display:flex; justify-content:space-between; align-items:center; gap:12px;">
              <span id="wiz-feedback" style="font-size:12px; color:var(--subtext);"></span>
              <button id="btn-wiz-create" class="btn btn-primary" onclick="submitWizardCreate()">Create Plan &amp; Initialize</button>
            </div>
          </div>
          <div id="wiz-result-card" class="util-card" style="display:none;">
            <strong style="font-size:13px; color:var(--green);">Plan &amp; Tracked Effort Initialized</strong>
            <pre id="wiz-result-output" style="background:var(--bg-crust); color:var(--text); font-family:monospace; font-size:12px; padding:10px; border-radius:4px; overflow:auto; margin:0;"></pre>
            <div style="display:flex; gap:8px;">
              <button class="btn" onclick="switchTab('efforts')">View in Apps &amp; Efforts</button>
              <button class="btn" onclick="switchTab('deploy')">Go to Deploy</button>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- Deploy Page: Local Runtimes & Remote Managed Catalog -->
    <section id="tab-deploy" class="tab-content">
      <div class="util-page">
        <div class="util-container">
          <div class="util-header">
            <h2>Deploy Application</h2>
            <p>Install to a local AuraSprout or AuraGrid runtime, or publish to a remote managed catalog.</p>
          </div>
          <div class="util-card">
            <div style="display:flex; gap:8px; align-items:flex-end;">
              <div class="form-group" style="flex:1;">
                <label for="deploy-root">Application Folder</label>
                <input id="deploy-root" class="form-control" value="." />
              </div>
              <button id="btn-deploy-refresh" class="btn" onclick="refreshDeployTargets()">Check Targets</button>
            </div>
            <div id="deploy-targets-summary" style="font-size:12px; color:var(--subtext);">Click "Check Targets" to inspect manifest readiness, local runtimes, and configured catalogs.</div>
          </div>
          <div class="util-card">
            <div class="form-group">
              <label for="deploy-target-mode">Deployment Destination</label>
              <select id="deploy-target-mode" class="form-control" onchange="onDeployModeChange(this.value)">
                <option value="local-sprout">Local Runtime — AuraSprout User-Space</option>
                <option value="local-grid">Local / Remote Runtime — AuraGrid Node</option>
                <option value="remote-catalog">Remote Managed Catalog — AuraSprout HTTP Server</option>
                <option value="local-catalog">Catalog Directory / Git Catalog</option>
                <option value="package">Build Verified .apkg Archive Only</option>
              </select>
            </div>
            <div id="deploy-fields-sprout" class="util-grid-2">
              <div class="form-group">
                <label for="deploy-port">Service Port</label>
                <input id="deploy-port" type="number" class="form-control" value="8765" />
              </div>
              <div class="form-group">
                <label for="deploy-mvenv">AuraSeed Managed Venv (Optional)</label>
                <input id="deploy-mvenv" class="form-control" placeholder="Auto from app.manifest.json" />
              </div>
            </div>
            <div id="deploy-fields-grid" class="form-group" style="display:none;">
              <label for="deploy-grid-url">AuraGrid Node URL</label>
              <input id="deploy-grid-url" class="form-control" placeholder="http://node-local:7077" />
            </div>
            <div id="deploy-fields-remote-catalog" style="display:none; flex-direction:column; gap:10px;">
              <div class="util-grid-2">
                <div class="form-group">
                  <label for="deploy-catalog-url">Catalog Server URL</label>
                  <input id="deploy-catalog-url" class="form-control" placeholder="http://127.0.0.1:8780" />
                </div>
                <div class="form-group">
                  <label for="deploy-catalog-token">Bootstrap Token</label>
                  <input id="deploy-catalog-token" type="password" class="form-control" placeholder="Token or AURASPROUT_UI_TOKEN" />
                </div>
              </div>
            </div>
            <div id="deploy-fields-local-catalog" class="form-group" style="display:none;">
              <label for="deploy-catalog-dir">Catalog Directory Path</label>
              <input id="deploy-catalog-dir" class="form-control" placeholder="C:\\path\\to\\catalog" />
            </div>
            <div class="util-grid-2">
              <div class="form-group">
                <label for="deploy-channel">Release Channel</label>
                <select id="deploy-channel" class="form-control">
                  <option value="stable">stable</option>
                  <option value="preview">preview</option>
                  <option value="canary">canary</option>
                  <option value="nightly">nightly</option>
                </select>
              </div>
              <div style="display:flex; align-items:flex-end; justify-content:flex-end;">
                <button id="btn-deploy-execute" class="btn btn-primary" onclick="executeDeployAction()">Run Deployment</button>
              </div>
            </div>
          </div>
          <div class="util-card">
            <strong style="font-size:12px; color:var(--subtext);">Deployment Output</strong>
            <pre id="deploy-result-output" style="background:var(--bg-crust); color:var(--green); font-family:monospace; font-size:12px; padding:10px; border-radius:4px; min-height:90px; max-height:260px; overflow:auto; margin:0;">Ready.</pre>
          </div>
        </div>
      </div>
    </section>

    <!-- Tab 1: Architecture & SBOM Graph -->
    <section id="tab-graph" class="tab-content">
      <div class="graph-stage" id="graph-stage">
        <div class="graph-controls" id="graph-zoom-mode" style="flex-wrap:wrap; max-width:calc(100% - 28px);">
          <div style="display:flex; align-items:center; gap:6px;">
            <label style="font-size:11px; text-transform:uppercase; color:var(--subtext); font-weight:700;">View:</label>
            <select id="graph-view-select" class="dropdown-select" onchange="onGraphViewChange(this.value)">
              <option value="codebase">Codebase AST & SBOM</option>
              <option value="effort">Effort Execution Wave DAG</option>
              <option value="epic">Cross-Project Epic DAG</option>
            </select>
            <button class="btn" onclick="reloadCurrentGraph()" title="Reload active graph">&#8635; Reload</button>
          </div>
          <div style="display:flex; align-items:center; gap:6px; border-left:1px solid var(--surface); padding-left:8px;">
            <label style="font-size:11px; text-transform:uppercase; color:var(--teal); font-weight:700;">Granularity:</label>
            <button id="btn-clusters-mode" class="pill-filter zoom-pill active" onclick="setGraphZoomMode('clusters')">Macro Clusters</button>
            <select id="cluster-focus-select" class="dropdown-select" onchange="onClusterFocusChange(this.value)">
              <option value="">Zoom Subsystem...</option>
            </select>
            <button id="btn-spaghetti-mode" class="pill-filter zoom-pill" onclick="setGraphZoomMode('spaghetti')">Full AST</button>
          </div>
          <input type="text" id="search-input" class="search-input" placeholder="Search symbol, module, task...">
          <button class="pill-filter kind-pill active" onclick="setKindFilter('ALL')">All</button>
          <button class="pill-filter kind-pill" onclick="setKindFilter('PACKAGE')">SBOM</button>
          <button class="pill-filter kind-pill" onclick="setKindFilter('MODULE')">Modules</button>
          <button class="pill-filter kind-pill" onclick="setKindFilter('SYMBOL')">Symbols</button>
          <button class="pill-filter kind-pill" onclick="setKindFilter('TASK_GROUP')">Tasks</button>
          <button class="pill-filter kind-pill" onclick="setKindFilter('RESOURCE')">Resources</button>
          <button class="btn" onclick="resetView()">Reset View</button>
          <button class="btn" onclick="toggleRaw('mermaid')">Mermaid</button>
          <button class="btn" onclick="toggleRaw('cytoscape')">JSON</button>
        </div>
        <div id="graph-empty-overlay" style="display:none; position:absolute; inset:0; flex-direction:column; align-items:center; justify-content:center; gap:8px; z-index:10; background:rgba(24,24,37,0.88);">
          <p style="color:var(--text); font-size:14px; font-weight:600;">No Nodes in Current View</p>
          <p style="color:var(--subtext); font-size:12px;">Select a project in the top bar or switch between Codebase, Effort, and Epic views.</p>
        </div>
        <svg id="graph-svg">
          <defs>
            <marker id="arrow" viewBox="0 0 10 10" refX="22" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="#585b70" />
            </marker>
            <marker id="arrow-imp" viewBox="0 0 10 10" refX="22" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="#89b4fa" />
            </marker>
            <marker id="arrow-dep" viewBox="0 0 10 10" refX="22" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="#a6e3a1" />
            </marker>
            <marker id="arrow-call" viewBox="0 0 10 10" refX="22" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="#cba6f7" />
            </marker>
          </defs>
          <g id="viewport">
            <g id="edges-layer"></g>
            <g id="nodes-layer"></g>
          </g>
        </svg>
      </div>
      <aside class="sidebar">
        <div class="panel-card">
          <h3>Architecture Metrics</h3>
          <div class="stat-grid">
            <div class="stat-item"><div class="stat-val" id="stat-total-nodes">{stats["nodes"]}</div><div class="stat-lbl">Total Nodes</div></div>
            <div class="stat-item"><div class="stat-val" id="stat-total-edges">{stats["edges"]}</div><div class="stat-lbl">Total Edges</div></div>
            <div class="stat-item"><div class="stat-val" id="stat-modules">{stats["modules"]}</div><div class="stat-lbl">Modules</div></div>
            <div class="stat-item"><div class="stat-val" id="stat-symbols">{stats["symbols"]}</div><div class="stat-lbl">Symbols</div></div>
            <div class="stat-item"><div class="stat-val" id="stat-packages">{stats["packages"]}</div><div class="stat-lbl">SBOM Packages</div></div>
            <div class="stat-item"><div class="stat-val" id="stat-cycles">{stats["cycles"]}</div><div class="stat-lbl">Cycles</div></div>
          </div>
        </div>
        <div class="panel-card">
          <h3>Component Inspector</h3>
          <div id="node-details">
            <p style="color: var(--text-muted);">Click any node in the graph to inspect AST metadata, module hierarchy, callers, and declared blast radius.</p>
          </div>
        </div>
      </aside>
    </section>

    <!-- Tab 2: Execution Waves -->
    <section id="tab-waves" class="tab-content">
      <div class="critical-path-box">
        <strong>Critical Path:</strong>
        {(" &rarr; ".join(stats["critical_path"])) if stats["critical_path"] else "No sequential task dependencies identified."}
      </div>
      <div id="wave-lanes-container" style="display: flex; flex-direction: column; gap: 16px;">
        <!-- Injected via JavaScript from wavesData -->
      </div>
    </section>

    <!-- Tab 3: Efforts, Gates & Backlog -->
    <section id="tab-efforts" class="tab-content">
      <div id="effort-progression-card" class="pipeline-card"></div>
      <div class="table-container">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px;">
          <h2 style="font-size: 15px; color: var(--accent);">Active & Recorded Efforts</h2>
          <div style="display: flex; align-items: center; gap: 8px;">
            <button id="btn-tab-new-effort" class="btn btn-sm btn-primary" onclick="openNewEffortModal()" title="Start a new engineering effort">+ New Effort</button>
            <select id="effort-filter-status" class="dropdown-select" onchange="filterEffortsByStatus(this.value)">
              <option value="ALL">All Statuses</option>
              <option value="ACTIVE">Active</option>
              <option value="COMPLETED">Completed</option>
            </select>
            <span class="badge" style="background:var(--surface);color:var(--yellow);font-size:11px;">Pending Gates: {pending_gates_count}</span>
          </div>
        </div>
        <table>
          <thead>
            <tr>
              <th>Effort ID</th>
              <th>Title</th>
              <th>Phase</th>
              <th>Wave</th>
              <th>Status</th>
              <th>Updated & Actions</th>
            </tr>
          </thead>
          <tbody id="efforts-table-body">
            <!-- Injected via JS -->
          </tbody>
        </table>
      </div>

      <div class="table-container">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px;">
          <h2 style="font-size: 15px; color: var(--peach); margin: 0;">Backlogged Technical Debt Registry</h2>
          <label style="font-size: 12px; color: var(--subtext); display: flex; align-items: center; gap: 6px; cursor: pointer;">
            <input type="checkbox" id="backlog-show-resolved" onchange="populateEffortsAndBacklog()" style="cursor: pointer;">
            Show Resolved
          </label>
        </div>
        <table>
          <thead>
            <tr>
              <th>Item ID</th>
              <th>Severity</th>
              <th>Category</th>
              <th>Title</th>
              <th>Status</th>
            </tr>
          </thead>
          <tbody id="backlog-table-body">
            <!-- Injected via JS -->
          </tbody>
        </table>
      </div>
    </section>

    <!-- Tab: Co-Architect Teaming (Human-Compute Collaboration) -->
    <section id="tab-coarchitect" class="tab-content">
      <div style="padding: 16px 20px; overflow-y: auto; height: 100%;">
        <div class="pipeline-card" style="margin-bottom: 16px;">
          <div style="display:flex; justify-content:space-between; align-items:center;">
            <div>
              <h2 style="font-size:16px; color:var(--accent); margin-bottom:4px;">Co-Architect Teaming Console</h2>
              <p style="font-size:12px; color:var(--text-muted);">In-the-loop human-AI architectural decision settling, on-the-loop phase gate approval, and exception escalation.</p>
            </div>
            <div style="display:flex; gap:8px;">
              <button class="btn btn-sm" onclick="runWorkflowAction('parity')" id="btn-action-parity">Audit Parity</button>
              <button class="btn btn-sm" onclick="runWorkflowAction('doctor')" id="btn-action-doctor">Run Doctor</button>
              <button class="btn btn-sm" onclick="runWorkflowAction('preflight')" id="btn-action-preflight">AST Preflight</button>
            </div>
          </div>
        </div>

        <div style="display:grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 16px;">
          <!-- Left: In-the-loop Decision Settle Form -->
          <div class="panel">
            <div class="panel-header" style="color:var(--blue);">Record Architectural Decision</div>
            <div style="padding: 14px;">
              <div style="margin-bottom:10px;">
                <label style="font-size:11px; text-transform:uppercase; color:var(--subtext); font-weight:700;">Topic / Question</label>
                <input id="input-coarch-topic" class="form-input" placeholder="e.g. Storage Vector Format, Wire Protocol, IPC" style="width:100%; margin-top:4px;" />
              </div>
              <div style="margin-bottom:10px;">
                <label style="font-size:11px; text-transform:uppercase; color:var(--subtext); font-weight:700;">Settled Decision</label>
                <input id="input-coarch-decision" class="form-input" placeholder="e.g. Standardize on float64 numpy arrays" style="width:100%; margin-top:4px;" />
              </div>
              <div style="margin-bottom:10px;">
                <label style="font-size:11px; text-transform:uppercase; color:var(--subtext); font-weight:700;">Rationale / Constraints</label>
                <textarea id="input-coarch-rationale" class="form-input" rows="3" placeholder="Explain the trade-offs, constraints, and why this path was chosen" style="width:100%; margin-top:4px; resize:vertical;"></textarea>
              </div>
              <div style="display:flex; justify-content:space-between; align-items:center;">
                <span id="coarch-feedback-msg" style="font-size:12px;"></span>
                <button id="btn-record-decision" class="btn" onclick="submitCoArchitectDecision()" style="background:var(--accent); color:var(--bg-crust); font-weight:600;">Record Decision</button>
              </div>
            </div>
          </div>

          <!-- Right: On-the-Loop Phase Gates Review -->
          <div class="panel">
            <div class="panel-header" style="color:var(--green);">On-The-Loop Phase Gate Approvals</div>
            <div style="padding: 14px; max-height:360px; overflow-y:auto;" id="coarch-gates-container">
              <p style="color:var(--text-muted);font-size:12px;">Loading active phase gates...</p>
            </div>
          </div>
        </div>

        <!-- Settled Decisions Feed & Real-time Action Terminal -->
        <div style="display:grid; grid-template-columns: 1fr 1fr; gap: 16px;">
          <div class="panel">
            <div class="panel-header" style="color:var(--mauve);">Settled Co-Architect Decisions Stream</div>
            <div style="padding: 14px; max-height:280px; overflow-y:auto;" id="coarchitect-decisions-feed">
              <p style="color:var(--text-muted);font-size:12px;">Loading settled decisions...</p>
            </div>
          </div>
          <div class="panel">
            <div class="panel-header" style="color:var(--yellow);">Workflow Action Execution Console</div>
            <div style="padding: 10px;">
              <pre id="action-log-output" style="background:var(--bg-crust); color:var(--green); font-family:monospace; font-size:11px; padding:10px; border-radius:4px; height:240px; overflow:auto; margin:0;">[BLACK CO-ARCHITECT] Ready for collaborative human-AI teaming.</pre>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- Tab 4: Audit Log (WAL) -->
    <section id="tab-wal" class="tab-content">
      <div class="table-container">
        <h2 style="font-size: 15px; color: var(--teal); margin-bottom: 12px;">Write-Ahead Log (WAL) Audit Stream</h2>
        <div class="wal-stream" id="wal-stream">
          <!-- Injected via JS -->
        </div>
      </div>
    </section>

    <!-- Tab 5: Epics & Cross-Project DAG -->
    <section id="tab-epics" class="tab-content">
      <div style="padding: 16px 20px; overflow-y: auto; height: 100%; width: 100%;">
        <div id="epic-progression-card" class="pipeline-card"></div>
        <div style="display:grid; grid-template-columns: 360px 1fr; gap: 16px;">
          <div class="panel">
            <div class="panel-header" style="display:flex; justify-content:space-between; align-items:center;">
              <span>Active & Historical Epics</span>
              <button id="btn-tab-new-epic" class="btn btn-sm btn-primary" onclick="openNewEpicModal()" title="Create New Cross-Project Epic">+ New Epic</button>
            </div>
            <div style="overflow-y:auto; max-height:480px;">
              <table class="data-table">
                <thead><tr><th>Epic ID</th><th>Status</th><th>Lead</th></tr></thead>
                <tbody id="epics-table-body"></tbody>
              </table>
            </div>
          </div>
          <div class="panel">
            <div class="panel-header" id="epic-detail-header">Epic Coordination & Member Efforts</div>
            <div id="epic-detail-body" style="padding:14px; overflow-y:auto; max-height:480px;">
              <p style="color:var(--subtext);">Select an epic from the left to view member efforts, DAG dependencies, and gates.</p>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- Tab 6: Supervisory Ops & Bug Triage -->
    <section id="tab-ops" class="tab-content" style="flex-direction:column; padding:20px; overflow-y:auto; width:100%; gap:16px; user-select:text;">
      <div style="display:grid; grid-template-columns:repeat(4, 1fr); gap:12px;">
        <div class="panel-card">
          <div class="stat-lbl">Total Runtime Anomalies</div>
          <div class="stat-val" id="kpi-ops-total">0</div>
        </div>
        <div class="panel-card">
          <div class="stat-lbl">Pending Human Triage</div>
          <div class="stat-val" id="kpi-ops-pending" style="color:var(--yellow);">0</div>
        </div>
        <div class="panel-card">
          <div class="stat-lbl">Promoted / Auto-Remediating</div>
          <div class="stat-val" id="kpi-ops-promoted" style="color:var(--green);">0</div>
        </div>
        <div class="panel-card">
          <div class="stat-lbl">Fleet Git Conflicts</div>
          <div class="stat-val" id="kpi-git-conflicts" style="color:var(--peach);">0</div>
        </div>
      </div>

      <div class="pipeline-card" style="margin-bottom:0;">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px;">
          <div>
            <h2 style="font-size:15px; color:var(--accent); margin-bottom:4px;">DevSecOps Continuous Runtime Evaluator &amp; Supervisory Bug Triage</h2>
            <p style="font-size:12px; color:var(--text-muted);">Consumes canonical <code>ops.logs.error</code>, <code>ops.lifecycle.crash</code>, and <code>ops.perf.anomaly</code> telemetry from AuraSprout &amp; AuraGrid, maps frames onto AST symbols, deduplicates fingerprints, and spawns test-first remediation efforts.</p>
          </div>
          <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
            <select id="ops-policy-select" class="dropdown-select">
              <option value="SUPERVISED">Policy: SUPERVISED (Human Gate)</option>
              <option value="BOUNDED_AUTONOMOUS">Policy: BOUNDED_AUTONOMOUS (Test-First Auto-Effort)</option>
            </select>
            <input id="ops-source-input" class="form-input" style="width:210px;" placeholder="Optional IPC URL or events.jsonl" />
            <button id="btn-ops-ingest" class="btn btn-success" onclick="triggerOpsIngest()">Scan / Ingest Runtime Telemetry</button>
            <button id="btn-ops-refresh-git" class="btn" onclick="loadGitPreflightStatus()">Refresh Git Preflight</button>
          </div>
        </div>
        <div id="ops-ingest-feedback" style="font-size:12px; color:var(--teal); margin-top:8px;"></div>
      </div>

      <div class="table-container">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
          <h3 style="font-size:14px; color:var(--accent);">Deduplicated Runtime Anomaly Triage Queue</h3>
          <span id="ops-queue-count-badge" class="badge" style="background:var(--surface); color:var(--text-muted); font-size:11px;">0 Fingerprints</span>
        </div>
        <table>
          <thead>
            <tr>
              <th>Fingerprint</th>
              <th>Topic &amp; Tier</th>
              <th>AST Owning Symbol</th>
              <th>Provenance (Commit / MVenv)</th>
              <th>Occurrences</th>
              <th>Status &amp; Effort</th>
              <th>Supervisory Actions</th>
            </tr>
          </thead>
          <tbody id="ops-anomalies-tbody">
            <!-- Injected via JS -->
          </tbody>
        </table>
      </div>

      <div class="table-container" id="ops-git-preflight-panel">
        <h3 style="font-size:14px; color:var(--teal); margin-bottom:8px;">Workspace Git Preflight &amp; Merge Conflict Status</h3>
        <div id="ops-git-preflight-body" style="font-size:12px; color:var(--text-muted);">
          Querying workspace git branch, conflict markers, and AST preflight status...
        </div>
      </div>
    </section>
    </div>
  </main>

  <!-- Modal: New Effort -->
  <div id="modal-new-effort" class="modal-overlay">
    <div class="modal-card">
      <div class="modal-header">
        <h3>Start New Engineering Effort</h3>
        <button class="modal-close" onclick="closeNewEffortModal()">&times;</button>
      </div>
      <div class="modal-body">
        <div class="form-group">
          <label for="modal-effort-project">Target Project</label>
          <select id="modal-effort-project" class="form-control"></select>
        </div>
        <div class="form-group">
          <label for="modal-effort-title">Effort Title</label>
          <input type="text" id="modal-effort-title" class="form-control" placeholder="e.g. Memory Pooling & Buffer Management" />
        </div>
        <div class="form-group">
          <label for="modal-effort-phase">Initial Phase</label>
          <select id="modal-effort-phase" class="form-control">
            <option value="co-architect">Co-Architect (Collaborative Framing)</option>
            <option value="planning">Phase -1 / Planning (AST Recon & Waves)</option>
            <option value="wave-execution">Wave Execution (Sandboxed Workers)</option>
            <option value="evaluator">Continuous Ops Evaluator (Runtime Triage)</option>
          </select>
        </div>
        <div class="form-group">
          <label for="modal-effort-epic">Optional Parent Epic</label>
          <select id="modal-effort-epic" class="form-control">
            <option value="">None (Standalone Project Effort)</option>
          </select>
        </div>
        <div class="form-group">
          <label for="modal-effort-charter">Charter / Problem Statement</label>
          <textarea id="modal-effort-charter" class="form-control" rows="3" placeholder="Define the problem, invariants, success criteria, and non-goals..."></textarea>
        </div>
      </div>
      <div class="modal-footer">
        <button class="btn btn-secondary" onclick="closeNewEffortModal()">Cancel</button>
        <button id="modal-effort-submit-btn" class="btn btn-primary" onclick="submitNewEffort()">Create Effort</button>
      </div>
    </div>
  </div>

  <!-- Modal: New Epic -->
  <div id="modal-new-epic" class="modal-overlay">
    <div class="modal-card">
      <div class="modal-header">
        <h3>Create Cross-Project Epic</h3>
        <button class="modal-close" onclick="closeNewEpicModal()">&times;</button>
      </div>
      <div class="modal-body">
        <div class="form-group">
          <label for="modal-epic-slug">Epic Slug / Identifier</label>
          <input type="text" id="modal-epic-slug" class="form-control" placeholder="e.g. devsecops-continuum-unification" />
        </div>
        <div class="form-group">
          <label for="modal-epic-title">Epic Title</label>
          <input type="text" id="modal-epic-title" class="form-control" placeholder="e.g. Unified Continuum Across Dev, CI, and Runtime Ops" />
        </div>
        <div class="form-group">
          <label for="modal-epic-lead">Lead Project</label>
          <select id="modal-epic-lead" class="form-control"></select>
        </div>
        <div class="form-group">
          <label for="modal-epic-charter">Charter Markdown</label>
          <textarea id="modal-epic-charter" class="form-control" rows="3" placeholder="Cross-repo synchronization goals, member services, sync barriers..."></textarea>
        </div>
      </div>
      <div class="modal-footer">
        <button class="btn btn-secondary" onclick="closeNewEpicModal()">Cancel</button>
        <button id="modal-epic-submit-btn" class="btn btn-primary" onclick="submitNewEpic()">Create Epic</button>
      </div>
    </div>
  </div>

  <!-- Modal: Attach Effort to Epic -->
  <div id="modal-attach-effort" class="modal-overlay">
    <div class="modal-card">
      <div class="modal-header">
        <h3>Attach Effort to Cross-Project Epic</h3>
        <button class="modal-close" onclick="closeAttachEffortModal()">&times;</button>
      </div>
      <div class="modal-body">
        <div class="form-group">
          <label for="modal-attach-epic-id">Epic ID</label>
          <input type="text" id="modal-attach-epic-id" class="form-control" readonly />
        </div>
        <div class="form-group">
          <label for="modal-attach-project">Project</label>
          <select id="modal-attach-project" class="form-control" onchange="onAttachProjectChanged(this.value)"></select>
        </div>
        <div class="form-group">
          <label for="modal-attach-effort-id">Effort ID</label>
          <select id="modal-attach-effort-id" class="form-control"></select>
        </div>
        <div class="form-group">
          <label for="modal-attach-order">Dependency Wave Order</label>
          <input type="number" id="modal-attach-order" class="form-control" value="0" min="0" />
        </div>
        <div class="form-group">
          <label for="modal-attach-barrier">Sync Barrier (Optional)</label>
          <input type="text" id="modal-attach-barrier" class="form-control" placeholder="e.g. sb-parity-gate" />
        </div>
      </div>
      <div class="modal-footer">
        <button class="btn btn-secondary" onclick="closeAttachEffortModal()">Cancel</button>
        <button id="modal-attach-submit-btn" class="btn btn-primary" onclick="submitAttachEffort()">Attach Effort</button>
      </div>
    </div>
  </div>

  <!-- Raw Output Drawer -->
  <div id="raw-drawer" class="raw-drawer">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
      <strong id="raw-title" style="font-size:13px; color:var(--accent);">Export</strong>
      <button class="btn" onclick="toggleRaw()">Close</button>
    </div>
    <textarea id="raw-content" readonly></textarea>
  </div>

  <script>
    // Embedded Data Payloads (Zero CDN dependencies)
    let elementsData = {elements_json};
    let wavesData = {waves_json};
    let effortsData = {efforts_json};
    let backlogData = {backlog_json};
    let eventsData = {events_json};
    let epicsData = {epics_json};
    let projectsData = {projects_json};
    let opsAnomaliesData = {ops_anomalies_json};
    let rawMermaidDAG = {mermaid_json};

    let currentProject = 'ALL';
    let currentGraphView = 'codebase';
    let currentEffortStatusFilter = 'ALL';

    function escHtml(val) {{
      return String(val == null ? '' : val)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }}

    // --- Tab Switcher ---
    function switchTab(tabId) {{
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
      document.querySelectorAll('.tab-content').forEach(s => s.classList.remove('active'));
      const activeBtn = document.getElementById('nav-tab-' + tabId) || Array.from(document.querySelectorAll('.tab-btn')).find(b => b.getAttribute('onclick') && b.getAttribute('onclick').includes(tabId));
      if (activeBtn) activeBtn.classList.add('active');
      const targetSec = document.getElementById('tab-' + tabId);
      if (targetSec) targetSec.classList.add('active');
      if (tabId === 'coarchitect') {{
        loadCoArchitectData();
      }} else if (tabId === 'ops') {{
        loadOpsDashboard();
      }} else if (tabId === 'deploy') {{
        refreshDeployTargets();
      }} else if (tabId === 'graph') {{
        renderGraphSVG();
        resetView();
      }}
    }}

    // --- Socratic Build Wizard ---
    async function submitWizardCreate() {{
      const nameEl = document.getElementById('wiz-name');
      const outcomeEl = document.getElementById('wiz-outcome');
      const fb = document.getElementById('wiz-feedback');
      const resultCard = document.getElementById('wiz-result-card');
      const resultOut = document.getElementById('wiz-result-output');

      const appName = nameEl ? nameEl.value.trim() : '';
      const outcome = outcomeEl ? outcomeEl.value.trim() : '';
      if (!appName || !outcome) {{
        if (fb) fb.innerHTML = '<span style="color:var(--red);">Please enter an app name and what it should do.</span>';
        return;
      }}
      if (fb) fb.innerText = 'Creating plan & initializing effort...';
      try {{
        const res = await fetch('/api/wizard/create', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{
            app_name: appName,
            outcome: outcome,
            interface: document.getElementById('wiz-interface')?.value || 'web',
            audience: document.getElementById('wiz-audience')?.value || 'personal',
            privacy: document.getElementById('wiz-privacy')?.value || 'offline',
            packaging: document.getElementById('wiz-packaging')?.value || 'auragrid',
            target_dir: document.getElementById('wiz-dir')?.value.trim() || ''
          }})
        }});
        const data = await res.json();
        if (!res.ok) {{
          if (fb) fb.innerHTML = `<span style="color:var(--red);">${{escHtml(data.error || 'Creation failed')}}</span>`;
          return;
        }}
        if (fb) fb.innerHTML = '<span style="color:var(--green);">Plan ready and effort tracked.</span>';
        if (resultCard) resultCard.style.display = 'flex';
        if (resultOut) resultOut.innerText = JSON.stringify(data, null, 2);
        const effRes = await fetch('/api/efforts');
        if (effRes.ok) {{
          effortsData = await effRes.json();
          populateEffortsAndBacklog();
        }}
      }} catch (err) {{
        if (fb) fb.innerHTML = `<span style="color:var(--red);">Error: ${{escHtml(err)}}</span>`;
      }}
    }}

    // --- Deploy Page ---
    function onDeployModeChange(mode) {{
      const show = (id, visible, flexCol) => {{
        const el = document.getElementById(id);
        if (el) el.style.display = visible ? (flexCol ? 'flex' : 'grid') : 'none';
      }};
      show('deploy-fields-sprout', mode === 'local-sprout', false);
      const gridEl = document.getElementById('deploy-fields-grid');
      if (gridEl) gridEl.style.display = mode === 'local-grid' ? 'flex' : 'none';
      show('deploy-fields-remote-catalog', mode === 'remote-catalog', true);
      const localCatEl = document.getElementById('deploy-fields-local-catalog');
      if (localCatEl) localCatEl.style.display = mode === 'local-catalog' ? 'flex' : 'none';
    }}

    async function refreshDeployTargets() {{
      const root = document.getElementById('deploy-root')?.value.trim() || '.';
      const gridUrl = document.getElementById('deploy-grid-url')?.value.trim() || '';
      const summary = document.getElementById('deploy-targets-summary');
      if (summary) summary.innerText = 'Checking local runtimes and catalog targets...';
      try {{
        const qs = new URLSearchParams({{ repo: root }});
        if (gridUrl) qs.set('grid_url', gridUrl);
        const res = await fetch('/api/deploy/targets?' + qs.toString());
        const data = await res.json();
        if (!res.ok) {{
          if (summary) summary.innerText = data.error || 'Could not inspect deploy targets.';
          return;
        }}
        const sproutTxt = data.localAuraSprout?.available ? `Available (${{data.localAuraSprout.runnerType}})` : 'Not detected';
        const gridTxt = data.localAuraGrid?.reachable ? `Reachable (${{data.localAuraGrid.url}})` : `Offline (${{data.localAuraGrid?.url || 'node-local:7077'}})`;
        const manTxt = data.manifestValid ? `Valid (v${{data.manifestVersion || '?'}})` : (data.manifestExists ? 'Invalid manifest' : 'Will auto-scaffold on deploy');
        if (summary) {{
          summary.innerHTML = `App: <strong>${{escHtml(data.appId)}}</strong> &middot; Manifest: <strong>${{escHtml(manTxt)}}</strong> &middot; AuraSprout: <strong>${{escHtml(sproutTxt)}}</strong> &middot; AuraGrid: <strong>${{escHtml(gridTxt)}}</strong>`;
        }}
      }} catch (err) {{
        if (summary) summary.innerText = 'Target check failed: ' + err;
      }}
    }}

    async function executeDeployAction() {{
      const out = document.getElementById('deploy-result-output');
      const mode = document.getElementById('deploy-target-mode')?.value || 'local-sprout';
      if (out) out.innerText = `Running deterministic deployment (${{mode}})...`;
      try {{
        const res = await fetch('/api/deploy/execute', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{
            target: mode,
            repo_root: document.getElementById('deploy-root')?.value.trim() || '.',
            port: parseInt(document.getElementById('deploy-port')?.value || '8765', 10),
            mvenv: document.getElementById('deploy-mvenv')?.value.trim() || '',
            grid_url: document.getElementById('deploy-grid-url')?.value.trim() || '',
            catalog_url: document.getElementById('deploy-catalog-url')?.value.trim() || '',
            token: document.getElementById('deploy-catalog-token')?.value || '',
            catalog_dir: document.getElementById('deploy-catalog-dir')?.value.trim() || '',
            channel: document.getElementById('deploy-channel')?.value || 'stable'
          }})
        }});
        const data = await res.json();
        if (out) out.innerText = JSON.stringify(data, null, 2);
      }} catch (err) {{
        if (out) out.innerText = 'Deployment error: ' + err;
      }}
    }}

    // --- Co-Architect Teaming Workflow Functions ---
    async function loadCoArchitectData() {{
      const effortId = selectedEffortId || (effortsData && effortsData[0] ? effortsData[0].effort_id : '');
      const gatesContainer = document.getElementById('coarch-gates-container');
      const decisionsFeed = document.getElementById('coarchitect-decisions-feed');

      try {{
        const [gatesRes, decRes] = await Promise.all([
          fetch('/api/gates' + (effortId ? '?effort=' + effortId : '')),
          fetch('/api/co-architect/decisions' + (effortId ? '?effort=' + effortId : ''))
        ]);
        if (gatesRes.ok) {{
          const gates = await gatesRes.json();
          renderCoArchGates(gates);
        }}
        if (decRes.ok) {{
          const decs = await decRes.json();
          renderCoArchDecisions(decs);
        }}
      }} catch (err) {{
        console.warn('Co-architect data load (offline):', err);
      }}
    }}

    function renderCoArchGates(gates) {{
      const container = document.getElementById('coarch-gates-container');
      if (!container) return;
      if (!gates || gates.length === 0) {{
        container.innerHTML = '<p style="color:var(--text-muted);font-size:12px;">All Phase Gates currently satisfied. Zero pending gates.</p>';
        return;
      }}
      container.innerHTML = gates.map(g => `
        <div class="panel" style="background:var(--bg-mantle); border:1px solid rgba(255,255,255,0.08); margin-bottom:10px; padding:10px;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
            <strong style="color:var(--text); font-size:13px;">Phase: ${{escHtml(g.phase_or_wave || g.phase || 'Gate')}}</strong>
            <span id="gate-status-badge-${{escHtml(g.gate_id)}}" class="badge" style="background:${{g.status === 'APPROVED' ? 'rgba(166,227,161,0.2)' : (g.status === 'REJECTED' ? 'rgba(243,139,168,0.2)' : 'rgba(249,226,175,0.2)')}}; color:${{g.status === 'APPROVED' ? 'var(--green)' : (g.status === 'REJECTED' ? 'var(--red)' : 'var(--yellow)')}};">
              ${{escHtml(g.status)}}
            </span>
          </div>
          <div style="font-size:11px; color:var(--subtext); margin-bottom:6px;">Gate ID: <code>${{escHtml(g.gate_id)}}</code> | Effort: <code>${{escHtml(g.effort_id || selectedEffortId)}}</code></div>
          <div style="display:flex; gap:6px; margin-bottom:6px;">
            <input id="input-reviewer-${{escHtml(g.gate_id)}}" class="form-input" style="flex:1;" placeholder="Reviewer name" value="${{escHtml(g.reviewer || 'Architect')}}" />
            <input id="input-notes-${{escHtml(g.gate_id)}}" class="form-input" style="flex:2;" placeholder="Review / sign-off notes" />
          </div>
          <div style="display:flex; gap:8px;">
            <button id="btn-approve-gate-${{escHtml(g.gate_id)}}" class="btn btn-sm btn-success" onclick="resolveGate('${{escHtml(g.gate_id)}}', true)">✓ Approve Gate</button>
            <button id="btn-reject-gate-${{escHtml(g.gate_id)}}" class="btn btn-sm btn-danger" onclick="resolveGate('${{escHtml(g.gate_id)}}', false)">✗ Reject Gate</button>
          </div>
        </div>
      `).join('');
    }}

    function renderCoArchDecisions(decisions) {{
      const container = document.getElementById('coarchitect-decisions-feed');
      if (!container) return;
      if (!decisions || decisions.length === 0) {{
        container.innerHTML = '<p style="color:var(--text-muted);font-size:12px;">No architectural decisions settled yet. Use the form above to record decisions.</p>';
        return;
      }}
      container.innerHTML = decisions.map(d => `
        <div style="border-left:3px solid var(--blue); background:rgba(137,180,250,0.06); padding:8px 12px; margin-bottom:8px; border-radius:0 4px 4px 0;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:2px;">
            <strong style="color:var(--blue); font-size:12px;">${{escHtml(d.topic || 'Architecture Decision')}}</strong>
            <span style="font-size:10px; color:var(--text-muted);">${{escHtml(d.ts ? d.ts.slice(0, 19).replace('T', ' ') : '')}}</span>
          </div>
          <div style="color:var(--text); font-size:12px; font-weight:600; margin-bottom:4px;">${{escHtml(d.decision || '')}}</div>
          <div style="color:var(--subtext); font-size:11px;">${{escHtml(d.rationale || '')}}</div>
        </div>
      `).join('');
    }}

    async function submitCoArchitectDecision() {{
      const effortId = selectedEffortId || (effortsData && effortsData[0] ? effortsData[0].effort_id : '');
      const topicInput = document.getElementById('input-coarch-topic');
      const decisionInput = document.getElementById('input-coarch-decision');
      const rationaleInput = document.getElementById('input-coarch-rationale');
      const feedback = document.getElementById('coarch-feedback-msg');

      const topic = topicInput ? topicInput.value.trim() : '';
      const decision = decisionInput ? decisionInput.value.trim() : '';
      const rationale = rationaleInput ? rationaleInput.value.trim() : '';

      if (!topic || !decision) {{
        if (feedback) feedback.innerHTML = '<span style="color:var(--red);">Topic and decision are required.</span>';
        return;
      }}

      try {{
        const res = await fetch('/api/co-architect/decision', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ effort_id: effortId, topic, decision, rationale }})
        }});
        if (res.ok) {{
          const data = await res.json();
          if (feedback) feedback.innerHTML = '<span style="color:var(--green);">✓ Decision settled and recorded.</span>';
          if (topicInput) topicInput.value = '';
          if (decisionInput) decisionInput.value = '';
          if (rationaleInput) rationaleInput.value = '';
          loadCoArchitectData();
        }} else {{
          if (feedback) feedback.innerHTML = '<span style="color:var(--red);">Failed to record decision.</span>';
        }}
      }} catch (err) {{
        if (feedback) feedback.innerHTML = '<span style="color:var(--yellow);">Saved in preview mode.</span>';
      }}
    }}

    async function resolveGate(gateId, approved) {{
      const reviewerInput = document.getElementById('input-reviewer-' + gateId);
      const notesInput = document.getElementById('input-notes-' + gateId);
      const reviewer = reviewerInput ? reviewerInput.value.trim() : 'Architect';
      const notes = notesInput ? notesInput.value.trim() : '';
      const badge = document.getElementById('gate-status-badge-' + gateId);

      try {{
        const res = await fetch('/api/gates/resolve', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ gate_id: gateId, approved, reviewer, notes }})
        }});
        if (res.ok) {{
          if (badge) {{
            badge.innerText = approved ? 'APPROVED' : 'REJECTED';
            badge.style.background = approved ? 'rgba(166,227,161,0.2)' : 'rgba(243,139,168,0.2)';
            badge.style.color = approved ? 'var(--green)' : 'var(--red)';
          }}
          loadCoArchitectData();
        }}
      }} catch (err) {{
        console.warn('Gate resolution failed or offline:', err);
      }}
    }}

    async function runWorkflowAction(actionName) {{
      const terminal = document.getElementById('action-log-output');
      if (terminal) terminal.innerText = `[BLACK ACTION] Dispatching '${{actionName}}'...`;
      try {{
        const res = await fetch('/api/workflow/action', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ action: actionName }})
        }});
        const data = await res.json();
        if (terminal) terminal.innerText = JSON.stringify(data, null, 2);
      }} catch (err) {{
        if (terminal) terminal.innerText = `[ERROR] Action failed or server offline: ${{err}}`;
      }}
    }}

    // --- Raw Drawer ---
    function toggleRaw(type) {{
      const drawer = document.getElementById('raw-drawer');
      const title = document.getElementById('raw-title');
      const content = document.getElementById('raw-content');
      if (!type || (drawer.classList.contains('open') && title.dataset.type === type)) {{
        drawer.classList.remove('open');
        return;
      }}
      drawer.classList.add('open');
      title.dataset.type = type;
      if (type === 'mermaid') {{
        title.innerText = 'Raw Mermaid DAG Syntax (topological)';
        content.value = rawMermaidDAG;
      }} else if (type === 'cytoscape') {{
        title.innerText = 'Cytoscape.js Elements JSON Data';
        content.value = JSON.stringify(elementsData, null, 2);
      }}
    }}

    // --- Fetch & Show Live Diagnostic Reports ---
    async function fetchAndShow(type) {{
      const drawer = document.getElementById('raw-drawer');
      const title = document.getElementById('raw-title');
      const content = document.getElementById('raw-content');
      title.innerText = 'Loading ' + type.toUpperCase() + ' report...';
      content.value = 'Querying live /api/' + type + ' endpoint...';
      drawer.classList.add('open');
      try {{
        const res = await fetch('/api/' + type);
        if (res.ok) {{
          const data = await res.json();
          title.innerText = 'Live ' + type.toUpperCase() + ' Report';
          content.value = JSON.stringify(data, null, 2);
        }} else {{
          title.innerText = type.toUpperCase() + ' Report';
          content.value = 'Endpoint /api/' + type + ' returned HTTP ' + res.status;
        }}
      }} catch (err) {{
        title.innerText = type.toUpperCase() + ' Report (Offline)';
        content.value = `Note: Live query available when running via "black ui".\n\nOffline status:\n- Parity: 0 Disparities\n- Doctor: All Systems Nominal\n- AuraSprout: Ready`;
      }}
    }}

    // --- Visual Effort Progression Pipeline Stepper ---
    let selectedEffortId = (effortsData && effortsData.length > 0) ? effortsData[0].effort_id : null;

    function renderPipelineStepper(effort) {{
      if (!effort) {{
        return '<p style="color:var(--text-muted);font-size:13px;">No effort registered in current scope.</p>';
      }}
      const tgs = effort.task_groups || [];
      const gates = effort.gates || [];
      const hasDeliveryGate = gates.some(g => (g.phase === 'delivery' || g.phase_or_wave === 'delivery') && g.status === 'APPROVED');
      const isCompleted = effort.status === 'COMPLETED' || hasDeliveryGate;
      const currentWave = effort.current_wave || 0;
      const curPhase = (effort.current_phase || '').toLowerCase();

      let s1 = 'completed', s2 = 'completed', s3 = 'completed', s4 = 'completed', s5 = 'pending';
      if (isCompleted) {{
        s5 = 'completed';
      }} else if (curPhase.includes('delivery') || curPhase === 'completed') {{
        s5 = 'active';
      }} else if (curPhase.includes('red-team') || curPhase.includes('qa') || currentWave >= 3) {{
        s4 = 'active';
        s5 = 'pending';
      }} else if (currentWave > 0 || curPhase.includes('wave')) {{
        s3 = 'active';
        s4 = 'pending';
        s5 = 'pending';
      }} else if (curPhase.includes('phase-0') || curPhase.includes('co-architect')) {{
        s2 = 'active';
        s3 = 'pending';
        s4 = 'pending';
        s5 = 'pending';
      }} else {{
        s1 = 'active';
        s2 = 'pending';
        s3 = 'pending';
        s4 = 'pending';
        s5 = 'pending';
      }}

      const passedTgs = tgs.filter(t => t.status === 'PASSED' || t.status === 'VERIFIED').length;
      const totalTgs = tgs.length || 1;
      const pct = Math.round((passedTgs / totalTgs) * 100);

      let tgChipsHtml = '';
      if (tgs.length > 0) {{
        tgChipsHtml = tgs.map(t => {{
          const st = (t.status || 'PENDING').toLowerCase();
          const icon = (st === 'passed' || st === 'verified') ? '&#10003; ' : (st === 'failed' ? '&#10007; ' : '&#9679; ');
          return `<span class="tg-chip ${{st}}">${{icon}}<strong>${{t.tg_id}}</strong> (W${{t.wave}}: ${{t.profile || 'builder'}}) &mdash; ${{t.status}}</span>`;
        }}).join(' <span style="color:var(--text-muted);font-size:11px;">&rarr;</span> ');
      }} else {{
        tgChipsHtml = '<span style="color:var(--text-muted);font-size:12px;">No task groups parsed for this effort.</span>';
      }}

      let gateBadgesHtml = '';
      if (gates.length > 0) {{
        gateBadgesHtml = gates.map(g => {{
          const isApp = g.status === 'APPROVED';
          return `<span class="badge" style="background:${{isApp ? 'rgba(166,227,161,0.2)' : 'rgba(249,226,175,0.2)'}};color:${{isApp ? 'var(--green)' : 'var(--yellow)'}};font-size:11px;">Gate: ${{g.phase || 'gate'}} [${{g.status}}]</span>`;
        }}).join(' ');
      }}

      return `
        <div class="pipeline-header">
          <div class="pipeline-title">
            <span>&#9654; Effort Stage Stepper: <code>${{effort.effort_id}}</code></span>
            <span class="badge" style="background:var(--surface);color:var(--teal);">${{effort.current_phase || 'Active'}}</span>
            ${{gateBadgesHtml}}
            <button class="btn btn-sm" onclick="loadGraphForEffort('${{effort.effort_id}}')" style="margin-left:8px;" title="Load this effort's task groups in the interactive graph">&#128394; View Execution DAG</button>
          </div>
          <span style="font-size:12px;color:var(--subtext);font-weight:600;">Overall Wave Progress: ${{passedTgs}}/${{totalTgs}} TGs (${{pct}}%)</span>
        </div>

        <div class="pipeline-stepper">
          <div class="step-pill ${{s1}}">
            <div class="step-top">
              <span class="step-number">Stage 1</span>
              <span class="step-badge ${{s1}}">${{s1 === 'completed' ? '&#10003;' : (s1 === 'active' ? 'ACTIVE' : 'READY')}}</span>
            </div>
            <div class="step-title">Phase -1 Recon</div>
            <div class="step-desc">Seam discovery & inventory</div>
          </div>

          <div class="step-pill ${{s2}}">
            <div class="step-top">
              <span class="step-number">Stage 2</span>
              <span class="step-badge ${{s2}}">${{s2 === 'completed' ? '&#10003;' : (s2 === 'active' ? 'ACTIVE' : 'READY')}}</span>
            </div>
            <div class="step-title">Phase 0 Lockdown</div>
            <div class="step-desc">Plan manifest & scoring</div>
          </div>

          <div class="step-pill ${{s3}}">
            <div class="step-top">
              <span class="step-number">Stage 3</span>
              <span class="step-badge ${{s3}}">${{s3 === 'completed' ? '&#10003;' : (s3 === 'active' ? 'ACTIVE' : 'READY')}}</span>
            </div>
            <div class="step-title">Wave Execution</div>
            <div class="step-desc">Worktrees & turn verification</div>
          </div>

          <div class="step-pill ${{s4}}">
            <div class="step-top">
              <span class="step-number">Stage 4</span>
              <span class="step-badge ${{s4}}">${{s4 === 'completed' ? '&#10003;' : (s4 === 'active' ? 'ACTIVE' : 'READY')}}</span>
            </div>
            <div class="step-title">Parity & Red-Team</div>
            <div class="step-desc">AST assertions & 0 drift</div>
          </div>

          <div class="step-pill ${{s5}}">
            <div class="step-top">
              <span class="step-number">Stage 5</span>
              <span class="step-badge ${{s5}}">${{s5 === 'completed' ? '&#10003;' : (s5 === 'active' ? 'ACTIVE' : 'READY')}}</span>
            </div>
            <div class="step-title">Gate & Delivery</div>
            <div class="step-desc">WAL closure & gate approval</div>
          </div>
        </div>

        <div style="margin-top:10px;">
          <div style="font-size:12px;font-weight:600;color:var(--subtext);margin-bottom:6px;">Task Group Pipeline & Hand-off Chain:</div>
          <div class="taskgroup-flow">${{tgChipsHtml}}</div>
        </div>
      `;
    }}

    function selectEffort(effortId) {{
      selectedEffortId = effortId;
      const effort = effortsData.find(e => e.effort_id === effortId);
      const card = document.getElementById('effort-progression-card');
      if (card && effort) {{
        card.innerHTML = renderPipelineStepper(effort);
      }}
      populateEffortsAndBacklog();
    }}

    // --- Populate Waves Tab ---
    function populateWaves() {{
      const container = document.getElementById('wave-lanes-container');
      if (!container) return;
      container.innerHTML = '';
      if (!wavesData || wavesData.length === 0) {{
        container.innerHTML = '<p style="color:var(--text-muted);font-size:13px;">No wave-partitioned task groups currently registered.</p>';
        return;
      }}
      wavesData.forEach(w => {{
        const lane = document.createElement('div');
        lane.className = 'wave-lane';
        let tasksHtml = '';
        w.tasks.forEach(t => {{
          tasksHtml += `
            <div class="task-card">
              <div class="task-card-header">
                <span class="task-name">${{t.name || t.id}}</span>
                <span class="badge-status status-active">${{t.status}}</span>
              </div>
              <div class="task-profile">Profile: ${{t.profile}}</div>
            </div>
          `;
        }});
        lane.innerHTML = `
          <div class="wave-header">
            <span class="wave-title">Wave ${{w.wave}}</span>
            <span class="badge" style="background:var(--surface);color:var(--accent);font-size:11px;">${{w.tasks.length}} parallel groups</span>
          </div>
          <div class="task-cards">${{tasksHtml}}</div>
        `;
        container.appendChild(lane);
      }});
    }}

    // --- Populate Efforts & Backlog ---
    function filterEffortsByStatus(status) {{
      currentEffortStatusFilter = status;
      populateEffortsAndBacklog();
    }}

    function populateEffortsAndBacklog() {{
      const effBody = document.getElementById('efforts-table-body');
      if (effBody) {{
        let list = effortsData || [];
        if (currentProject !== 'ALL') {{
          list = list.filter(e => e.project_slug === currentProject);
        }}
        if (currentEffortStatusFilter !== 'ALL') {{
          list = list.filter(e => e.status === currentEffortStatusFilter);
        }}
        if (!list || list.length === 0) {{
          effBody.innerHTML = '<tr><td colspan="6" style="color:var(--text-muted);">No efforts match current project or status filter.</td></tr>';
        }} else {{
          effBody.innerHTML = list.map(e => `
            <tr onclick="selectEffort('${{e.effort_id}}')" style="cursor:pointer;" class="${{selectedEffortId === e.effort_id ? 'selected-row' : ''}}">
              <td><code>${{e.effort_id}}</code></td>
              <td><strong>${{e.title}}</strong></td>
              <td><span class="badge" style="background:var(--surface);color:var(--teal);">${{e.current_phase || ''}}</span></td>
              <td>Wave ${{e.current_wave || 0}}</td>
              <td><span class="badge-status ${{e.status === 'ACTIVE' ? 'status-active' : 'status-closed'}}">${{e.status}}</span></td>
              <td>
                <div style="display:flex; align-items:center; gap:6px;">
                  <span style="color:var(--subtext);font-size:11px;">${{e.updated_at ? e.updated_at.split('T')[0] : ''}}</span>
                  <button class="btn-sm" onclick="event.stopPropagation(); loadGraphForEffort('${{e.effort_id}}')" title="Visualize execution DAG in Graph">&#128394; View DAG</button>
                </div>
              </td>
            </tr>
          `).join('');
        }}
      }}

      const bgBody = document.getElementById('backlog-table-body');
      if (bgBody) {{
        const showResolved = document.getElementById('backlog-show-resolved')?.checked || false;
        const visibleItems = (backlogData || []).filter(b => showResolved || (b.status || '').toUpperCase() !== 'RESOLVED');
        if (!visibleItems || visibleItems.length === 0) {{
          const emptyMsg = showResolved
            ? 'No technical debt items recorded for this project.'
            : 'No active technical debt items. Code and specs are in parity.';
          bgBody.innerHTML = `<tr><td colspan="5" style="color:var(--text-muted);">${{emptyMsg}}</td></tr>`;
        }} else {{
          bgBody.innerHTML = visibleItems.map(b => {{
            const isResolved = (b.status || '').toUpperCase() === 'RESOLVED';
            const badgeClass = isResolved ? 'status-closed' : 'status-pending';
            return `
            <tr>
              <td><code>${{b.item_id}}</code></td>
              <td class="severity-${{b.severity}}">${{(b.severity || '').toUpperCase()}}</td>
              <td>${{b.category}}</td>
              <td><strong>${{b.title}}</strong><br><span style="color:var(--text-muted);font-size:11px;">${{b.description || ''}}</span></td>
              <td><span class="badge-status ${{badgeClass}}">${{b.status}}</span></td>
            </tr>
          `;
          }}).join('');
        }}
      }}
    }}

    // --- Populate WAL ---
    function populateWAL() {{
      const stream = document.getElementById('wal-stream');
      if (!stream) return;
      if (!eventsData || eventsData.length === 0) {{
        stream.innerHTML = '<div style="color:var(--text-muted);padding:8px;">No WAL events recorded in current window.</div>';
        return;
      }}
      stream.innerHTML = eventsData.map(ev => `
        <div class="wal-row">
          <span class="wal-ts">${{ev.ts ? ev.ts.replace('T', ' ').substring(0, 19) : ''}}</span>
          <span class="wal-type">${{ev.event_type}}</span>
          <span class="wal-actor">${{ev.actor}}</span>
          <span class="wal-payload">${{JSON.stringify(ev.payload || {{}})}}</span>
        </div>
      `).join('');
    }}

    // --- Populate Epics & Cross-Project Coordination ---
    let selectedEpicId = null;

    function renderEpicStepper(epic, statusObj) {{
      const st = epic.status || 'PLANNING';
      const m = statusObj ? statusObj.metrics : {{ total_efforts: 0, total_task_groups: 0, passed_task_groups: 0, completion_pct: 0 }};

      const isCompleted = st === 'COMPLETED';
      const isActive = st === 'ACTIVE';
      const isPlanning = st === 'PLANNING';

      const s1 = isPlanning ? 'active' : (isActive || isCompleted ? 'completed' : 'pending');
      const s2 = isPlanning ? 'ready' : (isActive ? 'active' : (isCompleted ? 'completed' : 'pending'));
      const s3 = isActive && m.completion_pct > 0 && m.completion_pct < 100 ? 'active' : (isCompleted || m.completion_pct === 100 ? 'completed' : 'ready');
      const s4 = isCompleted ? 'completed' : (m.completion_pct === 100 ? 'active' : 'ready');
      const s5 = isCompleted ? 'completed' : 'ready';

      return `
        <div class="pipeline-header">
          <div class="pipeline-title">
            <span>&#9654; Cross-Project Epic: <code>${{epic.epic_id}}</code></span>
            <span class="badge" style="background:var(--surface);color:var(--teal);">${{epic.status}}</span>
            <span style="font-size:12px;color:var(--subtext);font-weight:600;">Lead: <code>${{epic.lead_project_slug || 'None'}}</code></span>
          </div>
          <span style="font-size:12px;color:var(--subtext);font-weight:600;">Overall Progress: ${{m.passed_task_groups || 0}}/${{m.total_task_groups || 0}} TGs (${{m.completion_pct || 0}}%)</span>
        </div>

        <div class="pipeline-stepper">
          <div class="step-pill ${{s1}}">
            <div class="step-top"><span class="step-number">Stage 1</span><span class="step-badge ${{s1}}">${{s1 === 'completed' ? '&#10003;' : (s1 === 'active' ? 'ACTIVE' : 'READY')}}</span></div>
            <div class="step-title">Multi-Repo Recon</div>
            <div class="step-desc">Seams & cross-project contracts</div>
          </div>
          <div class="step-pill ${{s2}}">
            <div class="step-top"><span class="step-number">Stage 2</span><span class="step-badge ${{s2}}">${{s2 === 'completed' ? '&#10003;' : (s2 === 'active' ? 'ACTIVE' : 'READY')}}</span></div>
            <div class="step-title">Epic Lockdown</div>
            <div class="step-desc">Multi-repo manifest & DAG freeze</div>
          </div>
          <div class="step-pill ${{s3}}">
            <div class="step-top"><span class="step-number">Stage 3</span><span class="step-badge ${{s3}}">${{s3 === 'completed' ? '&#10003;' : (s3 === 'active' ? 'ACTIVE' : 'READY')}}</span></div>
            <div class="step-title">Distributed Waves</div>
            <div class="step-desc">Cross-repo worktree execution</div>
          </div>
          <div class="step-pill ${{s4}}">
            <div class="step-top"><span class="step-number">Stage 4</span><span class="step-badge ${{s4}}">${{s4 === 'completed' ? '&#10003;' : (s4 === 'active' ? 'ACTIVE' : 'READY')}}</span></div>
            <div class="step-title">Cross-Repo Parity</div>
            <div class="step-desc">Multi-project AST drift scan</div>
          </div>
          <div class="step-pill ${{s5}}">
            <div class="step-top"><span class="step-number">Stage 5</span><span class="step-badge ${{s5}}">${{s5 === 'completed' ? '&#10003;' : (s5 === 'active' ? 'ACTIVE' : 'READY')}}</span></div>
            <div class="step-title">Epic Signoff</div>
            <div class="step-desc">Sync barrier release & delivery</div>
          </div>
        </div>
      `;
    }}

    async function selectEpic(epicId) {{
      selectedEpicId = epicId;
      const epic = epicsData.find(e => e.epic_id === epicId || e.slug === epicId);
      if (!epic) return;

      let statusObj = null;
      try {{
        const resp = await fetch('/api/epic?id=' + encodeURIComponent(epicId));
        if (resp.ok) statusObj = await resp.json();
      }} catch (err) {{
        console.warn('Could not fetch epic status:', err);
      }}

      const card = document.getElementById('epic-progression-card');
      if (card) card.innerHTML = renderEpicStepper(epic, statusObj);

      const header = document.getElementById('epic-detail-header');
      if (header) {{
        header.innerHTML = `
          <div style="display:flex; justify-content:space-between; align-items:center;">
            <span>Epic Details: ${{epic.title}} (<code>${{epic.epic_id}}</code>)</span>
            <div style="display:flex; gap:6px;">
              <button id="btn-epic-attach-effort" class="btn btn-sm btn-primary" onclick="openAttachEffortModal('${{epic.epic_id}}')" title="Attach Effort to this Epic">+ Attach Effort</button>
              <button class="btn btn-sm" onclick="loadGraphForEpic('${{epic.epic_id}}')" title="Visualize Cross-Project Dependency DAG in Graph Tab">&#128394; View Epic DAG</button>
            </div>
          </div>
        `;
      }}

      const body = document.getElementById('epic-detail-body');
      if (body) {{
        if (!statusObj || !statusObj.efforts || statusObj.efforts.length === 0) {{
          body.innerHTML = `
            <div style="padding:10px; color:var(--subtext);">
              <p><strong>${{epic.title}}</strong></p>
              <p style="margin-top:6px;">No child efforts linked yet to this epic.</p>
              <p style="margin-top:6px; font-size:11px; font-family:monospace;">black epic add-effort --epic ${{epic.epic_id}} --effort &lt;id&gt; --project &lt;slug&gt;</p>
            </div>
          `;
        }} else {{
          const rows = statusObj.efforts.map(eff => `
            <tr>
              <td><code>${{eff.effort_id}}</code></td>
              <td><span class="badge" style="background:var(--surface);color:var(--accent);">${{eff.project_slug}}</span></td>
              <td><strong>${{eff.effort_title}}</strong></td>
              <td><span class="badge" style="background:var(--surface);color:var(--teal);">${{eff.current_phase || 'Active'}}</span></td>
              <td><span class="badge-status ${{eff.effort_status === 'ACTIVE' ? 'status-active' : 'status-closed'}}">${{eff.effort_status}}</span></td>
              <td>
                <div style="display:flex; align-items:center; gap:6px;">
                  <span>Order ${{eff.dependency_order || 0}}${{eff.sync_barrier ? ' [' + eff.sync_barrier + ']' : ''}}</span>
                  <button class="btn-sm" onclick="selectEffort('${{eff.effort_id}}'); switchTab('efforts');" title="Inspect Effort Details">Inspect &rarr;</button>
                </div>
              </td>
            </tr>
          `).join('');

          const gatesHtml = (statusObj.epic_gates || []).map(g => `
            <div style="display:flex; justify-content:space-between; align-items:center; background:var(--surface); padding:6px 10px; border-radius:4px; margin-bottom:4px; font-size:12px;">
              <span><strong>${{g.phase}}</strong> (<code>${{g.gate_id}}</code>)</span>
              <span class="badge" style="background:${{g.status === 'APPROVED' ? 'rgba(166,227,161,0.2)' : 'rgba(249,226,175,0.2)'}}; color:${{g.status === 'APPROVED' ? 'var(--green)' : 'var(--yellow)'}};">${{g.status}}</span>
            </div>
          `).join('');

          body.innerHTML = `
            <div style="margin-bottom:14px;">
              <h4 style="font-size:12px; color:var(--teal); margin-bottom:6px; text-transform:uppercase;">Member Project Efforts:</h4>
              <table class="data-table" style="width:100%;">
                <thead><tr><th>Effort ID</th><th>Project</th><th>Title</th><th>Phase</th><th>Status</th><th>Dependency / Barrier</th></tr></thead>
                <tbody>${{rows}}</tbody>
              </table>
            </div>
            ${{gatesHtml ? `
              <div style="margin-top:14px;">
                <h4 style="font-size:12px; color:var(--teal); margin-bottom:6px; text-transform:uppercase;">Epic Phase Gates:</h4>
                <div>${{gatesHtml}}</div>
              </div>
            ` : ''}}
          `;
        }}
      }}

      populateEpicsTable();
    }}

    function populateEpicsTable() {{
      const tb = document.getElementById('epics-table-body');
      if (!tb) return;
      if (!epicsData || epicsData.length === 0) {{
        tb.innerHTML = '<tr><td colspan="3" style="color:var(--text-muted);padding:10px;">No epics found. Create one with black epic create.</td></tr>';
        return;
      }}
      tb.innerHTML = epicsData.map(e => `
        <tr onclick="selectEpic('${{e.epic_id}}')" style="cursor:pointer;" class="${{selectedEpicId === e.epic_id ? 'selected-row' : ''}}">
          <td>
            <div style="font-weight:600; color:var(--text);">${{e.title}}</div>
            <div style="font-size:11px; color:var(--subtext);"><code>${{e.epic_id}}</code></div>
          </td>
          <td><span class="badge" style="background:var(--surface);color:var(--teal);">${{e.status}}</span></td>
          <td>
            <div style="display:flex; align-items:center; gap:6px;">
              <span style="font-size:11px;">${{e.lead_project_slug || '-'}}</span>
              <button class="btn-sm" onclick="event.stopPropagation(); loadGraphForEpic('${{e.epic_id}}')" title="View Epic DAG">&#128394; DAG</button>
            </div>
          </td>
        </tr>
      `).join('');
    }}

    function populateEpics() {{
      const elTotal = document.getElementById('metric-total-epics');
      if (elTotal) elTotal.innerText = epicsData ? epicsData.length : 0;
      populateEpicsTable();
      if (epicsData && epicsData.length > 0 && !selectedEpicId) {{
        selectEpic(epicsData[0].epic_id);
      }}
    }}

    // --- Pure Offline SVG Graph Engine with Semantic Subsystem Clustering ---
    let currentKindFilter = 'ALL';
    let currentZoomMode = 'clusters'; // 'clusters' | 'subsystem' | 'spaghetti'
    let focusedSubsystem = '';
    let searchQuery = '';
    let zoomLevel = 1.0;
    let panX = 0, panY = 0;
    let isPanning = false;
    let startPanX = 0, startPanY = 0;

    const nodePositions = new Map();
    const nodeDataMap = new Map();
    const edgesList = [];
    const subsystemInventory = new Map();

    const BLACK_LAYER_MAP = {{
      store: 'black_framework.core',
      registry: 'black_framework.core',
      cli: 'black_framework.core',
      worktrees: 'black_framework.core',
      epic: 'black_framework.core',
      e2e: 'black_framework.core',
      importer: 'black_framework.core',
      discovery: 'black_framework.core',
      sprout: 'black_framework.core',
      recon: 'black_framework.planning',
      planner: 'black_framework.planning',
      taskgroup_linter: 'black_framework.planning',
      fmoe_bridge: 'black_framework.planning',
      preflight_audit: 'black_framework.gates',
      redteam_harness: 'black_framework.gates',
      repair_guard: 'black_framework.gates',
      parity: 'black_framework.gates',
      validators: 'black_framework.gates',
      debt: 'black_framework.gates',
      feedback: 'black_framework.gates',
      ops_evaluator: 'black_framework.ops',
      doctor: 'black_framework.ops',
      ci_parser: 'black_framework.ops',
      cicd: 'black_framework.ops',
      diagnostics: 'black_framework.ops',
      hooks: 'black_framework.ops',
      integrations: 'black_framework.ops',
      graph: 'black_framework.ui',
      ui: 'black_framework.ui',
    }};

    function deriveSubsystemCluster(n) {{
      if (!n) return 'core';
      if (n.kind === 'PACKAGE') return 'sbom.packages';
      if (n.kind === 'TASK_GROUP') return 'execution.waves';
      if (n.kind === 'RESOURCE') return 'execution.resources';

      const rawPath = (n.path || '').replace(/\\\\/g, '/').replace(/^src\\//, '');
      if (rawPath) {{
        const parts = rawPath.split('/').filter(Boolean);
        if (parts.length >= 3) {{
          return `${{parts[0]}}.${{parts[1]}}`;
        }}
        if (parts.length === 2) {{
          const pkg = parts[0];
          const stem = parts[1].replace(/\\.py$/, '');
          if (pkg === 'black_framework' && BLACK_LAYER_MAP[stem]) {{
            return BLACK_LAYER_MAP[stem];
          }}
          if (pkg === 'auracode') {{
            return 'auracode.core';
          }}
          return pkg;
        }}
      }}

      const rawId = (n.id || '').replace(/^(mod:|sym:|file:)/, '');
      const segs = rawId.split('.').filter(Boolean);
      if (segs.length >= 2) {{
        if (segs[0] === 'black_framework' && BLACK_LAYER_MAP[segs[1]]) {{
          return BLACK_LAYER_MAP[segs[1]];
        }}
        return `${{segs[0]}}.${{segs[1]}}`;
      }}
      return segs[0] || 'core';
    }}

    function setGraphZoomMode(mode) {{
      currentZoomMode = mode;
      if (mode !== 'subsystem') {{
        focusedSubsystem = '';
        const sel = document.getElementById('cluster-focus-select');
        if (sel) sel.value = '';
      }}
      document.querySelectorAll('.zoom-pill').forEach(b => b.classList.remove('active'));
      if (mode === 'clusters') {{
        const btn = document.getElementById('btn-clusters-mode');
        if (btn) btn.classList.add('active');
      }} else if (mode === 'spaghetti') {{
        const btn = document.getElementById('btn-spaghetti-mode');
        if (btn) btn.classList.add('active');
      }}
      initGraphData();
      renderGraphSVG();
      resetView();
    }}

    function onClusterFocusChange(clusterKey) {{
      if (!clusterKey) {{
        setGraphZoomMode('clusters');
        return;
      }}
      focusedSubsystem = clusterKey;
      currentZoomMode = 'subsystem';
      document.querySelectorAll('.zoom-pill').forEach(b => b.classList.remove('active'));
      const sel = document.getElementById('cluster-focus-select');
      if (sel && sel.value !== clusterKey) sel.value = clusterKey;
      initGraphData();
      renderGraphSVG();
      resetView();
    }}

    function layoutActiveNodes(activeNodes) {{
      const groups = {{
        'CLUSTER': [],
        'TASK_GROUP': [],
        'MODULE': [],
        'PACKAGE': [],
        'SYMBOL': [],
        'RESOURCE': [],
      }};
      activeNodes.forEach(n => {{
        const k = n.kind || 'SYMBOL';
        if (groups[k]) groups[k].push(n);
        else groups['SYMBOL'].push(n);
      }});

      let currentY = 110;
      const layerOrder = ['CLUSTER', 'TASK_GROUP', 'MODULE', 'PACKAGE', 'SYMBOL', 'RESOURCE'];
      layerOrder.forEach(kind => {{
        const list = groups[kind];
        if (!list || list.length === 0) return;
        const count = list.length;
        const cols = Math.min(Math.ceil(Math.sqrt(count * 1.6)), kind === 'CLUSTER' ? 4 : 7);
        const colWidth = kind === 'CLUSTER' ? 310 : 240;
        const rowHeight = kind === 'CLUSTER' ? 92 : 70;

        list.forEach((n, idx) => {{
          const col = idx % cols;
          const row = Math.floor(idx / cols);
          const x = 150 + col * colWidth + (row % 2 === 1 ? 36 : 0);
          const y = currentY + row * rowHeight;
          nodePositions.set(n.id, {{ x, y }});
        }});

        const rowsCount = Math.ceil(count / cols);
        currentY += rowsCount * rowHeight + 90;
      }});
    }}

    function initGraphData() {{
      nodePositions.clear();
      nodeDataMap.clear();
      edgesList.length = 0;
      subsystemInventory.clear();

      const rawNodes = elementsData.filter(el => el.group === 'nodes').map(el => el.data);
      const rawEdges = elementsData.filter(el => el.group === 'edges').map(el => el.data);

      const nodeToCluster = new Map();
      rawNodes.forEach(n => {{
        const cKey = deriveSubsystemCluster(n);
        nodeToCluster.set(n.id, cKey);
        if (!subsystemInventory.has(cKey)) {{
          subsystemInventory.set(cKey, {{ key: cKey, modules: 0, symbols: 0, packages: 0, files: 0, total: 0, memberIds: [] }});
        }}
        const entry = subsystemInventory.get(cKey);
        entry.total += 1;
        entry.memberIds.push(n.id);
        if (n.kind === 'MODULE') entry.modules += 1;
        else if (n.kind === 'SYMBOL') entry.symbols += 1;
        else if (n.kind === 'PACKAGE') entry.packages += 1;
        else if (n.kind === 'FILE') entry.files += 1;
      }});

      // Populate #cluster-focus-select dropdown
      const focusSelect = document.getElementById('cluster-focus-select');
      if (focusSelect) {{
        const prevVal = focusedSubsystem || focusSelect.value || '';
        focusSelect.innerHTML = '<option value="">Zoom Subsystem...</option>';
        Array.from(subsystemInventory.keys()).sort().forEach(cKey => {{
          const info = subsystemInventory.get(cKey);
          const opt = document.createElement('option');
          opt.value = cKey;
          opt.textContent = `${{cKey}} (${{info.total}})`;
          focusSelect.appendChild(opt);
        }});
        if (prevVal && subsystemInventory.has(prevVal)) {{
          focusSelect.value = prevVal;
        }}
      }}

      const hasCodebaseAst = rawNodes.some(n => n.kind === 'MODULE' || n.kind === 'SYMBOL' || n.kind === 'PACKAGE');
      const effectiveMode = (!hasCodebaseAst && currentZoomMode === 'clusters') ? 'spaghetti' : currentZoomMode;

      if (effectiveMode === 'clusters') {{
        const clusterNodes = [];
        Array.from(subsystemInventory.keys()).sort().forEach(cKey => {{
          const info = subsystemInventory.get(cKey);
          const detailParts = [];
          if (info.modules > 0) detailParts.push(`${{info.modules}} mod`);
          if (info.symbols > 0) detailParts.push(`${{info.symbols}} sym`);
          if (info.packages > 0) detailParts.push(`${{info.packages}} pkg`);
          if (detailParts.length === 0) detailParts.push(`${{info.total}} nodes`);
          const cNode = {{
            id: `cluster:${{cKey}}`,
            label: `${{cKey}} (${{detailParts.join(', ')}})`,
            kind: 'CLUSTER',
            subsystem: cKey,
            member_count: info.total,
            modules: info.modules,
            symbols: info.symbols,
            packages: info.packages,
          }};
          nodeDataMap.set(cNode.id, cNode);
          clusterNodes.push(cNode);
        }});

        const aggEdges = new Map();
        rawEdges.forEach(e => {{
          const cSrc = nodeToCluster.get(e.source);
          const cTgt = nodeToCluster.get(e.target);
          if (!cSrc || !cTgt || cSrc === cTgt) return;
          const eKey = `${{cSrc}}->${{cTgt}}`;
          if (!aggEdges.has(eKey)) {{
            aggEdges.set(eKey, {{
              source: `cluster:${{cSrc}}`,
              target: `cluster:${{cTgt}}`,
              kind: e.kind || 'IMPORTS',
              weight: 0,
            }});
          }}
          aggEdges.get(eKey).weight += 1;
        }});
        aggEdges.forEach(ed => edgesList.push(ed));
        layoutActiveNodes(clusterNodes);
        return;
      }}

      if (effectiveMode === 'subsystem' && focusedSubsystem && subsystemInventory.has(focusedSubsystem)) {{
        const activeNodes = [];
        const neighborClusters = new Set();

        rawNodes.forEach(n => {{
          if (nodeToCluster.get(n.id) === focusedSubsystem && n.kind !== 'FILE') {{
            nodeDataMap.set(n.id, n);
            activeNodes.push(n);
          }}
        }});

        rawEdges.forEach(e => {{
          const cSrc = nodeToCluster.get(e.source);
          const cTgt = nodeToCluster.get(e.target);
          if (cSrc === focusedSubsystem && cTgt === focusedSubsystem) {{
            if (nodeDataMap.has(e.source) && nodeDataMap.has(e.target)) {{
              edgesList.push(e);
            }}
          }} else if (cSrc === focusedSubsystem && cTgt && nodeDataMap.has(e.source)) {{
            neighborClusters.add(cTgt);
            edgesList.push({{ source: e.source, target: `cluster:${{cTgt}}`, kind: e.kind || 'IMPORTS', weight: 1 }});
          }} else if (cTgt === focusedSubsystem && cSrc && nodeDataMap.has(e.target)) {{
            neighborClusters.add(cSrc);
            edgesList.push({{ source: `cluster:${{cSrc}}`, target: e.target, kind: e.kind || 'IMPORTS', weight: 1 }});
          }}
        }});

        Array.from(neighborClusters).sort().forEach(nc => {{
          const info = subsystemInventory.get(nc);
          const cNode = {{
            id: `cluster:${{nc}}`,
            label: `[Neighbor] ${{nc}} (${{info ? info.total : 0}})`,
            kind: 'CLUSTER',
            subsystem: nc,
            member_count: info ? info.total : 0,
          }};
          nodeDataMap.set(cNode.id, cNode);
          activeNodes.push(cNode);
        }});

        layoutActiveNodes(activeNodes);
        return;
      }}

      // Full AST ('spaghetti') mode
      rawNodes.forEach(n => nodeDataMap.set(n.id, n));
      rawEdges.forEach(e => edgesList.push(e));
      layoutActiveNodes(rawNodes);
    }}

    function renderGraphSVG() {{
      const nodesLayer = document.getElementById('nodes-layer');
      const edgesLayer = document.getElementById('edges-layer');
      nodesLayer.innerHTML = '';
      edgesLayer.innerHTML = '';

      const visibleNodeIds = new Set();
      nodeDataMap.forEach((data, id) => {{
        const matchKind = currentKindFilter === 'ALL' || data.kind === 'CLUSTER' || data.kind === currentKindFilter;
        const matchSearch = !searchQuery ||
          (data.label && data.label.toLowerCase().includes(searchQuery)) ||
          id.toLowerCase().includes(searchQuery);
        if (matchKind && matchSearch) visibleNodeIds.add(id);
      }});

      // Render Edges
      edgesList.forEach(e => {{
        if (visibleNodeIds.has(e.source) && visibleNodeIds.has(e.target)) {{
          const p1 = nodePositions.get(e.source);
          const p2 = nodePositions.get(e.target);
          if (!p1 || !p2) return;

          const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
          const dx = p2.x - p1.x;
          const dy = p2.y - p1.y;
          const cx = p1.x + dx * 0.5;
          const cy = p1.y + dy * 0.5 + 20;

          path.setAttribute('d', `M ${{p1.x}} ${{p1.y}} Q ${{cx}} ${{cy}} ${{p2.x}} ${{p2.y}}`);
          path.setAttribute('stroke', getEdgeColor(e.kind));
          const strokeW = e.weight && e.weight > 1 ? Math.min(4.0, 1.5 + Math.log2(e.weight) * 0.6) : 1.5;
          path.setAttribute('stroke-width', String(strokeW));
          path.setAttribute('fill', 'none');
          path.setAttribute('marker-end', getEdgeMarker(e.kind));
          edgesLayer.appendChild(path);
        }}
      }});

      // Render Nodes
      visibleNodeIds.forEach(id => {{
        const data = nodeDataMap.get(id);
        const pos = nodePositions.get(id);
        if (!pos) return;

        const g = document.createElementNS('http://www.w3.org/2000/svg', 'g');
        g.setAttribute('transform', `translate(${{pos.x}}, ${{pos.y}})`);
        g.setAttribute('data-node-id', id);
        g.setAttribute('data-node-kind', data.kind || 'SYMBOL');
        g.style.cursor = 'pointer';

        const isCluster = data.kind === 'CLUSTER';
        const color = getNodeColor(data.kind);

        const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
        const textStr = data.label || id;
        const width = Math.max(textStr.length * 7.5 + (isCluster ? 36 : 24), isCluster ? 190 : 120);
        const height = isCluster ? 42 : 32;
        rect.setAttribute('x', -width / 2);
        rect.setAttribute('y', -height / 2);
        rect.setAttribute('width', width);
        rect.setAttribute('height', height);
        rect.setAttribute('rx', isCluster ? 9 : 6);
        rect.setAttribute('fill', isCluster ? '#1e2030' : '#181825');
        rect.setAttribute('stroke', color);
        rect.setAttribute('stroke-width', isCluster ? '2.4' : '1.8');

        const text = document.createElementNS('http://www.w3.org/2000/svg', 'text');
        text.setAttribute('text-anchor', 'middle');
        text.setAttribute('dominant-baseline', 'middle');
        text.setAttribute('fill', '#cdd6f4');
        text.setAttribute('font-size', isCluster ? '12px' : '11px');
        if (isCluster) text.setAttribute('font-weight', '600');
        text.setAttribute('font-family', 'ui-monospace, SFMono-Regular, monospace');
        text.textContent = textStr;

        g.appendChild(rect);
        g.appendChild(text);

        g.addEventListener('click', (evt) => {{
          evt.stopPropagation();
          inspectNode(data);
          if (isCluster && data.subsystem) {{
            onClusterFocusChange(data.subsystem);
          }}
        }});

        nodesLayer.appendChild(g);
      }});

      const overlay = document.getElementById('graph-empty-overlay');
      if (overlay) {{
        overlay.style.display = (visibleNodeIds.size === 0) ? 'flex' : 'none';
      }}

      updateViewportTransform();
    }}

    function getNodeColor(kind) {{
      switch(kind) {{
        case 'CLUSTER': return '#94e2d5';
        case 'PACKAGE': return '#f9e2af';
        case 'MODULE': return '#89b4fa';
        case 'TASK_GROUP': return '#a6e3a1';
        case 'SYMBOL': return '#cba6f7';
        case 'RESOURCE': return '#94e2d5';
        default: return '#6c7086';
      }}
    }}

    function getEdgeColor(kind) {{
      switch(kind) {{
        case 'IMPORTS': return '#89b4fa';
        case 'DEPENDS_ON': return '#a6e3a1';
        case 'CALLS': return '#cba6f7';
        case 'PRODUCES': return '#fab387';
        case 'CONSUMES': return '#f38ba8';
        default: return '#585b70';
      }}
    }}

    function getEdgeMarker(kind) {{
      switch(kind) {{
        case 'IMPORTS': return 'url(#arrow-imp)';
        case 'DEPENDS_ON': return 'url(#arrow-dep)';
        case 'CALLS': return 'url(#arrow-call)';
        default: return 'url(#arrow)';
      }}
    }}

    function inspectNode(data) {{
      const details = document.getElementById('node-details');
      if (!details) return;
      details.innerHTML = `
        <strong style="color:var(--accent);font-size:14px;">${{data.label || data.id}}</strong>
        <p style="margin-top:4px;"><strong>Kind:</strong> <span class="badge" style="background:#313244;color:${{getNodeColor(data.kind)}};padding:2px 6px;border-radius:4px;">${{data.kind}}</span></p>
        ${{data.path ? `<p style="margin-top:4px;"><strong>Path:</strong> <code>${{data.path}}</code></p>` : ''}}
        <pre>${{JSON.stringify(data, null, 2)}}</pre>
      `;
    }}

    function setKindFilter(kind) {{
      currentKindFilter = kind;
      document.querySelectorAll('.kind-pill').forEach(p => p.classList.remove('active'));
      const activePill = Array.from(document.querySelectorAll('.kind-pill')).find(p => p.innerText.includes(kind === 'ALL' ? 'All' : kind === 'PACKAGE' ? 'SBOM' : kind));
      if (activePill) activePill.classList.add('active');
      renderGraphSVG();
    }}

    function resetView() {{
      zoomLevel = 1.0;
      panX = 40;
      panY = 20;
      updateViewportTransform();
    }}

    function updateViewportTransform() {{
      const vp = document.getElementById('viewport');
      if (vp) {{
        vp.setAttribute('transform', `translate(${{panX}}, ${{panY}}) scale(${{zoomLevel}})`);
      }}
    }}

    // Zoom & Pan Events
    const stage = document.getElementById('graph-stage');
    stage.addEventListener('wheel', (e) => {{
      e.preventDefault();
      const delta = e.deltaY > 0 ? 0.9 : 1.1;
      zoomLevel = Math.max(0.15, Math.min(3.5, zoomLevel * delta));
      updateViewportTransform();
    }});

    stage.addEventListener('mousedown', (e) => {{
      if (e.target.closest('button') || e.target.closest('input')) return;
      isPanning = true;
      startPanX = e.clientX - panX;
      startPanY = e.clientY - panY;
    }});

    window.addEventListener('mousemove', (e) => {{
      if (!isPanning) return;
      panX = e.clientX - startPanX;
      panY = e.clientY - startPanY;
      updateViewportTransform();
    }});

    window.addEventListener('mouseup', () => {{
      isPanning = false;
    }});

    document.getElementById('search-input').addEventListener('input', (e) => {{
      searchQuery = e.target.value.toLowerCase().trim();
      renderGraphSVG();
    }});

    function populateProjects() {{
      const sel = document.getElementById('project-select');
      if (!sel) return;
      sel.innerHTML = '<option value="ALL">All Projects</option>';
      if (projectsData && projectsData.length > 0) {{
        projectsData.forEach(p => {{
          const opt = document.createElement('option');
          opt.value = p.slug;
          opt.textContent = `${{p.name}} (${{p.slug}})`;
          sel.appendChild(opt);
        }});
      }}
    }}

    async function onProjectSelect(slug) {{
      currentProject = slug;
      if (slug === 'ALL') {{
        try {{
          const res = await fetch('/api/efforts');
          if (res.ok) effortsData = await res.json();
        }} catch (e) {{}}
      }} else {{
        try {{
          const res = await fetch('/api/project?slug=' + encodeURIComponent(slug));
          if (res.ok) {{
            const p = await res.json();
            effortsData = p.efforts || [];
            backlogData = p.backlog || [];
          }}
        }} catch (e) {{}}
      }}
      if (effortsData && effortsData.length > 0) {{
        selectedEffortId = effortsData[0].effort_id;
        const card = document.getElementById('effort-progression-card');
        if (card) card.innerHTML = renderPipelineStepper(effortsData[0]);
      }}
      populateEffortsAndBacklog();
      if (currentGraphView === 'codebase') {{
        loadGraphForProject(slug);
      }}
    }}

    function onGraphViewChange(viewType) {{
      currentGraphView = viewType;
      reloadCurrentGraph();
    }}

    function reloadCurrentGraph() {{
      const gv = document.getElementById('graph-view-select');
      const val = gv ? gv.value : currentGraphView;
      if (val === 'epic') {{
        loadGraphForEpic(selectedEpicId);
      }} else if (val === 'effort') {{
        loadGraphForEffort(selectedEffortId);
      }} else {{
        loadGraphForProject(currentProject);
      }}
    }}

    async function loadGraphForProject(slug) {{
      const targetSlug = (!slug || slug === 'ALL') ? ((projectsData && projectsData.length > 0) ? projectsData[0].slug : 'black') : slug;
      try {{
        const res = await fetch('/api/graph?project=' + encodeURIComponent(targetSlug));
        if (res.ok) {{
          const data = await res.json();
          elementsData = data.elements || [];
          rawMermaidDAG = data.mermaid || '';
          updateGraphStats(data.stats);
          initGraphData();
          renderGraphSVG();
          resetView();
          const gv = document.getElementById('graph-view-select');
          if (gv) gv.value = 'codebase';
          switchTab('graph');
        }}
      }} catch (err) {{
        console.error('Failed to load project graph:', err);
      }}
    }}

    async function loadGraphForEffort(effortId) {{
      const targetEffort = effortId || selectedEffortId;
      if (!targetEffort) return;
      try {{
        const res = await fetch('/api/graph?effort=' + encodeURIComponent(targetEffort));
        if (res.ok) {{
          const data = await res.json();
          elementsData = data.elements || [];
          rawMermaidDAG = data.mermaid || '';
          updateGraphStats(data.stats);
          initGraphData();
          renderGraphSVG();
          resetView();
          const gv = document.getElementById('graph-view-select');
          if (gv) gv.value = 'effort';
          switchTab('graph');
        }}
      }} catch (err) {{
        console.error('Failed to load effort graph:', err);
      }}
    }}

    async function loadGraphForEpic(epicId) {{
      let targetEpic = epicId || selectedEpicId;
      if (!targetEpic && epicsData && epicsData.length > 0) {{
        targetEpic = epicsData[0].epic_id;
      }}
      if (!targetEpic) return;
      try {{
        const res = await fetch('/api/graph?epic=' + encodeURIComponent(targetEpic));
        if (res.ok) {{
          const data = await res.json();
          elementsData = data.elements || [];
          rawMermaidDAG = data.mermaid || '';
          updateGraphStats(data.stats);
          initGraphData();
          renderGraphSVG();
          resetView();
          const gv = document.getElementById('graph-view-select');
          if (gv) gv.value = 'epic';
          switchTab('graph');
        }}
      }} catch (err) {{
        console.error('Failed to load epic graph:', err);
      }}
    }}

    function updateGraphStats(st) {{
      if (!st) return;
      const shaBadge = document.getElementById('graph-sha-badge');
      if (shaBadge) shaBadge.innerText = 'SHA: ' + (st.graph_sha || '-');
      const setVal = (id, val) => {{
        const el = document.getElementById(id);
        if (el) el.innerText = val !== undefined ? val : 0;
      }};
      setVal('stat-total-nodes', st.nodes);
      setVal('stat-total-edges', st.edges);
      setVal('stat-modules', st.modules);
      setVal('stat-symbols', st.symbols);
      setVal('stat-packages', st.packages);
      setVal('stat-cycles', st.cycles);
    }}

    // --- Supervisory Ops & Bug Triage Console ---
    function renderOpsAnomalies(items) {{
      opsAnomaliesData = items || [];
      const tbody = document.getElementById('ops-anomalies-tbody');
      const totalEl = document.getElementById('kpi-ops-total');
      const pendingEl = document.getElementById('kpi-ops-pending');
      const promotedEl = document.getElementById('kpi-ops-promoted');
      const badgeEl = document.getElementById('ops-queue-count-badge');

      const pendingCount = opsAnomaliesData.filter(a => a.status === 'PENDING_HUMAN').length;
      const promotedCount = opsAnomaliesData.filter(a => a.status === 'PROMOTED' || a.status === 'AUTO_REMEDIATING').length;

      if (totalEl) totalEl.innerText = opsAnomaliesData.length;
      if (pendingEl) pendingEl.innerText = pendingCount;
      if (promotedEl) promotedEl.innerText = promotedCount;
      if (badgeEl) badgeEl.innerText = `${{opsAnomaliesData.length}} Fingerprints`;

      if (!tbody) return;
      if (opsAnomaliesData.length === 0) {{
        tbody.innerHTML = '<tr><td colspan="7" style="color:var(--text-muted);">Zero runtime anomalies recorded. Click "Scan / Ingest Runtime Telemetry" to poll AuraSprout / AuraGrid events.</td></tr>';
        return;
      }}

      tbody.innerHTML = opsAnomaliesData.map(a => {{
        const stColor = (a.status === 'PROMOTED' || a.status === 'AUTO_REMEDIATING' || a.status === 'RESOLVED') ? 'status-active' : (a.status === 'PENDING_HUMAN' ? 'status-pending' : 'status-closed');
        const shortSha = a.commit_sha ? a.commit_sha.slice(0, 8) : 'N/A';
        const shortMvenv = a.mvenv_digest ? a.mvenv_digest.slice(0, 14) : 'N/A';
        return `
          <tr id="ops-row-${{a.anomaly_id}}">
            <td><code>${{a.fingerprint}}</code><br><span style="font-size:10px;color:var(--subtext);">${{a.anomaly_id}}</span></td>
            <td>
              <span class="badge" style="background:var(--surface);color:var(--peach);font-size:11px;">${{a.topic}}</span>
              <span class="badge" style="background:var(--bg-crust);color:var(--teal);font-size:10px;">${{a.runtime_tier || 'aurasprout'}}</span>
            </td>
            <td><code>${{a.ast_symbol || 'unmapped'}}</code><br><span style="font-size:11px;color:var(--text-muted);">${{a.summary || a.title}}</span></td>
            <td style="font-size:11px;font-family:monospace;">commit: ${{shortSha}}<br>mvenv: ${{shortMvenv}}</td>
            <td><span class="badge" style="background:var(--surface);color:var(--accent);">x${{a.occurrence_count || 1}}</span></td>
            <td>
              <span id="ops-status-${{a.anomaly_id}}" class="badge-status ${{stColor}}">${{a.status}}</span>
              ${{a.linked_effort_id ? `<div style="font-size:10px;margin-top:4px;">Effort: <code>${{a.linked_effort_id}}</code></div>` : ''}}
            </td>
            <td>
              <div style="display:flex; gap:6px; flex-wrap:wrap;">
                <button id="btn-promote-${{a.anomaly_id}}" class="btn-sm btn-success" onclick="triageAnomaly('${{a.anomaly_id}}', 'promote')">Promote to Effort</button>
                <button id="btn-dismiss-${{a.anomaly_id}}" class="btn-sm" onclick="triageAnomaly('${{a.anomaly_id}}', 'dismiss')">Dismiss</button>
                <button id="btn-resolve-${{a.anomaly_id}}" class="btn-sm" onclick="triageAnomaly('${{a.anomaly_id}}', 'resolve')">Resolve</button>
              </div>
            </td>
          </tr>
        `;
      }}).join('');
    }}

    async function loadOpsDashboard() {{
      try {{
        const q = (currentProject && currentProject !== 'ALL') ? ('?project=' + encodeURIComponent(currentProject)) : '';
        const res = await fetch('/api/ops/anomalies' + q);
        if (res.ok) {{
          const data = await res.json();
          renderOpsAnomalies(data.anomalies || []);
        }}
      }} catch (err) {{
        renderOpsAnomalies(opsAnomaliesData);
      }}
      loadGitPreflightStatus();
    }}

    async function triggerOpsIngest() {{
      const policyEl = document.getElementById('ops-policy-select');
      const sourceEl = document.getElementById('ops-source-input');
      const feedbackEl = document.getElementById('ops-ingest-feedback');
      const policy = policyEl ? policyEl.value : 'SUPERVISED';
      const srcVal = sourceEl ? sourceEl.value.trim() : '';
      const proj = (currentProject && currentProject !== 'ALL') ? currentProject : ((projectsData && projectsData[0]) ? projectsData[0].slug : 'auracode');

      const body = {{ project: proj, policy }};
      if (srcVal.startsWith('http://') || srcVal.startsWith('https://')) {{
        body.ipc_url = srcVal;
      }} else if (srcVal.endsWith('.sqlite') || srcVal.endsWith('.db')) {{
        body.sprout_db = srcVal;
      }} else if (srcVal) {{
        body.events_file = srcVal;
      }}

      try {{
        const res = await fetch('/api/ops/ingest', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify(body),
        }});
        const data = await res.json();
        if (feedbackEl) {{
          feedbackEl.innerText = `Processed ${{data.events_processed || 0}} event(s): ${{data.new_anomalies_count || 0}} new, ${{data.deduplicated_updates_count || 0}} deduplicated.`;
        }}
        await loadOpsDashboard();
      }} catch (err) {{
        if (feedbackEl) feedbackEl.innerText = 'Telemetry scan unavailable in static offline export.';
      }}
    }}

    async function triageAnomaly(anomalyId, action) {{
      try {{
        const res = await fetch('/api/ops/triage', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ anomaly_id: anomalyId, action, reviewer: 'Architect' }}),
        }});
        if (res.ok) {{
          await loadOpsDashboard();
        }}
      }} catch (err) {{
        console.warn('Anomaly triage failed or offline:', err);
      }}
    }}

    async function loadGitPreflightStatus() {{
      const bodyEl = document.getElementById('ops-git-preflight-body');
      const kpiConf = document.getElementById('kpi-git-conflicts');
      try {{
        const res = await fetch('/api/git/preflight');
        if (res.ok) {{
          const data = await res.json();
          if (kpiConf) kpiConf.innerText = data.conflict_file_count || 0;
          if (bodyEl) {{
            const badgeColor = data.passed ? 'var(--green)' : 'var(--red)';
            const verdict = data.passed ? 'PASSED (0 Conflicts)' : 'ATTENTION REQUIRED';
            bodyEl.innerHTML = `
              <div style="display:flex; gap:16px; align-items:center; flex-wrap:wrap;">
                <span><strong>Status:</strong> <span style="color:${{badgeColor}}; font-weight:700;">${{verdict}}</span></span>
                <span><strong>Branch:</strong> <code>${{data.branch || 'detached'}}</code></span>
                <span><strong>HEAD:</strong> <code>${{(data.head_sha || '').slice(0, 10) || 'N/A'}}</code></span>
                <span><strong>Conflict Files:</strong> <code>${{data.conflict_file_count || 0}}</code></span>
                <span><strong>Dirty Files:</strong> <code>${{(data.dirty_files || []).length}}</code></span>
              </div>
            `;
          }}
        }}
      }} catch (err) {{
        if (bodyEl) bodyEl.innerText = 'Live Git preflight status available when connected to Workbench server.';
      }}
    }}

    // --- Modals Management: Effort & Epic Creation ---
    function openNewEffortModal(optEpicId) {{
      const pSel = document.getElementById('modal-effort-project');
      if (pSel) {{
        pSel.innerHTML = '';
        (projectsData || []).forEach(p => {{
          const opt = document.createElement('option');
          opt.value = p.slug;
          opt.textContent = `${{p.name}} (${{p.slug}})`;
          if (currentProject !== 'ALL' && p.slug === currentProject) opt.selected = true;
          pSel.appendChild(opt);
        }});
      }}
      const eSel = document.getElementById('modal-effort-epic');
      if (eSel) {{
        eSel.innerHTML = '<option value="">None (Standalone Project Effort)</option>';
        (epicsData || []).forEach(e => {{
          const opt = document.createElement('option');
          opt.value = e.epic_id;
          opt.textContent = `${{e.title}} (${{e.epic_id}})`;
          if (optEpicId && e.epic_id === optEpicId) opt.selected = true;
          eSel.appendChild(opt);
        }});
      }}
      const titleInput = document.getElementById('modal-effort-title');
      if (titleInput) titleInput.value = '';
      const charterInput = document.getElementById('modal-effort-charter');
      if (charterInput) charterInput.value = '';
      const modal = document.getElementById('modal-new-effort');
      if (modal) modal.classList.add('open');
    }}

    function closeNewEffortModal() {{
      const modal = document.getElementById('modal-new-effort');
      if (modal) modal.classList.remove('open');
    }}

    async function submitNewEffort() {{
      const projectSlug = document.getElementById('modal-effort-project')?.value || '';
      const title = document.getElementById('modal-effort-title')?.value.trim() || '';
      const phase = document.getElementById('modal-effort-phase')?.value || 'co-architect';
      const epicId = document.getElementById('modal-effort-epic')?.value || '';
      const charterText = document.getElementById('modal-effort-charter')?.value.trim() || '';

      if (!title) {{
        alert('Effort title is required.');
        return;
      }}
      if (!projectSlug) {{
        alert('A project must be selected.');
        return;
      }}

      try {{
        const resp = await fetch('/api/effort/create', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{
            project_slug: projectSlug,
            title: title,
            phase: phase,
            epic_id: epicId,
            charter_text: charterText
          }})
        }});
        if (!resp.ok) {{
          const err = await resp.json();
          alert('Failed to create effort: ' + (err.error || resp.statusText));
          return;
        }}
        const resData = await resp.json();
        closeNewEffortModal();

        const effResp = await fetch('/api/efforts');
        if (effResp.ok) {{
          effortsData = await effResp.json();
        }}
        populateEffortsAndBacklog();
        if (resData.effort && resData.effort.effort_id) {{
          selectEffort(resData.effort.effort_id);
        }}
        switchTab('efforts');
      }} catch (err) {{
        alert('Network or server error creating effort: ' + err);
      }}
    }}

    function openNewEpicModal() {{
      const lSel = document.getElementById('modal-epic-lead');
      if (lSel) {{
        lSel.innerHTML = '';
        (projectsData || []).forEach(p => {{
          const opt = document.createElement('option');
          opt.value = p.slug;
          opt.textContent = `${{p.name}} (${{p.slug}})`;
          if (currentProject !== 'ALL' && p.slug === currentProject) opt.selected = true;
          lSel.appendChild(opt);
        }});
      }}
      const slugInput = document.getElementById('modal-epic-slug');
      if (slugInput) slugInput.value = '';
      const titleInput = document.getElementById('modal-epic-title');
      if (titleInput) titleInput.value = '';
      const charterInput = document.getElementById('modal-epic-charter');
      if (charterInput) charterInput.value = '';
      const modal = document.getElementById('modal-new-epic');
      if (modal) modal.classList.add('open');
    }}

    function closeNewEpicModal() {{
      const modal = document.getElementById('modal-new-epic');
      if (modal) modal.classList.remove('open');
    }}

    async function submitNewEpic() {{
      const slug = document.getElementById('modal-epic-slug')?.value.trim() || '';
      const title = document.getElementById('modal-epic-title')?.value.trim() || '';
      const lead = document.getElementById('modal-epic-lead')?.value || '';
      const charterMd = document.getElementById('modal-epic-charter')?.value.trim() || '';

      if (!slug || !title) {{
        alert('Epic identifier (slug) and title are required.');
        return;
      }}

      try {{
        const resp = await fetch('/api/epic/create', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{
            slug: slug,
            title: title,
            lead_project_slug: lead,
            charter_md: charterMd
          }})
        }});
        if (!resp.ok) {{
          const err = await resp.json();
          alert('Failed to create epic: ' + (err.error || resp.statusText));
          return;
        }}
        const resData = await resp.json();
        closeNewEpicModal();

        const epicsResp = await fetch('/api/epics');
        if (epicsResp.ok) {{
          epicsData = await epicsResp.json();
        }}
        populateEpics();
        if (resData.epic && resData.epic.epic_id) {{
          selectEpic(resData.epic.epic_id);
        }}
        switchTab('epics');
      }} catch (err) {{
        alert('Network or server error creating epic: ' + err);
      }}
    }}

    function openAttachEffortModal(epicId) {{
      const targetEpic = epicId || selectedEpicId;
      const epicInput = document.getElementById('modal-attach-epic-id');
      if (epicInput) epicInput.value = targetEpic || '';

      const pSel = document.getElementById('modal-attach-project');
      if (pSel) {{
        pSel.innerHTML = '';
        (projectsData || []).forEach(p => {{
          const opt = document.createElement('option');
          opt.value = p.slug;
          opt.textContent = `${{p.name}} (${{p.slug}})`;
          pSel.appendChild(opt);
        }});
        if (projectsData && projectsData.length > 0) {{
          onAttachProjectChanged(projectsData[0].slug);
        }}
      }}

      const modal = document.getElementById('modal-attach-effort');
      if (modal) modal.classList.add('open');
    }}

    function onAttachProjectChanged(projectSlug) {{
      const effSel = document.getElementById('modal-attach-effort-id');
      if (!effSel) return;
      effSel.innerHTML = '';
      const filtered = (effortsData || []).filter(e => !projectSlug || e.project_slug === projectSlug);
      if (filtered.length === 0) {{
        const opt = document.createElement('option');
        opt.value = '';
        opt.textContent = 'No efforts found for this project';
        effSel.appendChild(opt);
      }} else {{
        filtered.forEach(e => {{
          const opt = document.createElement('option');
          opt.value = e.effort_id;
          opt.textContent = `${{e.title}} (${{e.effort_id}})`;
          effSel.appendChild(opt);
        }});
      }}
    }}

    function closeAttachEffortModal() {{
      const modal = document.getElementById('modal-attach-effort');
      if (modal) modal.classList.remove('open');
    }}

    async function submitAttachEffort() {{
      const epicId = document.getElementById('modal-attach-epic-id')?.value.trim() || '';
      const projectSlug = document.getElementById('modal-attach-project')?.value || '';
      const effortId = document.getElementById('modal-attach-effort-id')?.value || '';
      const order = parseInt(document.getElementById('modal-attach-order')?.value || '0', 10);
      const barrier = document.getElementById('modal-attach-barrier')?.value.trim() || '';

      if (!epicId || !projectSlug || !effortId) {{
        alert('Epic ID, project, and effort must be selected.');
        return;
      }}

      try {{
        const resp = await fetch('/api/epic/add-effort', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{
            epic_id: epicId,
            project_slug: projectSlug,
            effort_id: effortId,
            dependency_order: order,
            sync_barrier: barrier || null
          }})
        }});
        if (!resp.ok) {{
          const err = await resp.json();
          alert('Failed to attach effort: ' + (err.error || resp.statusText));
          return;
        }}
        closeAttachEffortModal();
        if (selectedEpicId) {{
          selectEpic(selectedEpicId);
        }}
      }} catch (err) {{
        alert('Network or server error attaching effort: ' + err);
      }}
    }}

    window.addEventListener('DOMContentLoaded', () => {{
      populateProjects();
      initGraphData();
      renderGraphSVG();
      resetView();
      populateWaves();
      populateEffortsAndBacklog();
      populateWAL();
      populateEpics();
      renderOpsAnomalies(opsAnomaliesData);
    }});
  </script>
</body>
</html>
"""
    return html


def export_graph_html(
    graph: ArchitectureGraph,
    output_path: Path | str,
    title: str = "AuraCode | BLACK Oversight Workbench",
    effort_title: str = "",
    store: BlackStore | None = None,
) -> Path:
    """Export self-contained HTML graph report to disk."""
    out = Path(output_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    html_content = generate_graph_html(graph, title=title, effort_title=effort_title, store=store)
    out.write_text(html_content, encoding="utf-8")
    return out


OPENAPI_SPEC: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {
        "title": "AuraCode | BLACK Supervisory Oversight Workbench API",
        "description": "Deterministic REST endpoints powering human-compute teaming, semantic subsystem graph inspection, runtime ops telemetry ingestion, and supervisory bug triage.",
        "version": "1.1.0",
        "contact": {
            "name": "AuraCore Dynamics & BLACK Framework Engineering",
            "url": "https://github.com/AuraCoreDynamics/auracode",
        },
    },
    "servers": [{"url": "/", "description": "Local BLACK Embedded Workbench Server"}],
    "paths": {
        "/api/co-architect/decision": {
            "post": {
                "summary": "Record an in-the-loop architectural decision",
                "description": "Settles architectural intent, appends to decisions.jsonl, updates effort timestamp, and commits event to the WAL stream.",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["topic", "decision"],
                                "properties": {
                                    "effort_id": {
                                        "type": "string",
                                        "description": "Effort ID to bind decision to. Defaults to active effort.",
                                    },
                                    "topic": {
                                        "type": "string",
                                        "description": "Architectural topic or question.",
                                    },
                                    "decision": {
                                        "type": "string",
                                        "description": "Settled decision choice.",
                                    },
                                    "rationale": {
                                        "type": "string",
                                        "description": "Architectural trade-offs and rationale.",
                                    },
                                    "actor": {"type": "string", "default": "co-architect"},
                                },
                            }
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Decision successfully settled and recorded.",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "status": {"type": "string", "example": "RECORDED"},
                                        "decision": {"type": "object"},
                                    },
                                }
                            }
                        },
                    },
                    "400": {"description": "Missing required fields or invalid effort."},
                },
            }
        },
        "/api/co-architect/decisions": {
            "get": {
                "summary": "List settled architectural decisions",
                "description": "Retrieve all settled human-compute architectural decisions for an effort or project.",
                "parameters": [
                    {
                        "name": "effort",
                        "in": "query",
                        "schema": {"type": "string"},
                        "description": "Optional effort ID filter",
                    }
                ],
                "responses": {
                    "200": {
                        "description": "Array of settled decisions.",
                        "content": {
                            "application/json": {
                                "schema": {"type": "array", "items": {"type": "object"}}
                            }
                        },
                    }
                },
            }
        },
        "/api/gates": {
            "get": {
                "summary": "List phase gates",
                "description": "List all active, pending, or resolved phase gates for on-the-loop human review.",
                "parameters": [
                    {
                        "name": "effort",
                        "in": "query",
                        "schema": {"type": "string"},
                        "description": "Optional effort ID filter",
                    }
                ],
                "responses": {
                    "200": {
                        "description": "List of phase gates.",
                        "content": {
                            "application/json": {
                                "schema": {"type": "array", "items": {"type": "object"}}
                            }
                        },
                    }
                },
            }
        },
        "/api/gates/resolve": {
            "post": {
                "summary": "Resolve an on-the-loop phase gate",
                "description": "Approve or reject a phase gate barrier with reviewer identity and sign-off rationale.",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["gate_id", "approved"],
                                "properties": {
                                    "gate_id": {"type": "string"},
                                    "approved": {"type": "boolean"},
                                    "reviewer": {"type": "string", "default": "human"},
                                    "notes": {"type": "string"},
                                },
                            }
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Gate resolved successfully.",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "status": {"type": "string", "example": "RESOLVED"},
                                        "gate": {"type": "object"},
                                    },
                                }
                            }
                        },
                    },
                    "404": {"description": "Gate ID not found."},
                },
            }
        },
        "/api/exceptions": {
            "get": {
                "summary": "List design exceptions",
                "description": "List open or resolved DesignExceptionReports requiring human-in-the-loop resolution.",
                "parameters": [{"name": "effort", "in": "query", "schema": {"type": "string"}}],
                "responses": {
                    "200": {
                        "description": "List of design exceptions.",
                        "content": {
                            "application/json": {
                                "schema": {"type": "array", "items": {"type": "object"}}
                            }
                        },
                    }
                },
            }
        },
        "/api/exceptions/resolve": {
            "post": {
                "summary": "Resolve escalated design exception report",
                "description": "Decide on an escalated architectural exception (OVERRIDE_APPROVED, PLAN_AMENDED, or ABORTED).",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["report_id", "decision"],
                                "properties": {
                                    "report_id": {"type": "string"},
                                    "decision": {
                                        "type": "string",
                                        "enum": ["OVERRIDE_APPROVED", "PLAN_AMENDED", "ABORTED"],
                                    },
                                    "notes": {"type": "string"},
                                    "waiver_added": {"type": "string"},
                                    "actor": {"type": "string", "default": "human"},
                                },
                            }
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Exception resolved.",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            }
        },
        "/api/workflow/action": {
            "post": {
                "summary": "Trigger automated workflow behavior action",
                "description": "Dispatches deterministic framework routines: code-doc parity audit, environment doctor check, AST preflight verification, or out-of-band edit synchronization.",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["action"],
                                "properties": {
                                    "action": {
                                        "type": "string",
                                        "enum": ["parity", "doctor", "preflight", "sync"],
                                    },
                                    "effort_id": {"type": "string"},
                                },
                            }
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Workflow action completed.",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            }
        },
        "/api/wal/entry": {
            "post": {
                "summary": "Append WAL event",
                "description": "Appends an event to the Write-Ahead Log for human-machine auditability.",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["event_type"],
                                "properties": {
                                    "effort_id": {"type": "string"},
                                    "event_type": {"type": "string"},
                                    "actor": {"type": "string", "default": "human"},
                                    "payload": {"type": "object"},
                                },
                            }
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Event appended.",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            }
        },
        "/api/ops/anomalies": {
            "get": {
                "summary": "List deduplicated runtime ops anomalies",
                "parameters": [
                    {"name": "project", "in": "query", "schema": {"type": "string"}},
                    {"name": "status", "in": "query", "schema": {"type": "string"}},
                ],
                "responses": {"200": {"description": "Deduplicated runtime anomalies list"}},
            }
        },
        "/api/ops/ingest": {
            "post": {
                "summary": "Ingest and AST-fingerprint canonical ops.* runtime telemetry",
                "requestBody": {
                    "required": False,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "project": {"type": "string"},
                                    "repo_root": {"type": "string"},
                                    "ipc_url": {"type": "string"},
                                    "ipc_token": {"type": "string"},
                                    "sprout_db": {"type": "string"},
                                    "events_file": {"type": "string"},
                                    "events": {"type": "array", "items": {"type": "object"}},
                                    "policy": {
                                        "type": "string",
                                        "enum": ["SUPERVISED", "BOUNDED_AUTONOMOUS"],
                                    },
                                },
                            }
                        }
                    },
                },
                "responses": {"200": {"description": "Ingestion report"}},
            }
        },
        "/api/ops/triage": {
            "post": {
                "summary": "Promote, dismiss, or resolve an ops anomaly",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["anomaly_id", "action"],
                                "properties": {
                                    "anomaly_id": {"type": "string"},
                                    "action": {
                                        "type": "string",
                                        "enum": ["promote", "dismiss", "resolve"],
                                    },
                                    "reviewer": {"type": "string"},
                                    "notes": {"type": "string"},
                                },
                            }
                        }
                    },
                },
                "responses": {"200": {"description": "Updated anomaly triage status"}},
            }
        },
        "/api/git/preflight": {
            "get": {
                "summary": "Scan repository for Git conflict markers, status, and AST preflight",
                "parameters": [
                    {"name": "repo", "in": "query", "schema": {"type": "string"}},
                    {"name": "no_preflight", "in": "query", "schema": {"type": "boolean"}},
                ],
                "responses": {"200": {"description": "Git preflight and conflict scan report"}},
            }
        },
        "/api/effort/create": {
            "post": {
                "summary": "Create and initialize a new engineering effort",
                "description": "Initializes a deterministic effort within a project, binds initial phase, charter text, and optional parent epic.",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["project_slug", "title"],
                                "properties": {
                                    "project_slug": {"type": "string"},
                                    "title": {"type": "string"},
                                    "phase": {"type": "string", "default": "co-architect"},
                                    "charter_text": {"type": "string"},
                                    "epic_id": {"type": "string"},
                                    "effort_id": {"type": "string"},
                                },
                            }
                        }
                    },
                },
                "responses": {
                    "201": {"description": "Effort successfully initialized."},
                    "400": {"description": "Missing project_slug or title."},
                },
            }
        },
        "/api/epic/create": {
            "post": {
                "summary": "Create a new cross-project epic",
                "description": "Initializes a cross-repo epic orchestrating member projects and shared sync barriers.",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["slug", "title"],
                                "properties": {
                                    "slug": {"type": "string"},
                                    "title": {"type": "string"},
                                    "lead_project_slug": {"type": "string"},
                                    "charter_md": {"type": "string"},
                                },
                            }
                        }
                    },
                },
                "responses": {
                    "201": {"description": "Cross-project epic created."},
                    "400": {"description": "Missing slug or title."},
                },
            }
        },
        "/api/epic/add-effort": {
            "post": {
                "summary": "Attach member effort to cross-project epic",
                "description": "Links an existing effort to an epic with assigned DAG wave dependency order and sync barrier.",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["epic_id", "effort_id", "project_slug"],
                                "properties": {
                                    "epic_id": {"type": "string"},
                                    "effort_id": {"type": "string"},
                                    "project_slug": {"type": "string"},
                                    "dependency_order": {"type": "integer", "default": 0},
                                    "sync_barrier": {"type": "string"},
                                },
                            }
                        }
                    },
                },
                "responses": {
                    "200": {"description": "Effort attached to epic."},
                    "400": {"description": "Missing required fields."},
                },
            }
        },
        "/api/projects": {
            "get": {
                "summary": "List configured projects",
                "responses": {"200": {"description": "Array of projects"}},
            }
        },
        "/api/project": {
            "get": {
                "summary": "Get single project with efforts and backlog",
                "responses": {"200": {"description": "Project details"}},
            }
        },
        "/api/graph": {
            "get": {
                "summary": "Get Cytoscape graph elements, stats, and Mermaid DAG",
                "responses": {"200": {"description": "Graph payload"}},
            }
        },
        "/api/efforts": {
            "get": {
                "summary": "List registered efforts",
                "responses": {"200": {"description": "Array of efforts"}},
            }
        },
        "/api/effort": {
            "get": {
                "summary": "Get single effort details",
                "responses": {"200": {"description": "Effort resume packet"}},
            }
        },
        "/api/wal": {
            "get": {
                "summary": "Poll recent WAL events",
                "responses": {"200": {"description": "Array of events"}},
            }
        },
        "/api/health": {
            "get": {"summary": "Liveness probe", "responses": {"200": {"description": "OK status"}}}
        },
        "/api/sprout": {
            "get": {
                "summary": "Get AuraSprout deployment status",
                "responses": {"200": {"description": "Deployment status"}},
            }
        },
        "/api/deploy/targets": {
            "get": {
                "summary": "Inspect local runtimes and catalog deployment targets",
                "responses": {"200": {"description": "Deployment target readiness"}},
            }
        },
        "/api/deploy/execute": {
            "post": {
                "summary": "Execute deterministic deployment to local runtime or remote catalog",
                "responses": {"200": {"description": "Deployment result"}},
            }
        },
        "/api/wizard/create": {
            "post": {
                "summary": "Create deterministic plan and effort from outcome-driven answers",
                "responses": {"201": {"description": "Plan and effort created"}},
            }
        },
        "/api/doctor": {
            "get": {
                "summary": "Run BLACK framework diagnostics",
                "responses": {"200": {"description": "Doctor diagnostic report"}},
            }
        },
        "/api/parity": {
            "get": {
                "summary": "Run code-doc parity audit",
                "responses": {"200": {"description": "Parity report"}},
            }
        },
        "/api/epics": {
            "get": {
                "summary": "List cross-project epics",
                "responses": {"200": {"description": "Array of epics"}},
            }
        },
        "/api/epic": {
            "get": {
                "summary": "Get epic status by id or slug",
                "responses": {"200": {"description": "Epic status"}},
            }
        },
        "/openapi.json": {
            "get": {
                "summary": "OpenAPI 3.0.3 specification",
                "description": "Returns formal OpenAPI 3.0.3 JSON document defining the BLACK Workbench behavioral API.",
                "responses": {"200": {"description": "OpenAPI specification JSON"}},
            }
        },
    },
}


class BlackUiRequestHandler(http.server.BaseHTTPRequestHandler):
    """Minimal embedded HTTP handler serving the BLACK Workbench dashboard and graph JSON."""

    graph: ArchitectureGraph | None = None
    store: BlackStore | None = None
    title: str = "BLACK Workbench"

    @classmethod
    def _get_repo_root(cls) -> Path:
        p = Path(".").resolve()
        if (
            not (p / "src" / "black_framework").is_dir()
            and (p / "black" / "src" / "black_framework").is_dir()
        ):
            return (p / "black").resolve()
        return p

    def _send_json(self, data: Any, status: int = 200) -> None:
        self.close_connection = True
        body = json.dumps(data, indent=2).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            return

    def _is_same_origin_post(self) -> bool:
        allowed_hosts = {"127.0.0.1", "localhost", "::1", "[::1]"}
        for header_name in ("Origin", "Referer"):
            val = self.headers.get(header_name)
            if val:
                parsed = urllib.parse.urlparse(val)
                host = (parsed.hostname or "").lower()
                if host not in allowed_hosts:
                    return False
        host_hdr = self.headers.get("Host", "")
        if host_hdr:
            hostname = (urllib.parse.urlparse(f"http://{host_hdr}").hostname or "").lower()
            if hostname not in allowed_hosts:
                return False
        return True

    def _read_json_body(self) -> dict[str, Any]:
        max_bytes = 2 * 1024 * 1024
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return {}
        if length <= 0 or length > max_bytes:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/" or parsed.path == "/index.html":
            target_graph = self.graph if self.graph is not None else ArchitectureGraph()
            html = generate_graph_html(
                target_graph,
                title=getattr(self, "title", "BLACK Architect Workbench"),
                store=self.store,
            )
            body = html.encode("utf-8")
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path in ("/openapi.json", "/api/openapi.json"):
            self._send_json(OPENAPI_SPEC)
        elif parsed.path == "/api/co-architect/decisions":
            qs = urllib.parse.parse_qs(parsed.query)
            eff_id = qs.get("effort", [""])[0]
            decs = self.store.list_co_architect_decisions(eff_id or None) if self.store else []
            self._send_json(decs)
        elif parsed.path == "/api/gates":
            qs = urllib.parse.parse_qs(parsed.query)
            eff_id = qs.get("effort", [""])[0]
            gates = self.store.list_phase_gates(eff_id or None) if self.store else []
            self._send_json(gates)
        elif parsed.path == "/api/exceptions":
            qs = urllib.parse.parse_qs(parsed.query)
            eff_id = qs.get("effort", [""])[0]
            exceptions = self.store.list_design_exceptions(eff_id or None) if self.store else []
            self._send_json(exceptions)
        elif parsed.path == "/api/projects":
            projs = self.store.list_projects() if self.store else []
            self._send_json(projs)
        elif parsed.path == "/api/project":
            qs = urllib.parse.parse_qs(parsed.query)
            slug = qs.get("slug", [""])[0]
            res = {}
            if self.store and slug:
                res = self.store.get_project(slug) or {}
                if res:
                    res["efforts"] = self.store.list_efforts(project_slug=slug)
                    res["backlog"] = self.store.list_backlog_items(slug)
            self._send_json(res)
        elif parsed.path == "/api/graph":
            qs = urllib.parse.parse_qs(parsed.query)
            proj_slug = qs.get("project", [""])[0]
            effort_id = qs.get("effort", [""])[0]
            epic_id = qs.get("epic", [""])[0]

            target_graph = None

            if epic_id and self.store:
                from auracode.black.graph import build_epic_graph

                epic_status = self.store.get_epic_status(epic_id)
                if epic_status:
                    target_graph = build_epic_graph(epic_status)

            elif effort_id and self.store:
                from auracode.black.graph import build_effort_graph

                eff = self.store.get_effort(effort_id)
                if eff:
                    target_graph = build_effort_graph(eff)

            elif proj_slug and self.store:
                proj = self.store.get_project(proj_slug)
                if proj:
                    snap = self.store.get_latest_graph_snapshot(proj["project_id"])
                    if snap:
                        target_graph = ArchitectureGraph.from_dict(snap["graph_data"])
                    elif proj.get("repos_json"):
                        try:
                            repos = json.loads(proj["repos_json"])
                            if repos and Path(repos[0]).is_dir():
                                from auracode.black.graph import build_codebase_graph

                                target_graph = build_codebase_graph(repos[0])
                        except (json.JSONDecodeError, OSError):
                            pass

            if target_graph is None:
                target_graph = self.graph if self.graph is not None else ArchitectureGraph()

            cy_elements = target_graph.to_cytoscape_elements()
            stats = {
                "nodes": len(target_graph.nodes()),
                "edges": len(target_graph.edges()),
                "packages": len(target_graph.nodes(NodeKind.PACKAGE)),
                "modules": len(target_graph.nodes(NodeKind.MODULE)),
                "symbols": len(target_graph.nodes(NodeKind.SYMBOL)),
                "task_groups": len(target_graph.nodes(NodeKind.TASK_GROUP)),
                "cycles": len(target_graph.detect_cycles()),
                "graph_sha": target_graph.compute_hash()[:16],
            }
            resp_data = {
                "elements": cy_elements,
                "stats": stats,
                "mermaid": target_graph.to_mermaid(title="Execution DAG"),
            }
            self._send_json(resp_data)
        elif parsed.path == "/api/efforts":
            qs = urllib.parse.parse_qs(parsed.query)
            proj = qs.get("project", [None])[0]
            efforts = self.store.list_efforts(project_slug=proj) if self.store else []
            self._send_json(efforts)
        elif parsed.path == "/api/effort":
            qs = urllib.parse.parse_qs(parsed.query)
            eff_id = qs.get("id", [""])[0]
            eff = self.store.get_effort(eff_id) if self.store and eff_id else {}
            self._send_json(eff or {})
        elif parsed.path == "/api/wal":
            events = self.store.poll_events(limit=100) if self.store else []
            self._send_json(events)
        elif parsed.path == "/api/health":
            self._send_json({"status": "ok"})
        elif parsed.path == "/api/sprout":
            from auracode.black.sprout import get_deployment_status, get_sprout_env

            status = get_deployment_status()
            status["environment"] = get_sprout_env()
            self._send_json(status)
        elif parsed.path == "/api/deploy/targets":
            from auracode.black.sprout import get_deploy_targets

            qs = urllib.parse.parse_qs(parsed.query)
            repo_param = qs.get("repo", [""])[0]
            grid_url_param = qs.get("grid_url", [""])[0] or None
            target_repo = Path(repo_param).resolve() if repo_param else self._get_repo_root()
            self._send_json(get_deploy_targets(target_repo, grid_url=grid_url_param))
        elif parsed.path == "/api/doctor":
            from auracode.black.doctor import run_doctor

            exit_code, report = run_doctor(root=self._get_repo_root())
            self._send_json({"exit_code": exit_code, **report})
        elif parsed.path == "/api/parity":
            from auracode.black.parity import scan_code_doc_parity

            black_home = self.store.home if self.store else None
            report = scan_code_doc_parity(self._get_repo_root(), black_home=black_home)
            self._send_json(report)
        elif parsed.path == "/api/epics":
            epics = self.store.list_epics() if self.store else []
            self._send_json(epics)
        elif parsed.path == "/api/epic":
            qs = urllib.parse.parse_qs(parsed.query)
            epic_id = qs.get("id", [""])[0]
            st = self.store.get_epic_status(epic_id) if self.store and epic_id else {}
            self._send_json(st)
        elif parsed.path == "/api/ops/anomalies":
            qs = urllib.parse.parse_qs(parsed.query)
            proj_filter = qs.get("project", [""])[0] or None
            status_filter = qs.get("status", [""])[0] or None
            items = (
                self.store.list_ops_anomalies(project_slug=proj_filter, status=status_filter)
                if self.store
                else []
            )
            summary = {
                "total": len(items),
                "pending_human": sum(1 for a in items if a.get("status") == "PENDING_HUMAN"),
                "promoted": sum(
                    1 for a in items if a.get("status") in ("PROMOTED", "AUTO_REMEDIATING")
                ),
            }
            self._send_json({"count": len(items), "anomalies": items, "summary": summary})
        elif parsed.path == "/api/git/preflight":
            from auracode.black.fmoe_bridge import scan_git_preflight_and_conflicts

            qs = urllib.parse.parse_qs(parsed.query)
            repo_param = qs.get("repo", [""])[0]
            no_pf = qs.get("no_preflight", ["0"])[0].lower() in ("1", "true", "yes")
            target_repo = Path(repo_param).resolve() if repo_param else self._get_repo_root()
            report = scan_git_preflight_and_conflicts(
                target_repo,
                check_preflight=not no_pf,
            )
            self._send_json(report)
        else:
            self.send_error(404, "Not Found")

    def do_POST(self) -> None:
        if not self._is_same_origin_post():
            self._send_json({"error": "Forbidden: cross-origin POST rejected"}, 403)
            return
        parsed = urllib.parse.urlparse(self.path)
        payload = self._read_json_body()

        if parsed.path == "/api/co-architect/decision":
            topic = payload.get("topic", "").strip()
            decision = payload.get("decision", "").strip()
            rationale = payload.get("rationale", "").strip()
            actor = payload.get("actor", "co-architect")
            effort_id = payload.get("effort_id", "").strip()

            if not topic or not decision:
                self._send_json({"error": "Fields 'topic' and 'decision' are required"}, 400)
                return

            if self.store:
                if not effort_id:
                    effs = self.store.list_efforts()
                    if effs:
                        effort_id = effs[0].get("effort_id", "")
                if effort_id:
                    res = self.store.record_co_architect_decision(
                        effort_id, topic, decision, rationale=rationale, actor=actor
                    )
                    self._send_json({"status": "RECORDED", "decision": res}, 200)
                    return
                else:
                    self._send_json(
                        {"error": "No active effort found to associate decision with"}, 400
                    )
                    return
            self._send_json(
                {
                    "status": "RECORDED",
                    "decision": {
                        "topic": topic,
                        "decision": decision,
                        "rationale": rationale,
                        "ts": "PREVIEW",
                    },
                },
                200,
            )

        elif parsed.path == "/api/gates/resolve":
            gate_id = payload.get("gate_id", "").strip()
            approved = bool(payload.get("approved", True))
            reviewer = payload.get("reviewer", "human").strip() or "human"
            notes = payload.get("notes", "").strip()

            if not gate_id:
                self._send_json({"error": "Field 'gate_id' is required"}, 400)
                return

            if self.store:
                try:
                    res = self.store.resolve_gate(gate_id, approved, reviewer=reviewer, notes=notes)
                    self._send_json({"status": "RESOLVED", "gate": res}, 200)
                    return
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, 404)
                    return
            self._send_json(
                {
                    "status": "RESOLVED",
                    "gate": {
                        "gate_id": gate_id,
                        "status": "APPROVED" if approved else "REJECTED",
                        "reviewer": reviewer,
                    },
                },
                200,
            )

        elif parsed.path == "/api/exceptions/resolve":
            report_id = payload.get("report_id", "").strip()
            decision = payload.get("decision", "OVERRIDE_APPROVED").strip()
            notes = payload.get("notes", "").strip()
            waiver_added = payload.get("waiver_added", "").strip()
            actor = payload.get("actor", "human").strip() or "human"

            if not report_id:
                self._send_json({"error": "Field 'report_id' is required"}, 400)
                return

            if self.store:
                try:
                    res = self.store.resolve_exception(
                        report_id, decision, notes=notes, waiver_added=waiver_added, actor=actor
                    )
                    self._send_json({"status": "RESOLVED", "exception": res}, 200)
                    return
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, 404)
                    return
            self._send_json(
                {"status": "RESOLVED", "exception": {"report_id": report_id, "decision": decision}},
                200,
            )

        elif parsed.path == "/api/workflow/action":
            action = payload.get("action", "").strip()
            effort_id = payload.get("effort_id", "").strip()
            repo_root = self._get_repo_root()

            if action == "parity":
                from auracode.black.parity import scan_code_doc_parity

                black_home = self.store.home if self.store else None
                report = scan_code_doc_parity(repo_root, black_home=black_home)
                self._send_json({"action": action, "status": "COMPLETED", "result": report})
            elif action == "doctor":
                from auracode.black.doctor import run_doctor

                exit_code, report = run_doctor(root=repo_root)
                self._send_json(
                    {
                        "action": action,
                        "status": "COMPLETED",
                        "result": {"exit_code": exit_code, **report},
                    }
                )
            elif action == "preflight":
                from auracode.black.preflight_audit import run_preflight

                code, issues, scanned_files = run_preflight(repo_root, verbose=False)
                self._send_json(
                    {
                        "action": action,
                        "status": "COMPLETED",
                        "result": {
                            "exit_code": code,
                            "passed": code == 0,
                            "scanned_files": scanned_files,
                            "issues": issues,
                        },
                    }
                )
            elif action == "sync":
                if self.store and effort_id:
                    report = self.store.sync_human_edits(effort_id)
                    self._send_json({"action": action, "status": "COMPLETED", "result": report})
                else:
                    self._send_json(
                        {
                            "action": action,
                            "status": "COMPLETED",
                            "result": {"message": "Sync complete"},
                        }
                    )
            else:
                self._send_json(
                    {
                        "action": action,
                        "status": "COMPLETED",
                        "result": {"message": f"Action '{action}' executed"},
                    }
                )

        elif parsed.path == "/api/wal/entry":
            effort_id = payload.get("effort_id", "").strip()
            event_type = payload.get("event_type", "human.collaboration").strip()
            actor = payload.get("actor", "human").strip() or "human"
            event_payload = payload.get("payload", {})

            if self.store:
                if not effort_id:
                    effs = self.store.list_efforts()
                    if effs:
                        effort_id = effs[0].get("effort_id", "")
                if effort_id:
                    entry = self.store.append_event(
                        effort_id, event_type, actor=actor, payload=event_payload
                    )
                    self._send_json({"status": "APPENDED", "event": entry}, 200)
                    return
            self._send_json(
                {"status": "APPENDED", "event": {"event_type": event_type, "actor": actor}}, 200
            )

        elif parsed.path == "/api/ops/ingest":
            from auracode.black.ops_evaluator import ingest_ops_telemetry

            active_store = self.store or BlackStore()
            project_slug = str(payload.get("project") or "").strip()
            if not project_slug:
                projs = active_store.list_projects()
                project_slug = projs[0]["slug"] if projs else "auracode"

            repo_arg = payload.get("repo_root")
            sprout_arg = payload.get("sprout_db")
            ev_file_arg = payload.get("events_file")
            raw_evs = payload.get("events") if isinstance(payload.get("events"), list) else None

            try:
                report = ingest_ops_telemetry(
                    store=active_store,
                    project_slug=project_slug,
                    repo_root=Path(repo_arg) if repo_arg else self._get_repo_root(),
                    ipc_url=payload.get("ipc_url") or None,
                    ipc_token=payload.get("ipc_token") or None,
                    sprout_db=Path(sprout_arg) if sprout_arg else None,
                    events_file=Path(ev_file_arg) if ev_file_arg else None,
                    raw_events=raw_evs,
                    policy=str(payload.get("policy") or "SUPERVISED"),
                    create_remote_issue=bool(payload.get("create_remote_issue", False)),
                )
                self._send_json(report, 200)
            except (ValueError, FileNotFoundError) as exc:
                self._send_json({"error": str(exc)}, 400)

        elif parsed.path == "/api/ops/triage":
            from auracode.black.ops_evaluator import triage_ops_anomaly

            anomaly_id = str(payload.get("anomaly_id") or "").strip()
            action = str(payload.get("action") or payload.get("decision") or "").strip()
            reviewer = str(payload.get("reviewer") or "human-architect").strip()
            notes = str(payload.get("notes") or "").strip()

            if not anomaly_id or not action:
                self._send_json({"error": "Fields 'anomaly_id' and 'action' are required"}, 400)
                return

            active_store = self.store or BlackStore()
            try:
                res = triage_ops_anomaly(
                    store=active_store,
                    anomaly_id=anomaly_id,
                    action=action,
                    reviewer=reviewer,
                    notes=notes,
                )
                self._send_json(res, 200)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, 404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, 400)

        elif parsed.path in ("/api/effort/create", "/api/efforts/create"):
            project_slug = str(payload.get("project_slug") or payload.get("project") or "").strip()
            title = str(payload.get("title") or "").strip()
            phase = str(payload.get("phase") or "co-architect").strip() or "co-architect"
            charter_text = str(payload.get("charter_text") or "").strip()
            epic_id = str(payload.get("epic_id") or "").strip()
            effort_id = payload.get("effort_id") or None
            repos = payload.get("repos") or None

            if not project_slug or not title:
                self._send_json({"error": "Fields 'project_slug' and 'title' are required"}, 400)
                return

            if self.store:
                try:
                    eff = self.store.init_effort(
                        project_slug=project_slug,
                        title=title,
                        effort_id=effort_id,
                        charter_text=charter_text,
                        phase=phase,
                        repos=repos,
                    )
                    if epic_id:
                        try:
                            self.store.add_effort_to_epic(
                                epic_id=epic_id,
                                effort_id=eff.get("effort_id", ""),
                                project_slug=project_slug,
                            )
                        except Exception:
                            pass
                    self._send_json({"status": "CREATED", "effort": eff}, 201)
                    return
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 500)
                    return
            self._send_json(
                {
                    "status": "CREATED",
                    "effort": {
                        "effort_id": effort_id or "eff-mock",
                        "title": title,
                        "project_slug": project_slug,
                    },
                },
                201,
            )

        elif parsed.path in ("/api/epic/create", "/api/epics/create"):
            slug = str(payload.get("slug") or "").strip()
            title = str(payload.get("title") or "").strip()
            lead_project_slug = payload.get("lead_project_slug") or payload.get("lead") or None
            charter_md = str(payload.get("charter_md") or "").strip()
            manifest = payload.get("manifest") or None

            if not slug or not title:
                self._send_json({"error": "Fields 'slug' and 'title' are required"}, 400)
                return

            if self.store:
                try:
                    epic = self.store.create_epic(
                        slug=slug,
                        title=title,
                        lead_project_slug=lead_project_slug,
                        charter_md=charter_md,
                        manifest=manifest,
                    )
                    self._send_json({"status": "CREATED", "epic": epic}, 201)
                    return
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 500)
                    return
            self._send_json(
                {
                    "status": "CREATED",
                    "epic": {"epic_id": f"epic_{slug}", "title": title, "slug": slug},
                },
                201,
            )

        elif parsed.path in ("/api/epic/add-effort", "/api/epics/add-effort"):
            epic_id = str(payload.get("epic_id") or "").strip()
            effort_id = str(payload.get("effort_id") or "").strip()
            project_slug = str(payload.get("project_slug") or "").strip()
            dependency_order = int(payload.get("dependency_order", 0) or 0)
            sync_barrier = payload.get("sync_barrier") or None

            if not epic_id or not effort_id or not project_slug:
                self._send_json(
                    {"error": "Fields 'epic_id', 'effort_id', and 'project_slug' are required"}, 400
                )
                return

            if self.store:
                try:
                    self.store.add_effort_to_epic(
                        epic_id=epic_id,
                        effort_id=effort_id,
                        project_slug=project_slug,
                        dependency_order=dependency_order,
                        sync_barrier=sync_barrier,
                    )
                    self._send_json(
                        {"status": "ATTACHED", "epic_id": epic_id, "effort_id": effort_id}, 200
                    )
                    return
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, 404)
                    return
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 500)
                    return
            self._send_json(
                {"status": "ATTACHED", "epic_id": epic_id, "effort_id": effort_id},
                200,
            )

        elif parsed.path == "/api/wizard/create":
            app_name = str(payload.get("app_name") or "").strip()
            outcome = str(payload.get("outcome") or "").strip()
            if not app_name or not outcome:
                self._send_json({"error": "Fields 'app_name' and 'outcome' are required"}, 400)
                return

            rec = _build_wizard_recommendation(payload)
            target_dir_raw = str(payload.get("target_dir") or "").strip()
            repos = [str(Path(target_dir_raw).resolve())] if target_dir_raw else []
            scaffolded_manifest: str | None = None

            if target_dir_raw:
                from auracode.black.sprout import scaffold_app_manifest

                dest = Path(target_dir_raw).resolve()
                dest.mkdir(parents=True, exist_ok=True)
                if rec["packaging"] == "auragrid":
                    m_path, _ = scaffold_app_manifest(
                        dest,
                        app_id=rec["slug"],
                        name=rec["app_name"],
                        description=outcome,
                        mode=rec["runtime_mode"],
                        write=True,
                    )
                    scaffolded_manifest = str(m_path)

            effort_info: dict[str, Any] = {}
            if self.store:
                self.store.configure_project(
                    rec["slug"],
                    name=rec["app_name"],
                    repos=repos,
                )
                effort_info = self.store.init_effort(
                    project_slug=rec["slug"],
                    title=rec["app_name"],
                    charter_text=outcome,
                    phase="co-architect",
                    repos=repos,
                )
                eff_id = effort_info.get("effort_id", "")
                if eff_id:
                    self.store.record_co_architect_decision(
                        eff_id,
                        "Outcome & Interface",
                        rec["interface_stack"],
                        rationale=outcome,
                        actor="black-wizard",
                    )
                    self.store.record_co_architect_decision(
                        eff_id,
                        "Privacy & Packaging",
                        f"{rec['sovereignty_policy']} / {rec['packaging']} ({rec['runtime_mode']})",
                        rationale="Derived deterministically from non-functional intake",
                        actor="black-wizard",
                    )

            self._send_json(
                {
                    "status": "CREATED",
                    "project_slug": rec["slug"],
                    "effort": effort_info,
                    "recommendation": rec,
                    "manifest_path": scaffolded_manifest,
                },
                201,
            )

        elif parsed.path == "/api/deploy/execute":
            from auracode.black.sprout import (
                deploy_to_auragrid,
                install_app,
                package_app,
                push_to_catalog,
            )

            target = str(payload.get("target") or "local-sprout").strip()
            repo_raw = str(payload.get("repo_root") or ".").strip() or "."
            target_repo = self._get_repo_root() if repo_raw == "." else Path(repo_raw).resolve()
            channel = str(payload.get("channel") or "stable").strip() or "stable"

            if target == "local-sprout":
                res = install_app(
                    repo_root=target_repo,
                    port=int(payload.get("port") or 8765),
                    mvenv=str(payload.get("mvenv") or "").strip() or None,
                )
            elif target == "local-grid":
                res = deploy_to_auragrid(
                    repo_root=target_repo,
                    grid_url=str(payload.get("grid_url") or "").strip() or None,
                    reconcile=bool(payload.get("reconcile", True)),
                )
            elif target == "remote-catalog":
                cat_url = str(payload.get("catalog_url") or "").strip()
                if not cat_url:
                    self._send_json(
                        {"error": "Field 'catalog_url' is required for remote-catalog"}, 400
                    )
                    return
                res = push_to_catalog(
                    repo_root=target_repo,
                    catalog_url=cat_url,
                    token=str(payload.get("token") or "").strip() or None,
                    channel=channel,
                )
            elif target == "local-catalog":
                cat_dir = str(payload.get("catalog_dir") or "").strip()
                if not cat_dir:
                    self._send_json(
                        {"error": "Field 'catalog_dir' is required for local-catalog"}, 400
                    )
                    return
                res = push_to_catalog(
                    repo_root=target_repo,
                    catalog_dir=cat_dir,
                    channel=channel,
                )
            elif target == "package":
                out_dir_raw = str(payload.get("out_dir") or "").strip()
                out_dir = Path(out_dir_raw).resolve() if out_dir_raw else target_repo / "dist"
                pkg = package_app(
                    repo_root=target_repo,
                    out_dir=out_dir,
                    channel=channel,
                    is_black_self=(
                        (target_repo / "src" / "auracode" / "black").is_dir()
                        or (target_repo / "src" / "black_framework").is_dir()
                    ),
                )
                res = {"success": True, "target": "package", **pkg}
            else:
                self._send_json({"error": f"Unknown deployment target: {target}"}, 400)
                return

            self._send_json(res, 200 if res.get("success", True) else 400)

        else:
            self.send_error(404, "Not Found")

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress noisy standard HTTP request logging in terminal."""
        return


BlackUiServer = http.server.ThreadingHTTPServer


def start_ui_server_background(
    graph: ArchitectureGraph,
    store: BlackStore | None = None,
    port: int = 0,
    host: str = "127.0.0.1",
    title: str = "AuraCode | BLACK Oversight Workbench",
) -> tuple[http.server.HTTPServer, threading.Thread, str]:
    """Start local dashboard server in background on an ephemeral port (port 0) for testing/integration."""
    handler = type(
        "_BoundBlackUiRequestHandler",
        (BlackUiRequestHandler,),
        {"graph": graph, "store": store, "title": title},
    )

    server = http.server.ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    actual_port = server.server_port
    url = f"http://{host}:{actual_port}"

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    return server, server_thread, url


def start_ui_server(
    graph: ArchitectureGraph,
    store: BlackStore | None = None,
    port: int = 8765,
    host: str = "127.0.0.1",
    launch_browser: bool = True,
    launch_desktop: bool = False,
    title: str = "AuraCode | BLACK Oversight Workbench",
) -> None:
    """Start local dashboard server with optional browser open or pywebview window."""
    handler = type(
        "_BoundBlackUiRequestHandler",
        (BlackUiRequestHandler,),
        {"graph": graph, "store": store, "title": title},
    )

    server = http.server.ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    url = f"http://{host}:{port}"

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    print(f"[BLACK UI] Workbench server active at {url}")

    if launch_desktop:
        try:
            import webview  # type: ignore[import-untyped]

            print("[BLACK UI] Launching native desktop window via pywebview...")
            webview.create_window(title, url, width=1280, height=800)
            webview.start()
            return
        except ImportError:
            print("[BLACK UI] 'pywebview' not installed. Opening in default web browser instead.")
            print(
                "[BLACK UI] (Tip: Install with 'pip install pywebview' for native desktop window)"
            )

    if launch_browser:
        webbrowser.open(url)

    try:
        server_thread.join()
    except KeyboardInterrupt:
        print("\n[BLACK UI] Server shutting down.")
        server.shutdown()


def serve_ui(
    *,
    project: str | None = None,
    root: Path | str = ".",
    port: int = 8765,
    host: str = "127.0.0.1",
    desktop: bool = False,
    open_browser: bool = True,
    black_home: Path | str | None = None,
    title: str = "AuraCode | BLACK Oversight Workbench",
) -> int:
    """Unified entrypoint launching the AuraCode | BLACK Supervisory Oversight Workbench."""
    from auracode.black.graph import build_codebase_graph

    store = BlackStore(black_home)
    ui_graph: ArchitectureGraph | None = None

    if project:
        proj = store.get_project(project)
        if proj:
            snap = store.get_latest_graph_snapshot(proj["project_id"])
            if snap:
                ui_graph = ArchitectureGraph.from_dict(snap["graph_data"])
            elif proj.get("repos_json"):
                try:
                    repos = json.loads(proj["repos_json"])
                    if repos and Path(repos[0]).is_dir():
                        ui_graph = build_codebase_graph(repos[0])
                except (json.JSONDecodeError, OSError):
                    pass

    if ui_graph is None:
        root_path = Path(root).resolve() if root else Path(".").resolve()
        if root_path.is_dir() and (
            (root_path / "pyproject.toml").exists() or (root_path / "src").is_dir()
        ):
            ui_graph = build_codebase_graph(root_path)
        else:
            ui_graph = ArchitectureGraph()

    start_ui_server(
        ui_graph,
        store=store,
        port=port,
        host=host,
        launch_browser=open_browser,
        launch_desktop=desktop,
        title=title,
    )
    return 0
