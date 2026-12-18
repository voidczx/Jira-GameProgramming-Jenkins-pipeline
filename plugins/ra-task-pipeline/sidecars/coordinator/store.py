#!/usr/bin/env python3
"""Atomic SQLite WAL store for the RA Task Pipeline Coordinator.

Shared between:
  - sidecars/coordinator/main.py (persistent 0-token Sidecar daemon)
  - scripts/ra_coord.py          (deterministic CLI called by worker/manager sessions)
  - scripts/coord_hook.py        (lightweight PreToolUse hard guard)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

RESOURCE_MODES = ("READ_ONLY_MCP", "PIE_EXCLUSIVE", "EXCLUSIVE_SHUTDOWN_BUILD")
MODE_RANK = {
    "READ_ONLY_MCP": 1,
    "PIE_EXCLUSIVE": 2,
    "EXCLUSIVE_SHUTDOWN_BUILD": 3,
}

# Phases considered settled/waiting on human (no longer actively executing agent steps)
USER_WAIT_PHASES = ("BLOCKED_OR_DECISION", "CLOSEOUT_WAIT")
TERMINAL_PHASES = ("CLOSED", "ARCHIVED")
ACTIVE_WORK_PHASES = ("INTAKE", "VERIFY_AND_EXEC", "READY_FOR_DELIVERY", "DELIVERY", "BUILD_WATCH")
AGENT_EDITOR_ORIGINS = ("agent_rhi_pool", "agent_headless")
EDITOR_NEED_PHASES = ("INTAKE", "VERIFY_AND_EXEC", "BLOCKED_OR_DECISION", "DELIVERY")

LEASE_EVENT_KINDS = (
    "LEASE_GRANT",
    "LEASE_QUEUE",
    "LEASE_PROMOTE",
    "LEASE_RELEASE",
    "LEASE_REVOKE",
    "LEASE_EXPIRE",
)
ANOMALY_EVENT_KINDS = (
    "FILE_CONFLICT",
    "USER_EDITOR_BLOCK",
    "EXTERNAL_EDITOR_OCCUPATION",
    "EXTERNAL_AGENT_OCCUPATION",
    "EDITOR_TOPOLOGY_CONFLICT",
    "EDITOR_PREEMPTED",
    "MANAGER_DIRECTIVE",
    "WATCHDOG_OFFLINE_UASSET",
    "WATCHDOG_SPIN_SUSPECTED",
    "WATCHDOG_BG_TASK_STALLED",
    "WATCHDOG_IDLE_STUCK",
    "AUTO_NUDGE",
    "AUTO_NUDGE_BG_STALL",
    "MANUAL_ESCALATION",
    "MANAGER_SPAWN",
    "MANAGER_RETIRE",
)


def now_ts() -> float:
    return time.time()


def probe_transcript_tail_anchor(conv_id: str, app_data_dir: Optional[Path] = None) -> Tuple[int, int]:
    """Return (eof_byte_offset_at_newline, max_step_index) for conv_id's transcript.jsonl.

    Used when registering a task (or initializing watchdog_state) so mid-session onboarding
    never replays pre-pipeline historical .uasset reads or stale compactions.
    """
    cid = (conv_id or "").strip()
    if not cid:
        return 0, -1
    if app_data_dir is not None:
        base = Path(app_data_dir)
    else:
        env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
        base = Path(env_dir) if env_dir else (Path.home() / ".gemini" / "antigravity")
    p = base / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not p.is_file():
        return 0, -1
    try:
        size = p.stat().st_size
        if size <= 0:
            return 0, -1
        tail_bytes = 64 * 1024
        start = max(0, size - tail_bytes)
        with p.open("rb") as fh:
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return 0, -1

    last_nl = raw.rfind(b"\n")
    if last_nl < 0:
        return size, -1
    eof_offset = start + last_nl + 1
    max_step = -1
    for line in raw[: last_nl + 1].decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            si = int(obj.get("step_index", -1))
            if si > max_step:
                max_step = si
        except (ValueError, TypeError):
            continue
    return eof_offset, max_step


def normalize_rel_path(raw: str, project_root: str = r"C:\Zero") -> str:
    """Normalize a file path relative to project_root using lowercase-safe forward slashes."""
    s = (raw or "").strip().strip('"').strip("'")
    if not s:
        return ""
    s_norm = s.replace("\\", "/")
    root_norm = (project_root or "").replace("\\", "/").rstrip("/")
    if root_norm and s_norm.lower().startswith((root_norm + "/").lower()):
        s_norm = s_norm[len(root_norm) + 1 :]
    while s_norm.startswith("./"):
        s_norm = s_norm[2:]
    return s_norm.lstrip("/")


class CoordinatorStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    jira_key TEXT DEFAULT '',
                    task_type TEXT DEFAULT 'bug',
                    task_dir TEXT DEFAULT '',
                    conv_id TEXT DEFAULT '',
                    agent_kind TEXT NOT NULL DEFAULT '',
                    title TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    phase TEXT DEFAULT 'INTAKE',
                    status TEXT DEFAULT 'ACTIVE',
                    registered_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_heartbeat_at REAL NOT NULL,
                    heartbeat_note TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_conv ON tasks(conv_id);
                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

                CREATE TABLE IF NOT EXISTS task_files (
                    task_id TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    intent TEXT NOT NULL DEFAULT 'edit',
                    note TEXT DEFAULT '',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (task_id, rel_path)
                );
                CREATE INDEX IF NOT EXISTS idx_task_files_path ON task_files(rel_path);

                CREATE TABLE IF NOT EXISTS leases (
                    lease_id TEXT PRIMARY KEY,
                    resource_mode TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    conv_id TEXT NOT NULL,
                    purpose TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    acquired_at REAL NOT NULL,
                    renewed_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    released_at REAL,
                    release_note TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_leases_status ON leases(status);
                CREATE INDEX IF NOT EXISTS idx_leases_conv ON leases(conv_id, status);

                CREATE TABLE IF NOT EXISTS lease_queue (
                    queue_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    resource_mode TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    conv_id TEXT NOT NULL,
                    purpose TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'WAITING',
                    enqueued_at REAL NOT NULL,
                    skip_count INTEGER NOT NULL DEFAULT 0,
                    granted_lease_id TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_queue_status ON lease_queue(status, queue_id);

                CREATE TABLE IF NOT EXISTS editors (
                    pid INTEGER PRIMARY KEY,
                    origin TEXT NOT NULL DEFAULT 'unknown',
                    launched_by_task_id TEXT DEFAULT '',
                    launched_by_conv_id TEXT DEFAULT '',
                    is_headless INTEGER NOT NULL DEFAULT 0,
                    is_interactive INTEGER NOT NULL DEFAULT 1,
                    command_line TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ALIVE',
                    first_seen_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS watchdog_state (
                    conv_id TEXT PRIMARY KEY,
                    transcript_offset INTEGER NOT NULL DEFAULT 0,
                    last_step_index INTEGER NOT NULL DEFAULT -1,
                    last_progress_step INTEGER NOT NULL DEFAULT -1,
                    last_report_mtime REAL NOT NULL DEFAULT 0,
                    last_timeline_mtime REAL NOT NULL DEFAULT 0,
                    compaction_timestamps_json TEXT NOT NULL DEFAULT '[]',
                    pending_bg_tasks_json TEXT NOT NULL DEFAULT '{}',
                    nudge_count INTEGER NOT NULL DEFAULT 0,
                    last_nudge_at REAL NOT NULL DEFAULT 0,
                    waiting_key TEXT NOT NULL DEFAULT '',
                    waiting_since REAL NOT NULL DEFAULT 0,
                    waiting_alerted INTEGER NOT NULL DEFAULT 0,
                    last_escalated_key TEXT NOT NULL DEFAULT '',
                    last_escalated_at REAL NOT NULL DEFAULT 0,
                    idle_with_lease_since REAL NOT NULL DEFAULT 0,
                    missed_sched_flag INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    kind TEXT NOT NULL,
                    task_id TEXT DEFAULT '',
                    conv_id TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    payload_json TEXT DEFAULT '{}',
                    handled INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_events_handled ON events(handled, event_id);

                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS session_archive_requests (
                    conv_id TEXT PRIMARY KEY,
                    task_id TEXT DEFAULT '',
                    agent_kind TEXT NOT NULL DEFAULT '',
                    reason TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    requested_at REAL NOT NULL,
                    processed_at REAL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_archive_req_status ON session_archive_requests(status, requested_at);
                """
            )
            # Safe schema migration for existing SQLite files
            ws_cols = {r["name"] for r in conn.execute("PRAGMA table_info(watchdog_state)").fetchall()}
            if "pending_bg_tasks_json" not in ws_cols:
                conn.execute("ALTER TABLE watchdog_state ADD COLUMN pending_bg_tasks_json TEXT NOT NULL DEFAULT '{}'")
            if "missed_sched_flag" not in ws_cols:
                conn.execute("ALTER TABLE watchdog_state ADD COLUMN missed_sched_flag INTEGER NOT NULL DEFAULT 0")
            task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            if "agent_kind" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN agent_kind TEXT NOT NULL DEFAULT ''")
            arch_cols = {r["name"] for r in conn.execute("PRAGMA table_info(session_archive_requests)").fetchall()}
            if "agent_kind" not in arch_cols:
                conn.execute("ALTER TABLE session_archive_requests ADD COLUMN agent_kind TEXT NOT NULL DEFAULT ''")
        finally:
            conn.close()

    # ---- KV Helpers ----

    def get_kv(self, key: str, default: str = "") -> str:
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row is not None else default
        finally:
            conn.close()

    def set_kv(self, key: str, value: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
        finally:
            conn.close()

    def delete_kv(self, key: str) -> None:
        conn = self._connect()
        try:
            conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        finally:
            conn.close()

    # ---- Events ----

    def _record_event_tx(
        self,
        conn: sqlite3.Connection,
        kind: str,
        summary: str,
        *,
        task_id: str = "",
        conv_id: str = "",
        payload: Optional[Dict[str, Any]] = None,
        handled: int = 1,
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO events(created_at, kind, task_id, conv_id, summary, payload_json, handled)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_ts(),
                kind,
                task_id,
                conv_id,
                summary,
                json.dumps(payload or {}, ensure_ascii=False),
                int(handled),
            ),
        )
        return int(cur.lastrowid)

    def record_event(
        self,
        kind: str,
        summary: str,
        *,
        task_id: str = "",
        conv_id: str = "",
        payload: Optional[Dict[str, Any]] = None,
        handled: int = 1,
    ) -> int:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            eid = self._record_event_tx(
                conn,
                kind,
                summary,
                task_id=task_id,
                conv_id=conv_id,
                payload=payload,
                handled=handled,
            )
            conn.execute("COMMIT")
            return eid
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _parse_event_rows(rows: List[sqlite3.Row]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.pop("payload_json") or "{}")
            except ValueError:
                d["payload"] = {}
            out.append(d)
        return out

    def get_max_event_id(self) -> int:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COALESCE(MAX(event_id), 0) AS max_id FROM events").fetchone()
            return int(row["max_id"]) if row is not None else 0
        finally:
            conn.close()

    def list_events_after(self, after_event_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM events WHERE event_id > ? ORDER BY event_id ASC LIMIT ?",
                (int(after_event_id), int(limit)),
            ).fetchall()
            return self._parse_event_rows(rows)
        finally:
            conn.close()

    def list_unhandled_events(self, limit: int = 20) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM events WHERE handled = 0 ORDER BY event_id ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return self._parse_event_rows(rows)
        finally:
            conn.close()

    def mark_events_handled(self, event_ids: List[int]) -> None:
        if not event_ids:
            return
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in event_ids)
            conn.execute(f"UPDATE events SET handled = 1 WHERE event_id IN ({placeholders})", [int(i) for i in event_ids])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def recent_events(self, limit: int = 25, kinds: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            if kinds:
                clean_kinds = [str(k).strip() for k in kinds if str(k).strip()]
                if not clean_kinds:
                    return []
                placeholders = ",".join("?" for _ in clean_kinds)
                rows = conn.execute(
                    f"SELECT * FROM events WHERE kind IN ({placeholders}) ORDER BY event_id DESC LIMIT ?",
                    [*clean_kinds, int(limit)],
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events ORDER BY event_id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return self._parse_event_rows(rows)
        finally:
            conn.close()

    # ---- Tasks & File-Scope Observability ----

    @staticmethod
    def _derive_task_status(phase: str) -> str:
        p = (phase or "INTAKE").upper()
        if p in TERMINAL_PHASES:
            return "CLOSED"
        if p in USER_WAIT_PHASES:
            return "WAITING_USER"
        return "ACTIVE"

    def register_task(
        self,
        *,
        task_id: str,
        conv_id: str,
        jira_key: str = "",
        task_type: str = "bug",
        task_dir: str = "",
        title: str = "",
        summary: str = "",
        phase: str = "INTAKE",
        takeover: bool = False,
        feishu_handled: bool = False,
        agent_kind: str = "",
        initial_transcript_offset: Optional[int] = None,
        initial_step_index: Optional[int] = None,
        app_data_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        ts = now_ts()
        tid = task_id.strip()
        cid = conv_id.strip()
        jkey = jira_key.strip().upper()
        akind = (agent_kind or "").strip().lower()
        status = self._derive_task_status(phase)
        seed_offset = initial_transcript_offset
        seed_step = initial_step_index
        if cid and seed_offset is None:
            eof_off, eof_si = probe_transcript_tail_anchor(cid, app_data_dir=app_data_dir)
            if eof_off > 0:
                seed_offset = eof_off
                if seed_step is None:
                    seed_step = eof_si
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Prevent two concurrent conversations working the same task_id or jira_key
            existing = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            if existing and existing["status"] == "ACTIVE" and existing["conv_id"] and existing["conv_id"] != cid:
                active_lease = conn.execute(
                    "SELECT lease_id, resource_mode FROM leases WHERE conv_id = ? AND status = 'ACTIVE' LIMIT 1",
                    (existing["conv_id"],),
                ).fetchone()
                if not takeover or active_lease is not None:
                    conn.execute("ROLLBACK")
                    reason = (
                        f"Task {tid} is already active under conversation {existing['conv_id'][:8]}"
                        + (f" holding {active_lease['resource_mode']}" if active_lease else "")
                    )
                    return {
                        "ok": False,
                        "conflict": True,
                        "error": reason,
                        "existing_conv_id": existing["conv_id"],
                    }

            if jkey:
                dup_jira = conn.execute(
                    "SELECT task_id, conv_id FROM tasks WHERE jira_key = ? AND task_id != ? AND status = 'ACTIVE' AND conv_id != ?",
                    (jkey, tid, cid),
                ).fetchone()
                if dup_jira and not takeover:
                    conn.execute("ROLLBACK")
                    return {
                        "ok": False,
                        "conflict": True,
                        "error": f"Jira {jkey} is already active in task {dup_jira['task_id']} (conv {dup_jira['conv_id'][:8]})",
                        "existing_task_id": dup_jira["task_id"],
                        "existing_conv_id": dup_jira["conv_id"],
                    }

            if existing:
                conn.execute(
                    """
                    UPDATE tasks
                    SET jira_key = COALESCE(NULLIF(?, ''), jira_key),
                        task_type = COALESCE(NULLIF(?, ''), task_type),
                        task_dir = COALESCE(NULLIF(?, ''), task_dir),
                        conv_id = ?,
                        agent_kind = COALESCE(NULLIF(?, ''), agent_kind),
                        title = COALESCE(NULLIF(?, ''), title),
                        summary = COALESCE(NULLIF(?, ''), summary),
                        phase = ?,
                        status = ?,
                        updated_at = ?,
                        last_heartbeat_at = ?
                    WHERE task_id = ?
                    """,
                    (jkey, task_type, task_dir, cid, akind, title, summary, phase, status, ts, ts, tid),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO tasks(task_id, jira_key, task_type, task_dir, conv_id, agent_kind, title, summary, phase, status, registered_at, updated_at, last_heartbeat_at, heartbeat_note)
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
                    """,
                    (tid, jkey, task_type, task_dir, cid, akind, title, summary, phase, status, ts, ts, ts),
                )

            # Clear batch_settled_since whenever active work registers
            if status == "ACTIVE":
                conn.execute("DELETE FROM kv WHERE key = 'batch_settled_since'")
            # Cancel any pending archive request for this conversation when active/waiting work resumes
            if status != "CLOSED" and cid:
                conn.execute(
                    """
                    UPDATE session_archive_requests
                    SET status = 'CANCELLED', processed_at = ?, last_error = 'new task registered in conversation'
                    WHERE conv_id = ? AND status = 'PENDING'
                    """,
                    (ts, cid),
                )

            # Anchor watchdog_state to current transcript EOF so mid-session onboarding only watches incremental activity
            if cid and seed_offset is not None:
                eff_off = max(0, int(seed_offset))
                eff_step = int(seed_step) if seed_step is not None else -1
                conn.execute(
                    """
                    INSERT INTO watchdog_state(conv_id, transcript_offset, last_step_index, last_progress_step, updated_at)
                    VALUES(?, ?, ?, ?, ?)
                    ON CONFLICT(conv_id) DO UPDATE SET
                        transcript_offset = MAX(watchdog_state.transcript_offset, excluded.transcript_offset),
                        last_step_index = MAX(watchdog_state.last_step_index, excluded.last_step_index),
                        last_progress_step = MAX(watchdog_state.last_progress_step, excluded.last_progress_step),
                        updated_at = excluded.updated_at
                    """,
                    (cid, eff_off, eff_step, eff_step, ts),
                )

            self._record_event_tx(
                conn,
                "TASK_REGISTER",
                f"Registered {tid} ({phase}) for conv {cid[:8]}",
                task_id=tid,
                conv_id=cid,
                payload={
                    "jira_key": jkey,
                    "phase": phase,
                    "status": status,
                    "agent_kind": akind,
                    "title": title,
                    "summary": summary[:200],
                    "takeover": takeover,
                    "feishu_handled": bool(feishu_handled),
                },
                handled=1,
            )
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            conn.execute("COMMIT")
            return {"ok": True, "task": dict(row)}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def update_task_phase(
        self,
        *,
        task_id: str,
        phase: str,
        summary: str = "",
        note: str = "",
        feishu_handled: bool = False,
    ) -> Dict[str, Any]:
        ts = now_ts()
        status = self._derive_task_status(phase)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return {"ok": False, "error": f"Unknown task_id: {task_id}"}
            old_phase = str(row["phase"] or "")
            old_status = str(row["status"] or "")
            conn.execute(
                """
                UPDATE tasks
                SET phase = ?,
                    status = ?,
                    summary = COALESCE(NULLIF(?, ''), summary),
                    heartbeat_note = COALESCE(NULLIF(?, ''), heartbeat_note),
                    updated_at = ?,
                    last_heartbeat_at = ?
                WHERE task_id = ?
                """,
                (phase, status, summary, note, ts, ts, task_id),
            )
            if status == "ACTIVE":
                conn.execute("DELETE FROM kv WHERE key = 'batch_settled_since'")
            if status != "CLOSED" and row["conv_id"]:
                conn.execute(
                    """
                    UPDATE session_archive_requests
                    SET status = 'CANCELLED', processed_at = ?, last_error = 'task phase reopened'
                    WHERE conv_id = ? AND status = 'PENDING'
                    """,
                    (ts, str(row["conv_id"])),
                )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if old_phase != phase or old_status != status:
                eff_summary = (summary or str(updated["summary"] or ""))[:300]
                self._record_event_tx(
                    conn,
                    "TASK_PHASE_CHANGE",
                    f"Task {task_id} phase {old_phase} -> {phase}" + (f": {eff_summary[:120]}" if eff_summary else ""),
                    task_id=task_id,
                    conv_id=str(row["conv_id"] or ""),
                    payload={
                        "old_phase": old_phase,
                        "new_phase": phase,
                        "old_status": old_status,
                        "new_status": status,
                        "summary": eff_summary,
                        "feishu_handled": bool(feishu_handled),
                    },
                    handled=1,
                )
            conn.execute("COMMIT")
            return {"ok": True, "task": dict(updated)}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def heartbeat(
        self,
        *,
        task_id: str = "",
        conv_id: str = "",
        summary: str = "",
        note: str = "",
        phase: str = "",
        feishu_handled: bool = False,
        app_data_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        ts = now_ts()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if task_id:
                row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE conv_id = ? AND status != 'CLOSED' ORDER BY updated_at DESC LIMIT 1",
                    (conv_id,),
                ).fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return {"ok": False, "error": f"No active task found for task_id={task_id!r} conv_id={conv_id!r}"}
            old_phase = str(row["phase"] or "")
            old_status = str(row["status"] or "")
            new_phase = phase or old_phase
            new_status = self._derive_task_status(new_phase)
            conn.execute(
                """
                UPDATE tasks
                SET phase = ?,
                    status = ?,
                    summary = COALESCE(NULLIF(?, ''), summary),
                    heartbeat_note = COALESCE(NULLIF(?, ''), heartbeat_note),
                    updated_at = ?,
                    last_heartbeat_at = ?
                WHERE task_id = ?
                """,
                (new_phase, new_status, summary, note, ts, ts, row["task_id"]),
            )
            if new_status == "ACTIVE":
                conn.execute("DELETE FROM kv WHERE key = 'batch_settled_since'")
            # Reset watchdog progress anchor & compaction counter on explicit heartbeat
            cid = row["conv_id"]
            if cid:
                existing_ws = conn.execute("SELECT conv_id FROM watchdog_state WHERE conv_id = ?", (cid,)).fetchone()
                if existing_ws:
                    conn.execute(
                        """
                        UPDATE watchdog_state
                        SET nudge_count = 0,
                            last_progress_step = last_step_index,
                            compaction_timestamps_json = '[]',
                            updated_at = ?
                        WHERE conv_id = ?
                        """,
                        (ts, cid),
                    )
                else:
                    eof_off, eof_si = probe_transcript_tail_anchor(str(cid), app_data_dir=app_data_dir)
                    conn.execute(
                        """
                        INSERT INTO watchdog_state(
                            conv_id, transcript_offset, last_step_index, last_progress_step,
                            compaction_timestamps_json, nudge_count, updated_at
                        )
                        VALUES(?, ?, ?, ?, '[]', 0, ?)
                        """,
                        (cid, eof_off, eof_si, eof_si, ts),
                    )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (row["task_id"],)).fetchone()
            if new_phase != old_phase or new_status != old_status:
                eff_summary = (summary or str(updated["summary"] or ""))[:300]
                self._record_event_tx(
                    conn,
                    "TASK_PHASE_CHANGE",
                    f"Task {row['task_id']} phase {old_phase} -> {new_phase}" + (f": {eff_summary[:120]}" if eff_summary else ""),
                    task_id=str(row["task_id"]),
                    conv_id=str(cid or ""),
                    payload={
                        "old_phase": old_phase,
                        "new_phase": new_phase,
                        "old_status": old_status,
                        "new_status": new_status,
                        "summary": eff_summary,
                        "feishu_handled": bool(feishu_handled),
                    },
                    handled=1,
                )
            conn.execute("COMMIT")
            return {"ok": True, "task": dict(updated)}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def declare_files(
        self,
        *,
        task_id: str,
        files: List[str],
        intent: str = "edit",
        note: str = "",
        replace: bool = False,
        project_root: str = r"C:\Zero",
    ) -> Dict[str, Any]:
        ts = now_ts()
        intent_clean = "read" if (intent or "").lower() == "read" else "edit"
        norm_files = []
        for f in files:
            nf = normalize_rel_path(f, project_root=project_root)
            if nf and nf not in norm_files:
                norm_files.append(nf)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            trow = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not trow:
                conn.execute("ROLLBACK")
                return {"ok": False, "error": f"Unknown task_id: {task_id} (register first)"}

            if replace:
                conn.execute("DELETE FROM task_files WHERE task_id = ? AND intent = ?", (task_id, intent_clean))

            for nf in norm_files:
                conn.execute(
                    """
                    INSERT INTO task_files(task_id, rel_path, intent, note, updated_at)
                    VALUES(?, ?, ?, ?, ?)
                    ON CONFLICT(task_id, rel_path) DO UPDATE SET
                        intent = excluded.intent,
                        note = COALESCE(NULLIF(excluded.note, ''), task_files.note),
                        updated_at = excluded.updated_at
                    """,
                    (task_id, nf, intent_clean, note, ts),
                )

            # Detect edit overlaps against other non-closed tasks
            conflicts: List[Dict[str, Any]] = []
            if intent_clean == "edit" and norm_files:
                placeholders = ",".join("?" for _ in norm_files)
                rows = conn.execute(
                    f"""
                    SELECT tf.task_id, tf.rel_path, tf.intent, t.conv_id, t.jira_key, t.phase, t.summary
                    FROM task_files tf
                    JOIN tasks t ON t.task_id = tf.task_id
                    WHERE tf.task_id != ?
                      AND tf.intent = 'edit'
                      AND t.status != 'CLOSED'
                      AND LOWER(tf.rel_path) IN ({placeholders})
                    """,
                    [task_id] + [p.lower() for p in norm_files],
                ).fetchall()
                for r in rows:
                    conflicts.append(dict(r))

            if conflicts:
                self._record_event_tx(
                    conn,
                    "FILE_CONFLICT",
                    f"File edit overlap detected for {task_id}: {', '.join(sorted({c['rel_path'] for c in conflicts}))}",
                    task_id=task_id,
                    conv_id=trow["conv_id"],
                    payload={"conflicts": conflicts},
                    handled=0,  # Unhandled -> Sidecar escalates to Manager!
                )

            conn.execute("COMMIT")
            return {
                "ok": True,
                "task_id": task_id,
                "declared": norm_files,
                "intent": intent_clean,
                "conflicts": conflicts,
            }
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def unregister_task(
        self,
        *,
        task_id: str,
        final_phase: str = "CLOSED",
        feishu_handled: bool = False,
    ) -> Dict[str, Any]:
        ts = now_ts()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return {"ok": False, "error": f"Unknown task_id: {task_id}"}
            active_task_leases = conn.execute(
                "SELECT lease_id, resource_mode, conv_id FROM leases WHERE task_id = ? AND status = 'ACTIVE'",
                (task_id,),
            ).fetchall()
            conn.execute(
                "UPDATE tasks SET phase = ?, status = 'CLOSED', updated_at = ? WHERE task_id = ?",
                (final_phase, ts, task_id),
            )
            conn.execute(
                "UPDATE leases SET status = 'RELEASED', released_at = ?, release_note = 'task closed' WHERE task_id = ? AND status = 'ACTIVE'",
                (ts, task_id),
            )
            for al in active_task_leases:
                self._record_event_tx(
                    conn,
                    "LEASE_RELEASE",
                    f"RELEASED {al['resource_mode']} ({al['lease_id']}) from {task_id} (task closed)",
                    task_id=task_id,
                    conv_id=str(al["conv_id"] or row["conv_id"] or ""),
                    payload={"lease_id": al["lease_id"], "note": "task closed"},
                    handled=1,
                )
            conn.execute(
                "UPDATE lease_queue SET status = 'CANCELLED' WHERE task_id = ? AND status = 'WAITING'",
                (task_id,),
            )
            conn.execute("DELETE FROM task_files WHERE task_id = ?", (task_id,))
            self._record_event_tx(
                conn,
                "TASK_CLOSE",
                f"Closed task {task_id} ({final_phase})",
                task_id=task_id,
                conv_id=row["conv_id"],
                payload={"final_phase": final_phase, "feishu_handled": bool(feishu_handled)},
                handled=1,
            )
            conn.execute("COMMIT")
            return {"ok": True, "task_id": task_id, "phase": final_phase}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # ---- Editor Registry ----

    def register_editor(
        self,
        *,
        pid: int,
        origin: str,
        task_id: str = "",
        conv_id: str = "",
        is_headless: bool = False,
        is_interactive: bool = True,
        command_line: str = "",
    ) -> Dict[str, Any]:
        ts = now_ts()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO editors(pid, origin, launched_by_task_id, launched_by_conv_id, is_headless, is_interactive, command_line, status, first_seen_at, last_seen_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, 'ALIVE', ?, ?)
                ON CONFLICT(pid) DO UPDATE SET
                    origin = CASE WHEN excluded.origin != 'unknown' THEN excluded.origin ELSE editors.origin END,
                    launched_by_task_id = COALESCE(NULLIF(excluded.launched_by_task_id, ''), editors.launched_by_task_id),
                    launched_by_conv_id = COALESCE(NULLIF(excluded.launched_by_conv_id, ''), editors.launched_by_conv_id),
                    is_headless = excluded.is_headless,
                    is_interactive = excluded.is_interactive,
                    command_line = COALESCE(NULLIF(excluded.command_line, ''), editors.command_line),
                    status = 'ALIVE',
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    int(pid),
                    origin,
                    task_id,
                    conv_id,
                    1 if is_headless else 0,
                    1 if is_interactive else 0,
                    command_line[:500],
                    ts,
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM editors WHERE pid = ?", (int(pid),)).fetchone()
            conn.execute("COMMIT")
            return {"ok": True, "editor": dict(row)}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def reconcile_editors(self, live_editors: List[Dict[str, Any]], *, now: Optional[float] = None) -> Dict[str, Any]:
        """Reconcile live OS editor probe against editors table. Preserves known agent_rhi_pool origins."""
        ts = float(now) if now is not None else now_ts()
        live_pids = {int(e["pid"]) for e in live_editors if e.get("pid")}
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing_rows = {
                int(r["pid"]): dict(r)
                for r in conn.execute("SELECT * FROM editors WHERE status = 'ALIVE'").fetchall()
            }
            for e in live_editors:
                pid = int(e["pid"])
                is_headless = bool(e.get("isHeadless", False))
                is_interactive = bool(e.get("isInteractive", not is_headless))
                cmdline = str(e.get("commandLine") or "")[:500]
                existing = existing_rows.get(pid)
                has_pipeline_owner = bool(
                    existing
                    and (
                        str(existing.get("launched_by_task_id") or "").strip()
                        or str(existing.get("launched_by_conv_id") or "").strip()
                    )
                )
                if existing and existing["origin"] in AGENT_EDITOR_ORIGINS and has_pipeline_owner:
                    origin = existing["origin"]
                elif is_headless:
                    origin = "external_headless"
                else:
                    origin = "user_interactive"
                conn.execute(
                    """
                    INSERT INTO editors(pid, origin, is_headless, is_interactive, command_line, status, first_seen_at, last_seen_at)
                    VALUES(?, ?, ?, ?, ?, 'ALIVE', ?, ?)
                    ON CONFLICT(pid) DO UPDATE SET
                        origin = CASE
                            WHEN editors.origin IN ('agent_rhi_pool', 'agent_headless')
                                 AND (TRIM(COALESCE(editors.launched_by_task_id, '')) != ''
                                      OR TRIM(COALESCE(editors.launched_by_conv_id, '')) != '')
                            THEN editors.origin
                            ELSE excluded.origin
                        END,
                        is_headless = excluded.is_headless,
                        is_interactive = excluded.is_interactive,
                        command_line = COALESCE(NULLIF(excluded.command_line, ''), editors.command_line),
                        status = 'ALIVE',
                        last_seen_at = excluded.last_seen_at
                    """,
                    (pid, origin, 1 if is_headless else 0, 1 if is_interactive else 0, cmdline, ts, ts),
                )
            for pid in existing_rows:
                if pid not in live_pids:
                    conn.execute("UPDATE editors SET status = 'GONE', last_seen_at = ? WHERE pid = ?", (ts, pid))

            alive = [dict(r) for r in conn.execute("SELECT * FROM editors WHERE status = 'ALIVE' ORDER BY pid").fetchall()]
            conn.execute("COMMIT")
            return {"alive_editors": alive, "count": len(alive)}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _alive_user_interactive_editors_tx(self, conn: sqlite3.Connection) -> List[Dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM editors WHERE status = 'ALIVE' AND origin = 'user_interactive' ORDER BY pid ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def _alive_external_headless_editors_tx(self, conn: sqlite3.Connection) -> List[Dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM editors WHERE status = 'ALIVE' AND origin = 'external_headless' ORDER BY pid ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def _alive_managed_editors_tx(self, conn: sqlite3.Connection) -> List[Dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT * FROM editors
            WHERE status = 'ALIVE'
              AND origin IN ('agent_rhi_pool', 'agent_headless')
              AND (TRIM(COALESCE(launched_by_task_id, '')) != ''
                   OR TRIM(COALESCE(launched_by_conv_id, '')) != '')
            ORDER BY pid ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def _has_warm_editor_tx(self, conn: sqlite3.Connection) -> bool:
        return bool(self._alive_managed_editors_tx(conn))

    def list_reapable_agent_editors(self, *, owner_task_id: str = "") -> Dict[str, Any]:
        """Return safe-to-close agent-owned Editors when no active/queued task needs an Editor."""
        conn = self._connect()
        try:
            agent_editors = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM editors
                    WHERE status = 'ALIVE'
                      AND origin IN ('agent_rhi_pool', 'agent_headless')
                      AND (TRIM(COALESCE(launched_by_task_id, '')) != ''
                           OR TRIM(COALESCE(launched_by_conv_id, '')) != '')
                    ORDER BY pid ASC
                    """
                ).fetchall()
            ]
            if not agent_editors:
                return {"eligible": [], "reason": "no_agent_editors", "non_closed_tasks": 0}

            active_leases = conn.execute("SELECT COUNT(*) AS cnt FROM leases WHERE status = 'ACTIVE'").fetchone()["cnt"]
            if active_leases:
                return {"eligible": [], "reason": "active_leases_present", "non_closed_tasks": -1}

            waiting_q = conn.execute("SELECT COUNT(*) AS cnt FROM lease_queue WHERE status = 'WAITING'").fetchone()["cnt"]
            if waiting_q:
                return {"eligible": [], "reason": "lease_queue_present", "non_closed_tasks": -1}

            other_tasks = [
                dict(r)
                for r in conn.execute("SELECT task_id, phase, status FROM tasks WHERE status != 'CLOSED'").fetchall()
                if not owner_task_id or r["task_id"] != owner_task_id
            ]
            if not other_tasks:
                return {"eligible": agent_editors, "reason": "no_active_tasks", "non_closed_tasks": 0}

            needing = [
                t["task_id"]
                for t in other_tasks
                if str(t.get("phase") or "").upper() in EDITOR_NEED_PHASES
            ]
            if needing:
                return {
                    "eligible": [],
                    "reason": "other_tasks_may_need_editor",
                    "blocking_tasks": needing,
                    "non_closed_tasks": len(other_tasks),
                }

            if owner_task_id:
                owned = [e for e in agent_editors if e.get("launched_by_task_id") == owner_task_id]
                return {
                    "eligible": owned,
                    "reason": "owner_task_closed_and_others_post_verify" if owned else "no_owned_agent_editors",
                    "non_closed_tasks": len(other_tasks),
                }
            return {"eligible": [], "reason": "other_tasks_present", "non_closed_tasks": len(other_tasks)}
        finally:
            conn.close()

    def mark_editor_closed(self, pid: int, *, task_id: str = "", reason: str = "") -> None:
        ts = now_ts()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM editors WHERE pid = ?", (int(pid),)).fetchone()
            conn.execute("UPDATE editors SET status = 'GONE', last_seen_at = ? WHERE pid = ?", (ts, int(pid)))
            origin = str(row["origin"]) if row else "agent_rhi_pool"
            launched_by = str(row["launched_by_task_id"] or "") if row else ""
            self._record_event_tx(
                conn,
                "EDITOR_AUTO_CLOSE",
                f"Auto-closed idle {origin} Editor PID {int(pid)}" + (f" ({reason})" if reason else ""),
                task_id=task_id or launched_by,
                conv_id=str(row["launched_by_conv_id"] or "") if row else "",
                payload={"pid": int(pid), "origin": origin, "launched_by_task_id": launched_by, "reason": reason},
                handled=1,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def mark_editor_preempted(
        self,
        pid: int,
        *,
        task_id: str = "",
        conv_id: str = "",
        reason: str = "",
        owner_type: str = "human_interactive",
    ) -> None:
        ts = now_ts()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM editors WHERE pid = ?", (int(pid),)).fetchone()
            conn.execute("UPDATE editors SET status = 'GONE', last_seen_at = ? WHERE pid = ?", (ts, int(pid)))
            origin = str(row["origin"]) if row else "user_interactive"
            self._record_event_tx(
                conn,
                "EDITOR_PREEMPTED",
                f"Preempted {origin} Editor PID {int(pid)} ({owner_type})" + (f": {reason}" if reason else ""),
                task_id=task_id,
                conv_id=conv_id,
                payload={
                    "pid": int(pid),
                    "origin": origin,
                    "owner_type": owner_type,
                    "reason": reason,
                },
                handled=1,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # ---- 3-Tier Resource Leasing ----

    @staticmethod
    def _can_grant_tx(active_leases: List[sqlite3.Row], requested_mode: str, conv_id: str) -> Tuple[bool, List[Dict[str, Any]]]:
        others = [dict(r) for r in active_leases if r["conv_id"] != conv_id]
        if not others:
            return True, []
        if requested_mode == "READ_ONLY_MCP":
            blockers = [o for o in others if o["resource_mode"] != "READ_ONLY_MCP"]
            return (len(blockers) == 0), blockers
        return False, others

    def _expire_stale_leases_tx(self, conn: sqlite3.Connection, ts: float) -> int:
        expired_rows = conn.execute(
            "SELECT lease_id, resource_mode, task_id, conv_id FROM leases WHERE status = 'ACTIVE' AND expires_at < ?",
            (ts,),
        ).fetchall()
        if not expired_rows:
            return 0
        conn.execute(
            "UPDATE leases SET status = 'EXPIRED', released_at = ?, release_note = 'ttl_exceeded' WHERE status = 'ACTIVE' AND expires_at < ?",
            (ts, ts),
        )
        for r in expired_rows:
            self._record_event_tx(
                conn,
                "LEASE_EXPIRE",
                f"EXPIRED {r['resource_mode']} ({r['lease_id']}) from {r['task_id']} (ttl_exceeded)",
                task_id=str(r["task_id"] or ""),
                conv_id=str(r["conv_id"] or ""),
                payload={"lease_id": r["lease_id"], "resource_mode": r["resource_mode"]},
                handled=1,
            )
        return len(expired_rows)

    def _reactivate_waiting_task_for_lease_tx(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: str,
        conv_id: str,
        resource_mode: str,
        lease_id: str,
        ts: float,
    ) -> bool:
        """If a WAITING_USER task acquires/promotes an active lease, switch phase & status back to ACTIVE."""
        row = None
        if task_id:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None and conv_id:
            row = conn.execute(
                "SELECT * FROM tasks WHERE conv_id = ? AND status = 'WAITING_USER' ORDER BY updated_at DESC LIMIT 1",
                (conv_id,),
            ).fetchone()
        if row is None or str(row["status"] or "").upper() != "WAITING_USER":
            return False

        old_phase = str(row["phase"] or "")
        new_phase = "VERIFY_AND_EXEC"
        new_status = self._derive_task_status(new_phase)
        tid = str(row["task_id"])
        cid = str(row["conv_id"] or conv_id or "")
        conn.execute(
            """
            UPDATE tasks
            SET phase = ?,
                status = ?,
                heartbeat_note = ?,
                updated_at = ?,
                last_heartbeat_at = ?
            WHERE task_id = ?
            """,
            (new_phase, new_status, f"[auto-reactivated on {resource_mode} {lease_id}]", ts, ts, tid),
        )
        conn.execute("DELETE FROM kv WHERE key = 'batch_settled_since'")
        if cid:
            conn.execute(
                """
                UPDATE session_archive_requests
                SET status = 'CANCELLED', processed_at = ?, last_error = 'task reactivated on lease grant'
                WHERE conv_id = ? AND status = 'PENDING'
                """,
                (ts, cid),
            )
        eff_summary = str(row["summary"] or "")[:300]
        self._record_event_tx(
            conn,
            "TASK_PHASE_CHANGE",
            f"Task {tid} phase {old_phase} -> {new_phase} (auto-reactivated on {resource_mode} {lease_id})",
            task_id=tid,
            conv_id=cid,
            payload={
                "old_phase": old_phase,
                "new_phase": new_phase,
                "old_status": "WAITING_USER",
                "new_status": new_status,
                "summary": eff_summary,
                "reason": "lease_grant_reactivate",
                "lease_id": lease_id,
                "feishu_handled": True,
            },
            handled=1,
        )
        return True

    def acquire_lease(
        self,
        *,
        task_id: str,
        conv_id: str,
        resource_mode: str,
        purpose: str = "",
        ttl_sec: int = 1800,
        enqueue_if_busy: bool = True,
        allow_user_editor_shutdown: bool = False,
        allow_external_editor_preempt: bool = False,
    ) -> Dict[str, Any]:
        mode = resource_mode.strip().upper()
        if mode not in RESOURCE_MODES:
            raise ValueError(f"Invalid resource_mode {mode!r}; expected one of {RESOURCE_MODES}")
        ts = now_ts()
        exp = ts + max(60, int(ttl_sec))
        allow_preempt = bool(allow_user_editor_shutdown or allow_external_editor_preempt)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Auto-expire obviously expired leases only if past hard TTL
            self._expire_stale_leases_tx(conn, ts)

            # Guard: EXCLUSIVE_SHUTDOWN_BUILD & PIE_EXCLUSIVE must escalate unmanaged Editors to Fallback Manager
            if not allow_preempt and mode in ("EXCLUSIVE_SHUTDOWN_BUILD", "PIE_EXCLUSIVE"):
                user_eds = self._alive_user_interactive_editors_tx(conn)
                ext_eds = self._alive_external_headless_editors_tx(conn)
                managed_eds = self._alive_managed_editors_tx(conn)

                if mode == "EXCLUSIVE_SHUTDOWN_BUILD" and user_eds:
                    pids = [e["pid"] for e in user_eds]
                    self._record_event_tx(
                        conn,
                        "USER_EDITOR_BLOCK",
                        f"Task {task_id} requested EXCLUSIVE_SHUTDOWN_BUILD while user_interactive Editor PID {pids} is alive",
                        task_id=task_id,
                        conv_id=conv_id,
                        payload={"pids": pids, "origin": "user_interactive", "resource_mode": mode, "purpose": purpose},
                        handled=0,
                    )
                    conn.execute("COMMIT")
                    return {
                        "ok": False,
                        "status": "BLOCKED_USER_EDITOR",
                        "user_editor_pids": pids,
                        "error": (
                            f"Detected unmanaged interactive Editor PID(s) {pids}. "
                            f"Escalated to Fallback Manager Agent to attribute & coordinate/preempt; "
                            f"wait for Manager wakeup or pass --allow-user-editor-shutdown after clearance."
                        ),
                    }

                if ext_eds:
                    pids = [e["pid"] for e in ext_eds]
                    self._record_event_tx(
                        conn,
                        "EXTERNAL_EDITOR_OCCUPATION",
                        f"Task {task_id} requested {mode} while external_headless Editor PID {pids} is alive",
                        task_id=task_id,
                        conv_id=conv_id,
                        payload={"pids": pids, "origin": "external_headless", "resource_mode": mode, "purpose": purpose},
                        handled=0,
                    )
                    conn.execute("COMMIT")
                    return {
                        "ok": False,
                        "status": "BLOCKED_EXTERNAL_EDITOR",
                        "external_editor_pids": pids,
                        "error": (
                            f"Detected external_headless Editor PID(s) {pids} (likely owned by another unmanaged Agent). "
                            f"Escalated to Fallback Manager Agent for attribution & onboarding/preemption."
                        ),
                    }

                if mode == "PIE_EXCLUSIVE" and user_eds and not managed_eds:
                    pids = [e["pid"] for e in user_eds]
                    self._record_event_tx(
                        conn,
                        "EXTERNAL_EDITOR_OCCUPATION",
                        f"Task {task_id} requested PIE_EXCLUSIVE while unmanaged interactive Editor PID {pids} is alive",
                        task_id=task_id,
                        conv_id=conv_id,
                        payload={"pids": pids, "origin": "user_interactive", "resource_mode": mode, "purpose": purpose},
                        handled=0,
                    )
                    conn.execute("COMMIT")
                    return {
                        "ok": False,
                        "status": "BLOCKED_USER_EDITOR",
                        "user_editor_pids": pids,
                        "error": (
                            f"Detected unmanaged interactive Editor PID(s) {pids} before granting PIE_EXCLUSIVE. "
                            f"Escalated to Fallback Manager Agent to inspect occupant (Agent vs Human) and clear/hand over."
                        ),
                    }

            active = conn.execute("SELECT * FROM leases WHERE status = 'ACTIVE'").fetchall()

            # Check if caller already holds a lease
            own = [r for r in active if r["conv_id"] == conv_id]
            if own:
                cur = own[0]
                if MODE_RANK[cur["resource_mode"]] >= MODE_RANK[mode]:
                    conn.execute(
                        "UPDATE leases SET renewed_at = ?, expires_at = ?, purpose = COALESCE(NULLIF(?, ''), purpose) WHERE lease_id = ?",
                        (ts, exp, purpose, cur["lease_id"]),
                    )
                    reactivated = self._reactivate_waiting_task_for_lease_tx(
                        conn,
                        task_id=task_id or str(cur["task_id"] or ""),
                        conv_id=conv_id,
                        resource_mode=str(cur["resource_mode"]),
                        lease_id=str(cur["lease_id"]),
                        ts=ts,
                    )
                    updated = conn.execute("SELECT * FROM leases WHERE lease_id = ?", (cur["lease_id"],)).fetchone()
                    conn.execute("COMMIT")
                    return {
                        "ok": True,
                        "status": "GRANTED",
                        "reused": True,
                        "task_reactivated": reactivated,
                        "lease": dict(updated),
                    }

            can_grant, blockers = self._can_grant_tx(active, mode, conv_id)
            if can_grant:
                # If upgrading caller's weaker lease, supersede it
                if own:
                    conn.execute(
                        "UPDATE leases SET status = 'RELEASED', released_at = ?, release_note = 'upgraded' WHERE conv_id = ? AND status = 'ACTIVE'",
                        (ts, conv_id),
                    )
                # Cancel any duplicate waiting queue entry for this conv_id + mode
                conn.execute(
                    "UPDATE lease_queue SET status = 'CANCELLED' WHERE conv_id = ? AND status = 'WAITING'",
                    (conv_id,),
                )
                lease_id = f"L-{uuid.uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT INTO leases(lease_id, resource_mode, task_id, conv_id, purpose, status, acquired_at, renewed_at, expires_at)
                    VALUES(?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?)
                    """,
                    (lease_id, mode, task_id, conv_id, purpose, ts, ts, exp),
                )
                conn.execute("DELETE FROM kv WHERE key = 'batch_settled_since'")
                reactivated = self._reactivate_waiting_task_for_lease_tx(
                    conn,
                    task_id=task_id,
                    conv_id=conv_id,
                    resource_mode=mode,
                    lease_id=lease_id,
                    ts=ts,
                )
                self._record_event_tx(
                    conn,
                    "LEASE_GRANT",
                    f"Granted {mode} ({lease_id}) to {task_id} ({conv_id[:8]})",
                    task_id=task_id,
                    conv_id=conv_id,
                    payload={"lease_id": lease_id, "resource_mode": mode, "purpose": purpose},
                    handled=1,
                )
                row = conn.execute("SELECT * FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
                conn.execute("COMMIT")
                return {
                    "ok": True,
                    "status": "GRANTED",
                    "reused": False,
                    "task_reactivated": reactivated,
                    "lease": dict(row),
                }

            queue_id = None
            if enqueue_if_busy:
                existing_q = conn.execute(
                    "SELECT queue_id FROM lease_queue WHERE conv_id = ? AND resource_mode = ? AND status = 'WAITING' LIMIT 1",
                    (conv_id, mode),
                ).fetchone()
                if existing_q:
                    queue_id = int(existing_q["queue_id"])
                else:
                    cur_q = conn.execute(
                        """
                        INSERT INTO lease_queue(resource_mode, task_id, conv_id, purpose, status, enqueued_at)
                        VALUES(?, ?, ?, ?, 'WAITING', ?)
                        """,
                        (mode, task_id, conv_id, purpose, ts),
                    )
                    queue_id = int(cur_q.lastrowid)
                    self._record_event_tx(
                        conn,
                        "LEASE_QUEUE",
                        f"Queued {mode} (#{queue_id}) for {task_id} ({conv_id[:8]})",
                        task_id=task_id,
                        conv_id=conv_id,
                        payload={
                            "queue_id": queue_id,
                            "resource_mode": mode,
                            "purpose": purpose[:200],
                            "blocker_task_ids": [b["task_id"] for b in blockers],
                        },
                        handled=1,
                    )

            conn.execute("COMMIT")
            return {
                "ok": False,
                "status": "QUEUED" if queue_id is not None else "BUSY",
                "queue_id": queue_id,
                "requested_mode": mode,
                "blockers": [
                    {
                        "lease_id": b["lease_id"],
                        "resource_mode": b["resource_mode"],
                        "task_id": b["task_id"],
                        "conv_id": b["conv_id"],
                        "purpose": b["purpose"],
                    }
                    for b in blockers
                ],
                "hint": (
                    "Editor/PIE is currently leased by another task. "
                    "Do NOT touch ue-mcp or spin offline .uasset parsers; end your turn or work on pure source analysis until the Coordinator Sidecar wakes you."
                ),
            }
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def renew_lease(self, *, lease_id: str = "", conv_id: str = "", ttl_sec: int = 1800) -> Dict[str, Any]:
        ts = now_ts()
        exp = ts + max(60, int(ttl_sec))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if lease_id:
                row = conn.execute("SELECT * FROM leases WHERE lease_id = ? AND status = 'ACTIVE'", (lease_id,)).fetchone()
            else:
                row = conn.execute("SELECT * FROM leases WHERE conv_id = ? AND status = 'ACTIVE' LIMIT 1", (conv_id,)).fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return {"ok": False, "error": "No matching ACTIVE lease found"}
            conn.execute(
                "UPDATE leases SET renewed_at = ?, expires_at = ? WHERE lease_id = ?",
                (ts, exp, row["lease_id"]),
            )
            updated = conn.execute("SELECT * FROM leases WHERE lease_id = ?", (row["lease_id"],)).fetchone()
            conn.execute("COMMIT")
            return {"ok": True, "lease": dict(updated)}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def release_lease(
        self,
        *,
        lease_id: str = "",
        conv_id: str = "",
        task_id: str = "",
        note: str = "",
        status: str = "RELEASED",
    ) -> Dict[str, Any]:
        ts = now_ts()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if lease_id:
                rows = conn.execute("SELECT * FROM leases WHERE lease_id = ? AND status = 'ACTIVE'", (lease_id,)).fetchall()
            elif conv_id:
                rows = conn.execute("SELECT * FROM leases WHERE conv_id = ? AND status = 'ACTIVE'", (conv_id,)).fetchall()
            elif task_id:
                rows = conn.execute("SELECT * FROM leases WHERE task_id = ? AND status = 'ACTIVE'", (task_id,)).fetchall()
            else:
                conn.execute("ROLLBACK")
                return {"ok": False, "error": "Provide lease_id, conv_id, or task_id"}

            released_ids: List[str] = []
            for r in rows:
                conn.execute(
                    "UPDATE leases SET status = ?, released_at = ?, release_note = ? WHERE lease_id = ?",
                    (status, ts, note, r["lease_id"]),
                )
                released_ids.append(r["lease_id"])
                self._record_event_tx(
                    conn,
                    "LEASE_RELEASE" if status == "RELEASED" else "LEASE_REVOKE",
                    f"{status} {r['resource_mode']} ({r['lease_id']}) from {r['task_id']}",
                    task_id=r["task_id"],
                    conv_id=r["conv_id"],
                    payload={"lease_id": r["lease_id"], "note": note},
                    handled=1,
                )
            conn.execute("COMMIT")
            return {"ok": True, "released": released_ids, "count": len(released_ids)}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def promote_waiters(self, *, ttl_sec: int = 1800, max_skips: int = 3) -> List[Dict[str, Any]]:
        """Promote eligible queued waiters using warm-Editor-first policy with starvation cap."""
        ts = now_ts()
        exp = ts + max(60, int(ttl_sec))
        granted: List[Dict[str, Any]] = []
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_stale_leases_tx(conn, ts)
            has_warm = self._has_warm_editor_tx(conn)
            user_eds = self._alive_user_interactive_editors_tx(conn)
            ext_eds = self._alive_external_headless_editors_tx(conn)
            managed_eds = self._alive_managed_editors_tx(conn)

            while True:
                active = conn.execute("SELECT * FROM leases WHERE status = 'ACTIVE'").fetchall()
                waiters = conn.execute(
                    "SELECT * FROM lease_queue WHERE status = 'WAITING' ORDER BY queue_id ASC"
                ).fetchall()
                if not waiters:
                    break

                chosen = None
                skipped_shutdown_ids: List[int] = []

                # Warm-Editor-first: if a warm Editor is alive and head is EXCLUSIVE_SHUTDOWN_BUILD
                # with skip_count < max_skips, prefer a READ_ONLY_MCP or PIE_EXCLUSIVE waiter first.
                head = waiters[0]
                if (
                    has_warm
                    and head["resource_mode"] == "EXCLUSIVE_SHUTDOWN_BUILD"
                    and int(head["skip_count"]) < int(max_skips)
                ):
                    for w in waiters[1:]:
                        if w["resource_mode"] in ("READ_ONLY_MCP", "PIE_EXCLUSIVE"):
                            if w["resource_mode"] == "PIE_EXCLUSIVE" and (ext_eds or (user_eds and not managed_eds)):
                                continue
                            ok, _ = self._can_grant_tx(active, w["resource_mode"], w["conv_id"])
                            if ok:
                                chosen = w
                                skipped_shutdown_ids.append(int(head["queue_id"]))
                                break

                if chosen is None:
                    for w in waiters:
                        if w["resource_mode"] == "EXCLUSIVE_SHUTDOWN_BUILD" and (user_eds or ext_eds):
                            continue
                        if w["resource_mode"] == "PIE_EXCLUSIVE" and (ext_eds or (user_eds and not managed_eds)):
                            continue
                        ok, _ = self._can_grant_tx(active, w["resource_mode"], w["conv_id"])
                        if ok:
                            chosen = w
                            break

                if chosen is None:
                    break

                for sid in skipped_shutdown_ids:
                    conn.execute("UPDATE lease_queue SET skip_count = skip_count + 1 WHERE queue_id = ?", (sid,))

                lease_id = f"L-{uuid.uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT INTO leases(lease_id, resource_mode, task_id, conv_id, purpose, status, acquired_at, renewed_at, expires_at)
                    VALUES(?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?)
                    """,
                    (lease_id, chosen["resource_mode"], chosen["task_id"], chosen["conv_id"], chosen["purpose"], ts, ts, exp),
                )
                conn.execute(
                    "UPDATE lease_queue SET status = 'GRANTED', granted_lease_id = ? WHERE queue_id = ?",
                    (lease_id, chosen["queue_id"]),
                )
                self._reactivate_waiting_task_for_lease_tx(
                    conn,
                    task_id=str(chosen["task_id"] or ""),
                    conv_id=str(chosen["conv_id"] or ""),
                    resource_mode=str(chosen["resource_mode"]),
                    lease_id=lease_id,
                    ts=ts,
                )
                self._record_event_tx(
                    conn,
                    "LEASE_PROMOTE",
                    f"Promoted queued {chosen['resource_mode']} ({lease_id}) to {chosen['task_id']}",
                    task_id=chosen["task_id"],
                    conv_id=chosen["conv_id"],
                    payload={"lease_id": lease_id, "queue_id": chosen["queue_id"], "warm_editor_first": bool(skipped_shutdown_ids)},
                    handled=1,
                )
                granted.append(
                    {
                        "lease_id": lease_id,
                        "resource_mode": chosen["resource_mode"],
                        "task_id": chosen["task_id"],
                        "conv_id": chosen["conv_id"],
                        "purpose": chosen["purpose"],
                    }
                )
                # Exclusive grant fills the slot; only READ_ONLY_MCP can continue promoting siblings
                if chosen["resource_mode"] != "READ_ONLY_MCP":
                    break

            conn.execute("COMMIT")
            return granted
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # ---- Watchdog State ----

    def get_watchdog_state(self, conv_id: str) -> Dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM watchdog_state WHERE conv_id = ?", (conv_id,)).fetchone()
            if row:
                d = dict(row)
                try:
                    d["compaction_timestamps"] = json.loads(d.pop("compaction_timestamps_json") or "[]")
                except ValueError:
                    d["compaction_timestamps"] = []
                try:
                    raw_bg = json.loads(d.pop("pending_bg_tasks_json", "{}") or "{}")
                    d["pending_bg_tasks"] = raw_bg if isinstance(raw_bg, dict) else {}
                except ValueError:
                    d["pending_bg_tasks"] = {}
                return d
            return {
                "conv_id": conv_id,
                "transcript_offset": 0,
                "last_step_index": -1,
                "last_progress_step": -1,
                "last_report_mtime": 0.0,
                "last_timeline_mtime": 0.0,
                "compaction_timestamps": [],
                "pending_bg_tasks": {},
                "nudge_count": 0,
                "last_nudge_at": 0.0,
                "waiting_key": "",
                "waiting_since": 0.0,
                "waiting_alerted": 0,
                "last_escalated_key": "",
                "last_escalated_at": 0.0,
                "idle_with_lease_since": 0.0,
                "missed_sched_flag": 0,
                "updated_at": 0.0,
            }
        finally:
            conn.close()

    def save_watchdog_state(self, state: Dict[str, Any]) -> None:
        ts = now_ts()
        comp_json = json.dumps(state.get("compaction_timestamps") or [])
        bg_json = json.dumps(state.get("pending_bg_tasks") or {}, ensure_ascii=False)
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO watchdog_state(
                    conv_id, transcript_offset, last_step_index, last_progress_step,
                    last_report_mtime, last_timeline_mtime, compaction_timestamps_json,
                    pending_bg_tasks_json,
                    nudge_count, last_nudge_at, waiting_key, waiting_since, waiting_alerted,
                    last_escalated_key, last_escalated_at, idle_with_lease_since, missed_sched_flag, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conv_id) DO UPDATE SET
                    transcript_offset = excluded.transcript_offset,
                    last_step_index = excluded.last_step_index,
                    last_progress_step = excluded.last_progress_step,
                    last_report_mtime = excluded.last_report_mtime,
                    last_timeline_mtime = excluded.last_timeline_mtime,
                    compaction_timestamps_json = excluded.compaction_timestamps_json,
                    pending_bg_tasks_json = excluded.pending_bg_tasks_json,
                    nudge_count = excluded.nudge_count,
                    last_nudge_at = excluded.last_nudge_at,
                    waiting_key = excluded.waiting_key,
                    waiting_since = excluded.waiting_since,
                    waiting_alerted = excluded.waiting_alerted,
                    last_escalated_key = excluded.last_escalated_key,
                    last_escalated_at = excluded.last_escalated_at,
                    idle_with_lease_since = excluded.idle_with_lease_since,
                    missed_sched_flag = excluded.missed_sched_flag,
                    updated_at = excluded.updated_at
                """,
                (
                    state["conv_id"],
                    int(state.get("transcript_offset", 0)),
                    int(state.get("last_step_index", -1)),
                    int(state.get("last_progress_step", -1)),
                    float(state.get("last_report_mtime", 0.0)),
                    float(state.get("last_timeline_mtime", 0.0)),
                    comp_json,
                    bg_json,
                    int(state.get("nudge_count", 0)),
                    float(state.get("last_nudge_at", 0.0)),
                    str(state.get("waiting_key", "")),
                    float(state.get("waiting_since", 0.0)),
                    int(state.get("waiting_alerted", 0)),
                    str(state.get("last_escalated_key", "")),
                    float(state.get("last_escalated_at", 0.0)),
                    float(state.get("idle_with_lease_since", 0.0)),
                    int(bool(state.get("missed_sched_flag", 0))),
                    ts,
                ),
            )
        finally:
            conn.close()

    # ---- Observability Board ----

    def get_board(self, *, include_closed: bool = False) -> Dict[str, Any]:
        conn = self._connect()
        try:
            if include_closed:
                tasks = [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY updated_at DESC").fetchall()]
            else:
                tasks = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM tasks WHERE status != 'CLOSED' ORDER BY updated_at DESC").fetchall()
                ]
            files_by_task: Dict[str, List[Dict[str, Any]]] = {}
            path_editors: Dict[str, List[str]] = {}
            for r in conn.execute("SELECT * FROM task_files ORDER BY task_id, rel_path").fetchall():
                d = dict(r)
                files_by_task.setdefault(d["task_id"], []).append(d)
                if d["intent"] == "edit":
                    path_editors.setdefault(d["rel_path"].lower(), []).append(d["task_id"])

            active_task_ids = {t["task_id"] for t in tasks if t["status"] != "CLOSED"}
            for t in tasks:
                t["files"] = files_by_task.get(t["task_id"], [])

            file_overlaps: List[Dict[str, Any]] = []
            for p_low, tids in sorted(path_editors.items()):
                active_tids = sorted({tid for tid in tids if tid in active_task_ids})
                if len(active_tids) > 1:
                    file_overlaps.append({"rel_path": p_low, "task_ids": active_tids})

            leases = [
                dict(r)
                for r in conn.execute("SELECT * FROM leases WHERE status = 'ACTIVE' ORDER BY acquired_at ASC").fetchall()
            ]
            queue = [
                dict(r)
                for r in conn.execute("SELECT * FROM lease_queue WHERE status = 'WAITING' ORDER BY queue_id ASC").fetchall()
            ]
            editors = [
                dict(r)
                for r in conn.execute("SELECT * FROM editors WHERE status = 'ALIVE' ORDER BY pid ASC").fetchall()
            ]
            pending_archives = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM session_archive_requests WHERE status = 'PENDING' ORDER BY requested_at ASC"
                ).fetchall()
            ]
            kv_rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM kv").fetchall()}
            daemon_hb = float(kv_rows.get("daemon_heartbeat_at") or 0)
            daemon_alive = daemon_hb > 0 and (now_ts() - daemon_hb) < 45.0

            return {
                "daemon": {
                    "alive": daemon_alive,
                    "pid": int(kv_rows["daemon_pid"]) if kv_rows.get("daemon_pid", "").isdigit() else None,
                    "last_heartbeat_age_sec": round(now_ts() - daemon_hb, 1) if daemon_hb > 0 else None,
                },
                "manager": {
                    "active_conv_id": kv_rows.get("active_manager_conv_id") or "",
                    "agent_kind": kv_rows.get("active_manager_agent_kind") or "",
                    "spawned_at": float(kv_rows["manager_spawned_at"]) if kv_rows.get("manager_spawned_at") else None,
                    "batch_settled_since": float(kv_rows["batch_settled_since"]) if kv_rows.get("batch_settled_since") else None,
                },
                "editors": editors,
                "active_leases": leases,
                "lease_queue": queue,
                "tasks": tasks,
                "file_overlaps": file_overlaps,
                "pending_archives": pending_archives,
            }
        finally:
            conn.close()

    # ---- Session Archival Requests & Gates ----

    def _check_session_archivable_tx(self, conn: sqlite3.Connection, conv_id: str) -> Dict[str, Any]:
        cid = (conv_id or "").strip()
        if not cid:
            return {
                "ok": False,
                "conv_id": "",
                "blocking_tasks": [],
                "blocking_leases": [],
                "blocking_queue": [],
                "is_active_manager": False,
                "errors": ["Missing conversation_id."],
            }
        blocking_tasks = [
            dict(r)
            for r in conn.execute(
                "SELECT task_id, jira_key, phase, status FROM tasks WHERE conv_id = ? AND status != 'CLOSED' ORDER BY updated_at DESC",
                (cid,),
            ).fetchall()
        ]
        blocking_leases = [
            dict(r)
            for r in conn.execute(
                "SELECT lease_id, resource_mode, task_id FROM leases WHERE conv_id = ? AND status = 'ACTIVE'",
                (cid,),
            ).fetchall()
        ]
        blocking_queue = [
            dict(r)
            for r in conn.execute(
                "SELECT queue_id, resource_mode, task_id FROM lease_queue WHERE conv_id = ? AND status = 'WAITING'",
                (cid,),
            ).fetchall()
        ]
        mgr_row = conn.execute("SELECT value FROM kv WHERE key = 'active_manager_conv_id' LIMIT 1").fetchone()
        is_active_mgr = bool(mgr_row and str(mgr_row["value"] or "").strip() == cid)

        errors: List[str] = []
        if is_active_mgr:
            errors.append("该会话当前为活跃保底 Manager Agent，应由 Sidecar 自动退役或使用 `--retire-manager`，不可通过普通任务归档接口归档。")
        if blocking_tasks:
            t_desc = ", ".join(f"{t['task_id']}({t['phase']}/{t['status']})" for t in blocking_tasks)
            errors.append(f"该会话仍有未解绑/未关闭的协调器任务: {t_desc}。请先完成 `CLOSEOUT_DONE` / `TASK_ABORTED` 或 `ra_coord.py unregister`。")
        if blocking_leases:
            l_desc = ", ".join(f"{l['lease_id']}({l['resource_mode']})" for l in blocking_leases)
            errors.append(f"该会话仍持有活跃租约: {l_desc}。请先停止 PIE 并 `ra_coord.py release` 释放租约。")
        if blocking_queue:
            q_desc = ", ".join(f"#{q['queue_id']}({q['resource_mode']})" for q in blocking_queue)
            errors.append(f"该会话仍有排队中的租约请求: {q_desc}。请先注销任务取消排队。")

        return {
            "ok": not errors,
            "conv_id": cid,
            "blocking_tasks": blocking_tasks,
            "blocking_leases": blocking_leases,
            "blocking_queue": blocking_queue,
            "is_active_manager": is_active_mgr,
            "errors": errors,
        }

    def check_session_archivable(self, conv_id: str) -> Dict[str, Any]:
        conn = self._connect()
        try:
            return self._check_session_archivable_tx(conn, conv_id)
        finally:
            conn.close()

    def resolve_agent_kind(self, *, task_id: str = "", conv_id: str = "") -> str:
        """Look up recorded agent_kind for a task_id or conv_id (including closed tasks)."""
        tid = (task_id or "").strip()
        cid = (conv_id or "").strip()
        if not (tid or cid):
            return ""
        conn = self._connect()
        try:
            if tid:
                row = conn.execute("SELECT agent_kind FROM tasks WHERE task_id = ? LIMIT 1", (tid,)).fetchone()
                if row and str(row["agent_kind"] or "").strip():
                    return str(row["agent_kind"]).strip().lower()
            if cid:
                row = conn.execute(
                    "SELECT agent_kind FROM tasks WHERE conv_id = ? AND agent_kind != '' ORDER BY updated_at DESC LIMIT 1",
                    (cid,),
                ).fetchone()
                if row and str(row["agent_kind"] or "").strip():
                    return str(row["agent_kind"]).strip().lower()
            return ""
        finally:
            conn.close()

    def request_session_archive(
        self,
        *,
        conv_id: str,
        task_id: str = "",
        agent_kind: str = "",
        reason: str = "",
        requested_at: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(requested_at) if requested_at is not None else now_ts()
        cid = (conv_id or "").strip()
        tid = (task_id or "").strip()
        akind = (agent_kind or "").strip().lower()
        rsn = (reason or "user confirmed session archive").strip()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            gate = self._check_session_archivable_tx(conn, cid)
            if not gate["ok"]:
                conn.execute("ROLLBACK")
                return {**gate, "status": "BLOCKED_UNBOUND"}

            if not akind:
                if tid:
                    r = conn.execute("SELECT agent_kind FROM tasks WHERE task_id = ? LIMIT 1", (tid,)).fetchone()
                    if r and r["agent_kind"]:
                        akind = str(r["agent_kind"]).strip().lower()
                if not akind and cid:
                    r = conn.execute(
                        "SELECT agent_kind FROM tasks WHERE conv_id = ? AND agent_kind != '' ORDER BY updated_at DESC LIMIT 1",
                        (cid,),
                    ).fetchone()
                    if r and r["agent_kind"]:
                        akind = str(r["agent_kind"]).strip().lower()

            conn.execute(
                """
                INSERT INTO session_archive_requests(conv_id, task_id, agent_kind, reason, status, requested_at, processed_at, attempts, last_error)
                VALUES(?, ?, ?, ?, 'PENDING', ?, NULL, 0, '')
                ON CONFLICT(conv_id) DO UPDATE SET
                    task_id = COALESCE(NULLIF(excluded.task_id, ''), session_archive_requests.task_id),
                    agent_kind = COALESCE(NULLIF(excluded.agent_kind, ''), session_archive_requests.agent_kind),
                    reason = excluded.reason,
                    status = 'PENDING',
                    requested_at = excluded.requested_at,
                    processed_at = NULL,
                    attempts = 0,
                    last_error = ''
                """,
                (cid, tid, akind, rsn, ts),
            )
            self._record_event_tx(
                conn,
                "SESSION_ARCHIVE_REQUESTED",
                f"Queued post-idle archive for conv {cid[:8]}" + (f" (task={tid})" if tid else ""),
                task_id=tid,
                conv_id=cid,
                payload={"reason": rsn, "agent_kind": akind},
                handled=1,
            )
            conn.execute("COMMIT")
            return {
                "ok": True,
                "status": "PENDING_IDLE",
                "conv_id": cid,
                "task_id": tid,
                "agent_kind": akind,
                "reason": rsn,
                "requested_at": ts,
            }
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_pending_session_archives(self) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM session_archive_requests WHERE status = 'PENDING' ORDER BY requested_at ASC"
                ).fetchall()
            ]
        finally:
            conn.close()

    def mark_session_archive_result(
        self,
        *,
        conv_id: str,
        status: str,
        task_id: str = "",
        reason: str = "",
        error: str = "",
        via: str = "sidecar",
        max_attempts: int = 5,
    ) -> Dict[str, Any]:
        ts = now_ts()
        cid = (conv_id or "").strip()
        tid = (task_id or "").strip()
        st_upper = (status or "").strip().upper()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM session_archive_requests WHERE conv_id = ?",
                (cid,),
            ).fetchone()
            eff_tid = tid or (str(row["task_id"]) if row else "")
            eff_reason = reason or (str(row["reason"]) if row else "")
            attempts = int(row["attempts"]) if row else 0

            if st_upper == "RETRY":
                new_attempts = attempts + 1
                final_status = "FAILED" if new_attempts >= max_attempts else "PENDING"
                processed_at = ts if final_status == "FAILED" else None
                if row:
                    conn.execute(
                        """
                        UPDATE session_archive_requests
                        SET status = ?, processed_at = ?, attempts = ?, last_error = ?
                        WHERE conv_id = ?
                        """,
                        (final_status, processed_at, new_attempts, error[:300], cid),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO session_archive_requests(conv_id, task_id, reason, status, requested_at, processed_at, attempts, last_error)
                        VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (cid, eff_tid, eff_reason, final_status, ts, processed_at, new_attempts, error[:300]),
                    )
                if final_status == "FAILED":
                    self._record_event_tx(
                        conn,
                        "SESSION_ARCHIVE_FAILED",
                        f"Failed archiving conv {cid[:8]} after {new_attempts} attempts: {error[:140]}",
                        task_id=eff_tid,
                        conv_id=cid,
                        payload={"via": via, "attempts": new_attempts, "error": error[:300]},
                        handled=1,
                    )
                conn.execute("COMMIT")
                return {"ok": True, "status": final_status, "attempts": new_attempts}

            if st_upper not in ("ARCHIVED", "CANCELLED", "FAILED"):
                conn.execute("ROLLBACK")
                raise ValueError(f"Unsupported archive result status: {status!r}")

            if row:
                conn.execute(
                    """
                    UPDATE session_archive_requests
                    SET status = ?, processed_at = ?, last_error = ?,
                        task_id = COALESCE(NULLIF(?, ''), task_id),
                        reason = COALESCE(NULLIF(?, ''), reason)
                    WHERE conv_id = ?
                    """,
                    (st_upper, ts, error[:300], eff_tid, eff_reason, cid),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO session_archive_requests(conv_id, task_id, reason, status, requested_at, processed_at, attempts, last_error)
                    VALUES(?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (cid, eff_tid, eff_reason, st_upper, ts, ts, error[:300]),
                )

            if st_upper == "ARCHIVED":
                self._record_event_tx(
                    conn,
                    "SESSION_ARCHIVED",
                    f"Archived conversation {cid[:8]}" + (f" (task={eff_tid}, via={via})" if eff_tid else f" (via={via})"),
                    task_id=eff_tid,
                    conv_id=cid,
                    payload={"via": via, "reason": eff_reason},
                    handled=1,
                )
            conn.execute("COMMIT")
            return {"ok": True, "status": st_upper}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_active_lease_for_conv(self, conv_id: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM leases WHERE conv_id = ? AND status = 'ACTIVE' LIMIT 1",
                (conv_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_active_task_for_conv(self, conv_id: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM tasks WHERE conv_id = ? AND status != 'CLOSED' ORDER BY updated_at DESC LIMIT 1",
                (conv_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
