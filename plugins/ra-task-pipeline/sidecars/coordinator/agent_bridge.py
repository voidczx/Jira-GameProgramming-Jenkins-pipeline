#!/usr/bin/env python3
"""Pluggable Agent Session Bridge for ra-task-pipeline Coordinator.

Decouples the coordinator daemon and CLI tools (`daemon.py`, `ra_coord.py`,
`ra_flow.py`, `task_workspace.py`, `coord_dashboard.py`) from any single AI
Agent host runtime.

All coordinator-to-Agent session interactions are expressed as 6 orthogonal
intents (+ `describe` capability discovery):
  1. inspect_session       - Query a session's live run state / archived / waiting state
  2. list_sessions         - List active/waiting sessions in the workspace (optional)
  3. send_message          - Deliver a wakeup/nudge/directive prompt to an existing session
  4. create_session        - Launch a new session (e.g., lazy-wake fallback Manager Agent)
  5. archive_session       - Non-destructively archive/close a settled session
  6. read_transcript_delta - Read incremental session events for watchdog safety checks

Implementations:
  - AgySessionBridge: Built-in zero-config adapter over Antigravity LS RPC.
  - ExternalCommandSessionBridge: Invokes `<core_root>/agent_bridge.py` (or any
    command configured in `config.json` -> `agent_bridge_cmd`) using a standard
    stdin-JSON -> stdout-JSON protocol so ANY Agent (Codex, Claude Code, Trae,
    Cursor, custom tools) can self-implement whatever intents it supports.
  - NullSessionBridge: Safe fallback when no runtime bridge is available.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from ag_runtime import (
    AntigravityError,
    AntigravityRuntime,
    BG_TASK_DESC_RE,
    BG_TASK_DONE_SENDER_RE,
    BG_TASK_DONE_TEXT_RE,
    BG_TASK_LOG_RE,
    BG_TASK_START_RE,
    BG_TASKS_RESET_RE,
    BG_TIMER_DUR_RE,
    CODE_WRITE_TOOL_NAMES,
    MISSED_SCHEDULE_RE,
    OFFLINE_UASSET_PARSE_RE,
    _is_scratch_or_internal_path,
    _parse_iso_timestamp,
    extract_waiting_key,
)

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent.parent

BRIDGE_CAPABILITY_KEYS = (
    "inspect_session",
    "list_sessions",
    "send_message",
    "create_session",
    "archive_session",
    "read_transcript_delta",
)

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

GENERIC_WRITE_TOOL_HINTS = tuple(
    dict.fromkeys(
        list(CODE_WRITE_TOOL_NAMES)
        + [
            "edit",
            "write",
            "apply_patch",
            "str_replace_editor",
            "str_replace",
            "create_file",
            "patch_file",
        ]
    )
)

GENERIC_SHELL_TOOL_HINTS = (
    "run_command",
    "bash",
    "shell",
    "exec_command",
    "exec",
    "powershell",
    "terminal",
    "command",
)


class AgentBridgeError(RuntimeError):
    pass


def _empty_transcript_delta(offset: int) -> Dict[str, Any]:
    return {
        "exists": False,
        "new_offset": offset,
        "max_step_index": -1,
        "new_compactions": 0,
        "compaction_events": [],
        "offline_uasset_hits": [],
        "project_write_count": 0,
        "last_project_write_step": -1,
        "last_planner_had_tools": None,
        "last_planner_content": "",
        "looks_like_missed_schedule": False,
        "bg_tasks_started": [],
        "bg_tasks_finished": [],
        "bg_tasks_cleared": False,
    }


def _normalize_run_state(raw: Any, *, archived: bool = False) -> str:
    if archived:
        return "ARCHIVED"
    s = str(raw or "").strip().upper()
    if s in ("RUNNING", "RUN_STATE_RUNNING", "IN_PROGRESS", "BUSY"):
        return "RUNNING"
    if s in ("IDLE", "RUN_STATE_IDLE", "READY", "STOPPED", "COMPLETED"):
        return "IDLE"
    if s in ("WAITING_APPROVAL", "WAITING_USER", "WAITING", "PAUSED"):
        return "WAITING_APPROVAL"
    if s in ("ARCHIVED", "CLOSED"):
        return "ARCHIVED"
    return "UNKNOWN"


def _to_ag_run_state(norm_state: str) -> str:
    if norm_state == "RUNNING":
        return "RUN_STATE_RUNNING"
    if norm_state == "IDLE":
        return "RUN_STATE_IDLE"
    return norm_state


def analyze_normalized_events(
    events: List[Dict[str, Any]],
    *,
    offset: int,
    new_offset: Optional[int] = None,
) -> Dict[str, Any]:
    """Run centralized coordinator watchdog detectors over normalized bridge events.

    Each event dict may contain:
      role: "assistant" | "tool_call" | "tool_result" | "user" | "system"
      tool_name: optional str
      command: optional str (shell command text for tool_call)
      target_path: optional str (file path modified for tool_call)
      text: optional str
      step_index: optional int
      ts: optional float or ISO timestamp
      is_compaction: optional bool
      had_tools: optional bool (for assistant turns)
    """
    result = _empty_transcript_delta(offset)
    result["exists"] = True
    if new_offset is not None:
        result["new_offset"] = int(new_offset)

    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        try:
            si = int(ev.get("step_index", -1))
        except (TypeError, ValueError):
            si = -1
        if si > result["max_step_index"]:
            result["max_step_index"] = si

        role = str(ev.get("role") or "").strip().lower()
        tname = str(ev.get("tool_name") or "").strip()
        tlow = tname.lower()
        text = str(ev.get("text") or "")
        cmd_line = str(ev.get("command") or "")
        target_path = str(ev.get("target_path") or "").strip()

        is_comp = bool(ev.get("is_compaction")) or (
            role in ("system", "checkpoint") and "compaction" in text.lower()
        )
        if is_comp:
            result["new_compactions"] += 1
            raw_ts = ev.get("ts")
            parsed_ts = float(raw_ts) if isinstance(raw_ts, (int, float)) else _parse_iso_timestamp(raw_ts)
            result["compaction_events"].append({"step_index": si, "ts": parsed_ts})

        if role == "tool_call":
            result["last_planner_had_tools"] = True
            probe_cmd = cmd_line or text
            if probe_cmd and (not tlow or any(k in tlow for k in GENERIC_SHELL_TOOL_HINTS)):
                if OFFLINE_UASSET_PARSE_RE.search(probe_cmd):
                    result["offline_uasset_hits"].append(probe_cmd[:220])
            if tlow in GENERIC_WRITE_TOOL_HINTS or (target_path and "write" in tlow or "edit" in tlow or "patch" in tlow):
                if target_path and not _is_scratch_or_internal_path(target_path):
                    result["project_write_count"] += 1
                    if si > result["last_project_write_step"]:
                        result["last_project_write_step"] = si
        elif role == "assistant":
            had_tools = ev.get("had_tools")
            if isinstance(had_tools, bool):
                result["last_planner_had_tools"] = had_tools
            else:
                result["last_planner_had_tools"] = False
            result["last_planner_content"] = text[:500]
        elif role in ("system", "tool_result"):
            if BG_TASKS_RESET_RE.search(text):
                result["bg_tasks_cleared"] = True
            for rx in (BG_TASK_DONE_SENDER_RE, BG_TASK_DONE_TEXT_RE):
                for m_done in rx.finditer(text):
                    tid = m_done.group(1).strip()
                    if tid not in result["bg_tasks_finished"]:
                        result["bg_tasks_finished"].append(tid)
            m_start = BG_TASK_START_RE.search(text)
            if m_start:
                tid = m_start.group(1).strip().rstrip(".,;)")
                expected_sec = 300
                kind = "command"
                m_dur = BG_TIMER_DUR_RE.search(text)
                m_desc = BG_TASK_DESC_RE.search(text)
                desc_line = m_desc.group(1).strip() if m_desc else ""
                if m_dur:
                    kind = "timer"
                    val = int(m_dur.group(1))
                    unit = m_dur.group(2).lower()
                    expected_sec = val * (3600 if unit == "h" else 60 if unit == "m" else 1)
                elif "jenkins_watch.py" in desc_line.lower():
                    kind = "jenkins_watch"
                    expected_sec = 5400
                m_log = BG_TASK_LOG_RE.search(text)
                log_path = m_log.group(1).strip() if m_log else ""
                result["bg_tasks_started"].append(
                    {
                        "task_id": tid,
                        "kind": kind,
                        "expected_sec": expected_sec,
                        "is_timer": (kind == "timer"),
                        "started_step": si,
                        "log_path": log_path,
                        "desc": desc_line[:160],
                    }
                )

    if result["last_planner_had_tools"] is False and result["last_planner_content"]:
        if MISSED_SCHEDULE_RE.search(result["last_planner_content"]):
            result["looks_like_missed_schedule"] = True
    return result


def scan_generic_transcript_file(path: Path, offset: int) -> Dict[str, Any]:
    """Fallback generic scanner when an external bridge only returns a local transcript_path."""
    result = _empty_transcript_delta(offset)
    if not path.is_file():
        return result
    result["exists"] = True
    try:
        size = path.stat().st_size
        if int(offset) < 0:
            result["new_offset"] = size
            return result
        start = max(0, int(offset))
        if start > size:
            start = 0
        with path.open("rb") as fh:
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return result

    if not raw:
        return result
    last_nl = raw.rfind(b"\n")
    if last_nl < 0:
        return result
    chunk = raw[: last_nl + 1]
    new_offset = start + len(chunk)
    result["new_offset"] = new_offset

    for raw_line in chunk.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if OFFLINE_UASSET_PARSE_RE.search(line):
            result["offline_uasset_hits"].append(line[:220])
        low = line.lower()
        if "compaction" in low and ('"type"' in low or "checkpoint" in low):
            result["new_compactions"] += 1
            result["compaction_events"].append({"step_index": -1, "ts": None})
    return result


class AgentSessionBridge:
    """Abstract base interface for Coordinator <-> Host Agent session control."""

    driver_name: str = "null"

    def describe(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        return {
            "ok": True,
            "driver": self.driver_name,
            "agent": "none",
            "live_steer": False,
            "capabilities": {k: False for k in BRIDGE_CAPABILITY_KEYS},
            "bridge_source": "",
            "notes": "",
        }

    def capabilities(self) -> Dict[str, bool]:
        info = self.describe()
        caps = info.get("capabilities") or {}
        return {k: bool(caps.get(k, False)) for k in BRIDGE_CAPABILITY_KEYS}

    def supports(self, cap: str) -> bool:
        return bool(self.capabilities().get(cap, False))

    def live_steer(self) -> bool:
        return bool(self.describe().get("live_steer", False))

    def inspect_session(self, conv_id: str) -> Dict[str, Any]:
        return {"ok": False, "supported": False, "conv_id": conv_id, "run_state": "UNKNOWN", "archived": False}

    def list_sessions(self, *, cwd: str = "", include_archived: bool = False, limit: int = 50) -> Dict[str, Any]:
        return {"ok": False, "supported": False, "sessions": []}

    def send_message(self, conv_id: str, text: str, *, steer: bool = True, cwd: str = "") -> Dict[str, Any]:
        return {"ok": False, "supported": False, "delivered": False}

    def create_session(
        self,
        *,
        cwd: str = "",
        title: str = "",
        model: str = "pro",
        prompt_text: str = "",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        return {"ok": False, "supported": False, "conv_id": ""}

    def archive_session(self, conv_id: str, *, reason: str = "", cwd: str = "") -> Dict[str, Any]:
        return {"ok": False, "supported": False}

    def scan_transcript_delta(self, conv_id: str, offset: int) -> Dict[str, Any]:
        return _empty_transcript_delta(offset)

    def current_transcript_end_offset(self, conv_id: str) -> int:
        if not self.supports("read_transcript_delta"):
            return 0
        try:
            delta = self.scan_transcript_delta(conv_id, -1)
            return max(0, int(delta.get("new_offset", 0)))
        except Exception:
            return 0

    def status_summary(self) -> Dict[str, Any]:
        desc = self.describe()
        caps = {k: bool((desc.get("capabilities") or {}).get(k, False)) for k in BRIDGE_CAPABILITY_KEYS}
        return {
            "driver": str(desc.get("driver") or self.driver_name),
            "agent": str(desc.get("agent") or self.driver_name),
            "live_steer": bool(desc.get("live_steer", False)),
            "capabilities": caps,
            "supported_count": sum(1 for v in caps.values() if v),
            "total_capabilities": len(BRIDGE_CAPABILITY_KEYS),
            "bridge_source": str(desc.get("bridge_source") or ""),
            "notes": str(desc.get("notes") or ""),
        }


class NullSessionBridge(AgentSessionBridge):
    driver_name = "none"

    def __init__(self, reason: str = "No Agent session bridge configured; running in graceful fallback mode."):
        self.reason = reason

    def describe(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        return {
            "ok": True,
            "driver": self.driver_name,
            "agent": "unconfigured",
            "live_steer": False,
            "capabilities": {k: False for k in BRIDGE_CAPABILITY_KEYS},
            "bridge_source": "",
            "notes": self.reason,
        }


class AgySessionBridge(AgentSessionBridge):
    """Built-in adapter over Antigravity's local Language Server RPC + transcript.jsonl."""

    driver_name = "agy"

    def __init__(self, ag: Optional[AntigravityRuntime] = None, cfg: Optional[Dict[str, Any]] = None):
        self.ag = ag or AntigravityRuntime()
        self.cfg = cfg or {}

    def _ready(self) -> bool:
        return bool(self.ag.has_ls_env())

    def describe(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        ready = self._ready()
        return {
            "ok": True,
            "driver": self.driver_name,
            "agent": "agy",
            "live_steer": ready,
            "capabilities": {k: ready for k in BRIDGE_CAPABILITY_KEYS},
            "bridge_source": "builtin:AntigravityRuntime",
            "notes": (
                "Antigravity local LS RPC active"
                if ready
                else "Antigravity LS env (ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN) not present in this process"
            ),
        }

    def inspect_session(self, conv_id: str) -> Dict[str, Any]:
        if not self._ready():
            return {"ok": False, "supported": False, "conv_id": conv_id, "run_state": "UNKNOWN", "archived": False}
        try:
            conv = self.ag.get_conversation(conv_id)
        except AntigravityError as ex:
            raise AgentBridgeError(str(ex)) from None
        ann = conv.get("annotations") or {}
        st = conv.get("state") or {}
        archived = bool(ann.get("archived", False))
        raw_rs = str(st.get("runState") or "")
        norm_rs = _normalize_run_state(raw_rs, archived=archived)
        return {
            "ok": True,
            "supported": True,
            "conv_id": conv_id,
            "run_state": norm_rs,
            "raw_run_state": raw_rs,
            "archived": archived,
            "title": str(ann.get("title") or ""),
            "step_count": int(st.get("stepCount") or 0),
            "waiting": None,
            "raw": conv,
        }

    def list_sessions(self, *, cwd: str = "", include_archived: bool = False, limit: int = 50) -> Dict[str, Any]:
        if not self._ready():
            return {"ok": False, "supported": False, "sessions": [], "trajectories": {}}
        trajs: Dict[str, Any] = {}
        try:
            trajs = self.ag.get_all_trajectories()
        except Exception:
            trajs = {}
        sessions: List[Dict[str, Any]] = []
        try:
            proj_id = str(self.cfg.get("zero_project_id") or "")
            convs = self.ag.list_conversations(
                project_id=proj_id,
                page_size=limit,
                include_archived=include_archived,
            )
        except Exception:
            convs = []
        for c in convs:
            cid = str(c.get("id") or "")
            ann = c.get("annotations") or {}
            st = c.get("state") or {}
            archived = bool(ann.get("archived", False))
            w_info = extract_waiting_key(trajs.get(cid) or {}) if cid in trajs else None
            sessions.append(
                {
                    "conv_id": cid,
                    "title": str(ann.get("title") or ""),
                    "run_state": _normalize_run_state(st.get("runState"), archived=archived),
                    "archived": archived,
                    "step_count": int(st.get("stepCount") or 0),
                    "waiting": {"key": w_info[0], "kind": w_info[1]} if w_info else None,
                    "raw": c,
                }
            )
        return {
            "ok": True,
            "supported": True,
            "sessions": sessions,
            "trajectories": trajs,
        }

    def send_message(self, conv_id: str, text: str, *, steer: bool = True, cwd: str = "") -> Dict[str, Any]:
        if not self._ready():
            return {"ok": False, "supported": False, "delivered": False}
        try:
            res = self.ag.send_message(conv_id, text, steer=steer)
            return {"ok": True, "supported": True, "delivered": True, "raw": res}
        except AntigravityError as ex:
            raise AgentBridgeError(str(ex)) from None

    def create_session(
        self,
        *,
        cwd: str = "",
        title: str = "",
        model: str = "pro",
        prompt_text: str = "",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if not self._ready():
            return {"ok": False, "supported": False, "conv_id": ""}
        try:
            conv = self.ag.create_conversation(
                project_id=str(self.cfg.get("zero_project_id") or ""),
                title=title,
                model=model,
                tags=tags,
                prompt_text=prompt_text,
            )
            return {"ok": True, "supported": True, "conv_id": str(conv.get("id") or ""), "raw": conv}
        except AntigravityError as ex:
            raise AgentBridgeError(str(ex)) from None

    def archive_session(self, conv_id: str, *, reason: str = "", cwd: str = "") -> Dict[str, Any]:
        if not self._ready():
            return {"ok": False, "supported": False}
        try:
            res = self.ag.update_conversation(conv_id, archived=True)
            return {"ok": True, "supported": True, "raw": res}
        except AntigravityError as ex:
            raise AgentBridgeError(str(ex)) from None

    def scan_transcript_delta(self, conv_id: str, offset: int) -> Dict[str, Any]:
        if int(offset) < 0:
            tp = self.ag.transcript_path(conv_id)
            out = _empty_transcript_delta(0)
            if tp.is_file():
                out["exists"] = True
                try:
                    out["new_offset"] = tp.stat().st_size
                except OSError:
                    out["new_offset"] = 0
            return out
        return self.ag.scan_transcript_delta(conv_id, offset)


class ExternalCommandSessionBridge(AgentSessionBridge):
    """Generic stdin-JSON -> stdout-JSON bridge for ANY Agent's local script or CLI."""

    driver_name = "external"

    def __init__(
        self,
        command: List[str],
        *,
        cfg: Optional[Dict[str, Any]] = None,
        script_path: Optional[Path] = None,
        timeout_sec: int = 30,
        describe_cache_ttl_sec: float = 15.0,
    ):
        self.command = list(command)
        self.cfg = cfg or {}
        self.script_path = script_path
        self.timeout_sec = max(5, int(timeout_sec))
        self.describe_cache_ttl_sec = max(1.0, float(describe_cache_ttl_sec))
        self._desc_cache: Optional[Dict[str, Any]] = None
        self._desc_cached_at: float = 0.0
        self._desc_script_mtime: float = -1.0

    def _current_mtime(self) -> float:
        if self.script_path is None:
            return -1.0
        try:
            return self.script_path.stat().st_mtime
        except OSError:
            return -1.0

    def _source_label(self) -> str:
        if self.script_path is not None:
            return str(self.script_path)
        return " ".join(self.command)

    def _invoke(self, payload: Dict[str, Any], *, timeout_sec: Optional[int] = None) -> Dict[str, Any]:
        req = dict(payload)
        req.setdefault("cwd", str(self.cfg.get("project_root") or ""))
        try:
            proc = subprocess.run(
                self.command,
                input=json.dumps(req, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec or self.timeout_sec,
                creationflags=_CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            raise AgentBridgeError(f"agent_bridge timed out on action={req.get('action')}") from None
        except OSError as ex:
            raise AgentBridgeError(f"Failed launching agent_bridge ({self.command}): {ex}") from None

        raw_out = (proc.stdout or "").strip()
        if raw_out:
            # Allow bridge scripts to print final JSON object on the last line or full stdout
            parsed: Optional[Dict[str, Any]] = None
            try:
                obj = json.loads(raw_out)
                if isinstance(obj, dict):
                    parsed = obj
            except ValueError:
                for ln in reversed(raw_out.splitlines()):
                    ln = ln.strip()
                    if ln.startswith("{") and ln.endswith("}"):
                        try:
                            obj = json.loads(ln)
                            if isinstance(obj, dict):
                                parsed = obj
                                break
                        except ValueError:
                            continue
            if parsed is not None:
                if proc.returncode != 0 and "ok" not in parsed:
                    parsed["ok"] = False
                return parsed

        err = (proc.stderr or raw_out or f"rc={proc.returncode}").strip()[:400]
        if proc.returncode != 0:
            raise AgentBridgeError(f"agent_bridge action={req.get('action')} failed (rc={proc.returncode}): {err}")
        return {"ok": False, "supported": False, "error": f"Invalid non-JSON output from agent_bridge: {err}"}

    def describe(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        now = time.time()
        cur_mtime = self._current_mtime()
        if (
            not force_refresh
            and self._desc_cache is not None
            and (now - self._desc_cached_at) < self.describe_cache_ttl_sec
            and cur_mtime == self._desc_script_mtime
        ):
            return dict(self._desc_cache)

        fallback = {
            "ok": False,
            "driver": self.driver_name,
            "agent": "external",
            "live_steer": False,
            "capabilities": {k: False for k in BRIDGE_CAPABILITY_KEYS},
            "bridge_source": self._source_label(),
            "notes": "",
        }
        try:
            raw = self._invoke({"action": "describe"}, timeout_sec=10)
        except AgentBridgeError as ex:
            fallback["notes"] = str(ex)
            self._desc_cache = fallback
            self._desc_cached_at = now
            self._desc_script_mtime = cur_mtime
            return dict(fallback)

        raw_caps = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}
        caps = {k: bool(raw_caps.get(k, False)) for k in BRIDGE_CAPABILITY_KEYS}
        desc = {
            "ok": bool(raw.get("ok", True)),
            "driver": self.driver_name,
            "agent": str(raw.get("agent") or "external"),
            "live_steer": bool(raw.get("live_steer", False)),
            "capabilities": caps,
            "bridge_source": self._source_label(),
            "notes": str(raw.get("notes") or ""),
        }
        self._desc_cache = desc
        self._desc_cached_at = now
        self._desc_script_mtime = cur_mtime
        return dict(desc)

    def inspect_session(self, conv_id: str) -> Dict[str, Any]:
        if not self.supports("inspect_session"):
            return {"ok": False, "supported": False, "conv_id": conv_id, "run_state": "UNKNOWN", "archived": False}
        res = self._invoke({"action": "inspect_session", "conv_id": conv_id})
        if not res.get("supported", True) and not res.get("ok", False):
            return {"ok": False, "supported": False, "conv_id": conv_id, "run_state": "UNKNOWN", "archived": False}
        if not res.get("ok", False):
            raise AgentBridgeError(str(res.get("error") or "inspect_session failed"))
        archived = bool(res.get("archived", False))
        norm_rs = _normalize_run_state(res.get("run_state"), archived=archived)
        waiting = res.get("waiting")
        if not isinstance(waiting, dict) or not waiting.get("key"):
            waiting = None
        return {
            "ok": True,
            "supported": True,
            "conv_id": str(res.get("conv_id") or conv_id),
            "run_state": norm_rs,
            "archived": archived,
            "title": str(res.get("title") or ""),
            "step_count": int(res.get("step_count") or 0),
            "waiting": waiting,
            "raw": res,
        }

    def list_sessions(self, *, cwd: str = "", include_archived: bool = False, limit: int = 50) -> Dict[str, Any]:
        if not self.supports("list_sessions"):
            return {"ok": False, "supported": False, "sessions": [], "trajectories": {}}
        res = self._invoke(
            {
                "action": "list_sessions",
                "cwd": cwd or str(self.cfg.get("project_root") or ""),
                "include_archived": bool(include_archived),
                "limit": int(limit),
            }
        )
        if not res.get("supported", True) and not res.get("ok", False):
            return {"ok": False, "supported": False, "sessions": [], "trajectories": {}}
        if not res.get("ok", False):
            raise AgentBridgeError(str(res.get("error") or "list_sessions failed"))
        sessions: List[Dict[str, Any]] = []
        for item in res.get("sessions") or []:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("conv_id") or item.get("id") or "").strip()
            if not cid:
                continue
            archived = bool(item.get("archived", False))
            waiting = item.get("waiting")
            if not isinstance(waiting, dict) or not waiting.get("key"):
                waiting = None
            sessions.append(
                {
                    "conv_id": cid,
                    "title": str(item.get("title") or ""),
                    "run_state": _normalize_run_state(item.get("run_state"), archived=archived),
                    "archived": archived,
                    "step_count": int(item.get("step_count") or 0),
                    "waiting": waiting,
                    "raw": item,
                }
            )
        return {"ok": True, "supported": True, "sessions": sessions, "trajectories": {}}

    def send_message(self, conv_id: str, text: str, *, steer: bool = True, cwd: str = "") -> Dict[str, Any]:
        if not self.supports("send_message"):
            return {"ok": False, "supported": False, "delivered": False}
        res = self._invoke(
            {
                "action": "send_message",
                "conv_id": conv_id,
                "text": text,
                "steer": bool(steer),
                "cwd": cwd or str(self.cfg.get("project_root") or ""),
            },
            timeout_sec=max(self.timeout_sec, 45),
        )
        if not res.get("supported", True) and not res.get("ok", False):
            return {"ok": False, "supported": False, "delivered": False}
        if not res.get("ok", False):
            raise AgentBridgeError(str(res.get("error") or "send_message failed"))
        return {
            "ok": True,
            "supported": True,
            "delivered": bool(res.get("delivered", True)),
            "detail": str(res.get("detail") or ""),
            "raw": res,
        }

    def create_session(
        self,
        *,
        cwd: str = "",
        title: str = "",
        model: str = "pro",
        prompt_text: str = "",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if not self.supports("create_session"):
            return {"ok": False, "supported": False, "conv_id": ""}
        res = self._invoke(
            {
                "action": "create_session",
                "cwd": cwd or str(self.cfg.get("project_root") or ""),
                "title": title,
                "model": model,
                "prompt_text": prompt_text,
                "tags": list(tags or []),
            },
            timeout_sec=max(self.timeout_sec, 60),
        )
        if not res.get("supported", True) and not res.get("ok", False):
            return {"ok": False, "supported": False, "conv_id": ""}
        cid = str(res.get("conv_id") or res.get("session_id") or "").strip()
        if not res.get("ok", False) or not cid:
            raise AgentBridgeError(str(res.get("error") or "create_session returned no conv_id"))
        return {"ok": True, "supported": True, "conv_id": cid, "raw": res}

    def archive_session(self, conv_id: str, *, reason: str = "", cwd: str = "") -> Dict[str, Any]:
        if not self.supports("archive_session"):
            return {"ok": False, "supported": False}
        res = self._invoke(
            {
                "action": "archive_session",
                "conv_id": conv_id,
                "reason": reason,
                "cwd": cwd or str(self.cfg.get("project_root") or ""),
            }
        )
        if not res.get("supported", True) and not res.get("ok", False):
            return {"ok": False, "supported": False}
        if not res.get("ok", False):
            raise AgentBridgeError(str(res.get("error") or "archive_session failed"))
        return {"ok": True, "supported": True, "raw": res}

    def scan_transcript_delta(self, conv_id: str, offset: int) -> Dict[str, Any]:
        if not self.supports("read_transcript_delta"):
            return _empty_transcript_delta(offset)
        res = self._invoke(
            {
                "action": "read_transcript_delta",
                "conv_id": conv_id,
                "offset": int(offset),
                "seek_end": int(offset) < 0,
            }
        )
        if not res.get("supported", True) and not res.get("ok", False):
            return _empty_transcript_delta(offset)
        if not res.get("ok", False):
            return _empty_transcript_delta(offset)

        # Shortcut 1: bridge directly returned normalized events
        if isinstance(res.get("events"), list):
            new_off = int(res.get("new_offset", max(0, int(offset))))
            if int(offset) < 0:
                out = _empty_transcript_delta(0)
                out["exists"] = True
                out["new_offset"] = new_off
                return out
            return analyze_normalized_events(res["events"], offset=int(offset), new_offset=new_off)

        # Shortcut 2: bridge returned a local transcript_path for centralized scanning
        tp_raw = str(res.get("transcript_path") or "").strip()
        if tp_raw:
            return scan_generic_transcript_file(Path(tp_raw), int(offset))

        # Shortcut 3: bridge returned pre-analyzed delta fields directly
        out = _empty_transcript_delta(max(0, int(offset)))
        out["exists"] = bool(res.get("exists", True))
        if "new_offset" in res:
            out["new_offset"] = int(res["new_offset"])
        for k in (
            "max_step_index",
            "new_compactions",
            "compaction_events",
            "offline_uasset_hits",
            "project_write_count",
            "last_project_write_step",
            "last_planner_had_tools",
            "last_planner_content",
            "looks_like_missed_schedule",
            "bg_tasks_started",
            "bg_tasks_finished",
            "bg_tasks_cleared",
        ):
            if k in res:
                out[k] = res[k]
        return out


def _parse_bridge_cmd(raw: Any) -> Tuple[List[str], Optional[Path]]:
    if isinstance(raw, list):
        parts = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(raw, str) and raw.strip():
        parts = shlex.split(raw.strip(), posix=(os.name != "nt"))
    else:
        parts = []
    if not parts:
        return [], None
    script_path: Optional[Path] = None
    for tok in reversed(parts):
        cand = Path(tok.strip('"').strip("'"))
        if cand.suffix.lower() in (".py", ".ps1", ".js", ".ts", ".sh", ".bat", ".cmd"):
            script_path = cand
            break
    return parts, script_path


def _resolve_console_python() -> str:
    cur = Path(sys.executable)
    if os.name == "nt" and cur.name.lower() == "pythonw.exe":
        cand = cur.with_name("python.exe")
        if cand.is_file():
            return str(cand)
    return str(cur)


def normalize_agent_kind(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if s in ("antigravity", "agy"):
        return "agy"
    if s in ("claude", "claude-code", "claude_code"):
        return "claude"
    if s in ("codex", "openai-codex"):
        return "codex"
    if s in ("trae",):
        return "trae"
    return s


def detect_agent_kind(explicit: str = "", cfg: Optional[Dict[str, Any]] = None) -> str:
    """Resolve current Agent identifier from explicit flag -> env vars -> config fallback."""
    if (explicit or "").strip():
        return normalize_agent_kind(explicit)
    env_kind = os.environ.get("RA_AGENT_KIND", "").strip()
    if env_kind:
        return normalize_agent_kind(env_kind)
    if os.environ.get("CODEX_SESSION_ID", "").strip() or os.environ.get("CODEX_THREAD_ID", "").strip():
        return "codex"
    if os.environ.get("CLAUDE_SESSION_ID", "").strip() or os.environ.get("CLAUDECODE", "").strip():
        return "claude"
    if os.environ.get("TRAE_SESSION_ID", "").strip():
        return "trae"
    eff_cfg = cfg or {}
    mode = str(eff_cfg.get("coordinator_mode") or "agy").strip().lower()
    if mode != "standalone":
        if os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip() or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip():
            return "agy"
        if mode == "agy":
            return "agy"
    return normalize_agent_kind(str(eff_cfg.get("default_agent_bridge") or ""))


class BridgeRouter:
    """Multi-Agent Session Bridge registry and per-task router.

    Supports independent per-Agent bridges for a single local user:
      - Built-in `agy` -> `AgySessionBridge` (unless overridden in `cfg["agent_bridges"]["agy"]`)
      - Explicit per-Agent commands in `cfg["agent_bridges"]` (dict: agent_kind -> cmd)
      - Auto-discovered drop-in scripts at `<core_root>/agent_bridges/<agent_kind>.py`
        (e.g. `codex.py`, `claude.py`, `trae.py`, or any custom `<agent>.py`)
      - Legacy fallback `cfg["agent_bridge_cmd"]` / `<core_root>/agent_bridge.py` under `"default"`
    """

    def __init__(
        self,
        cfg: Optional[Dict[str, Any]] = None,
        *,
        ag: Optional[AntigravityRuntime] = None,
        core_root: Optional[Path] = None,
        fixed_bridge: Optional[AgentSessionBridge] = None,
    ):
        self.cfg = cfg or {}
        self.ag = ag
        self.core_root = core_root or PLUGIN_ROOT
        self._fixed_bridge = fixed_bridge
        self._bridges: Dict[str, AgentSessionBridge] = {}
        self._cmd_keys: Dict[str, Tuple[Tuple[str, ...], str]] = {}
        self.refresh()

    def _is_agy_mode(self) -> bool:
        return str(self.cfg.get("coordinator_mode") or "agy").strip().lower() == "agy"

    def _upsert_external(self, name: str, cmd: List[str], script_path: Optional[Path]) -> None:
        key = (tuple(cmd), str(script_path) if script_path else "")
        existing = self._bridges.get(name)
        if isinstance(existing, ExternalCommandSessionBridge) and self._cmd_keys.get(name) == key:
            existing.cfg = self.cfg
            return
        self._bridges[name] = ExternalCommandSessionBridge(cmd, cfg=self.cfg, script_path=script_path)
        self._cmd_keys[name] = key

    def refresh(self, cfg: Optional[Dict[str, Any]] = None) -> None:
        """Hot-discover newly added/updated per-Agent bridges without discarding unchanged caches."""
        if cfg is not None:
            self.cfg = cfg
        if self._fixed_bridge is not None:
            self._bridges = {"default": self._fixed_bridge}
            return

        active_names: set[str] = set()
        raw_map = self.cfg.get("agent_bridges")
        if isinstance(raw_map, dict):
            for raw_agent, raw_cmd in raw_map.items():
                ak = normalize_agent_kind(str(raw_agent))
                if not ak:
                    continue
                cmd_parts, script_p = _parse_bridge_cmd(raw_cmd)
                if cmd_parts:
                    self._upsert_external(ak, cmd_parts, script_p)
                    active_names.add(ak)

        # Auto-discover <core_root>/agent_bridges/<agent>.py
        bridges_dir = self.core_root / "agent_bridges"
        if bridges_dir.is_dir():
            py_exe = _resolve_console_python()
            for fp in sorted(bridges_dir.glob("*.py")):
                stem = fp.stem
                if stem.startswith("_") or stem.startswith("test_") or fp.name.endswith(".example.py"):
                    continue
                ak = normalize_agent_kind(stem)
                if not ak or ak in active_names:
                    continue
                self._upsert_external(ak, [py_exe, str(fp)], fp)
                active_names.add(ak)

        # Built-in AGY driver (strictly in agy mode; standalone mode never touches AGY LS RPC)
        if "agy" not in active_names and self._is_agy_mode():
            if not isinstance(self._bridges.get("agy"), AgySessionBridge):
                self._bridges["agy"] = AgySessionBridge(ag=self.ag, cfg=self.cfg)
            else:
                self._bridges["agy"].cfg = self.cfg  # type: ignore[attr-defined]
            active_names.add("agy")

        # Legacy single-bridge override (`agent_bridge_cmd` or `<core_root>/agent_bridge.py`)
        legacy_cmd, legacy_script = _parse_bridge_cmd(self.cfg.get("agent_bridge_cmd"))
        if legacy_cmd:
            self._upsert_external("default", legacy_cmd, legacy_script)
            active_names.add("default")
        else:
            legacy_file = self.core_root / "agent_bridge.py"
            if legacy_file.is_file():
                self._upsert_external("default", [_resolve_console_python(), str(legacy_file)], legacy_file)
                active_names.add("default")

        # Prune removed bridges
        for stale in list(self._bridges.keys()):
            if stale not in active_names:
                self._bridges.pop(stale, None)
                self._cmd_keys.pop(stale, None)

    def registered_agents(self) -> List[str]:
        return sorted(self._bridges.keys())

    def for_agent(self, agent_kind: str = "") -> AgentSessionBridge:
        if self._fixed_bridge is not None:
            return self._fixed_bridge
        ak = normalize_agent_kind(agent_kind)
        if ak and ak in self._bridges:
            return self._bridges[ak]
        # Explicit legacy override (`agent_bridge_cmd`) takes priority when agent_kind is unspecified or not explicitly configured
        if self.cfg.get("agent_bridge_cmd") and "default" in self._bridges:
            return self._bridges["default"]
        if not ak:
            def_name = normalize_agent_kind(str(self.cfg.get("default_agent_bridge") or ""))
            if def_name and def_name in self._bridges:
                return self._bridges[def_name]
            if self._is_agy_mode() and "agy" in self._bridges:
                return self._bridges["agy"]
            # If only one per-Agent bridge exists, use it
            named = [k for k in self._bridges.keys() if k != "default"]
            if len(named) == 1:
                return self._bridges[named[0]]
            # If multiple per-Agent bridges exist and exactly one has implemented capabilities, prefer it
            capable = [k for k in named if any(self._bridges[k].capabilities().values())]
            if len(capable) == 1:
                return self._bridges[capable[0]]
        if "default" in self._bridges:
            return self._bridges["default"]
        if (not ak) and self._is_agy_mode() and "agy" in self._bridges:
            return self._bridges["agy"]
        target_hint = f"{self.core_root / 'agent_bridges' / f'{ak}.py'}" if ak else f"{self.core_root / 'agent_bridges'}"
        return NullSessionBridge(
            f"No bridge registered for agent={ak or '<unspecified>'} (expected {target_hint}); see AGENT_BRIDGE_CONTRACT.md."
        )

    def for_task(self, task: Optional[Dict[str, Any]]) -> AgentSessionBridge:
        ak = str((task or {}).get("agent_kind") or "").strip()
        return self.for_agent(ak)

    def select_manager_bridge(self, preferred_agent: str = "") -> Tuple[str, Optional[AgentSessionBridge]]:
        """Pick the best bridge supporting BOTH `create_session` and `send_message` for fallback Manager."""
        if self._fixed_bridge is not None:
            if self._fixed_bridge.supports("create_session") and self._fixed_bridge.supports("send_message"):
                return (normalize_agent_kind(preferred_agent) or "default"), self._fixed_bridge
            return "", None

        order: List[str] = []
        for cand in (
            normalize_agent_kind(preferred_agent),
            normalize_agent_kind(str(self.cfg.get("default_agent_bridge") or "")),
            "agy" if self._is_agy_mode() else "",
            "default",
        ):
            if cand and cand in self._bridges and cand not in order:
                order.append(cand)
        for name in sorted(self._bridges.keys()):
            if name not in order:
                order.append(name)

        for name in order:
            br = self._bridges[name]
            if br.supports("create_session") and br.supports("send_message"):
                return name, br
        return "", None

    def any_supports(self, cap: str) -> bool:
        return any(br.supports(cap) for br in self._bridges.values())

    def all_statuses(self, *, force_refresh: bool = False) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for name in sorted(self._bridges.keys()):
            if force_refresh:
                self._bridges[name].describe(force_refresh=True)
            # Hide untouched legacy "default" only if dedicated named per-Agent bridges are present and default has 0 caps
            st = self._bridges[name].status_summary()
            out[name] = st
        if len(out) > 1 and "default" in out and not self.cfg.get("agent_bridge_cmd") and out["default"]["supported_count"] == 0:
            out.pop("default", None)
        return out

    def primary_status(self) -> Dict[str, Any]:
        return self.for_agent("").status_summary()


def build_bridge_router(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    ag: Optional[AntigravityRuntime] = None,
    core_root: Optional[Path] = None,
    fixed_bridge: Optional[AgentSessionBridge] = None,
) -> BridgeRouter:
    return BridgeRouter(cfg=cfg, ag=ag, core_root=core_root, fixed_bridge=fixed_bridge)


def build_session_bridge(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    ag: Optional[AntigravityRuntime] = None,
    core_root: Optional[Path] = None,
    agent_kind: str = "",
) -> AgentSessionBridge:
    """Resolve the active AgentSessionBridge for a specific `agent_kind` (or default)."""
    router = build_bridge_router(cfg=cfg, ag=ag, core_root=core_root)
    return router.for_agent(agent_kind)
