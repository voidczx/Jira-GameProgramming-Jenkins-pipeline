#!/usr/bin/env python3
"""Zero-token persistent control plane daemon for ra-task-pipeline/coordinator.

Responsibilities:
  1. Reconcile live UE Editor processes (`agent_rhi_pool` vs `user_interactive`)
  2. Promote queued Editor/PIE lease waiters (warm-Editor-first) & auto-wake them
  3. Watchdog active pipeline sessions:
     - Auto-nudge silent-IDLE missed-schedule / IDLE-with-lease sessions (0 Manager tokens)
     - Send deduped Feishu DECISION alert on stale waitingSteps
     - Detect offline .uasset binary parsing, compaction amnesia loops, or runaway step bursts
  4. Control the Lazy-Wake Singleton Manager Agent lifecycle:
     - Spawn Manager ONLY when deterministic scripts cannot resolve an incident/conflict
     - Automatically archive & retire Manager once the batch settles (all tasks closed or waiting on user + empty leases/queue)
"""

from __future__ import annotations

import datetime
import json
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent.parent
_SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from agent_bridge import (
    AgentBridgeError,
    AgentSessionBridge,
    BridgeRouter,
    build_bridge_router,
)
from ag_runtime import (
    AntigravityError,
    AntigravityRuntime,
    cleanup_idle_agent_editors,
    extract_waiting_key,
    normalize_editor_probe,
    probe_zero_editor_environment,
    send_feishu_alert,
    terminate_agent_editor,
)
from common import python_cli_prefix
from store import CoordinatorStore, now_ts

MANAGER_RUNBOOK_PATH = PLUGIN_ROOT / "skills" / "ra-task-flow" / "references" / "manager-agent-runbook.md"
RA_COORD_PATH = PLUGIN_ROOT / "scripts" / "ra_coord.py"

DEFAULT_FEISHU_NOTIFY_EVENTS = ("TASK_REGISTER", "TASK_PHASE_CHANGE", "TASK_CLOSE")

PHASE_ICONS = {
    "INTAKE": "📥",
    "VERIFY_AND_EXEC": "🔍",
    "BLOCKED_OR_DECISION": "🚧",
    "READY_FOR_DELIVERY": "📦",
    "DELIVERY": "🚀",
    "BUILD_WATCH": "🏗️",
    "CLOSEOUT_WAIT": "✅",
    "CLOSED": "🏁",
    "ARCHIVED": "📦",
}


def _file_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime if path.is_file() else 0.0
    except OSError:
        return 0.0


def _workspace_latest_mtime(task_dir: Optional[Path]) -> Tuple[float, float]:
    """Return (latest_work_artifact_mtime, timeline_mtime) across report/spec/scripts/evidence."""
    if not task_dir or not task_dir.is_dir():
        return 0.0, 0.0
    tl_mtime = _file_mtime(task_dir / "_pipeline" / "TIMELINE.md")
    latest = max(
        _file_mtime(task_dir / "report.md"),
        _file_mtime(task_dir / "spec.md"),
        _file_mtime(task_dir / "_pipeline" / "DELIVERY.md"),
        _file_mtime(task_dir / "_pipeline" / "DECISIONS.md"),
    )
    for sub in ("scripts", "before", "after", "rounds"):
        dp = task_dir / sub
        if not dp.is_dir():
            continue
        try:
            for root, _, files in os.walk(dp):
                for fn in files:
                    mt = _file_mtime(Path(root) / fn)
                    if mt > latest:
                        latest = mt
        except OSError:
            pass
    return latest, tl_mtime


