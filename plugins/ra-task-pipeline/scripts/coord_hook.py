#!/usr/bin/env python3
"""Lightweight PreToolUse hard guard for ra-task-pipeline.

Design principles:
  - Fast path (<10 ms): exits with {"decision": "allow"} immediately for ordinary
    non-pipeline conversations when no pipeline lease conflicts exist.
  - Enforces Editor/PIE lease discipline, offline .uasset binary-parsing ban,
    and unleased Editor kill / C++ UBT build prevention for registered pipeline tasks.
  - Fail-open on unexpected errors so a hook glitch can never brick the IDE.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from common import DEFAULT_COORDINATOR_DB, load_plugin_config, python_cli_prefix  # noqa: E402

PURE_PROBE_LEAF_COMPACT = (
    "unrealmcpstatus",
    "unrealdiscover",
    "unrealdescribe",
    "unrealrefreshcapabilities",
    "getcontext",
    "gethealth",
    "ispierunning",
    "getopenassets",
    "isdirty",
    "searchconsolecommands",
    "readme",
)

MUTATING_OR_PIE_LEAF_KEYWORDS = (
    "startpie",
    "stoppie",
    "runjsscenario",
    "runscenario",
    "captureburst",
    "captureframe",
    "resetstate",
    "setclockcontrol",
    "starttrace",
    "armtrace",
    "recordevent",
    "flushtrace",
    "canceljob",
    "waitready",
    "runconsolecommand",
    "execconsolecommand",
    "unrealmcpshutdown",
    "activateplugin",
    "save",
    "edit",
    "create",
    "delete",
    "modify",
    "compile",
    "patch",
    "write",
    "rename",
    "replace",
    "assign",
    "reload",
)

MUTATING_LEAF_PREFIXES = (
    "set",
    "add",
    "remove",
)

OFFLINE_UASSET_PARSE_RE = re.compile(
    r"open\([^)]*\.(?:uasset|umap)[^)]*['\"]rb['\"]"
    r"|(\.uasset|\.umap).{0,180}(struct\.unpack|['\"]rb['\"]|read_bytes|ReadAllBytes|from_bytes|hexdump|decode_uasset)"
    r"|(struct\.unpack|ReadAllBytes|read_bytes|hexdump|decode_uasset).{0,180}(\.uasset|\.umap)"
    r"|decode_uasset\.py",
    re.IGNORECASE | re.DOTALL,
)

EDITOR_KILL_RE = re.compile(
    r"(Stop-Process|taskkill|kill\s+-9|TerminateProcess).{0,140}(UnrealEditor|ZeroEditor)",
    re.IGNORECASE | re.DOTALL,
)

ZERO_UBT_BUILD_RE = re.compile(
    r"(Build\.bat|UnrealBuildTool(\.exe)?).{0,160}ZeroEditor",
    re.IGNORECASE | re.DOTALL,
)

EDITOR_LAUNCH_RE = re.compile(
    r"(Start-ForAIHeadlessMcp\.ps1|UnrealEditor-Win64-DebugGame\.exe|UnrealEditor\.exe)",
    re.IGNORECASE,
)

COMMANDLET_RE = re.compile(
    r"(UnrealEditor[^\s\"']*-Cmd\.exe|-run=[A-Za-z0-9_]+)",
    re.IGNORECASE,
)

SHARED_ASSET_EXTENSIONS = (".uasset", ".umap", ".uproject")
SHARED_PATH_PREFIXES = ("config/", "typing/ue/")


def _normalize_rel_path(raw: str, project_root: str) -> Optional[str]:
    """Return lowercase forward-slash path relative to project_root, or None if outside project_root."""
    s = (raw or "").strip().strip('"').strip("'")
    if not s:
        return None
    s_norm = s.replace("\\", "/")
    root_norm = (project_root or "").replace("\\", "/").rstrip("/")
    if root_norm:
        if s_norm.lower() == root_norm.lower():
            return ""
        if s_norm.lower().startswith((root_norm + "/").lower()):
            return s_norm[len(root_norm) + 1 :].lstrip("/").lower()
        # Absolute path pointing outside project_root (e.g., brain scratch / temp / plugin files)
        if re.match(r"^[a-zA-Z]:/", s_norm) or s_norm.startswith("/"):
            return None
    while s_norm.startswith("./"):
        s_norm = s_norm[2:]
    return s_norm.lstrip("/").lower()


def _is_shared_asset_or_config(rel_path_low: str) -> bool:
    if not rel_path_low:
        return False
    if any(rel_path_low.endswith(ext) for ext in SHARED_ASSET_EXTENSIONS):
        return True
    if any(rel_path_low.startswith(pref) for pref in SHARED_PATH_PREFIXES):
        return True
    return False


def _load_db_snapshot(db_path: Path, conv_id: str) -> Dict[str, Any]:
    empty: Dict[str, Any] = {
        "caller_task": None,
        "active_tasks": [],
        "active_leases": [],
        "lease_queue": [],
        "declared_edit_files": {},
        "active_manager_conv_id": "",
    }
    if not db_path.is_file():
        return empty
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
    conn.row_factory = sqlite3.Row
    try:
        now = time.time()
        leases = [
            dict(r)
            for r in conn.execute(
                "SELECT lease_id, resource_mode, task_id, conv_id, purpose FROM leases WHERE status = 'ACTIVE' AND expires_at >= ?",
                (now,),
            ).fetchall()
        ]
        active_tasks = [
            dict(r)
            for r in conn.execute(
                "SELECT task_id, conv_id, jira_key, phase, status FROM tasks WHERE status = 'ACTIVE' ORDER BY updated_at DESC"
            ).fetchall()
        ]
        lease_queue = [
            dict(r)
            for r in conn.execute(
                "SELECT queue_id, resource_mode, task_id, conv_id FROM lease_queue WHERE status = 'WAITING' ORDER BY queue_id ASC"
            ).fetchall()
        ]
        declared_edit_files: Dict[str, List[str]] = {}
        if active_tasks or leases:
            for r in conn.execute(
                """
                SELECT tf.rel_path, tf.task_id
                FROM task_files tf
                JOIN tasks t ON t.task_id = tf.task_id
                WHERE tf.intent = 'edit' AND t.status != 'CLOSED'
                """
            ).fetchall():
                key = str(r["rel_path"] or "").replace("\\", "/").lstrip("/").lower()
                if key:
                    declared_edit_files.setdefault(key, []).append(str(r["task_id"]))
        mgr_row = conn.execute("SELECT value FROM kv WHERE key = 'active_manager_conv_id' LIMIT 1").fetchone()
        active_mgr = str(mgr_row["value"]).strip() if mgr_row else ""

        caller_task = None
        if conv_id:
            row = conn.execute(
                "SELECT task_id, phase, status FROM tasks WHERE conv_id = ? AND status != 'CLOSED' ORDER BY updated_at DESC LIMIT 1",
                (conv_id,),
            ).fetchone()
            if row:
                caller_task = dict(row)
        return {
            "caller_task": caller_task,
            "active_tasks": active_tasks,
            "active_leases": leases,
            "lease_queue": lease_queue,
            "declared_edit_files": declared_edit_files,
            "active_manager_conv_id": active_mgr,
        }
    finally:
        conn.close()


def _record_external_occupation_event(
    db_path: Path,
    *,
    conv_id: str,
    occupation_kind: str,
    summary: str,
    payload: Dict[str, Any],
    dedup_window_sec: float = 60.0,
) -> Optional[int]:
    """Best-effort insert of unhandled EXTERNAL_AGENT_OCCUPATION event with short dedup window."""
    if not db_path.is_file():
        return None
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=2.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=1500;")
        now = time.time()
        conn.execute("BEGIN IMMEDIATE")
        recent = conn.execute(
            """
            SELECT event_id, payload_json
            FROM events
            WHERE kind = 'EXTERNAL_AGENT_OCCUPATION'
              AND conv_id = ?
              AND created_at >= ?
            ORDER BY event_id DESC
            LIMIT 5
            """,
            (conv_id, now - dedup_window_sec),
        ).fetchall()
        for r in recent:
            try:
                prev = json.loads(r["payload_json"] or "{}")
            except ValueError:
                prev = {}
            if prev.get("occupation_kind") == occupation_kind and prev.get("target") == payload.get("target"):
                conn.execute("COMMIT")
                return int(r["event_id"])
        cur = conn.execute(
            """
            INSERT INTO events(created_at, kind, task_id, conv_id, summary, payload_json, handled)
            VALUES(?, 'EXTERNAL_AGENT_OCCUPATION', '', ?, ?, ?, 0)
            """,
            (now, conv_id, summary, json.dumps(payload, ensure_ascii=False)),
        )
        eid = int(cur.lastrowid)
        conn.execute("COMMIT")
        return eid
    except Exception:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _extract_mcp_target(args: Dict[str, Any]) -> Tuple[str, str]:
    """Return (server_name, effective_capability_or_tool) lowercased."""
    server = str(args.get("ServerName") or args.get("serverName") or "").strip().lower()
    tool_name = str(args.get("ToolName") or args.get("toolName") or "").strip().lower()
    inner = args.get("Arguments") or args.get("arguments") or {}
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except ValueError:
            inner = {}
    cap = ""
    if isinstance(inner, dict):
        cap = str(
            inner.get("capability")
            or inner.get("Capability")
            or inner.get("tool")
            or inner.get("name")
            or ""
        ).strip().lower()
    return server, (cap or tool_name)


def _compact_mcp_leaf(target: str) -> str:
    """Extract normalized method leaf (strip toolset prefix & underscores) for PascalCase/snake_case matching."""
    leaf = (target or "").strip().lower().rsplit(".", 1)[-1]
    return leaf.replace("_", "")


def _is_pure_probe(target: str) -> bool:
    leaf_compact = _compact_mcp_leaf(target)
    if not leaf_compact:
        return False
    return leaf_compact in PURE_PROBE_LEAF_COMPACT


def _is_mutating_or_pie(target: str) -> bool:
    if _is_pure_probe(target):
        return False
    leaf_compact = _compact_mcp_leaf(target)
    if not leaf_compact:
        return False
    if any(leaf_compact.startswith(pref) for pref in MUTATING_LEAF_PREFIXES):
        return True
    return any(k in leaf_compact for k in MUTATING_OR_PIE_LEAF_KEYWORDS)


def _normalize_incoming_payload(payload: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any], bool]:
    """Normalize AGY or Claude Code PreToolUse payload into (conv_id, tool_name, args, is_claude_code)."""
    is_claude_code = bool("tool_name" in payload or "hook_event_name" in payload)
    if not is_claude_code:
        tool_call = payload.get("toolCall") or {}
        tname = str(tool_call.get("name") or "").strip().lower()
        targs = tool_call.get("args") or {}
        if not isinstance(targs, dict):
            targs = {}
        cid = str(payload.get("conversationId") or "").strip()
        return cid, tname, targs, False

    raw_tool = str(payload.get("tool_name") or "").strip()
    raw_low = raw_tool.lower()
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    cid = str(
        payload.get("session_id")
        or payload.get("conversationId")
        or os.environ.get("CLAUDE_SESSION_ID")
        or ""
    ).strip()

    if raw_low == "bash":
        return cid, "run_command", {"CommandLine": str(tool_input.get("command") or "")}, True
    if raw_low in ("edit", "multiedit", "notebookedit"):
        return (
            cid,
            "edit_file",
            {"Path": str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")},
            True,
        )
    if raw_low == "write":
        return cid, "write_file", {"Path": str(tool_input.get("file_path") or "")}, True
    if raw_low.startswith("mcp__"):
        parts = raw_tool.split("__", 2)
        server = parts[1].lower() if len(parts) >= 2 else ""
        t_leaf = parts[2].lower() if len(parts) >= 3 else ""
        return (
            cid,
            "call_mcp_tool",
            {"ServerName": server, "ToolName": t_leaf, "Arguments": tool_input},
            True,
        )
    return cid, raw_low, tool_input, True


def _format_hook_output(result: Dict[str, Any], *, is_claude_code: bool) -> Dict[str, Any]:
    if not is_claude_code:
        return result
    decision = str(result.get("decision") or "allow").lower()
    out: Dict[str, Any] = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny" if decision == "deny" else "allow",
        }
    }
    if result.get("reason"):
        out["hookSpecificOutput"]["permissionDecisionReason"] = str(result["reason"])
    return out


def _is_readonly_inspection_cmd(cmd: str) -> bool:
    """True if command only inspects files/processes/SVN metadata without invoking an Editor binary/script."""
    if re.search(r"(Get-ProjectRAEditorEnvironment|Get-CimInstance|Get-Process|Select-String)", cmd, re.IGNORECASE):
        return True
    has_ro_verb = bool(
        re.search(r"\b(svn\s+(info|status|log|ls|diff)|Test-Path|Get-Item|Get-ChildItem|Get-Content)\b", cmd, re.IGNORECASE)
    )
    has_exec_verb = bool(
        re.search(r"(\.\\\S*Start-ForAIHeadless|&\s*['\"]?[^\s]*UnrealEditor|Start-Process|pwsh|powershell\.exe|Invoke-Expression)", cmd, re.IGNORECASE)
    )
    return has_ro_verb and not has_exec_verb


def evaluate_hook(
    payload: Dict[str, Any],
    *,
    db_path: Optional[Path] = None,
    project_root: Optional[str] = None,
) -> Dict[str, Any]:
    conv_id, tool_name, args, _is_claude_code = _normalize_incoming_payload(payload)

    cfg: Optional[Dict[str, Any]] = None
    if db_path is None or project_root is None:
        cfg = load_plugin_config()
    if db_path is None:
        db_path = Path(str((cfg or {}).get("coordinator_db_path") or DEFAULT_COORDINATOR_DB))
    if project_root is None:
        project_root = str((cfg or {}).get("project_root") or r"C:\Zero")
    coord_mode = str((cfg or {}).get("coordinator_mode") or ("standalone" if _is_claude_code else "agy")).strip().lower()

    snap = _load_db_snapshot(db_path, conv_id)
    caller_task = snap["caller_task"]
    active_tasks = snap["active_tasks"]
    active_leases = snap["active_leases"]
    lease_queue = snap["lease_queue"]
    declared_edit_files = snap["declared_edit_files"]
    active_mgr = snap["active_manager_conv_id"]

    # Active Fallback Manager Agent is always exempt from preemption guards so it can inspect/preempt cleanly
    if conv_id and active_mgr and conv_id == active_mgr:
        return {"decision": "allow"}

    # Fast path for non-pipeline conversations
    if caller_task is None:
        has_active_pipeline = bool(active_tasks or active_leases or lease_queue)
        if not has_active_pipeline:
            return {"decision": "allow"}

        active_task_ids = [str(t["task_id"]) for t in active_tasks]
        other_exclusives = [
            l for l in active_leases
            if l["conv_id"] != conv_id and l["resource_mode"] in ("PIE_EXCLUSIVE", "EXCLUSIVE_SHUTDOWN_BUILD")
        ]
        coord_cli = str(SCRIPT_DIR / "ra_coord.py")

        def _deny_and_escalate(occ_kind: str, target_desc: str, detail_msg: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            ev_payload: Dict[str, Any] = {
                "occupation_kind": occ_kind,
                "tool": tool_name,
                "target": target_desc,
                "active_task_ids": active_task_ids,
                "active_lease_modes": [
                    {"task_id": l["task_id"], "mode": l["resource_mode"], "conv_id": l["conv_id"]}
                    for l in active_leases
                ],
            }
            if extra:
                ev_payload.update(extra)
            _record_external_occupation_event(
                db_path,
                conv_id=conv_id,
                occupation_kind=occ_kind,
                summary=f"Unmanaged session {conv_id[:8] or '?'} attempted {occ_kind} ({target_desc[:120]}) during active pipeline tasks {active_task_ids}",
                payload=ev_payload,
            )
            py_cmd = python_cli_prefix()
            if coord_mode == "standalone":
                coord_tail = (
                    f"已记录并发冲突事件（Standalone 模式无保底大脑自动调度，可运行 `{py_cmd} \"{coord_cli}\" board` 查看占用并在协调后重试）。"
                    f"请先运行 `{py_cmd} \"{coord_cli}\" register --task-id \"<slug>\" --phase VERIFY_AND_EXEC` "
                    f"接入流水线调度（声明拟改文件 / 申请租约排队）。"
                )
            else:
                coord_tail = (
                    f"已自动通知保底调度大脑调研协调。"
                    f"请先运行 `{py_cmd} \"{coord_cli}\" register --task-id \"<slug>\" --phase VERIFY_AND_EXEC` "
                    f"接入流水线调度（声明拟改文件 / 申请租约排队），或等待保底大脑指示后再继续。"
                )
            return {
                "decision": "deny",
                "reason": f"RA Coordinator Guard（托管流水线高优保护）：{detail_msg} {coord_tail}",
            }

        if tool_name in ("call_mcp_tool", "mcp_tool"):
            server, target = _extract_mcp_target(args)
            if server == "ue-mcp" and not _is_pure_probe(target):
                if _is_mutating_or_pie(target):
                    return _deny_and_escalate(
                        "mcp_mutating_or_pie",
                        f"ue-mcp/{target}",
                        f"当前有活跃托管任务 {active_task_ids}，未接入调度的会话禁止直接执行写入/PIE 类 `ue-mcp/{target}`。",
                    )
                if other_exclusives:
                    h = other_exclusives[0]
                    return _deny_and_escalate(
                        "mcp_read_during_exclusive",
                        f"ue-mcp/{target}",
                        f"托管任务 `{h['task_id']}` 正持有 `{h['resource_mode']}` 独占租约，未接入调度的会话暂不可并发调用 `ue-mcp/{target}`。",
                    )
            return {"decision": "allow"}

        if tool_name == "run_command":
            cmd = str(args.get("CommandLine") or "")
            if not cmd or "ra_coord.py" in cmd.lower():
                return {"decision": "allow"}
            is_readonly_probe = _is_readonly_inspection_cmd(cmd)
            if EDITOR_KILL_RE.search(cmd):
                return _deny_and_escalate(
                    "editor_kill",
                    cmd[:180],
                    f"当前有活跃托管任务 {active_task_ids}，未接入调度的会话禁止强关 UnrealEditor。",
                )
            if ZERO_UBT_BUILD_RE.search(cmd):
                return _deny_and_escalate(
                    "ubt_build",
                    cmd[:180],
                    f"当前有活跃托管任务 {active_task_ids}，未接入调度的会话禁止并发执行 ZeroEditor C++ 构建。",
                )
            if not is_readonly_probe and COMMANDLET_RE.search(cmd):
                return _deny_and_escalate(
                    "commandlet",
                    cmd[:180],
                    f"当前有活跃托管任务 {active_task_ids}，未接入调度的会话禁止并发运行写入型 UE Commandlet。",
                )
            if not is_readonly_probe and EDITOR_LAUNCH_RE.search(cmd):
                return _deny_and_escalate(
                    "editor_launch",
                    cmd[:180],
                    f"当前有活跃托管任务 {active_task_ids}，未接入调度的会话禁止直接启动 UnrealEditor。",
                )
            return {"decision": "allow"}

        if tool_name in ("edit_file", "write_file"):
            raw_path = str(args.get("Path") or args.get("path") or "").strip()
            rel_low = _normalize_rel_path(raw_path, project_root)
            if not rel_low:
                return {"decision": "allow"}
            overlapping = sorted(set(declared_edit_files.get(rel_low) or []))
            if overlapping:
                return _deny_and_escalate(
                    "file_overlap",
                    rel_low,
                    f"目标文件 `{rel_low}` 与托管任务 {overlapping} 已声明的修改范围重叠。",
                    extra={"overlapping_tasks": overlapping},
                )
            if _is_shared_asset_or_config(rel_low):
                return _deny_and_escalate(
                    "shared_asset_write",
                    rel_low,
                    f"当前有活跃托管任务 {active_task_ids}，目标 `{rel_low}` 属于共享 UE 资产或核心配置/类型声明。",
                )
            return {"decision": "allow"}

        return {"decision": "allow"}

    # Registered active pipeline task guards
    task_id = caller_task["task_id"]
    own_lease = next((l for l in active_leases if l["conv_id"] == conv_id), None)
    own_mode = own_lease["resource_mode"] if own_lease else ""
    other_exclusives = [
        l for l in active_leases
        if l["conv_id"] != conv_id and l["resource_mode"] in ("PIE_EXCLUSIVE", "EXCLUSIVE_SHUTDOWN_BUILD")
    ]

    if tool_name in ("call_mcp_tool", "mcp_tool"):
        server, target = _extract_mcp_target(args)
        if server != "ue-mcp":
            return {"decision": "allow"}
        if _is_pure_probe(target):
            return {"decision": "allow"}
        if _is_mutating_or_pie(target):
            if own_mode not in ("PIE_EXCLUSIVE", "EXCLUSIVE_SHUTDOWN_BUILD"):
                return {
                    "decision": "deny",
                    "reason": (
                        f"RA Coordinator Guard: 执行 PIE/写入类 ue-mcp (`{target}`) 前必须持有 `PIE_EXCLUSIVE` 租约。"
                        f"请先运行 `{python_cli_prefix()} $COORD acquire --task-id \"{task_id}\" --mode PIE_EXCLUSIVE --purpose \"{target}\"`。"
                    ),
                }
            return {"decision": "allow"}
        # Read-only ue-mcp inspect call
        if other_exclusives:
            h = other_exclusives[0]
            return {
                "decision": "deny",
                "reason": (
                    f"RA Coordinator Guard: 任务 `{h['task_id']}` 正持有 `{h['resource_mode']}` 独占租约，"
                    f"暂不可并发调用 `ue-mcp/{target}`。请先运行 "
                    f"`{python_cli_prefix()} $COORD acquire --task-id \"{task_id}\" --mode READ_ONLY_MCP --purpose \"{target}\"` 排队等待。"
                ),
            }
        return {"decision": "allow"}

    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        if not cmd:
            return {"decision": "allow"}

        # 1. Ban offline .uasset/.umap binary decoding scripts
        if OFFLINE_UASSET_PARSE_RE.search(cmd):
            return {
                "decision": "deny",
                "reason": (
                    "RA Coordinator Guard: 禁止离线二进制反解 `.uasset`/`.umap`！"
                    "请改用 `ra_coord.py acquire --mode READ_ONLY_MCP` 排队通过在线 `ue-mcp` 查询资产/蓝图，"
                    "或把已掌握的源码结论写入 `report.md` 后等待唤醒。"
                ),
            }

        # 2. Require EXCLUSIVE_SHUTDOWN_BUILD before killing UnrealEditor or running ZeroEditor C++ build
        if EDITOR_KILL_RE.search(cmd) or ZERO_UBT_BUILD_RE.search(cmd):
            if own_mode != "EXCLUSIVE_SHUTDOWN_BUILD":
                return {
                    "decision": "deny",
                    "reason": (
                        "RA Coordinator Guard: 关闭 UnrealEditor 或执行 ZeroEditor C++ 构建前必须持有 "
                        "`EXCLUSIVE_SHUTDOWN_BUILD` 租约（自动核验无用户交互式编辑器）。请先运行 "
                        f"`{python_cli_prefix()} $COORD acquire --task-id \"{task_id}\" --mode EXCLUSIVE_SHUTDOWN_BUILD --purpose \"build/restart\"`。"
                    ),
                }

        # 3. Require PIE_EXCLUSIVE or EXCLUSIVE_SHUTDOWN_BUILD before launching an Editor process
        if EDITOR_LAUNCH_RE.search(cmd) and not _is_readonly_inspection_cmd(cmd):
            if own_mode not in ("PIE_EXCLUSIVE", "EXCLUSIVE_SHUTDOWN_BUILD"):
                return {
                    "decision": "deny",
                    "reason": (
                        "RA Coordinator Guard: 启动 UnrealEditor 前必须持有 `PIE_EXCLUSIVE` 或 `EXCLUSIVE_SHUTDOWN_BUILD` 租约，"
                        "并在启动后立即调用 `ra_coord.py editor-register --pid <PID> --origin agent_rhi_pool` 登记。"
                    ),
                }

    return {"decision": "allow"}


def main() -> int:
    is_claude_code = False
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        is_claude_code = bool("tool_name" in payload or "hook_event_name" in payload)
        result = evaluate_hook(payload)
        sys.stdout.write(json.dumps(_format_hook_output(result, is_claude_code=is_claude_code), ensure_ascii=False))
        sys.stdout.flush()
    except Exception:
        # Fail-open so a hook bug can never brick the IDE
        fallback = _format_hook_output({"decision": "allow"}, is_claude_code=is_claude_code)
        sys.stdout.write(json.dumps(fallback, ensure_ascii=False))
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
