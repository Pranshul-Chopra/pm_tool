"""
Isolated verification suite for PM Tool's agent REST endpoints, JSON dataset
ingestion/writes, Streamable HTTP /mcp route, and Stdio MCP server subprocess.

Always runs against an isolated temporary LOCALAPPDATA directory so user
databases in %LOCALAPPDATA%\\PMTool are never modified.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

TEMP_ROOT = tempfile.mkdtemp(prefix="pm_tool_mcp_test_")
os.environ["LOCALAPPDATA"] = TEMP_ROOT

REPO_DIR = Path(__file__).resolve().parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import db  # noqa: E402
import artifacts_db  # noqa: E402
import main  # noqa: E402
import mcp_server  # noqa: E402


class TestPMToolMCPAndEndpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init_db()
        artifacts_db.init_artifacts_db()
        cls.app = main.create_app()
        cls.client = cls.app.test_client()

    def test_01_rest_stories_and_batch_commit(self):
        # Create project
        r = self.client.post("/api/projects", json={"name": "ARIA Pilot", "domain": "Safety"})
        self.assertEqual(r.status_code, 201, r.data)
        pid = r.get_json()["id"]

        # Create single story with ticket_type & labels
        r = self.client.post("/api/tasks", json={
            "project_id": pid,
            "title": "Enforce Campus Polygon Routing",
            "description": "As a campus dispatcher, only receive in-perimeter SOS alerts.",
            "acceptance_criteria": "Given GPS outside campus -> route to personal circle only",
            "story_points": 5,
            "priority": "high",
            "ticket_type": "story",
            "labels": ["routing", "privacy"],
        })
        self.assertEqual(r.status_code, 201, r.data)
        task = r.get_json()
        self.assertEqual(task["ticket_type"], "story")
        self.assertEqual(task["external_type"], "Story")
        self.assertEqual(json.loads(task["external_labels"]), ["routing", "privacy"])

        # Update task with list labels & done status
        r = self.client.patch(f"/api/tasks/{task['id']}", json={
            "status": "in_progress",
            "labels": ["routing", "privacy", "v1.5"],
        })
        self.assertEqual(r.status_code, 200, r.data)
        upd = r.get_json()
        self.assertEqual(upd["status"], "in_progress")
        self.assertEqual(json.loads(upd["external_labels"]), ["routing", "privacy", "v1.5"])

        # Batch create stories
        r = self.client.post("/api/tasks/batch", json={
            "project_id": pid,
            "stories": [
                {"title": "Guard Alert Push Notification", "story_points": 8, "ticket_type": "story", "labels": ["guard-app"]},
                {"title": "University Dashboard Timeline", "story_points": 5, "ticket_type": "story", "labels": ["b2u"]},
            ],
        })
        self.assertEqual(r.status_code, 201, r.data)
        batch = r.get_json()
        self.assertEqual(batch["count"], 2)

    def test_02_rest_json_dataset_create_append_replace_query(self):
        r = self.client.post("/api/projects", json={"name": "ARIA Metrics"})
        pid = r.get_json()["id"]

        # Create dataset directly from JSON rows
        r = self.client.post("/api/data/sources/json", json={
            "name": "Sherpa Benchmark Runs",
            "project_id": pid,
            "rows": [
                {"scenario": "S1_SAFE", "model": "sherpa-onnx", "latency_ms": 141.8, "risk_score": 2},
                {"scenario": "S7_METRO", "model": "sherpa-onnx", "latency_ms": 357.9, "risk_score": 97},
            ],
        })
        self.assertEqual(r.status_code, 201, r.data)
        ds = r.get_json()["data_source"]
        sid = ds["id"]
        tname = ds["table_name"]
        self.assertEqual(ds["row_count"], 2)

        # Append rows
        r = self.client.post(f"/api/data/sources/{sid}/rows", json={
            "mode": "append",
            "rows": [
                {"scenario": "S4_HELP", "model": "faster-whisper", "latency_ms": 6616.8, "risk_score": 100},
            ],
        })
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.get_json()["total_rows"], 3)

        # Query dataset via /api/data/query
        r = self.client.post("/api/data/query", json={
            "data_source_id": sid,
            "query": f'SELECT scenario, risk_score FROM "{tname}" WHERE risk_score >= 90 ORDER BY risk_score DESC',
        })
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(len(r.get_json()["rows"]), 2)

        # Reject mismatched columns cleanly
        r = self.client.post(f"/api/data/sources/{sid}/rows", json={
            "mode": "append",
            "rows": [{"nonexistent_col": 123}],
        })
        self.assertEqual(r.status_code, 400)

        # Replace rows cleanly
        r = self.client.post(f"/api/data/sources/{sid}/rows", json={
            "mode": "replace",
            "rows": [{"scenario": "S8_BURST", "model": "sherpa-onnx", "latency_ms": 436.3, "risk_score": 100}],
        })
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.get_json()["total_rows"], 1)

    def test_03_http_mcp_endpoint(self):
        # Initialize
        r = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["result"]["serverInfo"]["name"], "pm_tool")

        # Notification returns 204
        r = self.client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(r.status_code, 204)

        # tools/list
        r = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = [t["name"] for t in r.get_json()["result"]["tools"]]
        self.assertIn("pm_create_story", tools)
        self.assertIn("pm_create_dataset", tools)
        self.assertIn("pm_write_dataset_rows", tools)

        # tools/call via /mcp -> create project, story, artifact
        r = self.client.post("/mcp", json={
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "pm_create_project", "arguments": {"name": "MCP HTTP Test"}},
        })
        proj = json.loads(r.get_json()["result"]["content"][0]["text"])
        r = self.client.post("/mcp", json={
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "pm_create_artifact", "arguments": {
                "title": "MCP Architecture Note",
                "content": "# Hello from MCP",
                "doc_type": "rfc",
                "project_id": proj["id"],
            }},
        })
        art_res = json.loads(r.get_json()["result"]["content"][0]["text"])
        self.assertTrue(art_res["success"])

    def test_04_stdio_subprocess_direct_and_live_http_forwarding(self):
        env = dict(os.environ)
        env["LOCALAPPDATA"] = TEMP_ROOT

        # Spin up real temporary Flask HTTP server to test runtime_port.json discovery + HTTP forwarding
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        from werkzeug.serving import make_server
        srv = make_server("127.0.0.1", port, self.app)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port_file = Path(TEMP_ROOT) / "PMTool" / "runtime_port.json"
            port_file.parent.mkdir(parents=True, exist_ok=True)
            port_file.write_text(json.dumps({"app": "pm_tool", "port": port, "url": f"http://127.0.0.1:{port}"}))

            requests = [
                {"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {
                    "name": "pm_create_project", "arguments": {"name": "Stdio Live Project"},
                }},
                {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {
                    "name": "pm_create_dataset",
                    "arguments": {
                        "name": "Pilot Testers",
                        "rows": [{"campus": "MUJ", "zone": "Zone 1", "testers": 100}],
                    },
                }},
            ]
            proc = subprocess.run(
                [sys.executable, str(REPO_DIR / "mcp_server.py")],
                input="\n".join(json.dumps(x) for x in requests) + "\n",
                text=True,
                capture_output=True,
                env=env,
                timeout=15,
                check=True,
            )
            out_lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
            self.assertEqual(len(out_lines), 3)  # notification omitted cleanly
            self.assertFalse(out_lines[1]["result"]["isError"], out_lines[1])
            ds_out = json.loads(out_lines[2]["result"]["content"][0]["text"])
            self.assertTrue(ds_out["success"])
            self.assertEqual(ds_out["data_source"]["row_count"], 1)
        finally:
            srv.shutdown()

        # Now verify offline/direct fallback after server shutdown
        if (Path(TEMP_ROOT) / "PMTool" / "runtime_port.json").exists():
            (Path(TEMP_ROOT) / "PMTool" / "runtime_port.json").unlink()
        proc2 = subprocess.run(
            [sys.executable, str(REPO_DIR / "mcp_server.py")],
            input=json.dumps({"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {
                "name": "pm_list_projects", "arguments": {},
            }}) + "\n",
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
            check=True,
        )
        out2 = json.loads(proc2.stdout.strip())
        proj_list = json.loads(out2["result"]["content"][0]["text"])
        self.assertGreaterEqual(proj_list["count"], 1)

    def test_05_optimistic_concurrency_and_wal_dataset_contention(self):
        import concurrent.futures

        # 1. Story optimistic version check (409 on stale version)
        r = self.client.post("/api/projects", json={"name": "Concurrency Guard"})
        pid = r.get_json()["id"]
        r = self.client.post("/api/tasks", json={"project_id": pid, "title": "V1 Story"})
        task = r.get_json()
        self.assertEqual(task["sync_status"], "local")
        v1 = task["version"]

        # Valid update with matching version succeeds and bumps version
        r_ok = self.client.patch(f"/api/tasks/{task['id']}", json={"title": "V2 Story", "expected_version": v1})
        self.assertEqual(r_ok.status_code, 200, r_ok.data)
        self.assertEqual(r_ok.get_json()["version"], v1 + 1)

        # Stale update using v1 fails cleanly with 409 Conflict
        r_conflict = self.client.patch(f"/api/tasks/{task['id']}", json={"title": "Stale Writer", "expected_version": v1})
        self.assertEqual(r_conflict.status_code, 409, r_conflict.data)
        self.assertTrue(r_conflict.get_json()["conflict"])

        # 2. Artifact optimistic updated_at guard (409)
        r_art = self.client.post("/api/artifacts", json={"title": "Live Spec", "content": "v1"})
        art = r_art.get_json()["artifact"]
        ts1 = art["updated_at"]
        r_a1 = self.client.put(f"/api/artifacts/{art['id']}", json={"content": "v2", "expected_updated_at": ts1})
        self.assertEqual(r_a1.status_code, 200)
        r_a2 = self.client.put(f"/api/artifacts/{art['id']}", json={"content": "stale", "expected_updated_at": ts1})
        self.assertEqual(r_a2.status_code, 409)

        # 3. Multi-thread simultaneous dataset writes under WAL + CrossProcessLock
        r_ds = self.client.post("/api/data/sources/json", json={
            "name": "Concurrent Pilot Logs",
            "project_id": pid,
            "rows": [{"worker": "init", "seq": 0}],
        })
        self.assertEqual(r_ds.status_code, 201)
        sid = r_ds.get_json()["data_source"]["id"]
        ds_ts = r_ds.get_json()["data_source"]["updated_at"]

        import data_engine

        def append_worker(idx):
            return data_engine.write_dataset_rows(sid, [{"worker": f"w{idx}", "seq": idx}], mode="append")

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(append_worker, range(1, 13)))
        self.assertEqual(len(results), 12)
        ds_after = db.get_data_source(sid)
        self.assertEqual(ds_after["row_count"], 13)

        # Stale dataset expected_updated_at rejects with 409
        r_ds_stale = self.client.post(f"/api/data/sources/{sid}/rows", json={
            "mode": "append",
            "expected_updated_at": ds_ts,
            "rows": [{"worker": "stale", "seq": 99}],
        })
        self.assertEqual(r_ds_stale.status_code, 409)

        # Incremental sync_events recorded all mutations
        r_ev = self.client.get("/api/sync/events?since=0")
        self.assertEqual(r_ev.status_code, 200)
        self.assertGreaterEqual(r_ev.get_json()["latest_seq"], 4)

    def test_06_jira_outpost_outbound_errors_and_conflict_resolution(self):
        from unittest.mock import patch

        r_proj = self.client.post("/api/projects", json={"name": "Jira Bidirectional"})
        pid = r_proj.get_json()["id"]
        db.set_outpost_config(
            provider="jira",
            base_url="https://acme-jira.atlassian.net",
            auth_token="dummy_tok",
            user_email="pm@acme.com",
            project_key="ARIA",
            is_active=1,
        )
        # Mark project linked directly without needing remote ping
        with db.get_db() as conn:
            with conn:
                conn.execute(
                    "UPDATE projects SET is_outpost_dictated = 1, outpost_provider = 'jira', outpost_project_key = 'ARIA' WHERE id = ?",
                    (pid,),
                )

        # Create story while Jira network throws -> saved cleanly as 'pending_push' with error tracked
        with patch("adapters.jira_ticket_adapter.JiraTicketAdapter._http_request", side_effect=RuntimeError("Jira offline")):
            r_t = self.client.post("/api/tasks", json={"project_id": pid, "title": "Queued Story", "ticket_type": "story"})
            self.assertEqual(r_t.status_code, 201)
            q_task = r_t.get_json()
            self.assertEqual(q_task["sync_status"], "pending_push")
            self.assertIsNone(q_task["external_id"])

        # Now Jira comes online -> bidirectional sync pushes pending story FIRST, then pulls remote
        def fake_jira(endpoint, method="GET", data=None, timeout=10.0):
            if method == "POST" and endpoint == "/rest/api/3/issue":
                return {"key": "ARIA-101"}
            if method == "GET" and endpoint.startswith("/rest/api/3/search"):
                return {
                    "issues": [
                        {
                            "key": "ARIA-101",
                            "fields": {
                                "summary": "Queued Story UPDATED IN JIRA",
                                "status": {"name": "todo"},
                                "issuetype": {"name": "Story"},
                                "labels": ["remote-edit"],
                                "assignee": None,
                            },
                        }
                    ]
                }
            return {}

        # 1) Push pending local story cleanly without duplicate row
        with patch("adapters.jira_ticket_adapter.JiraTicketAdapter._http_request", side_effect=fake_jira):
            r_push = self.client.post(f"/api/projects/{pid}/sync-outpost", json={"direction": "push"})
            self.assertEqual(r_push.status_code, 200, r_push.data)
            self.assertEqual(r_push.get_json()["pushed_count"], 1)

        pushed_task = db.get_task(q_task["id"])
        self.assertEqual(pushed_task["external_id"], "ARIA-101")
        self.assertEqual(pushed_task["sync_status"], "synced")

        # 2) Simulate local dirty edit AFTER sync (without auto-push) + remote Jira change -> conflict!
        self.client.patch(f"/api/tasks/{q_task['id']}", json={"title": "Local Edited Title", "auto_sync": False})
        with db.get_db() as conn:
            with conn:
                conn.execute("UPDATE tasks SET last_synced_at = '2000-01-01 00:00:00' WHERE id = ?", (q_task["id"],))

        with patch("adapters.jira_ticket_adapter.JiraTicketAdapter._http_request", side_effect=fake_jira):
            r_pull = self.client.post(f"/api/projects/{pid}/sync-outpost", json={"direction": "pull"})
            self.assertEqual(r_pull.status_code, 200, r_pull.data)
            self.assertEqual(r_pull.get_json()["conflicts_count"], 1)

        conflicted = db.get_task(q_task["id"])
        self.assertEqual(conflicted["sync_status"], "conflict")
        self.assertEqual(conflicted["title"], "Local Edited Title")  # Local edit preserved!

        # 3) Resolve conflict keeping remote Jira state
        r_res = self.client.post(f"/api/tasks/{q_task['id']}/resolve-conflict", json={"resolution": "keep_remote"})
        self.assertEqual(r_res.status_code, 200, r_res.data)
        resolved = r_res.get_json()["task"]
        self.assertEqual(resolved["sync_status"], "synced")
        self.assertEqual(resolved["title"], "Queued Story UPDATED IN JIRA")


if __name__ == "__main__":
    unittest.main(verbosity=2)
