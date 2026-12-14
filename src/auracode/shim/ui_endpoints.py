"""Mission Command UI REST and WebSocket endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from auracode.git.conflict_resolver import ConflictMarkerParser, MergeConflictResolver

logger = logging.getLogger(__name__)


async def events_websocket_handler(request: web.Request) -> web.WebSocketResponse:
    """Stream live telemetry events from MissionEventBus over WebSocket."""
    ws = web.WebSocketResponse()
    await ws.prepare(request)

    engine = request.app.get("engine")
    event_bus = getattr(engine, "event_bus", None)

    if not event_bus:
        await ws.send_json(
            {"type": "system.notice", "payload": {"message": "MissionEventBus not initialized."}}
        )
        await ws.close()
        return ws

    # Send recent historical events for immediate client hydration
    recent_events = event_bus.get_recent_events(limit=50)
    for evt in recent_events:
        await ws.send_str(json.dumps(evt))

    async def _stream_events() -> None:
        try:
            async for evt in event_bus.subscribe():
                if ws.closed:
                    break
                await ws.send_str(json.dumps(evt))
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        except Exception as exc:
            logger.debug(f"Event streaming error: {exc}")

    stream_task = asyncio.create_task(_stream_events())

    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                # Echo ping or command messages if needed
                if msg.data == "ping":
                    await ws.send_str(json.dumps({"type": "pong"}))
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.ERROR):
                break
    finally:
        stream_task.cancel()
        try:
            await stream_task
        except asyncio.CancelledError:
            pass

    return ws


async def fleet_workspaces_handler(request: web.Request) -> web.Response:
    """Manage and list multi-workspace fleet (GET, POST, DELETE)."""
    from auracode.engine.fleet_manager import FleetWorkspaceManager

    fleet_mgr: FleetWorkspaceManager | None = request.app.get("fleet_manager")
    if fleet_mgr is None:
        fleet_mgr = FleetWorkspaceManager()

    if request.method == "POST":
        try:
            body = await request.json()
            target_path = body.get("path")
            if not target_path:
                return web.json_response({"error": "Missing 'path' parameter"}, status=400)
            res = fleet_mgr.register(target_path)
            return web.json_response({"success": True, "workspace": res})
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    if request.method == "DELETE":
        try:
            body = await request.json()
            target_path = body.get("path")
            if not target_path:
                return web.json_response({"error": "Missing 'path' parameter"}, status=400)
            ok = fleet_mgr.unregister(target_path)
            return web.json_response({"success": ok})
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    workspaces = await fleet_mgr.list_workspaces()
    return web.json_response({"workspaces": workspaces})


async def fleet_conflicts_get_handler(request: web.Request) -> web.Response:
    """GET /api/fleet/conflicts — scan for files with active merge conflicts."""
    workspace_param = request.query.get("workspace", ".")
    root_p = Path(workspace_param).resolve()
    conflicted_paths = ConflictMarkerParser.find_conflicted_files(str(root_p))

    conflicts_data = []
    for p in conflicted_paths:
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
            blocks = ConflictMarkerParser.parse_text(content)
            conflicts_data.append(
                {
                    "file": str(p),
                    "relative_file": str(p.relative_to(root_p)),
                    "block_count": len(blocks),
                    "blocks": [
                        {
                            "start_line": b.start_line,
                            "end_line": b.end_line,
                            "ours_label": b.ours_label,
                            "ours_content": b.ours_content,
                            "theirs_label": b.theirs_label,
                            "theirs_content": b.theirs_content,
                            "base_content": b.base_content,
                        }
                        for b in blocks
                    ],
                }
            )
        except Exception as exc:
            logger.debug(f"Error parsing conflict in {p}: {exc}")

    return web.json_response({"conflicts": conflicts_data})


async def fleet_conflicts_resolve_handler(request: web.Request) -> web.Response:
    """POST /api/fleet/conflicts — resolve merge conflicts via AI synthesizer."""
    engine = request.app.get("engine")
    if not engine:
        return web.json_response({"error": "Engine not initialized"}, status=500)

    try:
        body: dict[str, Any] = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    target_file = body.get("file")
    resolve_all = body.get("all", False)
    workspace = body.get("workspace") or "."
    ws_base = Path(workspace).resolve()

    journal = getattr(engine, "_journal", None)
    resolver = MergeConflictResolver(engine, journal=journal)

    if target_file:
        target_p = (ws_base / target_file).resolve()
        try:
            target_p.relative_to(ws_base)
        except ValueError:
            return web.json_response(
                {"success": False, "message": "Target file path escapes workspace"},
                status=400,
            )
        success, msg = await resolver.resolve_file(target_p)
        return web.json_response(
            {"success": success, "message": msg, "resolved_count": 1 if success else 0}
        )

    if resolve_all:
        conflicted = ConflictMarkerParser.find_conflicted_files(str(ws_base))
        resolved_count = 0
        messages = []
        for p in conflicted:
            ok, msg = await resolver.resolve_file(p)
            if ok:
                resolved_count += 1
            messages.append(f"{p.name}: {msg}")
        return web.json_response(
            {
                "success": resolved_count > 0 or not conflicted,
                "resolved_count": resolved_count,
                "total_conflicted": len(conflicted),
                "messages": messages,
            }
        )

    return web.json_response({"error": "Must specify 'file' or 'all': true"}, status=400)


async def fleet_rollback_handler(request: web.Request) -> web.Response:
    """POST /api/fleet/rollback — trigger rollback to latest or specified snapshot."""
    engine = request.app.get("engine")
    journal = getattr(engine, "_journal", None)
    if not journal:
        return web.json_response({"error": "File journal not available"}, status=500)

    snapshot_id: str | None = None
    if request.can_read_body:
        raw_body = await request.text()
        if raw_body.strip():
            try:
                body: dict[str, Any] = json.loads(raw_body)
            except Exception:
                return web.json_response({"error": "Invalid JSON body"}, status=400)
            if not isinstance(body, dict):
                return web.json_response({"error": "JSON body must be an object"}, status=400)
            snapshot_id = body.get("snapshot_id")

    if not snapshot_id:
        if journal.snapshots:
            snapshot_id = list(journal.snapshots.keys())[-1]
        else:
            return web.json_response(
                {"success": False, "message": "No snapshots recorded to roll back."},
                status=200,
            )

    try:
        restored = journal.rollback_snapshot(snapshot_id)
    except KeyError:
        return web.json_response(
            {"success": False, "message": f"Snapshot ID not found: {snapshot_id}"},
            status=404,
        )

    event_bus = getattr(engine, "event_bus", None)
    if event_bus:
        event_bus.broadcast(
            "journal.rollback_executed",
            {"snapshot_id": snapshot_id, "restored_count": len(restored)},
        )

    return web.json_response(
        {
            "success": True,
            "snapshot_id": snapshot_id,
            "restored_count": len(restored),
            "restored_files": restored,
        }
    )


async def ui_static_handler(request: web.Request) -> web.StreamResponse:
    """Serve static web assets for Mission Command Flight Deck."""
    tail = request.match_info.get("tail", "")
    assets_dir = (Path(__file__).parent.parent / "assets" / "ui").resolve()

    if not tail or tail == "/":
        target = (assets_dir / "index.html").resolve()
    else:
        target = (assets_dir / tail.lstrip("/")).resolve()

    # Prevent directory traversal outside assets/ui
    try:
        if not target.is_relative_to(assets_dir):
            return web.Response(status=403, text="Forbidden")
    except ValueError:
        return web.Response(status=403, text="Forbidden")

    if not target.is_file():
        target = assets_dir / "index.html"

    if not target.is_file():
        return web.Response(
            status=404,
            text="Mission Command UI assets not found. Run installer or check MANIFEST.in.",
            content_type="text/plain",
        )

    content_types = {
        ".html": "text/html",
        ".css": "text/css",
        ".js": "application/javascript",
        ".json": "application/json",
        ".svg": "image/svg+xml",
        ".png": "image/png",
    }
    ctype = content_types.get(target.suffix, "application/octet-stream")
    return web.FileResponse(target, headers={"Content-Type": ctype})


def _get_black_store(request: web.Request) -> Any:
    from auracode.black.store import BlackStore

    store = request.app.get("black_store")
    return store if store is not None else BlackStore()


def _get_event_bus(request: web.Request) -> Any:
    bus = request.app.get("event_bus")
    if bus is not None:
        return bus
    engine = request.app.get("engine")
    return getattr(engine, "event_bus", None)


async def _parse_json_dict(request: web.Request) -> dict[str, Any] | web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "JSON body must be an object"}, status=400)
    return body


async def decision_packets_list_handler(request: web.Request) -> web.Response:
    """List DecisionPackets from BlackStore (GET /api/decision-packets)."""
    store = _get_black_store(request)
    effort_id = request.query.get("effort_id") or None
    status = request.query.get("status") or None
    packets = store.list_decision_packets(effort_id=effort_id, status=status)
    return web.json_response({"count": len(packets), "decision_packets": packets})


async def decision_packet_resolve_handler(request: web.Request) -> web.Response:
    """Resolve a DecisionPacket (POST /api/decision-packets/{packet_id}/resolve)."""
    packet_id = request.match_info["packet_id"]
    body = await _parse_json_dict(request)
    if isinstance(body, web.Response):
        return body

    chosen = body.get("chosen_option_id") or body.get("chosen_option")
    if not chosen or not isinstance(chosen, str):
        return web.json_response({"error": "Missing 'chosen_option_id'"}, status=400)
    status = str(body.get("status", "RESOLVED") or "RESOLVED")
    notes = str(body.get("notes") or body.get("resolution_notes") or "")

    store = _get_black_store(request)
    try:
        resolved = store.resolve_decision_packet(
            packet_id=packet_id,
            chosen_option=chosen,
            resolution_notes=notes,
            status=status,
        )
    except KeyError:
        return web.json_response({"error": f"Unknown packet: {packet_id}"}, status=404)
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=400)

    bus = _get_event_bus(request)
    if bus is not None:
        bus.broadcast("decision_packet.resolved", resolved)
    return web.json_response(resolved)


async def amendments_handler(request: web.Request) -> web.Response:
    """List or propose ScopeAmendmentProposals (GET/POST /api/amendments)."""
    store = _get_black_store(request)
    if request.method == "GET":
        effort_id = request.query.get("effort_id") or None
        status = request.query.get("status") or None
        items = store.list_amendments(effort_id=effort_id, status=status)
        return web.json_response({"count": len(items), "amendments": items})

    body = await _parse_json_dict(request)
    if isinstance(body, web.Response):
        return body

    effort_id = body.get("effort_id")
    title = body.get("title") or body.get("intent_summary")
    workstreams = body.get("workstreams")
    if not effort_id or not title or not isinstance(workstreams, list):
        return web.json_response(
            {"error": "Missing required fields: effort_id, title, workstreams"},
            status=400,
        )
    rationale = str(body.get("rationale", "") or "")
    proposed_by = str(body.get("proposed_by", "co-architect") or "co-architect")
    try:
        created = store.propose_amendment(
            effort_id=str(effort_id),
            title=str(title),
            rationale=rationale,
            workstreams=workstreams,
            proposed_by=proposed_by,
        )
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=400)

    bus = _get_event_bus(request)
    if bus is not None:
        bus.broadcast("amendment.proposed", created)
    return web.json_response(created)


async def amendment_inject_handler(request: web.Request) -> web.Response:
    """Inject an amendment into unexecuted Task Groups (POST /api/amendments/{id}/inject)."""
    from auracode.black.planner import inject_scope_amendment

    amendment_id = request.match_info["amendment_id"]
    body = await _parse_json_dict(request)
    if isinstance(body, web.Response):
        return body

    effort_id = body.get("effort_id")
    if not effort_id or not isinstance(effort_id, str):
        return web.json_response({"error": "Missing 'effort_id'"}, status=400)

    store = _get_black_store(request)
    auto_approve = bool(body.get("auto_approve", False))
    dry_run = bool(body.get("dry_run", False))

    try:
        if auto_approve:
            existing = next(
                (
                    a
                    for a in store.list_amendments(effort_id=effort_id)
                    if a["amendment_id"] == amendment_id
                ),
                None,
            )
            if existing and existing.get("status") == "PROPOSED":
                store.resolve_amendment(amendment_id, status="APPROVED")
        if dry_run:
            return web.json_response(
                {"amendment_id": amendment_id, "effort_id": effort_id, "dry_run": True}
            )
        result = inject_scope_amendment(store, effort_id, amendment_id)
    except KeyError:
        return web.json_response({"error": f"Unknown amendment: {amendment_id}"}, status=404)
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=400)

    bus = _get_event_bus(request)
    if bus is not None:
        bus.broadcast("amendment.injected", result)
    return web.json_response(result)
