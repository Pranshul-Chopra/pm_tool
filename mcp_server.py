"""
mcp_server.py — Zero-dependency MCP (Model Context Protocol) server for PM Tool.

Supports:
  1. Stdio transport (`python mcp_server.py`) for Antigravity (`mcp_config.json`).
  2. In-process JSON-RPC dispatch (`handle_jsonrpc`) mounted at Flask `POST /mcp`.

When the desktop PM Tool server is running (`runtime_port.json`), stdio calls forward
to its live loopback REST API. When the desktop app is closed, it safely operates
against local SQLite (`pmtool.db`, `artifacts.db`, `analytics_store.db`).
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "pm_tool", "version": "2.2.6"}


def _json_schema(props: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    schema: Dict[str, Any] = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return schema


TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "pm_list_projects",
        "description": "List PM Tool projects/initiatives with task counts and health status.",
        "inputSchema": _json_schema({
            "search": {"type": "string", "description": "Optional search query on project name or description."},
            "status": {"type": "string", "description": "Optional status filter (e.g. active, planning, completed)."},
            "domain": {"type": "string", "description": "Optional domain filter."},
        }),
    },
    {
        "name": "pm_create_project",
        "description": "Create a new project/initiative in PM Tool.",
        "inputSchema": _json_schema({
            "name": {"type": "string", "description": "Project name (required)."},
            "description": {"type": "string"},
            "domain": {"type": "string", "default": "Platform"},
            "priority": {"type": "string", "default": "medium"},
            "health": {"type": "string", "default": "planning"},
            "owner": {"type": "string"},
            "target_date": {"type": "string"},
            "goals": {"type": "string"},
            "tech_stack": {"type": "string"},
        }, required=["name"]),
    },
    {
        "name": "pm_list_stories",
        "description": "List user stories, tasks, epics, or bugs from PM Tool (optionally syncing from Jira first).",
        "inputSchema": _json_schema({
            "project_id": {"type": "integer", "description": "Filter by project ID."},
            "status": {"type": "string", "description": "Filter by Kanban status (todo, in_progress, blocked, done)."},
            "priority": {"type": "string", "description": "Filter by priority (low, medium, high, critical)."},
            "search": {"type": "string", "description": "Text search across title and description."},
            "sync_first": {"type": "boolean", "default": False, "description": "Pull/sync remote Jira outpost before reading if project_id is linked."},
        }),
    },
    {
        "name": "pm_create_story",
        "description": "Create a single user story, epic, bug, or task in PM Tool (auto-pushes if linked to Jira).",
        "inputSchema": _json_schema({
            "project_id": {"type": "integer", "description": "Target project ID (required)."},
            "title": {"type": "string", "description": "Story title (required)."},
            "description": {"type": "string", "description": "Detailed story context / As a... I want... So that..."},
            "acceptance_criteria": {"type": "string", "description": "Given/When/Then or checklist acceptance criteria."},
            "story_points": {"type": "integer", "default": 3},
            "status": {"type": "string", "default": "todo"},
            "priority": {"type": "string", "default": "medium"},
            "assignee": {"type": "string"},
            "ticket_type": {"type": "string", "default": "story", "description": "story | task | bug | epic"},
            "labels": {"type": "array", "items": {"type": "string"}},
            "due_date": {"type": "string"},
            "auto_sync": {"type": "boolean", "default": True, "description": "Auto-push immediately if linked to Jira outpost."},
        }, required=["project_id", "title"]),
    },
    {
        "name": "pm_batch_create_stories",
        "description": "Create multiple user stories/tasks in one atomic batch under a project.",
        "inputSchema": _json_schema({
            "project_id": {"type": "integer", "description": "Target project ID (required)."},
            "auto_sync": {"type": "boolean", "default": True},
            "stories": {
                "type": "array",
                "description": "Non-empty array of story objects.",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "acceptance_criteria": {"type": "string"},
                        "story_points": {"type": "integer"},
                        "status": {"type": "string"},
                        "priority": {"type": "string"},
                        "assignee": {"type": "string"},
                        "ticket_type": {"type": "string"},
                        "labels": {"type": "array", "items": {"type": "string"}},
                        "due_date": {"type": "string"},
                    },
                    "required": ["title"],
                },
            },
        }, required=["project_id", "stories"]),
    },
    {
        "name": "pm_update_story",
        "description": "Update an existing story/task with optional optimistic expected_version / expected_updated_at check and Jira sync.",
        "inputSchema": _json_schema({
            "task_id": {"type": "integer", "description": "Task/story ID (required)."},
            "title": {"type": "string"},
            "description": {"type": "string"},
            "acceptance_criteria": {"type": "string"},
            "story_points": {"type": "integer"},
            "status": {"type": "string"},
            "priority": {"type": "string"},
            "assignee": {"type": "string"},
            "ticket_type": {"type": "string"},
            "labels": {"type": "array", "items": {"type": "string"}},
            "due_date": {"type": "string"},
            "expected_version": {"type": "integer", "description": "Optional optimistic concurrency version guard (returns conflict error if stale)."},
            "expected_updated_at": {"type": "string", "description": "Optional timestamp guard."},
            "auto_sync": {"type": "boolean", "default": True},
            "force": {"type": "boolean", "default": False, "description": "Bypass unresolved conflict guard if intentionally forcing overwrite."},
        }, required=["task_id"]),
    },
    {
        "name": "pm_delete_story",
        "description": "Delete a story/task by ID from PM Tool.",
        "inputSchema": _json_schema({
            "task_id": {"type": "integer", "description": "Task/story ID (required)."},
        }, required=["task_id"]),
    },
    {
        "name": "pm_list_datasets",
        "description": "List all materialized analytics datasets in PM Tool Data Studio.",
        "inputSchema": _json_schema({
            "project_id": {"type": "integer", "description": "Optional project filter."},
        }),
    },
    {
        "name": "pm_create_dataset",
        "description": "Create and materialize a new queryable dataset in PM Tool from a JSON array of records.",
        "inputSchema": _json_schema({
            "name": {"type": "string", "description": "Dataset name (required)."},
            "rows": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Non-empty array of JSON row objects (uniform keys recommended).",
            },
            "project_id": {"type": "integer", "description": "Optional project ID to associate with."},
        }, required=["name", "rows"]),
    },
    {
        "name": "pm_write_dataset_rows",
        "description": "Append or replace structured rows in an existing PM Tool dataset with optional expected_updated_at check.",
        "inputSchema": _json_schema({
            "source_id": {"type": "integer", "description": "Existing data_source ID (required)."},
            "rows": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Non-empty list of JSON row objects matching dataset columns.",
            },
            "mode": {"type": "string", "enum": ["append", "replace"], "default": "append"},
            "expected_updated_at": {"type": "string", "description": "Optional timestamp guard against stale writes."},
        }, required=["source_id", "rows"]),
    },
    {
        "name": "pm_preview_dataset",
        "description": "Preview columns and sample rows from a materialized PM Tool dataset.",
        "inputSchema": _json_schema({
            "source_id": {"type": "integer", "description": "Dataset ID (required)."},
            "limit": {"type": "integer", "default": 50},
        }, required=["source_id"]),
    },
    {
        "name": "pm_query_dataset",
        "description": "Run a guarded read-only SELECT SQL query against an existing PM Tool dataset.",
        "inputSchema": _json_schema({
            "source_id": {"type": "integer", "description": "Dataset ID (required)."},
            "query": {"type": "string", "description": "SQL SELECT query (use the dataset's table_name)."},
            "max_rows": {"type": "integer", "default": 100},
        }, required=["source_id", "query"]),
    },
    {
        "name": "pm_list_artifacts",
        "description": "List living PRDs, RFCs, meeting notes, and documents in PM Tool Artifacts Studio.",
        "inputSchema": _json_schema({
            "project_id": {"type": "integer"},
            "doc_type": {"type": "string"},
            "search": {"type": "string"},
            "limit": {"type": "integer", "default": 50},
        }),
    },
    {
        "name": "pm_create_artifact",
        "description": "Create a new living PRD, RFC, sprint brief, or strategy artifact inside PM Tool Artifacts Studio.",
        "inputSchema": _json_schema({
            "title": {"type": "string", "description": "Document title (required)."},
            "content": {"type": "string", "description": "Document body content."},
            "doc_type": {"type": "string", "default": "document", "description": "prd | rfc | brief | meeting_notes | document"},
            "project_id": {"type": "integer"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "summary": {"type": "string"},
            "is_pinned": {"type": "boolean", "default": False},
        }, required=["title", "content"]),
    },
    {
        "name": "pm_update_artifact",
        "description": "Update an existing living artifact in PM Tool with optional version snapshot and optimistic concurrency check.",
        "inputSchema": _json_schema({
            "artifact_id": {"type": "integer", "description": "Artifact ID (required)."},
            "title": {"type": "string"},
            "content": {"type": "string"},
            "doc_type": {"type": "string"},
            "project_id": {"type": "integer"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "summary": {"type": "string"},
            "create_version": {"type": "boolean", "default": True},
            "version_summary": {"type": "string"},
            "expected_updated_at": {"type": "string", "description": "Optional updated_at guard against concurrent edits."},
        }, required=["artifact_id"]),
    },
    {
        "name": "pm_list_dashboards",
        "description": "List KPI dashboards in PM Tool.",
        "inputSchema": _json_schema({
            "project_id": {"type": "integer"},
        }),
    },
    {
        "name": "pm_create_dashboard",
        "description": "Create a new KPI dashboard linked to a dataset or project.",
        "inputSchema": _json_schema({
            "title": {"type": "string", "description": "Dashboard title (required)."},
            "description": {"type": "string"},
            "data_source_id": {"type": "integer"},
            "project_id": {"type": "integer"},
        }, required=["title"]),
    },
    {
        "name": "pm_create_widget",
        "description": "Add a KPI card, bar chart, or donut chart widget to a PM Tool dashboard.",
        "inputSchema": _json_schema({
            "dashboard_id": {"type": "integer", "description": "Dashboard ID (required)."},
            "data_source_id": {"type": "integer", "description": "Dataset ID (required)."},
            "title": {"type": "string", "description": "Widget title (required)."},
            "widget_type": {"type": "string", "default": "kpi_card", "description": "kpi_card | bar_chart | donut_chart"},
            "metric_op": {"type": "string", "default": "count", "description": "count | sum | avg | min | max"},
            "value_column": {"type": "string"},
            "group_by_column": {"type": "string"},
            "filter_sql": {"type": "string"},
            "format_type": {"type": "string", "default": "number"},
            "target_value": {"type": "number"},
        }, required=["dashboard_id", "data_source_id", "title"]),
    },
    {
        "name": "pm_sync_outpost",
        "description": "Run non-destructive bidirectional/push/pull sync between a PM Tool project and Jira (pushes pending local stories first, detects remote conflicts safely).",
        "inputSchema": _json_schema({
            "project_id": {"type": "integer", "description": "Project ID to synchronize (required)."},
            "direction": {"type": "string", "enum": ["bidirectional", "push", "pull"], "default": "bidirectional"},
            "force_remote": {"type": "boolean", "default": False},
        }, required=["project_id"]),
    },
    {
        "name": "pm_list_conflicts",
        "description": "List tasks with sync_status='conflict', 'pending_push', or 'sync_error' needing attention.",
        "inputSchema": _json_schema({
            "project_id": {"type": "integer", "description": "Optional project ID filter."},
        }),
    },
    {
        "name": "pm_resolve_conflict",
        "description": "Resolve an outpost sync conflict on a task ('keep_local' pushes local changes to Jira; 'keep_remote' applies cached Jira fields).",
        "inputSchema": _json_schema({
            "task_id": {"type": "integer", "description": "Task ID (required)."},
            "resolution": {"type": "string", "enum": ["keep_local", "keep_remote"], "default": "keep_local"},
        }, required=["task_id"]),
    },
    {
        "name": "pm_get_sync_events",
        "description": "Fetch incremental write/sync events since a sequence ID to detect concurrent UI, MCP, or Jira edits.",
        "inputSchema": _json_schema({
            "since_seq": {"type": "integer", "default": 0},
            "limit": {"type": "integer", "default": 100},
        }),
    },
]


def _is_pid_running(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                STILL_ACTIVE = 259
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        else:
            os.kill(int(pid), 0)
            return True
    except Exception:
        return False


def _discover_live_url() -> Optional[str]:
    """Return live loopback Flask URL if PM Tool desktop/server is currently running."""
    candidates: List[tuple[str, Optional[int]]] = []
    env_url = os.getenv("PM_TOOL_URL", "").strip().rstrip("/")
    if env_url:
        candidates.append((env_url, None))

    base = os.getenv("LOCALAPPDATA") or str(Path.home() / ".pmtool")
    port_file = Path(base) / "PMTool" / "runtime_port.json"
    if port_file.is_file():
        try:
            meta = json.loads(port_file.read_text(encoding="utf-8"))
            url = (meta.get("url") or "").strip().rstrip("/")
            pid = meta.get("pid")
            if url and all(u != url for u, _ in candidates):
                candidates.append((url, int(pid) if pid else None))
        except Exception:
            pass

    for url, pid in candidates:
        try:
            parsed = urllib.parse.urlparse(url)
            if parsed.hostname not in ("127.0.0.1", "localhost"):
                continue
            pid_alive = _is_pid_running(pid)
            timeout = 2.0 if pid_alive else 0.6
            attempts = 2 if pid_alive else 1
            for _ in range(attempts):
                try:
                    req = urllib.request.Request(f"{url}/api/ping", method="GET")
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        if resp.status == 200:
                            return url
                except Exception:
                    continue
        except Exception:
            continue
    return None


def _http_json(base_url: str, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    url = f"{base_url}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json", "X-PM-Sync-Source": "mcp"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {"success": True}
    except urllib.error.HTTPError as e:
        raw_err = e.read().decode("utf-8", errors="replace")
        try:
            err_obj = json.loads(raw_err)
            msg = err_obj.get("error") or raw_err
        except Exception:
            msg = raw_err or str(e)
        raise RuntimeError(f"PM Tool HTTP {e.code}: {msg}")


_DIRECT_INITIALIZED = False


def _ensure_direct_ready():
    global _DIRECT_INITIALIZED
    import db
    import artifacts_db
    if not _DIRECT_INITIALIZED:
        db.init_db()
        artifacts_db.init_artifacts_db()
        _DIRECT_INITIALIZED = True


def _normalize_task_payload(args: Dict[str, Any]) -> Dict[str, Any]:
    ticket_type = str(args.get("ticket_type") or "story").strip().lower()
    type_map = {"story": "Story", "bug": "Bug", "task": "Task", "epic": "Epic"}
    payload = dict(args)
    payload["ticket_type"] = ticket_type
    payload.setdefault("external_type", type_map.get(ticket_type, "Task"))
    if "labels" in payload and "external_labels" not in payload:
        payload["external_labels"] = payload["labels"]
    return payload


def _execute_via_http(base_url: str, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if name == "pm_list_projects":
        q = urllib.parse.urlencode({k: v for k, v in args.items() if v is not None})
        return _http_json(base_url, "GET", f"/api/projects{('?' + q) if q else ''}")
    if name == "pm_create_project":
        return _http_json(base_url, "POST", "/api/projects", args)
    if name == "pm_list_stories":
        if args.get("sync_first") and args.get("project_id"):
            _http_json(base_url, "POST", f"/api/projects/{int(args['project_id'])}/sync-outpost", {"direction": "pull"})
        q = urllib.parse.urlencode({k: v for k, v in args.items() if v is not None and k != "sync_first"})
        return _http_json(base_url, "GET", f"/api/tasks{('?' + q) if q else ''}")
    if name == "pm_create_story":
        return _http_json(base_url, "POST", "/api/tasks", {**_normalize_task_payload(args), "sync_source": "mcp"})
    if name == "pm_batch_create_stories":
        return _http_json(base_url, "POST", "/api/tasks/batch", {
            "project_id": args["project_id"],
            "auto_sync": args.get("auto_sync", True),
            "sync_source": "mcp",
            "stories": [_normalize_task_payload(s) for s in args.get("stories", [])],
        })
    if name == "pm_update_story":
        tid = int(args["task_id"])
        fields = {k: v for k, v in args.items() if k != "task_id" and v is not None}
        fields["sync_source"] = "mcp"
        return _http_json(base_url, "PATCH", f"/api/tasks/{tid}", fields)
    if name == "pm_delete_story":
        return _http_json(base_url, "DELETE", f"/api/tasks/{int(args['task_id'])}")
    if name == "pm_list_datasets":
        q = urllib.parse.urlencode({k: v for k, v in args.items() if v is not None})
        return _http_json(base_url, "GET", f"/api/data/sources{('?' + q) if q else ''}")
    if name == "pm_create_dataset":
        return _http_json(base_url, "POST", "/api/data/sources/json", args)
    if name == "pm_write_dataset_rows":
        sid = int(args["source_id"])
        body = {
            "rows": args.get("rows", []),
            "mode": args.get("mode", "append"),
            "sync_source": "mcp",
        }
        if args.get("expected_updated_at") is not None:
            body["expected_updated_at"] = args["expected_updated_at"]
        return _http_json(base_url, "POST", f"/api/data/sources/{sid}/rows", body)
    if name == "pm_preview_dataset":
        sid = int(args["source_id"])
        limit = int(args.get("limit", 50))
        return _http_json(base_url, "GET", f"/api/data/sources/{sid}/preview?limit={limit}")
    if name == "pm_query_dataset":
        return _http_json(base_url, "POST", "/api/data/query", {
            "data_source_id": int(args["source_id"]),
            "query": args["query"],
            "max_rows": int(args.get("max_rows", 100)),
        })
    if name == "pm_list_artifacts":
        q = urllib.parse.urlencode({k: v for k, v in args.items() if v is not None})
        return _http_json(base_url, "GET", f"/api/artifacts{('?' + q) if q else ''}")
    if name == "pm_create_artifact":
        return _http_json(base_url, "POST", "/api/artifacts", args)
    if name == "pm_update_artifact":
        aid = int(args["artifact_id"])
        fields = {k: v for k, v in args.items() if k != "artifact_id" and v is not None}
        return _http_json(base_url, "PUT", f"/api/artifacts/{aid}", fields)
    if name == "pm_list_dashboards":
        q = urllib.parse.urlencode({k: v for k, v in args.items() if v is not None})
        return _http_json(base_url, "GET", f"/api/dashboards{('?' + q) if q else ''}")
    if name == "pm_create_dashboard":
        return _http_json(base_url, "POST", "/api/dashboards", args)
    if name == "pm_create_widget":
        did = int(args["dashboard_id"])
        body = {k: v for k, v in args.items() if k != "dashboard_id" and v is not None}
        return _http_json(base_url, "POST", f"/api/dashboards/{did}/widgets", body)
    if name == "pm_sync_outpost":
        pid = int(args["project_id"])
        return _http_json(base_url, "POST", f"/api/projects/{pid}/sync-outpost", {
            "direction": args.get("direction", "bidirectional"),
            "force_remote": bool(args.get("force_remote", False)),
            "sync_source": "mcp",
        })
    if name == "pm_list_conflicts":
        q = urllib.parse.urlencode({"project_id": args["project_id"]} if args.get("project_id") else {})
        all_tasks = _http_json(base_url, "GET", f"/api/tasks{('?' + q) if q else ''}").get("tasks", [])
        flagged = [t for t in all_tasks if t.get("sync_status") in ("conflict", "pending_push", "sync_error")]
        return {"tasks": flagged, "count": len(flagged)}
    if name == "pm_resolve_conflict":
        tid = int(args["task_id"])
        return _http_json(base_url, "POST", f"/api/tasks/{tid}/resolve-conflict", {
            "resolution": args.get("resolution", "keep_local"),
            "sync_source": "mcp",
        })
    if name == "pm_get_sync_events":
        since = int(args.get("since_seq", 0))
        limit = int(args.get("limit", 100))
        return _http_json(base_url, "GET", f"/api/sync/events?since={since}&limit={limit}")
    raise ValueError(f"Unknown MCP tool: {name}")


def _execute_direct(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    _ensure_direct_ready()
    import db
    import artifacts_db
    import data_engine

    if name == "pm_list_projects":
        rows = db.get_projects(search=args.get("search"), status=args.get("status"), domain=args.get("domain"))
        return {"projects": rows, "count": len(rows)}

    if name == "pm_create_project":
        pname = (args.get("name") or "").strip()
        if not pname:
            raise ValueError("Project name is required.")
        return db.create_project(
            name=pname,
            description=args.get("description", ""),
            domain=args.get("domain", "Platform"),
            priority=args.get("priority", "medium"),
            health=args.get("health", "planning"),
            owner=args.get("owner", ""),
            target_date=args.get("target_date", ""),
            goals=args.get("goals", ""),
            tech_stack=args.get("tech_stack", ""),
        )

    if name == "pm_list_stories":
        if args.get("sync_first") and args.get("project_id"):
            from sync_hub import sync_project_outpost
            sync_project_outpost(int(args["project_id"]), direction="pull", source="mcp")
        rows = db.get_tasks(
            project_id=args.get("project_id"),
            status=args.get("status"),
            priority=args.get("priority"),
            search=args.get("search"),
        )
        return {"tasks": rows, "count": len(rows)}

    if name == "pm_create_story":
        from sync_hub import sync_task_outbound
        p = _normalize_task_payload(args)
        title = (p.get("title") or "").strip()
        if not title:
            raise ValueError("Story title is required.")
        created = db.create_task(
            project_id=p.get("project_id"),
            title=title,
            description=p.get("description", ""),
            status=p.get("status", "todo"),
            priority=p.get("priority", "medium"),
            due_date=p.get("due_date", ""),
            story_points=p.get("story_points", 0),
            acceptance_criteria=p.get("acceptance_criteria", ""),
            assignee=p.get("assignee", ""),
            ticket_type=p.get("ticket_type", "story"),
            external_type=p.get("external_type", "Story"),
            external_labels=p.get("external_labels", []),
            sync_source="mcp",
        )
        if args.get("auto_sync", True):
            sync_res = sync_task_outbound(created["id"], source="mcp")
            fresh = dict(db.get_task(created["id"]) or created)
            if not sync_res.get("skipped"):
                fresh["outpost_sync"] = {k: v for k, v in sync_res.items() if k != "task"}
            return fresh
        return created

    if name == "pm_batch_create_stories":
        from sync_hub import sync_task_outbound
        project_id = args.get("project_id")
        stories = args.get("stories") or []
        if not isinstance(stories, list) or not stories:
            raise ValueError("stories must be a non-empty list.")
        auto_sync = args.get("auto_sync", True)
        created = []
        for s in stories:
            p = _normalize_task_payload(s)
            title = (p.get("title") or "").strip()
            if not title:
                continue
            item = db.create_task(
                project_id=project_id,
                title=title,
                description=p.get("description", ""),
                status=p.get("status", "todo"),
                priority=p.get("priority", "medium"),
                due_date=p.get("due_date", ""),
                story_points=p.get("story_points", 0),
                acceptance_criteria=p.get("acceptance_criteria", ""),
                assignee=p.get("assignee", ""),
                ticket_type=p.get("ticket_type", "story"),
                external_type=p.get("external_type", "Story"),
                external_labels=p.get("external_labels", []),
                sync_source="mcp",
            )
            if auto_sync:
                sync_task_outbound(item["id"], source="mcp")
                item = db.get_task(item["id"]) or item
            created.append(item)
        return {"success": True, "count": len(created), "tasks": created}

    if name == "pm_update_story":
        from sync_hub import sync_task_outbound
        tid = int(args["task_id"])
        auto_sync = bool(args.get("auto_sync", True))
        force = bool(args.get("force", False))
        fields = {
            k: v for k, v in args.items()
            if k not in ("task_id", "auto_sync", "force") and v is not None
        }
        fields["sync_source"] = "mcp"
        updated = db.update_task(tid, **fields)
        if not updated:
            raise ValueError(f"Story/task {tid} not found or no valid fields supplied.")
        if auto_sync:
            changed = set(fields.keys()) - {"sync_source", "expected_version", "expected_updated_at"}
            sync_res = sync_task_outbound(tid, changed_fields=changed, force=force, source="mcp")
            fresh = dict(db.get_task(tid) or updated)
            if not sync_res.get("skipped"):
                fresh["outpost_sync"] = {k: v for k, v in sync_res.items() if k != "task"}
            return fresh
        return updated

    if name == "pm_delete_story":
        tid = int(args["task_id"])
        if not db.delete_task(tid):
            raise ValueError(f"Story/task {tid} not found.")
        return {"status": "deleted", "id": tid}

    if name == "pm_list_datasets":
        raw = db.list_data_sources(project_id=args.get("project_id"))
        return {"sources": raw, "count": len(raw)}

    if name == "pm_create_dataset":
        rec = data_engine.create_dataset_from_rows(
            name=args.get("name", ""),
            rows=args.get("rows") or [],
            project_id=args.get("project_id"),
            sync_source="mcp",
        )
        return {"success": True, "data_source": rec}

    if name == "pm_write_dataset_rows":
        return data_engine.write_dataset_rows(
            source_id=int(args["source_id"]),
            rows=args.get("rows") or [],
            mode=args.get("mode", "append"),
            expected_updated_at=args.get("expected_updated_at"),
            sync_source="mcp",
        )

    if name == "pm_preview_dataset":
        sid = int(args["source_id"])
        limit = min(int(args.get("limit", 50)), 100)
        src = db.get_data_source(sid)
        if not src:
            raise ValueError(f"Data source {sid} not found.")
        res = data_engine.execute_safe_query(sid, f'SELECT * FROM "{src["table_name"]}" LIMIT {limit}', max_rows=limit)
        if "error" in res:
            raise ValueError(res["error"])
        return {"columns": [c for c in res["columns"] if c != "_row_id"], "rows": res["rows"], "total_rows": src["row_count"]}

    if name == "pm_query_dataset":
        res = data_engine.execute_safe_query(
            int(args["source_id"]),
            str(args.get("query", "")).strip(),
            max_rows=min(int(args.get("max_rows", 100)), 200),
        )
        if "error" in res:
            raise ValueError(res["error"])
        return res

    if name == "pm_list_artifacts":
        items = artifacts_db.list_artifacts(
            project_id=args.get("project_id"),
            doc_type=args.get("doc_type"),
            search=args.get("search"),
            limit=min(int(args.get("limit", 50)), 200),
        )
        return {"artifacts": items, "count": len(items)}

    if name == "pm_create_artifact":
        art = artifacts_db.create_artifact(
            title=args.get("title", "Untitled Document"),
            content=args.get("content", ""),
            doc_type=args.get("doc_type", "document"),
            project_id=args.get("project_id"),
            tags=args.get("tags") or [],
            summary=args.get("summary", ""),
            is_pinned=1 if args.get("is_pinned") else 0,
        )
        return {"success": True, "artifact": art}

    if name == "pm_update_artifact":
        aid = int(args["artifact_id"])
        updated = artifacts_db.update_artifact(
            artifact_id=aid,
            title=args.get("title"),
            content=args.get("content"),
            doc_type=args.get("doc_type"),
            project_id=args.get("project_id"),
            tags=args.get("tags"),
            summary=args.get("summary"),
            create_version=bool(args.get("create_version", True)),
            version_summary=args.get("version_summary", "Updated via MCP"),
            expected_updated_at=args.get("expected_updated_at"),
            sync_source="mcp",
        )
        if not updated:
            raise ValueError(f"Artifact {aid} not found.")
        return {"success": True, "artifact": updated}

    if name == "pm_list_dashboards":
        rows = db.list_dashboards(project_id=args.get("project_id"))
        return {"dashboards": rows, "count": len(rows)}

    if name == "pm_create_dashboard":
        title = (args.get("title") or "").strip()
        if not title:
            raise ValueError("Dashboard title is required.")
        return db.create_dashboard(
            title=title,
            description=args.get("description", ""),
            data_source_id=args.get("data_source_id"),
            project_id=args.get("project_id"),
        )

    if name == "pm_create_widget":
        w = db.create_dashboard_widget(
            dashboard_id=int(args["dashboard_id"]),
            data_source_id=int(args["data_source_id"]),
            title=args["title"],
            widget_type=args.get("widget_type", "kpi_card"),
            metric_op=args.get("metric_op", "count"),
            value_column=args.get("value_column", ""),
            group_by_column=args.get("group_by_column", ""),
            filter_sql=args.get("filter_sql", ""),
            format_type=args.get("format_type", "number"),
            target_value=args.get("target_value"),
        )
        return {**w, **data_engine.compute_widget_data(w["id"])}

    if name == "pm_sync_outpost":
        from sync_hub import sync_project_outpost
        return sync_project_outpost(
            project_id=int(args["project_id"]),
            direction=args.get("direction", "bidirectional"),
            force_remote=bool(args.get("force_remote", False)),
            source="mcp",
        )

    if name == "pm_list_conflicts":
        tasks = db.get_tasks(project_id=args.get("project_id"))
        flagged = [t for t in tasks if t.get("sync_status") in ("conflict", "pending_push", "sync_error")]
        return {"tasks": flagged, "count": len(flagged)}

    if name == "pm_resolve_conflict":
        from sync_hub import resolve_task_conflict
        return resolve_task_conflict(
            task_id=int(args["task_id"]),
            resolution=args.get("resolution", "keep_local"),
            source="mcp",
        )

    if name == "pm_get_sync_events":
        from sync_hub import get_sync_events
        return get_sync_events(
            since_seq=int(args.get("since_seq", 0)),
            limit=int(args.get("limit", 100)),
        )

    raise ValueError(f"Unknown MCP tool: {name}")


def execute_tool(name: str, arguments: Optional[Dict[str, Any]] = None, direct_only: bool = False) -> Dict[str, Any]:
    args = arguments or {}
    live_url = None if direct_only else _discover_live_url()
    if live_url:
        return _execute_via_http(live_url, name, args)
    return _execute_direct(name, args)


def handle_jsonrpc(payload: Dict[str, Any], direct_only: bool = False) -> Optional[Dict[str, Any]]:
    """Process one JSON-RPC 2.0 MCP message and return response dict (or None for notifications)."""
    req_id = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}

    if method.startswith("notifications/"):
        return None

    def ok(result: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        client_proto = params.get("protocolVersion") or PROTOCOL_VERSION
        return ok({
            "protocolVersion": client_proto,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        })

    if method == "ping":
        return ok({})

    if method == "tools/list":
        return ok({"tools": TOOL_DEFINITIONS})

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        try:
            with contextlib.redirect_stdout(sys.stderr):
                data = execute_tool(tool_name, tool_args, direct_only=direct_only)
            return ok({
                "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2, default=str)}],
                "isError": False,
            })
        except Exception as exc:
            return ok({
                "content": [{"type": "text", "text": f"Error in {tool_name}: {exc}"}],
                "isError": True,
            })

    if req_id is None:
        return None
    return err(-32601, f"Method not found: {method}")


def run_stdio_loop():
    """Run MCP server over newline-delimited JSON-RPC on stdin/stdout."""
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue

        response = handle_jsonrpc(payload, direct_only=False)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    run_stdio_loop()
