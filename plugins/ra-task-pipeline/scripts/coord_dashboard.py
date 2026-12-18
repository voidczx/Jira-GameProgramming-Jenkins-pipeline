#!/usr/bin/env python3
"""Zero-dependency local WebGUI dashboard for RA Task Coordinator (AGY Sidecar & Standalone Daemon).

Uses Python 3 standard library only (`http.server` + embedded SPA).
Binds strictly to 127.0.0.1 with a per-launch random CSRF session token on all POST endpoints.
"""

from __future__ import annotations

import argparse
import datetime
import http.server
import json
import os
from pathlib import Path
import secrets
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse
import webbrowser

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
COORDINATOR_DIR = PLUGIN_ROOT / "sidecars" / "coordinator"
for p in (SCRIPT_DIR, COORDINATOR_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from common import DEFAULT_COORDINATOR_DB, configure_utf8_stdio, load_plugin_config  # noqa: E402
from store import ANOMALY_EVENT_KINDS, CoordinatorStore, LEASE_EVENT_KINDS  # noqa: E402


_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def resolve_console_python_exe() -> str:
    """Return console python.exe even when invoked under pythonw.exe on Windows."""
    cur = Path(sys.executable)
    if os.name == "nt" and cur.name.lower() == "pythonw.exe":
        cand = cur.with_name("python.exe")
        if cand.is_file():
            return str(cand)
    return str(cur)


def resolve_windowless_python_exe() -> str:
    """Return pythonw.exe next to python.exe on Windows if present, else current python."""
    cur = Path(sys.executable)
    if os.name == "nt":
        if cur.name.lower() == "pythonw.exe":
            return str(cur)
        cand = cur.with_name("pythonw.exe")
        if cand.is_file():
            return str(cand)
    return str(cur)


def is_windowless_process() -> bool:
    return os.name == "nt" and (
        sys.stdout is None
        or sys.stderr is None
        or Path(sys.executable).name.lower() == "pythonw.exe"
    )


def show_windowless_notice(title: str, message: str, *, is_error: bool = False) -> None:
    if not is_windowless_process():
        return
    try:
        import ctypes

        flags = 0x10 if is_error else 0x40
        ctypes.windll.user32.MessageBoxW(0, str(message), str(title), flags)
    except Exception:
        pass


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


def _read_raw_config_file(cfg_p: Path) -> Dict[str, Any]:
    """Read only the specified config.json without inheriting PLUGIN_ROOT/config.json."""
    if not cfg_p.is_file():
        return {}
    try:
        parsed = json.loads(cfg_p.read_text(encoding="utf-8-sig"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def discover_coordinator_targets(home: Optional[Path] = None, explicit_config: str = "", explicit_db: str = "") -> List[Dict[str, Any]]:
    """Discover available Coordinator instances (AGY plugin and/or Standalone core)."""
    h = home or Path.home()
    targets: List[Dict[str, Any]] = []
    seen_db = set()

    def _add(tid: str, label: str, cfg_path: Optional[Path], db_path: Path, mode_hint: str, ra_coord_py: Path, daemon_main_py: Path) -> None:
        key = os.path.normcase(str(db_path.resolve())) if db_path.parent.exists() else os.path.normcase(str(db_path))
        if key in seen_db:
            return
        seen_db.add(key)
        targets.append(
            {
                "id": tid,
                "label": label,
                "config_path": str(cfg_path) if (cfg_path and cfg_path.is_file()) else "",
                "db_path": str(db_path),
                "db_exists": db_path.is_file(),
                "mode_hint": mode_hint,
                "ra_coord_py": str(ra_coord_py),
                "daemon_main_py": str(daemon_main_py),
            }
        )

    if explicit_config or explicit_db:
        cfg_p = Path(explicit_config) if explicit_config else None
        cfg = load_plugin_config(cfg_p)
        db_p = Path(explicit_db or str(cfg.get("coordinator_db_path") or DEFAULT_COORDINATOR_DB))
        mode = str(cfg.get("coordinator_mode") or "agy")
        _add("custom", f"Current ({mode})", cfg_p, db_p, mode, SCRIPT_DIR / "ra_coord.py", COORDINATOR_DIR / "main.py")

    def _add_standalone() -> None:
        sa_root = h / ".ra-task-pipeline"
        if not sa_root.is_dir():
            return
        sa_cfg_p = sa_root / "config.json"
        sa_cfg = _read_raw_config_file(sa_cfg_p)
        sa_db = Path(str(sa_cfg.get("coordinator_db_path") or (sa_root / "data" / "coordinator.sqlite")))
        _add(
            "standalone",
            "Standalone 守护进程 (Claude / Codex / Trae)",
            sa_cfg_p if sa_cfg_p.is_file() else None,
            sa_db,
            "standalone",
            sa_root / "scripts" / "ra_coord.py",
            sa_root / "sidecars" / "coordinator" / "main.py",
        )

    def _add_agy() -> None:
        agy_root = h / ".gemini" / "config" / "plugins" / "ra-task-pipeline"
        if not agy_root.is_dir():
            return
        agy_cfg_p = agy_root / "config.json"
        agy_cfg = _read_raw_config_file(agy_cfg_p)
        agy_db = Path(
            str(
                agy_cfg.get("coordinator_db_path")
                or (h / ".gemini" / "antigravity" / "sidecar_data" / "ra-task-pipeline" / "coordinator" / "data" / "coordinator.sqlite")
            )
        )
        _add(
            "agy",
            "Antigravity (AGY) Coordinator Sidecar",
            agy_cfg_p if agy_cfg_p.is_file() else None,
            agy_db,
            "agy",
            agy_root / "scripts" / "ra_coord.py",
            agy_root / "sidecars" / "coordinator" / "main.py",
        )

    # Order the dropdown so whichever installation launched this script appears first, while always listing both!
    if ".gemini" in PLUGIN_ROOT.parts:
        _add_agy()
        _add_standalone()
    else:
        _add_standalone()
        _add_agy()

    if not targets:
        cfg = load_plugin_config()
        db_p = Path(str(cfg.get("coordinator_db_path") or DEFAULT_COORDINATOR_DB))
        mode = str(cfg.get("coordinator_mode") or "standalone")
        _add("default", f"Coordinator ({mode})", PLUGIN_ROOT / "config.json", db_p, mode, SCRIPT_DIR / "ra_coord.py", COORDINATOR_DIR / "main.py")

    return targets


def _fmt_ts(ts: Any) -> str:
    try:
        v = float(ts)
        if v <= 0:
            return "-"
        return datetime.datetime.fromtimestamp(v).strftime("%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return "-"


def read_coordinator_snapshot(target: Dict[str, Any], *, include_closed: bool = False, events_limit: int = 20) -> Dict[str, Any]:
    db_path = Path(target["db_path"])
    if not db_path.is_file():
        bridges_live: Dict[str, Any] = {}
        primary_live: Dict[str, Any] = {}
        try:
            from agent_bridge import build_bridge_router  # noqa: E402

            cfg_p = Path(str(target.get("config_path") or ""))
            t_cfg = _read_raw_config_file(cfg_p) if cfg_p.is_file() else {}
            t_cfg.setdefault("coordinator_mode", str(target.get("mode_hint") or "standalone"))
            core_r = Path(str(target.get("ra_coord_py") or "")).resolve().parent.parent
            rtr = build_bridge_router(t_cfg, core_root=core_r)
            bridges_live = rtr.all_statuses()
            primary_live = rtr.primary_status()
        except Exception:
            pass
        return {
            "ok": True,
            "initialized": False,
            "target": target,
            "daemon": {"alive": False, "pid": 0, "mode": target.get("mode_hint") or "standalone", "last_heartbeat_age_sec": None},
            "bridge": primary_live,
            "bridges": bridges_live,
            "manager": {"active_conv_id": "", "agent_kind": "", "spawned_at": 0},
            "editors": [],
            "active_leases": [],
            "lease_queue": [],
            "tasks": [],
            "file_overlaps": [],
            "pending_archives": [],
            "recent_lease_events": [],
            "recent_anomaly_events": [],
            "log_tail": [],
        }

    store = CoordinatorStore(db_path)
    board = store.get_board(include_closed=include_closed)
    d = board.get("daemon") or {}
    pid = int(d.get("pid") or 0)
    alive = bool(d.get("alive")) and (_pid_is_alive(pid) if pid > 0 else False)
    mode = store.get_kv("daemon_mode", str(target.get("mode_hint") or "agy"))
    now = time.time()

    leases = []
    for l in board.get("active_leases") or []:
        item = dict(l)
        exp = float(item.get("expires_at") or 0)
        item["ttl_remaining_sec"] = max(0, int(exp - now)) if exp > 0 else 0
        item["granted_at_fmt"] = _fmt_ts(item.get("granted_at"))
        leases.append(item)

    lease_events = []
    for ev in store.recent_events(limit=events_limit, kinds=list(LEASE_EVENT_KINDS)):
        e = dict(ev)
        e["created_at_fmt"] = _fmt_ts(e.get("created_at"))
        lease_events.append(e)

    anomaly_events = []
    for ev in store.recent_events(limit=events_limit, kinds=list(ANOMALY_EVENT_KINDS)):
        e = dict(ev)
        e["created_at_fmt"] = _fmt_ts(e.get("created_at"))
        anomaly_events.append(e)

    # Read tail of coordinator.log if present
    log_tail: List[str] = []
    for cand_log in (db_path.parent / "logs" / "coordinator.log", db_path.parent.parent / "logs" / "coordinator.log"):
        if cand_log.is_file():
            try:
                lines = cand_log.read_text(encoding="utf-8", errors="replace").splitlines()
                log_tail = lines[-30:]
            except OSError:
                pass
            break

    # Read cached per-Agent Session Bridges status (or probe live if daemon hasn't cached yet)
    bridges_status: Dict[str, Any] = {}
    raw_all_bs = store.get_kv("agent_bridges_status", "")
    if raw_all_bs:
        try:
            parsed_all = json.loads(raw_all_bs)
            if isinstance(parsed_all, dict):
                bridges_status = parsed_all
        except ValueError:
            pass

    bridge_status: Dict[str, Any] = {}
    raw_bs = store.get_kv("agent_bridge_status", "")
    if raw_bs:
        try:
            parsed_bs = json.loads(raw_bs)
            if isinstance(parsed_bs, dict):
                bridge_status = parsed_bs
        except ValueError:
            pass

    if not bridges_status or not bridge_status:
        try:
            from agent_bridge import build_bridge_router  # noqa: E402

            cfg_p = Path(str(target.get("config_path") or ""))
            t_cfg = _read_raw_config_file(cfg_p) if cfg_p.is_file() else {}
            t_cfg.setdefault("coordinator_mode", mode)
            core_r = Path(str(target.get("ra_coord_py") or "")).resolve().parent.parent
            rtr = build_bridge_router(t_cfg, core_root=core_r)
            if not bridges_status:
                bridges_status = rtr.all_statuses()
            if not bridge_status:
                bridge_status = rtr.primary_status()
        except Exception:
            pass

    return {
        "ok": True,
        "initialized": True,
        "ts": now,
        "target": target,
        "daemon": {
            "alive": alive,
            "pid": pid if alive else 0,
            "mode": mode,
            "last_heartbeat_age_sec": d.get("last_heartbeat_age_sec"),
        },
        "bridge": bridge_status,
        "bridges": bridges_status,
        "manager": board.get("manager") or {},
        "editors": board.get("editors") or [],
        "active_leases": leases,
        "lease_queue": board.get("lease_queue") or [],
        "tasks": board.get("tasks") or [],
        "file_overlaps": board.get("file_overlaps") or [],
        "pending_archives": board.get("pending_archives") or [],
        "recent_lease_events": lease_events,
        "recent_anomaly_events": anomaly_events,
        "log_tail": log_tail,
    }


def execute_coordinator_action(target: Dict[str, Any], action: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    params = params or {}
    py_exe = resolve_console_python_exe()
    ra_coord_py = Path(target["ra_coord_py"])
    daemon_main_py = Path(target["daemon_main_py"])
    cfg_path = str(target.get("config_path") or "").strip()
    db_path = str(target.get("db_path") or "").strip()

    if action in ("start", "stop", "status"):
        cmd = [py_exe, str(ra_coord_py)]
        if cfg_path:
            cmd.extend(["--config", cfg_path])
        if db_path:
            cmd.extend(["--db", db_path])
        cmd.extend(["daemon", action])
        if action == "start":
            mode = str(params.get("mode") or target.get("mode_hint") or "standalone")
            cmd.extend(["--mode", mode])
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=_CREATE_NO_WINDOW,
        )
        return _parse_subproc_json(r)

    if action == "tick_once":
        cmd = [py_exe, str(daemon_main_py), "--once"]
        if cfg_path:
            cmd.extend(["--config", cfg_path])
        mode = str(params.get("mode") or target.get("mode_hint") or "standalone")
        cmd.extend(["--mode", mode])
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=_CREATE_NO_WINDOW,
        )
        return _parse_subproc_json(r)

    if action == "revoke_lease":
        lease_id = str(params.get("lease_id") or "").strip()
        if not lease_id:
            return {"ok": False, "error": "Missing lease_id"}
        cmd = [py_exe, str(ra_coord_py)]
        if cfg_path:
            cmd.extend(["--config", cfg_path])
        if db_path:
            cmd.extend(["--db", db_path])
        cmd.extend(["release", "--lease-id", lease_id, "--revoke", "--promote-now", "--note", "revoked from WebGUI dashboard"])
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=_CREATE_NO_WINDOW,
        )
        return _parse_subproc_json(r)

    return {"ok": False, "error": f"Unsupported action: {action}"}


def _parse_subproc_json(r: subprocess.CompletedProcess) -> Dict[str, Any]:
    raw = (r.stdout or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                parsed.setdefault("ok", r.returncode == 0)
                return parsed
        except ValueError:
            pass
    return {
        "ok": r.returncode == 0,
        "rc": r.returncode,
        "stdout": raw[:500],
        "error": (r.stderr or "").strip()[:500],
    }


MONITOR_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>RA Coordinator 实时状态看板</title>
<style>
  :root { --bg:#0f172a; --panel:#1e293b; --border:#334155; --text:#e2e8f0; --muted:#94a3b8; --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; --accent:#38bdf8; }
  * { box-sizing: border-box; }
  body { margin:0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif; background:var(--bg); color:var(--text); font-size:14px; }
  header { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px; padding:14px 22px; background:#0b1220; border-bottom:1px solid var(--border); }
  h1 { margin:0; font-size:18px; display:flex; align-items:center; gap:10px; }
  .pill { display:inline-flex; align-items:center; gap:6px; padding:3px 10px; border-radius:999px; font-size:12px; font-weight:600; background:#1e293b; border:1px solid var(--border); }
  .pill.ok { color:#86efac; border-color:#166534; background:#052e16; }
  .pill.off { color:#fca5a5; border-color:#7f1d1d; background:#450a0a; }
  .pill.warn { color:#fde68a; border-color:#854d0e; background:#422006; }
  .pill.info { color:#7dd3fc; border-color:#075985; background:#082f49; }
  .dot { width:8px; height:8px; border-radius:50%; background:currentColor; }
  .controls { display:flex; flex-wrap:wrap; align-items:center; gap:8px; }
  select, button { background:var(--panel); color:var(--text); border:1px solid var(--border); border-radius:8px; padding:7px 12px; font-size:13px; cursor:pointer; }
  button:hover { border-color:var(--accent); }
  button.primary { background:#0284c7; border-color:#0284c7; color:#fff; font-weight:600; }
  button.danger { background:#991b1b; border-color:#b91c1c; color:#fff; }
  button:disabled { opacity:.45; cursor:not-allowed; }
  main { max-width:1280px; margin:18px auto; padding:0 18px 36px; display:grid; gap:16px; }
  .grid-2 { display:grid; grid-template-columns:repeat(auto-fit, minmax(360px, 1fr)); gap:16px; }
  .card { background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:16px; }
  .card h2 { margin:0 0 12px; font-size:15px; display:flex; justify-content:space-between; align-items:center; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:7px 8px; border-bottom:1px solid #293548; vertical-align:top; }
  th { color:var(--muted); font-weight:600; font-size:12px; }
  .muted { color:var(--muted); }
  code { font-family: Consolas, Menlo, monospace; font-size:12px; background:#0f172a; padding:2px 5px; border-radius:4px; }
  pre { background:#0b1220; border:1px solid var(--border); border-radius:8px; padding:10px; overflow:auto; max-height:220px; font-size:12px; margin:0; }
  .banner-err { background:#450a0a; border:1px solid #b91c1c; color:#fecaca; padding:10px 14px; border-radius:10px; }
  .toast { position:fixed; bottom:18px; right:18px; background:#0b1220; border:1px solid var(--accent); padding:10px 16px; border-radius:10px; display:none; z-index:99; max-width:440px; }
</style>
</head>
<body>
<header>
  <h1>
    <span>🧭 RA Coordinator 实时监控看板</span>
    <span id="daemon-pill" class="pill off"><span class="dot"></span>LOADING</span>
    <span id="mode-pill" class="pill info">-</span>
  </h1>
  <div class="controls">
    <select id="target-select"></select>
    <button class="primary" id="btn-start">启动守护进程</button>
    <button class="danger" id="btn-stop">停止守护进程</button>
    <button id="btn-tick">立即巡检 (--once)</button>
    <button id="btn-refresh">刷新</button>
    <label class="pill" style="cursor:pointer"><input type="checkbox" id="chk-auto" checked /> 自动刷新(5s)</label>
  </div>
</header>
<main>
  <div id="overlap-banner" class="banner-err" style="display:none"></div>
  <div class="card" id="summary-bar" style="display:flex;flex-direction:column;gap:10px;">
    <div style="display:flex;flex-wrap:wrap;gap:18px;align-items:center;justify-content:space-between;">
      <div><span class="muted">PID:</span> <code id="d-pid">-</code> &nbsp; <span class="muted">心跳延迟:</span> <code id="d-hb">-</code> &nbsp; <span class="muted">DB:</span> <code id="d-db">-</code></div>
      <div id="d-mgr" class="muted"></div>
    </div>
    <div id="bridge-bar" style="display:flex;flex-direction:column;gap:6px;"></div>
  </div>
  <div class="grid-2">
    <div class="card">
      <h2>活跃租约 &amp; 排队队列 <span class="muted" id="lease-count">0 / 0</span></h2>
      <div id="leases-box"></div>
      <div id="queue-box" style="margin-top:12px;"></div>
    </div>
    <div class="card">
      <h2>UE Editor 进程遥测 <span class="muted" id="editor-count">0</span></h2>
      <div id="editors-box"></div>
    </div>
  </div>
  <div class="card">
    <h2>活跃任务与拟改文件声明 <span class="muted" id="task-count">0</span></h2>
    <div id="tasks-box"></div>
  </div>
  <div class="grid-2">
    <div class="card">
      <h2>近期租约流转</h2>
      <div id="lease-ev-box"></div>
    </div>
    <div class="card">
      <h2>异常与看门狗事件</h2>
      <div id="anom-ev-box"></div>
    </div>
  </div>
  <div class="card">
    <h2>守护进程日志尾部 (coordinator.log)</h2>
    <pre id="log-tail">(暂无日志)</pre>
  </div>
</main>
<div id="toast" class="toast"></div>
<script>
const TOKEN = "__SESSION_TOKEN__";
let targets = [];
let timer = null;

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
}
function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = "none"; }, 3500);
}
async function apiGet(url) {
  const r = await fetch(url);
  return await r.json();
}
async function apiPost(url, body) {
  const r = await fetch(url, {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Session-Token": TOKEN},
    body: JSON.stringify(body || {})
  });
  return await r.json();
}
function currentTargetId() {
  return document.getElementById("target-select").value || (targets[0] && targets[0].id) || "";
}
async function loadTargets() {
  const res = await apiGet("/api/monitor/targets");
  targets = res.targets || [];
  const sel = document.getElementById("target-select");
  sel.innerHTML = targets.map(t => `<option value="${esc(t.id)}">${esc(t.label)}</option>`).join("");
}
function renderSnapshot(data) {
  const d = data.daemon || {};
  const dp = document.getElementById("daemon-pill");
  dp.className = "pill " + (d.alive ? "ok" : "off");
  dp.innerHTML = `<span class="dot"></span>${d.alive ? "ALIVE" : "OFFLINE"}`;
  const mp = document.getElementById("mode-pill");
  mp.textContent = "mode: " + (d.mode || "-");
  document.getElementById("d-pid").textContent = d.pid || "-";
  document.getElementById("d-hb").textContent = d.last_heartbeat_age_sec != null ? (d.last_heartbeat_age_sec + "s") : "-";
  document.getElementById("d-db").textContent = (data.target && data.target.db_path) || "-";
  const mgr = data.manager || {};
  const brMap = (data.bridges && Object.keys(data.bridges).length)
    ? data.bridges
    : (data.bridge && data.bridge.driver ? {default: data.bridge} : {});
  const brEntries = Object.entries(brMap);
  const canMgr = d.mode === "agy" || brEntries.some(([, b]) => !!(b && b.capabilities && b.capabilities.create_session && b.capabilities.send_message));
  const mgrTag = mgr.active_conv_id
    ? (mgr.active_conv_id.slice(0, 8) + (mgr.agent_kind ? ` (${mgr.agent_kind})` : ""))
    : "IDLE/未唤醒";
  document.getElementById("d-mgr").textContent = canMgr
    ? ("保底大脑: " + mgrTag)
    : "保底大脑未接入（按 AGENT_BRIDGE_CONTRACT.md 补全任一 agent_bridges/<agent>.py 后自动启用，当前异常直转飞书/看板）";

  const capOrder = [
    ["inspect_session", "inspect"],
    ["list_sessions", "list"],
    ["send_message", "send"],
    ["create_session", "create"],
    ["archive_session", "archive"],
    ["read_transcript_delta", "transcript"],
  ];
  document.getElementById("bridge-bar").innerHTML = brEntries.length
    ? brEntries.map(([name, b]) => {
        const bcaps = (b && b.capabilities) || {};
        const drv = b && b.driver ? b.driver : "-";
        const brPills = capOrder.map(([k, lbl]) => {
          const on = !!bcaps[k];
          return `<span class="pill ${on ? "ok" : "off"}" title="${esc(k)}: ${on ? "已实现" : "未实现(降级提醒)"}">${on ? "✓" : "○"} ${esc(lbl)}</span>`;
        }).join(" ");
        return `<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;"><span class="muted">🔌 <code>${esc(name)}</code> (${esc(drv)}${b && b.live_steer ? " · live-steer" : ""}):</span> ${brPills}</div>`;
      }).join("")
    : `<div class="muted">🔌 Agent Bridge: 尚未注册桥接器（按 AGENT_BRIDGE_CONTRACT.md 在 agent_bridges/&lt;agent&gt;.py 添加）</div>`;

  const isAgy = (data.target && data.target.mode_hint === "agy");
  document.getElementById("btn-start").disabled = isAgy && d.alive;
  document.getElementById("btn-stop").disabled = !d.alive;

  const overlaps = data.file_overlaps || [];
  const ob = document.getElementById("overlap-banner");
  if (overlaps.length) {
    ob.style.display = "block";
    ob.innerHTML = "<strong>⚠️ 检测到跨会话拟改文件冲突：</strong>" + overlaps.map(o => `<code>${esc(o.rel_path)}</code> (${esc((o.task_ids||[]).join(", "))})`).join(" · ");
  } else {
    ob.style.display = "none";
  }

  const leases = data.active_leases || [];
  const queue = data.lease_queue || [];
  document.getElementById("lease-count").textContent = `${leases.length} 持有 / ${queue.length} 排队`;
  document.getElementById("leases-box").innerHTML = leases.length
    ? `<table><tr><th>Lease</th><th>模式</th><th>任务</th><th>剩余TTL</th><th>操作</th></tr>` +
      leases.map(l => `<tr><td><code>${esc(l.lease_id)}</code></td><td><span class="pill warn">${esc(l.resource_mode)}</span></td><td>${esc(l.task_id)}<div class="muted">${esc(l.purpose||"")}</div></td><td>${l.ttl_remaining_sec}s</td><td><button class="danger" onclick="revokeLease('${esc(l.lease_id)}')">撤销</button></td></tr>`).join("") + `</table>`
    : `<div class="muted">当前无活跃租约</div>`;
  document.getElementById("queue-box").innerHTML = queue.length
    ? `<div class="muted" style="margin-bottom:4px">排队队列：</div><table><tr><th>#</th><th>模式</th><th>任务</th><th>跳过次数</th></tr>` +
      queue.map(q => `<tr><td>#${q.queue_id}</td><td><code>${esc(q.resource_mode)}</code></td><td>${esc(q.task_id)}</td><td>${q.skip_count||0}</td></tr>`).join("") + `</table>`
    : ``;

  const editors = data.editors || [];
  document.getElementById("editor-count").textContent = String(editors.length);
  document.getElementById("editors-box").innerHTML = editors.length
    ? `<table><tr><th>PID</th><th>来源</th><th>启动任务</th></tr>` +
      editors.map(e => `<tr><td><code>${e.pid}</code></td><td><span class="pill ${e.origin==='user_interactive'?'warn':'info'}">${esc(e.origin)}</span></td><td>${esc(e.launched_by_task_id||"-")}</td></tr>`).join("") + `</table>`
    : `<div class="muted">当前未检测到同工作区 UE Editor 进程</div>`;

  const tasks = data.tasks || [];
  document.getElementById("task-count").textContent = String(tasks.length);
  document.getElementById("tasks-box").innerHTML = tasks.length
    ? `<table><tr><th>状态</th><th>阶段</th><th>任务 / Jira</th><th>拟改文件</th><th>概况</th></tr>` +
      tasks.map(t => {
        const edits = (t.files || []).filter(f => f.intent === "edit").map(f => f.rel_path);
        return `<tr><td><span class="pill ${t.status==='ACTIVE'?'ok':'warn'}">${esc(t.status)}</span></td><td><code>${esc(t.phase)}</code></td><td><strong>${esc(t.task_id)}</strong>${t.agent_kind ? ` <span class="pill info">${esc(t.agent_kind)}</span>` : ""}<div class="muted">${esc(t.jira_key||"-")}</div></td><td>${edits.length ? edits.slice(0,3).map(x=>`<code>${esc(x)}</code>`).join("<br>") + (edits.length>3?` (+${edits.length-3})`:"") : "-"}</td><td>${esc(t.summary||"")}</td></tr>`;
      }).join("") + `</table>`
    : `<div class="muted">当前无活跃任务</div>`;

  const renderEvs = (evs) => evs.length
    ? `<table><tr><th>时间</th><th>事件</th><th>摘要</th></tr>` +
      evs.map(e => `<tr><td class="muted">${esc(e.created_at_fmt)}</td><td><code>${esc(e.kind)}</code></td><td>${esc(e.summary)}</td></tr>`).join("") + `</table>`
    : `<div class="muted">(无)</div>`;
  document.getElementById("lease-ev-box").innerHTML = renderEvs(data.recent_lease_events || []);
  document.getElementById("anom-ev-box").innerHTML = renderEvs(data.recent_anomaly_events || []);

  const logs = data.log_tail || [];
  document.getElementById("log-tail").textContent = logs.length ? logs.join("\n") : "(暂无 coordinator.log)";
}
async function refresh() {
  const tid = currentTargetId();
  const res = await apiGet(`/api/monitor/snapshot?target=${encodeURIComponent(tid)}`);
  renderSnapshot(res);
}
async function doAction(action, extra) {
  const res = await apiPost("/api/monitor/action", Object.assign({target: currentTargetId(), action}, extra || {}));
  toast(res.ok ? `操作 ${action} 已执行` : `失败: ${res.error || JSON.stringify(res)}`);
  await refresh();
}
window.revokeLease = async (lid) => {
  if (!confirm(`确认强制撤销租约 ${lid} 并立即推进队列？`)) return;
  await doAction("revoke_lease", {lease_id: lid});
};
document.getElementById("btn-start").onclick = () => doAction("start");
document.getElementById("btn-stop").onclick = () => doAction("stop");
document.getElementById("btn-tick").onclick = () => doAction("tick_once");
document.getElementById("btn-refresh").onclick = refresh;
document.getElementById("target-select").onchange = refresh;
function syncAuto() {
  clearInterval(timer);
  if (document.getElementById("chk-auto").checked) {
    timer = setInterval(refresh, 5000);
  }
}
document.getElementById("chk-auto").onchange = syncAuto;
(async () => { await loadTargets(); await refresh(); syncAuto(); })();
</script>
</body>
</html>
"""


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    # On Windows, SO_REUSEADDR allows two processes to co-bind the same port (routing traffic to the stale one).
    allow_reuse_address = os.name != "nt"


def create_monitor_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    home: Optional[Path] = None,
    explicit_config: str = "",
    explicit_db: str = "",
) -> Tuple[_ThreadingHTTPServer, str]:
    token = secrets.token_urlsafe(24)

    class MonitorHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send_json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, html_text: str) -> None:
            raw = html_text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Dict[str, Any]:
            ln = int(self.headers.get("Content-Length") or 0)
            if ln <= 0 or ln > 2 * 1024 * 1024:
                return {}
            raw = self.rfile.read(ln).decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return parsed if isinstance(parsed, dict) else {}

        def _find_target(self, tid: str) -> Dict[str, Any]:
            tlist = discover_coordinator_targets(home=home, explicit_config=explicit_config, explicit_db=explicit_db)
            for t in tlist:
                if t["id"] == tid:
                    return t
            return tlist[0]

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path in ("/", "/index.html"):
                self._send_html(MONITOR_HTML_TEMPLATE.replace("__SESSION_TOKEN__", token))
                return
            if parsed.path == "/api/monitor/targets":
                self._send_json(200, {"ok": True, "targets": discover_coordinator_targets(home=home, explicit_config=explicit_config, explicit_db=explicit_db)})
                return
            if parsed.path == "/api/monitor/snapshot":
                tid = (qs.get("target") or [""])[0]
                inc = (qs.get("include_closed") or ["0"])[0] in ("1", "true")
                self._send_json(200, read_coordinator_snapshot(self._find_target(tid), include_closed=inc))
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            if self.headers.get("X-Session-Token") != token:
                self._send_json(403, {"ok": False, "error": "Forbidden: invalid session token"})
                return
            parsed = urllib.parse.urlparse(self.path)
            body = self._read_json_body()
            if parsed.path == "/api/monitor/action":
                target = self._find_target(str(body.get("target") or ""))
                res = execute_coordinator_action(target, str(body.get("action") or ""), body)
                self._send_json(200, res)
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

    srv = _ThreadingHTTPServer((host, port), MonitorHandler)
    return srv, token


def find_chromium_app_browser() -> Optional[str]:
    """Locate Edge or Chrome on Windows/macOS/Linux for isolated `--app` window launch (zero history pollution)."""
    candidates: List[str] = []
    for exe_name in ("msedge", "chrome", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(exe_name)
        if found:
            candidates.append(found)
    if os.name == "nt":
        prog_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        prog_64 = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates.extend(
            [
                str(Path(prog_x86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
                str(Path(prog_64) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
                str(Path(prog_64) / "Google" / "Chrome" / "Application" / "chrome.exe"),
                str(Path(prog_x86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            ]
        )
        if local_app:
            candidates.append(str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe"))
            candidates.append(str(Path(local_app) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return None


def launch_isolated_app_window(
    url: str,
    *,
    width: int = 1280,
    height: int = 860,
    browser_tab: bool = False,
) -> Tuple[Optional[subprocess.Popen], Optional[Path], str]:
    """Launch WebGUI in an isolated Chromium `--app` window with a disposable `--user-data-dir`.

    Guarantees ZERO pollution to the user's real browser history/autocomplete/cookies.
    Returns (popen_or_None, temp_profile_dir_or_None, launch_mode_description).
    """
    if browser_tab:
        webbrowser.open(url)
        return None, None, "default_browser_tab"

    browser_exe = find_chromium_app_browser()
    if browser_exe:
        profile_dir = Path(tempfile.mkdtemp(prefix="ra-pipeline-gui-profile-"))
        cmd = [
            browser_exe,
            f"--app={url}",
            f"--user-data-dir={profile_dir}",
            f"--window-size={width},{height}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-sync",
        ]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return proc, profile_dir, f"isolated_app_window:{Path(browser_exe).name}"
        except Exception:
            shutil.rmtree(profile_dir, ignore_errors=True)

    # Secondary fallback: Firefox private window (does not record history)
    ff = shutil.which("firefox")
    if ff:
        try:
            proc = subprocess.Popen([ff, "-private-window", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return proc, None, "firefox_private_window"
        except Exception:
            pass

    # Never silently pollute regular browser history if no isolated browser found
    return None, None, "manual_url_only"


def _bind_preferred_server(factory, *, preferred_port: int, requested_port: int, **kwargs: Any):
    if requested_port > 0:
        return factory(port=requested_port, **kwargs)
    try:
        return factory(port=preferred_port, **kwargs)
    except OSError:
        return factory(port=0, **kwargs)


def main(argv: Optional[List[str]] = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Open zero-dependency WebGUI monitor for RA Task Coordinator.")
    parser.add_argument("--config", default="", help="Optional config.json path")
    parser.add_argument("--db", default="", help="Optional coordinator.sqlite path")
    parser.add_argument("--port", type=int, default=0, help="Local port on 127.0.0.1 (0 = prefer 18766 then ephemeral)")
    parser.add_argument("--no-open", action="store_true", help="Print URL without opening a window")
    parser.add_argument("--browser-tab", action="store_true", help="Open in default browser tab instead of isolated app window")
    args = parser.parse_args(argv)

    srv, _ = _bind_preferred_server(
        create_monitor_server,
        preferred_port=18766,
        requested_port=args.port,
        explicit_config=args.config,
        explicit_db=args.db,
    )
    actual_port = srv.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    print(f"RA Coordinator Monitor WebGUI running at: {url}", flush=True)

    app_proc: Optional[subprocess.Popen] = None
    tmp_profile: Optional[Path] = None
    if not args.no_open:
        app_proc, tmp_profile, mode = launch_isolated_app_window(url, browser_tab=bool(args.browser_tab))
        print(f"Launch mode: {mode} (zero browser history pollution)" if mode != "default_browser_tab" else f"Launch mode: {mode}", flush=True)
        if mode == "manual_url_only":
            msg = (
                f"No Edge/Chrome/Firefox found for isolated app launch.\n"
                f"Open manually in an InPrivate/Incognito window:\n{url}"
            )
            print(msg, flush=True)
            show_windowless_notice("RA Coordinator Monitor", msg, is_error=False)
        if app_proc is not None and tmp_profile is not None:
            def _watch_close() -> None:
                try:
                    app_proc.wait()
                finally:
                    srv.shutdown()

            threading.Thread(target=_watch_close, name="gui-window-watch", daemon=True).start()

    print("Close the app window or press Ctrl+C to stop.", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        if tmp_profile is not None:
            # Brief retry in case browser is releasing profile lock on exit
            for _ in range(5):
                try:
                    shutil.rmtree(tmp_profile)
                    break
                except OSError:
                    time.sleep(0.25)
            shutil.rmtree(tmp_profile, ignore_errors=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as _ex:
        show_windowless_notice("RA Coordinator Monitor Error", f"Failed to start monitor:\n{_ex}", is_error=True)
        raise