class CoordinatorDaemon:
    def __init__(
        self,
        store: CoordinatorStore,
        ag: AntigravityRuntime,
        cfg: Dict[str, Any],
        data_dir: Path,
        logger: logging.Logger,
        *,
        editor_probe_fn: Callable[[str], Optional[Dict[str, Any]]] = probe_zero_editor_environment,
        editor_kill_fn: Callable[[int, str], Dict[str, Any]] = terminate_agent_editor,
        feishu_alert_fn: Callable[..., bool] = send_feishu_alert,
        clock_fn: Callable[[], float] = now_ts,
        bridge: Optional[AgentSessionBridge] = None,
        router: Optional[BridgeRouter] = None,
    ):
        self.store = store
        self.ag = ag
        self.cfg = cfg
        self.data_dir = Path(data_dir)
        self.logger = logger
        self.editor_probe_fn = editor_probe_fn
        self.editor_kill_fn = editor_kill_fn
        self.feishu_alert_fn = feishu_alert_fn
        self.clock_fn = clock_fn
        self.router: BridgeRouter = router if router is not None else build_bridge_router(cfg, ag=ag, core_root=PLUGIN_ROOT, fixed_bridge=bridge)
        self.bridge: AgentSessionBridge = self.router.for_agent("")
        self.batch_history_dir = self.data_dir / "batch_history"
        self.batch_history_dir.mkdir(parents=True, exist_ok=True)

    def _cfg_int(self, key: str, default: int) -> int:
        try:
            return int(self.cfg.get(key, default))
        except (TypeError, ValueError):
            return default

    def is_standalone(self) -> bool:
        return str(self.cfg.get("coordinator_mode") or "agy").strip().lower() == "standalone"

    # ---- Step 1: Editor Telemetry ----

    def _should_escalate_topology_conflict(
        self, probe: Dict[str, Any], live_editors: List[Dict[str, Any]]
    ) -> bool:
        """Escalate topology conflicts whenever active pipeline work may be impacted."""
        board = self.store.get_board(include_closed=False)
        active_tasks = [
            t for t in (board.get("tasks") or []) if str(t.get("status") or "").upper() == "ACTIVE"
        ]
        active_leases = board.get("active_leases") or []
        lease_queue = board.get("lease_queue") or []

        if not (active_tasks or active_leases or lease_queue):
            return False

        editor_count = max(int(probe.get("matchingEditorCount") or 0), len(live_editors))
        cmdlets = probe.get("sameCheckoutCommandlets") or []
        cmdlet_count = max(int(probe.get("matchingCommandletCount") or 0), len(cmdlets))

        # Only exempt a standalone commandlet when the managed pipeline itself holds EXCLUSIVE_SHUTDOWN_BUILD.
        # Any other commandlet running during active pipeline work is an external asset/file write occupation
        # and must wake the Fallback Manager Agent for attribution & coordination.
        if cmdlet_count > 0 and editor_count == 0:
            has_shutdown_build = any(
                str(l.get("resource_mode") or "").upper() == "EXCLUSIVE_SHUTDOWN_BUILD"
                for l in active_leases
            )
            if has_shutdown_build:
                return False

        return True

    def reconcile_editor_telemetry(self, force: bool = False) -> Optional[Dict[str, Any]]:
        now = self.clock_fn()
        interval = self._cfg_int("editor_probe_interval_sec", 20)
        last_at = float(self.store.get_kv("last_editor_probe_at", "0") or 0)
        if not force and (now - last_at) < interval:
            return None

        project_root = str(self.cfg.get("project_root") or r"C:\Zero")
        probe = self.editor_probe_fn(project_root)
        self.store.set_kv("last_editor_probe_at", str(now))
        if not probe:
            return None

        probe = normalize_editor_probe(probe)
        self.store.set_kv("last_editor_probe_json", json.dumps(probe, ensure_ascii=False))
        live_editors = list(probe.get("sameCheckoutEditors") or [])
        self.store.reconcile_editors(live_editors, now=now)

        topo = str(probe.get("topologyStatus") or "")
        if topo == "conflict" and self._should_escalate_topology_conflict(probe, live_editors):
            # Deduplicate topology conflict event by blockReason
            last_conflict = self.store.get_kv("last_topology_conflict_reason", "")
            reason = str(probe.get("blockReason") or "Editor topology conflict")
            if reason != last_conflict:
                self.store.set_kv("last_topology_conflict_reason", reason)
                self.store.record_event(
                    "EDITOR_TOPOLOGY_CONFLICT",
                    f"UE Editor topology conflict detected: {reason}",
                    payload={"probe": probe},
                    handled=0,
                )
        else:
            self.store.delete_kv("last_topology_conflict_reason")

        # Also detect unmanaged external Editors appearing while managed tasks hold/wait for Editor/PIE leases.
        # Apply a registration grace window (default 15s) so freshly launched Agent Editors have time to
        # finish `ra_coord.py editor-register` before escalating EXTERNAL_EDITOR_OCCUPATION.
        grace_sec = max(0, self._cfg_int("external_editor_grace_sec", 15))
        board = self.store.get_board(include_closed=False)
        active_leases = board.get("active_leases") or []
        lease_queue = board.get("lease_queue") or []
        editors = board.get("editors") or []
        managed_editors = [
            e
            for e in editors
            if e.get("origin") in ("agent_rhi_pool", "agent_headless")
            and (str(e.get("launched_by_task_id") or "").strip() or str(e.get("launched_by_conv_id") or "").strip())
        ]
        unmanaged_editors = [
            e for e in editors if e.get("origin") in ("external_headless", "user_interactive")
        ]
        mature_unmanaged: List[Dict[str, Any]] = []
        for e in unmanaged_editors:
            first_seen = float(e.get("first_seen_at") or 0.0)
            age = (now - first_seen) if first_seen > 0 else float(grace_sec)
            if age >= grace_sec:
                mature_unmanaged.append(e)
            else:
                self.logger.debug(
                    "Deferring EXTERNAL_EDITOR_OCCUPATION for newly-seen PID %s (age=%.1fs < grace=%ss)",
                    e.get("pid"),
                    age,
                    grace_sec,
                )
        if (active_leases or lease_queue) and mature_unmanaged and not managed_editors:
            pid_key = ",".join(str(e["pid"]) for e in mature_unmanaged)
            if self.store.get_kv("last_external_editor_pids", "") != pid_key:
                self.store.set_kv("last_external_editor_pids", pid_key)
                self.store.record_event(
                    "EXTERNAL_EDITOR_OCCUPATION",
                    f"Unmanaged Editor PID(s) [{pid_key}] detected while managed pipeline leases/queue are active",
                    payload={
                        "unmanaged_editors": mature_unmanaged,
                        "active_leases": active_leases,
                        "lease_queue": lease_queue,
                    },
                    handled=0,
                )
        else:
            self.store.delete_kv("last_external_editor_pids")
        return probe

    # ---- Step 2: Queue Promotion & Wakeup ----

    def promote_and_wake_waiters(self) -> List[Dict[str, Any]]:
        ttl = self._cfg_int("lease_ttl_sec", 1800)
        max_skips = self._cfg_int("warm_editor_max_skips", 3)
        promoted = self.store.promote_waiters(ttl_sec=ttl, max_skips=max_skips)
        if not promoted:
            return []

        board = self.store.get_board()
        editors_brief = [
            f"PID {e['pid']} ({e['origin']})" for e in (board.get("editors") or [])
        ]
        ed_str = ", ".join(editors_brief) if editors_brief else "无运行中 Editor"

        task_by_id = {str(t.get("task_id") or ""): t for t in (board.get("tasks") or [])}
        for grant in promoted:
            cid = grant["conv_id"]
            grant_task = task_by_id.get(str(grant.get("task_id") or ""))
            br = self.router.for_task(grant_task)
            can_send = br.supports("send_message")
            use_steer = br.live_steer()
            woke_via_bridge = False
            if cid and can_send:
                msg = (
                    f"[RA Coordinator] 已为你授予 `{grant['resource_mode']}` 租约 (`{grant['lease_id']}`, "
                    f"任务 `{grant['task_id']}`)。当前 Editor 状态：{ed_str}。"
                    f"请立即继续执行验证，并在完成后调用 `ra_coord.py release --lease-id {grant['lease_id']}` 归还租约。"
                )
                try:
                    res = br.send_message(cid, msg, steer=use_steer)
                    if res.get("ok") and res.get("delivered", True):
                        woke_via_bridge = True
                        self.logger.info("Woke waiter %s (%s) with lease %s via %s", grant["task_id"], cid[:8], grant["lease_id"], br.driver_name)
                except Exception as ex:
                    self.logger.warning("Failed waking waiter %s (%s): %s", grant["task_id"], cid[:8], ex)

            if not woke_via_bridge and (self.is_standalone() or not can_send):
                self.logger.info(
                    "Promoted waiter %s (%s) with lease %s (%s); falling back to Feishu notice",
                    grant["task_id"],
                    cid[:8] if cid else "-",
                    grant["lease_id"],
                    grant["resource_mode"],
                )
                if bool(self.cfg.get("feishu_notify_enabled", True)):
                    try:
                        self.feishu_alert_fn(
                            level="STATUS",
                            title=f"{grant['task_id']} 已获批 {grant['resource_mode']} 租约",
                            body=(
                                f"排队租约 `{grant['lease_id']}` 已自动授予任务 `{grant['task_id']}`（`{grant['resource_mode']}`）。\n"
                                f"- 当前 Editor 状态：{ed_str}\n"
                                f"- 请返回终端会话继续执行，完成后调用 `ra_coord.py release --lease-id {grant['lease_id']}` 归还。"
                            ),
                            dedup_key=f"coord:promoted:{grant['lease_id']}",
                            task_dir="",
                            conv_id=cid,
                            skip_if_watched=False,
                        )
                    except Exception as ex:
                        self.logger.warning("Promotion Feishu alert failed: %s", ex)
        return promoted

    # ---- Step 3: Active Task & Lease Watchdog ----

    def _run_watchdog_on_tasks(self) -> Dict[str, int]:
        stats = {"checked": 0, "nudges": 0, "feishu_alerts": 0, "escalations": 0, "revoked": 0}
        if not (
            self.router.any_supports("inspect_session")
            or self.router.any_supports("list_sessions")
            or self.router.any_supports("read_transcript_delta")
        ):
            return stats

        board = self.store.get_board(include_closed=False)
        tasks = board.get("tasks") or []
        active_leases_by_conv = {l["conv_id"]: l for l in (board.get("active_leases") or [])}
        queued_convs = {q["conv_id"] for q in (board.get("lease_queue") or [])}
        if not tasks and not active_leases_by_conv:
            return stats

        listed_cache: Dict[int, Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]] = {}

        def _get_listed(br: AgentSessionBridge) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
            bid = id(br)
            if bid in listed_cache:
                return listed_cache[bid]
            trajs_map: Dict[str, Any] = {}
            sess_map: Dict[str, Dict[str, Any]] = {}
            if br.supports("list_sessions"):
                try:
                    listed = br.list_sessions(cwd=str(self.cfg.get("project_root") or ""))
                    trajs_map = dict(listed.get("trajectories") or {})
                    for item in listed.get("sessions") or []:
                        scid = str(item.get("conv_id") or "").strip()
                        if scid:
                            sess_map[scid] = item
                except Exception as ex:
                    self.logger.debug("bridge.list_sessions failed: %s", ex)
            listed_cache[bid] = (trajs_map, sess_map)
            return listed_cache[bid]

        now = self.clock_fn()
        idle_lease_sec = self._cfg_int("idle_with_lease_sec", 120)
        missed_sched_grace = self._cfg_int("missed_schedule_grace_sec", 30)
        bg_cmd_silent_sec = self._cfg_int("bg_cmd_silent_sec", 180)
        waiting_alert_sec = self._cfg_int("waiting_alert_sec", 180)
        max_nudges = self._cfg_int("max_auto_nudges", 2)
        spin_steps = self._cfg_int("spin_step_threshold", 450)
        spin_emergency = self._cfg_int("spin_emergency_threshold", 700)
        comp_limit = self._cfg_int("compaction_loop_count", 2)
        comp_window = self._cfg_int("compaction_window_sec", 1800)
        comp_min_steps = self._cfg_int("compaction_loop_min_steps", 80)

        for t in tasks:
            cid = str(t.get("conv_id") or "").strip()
            tid = str(t.get("task_id") or "")
            if not cid:
                continue
            br = self.router.for_task(t)
            caps = br.capabilities()
            can_inspect = bool(caps.get("inspect_session"))
            can_list = bool(caps.get("list_sessions"))
            can_delta = bool(caps.get("read_transcript_delta"))
            can_send = bool(caps.get("send_message"))
            use_steer = br.live_steer()
            if not (can_inspect or can_list or can_delta):
                continue
            trajs, sessions_by_cid = _get_listed(br)
            stats["checked"] += 1

            archived = False
            run_state = "UNKNOWN"
            inspected_waiting: Optional[Dict[str, Any]] = None
            if can_inspect:
                try:
                    insp = br.inspect_session(cid)
                    if insp.get("ok"):
                        archived = bool(insp.get("archived", False))
                        run_state = str(insp.get("run_state") or "IDLE")
                        inspected_waiting = insp.get("waiting") if isinstance(insp.get("waiting"), dict) else None
                except (AgentBridgeError, AntigravityError) as ex:
                    if "404" in str(ex) or "not_found" in str(ex).lower():
                        self.logger.info("Conversation %s for task %s no longer exists; closing task", cid[:8], tid)
                        self.store.unregister_task(task_id=tid, final_phase="ARCHIVED")
                        stats["revoked"] += 1
                        continue
                    self.logger.debug("inspect_session(%s) failed: %s", cid[:8], ex)
                    continue
            elif cid in sessions_by_cid:
                archived = bool(sessions_by_cid[cid].get("archived", False))
                run_state = str(sessions_by_cid[cid].get("run_state") or "UNKNOWN")

            if archived or run_state == "ARCHIVED":
                self.logger.info("Conversation %s for task %s was archived; marking task ARCHIVED", cid[:8], tid)
                self.store.unregister_task(task_id=tid, final_phase="ARCHIVED")
                stats["revoked"] += 1
                continue

            ws = self.store.get_watchdog_state(cid)
            prev_step_index = int(ws.get("last_step_index", -1))
            task_dir = Path(str(t.get("task_dir") or "")) if t.get("task_dir") else None
            rep_mtime, tl_mtime = _workspace_latest_mtime(task_dir)
            made_disk_progress = (rep_mtime > ws["last_report_mtime"] + 0.1) or (tl_mtime > ws["last_timeline_mtime"] + 0.1)

            # Incremental transcript scan
            delta = (
                br.scan_transcript_delta(cid, ws["transcript_offset"])
                if can_delta
                else {
                    "exists": False,
                    "new_offset": ws["transcript_offset"],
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
            )
            if delta["exists"]:
                ws["transcript_offset"] = delta["new_offset"]
                if delta["max_step_index"] > ws["last_step_index"]:
                    ws["last_step_index"] = delta["max_step_index"]
                if ws["last_progress_step"] < 0:
                    ws["last_progress_step"] = max(0, ws["last_step_index"])
            step_advanced = ws["last_step_index"] > prev_step_index

            # Track background tasks with strict 3-tier classification:
            #   1) timer (schedule): exempts IDLE only within [0, expected_sec + 45s]
            #   2) jenkins_watch (in BUILD_WATCH): exempts IDLE within watch timeout (no Editor lease held)
            #   3) command (run_command): NEVER blindly exempts IDLE!
            #      - Old background/daemon commands (started > 3 steps ago while agent kept working) are ignored as IDLE shields
            #      - Current awaited command is healthy ONLY while its task-N.log keeps growing (silent < bg_cmd_silent_sec);
            #        if silent >= bg_cmd_silent_sec, actively flag WATCHDOG_BG_TASK_STALLED (leaked/hung command)!
            pending_bg: Dict[str, Any] = dict(ws.get("pending_bg_tasks") or {})
            if delta.get("bg_tasks_cleared"):
                pending_bg.clear()
            for started in delta.get("bg_tasks_started") or []:
                btid = str(started.get("task_id") or "")
                if btid:
                    kind = str(started.get("kind") or ("timer" if started.get("is_timer") else "command"))
                    pending_bg[btid] = {
                        "kind": kind,
                        "started_at": now,
                        "expected_sec": int(started.get("expected_sec") or 300),
                        "is_timer": (kind == "timer"),
                        "started_step": int(started.get("started_step", ws["last_step_index"])),
                        "log_path": str(started.get("log_path") or ""),
                        "last_log_size": -1,
                        "last_log_change_at": now,
                        "desc": str(started.get("desc") or "")[:120],
                    }
            for finished_tid in delta.get("bg_tasks_finished") or []:
                pending_bg.pop(str(finished_tid), None)

            is_build_watch = str(t.get("phase") or "").upper() == "BUILD_WATCH"
            has_active_timer = False
            has_active_jenkins_watch = False
            has_healthy_awaited_cmd = False
            stalled_bg_cmds: List[Dict[str, Any]] = []

            for btid in list(pending_bg.keys()):
                meta = pending_bg.get(btid) or {}
                kind = str(meta.get("kind") or ("timer" if meta.get("is_timer") else "command"))
                exp_s = int(meta.get("expected_sec") or 300)
                started_at = float(meta.get("started_at") or 0)
                age = (now - started_at) if started_at > 0 else 0.0

                if kind == "timer":
                    if age > (exp_s + 45):
                        pending_bg.pop(btid, None)
                    else:
                        has_active_timer = True
                    continue

                if kind == "jenkins_watch" and is_build_watch:
                    if age > (exp_s + 300):
                        pending_bg.pop(btid, None)
                    else:
                        has_active_jenkins_watch = True
                    continue

                # Non-timer run_command: track real task-N.log growth
                started_step = int(meta.get("started_step", -1))
                # If agent already moved on well past this command (e.g. daemon/Editor launch), prune it from IDLE shields
                if started_step >= 0 and ws["last_step_index"] > (started_step + 4):
                    pending_bg.pop(btid, None)
                    continue

                log_path_str = str(meta.get("log_path") or "")
                last_size = int(meta.get("last_log_size", -1))
                last_change_at = float(meta.get("last_log_change_at") or started_at or now)
                if log_path_str:
                    lp = Path(log_path_str)
                    if lp.is_file():
                        try:
                            st_log = lp.stat()
                            if st_log.st_size != last_size:
                                meta["last_log_size"] = st_log.st_size
                                meta["last_log_change_at"] = now
                                last_change_at = now
                        except OSError:
                            pass
                silent_sec = now - last_change_at
                if silent_sec >= bg_cmd_silent_sec:
                    stalled_bg_cmds.append(
                        {
                            "task_id": btid,
                            "silent_sec": int(silent_sec),
                            "age_sec": int(age),
                            "desc": meta.get("desc") or "",
                        }
                    )
                else:
                    has_healthy_awaited_cmd = True

            ws["pending_bg_tasks"] = pending_bg
            has_legit_idle_shield = has_active_timer or has_active_jenkins_watch or has_healthy_awaited_cmd

            made_code_progress = int(delta.get("project_write_count") or 0) > 0
            last_code_edit_step = int(delta.get("last_project_write_step", -1))
            made_any_progress = made_disk_progress or made_code_progress

            if made_disk_progress:
                ws["last_report_mtime"] = rep_mtime
                ws["last_timeline_mtime"] = tl_mtime
            if made_any_progress:
                ws["last_progress_step"] = max(ws["last_progress_step"], ws["last_step_index"])
                ws["nudge_count"] = 0

            # Track compactions in rolling window using real event timestamps when available.
            # Real progress (task workspace docs or project code edits) resets prior compactions
            # so productive long-running feature sessions are not misclassified as amnesia spin loops.
            comp_ts = [float(x) for x in ws.get("compaction_timestamps") or [] if (now - float(x)) <= comp_window]
            comp_events = delta.get("compaction_events")
            if comp_events is None:
                comp_events = [
                    {"step_index": ws["last_step_index"], "ts": now}
                    for _ in range(int(delta.get("new_compactions") or 0))
                ]
            if made_any_progress:
                comp_ts = []
                if (not made_disk_progress) and last_code_edit_step >= 0:
                    for cev in comp_events:
                        cev_si = int(cev.get("step_index", -1))
                        cev_ts = float(cev["ts"]) if cev.get("ts") is not None else now
                        if cev_si > last_code_edit_step and (now - cev_ts) <= comp_window:
                            comp_ts.append(cev_ts)
            else:
                for cev in comp_events:
                    cev_ts = float(cev["ts"]) if cev.get("ts") is not None else now
                    if (now - cev_ts) <= comp_window:
                        comp_ts.append(cev_ts)
            ws["compaction_timestamps"] = comp_ts

            # Check waitingSteps (approval / ask_question card stuck waiting on human)
            waiting_info: Optional[Tuple[str, str]] = None
            if inspected_waiting and inspected_waiting.get("key"):
                waiting_info = (str(inspected_waiting["key"]), str(inspected_waiting.get("kind") or "approval"))
            elif cid in sessions_by_cid and isinstance(sessions_by_cid[cid].get("waiting"), dict):
                sw = sessions_by_cid[cid]["waiting"]
                if sw.get("key"):
                    waiting_info = (str(sw["key"]), str(sw.get("kind") or "approval"))
            elif cid in trajs:
                waiting_info = extract_waiting_key(trajs.get(cid) or {})
            elif run_state == "WAITING_APPROVAL":
                waiting_info = (f"{cid}:waiting:{ws['last_step_index']}", "approval")
            if waiting_info:
                wkey, wkind = waiting_info
                if ws["waiting_key"] != wkey:
                    ws["waiting_key"] = wkey
                    ws["waiting_since"] = now
                    ws["waiting_alerted"] = 0
                elif not ws["waiting_alerted"] and (now - ws["waiting_since"]) >= waiting_alert_sec:
                    ok = self.feishu_alert_fn(
                        level="DECISION",
                        title=f"会话 {tid} 等待操作超时 ({wkind})",
                        body=(
                            f"任务 `{tid}` (`{cid[:8]}`) 在交互步骤 (`{wkind}`) 已等待超过 "
                            f"{int(now - ws['waiting_since'])} 秒，请确认或回复以防长时间卡住。"
                        ),
                        dedup_key=f"coord:waiting:{wkey}",
                        task_dir=str(task_dir) if task_dir else "",
                        conv_id=cid,
                        skip_if_watched=True,
                    )
                    if ok:
                        ws["waiting_alerted"] = 1
                        stats["feishu_alerts"] += 1
                self.store.save_watchdog_state(ws)
                continue
            else:
                ws["waiting_key"] = ""
                ws["waiting_since"] = 0.0
                ws["waiting_alerted"] = 0

            # Active watchdogs apply to ACTIVE tasks; Watchdog C MUST NEVER skip any task holding a live lease
            # (even if its phase/status was left in WAITING_USER before acquiring/reusing a lease).
            holds_lease = cid in active_leases_by_conv
            is_queued = cid in queued_convs
            is_active_task = str(t.get("status") or "").upper() == "ACTIVE"
            if not is_active_task and not holds_lease:
                ws["idle_with_lease_since"] = 0.0
                ws["missed_sched_flag"] = 0
                self.store.save_watchdog_state(ws)
                continue

            # Watchdog A: Forbidden offline .uasset binary parsing detected
            if delta.get("offline_uasset_hits"):
                esc_key = f"uasset_parse:{cid}:{ws['last_step_index']}"
                if ws["last_escalated_key"] != esc_key:
                    ws["last_escalated_key"] = esc_key
                    ws["last_escalated_at"] = now
                    if can_send:
                        try:
                            br.send_message(
                                cid,
                                "[RA Coordinator Guard] 检测到尝试离线二进制解析 `.uasset`/`.umap`。"
                                "请立即停止离线解析，将已有结论写入 `report.md`，并通过 `ra_coord.py acquire --mode READ_ONLY_MCP` 排队等待在线 `ue-mcp` 查询。",
                                steer=use_steer,
                            )
                        except Exception:
                            pass
                    self.store.record_event(
                        "WATCHDOG_OFFLINE_UASSET",
                        f"Task {tid} attempted offline .uasset binary parsing",
                        task_id=tid,
                        conv_id=cid,
                        payload={"samples": delta["offline_uasset_hits"][:3]},
                        handled=0,
                    )
                    stats["escalations"] += 1

            # Watchdog B: Compaction amnesia loop or runaway steps without workspace/code/heartbeat progress
            steps_since_progress = (
                (ws["last_step_index"] - ws["last_progress_step"])
                if (ws["last_step_index"] >= 0 and ws["last_progress_step"] >= 0)
                else 0
            )
            in_compaction_loop = (
                len(comp_ts) >= comp_limit
                and (not made_any_progress)
                and steps_since_progress >= comp_min_steps
            )
            in_step_burst = steps_since_progress >= spin_steps
            if is_active_task and (in_compaction_loop or in_step_burst) and run_state == "RUNNING":
                reason_tag = "compaction_loop" if in_compaction_loop else "step_burst"
                esc_key = f"{reason_tag}:{cid}:{len(comp_ts)}:{steps_since_progress // max(1, spin_steps)}"
                if ws["last_escalated_key"] != esc_key and (now - ws["last_escalated_at"]) >= 180:
                    ws["last_escalated_key"] = esc_key
                    ws["last_escalated_at"] = now
                    if can_send and (steps_since_progress >= spin_emergency or in_compaction_loop):
                        try:
                            br.send_message(
                                cid,
                                f"[RA Coordinator Guard] 检测到疑似空转（近 {steps_since_progress} 步无工作区文件/代码写入/heartbeat 进展，"
                                f"窗口内连续无进展压缩 {len(comp_ts)} 次）。请立刻收束当前思路，把阶段性发现写入 `report.md` 并调用 `ra_coord.py heartbeat`。",
                                steer=use_steer,
                            )
                        except Exception:
                            pass
                    self.store.record_event(
                        "WATCHDOG_SPIN_SUSPECTED",
                        f"Task {tid} suspected spin ({reason_tag}: {steps_since_progress} steps without progress, {len(comp_ts)} compactions)",
                        task_id=tid,
                        conv_id=cid,
                        payload={
                            "reason": reason_tag,
                            "steps_since_progress": steps_since_progress,
                            "compactions_in_window": len(comp_ts),
                        },
                        handled=0,
                    )
                    stats["escalations"] += 1

            # Watchdog C: Leaked/stalled background run_command OR genuine silent IDLE
            if has_legit_idle_shield or run_state == "RUNNING":
                ws["missed_sched_flag"] = 0

            # Sub-case C1: Awaited non-timer background run_command has produced no log output for >= bg_cmd_silent_sec
            if stalled_bg_cmds and run_state == "IDLE" and (not is_queued):
                stalled = stalled_bg_cmds[0]
                if can_send and ws["nudge_count"] < max_nudges and (now - ws["last_nudge_at"]) >= 90:
                    try:
                        res = br.send_message(
                            cid,
                            f"[RA Coordinator Watchdog] 检测到后台命令 `{stalled['task_id']}` 已连续 "
                            f"{stalled['silent_sec']}s 无任何日志输出（疑似卡死或后台任务泄露：{stalled['desc']}）。"
                            f"请立即调用 `manage_task(status/kill)`（或对应后台任务工具）检查并清理该后台任务，避免长期卡住或占用租约。",
                            steer=use_steer,
                        )
                        if res.get("ok") and res.get("delivered", True):
                            ws["nudge_count"] += 1
                            ws["last_nudge_at"] = now
                            self.store.record_event(
                                "AUTO_NUDGE_BG_STALL",
                                f"Auto-nudged task {tid} for silent background command {stalled['task_id']} ({stalled['silent_sec']}s silent)",
                                task_id=tid,
                                conv_id=cid,
                                payload=stalled,
                                handled=1,
                            )
                            stats["nudges"] += 1
                    except Exception as ex:
                        self.logger.warning("BG-stall nudge failed for %s: %s", cid[:8], ex)
                elif (not can_send or ws["nudge_count"] >= max_nudges) and (now - ws["last_escalated_at"]) >= 180:
                    ws["last_escalated_key"] = f"bg_stall:{cid}:{stalled['task_id']}"
                    ws["last_escalated_at"] = now
                    self.store.record_event(
                        "WATCHDOG_BG_TASK_STALLED",
                        f"Task {tid} has leaked/hung background command {stalled['task_id']} ({stalled['silent_sec']}s silent, holds_lease={holds_lease})",
                        task_id=tid,
                        conv_id=cid,
                        payload={"stalled": stalled, "holds_lease": holds_lease, "lease": active_leases_by_conv.get(cid)},
                        handled=0,
                    )
                    stats["escalations"] += 1
            elif run_state == "IDLE" and (not is_queued) and (not has_legit_idle_shield):
                if step_advanced:
                    # Worker just finished a step this tick -> persist whether prose looked like missed schedule
                    # and start fresh confirmation window instead of firing immediately.
                    ws["missed_sched_flag"] = 1 if delta.get("looks_like_missed_schedule") else 0
                    ws["idle_with_lease_since"] = now
                    ws["nudge_count"] = 0
                else:
                    missed_sched = bool(delta.get("looks_like_missed_schedule")) or bool(ws.get("missed_sched_flag"))
                    if holds_lease or missed_sched:
                        if ws["idle_with_lease_since"] <= 0:
                            ws["idle_with_lease_since"] = now
                        idle_age = now - ws["idle_with_lease_since"]
                        required_wait = missed_sched_grace if missed_sched else idle_lease_sec
                        if idle_age >= required_wait:
                            # Double-check live runState right before nudging to avoid racing a waking timer
                            still_idle = True
                            if can_inspect:
                                try:
                                    recheck = br.inspect_session(cid)
                                    if recheck.get("ok") and str(recheck.get("run_state") or "") != "IDLE":
                                        still_idle = False
                                except (AgentBridgeError, AntigravityError):
                                    pass
                            if not still_idle:
                                ws["idle_with_lease_since"] = 0.0
                                ws["missed_sched_flag"] = 0
                            elif can_send and ws["nudge_count"] < max_nudges and (now - ws["last_nudge_at"]) >= 90:
                                lease_desc = (
                                    f"持续 IDLE {int(idle_age)}s 且仍持有 `{active_leases_by_conv[cid]['resource_mode']}` 租约 ({active_leases_by_conv[cid]['lease_id']})"
                                    if holds_lease
                                    else f"无活跃定时器且持续 IDLE {int(idle_age)}s（疑似漏设 schedule）"
                                )
                                try:
                                    res = br.send_message(
                                        cid,
                                        f"[RA Coordinator Watchdog] 检测到任务 `{tid}` 异常静默（{lease_desc}）。"
                                        f"请立即查验状态并继续推进；若等待异步 PIE 剧本请设置唤醒或继续轮询，"
                                        f"若阶段已完成或需用户裁决请更新 phase 并释放租约。",
                                        steer=use_steer,
                                    )
                                    if res.get("ok") and res.get("delivered", True):
                                        ws["nudge_count"] += 1
                                        ws["last_nudge_at"] = now
                                        self.store.record_event(
                                            "AUTO_NUDGE",
                                            f"Auto-nudged IDLE task {tid} (#{ws['nudge_count']}: {lease_desc})",
                                            task_id=tid,
                                            conv_id=cid,
                                            handled=1,
                                        )
                                        stats["nudges"] += 1
                                except Exception as ex:
                                    self.logger.warning("Auto-nudge failed for %s: %s", cid[:8], ex)
                            elif (not can_send or ws["nudge_count"] >= max_nudges) and (now - ws["last_escalated_at"]) >= 180:
                                ws["last_escalated_key"] = f"idle_stuck:{cid}:{ws['nudge_count']}"
                                ws["last_escalated_at"] = now
                                self.store.record_event(
                                    "WATCHDOG_IDLE_STUCK",
                                    f"Task {tid} remains IDLE after {ws['nudge_count']} auto-nudges (holds_lease={holds_lease})",
                                    task_id=tid,
                                    conv_id=cid,
                                    payload={"holds_lease": holds_lease, "lease": active_leases_by_conv.get(cid)},
                                    handled=0,
                                )
                                stats["escalations"] += 1
                    else:
                        ws["idle_with_lease_since"] = 0.0
            else:
                ws["idle_with_lease_since"] = 0.0
                if run_state == "RUNNING" and step_advanced:
                    ws["nudge_count"] = 0

            self.store.save_watchdog_state(ws)

        return stats

    # ---- Step 4: Lazy-Wake Fallback Manager Agent ----

    def _build_manager_escalation_prompt(self, events: List[Dict[str, Any]], is_initial: bool) -> str:
        lines: List[str] = []
        if is_initial:
            lines.extend(
                [
                    "你是 `ra-task-pipeline` 的**保底调度大脑（Fallback Manager Agent）**，仅因常规自动化协调脚本遇到无法自动裁决的异常/冲突才被 Sidecar 按需拉起。",
                    f"请先用 `read_file` 阅读运行手册：`{MANAGER_RUNBOOK_PATH}`，再运行 `{python_cli_prefix()} \"{RA_COORD_PATH}\" board --json` 获取全局现场。",
                    "",
                    "### 本次触发拉起的异常事件",
                ]
            )
        else:
            lines.append("[RA Coordinator] 收到新的需保底裁决事件（请结合 `ra_coord.py board --json` 处理）：")

        for ev in events:
            lines.append(
                f"- **#{ev['event_id']} `{ev['kind']}`** (task=`{ev.get('task_id') or '-'}`, conv=`{(ev.get('conv_id') or '-')[:8]}`): "
                f"{ev.get('summary')}\n  payload: `{json.dumps(ev.get('payload') or {}, ensure_ascii=False)[:600]}`"
            )
        lines.append("")
        lines.append("处理完本批异常后，若无待续动作请直接结束本轮进入 IDLE；同批次所有任务进入收尾/待裁决后，Sidecar 会自动将你归档退役。")
        return "\n".join(lines)

    def dispatch_escalations_to_manager(self) -> int:
        pending = self.store.list_unhandled_events(limit=20)
        if not pending:
            return 0

        now = self.clock_fn()
        mgr_cid = self.store.get_kv("active_manager_conv_id", "").strip()
        mgr_agent = self.store.get_kv("active_manager_agent_kind", "").strip()
        need_spawn = True
        active_mgr_br: Optional[AgentSessionBridge] = None

        if mgr_cid:
            cand_br = self.router.for_agent(mgr_agent)
            if cand_br.supports("send_message"):
                if cand_br.supports("inspect_session"):
                    try:
                        insp = cand_br.inspect_session(mgr_cid)
                        if insp.get("ok") and not bool(insp.get("archived", False)) and insp.get("run_state") != "ARCHIVED":
                            need_spawn = False
                            active_mgr_br = cand_br
                    except (AgentBridgeError, AntigravityError):
                        need_spawn = True
                else:
                    need_spawn = False
                    active_mgr_br = cand_br

        try:
            if need_spawn:
                pref_agent = ""
                for ev in pending:
                    pref_agent = self.store.resolve_agent_kind(
                        task_id=str(ev.get("task_id") or ""),
                        conv_id=str(ev.get("conv_id") or ""),
                    )
                    if pref_agent:
                        break
                chosen_agent, spawn_br = self.router.select_manager_bridge(pref_agent)
                if spawn_br is None:
                    return 0
                prompt = self._build_manager_escalation_prompt(pending, is_initial=True)
                model = str(self.cfg.get("manager_model") or "pro").strip()
                created = spawn_br.create_session(
                    cwd=str(self.cfg.get("project_root") or ""),
                    title="[RA Manager] 批处理保底调度",
                    model=model,
                    tags=["ra-task-pipeline", "ra-manager"],
                    prompt_text=prompt,
                )
                mgr_cid = str(created.get("conv_id") or "")
                if not mgr_cid:
                    raise AgentBridgeError("create_session returned empty conv_id")
                self.store.set_kv("active_manager_conv_id", mgr_cid)
                self.store.set_kv("active_manager_agent_kind", chosen_agent)
                self.store.set_kv("manager_spawned_at", str(now))
                self.store.delete_kv("batch_settled_since")
                self.store.record_event(
                    "MANAGER_SPAWN",
                    f"Lazy-spawned fallback Manager Agent {mgr_cid[:8]} ({chosen_agent or spawn_br.driver_name}) for {len(pending)} escalation(s)",
                    conv_id=mgr_cid,
                    payload={"event_ids": [e["event_id"] for e in pending], "agent_kind": chosen_agent},
                    handled=1,
                )
                self.logger.info("Spawned fallback Manager Agent %s (%s) for %d events", mgr_cid[:8], chosen_agent or spawn_br.driver_name, len(pending))
            else:
                assert active_mgr_br is not None
                prompt = self._build_manager_escalation_prompt(pending, is_initial=False)
                active_mgr_br.send_message(mgr_cid, prompt, steer=active_mgr_br.live_steer())
                self.store.delete_kv("batch_settled_since")
                self.logger.info("Forwarded %d escalations to active Manager Agent %s", len(pending), mgr_cid[:8])

            self.store.mark_events_handled([int(e["event_id"]) for e in pending])
            return len(pending)
        except Exception as ex:
            self.logger.error("Failed dispatching escalations to Manager Agent: %s", ex)
            return 0

    # ---- Step 5: Auto-Retire Manager When Batch Settles ----

    def evaluate_manager_retirement(self, *, force: bool = False) -> bool:
        mgr_cid = self.store.get_kv("active_manager_conv_id", "").strip()
        if not mgr_cid:
            self.store.delete_kv("batch_settled_since")
            return False

        now = self.clock_fn()
        board = self.store.get_board(include_closed=False)
        active_leases = board.get("active_leases") or []
        lease_queue = board.get("lease_queue") or []
        tasks = board.get("tasks") or []
        unhandled = self.store.list_unhandled_events(limit=1)

        if not force:
            if active_leases or lease_queue or unhandled:
                self.store.delete_kv("batch_settled_since")
                return False

            waiting_grace = self._cfg_int("manager_waiting_retire_grace_sec", 0)
            if tasks and waiting_grace <= 0:
                # Tasks still exist (e.g. BLOCKED_OR_DECISION / CLOSEOUT_WAIT) -> keep Manager alive (0 tokens while IDLE) until all tasks unregister/close
                self.store.delete_kv("batch_settled_since")
                return False

            # When waiting_grace > 0 and non-closed tasks exist, require all of them to be WAITING_USER and IDLE
            for t in tasks:
                if t.get("status") == "ACTIVE":
                    self.store.delete_kv("batch_settled_since")
                    return False
                tbr = self.router.for_task(t)
                if tbr.supports("inspect_session") and t.get("conv_id"):
                    try:
                        c = tbr.inspect_session(t["conv_id"])
                        if c.get("ok") and str(c.get("run_state") or "") == "RUNNING":
                            self.store.delete_kv("batch_settled_since")
                            return False
                    except (AgentBridgeError, AntigravityError):
                        pass

            # Manager itself must be IDLE (never archive mid-turn!)
            mgr_agent = self.store.get_kv("active_manager_agent_kind", "").strip()
            mgr_br = self.router.for_agent(mgr_agent)
            if mgr_br.supports("inspect_session"):
                try:
                    mconv = mgr_br.inspect_session(mgr_cid)
                    if mconv.get("ok"):
                        if bool(mconv.get("archived", False)) or mconv.get("run_state") == "ARCHIVED":
                            # Already archived externally -> clean state immediately
                            self.store.delete_kv("active_manager_conv_id")
                            self.store.delete_kv("active_manager_agent_kind")
                            self.store.delete_kv("manager_spawned_at")
                            self.store.delete_kv("batch_settled_since")
                            return True
                        if str(mconv.get("run_state") or "") == "RUNNING":
                            self.store.delete_kv("batch_settled_since")
                            return False
                except (AgentBridgeError, AntigravityError) as ex:
                    if "404" in str(ex) or "not_found" in str(ex).lower():
                        self.store.delete_kv("active_manager_conv_id")
                        self.store.delete_kv("active_manager_agent_kind")
                        self.store.delete_kv("manager_spawned_at")
                        self.store.delete_kv("batch_settled_since")
                        return True
                    return False

            settled_since = float(self.store.get_kv("batch_settled_since", "0") or 0)
            if settled_since <= 0:
                self.store.set_kv("batch_settled_since", str(now))
                return False
            grace = waiting_grace if tasks else self._cfg_int("manager_retire_grace_sec", 180)
            if (now - settled_since) < grace:
                return False

        # Archive batch summary and retire Manager conversation
        ts_label = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        summary_path = self.batch_history_dir / f"batch_{ts_label}_{mgr_cid[:8]}.json"
        snapshot = {
            "retired_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "manager_conv_id": mgr_cid,
            "forced": bool(force),
            "tasks_snapshot": tasks,
            "recent_events": self.store.recent_events(limit=30),
        }
        summary_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        archived_ok = False
        mgr_agent = self.store.get_kv("active_manager_agent_kind", "").strip()
        mgr_br = self.router.for_agent(mgr_agent)
        if mgr_br.supports("archive_session"):
            try:
                res = mgr_br.archive_session(mgr_cid, reason="batch settled")
                archived_ok = bool(res.get("ok"))
            except (AgentBridgeError, AntigravityError) as ex:
                self.logger.warning("Failed archiving Manager %s: %s", mgr_cid[:8], ex)

        self.store.delete_kv("active_manager_conv_id")
        self.store.delete_kv("active_manager_agent_kind")
        self.store.delete_kv("manager_spawned_at")
        self.store.delete_kv("batch_settled_since")
        self.store.record_event(
            "MANAGER_RETIRE",
            f"Retired & archived Manager Agent {mgr_cid[:8]} (batch settled; history={summary_path.name})",
            conv_id=mgr_cid,
            payload={"archived_via_rpc": archived_ok, "history_file": str(summary_path)},
            handled=1,
        )
        self.logger.info("Retired fallback Manager Agent %s (archived=%s)", mgr_cid[:8], archived_ok)
        return True

    # ---- Step 6: Event-Outbox Task Status Push ----

    def _format_coord_event_for_feishu(
        self, ev: Dict[str, Any], task_map: Dict[str, Dict[str, Any]]
    ) -> Tuple[str, str]:
        kind = str(ev.get("kind") or "").upper()
        tid = str(ev.get("task_id") or "")
        task = task_map.get(tid) or {}
        jira_key = str((ev.get("payload") or {}).get("jira_key") or task.get("jira_key") or "").strip()
        cid = str(ev.get("conv_id") or task.get("conv_id") or "").strip()
        payload = ev.get("payload") or {}
        label = f"`{jira_key}` (`{tid}`)" if jira_key and jira_key.lower() not in tid.lower() else f"`{tid or '-'}`"
        conv_tag = f" · 会话 `{cid[:8]}`" if cid else ""

        if kind == "TASK_REGISTER":
            phase = str(payload.get("phase") or task.get("phase") or "INTAKE")
            icon = PHASE_ICONS.get(phase.upper(), "🆕")
            summary = str(payload.get("summary") or task.get("summary") or "").strip()
            line = f"{icon} **新任务登记**：{label} · 阶段 `{phase}`{conv_tag}"
            if summary:
                line += f"\n  · {summary[:160]}"
            return line, cid

        if kind == "TASK_PHASE_CHANGE":
            old_p = str(payload.get("old_phase") or "-")
            new_p = str(payload.get("new_phase") or task.get("phase") or "-")
            icon = PHASE_ICONS.get(new_p.upper(), "🔄")
            summary = str(payload.get("summary") or task.get("summary") or "").strip()
            line = f"{icon} **阶段变更**：{label} · `{old_p}` → `{new_p}`{conv_tag}"
            if summary:
                line += f"\n  · {summary[:160]}"
            return line, cid

        if kind == "TASK_CLOSE":
            phase = str(task.get("phase") or "CLOSED")
            line = f"🏁 **任务关闭**：{label} · 终态 `{phase}`{conv_tag}"
            return line, cid

        return f"• **`{kind}`** {label}{conv_tag}：{ev.get('summary') or ''}", cid

    def dispatch_feishu_notifications(self) -> int:
        cursor_raw = self.store.get_kv("feishu_last_event_id", "").strip()
        if not cursor_raw:
            self.store.set_kv("feishu_last_event_id", str(self.store.get_max_event_id()))
            return 0

        if not bool(self.cfg.get("feishu_coord_notify_enabled", True)):
            return 0

        try:
            after_id = int(cursor_raw)
        except ValueError:
            after_id = self.store.get_max_event_id()
            self.store.set_kv("feishu_last_event_id", str(after_id))
            return 0

        now = self.clock_fn()
        fail_at = float(self.store.get_kv("feishu_notify_last_fail_at", "0") or 0)
        if fail_at > 0 and (now - fail_at) < 60:
            return 0

        events = self.store.list_events_after(after_id, limit=50)
        if not events:
            return 0

        max_seen_id = max(int(e["event_id"]) for e in events)
        raw_kinds = self.cfg.get("feishu_coord_notify_events")
        if isinstance(raw_kinds, list):
            allowed_kinds = {str(k).strip().upper() for k in raw_kinds if str(k).strip()}
        else:
            allowed_kinds = set(DEFAULT_FEISHU_NOTIFY_EVENTS)

        matched = [
            e
            for e in events
            if str(e.get("kind") or "").upper() in allowed_kinds
            and not bool((e.get("payload") or {}).get("feishu_handled"))
        ]
        if not matched:
            self.store.set_kv("feishu_last_event_id", str(max_seen_id))
            return 0

        board = self.store.get_board(include_closed=True)
        task_map = {str(t.get("task_id") or ""): t for t in (board.get("tasks") or [])}

        lines: List[str] = []
        cids: List[str] = []
        for ev in matched:
            line, cid = self._format_coord_event_for_feishu(ev, task_map)
            lines.append(line)
            if cid and cid not in cids:
                cids.append(cid)

        if len(matched) == 1:
            ev0 = matched[0]
            tid0 = str(ev0.get("task_id") or "任务")
            kind0 = str(ev0.get("kind") or "").upper()
            p0 = ev0.get("payload") or {}
            if kind0 == "TASK_PHASE_CHANGE":
                title = f"{tid0} → {p0.get('new_phase') or ''}".strip()
            elif kind0 == "TASK_REGISTER":
                title = f"新任务 {tid0} ({p0.get('phase') or 'INTAKE'})"
            elif kind0 == "TASK_CLOSE":
                title = f"{tid0} 已关闭"
            else:
                title = f"{tid0} 调度更新"
        else:
            title = f"{len(matched)} 项任务状态更新"

        default_bridge_db = (
            Path.home() / ".gemini" / "antigravity" / "sidecar_data" / "feishu-bridge" / "bridge" / "data" / "bridge.sqlite"
        )
        bridge_db_path = Path(str(self.cfg.get("bridge_db_path") or default_bridge_db))
        has_bridge = (not self.is_standalone()) and bridge_db_path.is_file()
        footer_cid = cids[0] if len(cids) == 1 else ""
        if len(cids) > 1:
            if has_bridge:
                lines.append("\n> 发 `/coord` 查看完整调度看板，或发 `/use <会话短ID>` 接入对应会话。")
            else:
                lines.append("\n> 可打开本机独立看门狗看板 (`monitor.bat`) 查看完整调度状态。")
        elif not footer_cid:
            if has_bridge:
                lines.append("\n> 发 `/coord` 查看完整调度看板。")
            else:
                lines.append("\n> 可打开本机独立看门狗看板 (`monitor.bat`) 查看完整调度状态。")

        body = "\n".join(lines)
        dedup_key = f"coord:events:{events[0]['event_id']}-{max_seen_id}"
        try:
            ok = self.feishu_alert_fn(
                level="STATUS",
                title=title,
                body=body,
                dedup_key=dedup_key,
                task_dir="",
                conv_id=footer_cid,
                skip_if_watched=False,
            )
        except Exception as ex:
            self.logger.warning("Feishu task status notification raised error: %s", ex)
            ok = False

        if ok:
            self.store.set_kv("feishu_last_event_id", str(max_seen_id))
            self.store.delete_kv("feishu_notify_last_fail_at")
            return len(matched)

        self.store.set_kv("feishu_notify_last_fail_at", str(now))
        self.logger.warning("Failed sending Feishu task status notification up to event_id=%s", max_seen_id)
        return 0

    def process_pending_session_archives(self) -> List[str]:
        """Archive user-confirmed completed/aborted worker conversations once they settle to IDLE."""
        pending = self.store.list_pending_session_archives()
        if not pending or not self.router.any_supports("archive_session"):
            return []

        now = self.clock_fn()
        grace = max(0, self._cfg_int("session_archive_idle_grace_sec", 5))
        archived: List[str] = []

        for req in pending:
            cid = str(req.get("conv_id") or "").strip()
            tid = str(req.get("task_id") or "").strip()
            akind = str(req.get("agent_kind") or "").strip()
            reason = str(req.get("reason") or "").strip()
            if not cid:
                continue

            br = self.router.for_agent(akind)
            if not br.supports("archive_session"):
                continue
            can_inspect = br.supports("inspect_session")

            gate = self.store.check_session_archivable(cid)
            if not gate.get("ok"):
                self.store.mark_session_archive_result(
                    conv_id=cid,
                    status="CANCELLED",
                    task_id=tid,
                    reason=reason,
                    error="; ".join(gate.get("errors") or ["session no longer archivable"]),
                    via="sidecar",
                )
                self.logger.info("Cancelled pending archive for %s: %s", cid[:8], gate.get("errors"))
                continue

            req_at = float(req.get("requested_at") or 0.0)
            if grace > 0 and req_at > 0 and now >= req_at and (now - req_at) < grace:
                continue

            if can_inspect:
                try:
                    insp = br.inspect_session(cid)
                except (AgentBridgeError, AntigravityError) as ex:
                    err_txt = str(ex)
                    if "404" in err_txt or "not_found" in err_txt.lower():
                        self.store.mark_session_archive_result(
                            conv_id=cid,
                            status="ARCHIVED",
                            task_id=tid,
                            reason=reason,
                            error="conversation already gone (404)",
                            via="sidecar",
                        )
                        archived.append(cid)
                    else:
                        self.store.mark_session_archive_result(
                            conv_id=cid,
                            status="RETRY",
                            task_id=tid,
                            reason=reason,
                            error=err_txt,
                            via="sidecar",
                        )
                        self.logger.warning("Failed inspecting pending-archive conv %s: %s", cid[:8], ex)
                    continue

                if insp.get("ok"):
                    if bool(insp.get("archived", False)) or insp.get("run_state") == "ARCHIVED":
                        self.store.mark_session_archive_result(
                            conv_id=cid,
                            status="ARCHIVED",
                            task_id=tid,
                            reason=reason,
                            via="external_already_archived",
                        )
                        archived.append(cid)
                        continue
                    if str(insp.get("run_state") or "") == "RUNNING":
                        # Never archive mid-turn; wait until the conversation finishes replying & goes IDLE
                        continue

            try:
                res = br.archive_session(cid, reason=reason)
                if not res.get("ok"):
                    raise AgentBridgeError(str(res.get("error") or "archive_session returned ok=false"))
                self.store.mark_session_archive_result(
                    conv_id=cid,
                    status="ARCHIVED",
                    task_id=tid,
                    reason=reason,
                    via="sidecar",
                )
                archived.append(cid)
                self.logger.info("Archived settled task conversation %s (task=%s, agent=%s)", cid[:8], tid or "-", akind or br.driver_name)
            except (AgentBridgeError, AntigravityError) as ex:
                self.store.mark_session_archive_result(
                    conv_id=cid,
                    status="RETRY",
                    task_id=tid,
                    reason=reason,
                    error=str(ex),
                    via="sidecar",
                )
                self.logger.warning("Failed archiving task conversation %s: %s", cid[:8], ex)

        return archived

    def reap_idle_agent_editors(self) -> List[int]:
        reap_sec = self._cfg_int("agent_editor_idle_reap_sec", 120)
        if reap_sec <= 0:
            self.store.delete_kv("idle_agent_editors_since")
            return []

        check = self.store.list_reapable_agent_editors()
        if check.get("reason") != "no_active_tasks" or not check.get("eligible"):
            self.store.delete_kv("idle_agent_editors_since")
            return []

        now = self.clock_fn()
        since = float(self.store.get_kv("idle_agent_editors_since", "0") or 0)
        if since <= 0:
            self.store.set_kv("idle_agent_editors_since", str(now))
            return []
        if (now - since) < reap_sec:
            return []

        res = cleanup_idle_agent_editors(
            self.store,
            reason=f"idle_reap_{reap_sec}s",
            kill_fn=self.editor_kill_fn,
        )
        closed = list(res.get("closed_pids") or [])
        if closed:
            self.logger.info("Auto-closed idle agent Editor PID(s): %s", closed)
            self.store.delete_kv("idle_agent_editors_since")
        for err in res.get("errors") or []:
            self.logger.warning("Failed auto-closing agent Editor: %s", err)
        return closed

    def dispatch_standalone_escalation_alerts(self) -> int:
        """In standalone (non-AGY) mode, surface unhandled conflict/blocker events to Feishu and mark handled."""
        pending = self.store.list_unhandled_events(limit=20)
        if not pending:
            return 0
        eids = [int(ev["event_id"]) for ev in pending]
        lines = [
            f"- **#{ev['event_id']} `{ev['kind']}`** (task=`{ev.get('task_id') or '-'}`): {ev.get('summary') or ''}"
            for ev in pending
        ]
        if bool(self.cfg.get("feishu_notify_enabled", True)):
            try:
                self.feishu_alert_fn(
                    level="BLOCKER",
                    title=f"RA Coordinator 检测到 {len(pending)} 项并发冲突/阻塞（Standalone 模式）",
                    body="\n".join(lines) + "\n\n> 运行 `py -3 ra_coord.py board` 查看详情并手动处置。",
                    dedup_key=f"coord:standalone_esc:{eids[0]}-{eids[-1]}",
                    task_dir="",
                    conv_id="",
                    skip_if_watched=False,
                )
            except Exception as ex:
                self.logger.warning("Standalone escalation Feishu alert failed: %s", ex)
        self.store.mark_events_handled(eids)
        return len(eids)

    # ---- Main Tick ----

    def tick(self, *, force_editor_probe: bool = False) -> Dict[str, Any]:
        now = self.clock_fn()
        standalone = self.is_standalone()
        self.store.set_kv("daemon_heartbeat_at", str(now))
        self.store.set_kv("daemon_pid", str(os.getpid()))
        self.store.set_kv("daemon_mode", "standalone" if standalone else "agy")

        try:
            self.router.refresh(self.cfg)
            self.bridge = self.router.for_agent("")
            all_bs = self.router.all_statuses()
            self.store.set_kv("agent_bridges_status", json.dumps(all_bs, ensure_ascii=False))
            self.store.set_kv("agent_bridge_status", json.dumps(self.router.primary_status(), ensure_ascii=False))
        except Exception:
            pass

        probe = self.reconcile_editor_telemetry(force=force_editor_probe)
        wd_stats = self._run_watchdog_on_tasks()
        promoted = self.promote_and_wake_waiters()
        _, mgr_br = self.router.select_manager_bridge()
        if mgr_br is not None:
            dispatched = self.dispatch_escalations_to_manager()
            retired = self.evaluate_manager_retirement(force=False)
        else:
            dispatched = self.dispatch_standalone_escalation_alerts()
            retired = False
        archived_sessions = self.process_pending_session_archives()
        reaped_editors = self.reap_idle_agent_editors()
        notified = self.dispatch_feishu_notifications()
        if notified:
            self.store.set_kv("daemon_heartbeat_at", str(self.clock_fn()))

        return {
            "ts": now,
            "mode": "standalone" if standalone else "agy",
            "editor_probed": probe is not None,
            "watchdog": wd_stats,
            "promoted_count": len(promoted),
            "escalations_dispatched": dispatched,
            "manager_retired": retired,
            "archived_sessions": archived_sessions,
            "reaped_editors": reaped_editors,
            "feishu_notified": notified,
        }
