"""
sync_hub.py — Cross-process concurrency locking, atomic file writes, optimistic
versioning errors, event sequence tracking, and Jira/Outpost sync orchestration.
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import db


class ConflictError(Exception):
    """Raised when an optimistic concurrency check fails (HTTP 409)."""

    def __init__(
        self,
        entity_type: str,
        entity_id: Any,
        expected: Any,
        actual: Any,
        current: Optional[Dict[str, Any]] = None,
    ):
        self.entity_type = entity_type
        self.entity_id = entity_id
        self.expected = expected
        self.actual = actual
        self.current = current
        super().__init__(
            f"Write conflict on {entity_type} {entity_id}: expected {expected!r}, found {actual!r}. Refetch and retry."
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "error": str(self),
            "conflict": True,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "expected": self.expected,
            "actual": self.actual,
            "current": self.current,
        }


_LAST_TS_LOCK = threading.Lock()
_LAST_TS_VAL = ""


def _parse_utc_dt(raw: str) -> Optional[datetime]:
    val = str(raw or "").strip()
    if not val:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(val, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def utc_sql_timestamp(after: Optional[str] = None) -> str:
    """Monotonic UTC SQL timestamp ('YYYY-MM-DD HH:MM:SS.ffffff') for conflict detection."""
    global _LAST_TS_VAL
    with _LAST_TS_LOCK:
        now_dt = datetime.now(timezone.utc)
        floor_dt = _parse_utc_dt(_LAST_TS_VAL)
        after_dt = _parse_utc_dt(after or "")
        if after_dt and (floor_dt is None or after_dt > floor_dt):
            floor_dt = after_dt
        if floor_dt and now_dt <= floor_dt:
            now_dt = floor_dt + timedelta(microseconds=1)
        ts = now_dt.strftime("%Y-%m-%d %H:%M:%S.%f")
        if after and ts <= str(after):
            # Fallback if string comparison still collides across format differences
            ts = (floor_dt + timedelta(microseconds=1)).strftime("%Y-%m-%d %H:%M:%S.%f") if floor_dt else f"{ts}_1"
        _LAST_TS_VAL = ts
        return ts


_INPROC_LOCKS: Dict[str, threading.RLock] = {}
_INPROC_LOCKS_GUARD = threading.Lock()


def _get_thread_lock(name: str) -> threading.RLock:
    with _INPROC_LOCKS_GUARD:
        lk = _INPROC_LOCKS.get(name)
        if lk is None:
            lk = threading.RLock()
            _INPROC_LOCKS[name] = lk
        return lk


@contextmanager
def CrossProcessLock(name: str = "pmtool_global", timeout: float = 10.0):
    """
    Re-entrant intra-process RLock paired with an OS-level advisory file lock
    so Flask worker threads, Electron helpers, and standalone MCP processes
    serialize critical multi-store writes cleanly.
    """
    tlock = _get_thread_lock(name)
    if not tlock.acquire(timeout=timeout):
        raise TimeoutError(f"Timed out waiting for in-process lock '{name}'")

    lock_dir = db._user_data_dir() / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    safe_name = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in name)
    lock_path = lock_dir / f"{safe_name}.lock"

    fh = None
    locked = False
    try:
        fh = open(lock_path, "a+b")
        fh.seek(0)
        if fh.tell() == 0 and os.path.getsize(lock_path) == 0:
            fh.write(b"\0")
            fh.flush()

        deadline = time.monotonic() + timeout
        while True:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for file lock '{name}'")
                time.sleep(0.02)
        yield
    finally:
        if locked and fh is not None:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        tlock.release()


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Atomically write text file via temporary sibling + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp_path, "w", encoding=encoding) as f:
            f.write(content)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def record_hub_event(
    source: str,
    entity_type: str,
    entity_id: Any,
    action: str,
    project_id: Optional[int] = None,
    details: Optional[Dict[str, Any]] = None,
    conn=None,
) -> Optional[int]:
    """Append an event entry to sync_events so UI/MCP clients can detect remote mutations."""
    details_str = json.dumps(details or {}, default=str) if details else ""
    sql = """
        INSERT INTO sync_events (source, entity_type, entity_id, action, project_id, details)
        VALUES (?, ?, ?, ?, ?, ?)
    """
    params = (str(source or "api"), str(entity_type), str(entity_id), str(action), project_id, details_str)
    try:
        if conn is not None:
            cur = conn.execute(sql, params)
            return int(cur.lastrowid)
        with db.get_db() as con:
            with con:
                cur = con.execute(sql, params)
                return int(cur.lastrowid)
    except Exception:
        return None


def get_latest_sync_seq() -> int:
    try:
        with db.get_db() as con:
            row = con.execute("SELECT COALESCE(MAX(seq), 0) AS max_seq FROM sync_events").fetchone()
            return int(row["max_seq"]) if row else 0
    except Exception:
        return 0


def get_sync_events(since_seq: int = 0, limit: int = 100) -> Dict[str, Any]:
    with db.get_db() as con:
        rows = con.execute(
            "SELECT * FROM sync_events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
            (int(since_seq), min(int(limit), 500)),
        ).fetchall()
        max_row = con.execute("SELECT COALESCE(MAX(seq), 0) AS max_seq FROM sync_events").fetchone()
        latest_seq = int(max_row["max_seq"]) if max_row else 0
    return {
        "latest_seq": latest_seq,
        "events": [dict(r) for r in rows],
        "count": len(rows),
    }


def _build_jira_adapter(project_key_override: Optional[str] = None):
    from adapters.jira_ticket_adapter import JiraTicketAdapter

    cfg = db.get_outpost_config("jira")
    if not cfg or not cfg.get("base_url") or not cfg.get("auth_token"):
        return None
    proj_key = (project_key_override or cfg.get("project_key") or "").strip()
    return JiraTicketAdapter(
        base_url=cfg["base_url"],
        user_email=cfg.get("user_email", ""),
        auth_token=cfg["auth_token"],
        project_key=proj_key,
        allow_localhost=True,
    )


def sync_task_outbound(
    task_id: int,
    changed_fields: Optional[set] = None,
    force: bool = False,
    source: str = "api",
) -> Dict[str, Any]:
    """
    Push a created or updated task to its linked external outpost (currently Jira)
    without failing silently or wiping local changes on error.
    """
    task = db.get_task(task_id)
    if not task:
        return {"synced": False, "status": "missing", "error": f"Task {task_id} not found"}

    project_id = task.get("project_id")
    project = db.get_project(project_id) if project_id else None
    is_jira_task = task.get("external_provider") == "jira"
    is_jira_project = bool(project and project.get("is_outpost_dictated") == 1 and project.get("outpost_provider") == "jira")

    if not is_jira_task and not is_jira_project:
        return {"synced": False, "status": task.get("sync_status", "local"), "skipped": True}

    if task.get("sync_status") == "conflict" and not force:
        return {
            "synced": False,
            "status": "conflict",
            "error": "Task has an unresolved Jira conflict; resolve conflict before pushing.",
        }

    proj_key = project.get("outpost_project_key") if project else None
    adapter = _build_jira_adapter(proj_key)
    if adapter is None:
        updated = db.update_task(
            task_id,
            sync_status="pending_push",
            last_sync_error="Jira outpost is not configured",
            sync_source=source,
        )
        return {"synced": False, "status": "pending_push", "task": updated, "error": "Jira outpost is not configured"}

    from ports.ticket_tracker import CreateTaskPayload, UpdateTaskPayload

    ext_id = task.get("external_id")
    if not ext_id:
        raw_labels = task.get("external_labels") or "[]"
        try:
            labels = json.loads(raw_labels) if isinstance(raw_labels, str) else list(raw_labels)
        except Exception:
            labels = []
        payload = CreateTaskPayload(
            title=task["title"],
            description=task.get("description", "") or "",
            status=task.get("status", "todo"),
            priority=task.get("priority", "medium"),
            ticket_type=task.get("ticket_type", "task") or "task",
            story_points=int(task.get("story_points") or 0),
            assignee=task.get("assignee", "") or "",
            acceptance_criteria=task.get("acceptance_criteria", "") or "",
            due_date=task.get("due_date") or None,
            labels=labels,
        )
        try:
            res = adapter.push_existing_task(task_id, payload)
            return {
                "synced": True,
                "status": "synced",
                "external_id": res["external_id"],
                "external_url": res["external_url"],
                "task": db.get_task(task_id),
            }
        except Exception as exc:
            err_msg = str(exc)
            updated = db.update_task(
                task_id,
                sync_status="pending_push",
                last_sync_error=err_msg,
                sync_source=source,
            )
            return {"synced": False, "status": "pending_push", "error": err_msg, "task": updated}

    # Existing linked Jira ticket: push field edits and/or workflow transitions
    fields_to_push = changed_fields if changed_fields is not None else {"title", "description", "external_labels"}
    raw_labels = task.get("external_labels") or "[]"
    try:
        labels = json.loads(raw_labels) if isinstance(raw_labels, str) else list(raw_labels)
    except Exception:
        labels = []

    patch = UpdateTaskPayload(
        title=task["title"] if "title" in fields_to_push else None,
        description=task.get("description", "") if "description" in fields_to_push else None,
        labels=labels if ("external_labels" in fields_to_push or "labels" in fields_to_push) else None,
    )

    try:
        entity = adapter.update_task(task_id, patch, force=force)
        if entity.sync_status == "sync_error":
            return {"synced": False, "status": "sync_error", "error": getattr(entity, "last_sync_error", "Jira update failed"), "task": db.get_task(task_id)}
        if "status" in fields_to_push:
            tr = adapter.transition_task(task_id, task.get("status", "todo"))
            if not tr.success:
                return {"synced": False, "status": tr.sync_status, "error": tr.error, "task": db.get_task(task_id)}
        return {"synced": True, "status": "synced", "external_id": ext_id, "task": db.get_task(task_id)}
    except Exception as exc:
        err_msg = str(exc)
        updated = db.update_task(task_id, sync_status="sync_error", last_sync_error=err_msg, sync_source=source)
        return {"synced": False, "status": "sync_error", "error": err_msg, "task": updated}


def sync_project_outpost(
    project_id: int,
    direction: str = "bidirectional",
    force_remote: bool = False,
    source: str = "api",
) -> Dict[str, Any]:
    """
    Non-destructive synchronization between a local project board and Jira:
      1. Push pending/dirty local stories FIRST (so externally added stories are never lost).
      2. Pull remote Jira issues while flagging dirty local modifications as 'conflict'.
    """
    clean_dir = (direction or "bidirectional").strip().lower()
    if clean_dir not in ("pull", "push", "bidirectional"):
        raise ValueError("direction must be 'pull', 'push', or 'bidirectional'")

    project = db.get_project(project_id)
    if not project:
        raise ValueError(f"Project {project_id} not found")

    adapter = _build_jira_adapter(project.get("outpost_project_key"))
    if adapter is None:
        return {
            "success": False,
            "provider": "jira",
            "project_id": project_id,
            "pushed_count": 0,
            "pulled_count": 0,
            "conflicts_count": 0,
            "error": "Jira outpost is not configured.",
        }

    with CrossProcessLock(f"outpost_sync_{project_id}"):
        pushed = 0
        push_errors: List[Dict[str, Any]] = []
        if clean_dir in ("push", "bidirectional"):
            tasks = db.get_tasks(project_id=project_id)
            for t in tasks:
                if t.get("status") == "archived":
                    continue
                needs_push = (
                    not t.get("external_id")
                    or t.get("sync_status") in ("pending_push", "sync_error")
                )
                if needs_push:
                    res = sync_task_outbound(t["id"], force=False, source=source)
                    if res.get("synced"):
                        pushed += 1
                    elif res.get("error"):
                        push_errors.append({"task_id": t["id"], "error": res["error"]})

        pulled = 0
        conflicts = 0
        pull_err = None
        pull_ok = True
        if clean_dir in ("pull", "bidirectional"):
            sync_res = adapter.sync_external(project_id, force_remote=force_remote)
            pulled = sync_res.pulled_count
            conflicts = sync_res.conflicts_count
            pull_ok = sync_res.success
            pull_err = sync_res.error

        record_hub_event(
            source=source,
            entity_type="project",
            entity_id=project_id,
            action="outpost_sync",
            project_id=project_id,
            details={"direction": clean_dir, "pushed": pushed, "pulled": pulled, "conflicts": conflicts},
        )
        return {
            "success": pull_ok and len(push_errors) == 0,
            "provider": "jira",
            "project_id": project_id,
            "direction": clean_dir,
            "pushed_count": pushed,
            "pulled_count": pulled,
            "conflicts_count": conflicts,
            "push_errors": push_errors,
            "error": pull_err or (push_errors[0]["error"] if push_errors else None),
        }


def resolve_task_conflict(task_id: int, resolution: str = "keep_local", source: str = "api") -> Dict[str, Any]:
    """Resolve a sync conflict by pushing local state to Jira or accepting cached remote Jira fields."""
    choice = (resolution or "keep_local").strip().lower()
    if choice not in ("keep_local", "keep_remote"):
        raise ValueError("resolution must be 'keep_local' or 'keep_remote'")

    task = db.get_task(task_id)
    if not task:
        raise ValueError(f"Task {task_id} not found")

    if choice == "keep_local":
        db.update_task(
            task_id,
            sync_status="pending_push",
            conflict_remote_json="",
            last_sync_error="",
            sync_source=source,
        )
        res = sync_task_outbound(task_id, changed_fields={"title", "description", "status", "external_labels"}, force=True, source=source)
        return {"success": bool(res.get("synced")), "resolution": choice, **res}

    # keep_remote
    raw_remote = task.get("conflict_remote_json") or ""
    if not raw_remote:
        raise ValueError("No stored remote Jira conflict payload to apply; run pull sync with force_remote instead.")
    remote = json.loads(raw_remote)
    updated = db.update_task(
        task_id,
        title=remote.get("title", task["title"]),
        status=remote.get("status", task["status"]),
        external_type=remote.get("external_type", task.get("external_type", "Task")),
        external_labels=remote.get("labels", []),
        assignee=remote.get("assignee", ""),
        sync_status="synced",
        conflict_remote_json="",
        last_sync_error="",
        last_synced_at=utc_sql_timestamp(),
        sync_source=source,
    )
    return {"success": True, "resolution": choice, "task": updated}
