#!/usr/bin/env python3
"""Zero-dependency local WebGUI Installer & Environment Doctor for ra-agent-toolkit:
  Tab 1: Visual Installer / Upgrader / Uninstaller
         (real file-diff status, unified 3-Tier Feishu mode, native Windows folder pickers,
          Explorer open-dir shortcuts, and reactive cross-option coupling)
  Tab 2: Environment Doctor (with optional live Jira/Jenkins auth checks)

The live Coordinator Monitor is intentionally a separate standalone entry point
(`coord_dashboard.py` / `monitor_gui.bat` / `<installed>/monitor.bat`), which can also
be spawned as an independent detached process via POST /api/launch-monitor.

Uses Python 3 standard library only (`http.server` + embedded SPA).
Binds strictly to 127.0.0.1 with a per-launch random CSRF session token on all POST endpoints.
"""

from __future__ import annotations

import argparse
import contextlib
import http.server
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse

REPO_ROOT = Path(__file__).resolve().parent
PIPE_SCRIPTS = REPO_ROOT / "plugins" / "ra-task-pipeline" / "scripts"
for p in (REPO_ROOT, PIPE_SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from common import configure_utf8_stdio  # noqa: E402
import coord_dashboard  # noqa: E402
import install as installer  # noqa: E402


def _invoke_installer_json(argv: List[str]) -> Tuple[int, Dict[str, Any]]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        rc = installer.main(argv)
    raw = out_buf.getvalue().strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return rc, parsed
        except ValueError:
            pass
    err_raw = err_buf.getvalue().strip()
    if err_raw:
        try:
            parsed_err = json.loads(err_raw)
            if isinstance(parsed_err, dict):
                return rc, parsed_err
        except ValueError:
            pass
    return rc, {"ok": rc == 0, "rc": rc, "stdout": raw[:600], "error": err_raw[:600]}


def _nearest_existing_dir(raw_path: str, fallback: Optional[Path] = None) -> Path:
    fb = fallback or Path.home()
    txt = (raw_path or "").strip()
    if not txt:
        return fb
    p = Path(os.path.expandvars(txt)).expanduser()
    if p.is_file():
        return p.parent
    cur = p
    for _ in range(8):
        if cur.is_dir():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return fb


def pick_directory_dialog(*, title: str = "选择目录", initial_dir: str = "") -> Dict[str, Any]:
    """Open a native OS folder picker dialog in an isolated child process (zero third-party deps)."""
    start_dir = str(_nearest_existing_dir(initial_dir))
    env = dict(os.environ)
    env["RA_PICK_TITLE"] = title or "选择目录"
    env["RA_PICK_INIT"] = start_dir

    # Primary: Python stdlib tkinter.filedialog (modern Windows Explorer folder dialog, no console flash via pythonw)
    py_exe = coord_dashboard.resolve_windowless_python_exe()
    tk_script = (
        "import json, os, tkinter as tk\n"
        "from tkinter import filedialog\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "try:\n"
        "    root.attributes('-topmost', True)\n"
        "except Exception:\n"
        "    pass\n"
        "root.update()\n"
        "picked = filedialog.askdirectory(\n"
        "    parent=root,\n"
        "    title=os.environ.get('RA_PICK_TITLE', 'Select Folder'),\n"
        "    initialdir=os.environ.get('RA_PICK_INIT', ''),\n"
        "    mustexist=False,\n"
        ")\n"
        "root.destroy()\n"
        "print(json.dumps({'path': picked or ''}, ensure_ascii=False))\n"
    )
    try:
        r = subprocess.run(
            [py_exe, "-c", tk_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        if r.returncode == 0 and r.stdout.strip():
            parsed = json.loads(r.stdout.strip().splitlines()[-1])
            picked = str(parsed.get("path") or "").strip()
            if picked:
                return {"ok": True, "cancelled": False, "path": os.path.normpath(picked)}
            return {"ok": True, "cancelled": True, "path": ""}
    except Exception:
        pass

    # Fallback on Windows: PowerShell FolderBrowserDialog
    if os.name == "nt":
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$dlg.Description = $env:RA_PICK_TITLE; "
            "$dlg.SelectedPath = $env:RA_PICK_INIT; "
            "$dlg.ShowNewFolderButton = $true; "
            "if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }"
        )
        try:
            r2 = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r2.returncode == 0:
                picked = (r2.stdout or "").strip()
                if picked:
                    return {"ok": True, "cancelled": False, "path": os.path.normpath(picked)}
                return {"ok": True, "cancelled": True, "path": ""}
        except Exception as ex:
            return {"ok": False, "error": f"Failed to open folder dialog: {ex}"}

    return {"ok": False, "error": "Folder picker unavailable on this environment."}


def open_directory_in_explorer(raw_path: str) -> Dict[str, Any]:
    """Open an existing directory (or nearest existing ancestor) in the OS file manager."""
    target = _nearest_existing_dir(raw_path)
    if not target.is_dir():
        return {"ok": False, "error": f"Directory does not exist: {raw_path}"}
    try:
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "opened": str(target)}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}


def build_install_argv_from_payload(payload: Dict[str, Any], *, home: Optional[Path] = None) -> List[str]:
    agents = payload.get("agents") or []
    if isinstance(agents, str):
        agents = [a.strip() for a in agents.split(",") if a.strip()]
    agent_list = [str(a).strip().lower() for a in agents if str(a).strip()]
    agent_str = ",".join(agent_list) or "auto"

    mode = "update" if payload.get("is_update") else "install"
    argv: List[str] = [mode, "--agent", agent_str]

    proj_root = str(payload.get("project_root") or "").strip()
    if proj_root:
        argv.extend(["--project-root", proj_root])

    feishu_mode = str(payload.get("feishu_mode") or "").strip().lower()
    if payload.get("enable_bridge") and "agy" in agent_list:
        feishu_mode = "bridge"
    if feishu_mode in ("none", "notify", "bridge"):
        argv.extend(["--feishu-mode", feishu_mode])

    if feishu_mode == "bridge" and payload.get("force_bridge"):
        argv.append("--force-bridge")

    if feishu_mode in ("notify", "bridge", ""):
        if "feishu_profile" in payload and payload["feishu_profile"] is not None:
            argv.extend(["--feishu-profile", str(payload["feishu_profile"]).strip()])
        owner_oid = str(payload.get("owner_open_id") or "").strip()
        if owner_oid:
            argv.extend(["--owner-open-id", owner_oid])

    if feishu_mode == "bridge":
        if "bridge_profile" in payload and payload["bridge_profile"] is not None:
            bp = str(payload["bridge_profile"]).strip()
            if bp:
                argv.extend(["--bridge-profile", bp])

    for key, flag in (
        ("ue_build_config", "--ue-build-config"),
        ("engine_root", "--engine-root"),
        ("archive_doc_dir", "--archive-doc-dir"),
    ):
        if key in payload and payload[key] is not None:
            argv.extend([flag, str(payload[key]).strip()])

    if payload.get("require_pie_visual_evidence") is False:
        argv.append("--no-pie-evidence-gate")
    elif payload.get("require_pie_visual_evidence") is True:
        argv.append("--pie-evidence-gate")

    if payload.get("jira_non_technical_comment_policy") is False:
        argv.append("--no-jira-non-tech-policy")
    elif payload.get("jira_non_technical_comment_policy") is True:
        argv.append("--jira-non-tech-policy")

    non_agy = [a for a in agent_list if a != "agy"]
    skills_dir = str(payload.get("skills_dir") or "").strip()
    if skills_dir and len(non_agy) == 1:
        argv.extend(["--skills-dir", skills_dir])
    if non_agy and payload.get("start_standalone_daemon"):
        argv.append("--with-standalone-daemon")
    if payload.get("desktop_shortcut"):
        argv.append("--desktop-shortcut")
    for key, flag in (
        ("jira_url", "--jira-url"),
        ("jira_api_base", "--jira-api-base"),
        ("jira_browse_url", "--jira-browse-url"),
        ("jira_proxy_url", "--jira-proxy-url"),
        ("jira_token", "--jira-token"),
        ("jenkins_url", "--jenkins-url"),
        ("jenkins_user", "--jenkins-user"),
        ("jenkins_token", "--jenkins-token"),
    ):
        if key in payload and payload[key] is not None:
            s = str(payload[key]).strip()
            if key.endswith("_token"):
                if s:
                    argv.extend([flag, s])
            else:
                argv.extend([flag, s])
    if payload.get("dry_run"):
        argv.append("--dry-run")
    if home is not None:
        argv.extend(["--home", str(home)])
    return argv


def build_uninstall_argv_from_payload(payload: Dict[str, Any], *, home: Optional[Path] = None) -> List[str]:
    agents = payload.get("agents") or []
    if isinstance(agents, str):
        agents = [a.strip() for a in agents.split(",") if a.strip()]
    agent_list = [str(a).strip().lower() for a in agents if str(a).strip()]
    agent_str = ",".join(agent_list) or "auto"

    argv: List[str] = ["uninstall", "--agent", agent_str]
    if "agy" in agent_list and payload.get("with_bridge"):
        argv.append("--with-bridge")
    non_agy = [a for a in agent_list if a != "agy"]
    skills_dir = str(payload.get("skills_dir") or "").strip()
    if skills_dir and len(non_agy) == 1:
        argv.extend(["--skills-dir", skills_dir])
    if payload.get("confirm"):
        argv.append("--confirm")
    if home is not None:
        argv.extend(["--home", str(home)])
    return argv


def resolve_standalone_monitor_script(home: Optional[Path] = None) -> Path:
    """Prefer the installed copy of coord_dashboard.py so the monitor runs independently of the repo."""
    h = home or Path.home()
    candidates = [
        h / ".ra-task-pipeline" / "scripts" / "coord_dashboard.py",
        h / ".gemini" / "config" / "plugins" / "ra-task-pipeline" / "scripts" / "coord_dashboard.py",
        REPO_ROOT / "plugins" / "ra-task-pipeline" / "scripts" / "coord_dashboard.py",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[-1]


def launch_detached_monitor(*, home: Optional[Path] = None) -> Dict[str, Any]:
    """Spawn the independent Coordinator Monitor in its own detached process."""
    script = resolve_standalone_monitor_script(home=home)
    if not script.is_file():
        return {"ok": False, "error": f"Monitor script not found: {script}"}
    py_exe = coord_dashboard.resolve_windowless_python_exe()
    cmd = [py_exe, str(script)]
    popen_kw: Dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
        "cwd": str(script.parent),
    }
    if os.name == "nt":
        popen_kw["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        popen_kw["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kw)
    return {"ok": True, "pid": proc.pid, "script": str(script), "python": py_exe}


