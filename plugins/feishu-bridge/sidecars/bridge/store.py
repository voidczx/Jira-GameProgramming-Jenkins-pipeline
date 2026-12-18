#!/usr/bin/env python3
"""SQLite WAL state store and automated retention GC for feishu-bridge."""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def now_ts() -> int:
    return int(time.time())


def fmt_ts(ts: Optional[int]) -> str:
    if not ts:
        return "-"
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


class BridgeStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS watched_conversations (
                    conv_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL DEFAULT '',
                    byte_offset INTEGER NOT NULL DEFAULT 0,
                    last_step_index INTEGER NOT NULL DEFAULT -1,
                    last_run_state TEXT NOT NULL DEFAULT '',
                    last_waiting_key TEXT NOT NULL DEFAULT '',
                    artifact_versions_json TEXT NOT NULL DEFAULT '',
                    added_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_interactions (
                    conv_id TEXT PRIMARY KEY,
                    waiting_key TEXT NOT NULL,
                    feishu_message_id TEXT NOT NULL DEFAULT '',
                    spec_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pending_msg ON pending_interactions(feishu_message_id);

                CREATE TABLE IF NOT EXISTS feishu_msg_routes (
                    feishu_message_id TEXT PRIMARY KEY,
                    conv_id TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    auto_use INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_routes_created ON feishu_msg_routes(created_at);

                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    actor_open_id TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_events(created_at);
                """
            )
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(watched_conversations)").fetchall()}
            if "last_waiting_key" not in cols:
                self._conn.execute(
                    "ALTER TABLE watched_conversations ADD COLUMN last_waiting_key TEXT NOT NULL DEFAULT ''"
                )
            if "artifact_versions_json" not in cols:
                self._conn.execute(
                    "ALTER TABLE watched_conversations ADD COLUMN artifact_versions_json TEXT NOT NULL DEFAULT ''"
                )
            route_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(feishu_msg_routes)").fetchall()}
            if "auto_use" not in route_cols:
                self._conn.execute(
                    "ALTER TABLE feishu_msg_routes ADD COLUMN auto_use INTEGER NOT NULL DEFAULT 0"
                )

    # ---- KV ----
    def get_kv(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES (?, ?)", (key, value))

    def delete_kv(self, key: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM kv WHERE key=?", (key,))

    def get_kv_json(self, key: str, default: Any = None) -> Any:
        raw = self.get_kv(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default

    def set_kv_json(self, key: str, obj: Any) -> None:
        self.set_kv(key, json.dumps(obj, ensure_ascii=False))

    # ---- Watched Conversations ----
    def upsert_watch(
        self,
        conv_id: str,
        title: str = "",
        project_id: str = "",
        byte_offset: int = 0,
        last_step_index: int = -1,
        last_run_state: str = "",
        artifact_versions: Optional[Dict[str, str]] = None,
    ) -> None:
        ts = now_ts()
        art_json = json.dumps(artifact_versions, ensure_ascii=False) if artifact_versions is not None else ""
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO watched_conversations(
                    conv_id, title, project_id, byte_offset, last_step_index, last_run_state, artifact_versions_json, added_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conv_id) DO UPDATE SET
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE watched_conversations.title END,
                    project_id = CASE WHEN excluded.project_id != '' THEN excluded.project_id ELSE watched_conversations.project_id END,
                    byte_offset = excluded.byte_offset,
                    last_step_index = excluded.last_step_index,
                    last_run_state = excluded.last_run_state,
                    artifact_versions_json = CASE
                        WHEN excluded.artifact_versions_json != '' THEN excluded.artifact_versions_json
                        ELSE watched_conversations.artifact_versions_json
                    END,
                    updated_at = excluded.updated_at
                """,
                (conv_id, title, project_id, byte_offset, last_step_index, last_run_state, art_json, ts, ts),
            )

    def get_watch(self, conv_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM watched_conversations WHERE conv_id=?", (conv_id,)).fetchone()
            return dict(row) if row else None

    def list_watches(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM watched_conversations ORDER BY added_at ASC").fetchall()
            return [dict(r) for r in rows]

    def update_watch_cursor(
        self,
        conv_id: str,
        byte_offset: int,
        last_step_index: int,
        last_run_state: str,
        title: Optional[str] = None,
    ) -> None:
        ts = now_ts()
        with self._lock, self._conn:
            if title:
                self._conn.execute(
                    """
                    UPDATE watched_conversations
                    SET byte_offset=?, last_step_index=?, last_run_state=?, title=?, updated_at=?
                    WHERE conv_id=?
                    """,
                    (byte_offset, last_step_index, last_run_state, title, ts, conv_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE watched_conversations
                    SET byte_offset=?, last_step_index=?, last_run_state=?, updated_at=?
                    WHERE conv_id=?
                    """,
                    (byte_offset, last_step_index, last_run_state, ts, conv_id),
                )

    def remove_watch(self, conv_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM watched_conversations WHERE conv_id=?", (conv_id,))
            self._conn.execute("DELETE FROM pending_interactions WHERE conv_id=?", (conv_id,))
            return cur.rowcount > 0

    def clear_watches(self) -> int:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM pending_interactions")
            return self._conn.execute("DELETE FROM watched_conversations").rowcount

    def update_watch_waiting_key(self, conv_id: str, waiting_key: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE watched_conversations SET last_waiting_key=?, updated_at=? WHERE conv_id=?",
                (waiting_key, now_ts(), conv_id),
            )

    def update_watch_artifacts(self, conv_id: str, artifact_versions: Dict[str, str]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE watched_conversations SET artifact_versions_json=?, updated_at=? WHERE conv_id=?",
                (json.dumps(artifact_versions, ensure_ascii=False), now_ts(), conv_id),
            )

    # ---- Pending Interactions ----
    def upsert_pending_interaction(
        self, conv_id: str, waiting_key: str, feishu_message_id: str, info: Dict[str, Any]
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO pending_interactions(conv_id, waiting_key, feishu_message_id, spec_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(conv_id) DO UPDATE SET
                    waiting_key = excluded.waiting_key,
                    feishu_message_id = excluded.feishu_message_id,
                    spec_json = excluded.spec_json,
                    created_at = excluded.created_at
                """,
                (conv_id, waiting_key, feishu_message_id, json.dumps(info, ensure_ascii=False), now_ts()),
            )

    def _decode_pending_row(self, row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        out = dict(row)
        try:
            out["info"] = json.loads(out.pop("spec_json"))
        except Exception:
            out["info"] = {}
        return out

    def get_pending_interaction(self, conv_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM pending_interactions WHERE conv_id=?", (conv_id,)).fetchone()
            return self._decode_pending_row(row)

    def get_pending_interaction_by_msg(self, feishu_message_id: str) -> Optional[Dict[str, Any]]:
        if not feishu_message_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pending_interactions WHERE feishu_message_id=?", (feishu_message_id,)
            ).fetchone()
            return self._decode_pending_row(row)

    def remove_pending_interaction(self, conv_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM pending_interactions WHERE conv_id=?", (conv_id,))
            return cur.rowcount > 0

    # ---- Message -> Conversation Reply Routes ----
    def record_msg_route(self, feishu_message_id: str, conv_id: str, *, auto_use: bool = False) -> None:
        if not feishu_message_id or not conv_id:
            return
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO feishu_msg_routes(feishu_message_id, conv_id, created_at, auto_use) VALUES (?, ?, ?, ?)",
                (feishu_message_id, conv_id, now_ts(), 1 if auto_use else 0),
            )

    def lookup_msg_route_detail(self, feishu_message_id: str) -> Optional[Dict[str, Any]]:
        if not feishu_message_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT conv_id, auto_use FROM feishu_msg_routes WHERE feishu_message_id=?", (feishu_message_id,)
            ).fetchone()
            if not row:
                return None
            return {"conv_id": str(row["conv_id"]), "auto_use": bool(row["auto_use"])}

    def lookup_msg_route(self, feishu_message_id: str) -> Optional[str]:
        detail = self.lookup_msg_route_detail(feishu_message_id)
        return detail["conv_id"] if detail else None

    # ---- Audit ----
    def record_audit(self, event_type: str, actor_open_id: str, summary: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO audit_events(event_type, actor_open_id, summary, created_at) VALUES (?, ?, ?, ?)",
                (event_type, actor_open_id, summary[:500], now_ts()),
            )

    # ---- Storage & Retention GC ----
    def db_stats(self) -> Dict[str, Any]:
        with self._lock:
            counts = {}
            for tbl in ("watched_conversations", "pending_interactions", "feishu_msg_routes", "audit_events", "kv"):
                counts[tbl] = int(self._conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            size_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
            for suffix in ("-wal", "-shm"):
                p = Path(str(self.db_path) + suffix)
                if p.exists():
                    size_bytes += p.stat().st_size
            return {"db_bytes": size_bytes, "tables": counts}

    def run_db_gc(self, routes_days: int = 30, audit_days: int = 14, dry_run: bool = False) -> Dict[str, int]:
        ts = now_ts()
        r_cut = ts - routes_days * 86400
        a_cut = ts - audit_days * 86400
        with self._lock:
            if dry_run:
                return {
                    "feishu_msg_routes": int(
                        self._conn.execute("SELECT COUNT(*) FROM feishu_msg_routes WHERE created_at < ?", (r_cut,)).fetchone()[0]
                    ),
                    "audit_events": int(
                        self._conn.execute("SELECT COUNT(*) FROM audit_events WHERE created_at < ?", (a_cut,)).fetchone()[0]
                    ),
                }
            with self._conn:
                c1 = self._conn.execute("DELETE FROM feishu_msg_routes WHERE created_at < ?", (r_cut,)).rowcount
                c2 = self._conn.execute("DELETE FROM audit_events WHERE created_at < ?", (a_cut,)).rowcount
            if (c1 + c2) > 0:
                self._conn.execute("PRAGMA incremental_vacuum(200)")
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return {"feishu_msg_routes": c1, "audit_events": c2}


def prune_directory(
    directory: Path,
    max_days: int,
    max_mb: int,
    skip_names: Optional[set] = None,
    keep_newest: bool = False,
    dry_run: bool = False,
) -> Dict[str, int]:
    skip_names = set(skip_names or set())
    if not directory.exists():
        return {"deleted_files": 0, "freed_bytes": 0, "locked_skipped": 0}
    files: List[Tuple[Path, float, int]] = []
    for p in directory.rglob("*"):
        if p.is_file():
            try:
                st = p.stat()
                files.append((p, st.st_mtime, st.st_size))
            except OSError:
                continue
    if keep_newest and files:
        newest = max(files, key=lambda x: x[1])[0]
        skip_names.add(newest.name)

    files.sort(key=lambda x: x[1])  # oldest first
    cutoff = time.time() - max_days * 86400
    to_del: List[Tuple[Path, int]] = []
    kept: List[Tuple[Path, float, int]] = []
    for p, mtime, size in files:
        if p.name in skip_names:
            kept.append((p, mtime, size))
        elif mtime < cutoff:
            to_del.append((p, size))
        else:
            kept.append((p, mtime, size))

    max_bytes = max_mb * 1024 * 1024
    total = sum(x[2] for x in kept)
    for p, mtime, size in kept:
        if total > max_bytes and p.name not in skip_names:
            to_del.append((p, size))
            total -= size

    deleted = 0
    freed = 0
    locked = 0
    for p, size in to_del:
        if dry_run:
            deleted += 1
            freed += size
            continue
        try:
            p.unlink()
            deleted += 1
            freed += size
        except OSError:
            locked += 1
    return {"deleted_files": deleted, "freed_bytes": freed, "locked_skipped": locked}


def dir_stats(directory: Path) -> Tuple[int, int]:
    if not directory.exists():
        return 0, 0
    cnt = 0
    total = 0
    for p in directory.rglob("*"):
        if p.is_file():
            try:
                cnt += 1
                total += p.stat().st_size
            except OSError:
                pass
    return cnt, total
