#!/usr/bin/env python3
"""Deterministic CLI for Agent sessions interacting with the RA Task Coordinator.

Operates directly on the shared SQLite WAL database (`coordinator.sqlite`) so
leasing, file-scope observability, and conflict detection work atomically even
during Sidecar restarts. When the Sidecar daemon is running, it handles wakeup
of queued waiters, watchdog supervision, and lazy-wake/auto-retire Manager Agent.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
COORDINATOR_DIR = PLUGIN_ROOT / "sidecars" / "coordinator"
for p in (SCRIPT_DIR, COORDINATOR_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from agent_bridge import (  # noqa: E402
    BRIDGE_CAPABILITY_KEYS,
    AgentBridgeError,
    AgentSessionBridge,
    build_bridge_router,
    detect_agent_kind,
    normalize_agent_kind,
)
from ag_runtime import (  # noqa: E402
    AntigravityError,
    AntigravityRuntime,
    cleanup_idle_agent_editors,
    inspect_unmanaged_occupants,
    send_feishu_alert,
    terminate_agent_editor,
)
from common import DEFAULT_COORDINATOR_DB, configure_utf8_stdio, load_plugin_config  # noqa: E402
from store import (  # noqa: E402
    ANOMALY_EVENT_KINDS,
    LEASE_EVENT_KINDS,
    CoordinatorStore,
    RESOURCE_MODES,
)


_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _resolve_store(args: argparse.Namespace, cfg: Dict[str, Any]) -> CoordinatorStore:
    db_override = getattr(args, "db", "") or ""
    db_path = Path(db_override or cfg.get("coordinator_db_path") or DEFAULT_COORDINATOR_DB)
    return CoordinatorStore(db_path)


def _resolve_conv_id(args: argparse.Namespace) -> str:
    for raw in (
        getattr(args, "conv_id", ""),
        os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""),
        os.environ.get("CODEX_THREAD_ID", ""),
        os.environ.get("CLAUDE_SESSION_ID", ""),
        os.environ.get("CODEX_SESSION_ID", ""),
        os.environ.get("RA_SESSION_ID", ""),
    ):
        s = str(raw or "").strip()
        if s:
            return s
    return ""


def _current_codex_pipe_hash() -> str:
    pipe_val = os.environ.get("CODEX_APP_TOOLS_PIPE_PATH", "").strip()
    if not pipe_val:
        return ""
    return hashlib.sha256(pipe_val.encode("utf-8")).hexdigest()[:16]


def _maybe_autostart_standalone_daemon(
    store: CoordinatorStore,
    cfg: Dict[str, Any],
    args: argparse.Namespace,
) -> bool:
    """In standalone mode, lazily launch (or refresh desktop pipe env of) the background coordinator."""
    if str(cfg.get("coordinator_mode") or "agy").strip().lower() != "standalone":
        return False
    if not bool(cfg.get("standalone_daemon_autostart", True)):
        return False
    if os.environ.get("RA_DISABLE_DAEMON_AUTOSTART", "").strip() in ("1", "true", "yes"):
        return False
    # Never auto-spawn a daemon when tests or callers pass an ad-hoc --db path
    if getattr(args, "db", ""):
        return False
    daemon_main = COORDINATOR_DIR / "main.py"
    if not daemon_main.is_file():
        return False
    try:
        board = store.get_board(include_closed=False)
        d = board.get("daemon") or {}
        cur_pid = int(d.get("pid") or 0)
        cur_alive = bool(d.get("alive")) and _pid_is_alive(cur_pid)
        cur_pipe_hash = _current_codex_pipe_hash()
        stored_pipe_hash = store.get_kv("daemon_codex_pipe_hash", "")
        if cur_alive:
            # If invoked from a live Codex Desktop session whose MCP pipe differs from the running daemon's
            # (e.g. daemon started from install_gui.bat or prior Codex Desktop instance), recycle cleanly so
            # the standalone daemon inherits live Desktop MCP context for full 6/6 bridge capabilities.
            if not cur_pipe_hash or cur_pipe_hash == stored_pipe_hash:
                return False
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(cur_pid), "/F"],
                        capture_output=True,
                        timeout=10,
                        creationflags=_CREATE_NO_WINDOW,
                    )
                else:
                    os.kill(cur_pid, signal.SIGTERM)
                store.set_kv("daemon_heartbeat_at", "0")
            except Exception:
                return False
        cmd = [sys.executable, str(daemon_main), "--mode", "standalone"]
        if getattr(args, "config", ""):
            cmd.extend(["--config", str(args.config)])
        popen_kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
        else:
            popen_kwargs["start_new_session"] = True
        subprocess.Popen(cmd, **popen_kwargs)
        return True
    except Exception:
        return False


def _bridge_hint_path(agent_kind: str) -> Path:
    ak = normalize_agent_kind(agent_kind)
    if ak and ak not in ("agy", "default"):
        return PLUGIN_ROOT / "agent_bridges" / f"{ak}.py"
    return PLUGIN_ROOT / "agent_bridges" / "<agent>.py"


def cmd_register(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    cid = _resolve_conv_id(args)
    if not cid and str(cfg.get("coordinator_mode") or "agy").strip().lower() == "standalone":
        cid = f"standalone:{args.task_id}"
    if not cid:
        raise ValueError("Missing conversation_id (pass --conv-id or set ANTIGRAVITY_CONVERSATION_ID / CLAUDE_SESSION_ID / CODEX_SESSION_ID / RA_SESSION_ID).")
    agent_kind = detect_agent_kind(getattr(args, "agent", ""), cfg)
    router = build_bridge_router(cfg, ag=AntigravityRuntime(), core_root=PLUGIN_ROOT)
    bridge = router.for_agent(agent_kind)
    init_offset: Optional[int] = None
    if bridge.driver_name != "agy" and bridge.supports("read_transcript_delta"):
        init_offset = bridge.current_transcript_end_offset(cid)
    res = store.register_task(
        task_id=args.task_id,
        conv_id=cid,
        jira_key=args.jira or "",
        task_type=args.type or "bug",
        task_dir=args.task_dir or "",
        title=args.title or "",
        summary=args.summary or "",
        phase=args.phase or "INTAKE",
        takeover=bool(args.takeover),
        initial_transcript_offset=init_offset,
        agent_kind=agent_kind,
    )
    if res.get("ok") and _maybe_autostart_standalone_daemon(store, cfg, args):
        res["standalone_daemon_autostarted"] = True
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 3


def cmd_heartbeat(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    res = store.heartbeat(
        task_id=args.task_id or "",
        conv_id=_resolve_conv_id(args),
        summary=args.summary or "",
        note=args.note or "",
        phase=args.phase or "",
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_set_phase(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    res = store.update_task_phase(
        task_id=args.task_id,
        phase=args.phase,
        summary=args.summary or "",
        note=args.note or "",
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_declare_files(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    files: List[str] = list(args.file or [])
    if args.files_csv:
        files.extend([s.strip() for s in args.files_csv.split(",") if s.strip()])
    res = store.declare_files(
        task_id=args.task_id,
        files=files,
        intent=args.intent,
        note=args.note or "",
        replace=bool(args.replace),
        project_root=str(cfg.get("project_root") or r"C:\Zero"),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if not res.get("ok"):
        return 1
    # Return exit code 4 when edit overlap conflicts are detected (still ok=True, caller sees conflicts)
    return 4 if res.get("conflicts") else 0


def cmd_acquire(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    cid = _resolve_conv_id(args)
    if not cid and str(cfg.get("coordinator_mode") or "agy").strip().lower() == "standalone":
        cid = f"standalone:{args.task_id}"
    if not cid:
        raise ValueError("Missing conversation_id (pass --conv-id or set ANTIGRAVITY_CONVERSATION_ID / CLAUDE_SESSION_ID / RA_SESSION_ID).")
    ttl = int(args.ttl_sec or cfg.get("lease_ttl_sec") or 1800)
    res = store.acquire_lease(
        task_id=args.task_id,
        conv_id=cid,
        resource_mode=args.mode,
        purpose=args.purpose or "",
        ttl_sec=ttl,
        enqueue_if_busy=not bool(args.no_queue),
        allow_user_editor_shutdown=bool(args.allow_user_editor_shutdown),
        allow_external_editor_preempt=bool(getattr(args, "allow_external_editor_preempt", False)),
    )
    if _maybe_autostart_standalone_daemon(store, cfg, args):
        res["standalone_daemon_autostarted"] = True
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if res.get("ok"):
        return 0
    if res.get("status") in ("BLOCKED_USER_EDITOR", "BLOCKED_EXTERNAL_EDITOR"):
        return 5
    return 2  # QUEUED or BUSY


def cmd_renew(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    ttl = int(args.ttl_sec or cfg.get("lease_ttl_sec") or 1800)
    res = store.renew_lease(lease_id=args.lease_id or "", conv_id=_resolve_conv_id(args), ttl_sec=ttl)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_release(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    res = store.release_lease(
        lease_id=args.lease_id or "",
        conv_id=_resolve_conv_id(args) if not (args.lease_id or args.task_id) else (args.conv_id or ""),
        task_id=args.task_id or "",
        note=args.note or "",
        status="REVOKED" if args.revoke else "RELEASED",
    )
    # Note: Sidecar daemon will promote & wake next waiter on its next tick;
    # if --promote-now is passed (e.g. by Manager Agent), promote immediately too.
    if args.promote_now:
        promoted = store.promote_waiters(
            ttl_sec=int(cfg.get("lease_ttl_sec") or 1800),
            max_skips=int(cfg.get("warm_editor_max_skips") or 3),
        )
        res["promoted"] = promoted
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_editor_register(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    res = store.register_editor(
        pid=int(args.pid),
        origin=args.origin,
        task_id=args.task_id or "",
        conv_id=_resolve_conv_id(args),
        is_headless=(args.origin == "agent_headless"),
        is_interactive=(args.origin != "agent_headless"),
        command_line=args.command_line or "",
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_escalate(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    cid = _resolve_conv_id(args)
    eid = store.record_event(
        "MANUAL_ESCALATION",
        args.reason,
        task_id=args.task_id or "",
        conv_id=cid,
        payload={"detail": args.detail or ""},
        handled=0,
    )
    print(
        json.dumps(
            {
                "ok": True,
                "event_id": eid,
                "status": "ESCALATED_TO_MANAGER",
                "hint": "Sidecar daemon will lazy-wake (or notify) the fallback Manager Agent on its next tick.",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_inspect_occupant(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    ag = AntigravityRuntime()
    project_root = str(cfg.get("project_root") or r"C:\Zero")
    project_id = str(cfg.get("zero_project_id") or os.environ.get("ANTIGRAVITY_PROJECT_ID", "")).strip()
    res = inspect_unmanaged_occupants(
        project_root,
        ag=ag,
        store=store,
        project_id=project_id,
        target_pid=int(args.pid) if getattr(args, "pid", None) else None,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_message(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    target_cid = str(args.conv_id or "").strip()
    task_id = str(getattr(args, "task_id", "") or "").strip()
    agent_kind = (
        normalize_agent_kind(getattr(args, "agent", ""))
        or store.resolve_agent_kind(task_id=task_id, conv_id=target_cid)
        or detect_agent_kind("", cfg)
    )
    router = build_bridge_router(cfg, ag=AntigravityRuntime(), core_root=PLUGIN_ROOT)
    bridge = router.for_agent(agent_kind)
    if not bridge.supports("send_message"):
        print(
            json.dumps(
                {
                    "ok": True,
                    "status": "not_supported",
                    "agent_kind": agent_kind,
                    "driver": bridge.driver_name,
                    "reason": (
                        f"Agent Session Bridge for `{agent_kind or 'default'}` does not yet implement `send_message`. "
                        f"Implement `handle_send_message` in `{_bridge_hint_path(agent_kind)}` per AGENT_BRIDGE_CONTRACT.md to enable cross-session directives."
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    text = str(args.text or "").strip()
    if not target_cid or not text:
        raise ValueError("Both --conv-id and --text are required.")
    steer = (not bool(getattr(args, "no_steer", False))) and bridge.live_steer()
    send_res = bridge.send_message(target_cid, text, steer=steer)
    eid = store.record_event(
        "MANAGER_DIRECTIVE",
        f"Sent manager directive to conv {target_cid[:8]}: {text[:140]}",
        task_id=task_id,
        conv_id=target_cid,
        payload={"steer": steer, "text": text[:1000], "driver": bridge.driver_name, "agent_kind": agent_kind},
        handled=1,
    )
    print(
        json.dumps(
            {
                "ok": True,
                "event_id": eid,
                "conv_id": target_cid,
                "agent_kind": agent_kind,
                "driver": bridge.driver_name,
                "steer": steer,
                "result": send_res,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_preempt_editor(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    pid = int(args.pid)
    reason = str(args.reason or "Preempted for higher-priority managed pipeline task").strip()
    owner_type = str(getattr(args, "owner_type", "human_interactive") or "human_interactive")
    task_id = str(getattr(args, "task_id", "") or "")

    kill_res = terminate_agent_editor(pid)
    if not kill_res.get("ok"):
        print(json.dumps({"ok": False, "pid": pid, "kill": kill_res}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    store.mark_editor_preempted(
        pid,
        task_id=task_id,
        conv_id=_resolve_conv_id(args),
        reason=reason,
        owner_type=owner_type,
    )

    promoted: List[Dict[str, Any]] = []
    if getattr(args, "promote_now", False):
        promoted = store.promote_waiters(
            ttl_sec=int(cfg.get("lease_ttl_sec") or 1800),
            max_skips=int(cfg.get("warm_editor_max_skips") or 3),
        )
        if promoted:
            router = build_bridge_router(cfg, ag=AntigravityRuntime(), core_root=PLUGIN_ROOT)
            for grant in promoted:
                ak = store.resolve_agent_kind(task_id=str(grant.get("task_id") or ""), conv_id=str(grant.get("conv_id") or ""))
                bridge = router.for_agent(ak)
                if not bridge.supports("send_message"):
                    continue
                try:
                    bridge.send_message(
                        grant["conv_id"],
                        f"[RA Manager] 已清理占用编辑器 PID {pid} 并为你授予 `{grant['resource_mode']}` 租约 (`{grant['lease_id']}`, 任务 `{grant['task_id']}`)。请立即继续执行。",
                        steer=bridge.live_steer(),
                    )
                except Exception:
                    pass

    feishu_ok: Optional[bool] = None
    if getattr(args, "notify_feishu", False):
        title = str(getattr(args, "feishu_title", "") or f"已优先解除编辑器占用 (PID {pid})")
        body = (
            f"为保障高优托管流水线任务推进，保底调度大脑已先行解除外部编辑器占用：\n"
            f"- **已关闭进程**：PID `{pid}`（归属判定：`{owner_type}`，状态：`{kill_res.get('status')}`）\n"
            f"- **原因**：{reason}\n"
            + (f"- **接管任务**：`{task_id}`\n" if task_id else "")
            + (f"- **已自动放行排队租约**：{', '.join(p['task_id'] for p in promoted)}\n" if promoted else "")
        )
        feishu_ok = send_feishu_alert(
            level="STATUS",
            title=title,
            body=body,
            dedup_key=f"coord:preempt:{pid}:{int(datetime.datetime.now().timestamp())}",
            conv_id=_resolve_conv_id(args),
            skip_if_watched=False,
        )

    print(
        json.dumps(
            {
                "ok": True,
                "pid": pid,
                "kill": kill_res,
                "owner_type": owner_type,
                "promoted": promoted,
                "feishu_notified": feishu_ok,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_unregister(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    res = store.unregister_task(task_id=args.task_id, final_phase=args.final_phase or "CLOSED")
    if res.get("ok") and not getattr(args, "keep_editor", False):
        res["editor_cleanup"] = cleanup_idle_agent_editors(
            store,
            owner_task_id=args.task_id,
            reason="unregister",
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_archive_session(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    cid = _resolve_conv_id(args)
    task_id = str(getattr(args, "task_id", "") or "").strip()
    agent_kind = (
        normalize_agent_kind(getattr(args, "agent", ""))
        or (store.resolve_agent_kind(task_id=task_id, conv_id=cid) if (task_id or cid) else "")
        or detect_agent_kind("", cfg)
    )
    router = build_bridge_router(cfg, ag=AntigravityRuntime(), core_root=PLUGIN_ROOT)
    bridge = router.for_agent(agent_kind)
    is_agy_target = (
        agent_kind == "agy"
        or (
            (not agent_kind)
            and str(cfg.get("coordinator_mode") or "agy").strip().lower() == "agy"
            and bridge.driver_name == "agy"
        )
    )
    # In AGY mode, the Sidecar daemon holds LS env even if this CLI shell doesn't;
    # for non-AGY external bridges, check the target Agent bridge's live `archive_session` capability.
    if (not is_agy_target) and (not bridge.supports("archive_session")):
        print(
            json.dumps(
                {
                    "ok": True,
                    "status": "not_supported",
                    "agent_kind": agent_kind,
                    "driver": bridge.driver_name,
                    "reason": (
                        f"Agent Session Bridge for `{agent_kind or 'default'}` does not yet implement `archive_session`. "
                        f"Implement `handle_archive_session` in `{_bridge_hint_path(agent_kind)}` per AGENT_BRIDGE_CONTRACT.md to enable automated session archiving."
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not cid:
        raise ValueError("Missing conversation_id (pass --conv-id or set ANTIGRAVITY_CONVERSATION_ID / CLAUDE_SESSION_ID / CODEX_SESSION_ID / RA_SESSION_ID).")
    reason = str(getattr(args, "reason", "") or "user confirmed session archive").strip()
    archive_now = bool(getattr(args, "now", False))

    gate = store.check_session_archivable(cid)
    if not gate.get("ok"):
        print(
            json.dumps(
                {
                    "ok": False,
                    "status": "BLOCKED_UNBOUND",
                    "conv_id": cid,
                    "errors": gate.get("errors") or [],
                    "blocking_tasks": gate.get("blocking_tasks") or [],
                    "blocking_leases": gate.get("blocking_leases") or [],
                    "blocking_queue": gate.get("blocking_queue") or [],
                    "hint": "请先完成任务解绑（CLOSEOUT_DONE / TASK_ABORTED / unregister）并释放全部租约后再归档会话。",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 3

    board = store.get_board(include_closed=False)
    daemon_alive = bool((board.get("daemon") or {}).get("alive"))
    self_cid = (
        os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
        or os.environ.get("CODEX_THREAD_ID", "")
        or os.environ.get("CLAUDE_SESSION_ID", "")
        or os.environ.get("CODEX_SESSION_ID", "")
        or os.environ.get("RA_SESSION_ID", "")
    ).strip()

    if archive_now:
        if not bridge.supports("archive_session"):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "mode": "now",
                        "conv_id": cid,
                        "driver": bridge.driver_name,
                        "error": "Active runtime bridge cannot execute direct archive in this shell (missing LS env or bridge capability).",
                        "hint": "若需空闲后由后台守护进程自动归档，去掉 `--now` 重试；非 AGY 环境请先在 agent_bridge.py 实现 `archive_session`。",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                file=sys.stderr,
            )
            return 1
        try:
            res = bridge.archive_session(cid, reason=reason)
            if not res.get("ok"):
                raise AgentBridgeError(str(res.get("error") or "archive_session failed"))
            store.mark_session_archive_result(
                conv_id=cid,
                status="ARCHIVED",
                task_id=task_id,
                reason=reason,
                via="cli_now",
            )
            payload: Dict[str, Any] = {
                "ok": True,
                "mode": "now",
                "status": "ARCHIVED",
                "agent_kind": agent_kind,
                "driver": bridge.driver_name,
                "conv_id": cid,
                "task_id": task_id,
                "reason": reason,
                "reversible": True,
            }
            if self_cid and cid == self_cid:
                payload["warning"] = "已直接归档当前运行中会话；日常建议使用默认空闲后归档模式以避免吞掉最后一条回复。"
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        except (AgentBridgeError, AntigravityError) as ex:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "mode": "now",
                        "conv_id": cid,
                        "error": str(ex),
                        "hint": "若命令沙箱拦截了本地接口，请改用默认模式（去掉 `--now` 由后台守护进程执行）或放行沙箱后重试。",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                file=sys.stderr,
            )
            return 1

    # Default --after-idle mode: enqueue in SQLite for Coordinator daemon to execute once session settles to IDLE
    req_res = store.request_session_archive(conv_id=cid, task_id=task_id, reason=reason, agent_kind=agent_kind)
    if not req_res.get("ok"):
        print(json.dumps(req_res, ensure_ascii=False, indent=2))
        return 3

    if daemon_alive:
        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": "after_idle",
                    "status": "PENDING_IDLE",
                    "agent_kind": agent_kind,
                    "driver": bridge.driver_name,
                    "conv_id": cid,
                    "task_id": task_id,
                    "reason": reason,
                    "daemon_alive": True,
                    "reversible": True,
                    "hint": "已登记空闲后自动归档。请输出最终收尾结语并立即结束本轮进入 IDLE；协调器守护进程将在数秒内通过 Agent Session Bridge 自动完成归档。",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    # Daemon offline fallback: attempt direct archive immediately if bridge supports it here
    fallback_error = ""
    if bridge.supports("archive_session"):
        try:
            res = bridge.archive_session(cid, reason=reason)
            if not res.get("ok"):
                raise AgentBridgeError(str(res.get("error") or "archive_session failed"))
            store.mark_session_archive_result(
                conv_id=cid,
                status="ARCHIVED",
                task_id=task_id,
                reason=reason,
                via="cli_offline_fallback",
            )
            print(
                json.dumps(
                    {
                        "ok": True,
                        "mode": "offline_fallback_now",
                        "status": "ARCHIVED",
                        "agent_kind": agent_kind,
                        "driver": bridge.driver_name,
                        "conv_id": cid,
                        "task_id": task_id,
                        "reason": reason,
                        "daemon_alive": False,
                        "reversible": True,
                        "hint": "Coordinator 守护进程当前未在线，已直接通过 Agent Session Bridge 完成归档。",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        except (AgentBridgeError, AntigravityError) as ex:
            fallback_error = str(ex)

    print(
        json.dumps(
            {
                "ok": True,
                "mode": "after_idle",
                "status": "PENDING_IDLE_DAEMON_OFFLINE",
                "agent_kind": agent_kind,
                "driver": bridge.driver_name,
                "conv_id": cid,
                "task_id": task_id,
                "reason": reason,
                "daemon_alive": False,
                "fallback_error": fallback_error,
                "hint": "已写入待归档队列，但协调器守护进程当前离线且直连回退未成功；启动守护进程后会自动归档，或可在放行沙箱后重试 `--now`。",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _fmt_event_ts(ts_val: Any) -> str:
    try:
        return datetime.datetime.fromtimestamp(float(ts_val)).strftime("%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return "-"


def cmd_board(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    board = store.get_board(include_closed=bool(args.include_closed))
    ev_arg = args.events
    cat_limit = int(ev_arg) if ev_arg is not None else (8 if args.json else 6)
    lease_events = (
        store.recent_events(limit=cat_limit, kinds=list(LEASE_EVENT_KINDS))
        if cat_limit > 0
        else []
    )
    anomaly_events = (
        store.recent_events(limit=cat_limit, kinds=list(ANOMALY_EVENT_KINDS))
        if cat_limit > 0
        else []
    )
    if ev_arg is not None and int(ev_arg) > 0:
        board["recent_events"] = store.recent_events(limit=int(ev_arg))
    if cat_limit > 0:
        board["recent_lease_events"] = lease_events
        board["recent_anomaly_events"] = anomaly_events
    if args.json:
        print(json.dumps(board, ensure_ascii=False, indent=2))
        return 0

    d = board["daemon"]
    m = board["manager"]
    m_agent = f"/{m['agent_kind']}" if m.get("agent_kind") else ""
    print(
        f"RA Coordinator Board | daemon={'ALIVE' if d['alive'] else 'OFFLINE'} "
        f"(pid={d['pid']}, hb_age={d['last_heartbeat_age_sec']}s) | "
        f"manager={(m['active_conv_id'][:8] + m_agent) if m['active_conv_id'] else 'IDLE/NONE'}"
    )
    print(f"Editors ({len(board['editors'])}):")
    for e in board["editors"]:
        print(f"  - PID {e['pid']} | {e['origin']} | by={e.get('launched_by_task_id') or '-'}")
    print(f"Active Leases ({len(board['active_leases'])}):")
    for l in board["active_leases"]:
        print(f"  - {l['lease_id']} | {l['resource_mode']} | task={l['task_id']} conv={l['conv_id'][:8]} | {l['purpose']}")
    print(f"Lease Queue ({len(board['lease_queue'])}):")
    for q in board["lease_queue"]:
        print(f"  - #{q['queue_id']} | {q['resource_mode']} | task={q['task_id']} conv={q['conv_id'][:8]} skips={q['skip_count']} | {q['purpose']}")
    print(f"Tasks ({len(board['tasks'])}):")
    for t in board["tasks"]:
        edit_files = [f["rel_path"] for f in t.get("files") or [] if f["intent"] == "edit"]
        f_brief = f" edit={len(edit_files)}({', '.join(edit_files[:3])}{'...' if len(edit_files) > 3 else ''})" if edit_files else ""
        ag_tag = f" agent={t['agent_kind']}" if t.get("agent_kind") else ""
        print(
            f"  - [{t['status']:12s}] {t['phase']:19s} | {t['task_id']} ({t.get('jira_key') or '-'}) "
            f"conv={str(t.get('conv_id') or '')[:8]}{ag_tag}{f_brief}"
        )
        if t.get("summary"):
            print(f"    summary: {t['summary']}")
    if board["file_overlaps"]:
        print("FILE OVERLAP CONFLICTS:")
        for ov in board["file_overlaps"]:
            print(f"  ! {ov['rel_path']} -> {', '.join(ov['task_ids'])}")
    if board.get("pending_archives"):
        print(f"Pending Session Archives ({len(board['pending_archives'])}):")
        for pa in board["pending_archives"]:
            print(f"  - conv={str(pa.get('conv_id') or '')[:8]} | task={pa.get('task_id') or '-'} | {pa.get('reason') or ''}")
    if cat_limit > 0:
        print(f"Recent Lease Transitions ({len(lease_events)}):")
        for ev in lease_events:
            print(
                f"  - #{ev['event_id']} {_fmt_event_ts(ev.get('created_at'))} | "
                f"{ev['kind']:13s} | {ev.get('task_id') or '-'} | {ev.get('summary') or ''}"
            )
        print(f"Recent Anomalies & Manager Events ({len(anomaly_events)}):")
        if anomaly_events:
            for ev in anomaly_events:
                print(
                    f"  - #{ev['event_id']} {_fmt_event_ts(ev.get('created_at'))} | "
                    f"{ev['kind']:24s} | {ev.get('task_id') or '-'} | {ev.get('summary') or ''}"
                )
        else:
            print("  (none)")
    return 0


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                creationflags=_CREATE_NO_WINDOW,
            )
            return f'"{pid}"' in (r.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def cmd_daemon(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    store = _resolve_store(args, cfg)
    action = str(args.action or "status").lower()
    daemon_main = COORDINATOR_DIR / "main.py"
    board = store.get_board(include_closed=False)
    d = board.get("daemon") or {}
    cur_pid = int(d.get("pid") or 0)
    cur_alive = bool(d.get("alive")) and _pid_is_alive(cur_pid)
    cur_mode = store.get_kv("daemon_mode", str(cfg.get("coordinator_mode") or "agy"))

    if action == "status":
        print(
            json.dumps(
                {
                    "ok": True,
                    "alive": cur_alive,
                    "pid": cur_pid if cur_alive else 0,
                    "mode": cur_mode,
                    "last_heartbeat_age_sec": d.get("last_heartbeat_age_sec"),
                    "db_path": str(store.db_path),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if action == "stop":
        if not cur_pid or not _pid_is_alive(cur_pid):
            print(json.dumps({"ok": True, "stopped": False, "reason": "daemon not running"}, ensure_ascii=False, indent=2))
            return 0
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(cur_pid), "/F"],
                    capture_output=True,
                    timeout=10,
                    creationflags=_CREATE_NO_WINDOW,
                )
            else:
                os.kill(cur_pid, signal.SIGTERM)
        except Exception as ex:
            print(json.dumps({"ok": False, "error": str(ex), "pid": cur_pid}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        store.set_kv("daemon_heartbeat_at", "0")
        print(json.dumps({"ok": True, "stopped": True, "pid": cur_pid}, ensure_ascii=False, indent=2))
        return 0

    if action == "start":
        if cur_alive:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "started": False,
                        "already_running": True,
                        "pid": cur_pid,
                        "mode": cur_mode,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        mode = str(getattr(args, "mode", "") or "standalone").strip()
        cmd = [sys.executable, str(daemon_main), "--mode", mode]
        if getattr(args, "config", ""):
            cmd.extend(["--config", str(args.config)])
        popen_kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kwargs)
        # Brief wait for first heartbeat
        for _ in range(15):
            time.sleep(0.2)
            hb_pid = int(store.get_kv("daemon_pid", "0") or 0)
            if hb_pid == proc.pid:
                break
        print(
            json.dumps(
                {
                    "ok": True,
                    "started": True,
                    "pid": proc.pid,
                    "mode": mode,
                    "db_path": str(store.db_path),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    raise ValueError(f"Unsupported daemon action: {action}")


def cmd_dashboard(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    import coord_dashboard

    sub_argv: List[str] = []
    if getattr(args, "config", ""):
        sub_argv.extend(["--config", str(args.config)])
    if getattr(args, "db", ""):
        sub_argv.extend(["--db", str(args.db)])
    if getattr(args, "port", 0):
        sub_argv.extend(["--port", str(args.port)])
    if getattr(args, "no_open", False):
        sub_argv.append("--no-open")
    return coord_dashboard.main(sub_argv)


def cmd_bridge_status(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    router = build_bridge_router(cfg, ag=AntigravityRuntime(), core_root=PLUGIN_ROOT)
    all_st = router.all_statuses(force_refresh=True)
    req_agent = normalize_agent_kind(getattr(args, "agent", ""))
    target_bridge = router.for_agent(req_agent)
    desc = target_bridge.describe(force_refresh=True)
    summary = target_bridge.status_summary()
    bridges_dir = PLUGIN_ROOT / "agent_bridges"
    payload = {
        "ok": bool(desc.get("ok", True)),
        "coordinator_mode": str(cfg.get("coordinator_mode") or "agy"),
        "requested_agent": req_agent,
        "registered_agents": list(all_st.keys()),
        "contract_doc": str(PLUGIN_ROOT / "AGENT_BRIDGE_CONTRACT.md"),
        "bridges_dir": str(bridges_dir),
        "local_bridge_script": str(_bridge_hint_path(req_agent)) if req_agent else str(PLUGIN_ROOT / "agent_bridge.py"),
        "local_bridge_exists": (_bridge_hint_path(req_agent).is_file() if req_agent else (PLUGIN_ROOT / "agent_bridge.py").is_file()),
        "agent_bridges_config": cfg.get("agent_bridges") or {},
        "agent_bridge_cmd": cfg.get("agent_bridge_cmd") or [],
        "bridges": all_st,
        **summary,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print("=== RA Coordinator Agent Session Bridges ===")
    print(f"Mode         : {payload['coordinator_mode']} | Registered: {', '.join(all_st.keys()) or '(none)'}")
    print(f"Bridges Dir  : {payload['bridges_dir']}")
    print(f"Contract Doc : {payload['contract_doc']}")
    if req_agent:
        show_items = [(req_agent, summary)]
    elif all_st:
        show_items = list(all_st.items())
    else:
        show_items = [("default", summary)]

    for name, st in show_items:
        print(f"\n[{name}] driver={st['driver']} agent={st['agent']} live_steer={st['live_steer']} ({st['supported_count']}/{st['total_capabilities']})")
        print(f"  Source     : {st['bridge_source'] or '(none)'}")
        if st.get("notes"):
            print(f"  Notes      : {st['notes']}")
        caps = st.get("capabilities") or {}
        for key in BRIDGE_CAPABILITY_KEYS:
            mark = "SUPPORTED" if caps.get(key) else "fallback (not implemented)"
            print(f"  - {key:22s}: {mark}")
    return 0


def _run_bridge_checks(bridge: AgentSessionBridge, cid: str, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []

    def _rec(action: str, status: str, detail: str) -> None:
        results.append({"action": action, "status": status, "detail": detail})

    desc = bridge.describe(force_refresh=True)
    caps = {k: bool((desc.get("capabilities") or {}).get(k, False)) for k in BRIDGE_CAPABILITY_KEYS}
    _rec(
        "describe",
        "PASS" if desc.get("ok") else "FAIL",
        f"driver={desc.get('driver')} agent={desc.get('agent')} live_steer={desc.get('live_steer')} supported={sum(caps.values())}/{len(BRIDGE_CAPABILITY_KEYS)}",
    )

    if caps["list_sessions"]:
        try:
            ls_res = bridge.list_sessions(cwd=str(cfg.get("project_root") or ""), limit=10)
            ok = bool(ls_res.get("ok")) and isinstance(ls_res.get("sessions"), list)
            _rec("list_sessions", "PASS" if ok else "FAIL", f"returned {len(ls_res.get('sessions') or [])} session(s)")
        except Exception as ex:
            _rec("list_sessions", "FAIL", str(ex))
    else:
        _rec("list_sessions", "SKIP", "declared unsupported (graceful fallback)")

    if caps["inspect_session"]:
        if not cid:
            _rec("inspect_session", "SKIP", "pass --conv-id <session_id> to test live inspect_session")
        else:
            try:
                insp = bridge.inspect_session(cid)
                ok = bool(insp.get("ok")) and insp.get("run_state") in ("RUNNING", "IDLE", "WAITING_APPROVAL", "ARCHIVED", "UNKNOWN")
                _rec(
                    "inspect_session",
                    "PASS" if ok else "FAIL",
                    f"run_state={insp.get('run_state')} archived={insp.get('archived')} title={str(insp.get('title') or '')[:40]!r}",
                )
            except Exception as ex:
                _rec("inspect_session", "FAIL", str(ex))
    else:
        _rec("inspect_session", "SKIP", "declared unsupported (graceful fallback)")

    if caps["read_transcript_delta"]:
        if not cid:
            _rec("read_transcript_delta", "SKIP", "pass --conv-id <session_id> to test seek_end offset probe")
        else:
            try:
                delta = bridge.scan_transcript_delta(cid, -1)
                _rec(
                    "read_transcript_delta",
                    "PASS" if isinstance(delta.get("new_offset"), int) else "FAIL",
                    f"exists={delta.get('exists')} eof_offset={delta.get('new_offset')}",
                )
            except Exception as ex:
                _rec("read_transcript_delta", "FAIL", str(ex))
    else:
        _rec("read_transcript_delta", "SKIP", "declared unsupported (graceful fallback)")

    for mut_action in ("send_message", "create_session", "archive_session"):
        if caps[mut_action]:
            _rec(mut_action, "SKIP", "declared supported (mutating action skipped in safe read-only bridge-test)")
        else:
            _rec(mut_action, "SKIP", "declared unsupported (graceful fallback)")

    return results


def cmd_bridge_test(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    """Safely verify read-only bridge intents against AGENT_BRIDGE_CONTRACT.md."""
    router = build_bridge_router(cfg, ag=AntigravityRuntime(), core_root=PLUGIN_ROOT)
    req_agent = normalize_agent_kind(getattr(args, "agent", ""))
    cid = _resolve_conv_id(args)

    targets: List[tuple[str, AgentSessionBridge]] = []
    if req_agent:
        targets.append((req_agent, router.for_agent(req_agent)))
    else:
        all_names = list(router.all_statuses().keys())
        if all_names:
            for name in all_names:
                targets.append((name, router.for_agent(name)))
        else:
            targets.append(("default", router.for_agent("")))

    per_bridge: Dict[str, Dict[str, Any]] = {}
    any_fail = False
    for name, br in targets:
        checks = _run_bridge_checks(br, cid, cfg)
        br_fail = any(r["status"] == "FAIL" for r in checks)
        if br_fail:
            any_fail = True
        per_bridge[name] = {"ok": not br_fail, "driver": br.driver_name, "checks": checks}

    first_name = targets[0][0]
    payload = {
        "ok": not any_fail,
        "driver": per_bridge[first_name]["driver"],
        "checks": per_bridge[first_name]["checks"],
        "bridges": per_bridge,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("=== RA Agent Session Bridge Contract Verification ===")
        for name, item in per_bridge.items():
            print(f"\n[{name}] (driver={item['driver']})")
            for r in item["checks"]:
                print(f"  [{r['status']:4s}] {r['action']:22s} {r['detail']}")
    return 1 if any_fail else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="RA Task Pipeline Coordinator CLI (leases, file-scope board, escalations).")
    p.add_argument("--config", default="", help="Optional path to ra-task-pipeline config.json")
    p.add_argument("--db", default="", help="Optional override path to coordinator.sqlite")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_reg = sub.add_parser("register", help="Register or takeover a task on the shared coordinator board")
    p_reg.add_argument("--task-id", required=True)
    p_reg.add_argument("--jira", default="")
    p_reg.add_argument("--type", default="bug")
    p_reg.add_argument("--task-dir", default="")
    p_reg.add_argument("--title", default="")
    p_reg.add_argument("--summary", default="")
    p_reg.add_argument("--phase", default="INTAKE")
    p_reg.add_argument("--conv-id", default="")
    p_reg.add_argument("--agent", default="", help="Host Agent identifier (e.g. agy, codex, claude, trae; auto-detected if omitted)")
    p_reg.add_argument("--takeover", action="store_true")
    p_reg.set_defaults(func=cmd_register)

    p_hb = sub.add_parser("heartbeat", help="Report task progress & reset anti-spin watchdog anchor")
    p_hb.add_argument("--task-id", default="")
    p_hb.add_argument("--conv-id", default="")
    p_hb.add_argument("--phase", default="")
    p_hb.add_argument("--summary", default="")
    p_hb.add_argument("--note", default="")
    p_hb.set_defaults(func=cmd_heartbeat)

    p_ph = sub.add_parser("set-phase", help="Update task phase/status (e.g. BLOCKED_OR_DECISION, CLOSEOUT_WAIT)")
    p_ph.add_argument("--task-id", required=True)
    p_ph.add_argument("--phase", required=True)
    p_ph.add_argument("--summary", default="")
    p_ph.add_argument("--note", default="")
    p_ph.set_defaults(func=cmd_set_phase)

    p_df = sub.add_parser("declare-files", help="Declare planned edit/read files for cross-session conflict observability")
    p_df.add_argument("--task-id", required=True)
    p_df.add_argument("--file", action="append", default=[], help="Repeatable file path (relative to C:\\Zero or absolute)")
    p_df.add_argument("--files-csv", default="", help="Comma-separated file paths")
    p_df.add_argument("--intent", choices=["edit", "read"], default="edit")
    p_df.add_argument("--note", default="")
    p_df.add_argument("--replace", action="store_true", help="Replace existing declarations of this intent for task_id")
    p_df.set_defaults(func=cmd_declare_files)

    p_acq = sub.add_parser("acquire", help="Acquire or enqueue for an Editor/PIE resource lease")
    p_acq.add_argument("--task-id", required=True)
    p_acq.add_argument("--mode", required=True, choices=list(RESOURCE_MODES))
    p_acq.add_argument("--purpose", default="")
    p_acq.add_argument("--conv-id", default="")
    p_acq.add_argument("--ttl-sec", type=int, default=0)
    p_acq.add_argument("--no-queue", action="store_true", help="Return BUSY instead of enqueuing when unavailable")
    p_acq.add_argument("--allow-user-editor-shutdown", action="store_true", help="Allow proceeding over unmanaged/user interactive Editor after Manager clearance")
    p_acq.add_argument("--allow-external-editor-preempt", action="store_true", help="Allow proceeding over external_headless Editor after Manager clearance")
    p_acq.set_defaults(func=cmd_acquire)

    p_rn = sub.add_parser("renew", help="Extend active lease TTL")
    p_rn.add_argument("--lease-id", default="")
    p_rn.add_argument("--conv-id", default="")
    p_rn.add_argument("--ttl-sec", type=int, default=0)
    p_rn.set_defaults(func=cmd_renew)

    p_rel = sub.add_parser("release", help="Release (or revoke) an active Editor/PIE lease")
    p_rel.add_argument("--lease-id", default="")
    p_rel.add_argument("--task-id", default="")
    p_rel.add_argument("--conv-id", default="")
    p_rel.add_argument("--note", default="")
    p_rel.add_argument("--revoke", action="store_true", help="Mark lease REVOKED instead of RELEASED (for Manager/user intervention)")
    p_rel.add_argument("--promote-now", action="store_true", help="Immediately promote eligible queued waiters")
    p_rel.set_defaults(func=cmd_release)

    p_ed = sub.add_parser("editor-register", help="Register an Agent-launched Editor PID so Coordinator distinguishes it from user_interactive")
    p_ed.add_argument("--pid", required=True, type=int)
    p_ed.add_argument("--origin", required=True, choices=["agent_rhi_pool", "agent_headless", "user_interactive"])
    p_ed.add_argument("--task-id", default="")
    p_ed.add_argument("--conv-id", default="")
    p_ed.add_argument("--command-line", default="")
    p_ed.set_defaults(func=cmd_editor_register)

    p_esc = sub.add_parser("escalate", help="Escalate an unresolvable scheduling/conflict issue to the lazy-wake Manager Agent")
    p_esc.add_argument("--task-id", default="")
    p_esc.add_argument("--conv-id", default="")
    p_esc.add_argument("--reason", required=True)
    p_esc.add_argument("--detail", default="")
    p_esc.set_defaults(func=cmd_escalate)

    p_occ = sub.add_parser("inspect-occupant", help="Attribute live unmanaged UE Editors/Commandlets to an Agent conversation vs human operation")
    p_occ.add_argument("--pid", type=int, default=0, help="Optional specific PID to inspect")
    p_occ.set_defaults(func=cmd_inspect_occupant)

    p_msg = sub.add_parser("message", help="Send a steering directive to a target Agent session via Agent Session Bridge")
    p_msg.add_argument("--conv-id", required=True, help="Target conversationId / session_id")
    p_msg.add_argument("--text", required=True, help="Message text to deliver")
    p_msg.add_argument("--task-id", default="", help="Optional related task_id for audit event & Agent routing")
    p_msg.add_argument("--agent", default="", help="Optional target Agent bridge name (auto-resolved from task/conv if omitted)")
    p_msg.add_argument("--no-steer", action="store_true", help="Queue WHEN_IDLE instead of NEXT_INVOCATION")
    p_msg.set_defaults(func=cmd_message)

    p_pre = sub.add_parser("preempt-editor", help="Safely terminate an unmanaged UE Editor PID (after dirty-package check) and optionally promote waiters & notify Feishu")
    p_pre.add_argument("--pid", required=True, type=int, help="Target Zero UnrealEditor PID")
    p_pre.add_argument("--reason", required=True, help="Preemption reason for audit & Feishu notice")
    p_pre.add_argument("--owner-type", default="human_interactive", choices=["human_interactive", "agent_session"])
    p_pre.add_argument("--task-id", default="", help="Taking-over pipeline task_id")
    p_pre.add_argument("--conv-id", default="", help="Optional Manager/caller conv_id")
    p_pre.add_argument("--promote-now", action="store_true", help="Immediately promote & wake queued waiters")
    p_pre.add_argument("--notify-feishu", action="store_true", help="Send post-action STATUS notification via feishu_notify.py")
    p_pre.add_argument("--feishu-title", default="", help="Optional custom Feishu notification title")
    p_pre.set_defaults(func=cmd_preempt_editor)

    p_un = sub.add_parser("unregister", help="Close/archive a task and release any held leases/queue entries")
    p_un.add_argument("--task-id", required=True)
    p_un.add_argument("--final-phase", default="CLOSED", choices=["CLOSED", "ARCHIVED"])
    p_un.add_argument("--keep-editor", action="store_true", help="Do not auto-close idle agent-owned Editors on unregister")
    p_un.set_defaults(func=cmd_unregister)

    p_ar = sub.add_parser("archive-session", help="Archive an unbound/closed task conversation (defaults to post-IDLE via Coordinator daemon)")
    p_ar.add_argument("--conv-id", default="", help="Target conversationId (defaults to ANTIGRAVITY_CONVERSATION_ID / CLAUDE_SESSION_ID / CODEX_SESSION_ID / RA_SESSION_ID)")
    p_ar.add_argument("--task-id", default="", help="Optional completed/aborted task_id for audit trail & Agent routing")
    p_ar.add_argument("--agent", default="", help="Optional Agent bridge name (auto-resolved from task/conv/env if omitted)")
    p_ar.add_argument("--reason", default="", help="Audit reason (e.g. user confirmed archive after closeout)")
    p_ar.add_argument("--now", action="store_true", help="Call archive_session immediately instead of waiting for IDLE")
    p_ar.set_defaults(func=cmd_archive_session)

    p_bd = sub.add_parser("board", help="Inspect live tasks, file scopes, overlaps, Editor processes, leases, and queue")
    p_bd.add_argument("--include-closed", action="store_true")
    p_bd.add_argument("--events", type=int, default=None, help="Include N recent events (defaults: 6 text / 8 categorized JSON; 0 to omit)")
    p_bd.add_argument("--json", action="store_true")
    p_bd.set_defaults(func=cmd_board)

    p_dm = sub.add_parser("daemon", help="Start, stop, or inspect standalone background coordinator daemon (for non-AGY agents)")
    p_dm.add_argument("action", choices=["start", "stop", "status"])
    p_dm.add_argument("--mode", default="standalone", choices=["standalone", "agy"])
    p_dm.set_defaults(func=cmd_daemon)

    p_ui = sub.add_parser("dashboard", help="Open zero-dependency local WebGUI status monitor for Coordinator (Standalone & AGY)")
    p_ui.add_argument("--port", type=int, default=0, help="Localhost port (0 = auto)")
    p_ui.add_argument("--no-open", action="store_true", help="Print URL without opening browser")
    p_ui.set_defaults(func=cmd_dashboard)

    p_bs = sub.add_parser("bridge-status", help="Inspect registered Agent Session Bridges and their supported intents")
    p_bs.add_argument("--agent", default="", help="Optional specific Agent bridge name (e.g. codex, claude, agy)")
    p_bs.add_argument("--json", action="store_true")
    p_bs.set_defaults(func=cmd_bridge_status)

    p_bt = sub.add_parser("bridge-test", help="Run safe read-only contract verification against registered Agent Session Bridge(s)")
    p_bt.add_argument("--agent", default="", help="Optional specific Agent bridge name to test (default: all registered)")
    p_bt.add_argument("--conv-id", default="", help="Optional session ID to test inspect_session and read_transcript_delta")
    p_bt.add_argument("--json", action="store_true")
    p_bt.set_defaults(func=cmd_bridge_test)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_plugin_config(Path(args.config) if args.config else None)
    try:
        return int(args.func(args, cfg))
    except Exception as ex:
        print(json.dumps({"ok": False, "error": str(ex)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