GUI_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>RA Task Pipeline 安装与环境配置向导</title>
<style>
  :root { --bg:#0f172a; --panel:#1e293b; --panel2:#162033; --border:#334155; --text:#e2e8f0; --muted:#94a3b8; --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; --accent:#38bdf8; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif; background:var(--bg); color:var(--text); font-size:14px; line-height:1.5; }
  header { background:#0b1220; border-bottom:1px solid var(--border); padding:14px 24px; display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px; }
  .brand { display:flex; align-items:center; gap:10px; font-size:18px; font-weight:700; }
  .tabs { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  .tab-btn { background:transparent; color:var(--muted); border:1px solid transparent; padding:8px 16px; border-radius:8px; cursor:pointer; font-weight:600; font-size:13px; }
  .tab-btn:hover { color:var(--text); background:#172236; }
  .tab-btn.active { color:#fff; background:#0284c7; border-color:#0ea5e9; }
  main { max-width:1160px; margin:20px auto; padding:0 20px 56px; }
  .view { display:none; }
  .view.active { display:block; }
  .card { background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:18px; margin-bottom:16px; }
  .card h2 { margin:0 0 12px; font-size:15px; display:flex; align-items:center; justify-content:space-between; gap:8px; }
  .card h3 { margin:0 0 10px; font-size:14px; color:#bae6fd; }
  .subcard { background:var(--panel2); border:1px solid var(--border); border-radius:10px; padding:14px; margin-top:12px; }
  .grid-2 { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); gap:14px; }
  .grid-3 { display:grid; grid-template-columns:repeat(3, minmax(0, 1fr)); gap:12px; }
  .grid-4 { display:grid; grid-template-columns:repeat(4, minmax(0, 1fr)); gap:12px; }
  @media (max-width: 900px) { .grid-4 { grid-template-columns:repeat(2, minmax(0, 1fr)); } .grid-3 { grid-template-columns:1fr; } }
  @media (max-width: 720px) { .grid-2, .grid-4 { grid-template-columns:1fr; } }
  .pill { display:inline-flex; align-items:center; gap:6px; padding:3px 10px; border-radius:999px; font-size:12px; font-weight:600; background:#172236; border:1px solid var(--border); }
  .pill.ok { color:#86efac; border-color:#166534; background:#052e16; }
  .pill.warn { color:#fde68a; border-color:#854d0e; background:#422006; }
  .pill.err { color:#fca5a5; border-color:#7f1d1d; background:#450a0a; }
  .pill.info { color:#7dd3fc; border-color:#075985; background:#082f49; }
  .pill.muted-pill { color:#94a3b8; border-color:#334155; background:#0f172a; }
  .choice-card { border:2px solid var(--border); border-radius:10px; padding:12px; cursor:pointer; background:var(--panel2); transition:border-color .15s, background .15s, opacity .15s, box-shadow .15s; display:flex; flex-direction:column; gap:6px; user-select:none; }
  .choice-card:hover:not(.disabled):not(.selected) { border-color:#64748b; }
  .choice-card.selected { border-color:#38bdf8; background:#0c2744; box-shadow:0 0 0 1px rgba(56,189,248,.4) inset; }
  .choice-card.selected:hover:not(.disabled) { border-color:#7dd3fc; }
  .choice-card.disabled { opacity:.45; cursor:not-allowed; }
  .choice-head { display:flex; align-items:center; justify-content:space-between; gap:8px; font-weight:700; }
  .choice-title { display:inline-flex; align-items:center; gap:7px; }
  .sel-mark { display:inline-flex; align-items:center; justify-content:center; width:16px; height:16px; flex:0 0 16px; border:2px solid #64748b; font-size:11px; line-height:1; color:transparent; transition:all .12s; }
  .sel-mark.box { border-radius:4px; }
  .sel-mark.radio { border-radius:50%; }
  .choice-card.selected .sel-mark { border-color:#38bdf8; background:#0284c7; color:#fff; }
  .badge-group { display:flex; gap:4px; align-items:center; flex-wrap:wrap; }
  .muted { color:var(--muted); font-size:12px; }
  .field-hint { font-size:12px; margin-top:2px; }
  .field-hint.ok { color:#86efac; }
  .field-hint.warn { color:#fde68a; }
  .field-hint.muted { color:var(--muted); }
  label.field { display:flex; flex-direction:column; gap:5px; font-size:13px; }
  label.check { display:flex; align-items:flex-start; gap:8px; cursor:pointer; font-size:13px; user-select:none; }
  label.check input[type=checkbox] { margin-top:3px; flex:0 0 auto; }
  .check-block { display:flex; flex-direction:column; gap:2px; }
  .check-desc { color:var(--muted); font-size:12px; line-height:1.45; }
  input[type=text], input[type=password], select { background:#0b1220; color:var(--text); border:1px solid var(--border); border-radius:8px; padding:8px 10px; font-size:13px; width:100%; }
  input[type=text]:focus, input[type=password]:focus, select:focus { outline:none; border-color:var(--accent); }
  input[type=text]:disabled, input[type=password]:disabled, select:disabled { opacity:.5; cursor:not-allowed; background:#111a2c; }
  .input-row { display:flex; gap:6px; align-items:center; }
  .input-row input { flex:1; min-width:0; }
  button { background:#1e293b; color:var(--text); border:1px solid var(--border); border-radius:8px; padding:8px 12px; font-size:13px; cursor:pointer; font-weight:600; white-space:nowrap; }
  button.btn-sm { padding:7px 10px; font-size:12px; }
  button:hover:not(:disabled) { border-color:var(--accent); }
  button.primary { background:#0284c7; border-color:#0ea5e9; color:#fff; }
  button.primary:hover:not(:disabled) { background:#0369a1; }
  button.success { background:#15803d; border-color:#22c55e; color:#fff; }
  button.danger { background:#991b1b; border-color:#dc2626; color:#fff; }
  button:disabled { opacity:.45; cursor:not-allowed; }
  .btn-row { display:flex; flex-wrap:wrap; gap:10px; align-items:center; }
  .alert { padding:10px 14px; border-radius:8px; font-size:13px; margin-top:10px; }
  .alert.warn { background:#422006; border:1px solid #a16207; color:#fef08a; }
  .alert.err { background:#450a0a; border:1px solid #b91c1c; color:#fecaca; }
  .alert.ok { background:#052e16; border:1px solid #15803d; color:#bbf7d0; }
  .alert.info { background:#082f49; border:1px solid #0369a1; color:#bae6fd; }
  .plan-box { background:#0b1220; border:1px solid #1e3a5f; border-left:4px solid var(--accent); border-radius:8px; padding:12px 14px; margin-top:14px; font-size:13px; }
  .plan-box ul { margin:6px 0 0; padding-left:18px; }
  .plan-box li { margin:3px 0; }
  .diff-details { margin-top:8px; }
  .diff-details summary { cursor:pointer; color:#7dd3fc; font-size:12px; font-weight:600; user-select:none; }
  .adv-details { margin-top:14px; padding-top:12px; border-top:1px solid var(--border); }
  .adv-details summary { cursor:pointer; color:#bae6fd; font-size:13px; font-weight:600; user-select:none; }
  .danger-details summary { cursor:pointer; font-weight:600; color:#fca5a5; user-select:none; }
  code { font-family:Consolas, Menlo, monospace; font-size:12px; background:#0b1220; padding:2px 5px; border-radius:4px; }
  pre { background:#0b1220; border:1px solid var(--border); border-radius:8px; padding:12px; overflow:auto; max-height:300px; font-size:12px; margin:10px 0 0; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:8px; border-bottom:1px solid #293548; vertical-align:top; }
  th { color:var(--muted); font-size:12px; }
  a { color:#7dd3fc; }
  .hidden { display:none !important; }
  .toast { position:fixed; bottom:20px; left:50%; transform:translateX(-50%); background:#0b1220; border:1px solid var(--accent); padding:10px 18px; border-radius:10px; display:none; z-index:99; max-width:560px; box-shadow:0 8px 24px rgba(0,0,0,.55); }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>🛠️ RA Task Pipeline 安装与配置向导</span>
    <span class="pill info">独立安装器</span>
  </div>
  <div class="tabs">
    <button class="tab-btn active" data-tab="install">🚀 安装与配置</button>
    <button class="tab-btn" data-tab="doctor">🩺 环境体检</button>
  </div>
</header>

<main>
  <!-- ==================== TAB 1: INSTALL ==================== -->
  <section id="tab-install" class="view active">
    <div id="isolated-python-banner" class="alert info hidden" style="margin-top:0;margin-bottom:16px;padding:14px 16px;">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:6px;">
        <strong style="font-size:14px;" id="iso-py-title">🔒 已自动启用流水线专用隔离 Python（严格不外溢模式）</strong>
        <button id="btn-open-iso-py-dir" class="btn-sm" type="button">📂 定位私有 Python 目录</button>
      </div>
      <div style="line-height:1.65;">
        因本机未检测到合规的 Python 3.10+（或缺少 <code>sqlite3</code>），启动脚本已自动拉取绿色独立版 Python 至
        <code id="iso-py-path">-</code>（内置 <code>sqlite3</code>）：
        <ul style="margin:6px 0 0;padding-left:18px;">
          <li><strong>绝对不外溢</strong>：未修改系统/用户 <code>PATH</code>、未写入 Windows 注册表、绝不覆盖或影响本机任何其他版本 Python；</li>
          <li><strong>全链路绑定</strong>：本次安装的 Sidecar、Hook、Skills 指令与看门狗监控台均将自动绑定到此私有 Python 运行。</li>
        </ul>
      </div>
    </div>

    <div class="card">
      <h2>
        <span>1. 本机环境探测摘要</span>
        <button id="btn-reprobe">重新探测</button>
      </h2>
      <div id="probe-pills" class="btn-row"></div>
    </div>

    <div class="card">
      <h2>2. 选择目标 AI Agent（可多选，下方选项与卸载目标实时联动）</h2>
      <div class="grid-2" id="agent-cards">
        <div class="choice-card agent-card" data-agent="agy">
          <div class="choice-head"><span class="choice-title"><span class="sel-mark box">✓</span><span>Antigravity (AGY)</span></span><span class="badge-group" id="badge-agy"><span class="pill muted-pill">探测中</span></span></div>
          <div class="muted">原生 Coordinator Sidecar、保底大脑、PreToolUse Hook，支持开启飞书 Bot 双向遥控</div>
        </div>
        <div class="choice-card agent-card" data-agent="codex">
          <div class="choice-head"><span class="choice-title"><span class="sel-mark box">✓</span><span>Codex</span></span><span class="badge-group" id="badge-codex"><span class="pill muted-pill">探测中</span></span></div>
          <div class="muted">单一显式入口 Skill (<code>~/.codex/skills/ra-task-flow</code>，防误触发零污染) + <strong>内置 Codex Desktop 6/6 会话桥接预设</strong> + 独立 Standalone 看门狗</div>
        </div>
      </div>

      <!-- Non-AGY Standalone Daemon & Skills Section (coupled to codex selection) -->
      <div id="sec-non-agy" class="subcard hidden">
        <h3>🛡️ Codex / 通用 Agent 专属配置：独立看门狗守护进程 &amp; 单一显式入口 Skill</h3>
        <div class="muted" style="margin-bottom:10px;">仅向全局目录暴露单一显式入口 <code>ra-task-flow</code>（Codex 自动写入 <code>agents/openai.yaml</code> 的 <code>allow_implicit_invocation: false</code>，绝不污染其他工程技能池；其余 7 个内部子技能私有隔离在 <code>%USERPROFILE%\.ra-task-pipeline\skills\</code>，升级时自动清理旧版平铺子技能）。自动在 <code>%USERPROFILE%\.ra-task-pipeline\agent_bridges\codex.py</code> 写入<strong>开箱即用的 Codex Desktop 完整预设桥接</strong>（支持桌面 MCP 状态查询、IDLE 唤醒、保底大脑、安全归档、日志巡检与原生子 Agent 等租；升级不覆盖个人修改），并生成 <code>monitor.bat</code> / <code>daemon_*.bat</code> 快捷入口。其他支持 Skills 的 Agent 也可通过 CLI <code>--agent &lt;name&gt; --skills-dir &lt;dir&gt;</code> 独立接入。</div>
        <div class="grid-2">
          <div>
            <label class="check" style="margin-top:4px;">
              <input type="checkbox" id="chk-start-daemon" checked />
              <span>安装完成后立即启动 <strong>Standalone 独立看门狗守护进程</strong></span>
            </label>
          </div>
          <label class="field">
            <span>自定义全局 Skills 目录（选填）</span>
            <div class="input-row">
              <input type="text" id="inp-skills-dir" placeholder="留空使用默认 ~/.codex/skills" />
              <button id="btn-pick-skills-dir" class="btn-sm" type="button">📂 选择目录</button>
            </div>
            <span id="hint-skills-dir" class="field-hint muted"></span>
          </label>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>3. 飞书接入方式（单一档位联动全部飞书字段与 Bot 冲突检测）</h2>
      <div class="grid-3" id="feishu-tier-cards">
        <div class="choice-card feishu-card" data-mode="none">
          <div class="choice-head"><span class="choice-title"><span class="sel-mark radio">●</span><span>Tier 0 · 纯本地无飞书</span></span><span class="pill muted-pill">none</span></div>
          <div class="muted">完全关闭飞书通知，不依赖 <code>feishu-cli</code>，隐藏全部飞书参数</div>
        </div>
        <div class="choice-card feishu-card" data-mode="notify">
          <div class="choice-head"><span class="choice-title"><span class="sel-mark radio">●</span><span>Tier 1 · 读文档 + 单向推送</span></span><span class="pill info">notify</span></div>
          <div class="muted">纯 REST API 读飞书文档与关键节点提醒，安全共存、不抢已有飞书 Bot</div>
        </div>
        <div class="choice-card feishu-card" data-mode="bridge">
          <div class="choice-head"><span class="choice-title"><span class="sel-mark radio">●</span><span>Tier 2 · AGY 飞书双向遥控</span></span><span class="pill warn" id="badge-tier-bridge">仅 AGY</span></div>
          <div class="muted" id="desc-tier-bridge">同时安装 <code>feishu-bridge</code> 伴生插件，支持手机端 <code>/ra</code> <code>/jira</code> <code>/coord</code> <code>/approve</code></div>
        </div>
      </div>

      <!-- Shown ONLY when feishuMode !== 'none' -->
      <div id="feishu-config-panel" class="subcard hidden">
        <div id="feishu-install-tip" class="alert warn hidden" style="margin-top:0;margin-bottom:12px;">
          <strong>未检测到 <code>feishu-cli</code></strong>：请从开源上游
          <a href="https://github.com/riba2534/feishu-cli/releases" target="_blank" rel="noreferrer">github.com/riba2534/feishu-cli/releases</a>
          下载 Windows x64 包解压到 <code>%USERPROFILE%\.local\bin\</code> 加 PATH（或运行 <code>go install github.com/riba2534/feishu-cli@latest</code>），再执行 <code>feishu-cli config create-app --save</code>。暂不需要可直接切换到 <strong>Tier 0 · 纯本地无飞书</strong>。
        </div>

        <div class="grid-2">
          <label class="field">
            <span><code>feishu-cli</code> 账号 Profile（读文档 / 单向通知）</span>
            <div class="input-row">
              <input type="text" id="inp-feishu-profile" placeholder="留空使用当前激活 Profile（如 default）" list="feishu-profiles-list" />
              <button id="btn-open-feishu-dir" class="btn-sm" type="button" title="在资源管理器中定位 ~/.feishu-cli 配置目录">📂 定位目录</button>
            </div>
            <datalist id="feishu-profiles-list"></datalist>
            <span id="hint-feishu-profile-dir" class="field-hint muted"></span>
          </label>
          <label class="field">
            <span>你的飞书 <code>owner_open_id</code>（消息接收人 / Owner 鉴权）</span>
            <input type="text" id="inp-owner-open-id" placeholder="ou_xxxxxxxxxxxxxxxx" />
            <span id="hint-owner-oid" class="field-hint muted"></span>
          </label>
        </div>

        <!-- Shown ONLY when feishuMode === 'bridge' -->
        <div id="bridge-extra-fields" class="hidden">
          <div id="ws-conflict-box" class="hidden"></div>
          <details id="bridge-iso-details" class="adv-details">
            <summary>🔧 高级：多飞书 Bot 隔离配置（仅本机已运行其它飞书机器人时需要）</summary>
            <div class="muted" style="margin:8px 0 10px;line-height:1.5;">
              同一个飞书应用（<code>feishu-cli</code> Profile）同一时刻只能连 <strong>1 条 WebSocket 长连接</strong>。
              若你本机只有 1 个飞书机器人，<strong>留空即可（自动复用上方 Profile）</strong>；
              若你本机已用上方 Profile 跑着其它飞书 Bot，请先执行 <code>feishu-cli profile add &lt;名称&gt;</code> 新建第二个应用并填在下方，避免双 Bot 互抢消息。
            </div>
            <label class="field">
              <span><code>feishu-bridge</code> 专用 Profile（选填，留空复用上方 Profile）</span>
              <div class="input-row">
                <input type="text" id="inp-bridge-profile" placeholder="留空复用上方 Profile；多 Bot 隔离时填独立名称如 agy-bot" list="feishu-profiles-list" />
                <button id="btn-open-bridge-profile-dir" class="btn-sm" type="button" title="在资源管理器中定位对应 Profile 目录">📂 定位目录</button>
              </div>
              <span id="hint-bridge-profile-dir" class="field-hint muted"></span>
            </label>
            <label class="check hidden" id="wrap-force-bridge" style="margin-top:10px;">
              <input type="checkbox" id="chk-force-bridge" />
              <span>我确认本机活跃 WebSocket 消费者属于我自己的 <code>feishu-bridge</code>，强制继续安装</span>
            </label>
          </details>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>
        <span>4. Jira 与 Jenkins 服务接入（均为选填）</span>
        <span class="badge-group">
          <span id="badge-svc-jira" class="pill muted-pill">Jira 探测中</span>
          <span id="badge-svc-jenkins" class="pill muted-pill">Jenkins 探测中</span>
        </span>
      </h2>
      <div class="muted" style="margin-bottom:10px;">
        只需提供<strong>服务主页地址</strong>与<strong>个人鉴权凭据</strong>（底层 API 路径 / 团队 SSO 代理会自动从工作区探测或按直连推导）；所有凭据仅保存在本机用户目录（<code>~/.jira/credentials.json</code> 与 <code>~/.jenkins/credentials.json</code>），绝不写入仓库或工程 SVN。<strong>不填写也可完成安装</strong>，仅调用 Jira / Jenkins 自动化命令时会提示补填。
      </div>
      <details id="svc-config-details" class="adv-details" style="margin-top:0;padding-top:10px;">
        <summary>🔌 展开配置 / 修改 Jira 与 Jenkins 主页及 Token（已有 Token 留空即保持不变）</summary>
        <div class="grid-2" style="margin-top:12px;">
          <div class="subcard" style="margin-top:0;">
            <h3>📋 Jira 接入 (<code>~/.jira/credentials.json</code>)</h3>
            <div style="display:flex;flex-direction:column;gap:10px;">
              <label class="field">
                <span>Jira 主页地址（选填，支持粘贴任意单号链接自动提取主页）</span>
                <input type="text" id="inp-jira-url" placeholder="留空自动从工程发现，或填写如 https://jira.example.com" />
                <span id="hint-jira-url" class="field-hint muted"></span>
              </label>
              <label class="field">
                <span>Jira Personal Access Token (<code>token</code>)</span>
                <input type="password" id="inp-jira-token" placeholder="粘贴你的 Jira PAT（不会在界面回显）" autocomplete="off" />
                <span id="hint-jira-token" class="field-hint muted"></span>
              </label>
            </div>
          </div>

          <div class="subcard" style="margin-top:0;">
            <h3>🏗️ Jenkins 接入 (<code>~/.jenkins/credentials.json</code>)</h3>
            <div style="display:flex;flex-direction:column;gap:10px;">
              <label class="field">
                <span>Jenkins 主页地址（选填）</span>
                <input type="text" id="inp-jenkins-url" placeholder="留空自动从工程发现，或填写如 http://jenkins.example.com:8080" />
                <span id="hint-jenkins-url" class="field-hint muted"></span>
              </label>
              <label class="field">
                <span>Jenkins 用户名 (<code>user</code>)</span>
                <input type="text" id="inp-jenkins-user" placeholder="你的 Jenkins 登录用户名" />
              </label>
              <label class="field">
                <span>Jenkins API Token (<code>token</code>)</span>
                <input type="password" id="inp-jenkins-token" placeholder="在 Jenkins 个人设置生成的 API Token" autocomplete="off" />
                <span id="hint-jenkins-token" class="field-hint muted"></span>
              </label>
            </div>
          </div>
        </div>
      </details>
    </div>

    <div class="card">
      <h2>5. 工程路径、构建配置与工作流规则</h2>
      <div class="grid-2">
        <label class="field">
          <span>Zero SVN 工程根目录 (<code>project_root</code>)</span>
          <div class="input-row">
            <input type="text" id="inp-project-root" placeholder="C:\Zero" />
            <button id="btn-pick-project-root" class="btn-sm" type="button">📂 选择目录</button>
            <button id="btn-probe-project" class="btn-sm" type="button">探测</button>
          </div>
          <span id="hint-project-root" class="field-hint muted"></span>
        </label>
        <label class="field">
          <span>默认 UE 构建方式 (<code>ue_build_config</code>)</span>
          <input type="text" id="inp-ue-build-config" placeholder="留空自动从 Binaries/Win64 探测最新" />
          <span id="hint-build-config" class="field-hint muted"></span>
        </label>
        <label class="field">
          <span>UE 引擎源码目录（选填，<code>engine_root</code>）</span>
          <div class="input-row">
            <input type="text" id="inp-engine-root" placeholder="留空通用提示，如 C:\RAEngine\ZeroEngine" />
            <button id="btn-pick-engine-root" class="btn-sm" type="button">📂 选择目录</button>
          </div>
          <span class="field-hint muted">用于根因修复边界提醒（仅作阅读对照，默认不直接改引擎目录源码）。</span>
        </label>
        <label class="field">
          <span>个人技术留档目录（选填，<code>archive_doc_dir</code>）</span>
          <div class="input-row">
            <input type="text" id="inp-archive-dir" placeholder="留空关闭，或选择个人复盘留档目录" />
            <button id="btn-pick-archive-dir" class="btn-sm" type="button">📂 选择目录</button>
          </div>
          <span class="field-hint muted">留空表示结单后不做额外个人文档归档；填写后将在结单收尾阶段提示同步复盘。</span>
        </label>
      </div>

      <div style="display:flex;flex-direction:column;gap:12px;margin-top:16px;">
        <label class="check">
          <input type="checkbox" id="chk-pie-gate" checked />
          <div class="check-block">
            <span><strong>提交前强制要求 PIE 验收截图</strong>（推荐开启，防止 AI 跳过实机验证）</span>
            <span class="check-desc">开启：AI 宣布验证通过准备提交 SVN 前，若任务目录 <code>after/</code> 或 <code>rounds/</code> 缺少实机拍屏（且未注明纯非 PIE 原因），脚本将<strong>直接报错拦截</strong>；取消勾选：缺截图时不再拦截放行，仅在日志中输出提醒（适合常做纯逻辑 / C++ 单测任务）。</span>
          </div>
        </label>
        <label class="check">
          <input type="checkbox" id="chk-nontech-jira" checked />
          <div class="check-block">
            <span><strong>Jira 结单评论启用“去技术化”草案规范</strong>（推荐开启）</span>
            <span class="check-desc">开启：Jenkins 构建通过后生成的 Jira 结单评论会自动转写为面向测试/策划的业务表述，避免直接贴代码符号或堆栈细节。</span>
          </div>
        </label>
        <label class="check">
          <input type="checkbox" id="chk-desktop-shortcut" />
          <div class="check-block">
            <span id="lbl-desktop-shortcut">在桌面创建独立 <strong>RA Coordinator Monitor</strong> 监控窗快捷方式</span>
            <span class="check-desc">随时双击桌面图标打开独立的看门狗状态面板（查看 UE Editor 进程、活跃租约、跨会话文件冲突与日志），脱离本安装器运行。</span>
          </div>
        </label>
      </div>

      <div id="live-plan-box" class="plan-box"></div>

      <div class="btn-row" style="margin-top:16px;">
        <button id="btn-dry-run">预演预览 (Dry-Run)</button>
        <button class="primary" id="btn-install">执行安装 / 升级</button>
        <button class="success hidden" id="btn-post-launch-monitor">🧭 打开独立看门狗监控面板</button>
      </div>
      <div id="install-result"></div>
    </div>

    <div class="card">
      <details id="uninstall-details" class="danger-details">
        <summary id="uninstall-summary">⚠️ 卸载已安装组件</summary>
        <div id="uninstall-hint" class="muted" style="margin:10px 0;"></div>
        <div class="btn-row">
          <label class="check hidden" id="wrap-un-bridge"><input type="checkbox" id="chk-un-bridge" /><span>同时卸载 AGY 的 <code>feishu-bridge</code> 伴生插件</span></label>
          <button id="btn-un-dry">预演卸载 (Dry-Run)</button>
          <button class="danger" id="btn-un-confirm">确认执行卸载</button>
        </div>
        <div id="uninstall-result"></div>
      </details>
    </div>
  </section>

  <!-- ==================== TAB 2: DOCTOR ==================== -->
  <section id="tab-doctor" class="view">
    <div class="card">
      <h2>
        <span>环境与配置健康体检 (Doctor)</span>
        <div class="btn-row">
          <label class="check"><input type="checkbox" id="chk-live-doc" /> <span>实测在线 Jira / Jenkins <code>whoami</code></span></label>
          <button class="primary" id="btn-run-doctor">运行体检</button>
        </div>
      </h2>
      <div id="doctor-table">点击「运行体检」开始检查...</div>
    </div>
  </section>
</main>

<div id="toast" class="toast"></div>

<script>
const TOKEN = "__SESSION_TOKEN__";
const INITIAL_TAB = "__INITIAL_TAB__";
let probeData = null;
let selectedAgents = new Set();
let feishuMode = "none";
let initializedFromProbe = false;
let desktopShortcutUserTouched = false;
const dirtyFields = new Set();
let projectProbeTimer = null;

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
}
function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = "none"; }, 4000);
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

function switchTab(name) {
  document.querySelectorAll(".tab-btn").forEach(b => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".view").forEach(v => v.classList.toggle("active", v.id === "tab-" + name));
  if (name === "doctor") runDoctor();
}
document.querySelectorAll(".tab-btn").forEach(b => { b.onclick = () => switchTab(b.dataset.tab); });

function getActiveExistingConfig() {
  if (!probeData || !probeData.existing_config) return {};
  const ec = probeData.existing_config;
  if (selectedAgents.has("agy") && ec.agy && Object.keys(ec.agy).length) return ec.agy;
  if (ec.standalone && Object.keys(ec.standalone).length) return ec.standalone;
  return (ec.agy && Object.keys(ec.agy).length) ? ec.agy : {};
}

function resolveProfileDirPath(profileName) {
  const fi = (probeData && probeData.feishu) || {};
  const name = (profileName || "").trim();
  const baseProfiles = fi.profiles_dir || "";
  const baseCfg = fi.config_dir || "";
  if (name && fi.profiles) {
    const hit = fi.profiles.find(x => x.name === name);
    if (hit && hit.dir) return hit.dir;
  }
  if (name && baseProfiles) return baseProfiles + "\\" + name;
  if (fi.profiles_dir_exists && baseProfiles) return baseProfiles;
  return baseCfg;
}

async function pickFolderInto(inputId, title, dirtyKey, triggerReprobe) {
  const inp = document.getElementById(inputId);
  if (inp.disabled) return;
  const res = await apiPost("/api/pick-dir", { title, initial_dir: inp.value.trim() });
  if (!res.ok) {
    toast("无法打开目录选择框：" + (res.error || "未知错误"));
    return;
  }
  if (res.cancelled || !res.path) return;
  inp.value = res.path;
  if (dirtyKey) dirtyFields.add(dirtyKey);
  if (triggerReprobe) {
    await runProbe(false);
  } else {
    renderAllCoupledUI();
  }
}

async function openDirPath(pathStr) {
  if (!pathStr) {
    toast("未找到可定位的目录路径");
    return;
  }
  const res = await apiPost("/api/open-dir", { path: pathStr });
  if (res.ok) toast(`已在资源管理器打开：${res.opened}`);
  else toast(`打开目录失败：${res.error || "未知错误"}`);
}

function collectPendingUpdates(agentsArr, p) {
  const changes = [];
  agentsArr.forEach(a => {
    const info = (p.agents && p.agents[a]) || {};
    const d = info.diff || {};
    if (info.installed && d.changed_count > 0) {
      (d.changed_files || []).forEach(f => changes.push(`[${a}] ${f}`));
    }
  });
  const agyInfo = (p.agents && p.agents.agy) || {};
  const bd = agyInfo.bridge_diff || {};
  if (agentsArr.includes("agy") && feishuMode === "bridge" && agyInfo.bridge_installed && bd.changed_count > 0) {
    (bd.changed_files || []).forEach(f => changes.push(`[feishu-bridge] ${f}`));
  }
  return changes;
}

function renderAllCoupledUI() {
  const p = probeData || { project: {}, agents: {}, feishu: {}, existing_config: {} };
  const agentsArr = Array.from(selectedAgents);
  const hasAgy = selectedAgents.has("agy");
  const nonAgy = agentsArr.filter(a => a !== "agy");
  const hasNonAgy = nonAgy.length > 0;
  const agyInfo = (p.agents && p.agents.agy) || {};
  const feishuInfo = p.feishu || {};
  const exCfg = getActiveExistingConfig();

  // 1. Agent selection cards
  document.querySelectorAll(".agent-card").forEach(c => {
    c.classList.toggle("selected", selectedAgents.has(c.dataset.agent));
  });

  // 2. Non-AGY subcard + Skills Dir coupling
  document.getElementById("sec-non-agy").classList.toggle("hidden", !hasNonAgy);
  const skillsInp = document.getElementById("inp-skills-dir");
  const skillsPickBtn = document.getElementById("btn-pick-skills-dir");
  const skillsHint = document.getElementById("hint-skills-dir");
  if (nonAgy.length === 1) {
    skillsInp.disabled = false;
    skillsPickBtn.disabled = false;
    skillsInp.placeholder = `留空使用默认 ~/.${nonAgy[0]}/skills（绝不污染 Zero SVN）`;
    skillsHint.textContent = `当前选定 ${nonAgy[0]}，可点击「选择目录」覆盖其全局 Skills 目录。`;
    skillsHint.className = "field-hint muted";
  } else if (nonAgy.length > 1) {
    skillsInp.disabled = true;
    skillsPickBtn.disabled = true;
    skillsInp.placeholder = "多选非 AGY Agent 时已禁用（各自使用默认目录）";
    skillsHint.textContent = `同时选中 ${nonAgy.join(" / ")} 时，安装器会自动分别写入各自默认全局目录。`;
    skillsHint.className = "field-hint warn";
  }

  // 3. Feishu 3-tier Radio Cards coupled with AGY selection & real bridge diff status
  if (!hasAgy && feishuMode === "bridge") {
    feishuMode = feishuInfo.installed ? "notify" : "none";
    toast(`已取消选中 AGY，飞书接入方式自动切换为 ${feishuMode}`);
  }
  document.querySelectorAll(".feishu-card").forEach(c => {
    const m = c.dataset.mode;
    const disabled = (m === "bridge" && !hasAgy);
    c.classList.toggle("disabled", disabled);
    c.classList.toggle("selected", !disabled && feishuMode === m);
  });

  const bridgeBadge = document.getElementById("badge-tier-bridge");
  const bridgeDesc = document.getElementById("desc-tier-bridge");
  const bdiff = agyInfo.bridge_diff || {};
  const bHasUpdates = agyInfo.bridge_installed && bdiff.changed_count > 0;
  if (!hasAgy) {
    bridgeBadge.textContent = "需勾选 AGY";
    bridgeBadge.className = "pill muted-pill";
    bridgeDesc.innerHTML = '仅 Antigravity (AGY) 支持 <code>feishu-bridge</code> 双向遥控；如需使用请在上方勾选 AGY（可与其它 Agent 多选共存）。';
  } else if (hasNonAgy) {
    if (bHasUpdates) {
      bridgeBadge.textContent = `AGY 有 ${bdiff.changed_count} 处更新 · 其余单向`;
      bridgeBadge.className = "pill warn";
    } else if (agyInfo.bridge_installed) {
      bridgeBadge.textContent = "AGY 已是最新 · 其余单向";
      bridgeBadge.className = "pill ok";
    } else {
      bridgeBadge.textContent = "AGY 双向 · 其余单向";
      bridgeBadge.className = "pill info";
    }
    bridgeDesc.innerHTML = `AGY ${agyInfo.bridge_installed ? (bHasUpdates ? "更新" : "保持最新") : "安装"} <code>feishu-bridge</code> 双向遥控，同时为 <code>${esc(nonAgy.join(", "))}</code> 开启 <code>notify</code> 单向推送。`;
  } else if (bHasUpdates) {
    bridgeBadge.textContent = `有 ${bdiff.changed_count} 处更新`;
    bridgeBadge.className = "pill warn";
    bridgeDesc.innerHTML = `检测到 <code>feishu-bridge</code> 有 ${bdiff.changed_count} 个文件与仓库存在差异，可在下方安装计划查看变动清单。`;
  } else if (agyInfo.bridge_installed) {
    bridgeBadge.textContent = "已安装 · 已是最新";
    bridgeBadge.className = "pill ok";
    bridgeDesc.innerHTML = '本机 <code>feishu-bridge</code> 与当前仓库一致（0 文件差异），支持手机端 <code>/ra</code> <code>/jira</code> <code>/coord</code> <code>/approve</code>。';
  } else {
    bridgeBadge.textContent = "AGY 专属";
    bridgeBadge.className = "pill warn";
    bridgeDesc.innerHTML = '同时安装 <code>feishu-bridge</code> 伴生插件，支持手机端 <code>/ra</code> <code>/jira</code> <code>/coord</code> <code>/approve</code>';
  }

  // 4. Feishu detail panel visibility & profile directory hints
  const showFeishuPanel = feishuMode !== "none";
  document.getElementById("feishu-config-panel").classList.toggle("hidden", !showFeishuPanel);
  document.getElementById("feishu-install-tip").classList.toggle("hidden", !(showFeishuPanel && !feishuInfo.installed));
  document.getElementById("bridge-extra-fields").classList.toggle("hidden", feishuMode !== "bridge");

  const mainProfVal = document.getElementById("inp-feishu-profile").value.trim() || feishuInfo.active_profile || "";
  const mainProfDir = resolveProfileDirPath(mainProfVal);
  document.getElementById("hint-feishu-profile-dir").innerHTML = mainProfDir
    ? `配置目录：<code>${esc(mainProfDir)}</code>`
    : "尚未初始化 <code>~/.feishu-cli</code> 目录。";

  const oidInp = document.getElementById("inp-owner-open-id");
  const oidHint = document.getElementById("hint-owner-oid");
  if (exCfg.owner_open_id_set) {
    oidInp.placeholder = "已配置（留空保持不变，填写新值则覆盖）";
    oidHint.textContent = "✅ 当前 config.json 已保存 owner_open_id，留空即可保留。";
    oidHint.className = "field-hint ok";
  } else {
    oidInp.placeholder = "ou_xxxxxxxxxxxxxxxx（选填，也可装完后在 config.json 补填）";
    oidHint.textContent = "用于接收飞书通知及 feishu-bridge Owner 鉴权。";
    oidHint.className = "field-hint muted";
  }

  // 5. Bridge multi-Bot isolation & live WS conflict calculation
  const wsBox = document.getElementById("ws-conflict-box");
  const forceWrap = document.getElementById("wrap-force-bridge");
  const isoDetails = document.getElementById("bridge-iso-details");
  const bridgeProfileVal = document.getElementById("inp-bridge-profile").value.trim();
  const forceChecked = document.getElementById("chk-force-bridge").checked;
  const effBridgeProf = bridgeProfileVal || mainProfVal;
  const bridgeProfDir = resolveProfileDirPath(effBridgeProf);
  document.getElementById("hint-bridge-profile-dir").innerHTML = bridgeProfileVal
    ? `独立 Bot 目录：<code>${esc(bridgeProfDir)}</code>`
    : `当前复用上方 Profile（<code>${esc(effBridgeProf || "默认")}</code>）· 目录：<code>${esc(bridgeProfDir)}</code>`;

  let wsWillDowngrade = false;
  if (feishuMode === "bridge" && feishuInfo.has_active_ws_consumer) {
    wsBox.classList.remove("hidden");
    const cnt = (feishuInfo.active_ws_consumers || []).length;
    if (agyInfo.bridge_installed) {
      wsBox.className = "alert info";
      wsBox.innerHTML = `ℹ️ 检测到本机有 ${cnt} 个活跃 feishu-cli WebSocket 进程，且本机已安装 <code>feishu-bridge</code>，更新将沿用现有独立配置。`;
      forceWrap.classList.add("hidden");
    } else if (bridgeProfileVal) {
      wsBox.className = "alert ok";
      wsBox.innerHTML = `✅ 已指定独立 Bot Profile <code>${esc(bridgeProfileVal)}</code>，可避开本机已有的 ${cnt} 个 WebSocket 消费进程。`;
      forceWrap.classList.add("hidden");
      isoDetails.open = true;
    } else if (forceChecked) {
      wsBox.className = "alert info";
      wsBox.innerHTML = `ℹ️ 已勾选强制允许，将继续安装 <code>feishu-bridge</code>（请确保同一飞书应用不会与其它进程重复长连接）。`;
      forceWrap.classList.remove("hidden");
      isoDetails.open = true;
    } else {
      wsWillDowngrade = true;
      wsBox.className = "alert warn";
      wsBox.innerHTML = `⚠️ 检测到本机已有 ${cnt} 个活跃的 feishu-cli WebSocket 消费进程！请在下方「多飞书 Bot 隔离配置」填写<strong>独立 Bot Profile</strong>（或勾选强制确认），否则将自动安全降级为 <code>notify</code> 跳过 <code>feishu-bridge</code>。`;
      forceWrap.classList.remove("hidden");
      isoDetails.open = true;
    }
  } else {
    wsBox.classList.add("hidden");
    forceWrap.classList.add("hidden");
    if (bridgeProfileVal && bridgeProfileVal !== mainProfVal) {
      isoDetails.open = true;
    }
  }

  // 6. Project root & UE build config hints
  const projInfo = p.project || {};
  const projHint = document.getElementById("hint-project-root");
  if (projInfo.root) {
    if (projInfo.found) {
      projHint.textContent = `✅ 有效 Zero 工程${projInfo.has_arv_docs ? " · ARV 文档就绪" : " · 缺少 ARV 文档(需 svn update)"}`;
      projHint.className = "field-hint ok";
    } else {
      projHint.textContent = "⚠️ 该路径下未检测到 Zero.uproject，请点击「选择目录」修正路径";
      projHint.className = "field-hint warn";
    }
  }
  const buildInp = document.getElementById("inp-ue-build-config");
  const buildHint = document.getElementById("hint-build-config");
  const detectedCfg = projInfo.detected_ue_build_config || "";
  if (detectedCfg) {
    buildInp.placeholder = `留空自动识别（当前 Binaries/Win64 最新: ${detectedCfg}）`;
    buildHint.textContent = buildInp.value.trim()
      ? `将固定使用：${buildInp.value.trim()}（清空可恢复自动识别）`
      : `自动识别自 Binaries/Win64 最新产物：${detectedCfg}`;
    buildHint.className = "field-hint ok";
  } else {
    buildInp.placeholder = "留空自动探测（如 DebugGame / Development）";
    buildHint.textContent = buildInp.value.trim()
      ? `将固定使用：${buildInp.value.trim()}`
      : "未在当前目录 Binaries/Win64 探测到构建产物，运行期将按需自动探测。";
    buildHint.className = "field-hint muted";
  }

  // 6b. Jira / Jenkins optional service badges & auto-discovery hints
  const creds = p.credentials || {};
  const extractHost = (raw) => {
    const s = String(raw || "").trim();
    if (!s) return "";
    try { return new URL(s.includes("://") ? s : "https://" + s).host.toLowerCase(); } catch (_) { return ""; }
  };
  const wsJira = creds.jira_discovered || {};
  const jiraUrlVal = document.getElementById("inp-jira-url").value.trim();
  const jiraEffUrl = jiraUrlVal || creds.jira_effective_url || wsJira.homepage || "";
  const jiraHostMatchesWs = wsJira.homepage && (!jiraUrlVal || extractHost(jiraUrlVal) === extractHost(wsJira.homepage));
  const jiraWillReady = !!jiraEffUrl && !!(document.getElementById("inp-jira-token").value.trim() || creds.jira_has_token);
  const bJira = document.getElementById("badge-svc-jira");
  bJira.textContent = jiraWillReady ? "Jira 已就绪" : "Jira 未配置（选填）";
  bJira.className = "pill " + (jiraWillReady ? "ok" : "warn");
  const jiraUrlHint = document.getElementById("hint-jira-url");
  if (jiraHostMatchesWs && wsJira.source) {
    jiraUrlHint.textContent = `✅ 已从工作区自动发现 Jira 通道（${wsJira.source}${wsJira.has_proxy ? "，含内网代理" : ""}），无需手动配置 API/代理地址。`;
    jiraUrlHint.className = "field-hint ok";
  } else if (jiraUrlVal) {
    jiraUrlHint.textContent = "ℹ️ 将自动按该主页推导直连 REST API v2 地址（/rest/api/2）。";
    jiraUrlHint.className = "field-hint muted";
  } else if (creds.jira_url || creds.jira_api_base) {
    jiraUrlHint.textContent = "✅ 本机已保存 Jira 地址，留空将沿用现有配置。";
    jiraUrlHint.className = "field-hint ok";
  } else {
    jiraUrlHint.textContent = "未在当前工程自动发现 Jira；如需启用请粘贴 Jira 主页地址。";
    jiraUrlHint.className = "field-hint muted";
  }
  const jiraTokHint = document.getElementById("hint-jira-token");
  jiraTokHint.textContent = creds.jira_has_token
    ? "✅ 本机已保存 Jira Token，留空即可保持不变；填写新值则覆盖。"
    : "选填；未填写时将跳过 Jira 自动化并在调用时提示补填。";
  jiraTokHint.className = "field-hint " + (creds.jira_has_token ? "ok" : "muted");

  const wsJk = creds.jenkins_discovered || {};
  const jkUrlVal = document.getElementById("inp-jenkins-url").value.trim();
  const jkEffUrl = jkUrlVal || creds.jenkins_effective_url || wsJk.url || "";
  const jkHostMatchesWs = wsJk.url && (!jkUrlVal || extractHost(jkUrlVal) === extractHost(wsJk.url));
  const bJk = document.getElementById("badge-svc-jenkins");
  const jkWillReady = !!jkEffUrl
    && !!(document.getElementById("inp-jenkins-user").value.trim() || creds.jenkins_user)
    && !!(document.getElementById("inp-jenkins-token").value.trim() || creds.jenkins_has_token);
  bJk.textContent = jkWillReady ? "Jenkins 已就绪" : "Jenkins 未配置（选填）";
  bJk.className = "pill " + (jkWillReady ? "ok" : "warn");
  const jkUrlHint = document.getElementById("hint-jenkins-url");
  if (jkHostMatchesWs && wsJk.source) {
    jkUrlHint.textContent = `✅ 已从工作区自动发现 Jenkins 地址（${wsJk.source}）。`;
    jkUrlHint.className = "field-hint ok";
  } else if (jkUrlVal) {
    jkUrlHint.textContent = "ℹ️ 将自动提取该链接的协议与主机端口作为 Jenkins 主页。";
    jkUrlHint.className = "field-hint muted";
  } else if (creds.jenkins_url) {
    jkUrlHint.textContent = "✅ 本机已保存 Jenkins 地址，留空将沿用现有配置。";
    jkUrlHint.className = "field-hint ok";
  } else {
    jkUrlHint.textContent = "未在当前工程自动发现 Jenkins；如需启用请填写主页地址。";
    jkUrlHint.className = "field-hint muted";
  }
  const jkTokHint = document.getElementById("hint-jenkins-token");
  jkTokHint.textContent = creds.jenkins_has_token
    ? "✅ 本机已保存 Jenkins Token，留空即可保持不变；填写新值则覆盖。"
    : "选填；未填写时将跳过 Jenkins 自动监护并在调用时提示补填。";
  jkTokHint.className = "field-hint " + (creds.jenkins_has_token ? "ok" : "muted");

  // 7. Desktop shortcut auto-default (until user touches it)
  if (!desktopShortcutUserTouched) {
    document.getElementById("chk-desktop-shortcut").checked = hasNonAgy || !!p.desktop_shortcut_exists;
  }
  document.getElementById("lbl-desktop-shortcut").innerHTML = p.desktop_shortcut_exists
    ? '在桌面更新独立 <strong>RA Coordinator Monitor</strong> 监控窗快捷方式（当前桌面已存在）'
    : '在桌面创建独立 <strong>RA Coordinator Monitor</strong> 监控窗快捷方式（双击直开看门狗看板）';

  // 8. Dynamic primary button label & Live Plan Summary with real diff details
  const installedTargets = agentsArr.filter(a => p.agents && p.agents[a] && p.agents[a].installed);
  const freshTargets = agentsArr.filter(a => !(p.agents && p.agents[a] && p.agents[a].installed));
  const pendingChanges = collectPendingUpdates(agentsArr, p);
  const needInstallBridge = hasAgy && feishuMode === "bridge" && !agyInfo.bridge_installed;

  let actionLabel = "执行安装";
  if (freshTargets.length && installedTargets.length) {
    actionLabel = pendingChanges.length
      ? `安装 [${freshTargets.join(", ")}] / 更新 [${installedTargets.join(", ")}] (${pendingChanges.length} 个文件)`
      : `安装 [${freshTargets.join(", ")}] / 校验 [${installedTargets.join(", ")}]`;
  } else if (freshTargets.length) {
    actionLabel = `执行全新安装 [${freshTargets.join(", ")}]`;
  } else if (needInstallBridge) {
    actionLabel = `安装 feishu-bridge 并同步 [${installedTargets.join(", ")}]`;
  } else if (pendingChanges.length) {
    actionLabel = `执行更新 [${installedTargets.join(", ")}]（${pendingChanges.length} 个文件有变更）`;
  } else {
    actionLabel = `应用配置 / 重新校验 [${installedTargets.join(", ")}]（代码已是最新）`;
  }
  document.getElementById("btn-install").textContent = actionLabel;

  const planLines = [];
  const diffTag = pendingChanges.length
    ? `<strong style="color:#fde68a">${pendingChanges.length} 个文件待同步更新</strong>`
    : (installedTargets.length && !freshTargets.length && !needInstallBridge ? `<span style="color:#86efac">代码已是最新（0 处差异），仅应用配置</span>` : "全新写入核心文件");
  planLines.push(`目标 Agent：<strong>${esc(agentsArr.join(", "))}</strong> · ${diffTag}`);
  if (feishuMode === "none") {
    planLines.push(`飞书接入：<code>none</code>（纯本地，不写入飞书参数）`);
  } else if (feishuMode === "notify") {
    planLines.push(`飞书接入：<code>notify</code> 单向推送${!feishuInfo.installed ? "（⚠️ 本机尚未装 feishu-cli，装完后可补装）" : ""}`);
  } else {
    const multiSuffix = hasNonAgy ? `；非 AGY 目标 (${esc(nonAgy.join(", "))}) 自动启用 <code>notify</code> 单向推送` : "";
    const bridgeVerb = agyInfo.bridge_installed ? (bHasUpdates ? `更新 (${bdiff.changed_count} 个文件)` : "已是最新") : "新安装";
    planLines.push(
      wsWillDowngrade
        ? `飞书接入：<code>bridge</code> → <strong style="color:#fde68a">因活跃 WS 冲突且未指定独立 Profile，将自动降级为 notify</strong>`
        : `飞书接入：<code>bridge</code>（AGY <code>feishu-bridge</code>：${bridgeVerb}${bridgeProfileVal ? "，独立 Bot Profile=" + esc(bridgeProfileVal) : ""}${multiSuffix}）`
    );
  }
  const effBuild = buildInp.value.trim() || (detectedCfg ? `自动(${detectedCfg})` : "自动探测");
  planLines.push(`工程与构建：<code>${esc(document.getElementById("inp-project-root").value.trim() || projInfo.root || "C:\\Zero")}</code> · UE 构建 <code>${esc(effBuild)}</code>`);
  planLines.push(`外部服务：Jira ${jiraWillReady ? '<span style="color:#86efac">已就绪</span>' : '<span style="color:#fde68a">未配置(可稍后补填)</span>'} · Jenkins ${jkWillReady ? '<span style="color:#86efac">已就绪</span>' : '<span style="color:#fde68a">未配置(可稍后补填)</span>'}`);
  const extras = [];
  if (hasNonAgy) extras.push(document.getElementById("chk-start-daemon").checked ? "立即启动 Standalone 看门狗" : "不自动拉起守护进程");
  if (document.getElementById("chk-desktop-shortcut").checked) extras.push("创建桌面监控快捷方式");
  if (extras.length) planLines.push(`附加动作：${extras.join(" · ")}`);

  const diffHtml = pendingChanges.length
    ? `<details class="diff-details"><summary>查看待同步更新的 ${pendingChanges.length} 个文件清单</summary><pre style="max-height:150px;margin-top:6px;">${esc(pendingChanges.join("\n"))}</pre></details>`
    : "";
  document.getElementById("live-plan-box").innerHTML =
    `<strong>📋 当前生效安装计划（随选项实时联动）</strong><ul>` + planLines.map(x => `<li>${x}</li>`).join("") + `</ul>` + diffHtml;

  // 9. Uninstall section coupled with selectedAgents & installed state
  const unSummary = document.getElementById("uninstall-summary");
  const unHint = document.getElementById("uninstall-hint");
  const unBridgeWrap = document.getElementById("wrap-un-bridge");
  const unBridgeChk = document.getElementById("chk-un-bridge");
  const canUnBridge = hasAgy && !!agyInfo.bridge_installed;
  unBridgeWrap.classList.toggle("hidden", !canUnBridge);
  if (!canUnBridge) unBridgeChk.checked = false;

  const hasUninstallable = installedTargets.length > 0 || (canUnBridge && unBridgeChk.checked);
  document.getElementById("btn-un-dry").disabled = !hasUninstallable;
  document.getElementById("btn-un-confirm").disabled = !hasUninstallable;
  document.getElementById("btn-un-dry").textContent = `预演卸载 [${agentsArr.join(", ")}]`;
  document.getElementById("btn-un-confirm").textContent = `确认卸载 [${agentsArr.join(", ")}]`;
  if (hasUninstallable) {
    unSummary.textContent = `⚠️ 卸载已安装组件（当前已装目标：${installedTargets.join(", ") || "feishu-bridge"}）`;
    unHint.innerHTML = `将仅清理所选 Agent（<code>${esc(agentsArr.join(", "))}</code>）的插件 / 全局 Skills / Hook 与桌面快捷方式，绝不触碰 Zero SVN 或 <code>~/.jira</code> / <code>~/.jenkins</code> / <code>~/.feishu-cli</code> 凭据。`;
  } else {
    unSummary.textContent = `⚠️ 卸载已安装组件（当前选中的 [${agentsArr.join(", ")}] 均未安装）`;
    unHint.textContent = "当前选中的目标 Agent 尚未安装组件，如需卸载其它已装 Agent 请先在上方选中对应卡片。";
  }
}

// Event wiring for reactive coupling
document.querySelectorAll(".agent-card").forEach(c => {
  c.onclick = () => {
    const a = c.dataset.agent;
    if (selectedAgents.has(a)) {
      if (selectedAgents.size > 1) selectedAgents.delete(a);
      else toast("请至少保留一个目标 AI Agent");
    } else {
      selectedAgents.add(a);
    }
    renderAllCoupledUI();
  };
});

document.querySelectorAll(".feishu-card").forEach(c => {
  c.onclick = () => {
    const m = c.dataset.mode;
    if (m === "bridge" && !selectedAgents.has("agy")) {
      toast("Tier 2 飞书双向遥控仅支持 Antigravity (AGY)，请先在上方选中 AGY 卡片");
      return;
    }
    feishuMode = m;
    renderAllCoupledUI();
  };
});

[
  ["inp-ue-build-config", "ue_build_config"],
  ["inp-engine-root", "engine_root"],
  ["inp-archive-dir", "archive_doc_dir"],
  ["inp-feishu-profile", "feishu_profile"],
  ["inp-bridge-profile", "bridge_profile"],
  ["inp-owner-open-id", "owner_open_id"],
  ["inp-jira-url", "jira_url"],
  ["inp-jira-token", "jira_token"],
  ["inp-jenkins-url", "jenkins_url"],
  ["inp-jenkins-user", "jenkins_user"],
  ["inp-jenkins-token", "jenkins_token"],
].forEach(([id, key]) => {
  const el = document.getElementById(id);
  el.addEventListener("input", () => {
    dirtyFields.add(key);
    renderAllCoupledUI();
  });
});

document.getElementById("chk-pie-gate").onchange = () => { dirtyFields.add("require_pie_visual_evidence"); renderAllCoupledUI(); };
document.getElementById("chk-nontech-jira").onchange = () => { dirtyFields.add("jira_non_technical_comment_policy"); renderAllCoupledUI(); };
document.getElementById("chk-desktop-shortcut").onchange = () => { desktopShortcutUserTouched = true; renderAllCoupledUI(); };
document.getElementById("chk-start-daemon").onchange = renderAllCoupledUI;
document.getElementById("chk-force-bridge").onchange = renderAllCoupledUI;
document.getElementById("chk-un-bridge").onchange = renderAllCoupledUI;

// Direct folder pickers & open-dir buttons
document.getElementById("btn-pick-project-root").onclick = () => pickFolderInto("inp-project-root", "选择 Zero SVN 工程根目录", "project_root", true);
document.getElementById("btn-pick-engine-root").onclick = () => pickFolderInto("inp-engine-root", "选择 UE 引擎源码目录", "engine_root", false);
document.getElementById("btn-pick-archive-dir").onclick = () => pickFolderInto("inp-archive-dir", "选择个人技术留档目录", "archive_doc_dir", false);
document.getElementById("btn-pick-skills-dir").onclick = () => pickFolderInto("inp-skills-dir", "选择自定义全局 Skills 目录", "", false);
document.getElementById("btn-open-iso-py-dir").onclick = () => {
  const isoDir = probeData && probeData.python && probeData.python.isolated_dir;
  openDirPath(isoDir || "");
};
document.getElementById("btn-open-feishu-dir").onclick = () => {
  const fi = (probeData && probeData.feishu) || {};
  const val = document.getElementById("inp-feishu-profile").value.trim() || fi.active_profile || "";
  openDirPath(resolveProfileDirPath(val));
};
document.getElementById("btn-open-bridge-profile-dir").onclick = () => {
  const fi = (probeData && probeData.feishu) || {};
  const val = document.getElementById("inp-bridge-profile").value.trim()
    || document.getElementById("inp-feishu-profile").value.trim()
    || fi.active_profile
    || "";
  openDirPath(resolveProfileDirPath(val));
};

// Project root auto-reprobe on blur / Enter / debounced input / button click
const projInp = document.getElementById("inp-project-root");
projInp.addEventListener("input", () => {
  dirtyFields.add("project_root");
  clearTimeout(projectProbeTimer);
  projectProbeTimer = setTimeout(() => runProbe(false), 500);
});
projInp.addEventListener("change", () => { clearTimeout(projectProbeTimer); runProbe(false); });
document.getElementById("btn-probe-project").onclick = () => { clearTimeout(projectProbeTimer); runProbe(false); };

function renderProbeBadges(p) {
  const pills = [];
  const pyIso = !!(p.python && p.python.isolated);
  const sqVer = (p.python && p.python.sqlite_version) ? ` · SQLite ${p.python.sqlite_version}` : "";
  const pyLabel = pyIso
    ? `🔒 私有隔离 Python ${p.python.version}${sqVer}`
    : `Python ${p.python.version}${sqVer}`;
  pills.push(`<span class="pill ${p.python.supported?(pyIso?'info':'ok'):'err'}">${esc(pyLabel)}</span>`);
  const isoBanner = document.getElementById("isolated-python-banner");
  if (pyIso) {
    isoBanner.classList.remove("hidden");
    document.getElementById("iso-py-title").textContent =
      `🔒 已自动启用流水线专用隔离 Python ${p.python.version}（严格不外溢模式）`;
    document.getElementById("iso-py-path").textContent = p.python.executable || p.python.isolated_dir || "";
  } else {
    isoBanner.classList.add("hidden");
  }
  pills.push(`<span class="pill ${p.tools.svn?'ok':'err'}">SVN ${p.tools.svn?'OK':'缺失'}</span>`);
  pills.push(`<span class="pill ${p.project.found?'ok':'warn'}">Zero: ${esc(p.project.root)}</span>`);
  pills.push(`<span class="pill ${p.project.detected_ue_build_config?'info':'warn'}">UE Build: ${esc(p.project.detected_ue_build_config || '未探测到')}</span>`);
  pills.push(`<span class="pill ${p.project.has_arv_docs?'ok':'warn'}">ARV Docs ${p.project.has_arv_docs?'OK':'需 svn update'}</span>`);
  pills.push(`<span class="pill ${p.credentials.jira_ready?'ok':'warn'}">Jira 凭据 ${p.credentials.jira_ready?'就绪':'待配置'}</span>`);
  pills.push(`<span class="pill ${p.credentials.jenkins_ready?'ok':'warn'}">Jenkins 凭据 ${p.credentials.jenkins_ready?'就绪':'待配置'}</span>`);
  pills.push(`<span class="pill ${p.feishu.installed?'ok':'warn'}">feishu-cli ${p.feishu.installed?'已安装':'未安装'}</span>`);
  document.getElementById("probe-pills").innerHTML = pills.join("");

  ["agy", "codex"].forEach(a => {
    const info = (p.agents && p.agents[a]) || {};
    const d = info.diff || {};
    const wrap = document.getElementById("badge-" + a);
    const parts = [];
    if (info.installed) {
      if (d.changed_count > 0) {
        parts.push(`<span class="pill warn" title="${esc((d.changed_files || []).join(', '))}">有 ${d.changed_count} 处更新</span>`);
      } else {
        parts.push(`<span class="pill ok">已安装 · 最新</span>`);
      }
    } else if (info.detected) {
      parts.push(`<span class="pill info">已检测到</span>`);
    } else {
      parts.push(`<span class="pill muted-pill">未检测到</span>`);
    }
    if (a === "agy" && info.bridge_installed) {
      const bd = info.bridge_diff || {};
      if (bd.changed_count > 0) {
        parts.push(`<span class="pill warn" title="${esc((bd.changed_files || []).join(', '))}">+ Bridge ${bd.changed_count} 处更新</span>`);
      } else {
        parts.push(`<span class="pill ok">+ Bridge 最新</span>`);
      }
    }
    wrap.innerHTML = parts.join("");
  });

  const dl = document.getElementById("feishu-profiles-list");
  dl.innerHTML = (p.feishu.profiles || []).map(x => `<option value="${esc(x.name)}"></option>`).join("");
}

function hydrateInitialFormFromProbe(p) {
  const installed = ["agy", "codex"].filter(a => p.agents[a] && p.agents[a].installed);
  if (installed.length) {
    installed.forEach(a => selectedAgents.add(a));
  } else if (p.agents.agy && p.agents.agy.detected) {
    selectedAgents.add("agy");
  } else if (p.agents.detected && p.agents.detected.length) {
    selectedAgents.add(p.agents.detected[0]);
  } else {
    selectedAgents.add("agy");
  }

  const exCfg = getActiveExistingConfig();
  document.getElementById("inp-project-root").value = exCfg.project_root || p.project.root || "";
  if (exCfg.ue_build_config) document.getElementById("inp-ue-build-config").value = exCfg.ue_build_config;
  if (exCfg.engine_root) document.getElementById("inp-engine-root").value = exCfg.engine_root;
  if (exCfg.archive_doc_dir) document.getElementById("inp-archive-dir").value = exCfg.archive_doc_dir;
  if (exCfg.feishu_profile) document.getElementById("inp-feishu-profile").value = exCfg.feishu_profile;
  // Only pre-fill bridge_profile when it is actually distinct from feishu_profile (multi-Bot isolation)
  if (exCfg.bridge_profile && exCfg.bridge_profile !== exCfg.feishu_profile) {
    document.getElementById("inp-bridge-profile").value = exCfg.bridge_profile;
  }
  if (typeof exCfg.require_pie_visual_evidence === "boolean") {
    document.getElementById("chk-pie-gate").checked = exCfg.require_pie_visual_evidence;
  }
  if (typeof exCfg.jira_non_technical_comment_policy === "boolean") {
    document.getElementById("chk-nontech-jira").checked = exCfg.jira_non_technical_comment_policy;
  }

  if (selectedAgents.has("agy") && p.agents.agy && p.agents.agy.bridge_installed) {
    feishuMode = "bridge";
  } else if (Object.keys(exCfg).length) {
    feishuMode = exCfg.feishu_notify_enabled ? "notify" : "none";
  } else {
    feishuMode = p.feishu.installed ? "notify" : "none";
  }

  // Hydrate non-secret Jira / Jenkins homepages (auto-fills workspace discovery when unconfigured; never pre-fills tokens)
  const creds = p.credentials || {};
  const initJiraUrl = creds.jira_url || (creds.jira_discovered && creds.jira_discovered.homepage) || "";
  if (initJiraUrl) document.getElementById("inp-jira-url").value = initJiraUrl;
  const initJkUrl = creds.jenkins_url || (creds.jenkins_discovered && creds.jenkins_discovered.url) || "";
  if (initJkUrl) document.getElementById("inp-jenkins-url").value = initJkUrl;
  if (creds.jenkins_user) document.getElementById("inp-jenkins-user").value = creds.jenkins_user;
  // Auto-expand services card for first-time users who haven't configured Jira or Jenkins yet
  document.getElementById("svc-config-details").open = !(creds.jira_ready && creds.jenkins_ready);
}

async function runProbe(isInitial) {
  const projOverride = document.getElementById("inp-project-root").value.trim();
  const url = "/api/probe" + (projOverride ? `?project_root=${encodeURIComponent(projOverride)}` : "");
  probeData = await apiGet(url);
  renderProbeBadges(probeData);
  if (isInitial && !initializedFromProbe) {
    initializedFromProbe = true;
    hydrateInitialFormFromProbe(probeData);
    const hydratedProj = document.getElementById("inp-project-root").value.trim();
    if (hydratedProj && hydratedProj.toLowerCase() !== String((probeData.project && probeData.project.root) || "").toLowerCase()) {
      probeData = await apiGet(`/api/probe?project_root=${encodeURIComponent(hydratedProj)}`);
      renderProbeBadges(probeData);
    }
  } else if (probeData && probeData.credentials) {
    const creds = probeData.credentials;
    const jEl = document.getElementById("inp-jira-url");
    if (!dirtyFields.has("jira_url") && !jEl.value.trim() && creds.jira_discovered && creds.jira_discovered.homepage) {
      jEl.value = creds.jira_discovered.homepage;
    }
    const kEl = document.getElementById("inp-jenkins-url");
    if (!dirtyFields.has("jenkins_url") && !kEl.value.trim() && creds.jenkins_discovered && creds.jenkins_discovered.url) {
      kEl.value = creds.jenkins_discovered.url;
    }
  }
  renderAllCoupledUI();
}

function collectInstallPayload(dryRun) {
  const agents = Array.from(selectedAgents);
  const nonAgy = agents.filter(a => a !== "agy");
  const payload = {
    agents,
    is_update: true,
    dry_run: !!dryRun,
    project_root: document.getElementById("inp-project-root").value.trim(),
    feishu_mode: feishuMode,
    enable_bridge: feishuMode === "bridge",
    force_bridge: feishuMode === "bridge" && document.getElementById("chk-force-bridge").checked,
    start_standalone_daemon: document.getElementById("chk-start-daemon").checked,
    desktop_shortcut: document.getElementById("chk-desktop-shortcut").checked,
    skills_dir: nonAgy.length === 1 ? document.getElementById("inp-skills-dir").value.trim() : "",
  };
  if (feishuMode !== "none") {
    if (dirtyFields.has("feishu_profile") || document.getElementById("inp-feishu-profile").value.trim()) {
      payload.feishu_profile = document.getElementById("inp-feishu-profile").value.trim();
    }
    const oid = document.getElementById("inp-owner-open-id").value.trim();
    if (oid) payload.owner_open_id = oid;
  }
  if (feishuMode === "bridge") {
    const bp = document.getElementById("inp-bridge-profile").value.trim();
    if (bp) payload.bridge_profile = bp;
  }
  const jTok = document.getElementById("inp-jira-token").value.trim();
  const kTok = document.getElementById("inp-jenkins-token").value.trim();
  [
    ["inp-ue-build-config", "ue_build_config"],
    ["inp-engine-root", "engine_root"],
    ["inp-archive-dir", "archive_doc_dir"],
    ["inp-jira-url", "jira_url"],
    ["inp-jenkins-url", "jenkins_url"],
    ["inp-jenkins-user", "jenkins_user"],
  ].forEach(([id, key]) => {
    const v = document.getElementById(id).value.trim();
    if (dirtyFields.has(key)) payload[key] = v;
    else if (v && (key === "ue_build_config" || key === "engine_root" || key === "archive_doc_dir")) payload[key] = v;
    else if (v && key === "jira_url" && jTok) payload[key] = v;
    else if (v && key === "jenkins_url" && (kTok || dirtyFields.has("jenkins_user"))) payload[key] = v;
    else if (v && key === "jenkins_user" && kTok) payload[key] = v;
  });
  if (jTok) payload.jira_token = jTok;
  if (kTok) payload.jenkins_token = kTok;
  if (dirtyFields.has("require_pie_visual_evidence")) {
    payload.require_pie_visual_evidence = document.getElementById("chk-pie-gate").checked;
  }
  if (dirtyFields.has("jira_non_technical_comment_policy")) {
    payload.jira_non_technical_comment_policy = document.getElementById("chk-nontech-jira").checked;
  }
  return payload;
}

async function submitInstall(dryRun) {
  const box = document.getElementById("install-result");
  box.innerHTML = `<div class="alert info">正在执行${dryRun ? "预演" : "安装/更新"}...</div>`;
  const res = await apiPost("/api/install", collectInstallPayload(dryRun));
  const warnHtml = (res.warnings || []).map(w => `<div class="alert warn">⚠️ ${esc(w)}</div>`).join("");
  const statusCls = res.ok ? "ok" : "err";
  const summary = res.ok
    ? (dryRun ? "✅ 预演成功（未写入任何文件）" : `✅ 操作完成：目标 [${esc((res.agents||[]).join(", "))}] · 飞书模式=${esc(res.feishu_mode)}`)
    : `❌ 失败：${esc(res.error || "未知错误")}`;
  box.innerHTML = `<div class="alert ${statusCls}"><strong>${summary}</strong></div>` + warnHtml + `<pre>${esc(JSON.stringify(res, null, 2))}</pre>`;
  if (res.ok && !dryRun) {
    toast("安装/配置同步完成！");
    document.getElementById("btn-post-launch-monitor").classList.remove("hidden");
    await runProbe(false);
  }
}

async function submitUninstall(confirmApply) {
  const agents = Array.from(selectedAgents);
  if (confirmApply && !confirm(`确认卸载目标 Agent [${agents.join(", ")}] 的 RA Task Pipeline 组件？`)) {
    return;
  }
  const box = document.getElementById("uninstall-result");
  box.innerHTML = `<div class="alert info">正在执行${confirmApply ? "卸载" : "卸载预演"}...</div>`;
  const nonAgy = agents.filter(a => a !== "agy");
  const res = await apiPost("/api/uninstall", {
    agents,
    with_bridge: selectedAgents.has("agy") && document.getElementById("chk-un-bridge").checked,
    skills_dir: nonAgy.length === 1 ? document.getElementById("inp-skills-dir").value.trim() : "",
    confirm: !!confirmApply,
  });
  const cls = res.ok ? (confirmApply ? "ok" : "info") : "err";
  box.innerHTML = `<div class="alert ${cls}"><strong>${res.ok ? (confirmApply ? "✅ 卸载完成" : "ℹ️ 卸载预演（未删除文件）") : "❌ 卸载失败"}</strong></div><pre>${esc(JSON.stringify(res, null, 2))}</pre>`;
  if (res.ok && confirmApply) {
    toast("已完成卸载");
    await runProbe(false);
  }
}

async function launchStandaloneMonitor() {
  const res = await apiPost("/api/launch-monitor", {});
  if (res.ok) {
    toast(`已拉起独立监控窗口 (PID ${res.pid})，可随时关闭本安装器`);
  } else {
    toast(`启动监控窗口失败: ${res.error || "未知错误"}`);
  }
}

document.getElementById("btn-reprobe").onclick = () => runProbe(false);
document.getElementById("btn-dry-run").onclick = () => submitInstall(true);
document.getElementById("btn-install").onclick = () => submitInstall(false);
document.getElementById("btn-un-dry").onclick = () => submitUninstall(false);
document.getElementById("btn-un-confirm").onclick = () => submitUninstall(true);
document.getElementById("btn-post-launch-monitor").onclick = launchStandaloneMonitor;

async function runDoctor() {
  const box = document.getElementById("doctor-table");
  box.innerHTML = `<div class="muted">体检中...</div>`;
  const live = document.getElementById("chk-live-doc").checked ? "1" : "0";
  const proj = document.getElementById("inp-project-root").value.trim();
  const res = await apiGet(`/api/doctor?live=${live}&project_root=${encodeURIComponent(proj)}`);
  const checks = res.checks || [];
  box.innerHTML = `<table><tr><th>状态</th><th>检查项</th><th>详情</th></tr>` +
    checks.map(c => {
      const cls = c.status === "PASS" ? "ok" : (c.status === "WARN" ? "warn" : "err");
      return `<tr><td><span class="pill ${cls}">${esc(c.status)}</span></td><td><code>${esc(c.check)}</code></td><td>${esc(c.detail)}</td></tr>`;
    }).join("") + `</table>`;
}
document.getElementById("btn-run-doctor").onclick = runDoctor;

(async () => {
  await runProbe(true);
  if (INITIAL_TAB && INITIAL_TAB !== "install") switchTab(INITIAL_TAB);
})();
</script>
</body>
</html>
"""


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    # On Windows, SO_REUSEADDR allows two processes to co-bind the same port (routing traffic to the stale one).
    allow_reuse_address = os.name != "nt"


def create_gui_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    home: Optional[Path] = None,
    initial_tab: str = "install",
) -> Tuple[_ThreadingHTTPServer, str]:
    token = secrets.token_urlsafe(24)

    class GuiHandler(http.server.BaseHTTPRequestHandler):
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

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path in ("/", "/index.html"):
                html = GUI_HTML_TEMPLATE.replace("__SESSION_TOKEN__", token).replace("__INITIAL_TAB__", initial_tab)
                self._send_html(html)
                return
            if parsed.path == "/api/probe":
                proj = (qs.get("project_root") or [""])[0]
                argv = ["probe", "--json"]
                if proj:
                    argv.extend(["--project-root", proj])
                if home is not None:
                    argv.extend(["--home", str(home)])
                _, data = _invoke_installer_json(argv)
                self._send_json(200, data)
                return
            if parsed.path == "/api/doctor":
                proj = (qs.get("project_root") or [""])[0]
                live = (qs.get("live") or ["0"])[0] in ("1", "true")
                argv = ["doctor", "--json"]
                if proj:
                    argv.extend(["--project-root", proj])
                if live:
                    argv.append("--live")
                if home is not None:
                    argv.extend(["--home", str(home)])
                _, data = _invoke_installer_json(argv)
                self._send_json(200, data)
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            if self.headers.get("X-Session-Token") != token:
                self._send_json(403, {"ok": False, "error": "Forbidden: invalid session token"})
                return
            parsed = urllib.parse.urlparse(self.path)
            body = self._read_json_body()
            if parsed.path == "/api/install":
                argv = build_install_argv_from_payload(body, home=home)
                _, data = _invoke_installer_json(argv)
                self._send_json(200, data)
                return
            if parsed.path == "/api/uninstall":
                argv = build_uninstall_argv_from_payload(body, home=home)
                _, data = _invoke_installer_json(argv)
                self._send_json(200, data)
                return
            if parsed.path == "/api/launch-monitor":
                res = launch_detached_monitor(home=home)
                self._send_json(200, res)
                return
            if parsed.path == "/api/pick-dir":
                res = pick_directory_dialog(
                    title=str(body.get("title") or "选择目录"),
                    initial_dir=str(body.get("initial_dir") or ""),
                )
                self._send_json(200, res)
                return
            if parsed.path == "/api/open-dir":
                res = open_directory_in_explorer(str(body.get("path") or ""))
                self._send_json(200, res)
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

    srv = _ThreadingHTTPServer((host, port), GuiHandler)
    return srv, token


def main(argv: Optional[List[str]] = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Launch zero-dependency Installer & Doctor WebGUI.")
    parser.add_argument("--port", type=int, default=0, help="Localhost port on 127.0.0.1 (0 = prefer 18765 then ephemeral)")
    parser.add_argument("--tab", default="install", choices=["install", "doctor"], help="Initial active tab")
    parser.add_argument("--no-open", action="store_true", help="Print URL without opening a window")
    parser.add_argument("--browser-tab", action="store_true", help="Open in default browser tab instead of isolated app window")
    parser.add_argument("--home", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    home_p = Path(args.home).resolve() if args.home else None
    srv, _ = coord_dashboard._bind_preferred_server(
        create_gui_server,
        preferred_port=18765,
        requested_port=args.port,
        home=home_p,
        initial_tab=args.tab,
    )
    actual_port = srv.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    print(f"RA Task Pipeline Installer WebGUI running at: {url}", flush=True)

    app_proc = None
    tmp_profile = None
    if not args.no_open:
        app_proc, tmp_profile, mode = coord_dashboard.launch_isolated_app_window(
            url, width=1220, height=900, browser_tab=bool(args.browser_tab)
        )
        print(
            f"Launch mode: {mode} (zero browser history pollution)" if mode != "default_browser_tab" else f"Launch mode: {mode}",
            flush=True,
        )
        if mode == "manual_url_only":
            msg = (
                f"No Edge/Chrome/Firefox found for isolated app launch.\n"
                f"Open manually in an InPrivate/Incognito window:\n{url}"
            )
            print(msg, flush=True)
            coord_dashboard.show_windowless_notice("RA Task Pipeline Installer", msg, is_error=False)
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
        coord_dashboard.show_windowless_notice("RA Task Pipeline Installer Error", f"Failed to start installer:\n{_ex}", is_error=True)
        raise
