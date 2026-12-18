#!/usr/bin/env python3
"""Unified installer, upgrader, environment prober, and health doctor for ra-agent-toolkit.

Supports:
  - Antigravity (AGY) first-class plugins:
      ~/.gemini/config/plugins/ra-task-pipeline  (Coordinator Sidecar + PreToolUse Hook + 8 Skills)
      ~/.gemini/config/plugins/feishu-bridge     (Optional AGY companion Feishu Bot remote bridge)
  - Codex (built-in preset) & any other skills-compatible agent (via `--agent <name> --skills-dir <dir>`):
      ~/.ra-task-pipeline/ + ~/.codex/skills/ (or --skills-dir) + per-Agent `agent_bridges/<agent>.py` + optional standalone daemon

Design guarantees:
  - Python 3 standard library only (zero third-party deps).
  - Never prints or copies personal credentials/tokens.
  - Idempotent upgrades: NEVER clobbers existing config.json values; merges only new default keys + explicit CLI overrides.
  - Feishu 3-tier compatibility:
      none   = Pure local mode (`feishu_notify_enabled: false`), no feishu-cli required
      notify = Doc reading + one-way REST alerts (safely coexists with any existing Feishu Bot / custom profile / legacy layout)
      bridge = Full AGY two-way Feishu Bot remote control (checks active WebSocket consumers to prevent dual-bot conflicts)
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import urllib.parse

REPO_ROOT = Path(__file__).resolve().parent
SRC_PIPELINE = REPO_ROOT / "plugins" / "ra-task-pipeline"
SRC_BRIDGE = REPO_ROOT / "plugins" / "feishu-bridge"

if str(SRC_PIPELINE / "scripts") not in sys.path:
    sys.path.insert(0, str(SRC_PIPELINE / "scripts"))

from common import (  # noqa: E402
    build_feishu_cli_cmd,
    configure_utf8_stdio,
    detect_latest_ue_build_config,
    discover_agy_project_id,
    discover_workspace_jenkins_url,
    discover_workspace_jira_transport,
    is_isolated_python,
    normalize_service_homepage,
    python_cli_prefix,
    read_isolated_python_info,
)

PUBLIC_ENTRY_SKILLS = ("ra-task-flow",)

PRIVATE_PIPELINE_SKILLS = (
    "jira-ra-ops",
    "jenkins-ra-ops",
    "feishu-content-reader",
    "agent-bugfix-verification",
    "agent-feature-verification",
    "ra-coordinator-control",
    "zero-svn-delivery",
)

ALL_PIPELINE_SKILLS = PUBLIC_ENTRY_SKILLS + PRIVATE_PIPELINE_SKILLS

CODEX_ENTRY_OPENAI_YAML = (
    "interface:\n"
    '  display_name: "RA Task Flow"\n'
    '  short_description: "Explicit-invocation ProjectRA/Zero end-to-end delivery pipeline"\n'
    '  default_prompt: "Use $ra-task-flow to run the ProjectRA/Zero task delivery pipeline."\n'
    "policy:\n"
    "  allow_implicit_invocation: false\n"
)

SUPPORTED_AGENTS = ("agy", "codex")
CUSTOM_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
FEISHU_CLI_REPO_URL = "https://github.com/riba2534/feishu-cli"
FEISHU_CLI_RELEASES_URL = "https://github.com/riba2534/feishu-cli/releases"

# Unified workflow across all Agents: do NOT strip manager-agent-runbook.md or archive-session;
# non-AGY agents each unlock those capabilities independently via <core_root>/agent_bridges/<agent>.py.
NON_AGY_EXCLUDED_SKILL_RELPATHS: set[str] = set()

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
DESKTOP_MONITOR_SHORTCUT_NAME = "RA Coordinator Monitor.lnk"


def _console_python_exe() -> str:
    """Return console python.exe even when invoked in-process under pythonw.exe on Windows."""
    cur = Path(sys.executable)
    if os.name == "nt" and cur.name.lower() == "pythonw.exe":
        cand = cur.with_name("python.exe")
        if cand.is_file():
            return str(cand)
    return str(cur)


def _windowless_python_exe() -> str:
    """Return sibling pythonw.exe on Windows when available, else console python."""
    cur = Path(sys.executable)
    if os.name == "nt":
        if cur.name.lower() == "pythonw.exe":
            return str(cur)
        cand = cur.with_name("pythonw.exe")
        if cand.is_file():
            return str(cand)
    return str(cur)


def _resolve_desktop_dir(home: Path, *, explicit_home: bool = False) -> Path:
    if not explicit_home and os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "Desktop")
                expanded = Path(os.path.expandvars(str(val)))
                if expanded.is_dir():
                    return expanded
        except Exception:
            pass
    return home / "Desktop"


def _write_monitor_bat(dest_dir: Path, *, py_exe: str, pyw_exe: str, dry_run: bool) -> Path:
    """Generate a self-contained windowless monitor.bat inside an installed plugin/core dir."""
    monitor_bat = dest_dir / "monitor.bat"
    if not dry_run:
        dest_dir.mkdir(parents=True, exist_ok=True)
        content = (
            "@echo off\r\n"
            "setlocal\r\n"
            "chcp 65001 >nul\r\n"
            'set "SCRIPT=%~dp0scripts\\coord_dashboard.py"\r\n'
            'set "PY_EXE=' + py_exe + '"\r\n'
            'set "PYW_EXE=' + pyw_exe + '"\r\n'
            'if not "%~1"=="" (\r\n'
            '    if exist "%PY_EXE%" (\r\n'
            '        "%PY_EXE%" "%SCRIPT%" %*\r\n'
            "        exit /b %errorlevel%\r\n"
            "    )\r\n"
            '    py -3 "%SCRIPT%" %*\r\n'
            "    exit /b %errorlevel%\r\n"
            ")\r\n"
            'if exist "%PYW_EXE%" (\r\n'
            '    start "" "%PYW_EXE%" "%SCRIPT%"\r\n'
            "    exit /b 0\r\n"
            ")\r\n"
            'where pyw >nul 2>nul\r\n'
            "if %errorlevel%==0 (\r\n"
            '    start "" pyw -3 "%SCRIPT%"\r\n'
            "    exit /b 0\r\n"
            ")\r\n"
            'if exist "%PY_EXE%" (\r\n'
            '    "%PY_EXE%" "%SCRIPT%"\r\n'
            "    if errorlevel 1 pause\r\n"
            "    exit /b %errorlevel%\r\n"
            ")\r\n"
            'py -3 "%SCRIPT%"\r\n'
            "if errorlevel 1 pause\r\n"
            "exit /b %errorlevel%\r\n"
        )
        monitor_bat.write_text(content, encoding="utf-8")
    return monitor_bat


def _write_daemon_bats(core_dst: Path, *, py_exe: str, dry_run: bool) -> List[str]:
    """Generate one-click daemon_start.bat / daemon_stop.bat / daemon_status.bat for non-AGY users."""
    specs = [
        ("daemon_start.bat", "daemon start --mode standalone"),
        ("daemon_stop.bat", "daemon stop"),
        ("daemon_status.bat", "daemon status"),
    ]
    created: List[str] = []
    for fname, subcmd in specs:
        p = core_dst / fname
        created.append(str(p))
        if not dry_run:
            core_dst.mkdir(parents=True, exist_ok=True)
            content = (
                "@echo off\r\n"
                "setlocal\r\n"
                "chcp 65001 >nul\r\n"
                'set "SCRIPT=%~dp0scripts\\ra_coord.py"\r\n'
                'set "PY_EXE=' + py_exe + '"\r\n'
                'if exist "%PY_EXE%" (\r\n'
                f'    "%PY_EXE%" "%SCRIPT%" {subcmd} %*\r\n'
                ") else (\r\n"
                f'    py -3 "%SCRIPT%" {subcmd} %*\r\n'
                ")\r\n"
                "set RC=%errorlevel%\r\n"
                'if "%~1"=="" (\r\n'
                "    echo.\r\n"
                "    pause\r\n"
                ")\r\n"
                "exit /b %RC%\r\n"
            )
            p.write_text(content, encoding="utf-8")
    return created


def _create_windows_shortcut(
    lnk_path: Path,
    target_bat: Path,
    *,
    working_dir: Path,
    description: str,
    dry_run: bool,
) -> Dict[str, Any]:
    if os.name != "nt":
        return {"created": False, "path": str(lnk_path), "reason": "non-windows"}
    if dry_run:
        return {"created": False, "dry_run": True, "path": str(lnk_path), "target": str(target_bat)}
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["RA_LNK_PATH"] = str(lnk_path)
    env["RA_LNK_TARGET"] = str(target_bat)
    env["RA_LNK_WORKDIR"] = str(working_dir)
    env["RA_LNK_DESC"] = description
    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        "$sc = $ws.CreateShortcut($env:RA_LNK_PATH); "
        "$sc.TargetPath = $env:RA_LNK_TARGET; "
        "$sc.WorkingDirectory = $env:RA_LNK_WORKDIR; "
        "$sc.Description = $env:RA_LNK_DESC; "
        "$sc.WindowStyle = 7; "
        "$sc.IconLocation = \"$env:SystemRoot\\System32\\shell32.dll,12\"; "
        "$sc.Save()"
    )
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        env=env,
        creationflags=_CREATE_NO_WINDOW,
    )
    return {
        "created": r.returncode == 0 and lnk_path.is_file(),
        "path": str(lnk_path),
        "target": str(target_bat),
        "error": (r.stderr or "").strip()[:300] if r.returncode != 0 else "",
    }


def _resolve_home(args: argparse.Namespace) -> Path:
    raw = str(getattr(args, "home", "") or "").strip()
    return Path(raw).resolve() if raw else Path.home()


def _detect_project_root(explicit: str = "") -> Tuple[str, bool]:
    candidates: List[Path] = []
    if explicit.strip():
        candidates.append(Path(explicit.strip()))
    env_root = os.environ.get("RA_PROJECT_ROOT", "").strip()
    if env_root:
        candidates.append(Path(env_root))
    cwd = Path.cwd()
    for p in [cwd, *cwd.parents[:4]]:
        candidates.append(p)
    for drive in ("C", "D", "E", "F"):
        candidates.append(Path(f"{drive}:\\Zero"))
        candidates.append(Path(f"{drive}:\\ProjectRA\\Zero"))

    seen = set()
    for cand in candidates:
        key = os.path.normcase(str(cand))
        if key in seen:
            continue
        seen.add(key)
        if (cand / "Zero.uproject").is_file():
            return str(cand.resolve()), True
    if explicit.strip():
        return str(Path(explicit.strip())), False
    return r"C:\Zero", False


def _probe_feishu_cli(home: Path) -> Dict[str, Any]:
    exe = shutil.which("feishu-cli") or ""
    feishu_dir = home / ".feishu-cli"
    profiles_dir = feishu_dir / "profiles"
    legacy_cfg = feishu_dir / "config.yaml"
    legacy_layout = legacy_cfg.is_file() and not profiles_dir.is_dir()

    profiles: List[Dict[str, Any]] = []
    active_profile = ""
    if exe:
        try:
            r = subprocess.run(
                [exe, "profile", "list", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                creationflags=_CREATE_NO_WINDOW,
            )
            if r.returncode == 0 and r.stdout.strip():
                parsed = json.loads(r.stdout)
                items = parsed if isinstance(parsed, list) else (parsed.get("profiles") or [])
                for it in items:
                    if isinstance(it, dict):
                        name = str(it.get("name") or "").strip()
                        is_act = bool(it.get("active") or it.get("current"))
                        if name:
                            profiles.append(
                                {
                                    "name": name,
                                    "active": is_act,
                                    "has_token": bool(it.get("has_token") or it.get("authenticated")),
                                    "dir": str(profiles_dir / name),
                                }
                            )
                            if is_act:
                                active_profile = name
        except Exception:
            pass

    if not profiles and profiles_dir.is_dir():
        active_ptr = feishu_dir / "active-profile"
        if active_ptr.is_file():
            try:
                active_profile = active_ptr.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                pass
        for child in sorted(profiles_dir.iterdir()):
            if child.is_dir():
                profiles.append(
                    {
                        "name": child.name,
                        "active": child.name == active_profile,
                        "has_token": (child / "token.json").is_file(),
                        "dir": str(child),
                    }
                )

    # Check active WebSocket event consumers to warn about dual-bot conflicts
    ws_consumers: List[Dict[str, Any]] = []
    events_root = feishu_dir / "events"
    if events_root.is_dir():
        for bus_file in events_root.glob("*/bus.json"):
            try:
                bus = json.loads(bus_file.read_text(encoding="utf-8-sig"))
                consumers = bus if isinstance(bus, list) else (bus.get("consumers") or [])
                for c in consumers:
                    if isinstance(c, dict):
                        ws_consumers.append(
                            {
                                "app_id_dir": bus_file.parent.name,
                                "pid": c.get("pid"),
                                "event_key": c.get("event_key") or c.get("eventKey") or "",
                            }
                        )
            except Exception:
                continue

    if not exe:
        recommended_mode = "none"
    elif ws_consumers:
        recommended_mode = "notify"
    else:
        recommended_mode = "notify"

    return {
        "installed": bool(exe),
        "executable": exe,
        "config_dir": str(feishu_dir),
        "profiles_dir": str(profiles_dir),
        "profiles_dir_exists": profiles_dir.is_dir(),
        "legacy_layout": legacy_layout,
        "active_profile": active_profile,
        "profiles": profiles,
        "active_ws_consumers": ws_consumers,
        "has_active_ws_consumer": bool(ws_consumers),
        "recommended_feishu_mode": recommended_mode,
    }


def _probe_environment(home: Path, project_root_arg: str = "", *, explicit_home: bool = False) -> Dict[str, Any]:
    proj_root_str, proj_found = _detect_project_root(project_root_arg)
    proj_root = Path(proj_root_str)

    gemini_cfg = home / ".gemini" / "config"
    agy_detected = gemini_cfg.is_dir() or bool(shutil.which("agy"))
    agy_zero_pid = discover_agy_project_id(proj_root, config_dir=gemini_cfg) if agy_detected else ""

    codex_detected = (home / ".codex").is_dir() or bool(shutil.which("codex"))

    detected_agents: List[str] = []
    if agy_detected:
        detected_agents.append("agy")
    if codex_detected:
        detected_agents.append("codex")

    agy_pipeline_dir = gemini_cfg / "plugins" / "ra-task-pipeline"
    agy_bridge_dir = gemini_cfg / "plugins" / "feishu-bridge"
    standalone_core_dir = home / ".ra-task-pipeline"

    agy_pipe_cfg = _read_json_safe(agy_pipeline_dir / "config.json")
    agy_bridge_cfg = _read_json_safe(agy_bridge_dir / "sidecars" / "bridge" / "config.json")
    sa_cfg = _read_json_safe(standalone_core_dir / "config.json")

    def _safe_cfg_summary(cfg: Dict[str, Any], bcfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not cfg:
            return {}
        bc = bcfg or {}
        return {
            "project_root": str(cfg.get("project_root") or ""),
            "ue_build_config": str(cfg.get("ue_build_config") or ""),
            "engine_root": str(cfg.get("engine_root") or ""),
            "archive_doc_dir": str(cfg.get("archive_doc_dir") or ""),
            "feishu_notify_enabled": bool(cfg.get("feishu_notify_enabled", True)),
            "feishu_profile": str(cfg.get("feishu_profile") or ""),
            "owner_open_id_set": bool(str(cfg.get("owner_open_id") or "").strip() or str(bc.get("owner_open_id") or "").strip()),
            "require_pie_visual_evidence": bool(cfg.get("require_pie_visual_evidence", True)),
            "jira_non_technical_comment_policy": bool(cfg.get("jira_non_technical_comment_policy", True)),
            "bridge_profile": str(bc.get("feishu_profile") or ""),
            "owner_name": str(bc.get("owner_name") or ""),
        }

    jira_cred_file = home / ".jira" / "credentials.json"
    jenkins_cred_file = home / ".jenkins" / "credentials.json"

    feishu_info = _probe_feishu_cli(home)
    if feishu_info["installed"] and agy_detected and not feishu_info["has_active_ws_consumer"]:
        feishu_info["recommended_feishu_mode"] = "notify"

    desktop_lnk = _resolve_desktop_dir(home, explicit_home=explicit_home) / DESKTOP_MONITOR_SHORTCUT_NAME

    py_exe = _console_python_exe()
    py_iso_info = read_isolated_python_info(py_exe)
    py_md_cli = python_cli_prefix(py_exe, prefer_env_var=True)

    agy_eff_proj = str(agy_pipe_cfg.get("project_root") or proj_root_str)
    agy_pipeline_diff = _compute_sync_diff(
        SRC_PIPELINE,
        agy_pipeline_dir,
        exclude_rel={"config.json", "agent_bridge.py", "hooks.json", "sidecars/coordinator/sidecar.json"},
        adapt_md_core_root=agy_pipeline_dir,
        adapt_md_project_root=agy_eff_proj,
        agent_name="agy",
        python_cli=py_md_cli,
    )
    agy_bridge_diff = _compute_sync_diff(
        SRC_BRIDGE,
        agy_bridge_dir,
        exclude_rel={"sidecars/bridge/config.json", "sidecars/bridge/sidecar.json"},
        adapt_md_core_root=agy_bridge_dir,
        adapt_md_project_root=agy_eff_proj,
        agent_name="agy",
        python_cli=py_md_cli,
    )

    sa_eff_proj = str(sa_cfg.get("project_root") or proj_root_str)
    sa_core_diff = _compute_sync_diff(
        SRC_PIPELINE,
        standalone_core_dir,
        exclude_rel={
            "config.json",
            "agent_bridge.py",
            "hooks.json",
            "plugin.json",
            "sidecars/coordinator/sidecar.json",
        },
        adapt_md_core_root=standalone_core_dir,
        adapt_md_project_root=sa_eff_proj,
        agent_name="standalone",
        python_cli=py_md_cli,
    )

    def _non_agy_agent_diff(agent_name: str, skills_root: Path) -> Dict[str, Any]:
        installed = standalone_core_dir.is_dir() and (skills_root / "ra-task-flow").is_dir()
        if not installed:
            return {
                "installed": False,
                "up_to_date": False,
                "changed_count": 0,
                "added": [],
                "modified": [],
                "changed_files": [],
                "legacy_polluted_skills": [],
            }
        added: List[str] = [f"core/{x}" for x in sa_core_diff["added"]]
        modified: List[str] = [f"core/{x}" for x in sa_core_diff["modified"]]
        for sname in PUBLIC_ENTRY_SKILLS:
            src_s = SRC_PIPELINE / "skills" / sname
            if not src_s.is_dir():
                continue
            sd = _compute_sync_diff(
                src_s,
                skills_root / sname,
                exclude_rel=NON_AGY_EXCLUDED_SKILL_RELPATHS,
                adapt_md_core_root=standalone_core_dir,
                adapt_md_project_root=sa_eff_proj,
                agent_name=agent_name,
                python_cli=py_md_cli,
                rewrite_private_skill_links=True,
            )
            added.extend(f"skills/{sname}/{x}" for x in sd["added"])
            modified.extend(f"skills/{sname}/{x}" for x in sd["modified"])
        if agent_name == "codex":
            oai_path = skills_root / "ra-task-flow" / "agents" / "openai.yaml"
            if not oai_path.is_file():
                added.append("skills/ra-task-flow/agents/openai.yaml")
            else:
                try:
                    actual_oai = oai_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
                except OSError:
                    actual_oai = ""
                if actual_oai != CODEX_ENTRY_OPENAI_YAML:
                    modified.append("skills/ra-task-flow/agents/openai.yaml")
        polluted = _find_legacy_polluted_skills(skills_root)
        for sname in polluted:
            modified.append(f"skills/{sname} (legacy-prune)")
        changed = sorted(set(added + modified))
        return {
            "installed": True,
            "up_to_date": len(changed) == 0,
            "changed_count": len(changed),
            "added": sorted(set(added))[:30],
            "modified": sorted(set(modified))[:30],
            "changed_files": changed[:30],
            "legacy_polluted_skills": polluted,
        }

    codex_diff = _non_agy_agent_diff("codex", home / ".codex" / "skills")

    ws_jira = discover_workspace_jira_transport(proj_root)
    ws_jenkins = discover_workspace_jenkins_url(proj_root)

    jira_cred_data = _read_json_safe(jira_cred_file)
    jira_has_token = bool(str(jira_cred_data.get("token") or "").strip() or os.environ.get("JIRA_AUTHORIZATION", "").strip())
    jira_api_base = str(jira_cred_data.get("api_base") or "").strip() or os.environ.get("JIRA_API_BASE", "").strip()
    jira_browse_url = str(jira_cred_data.get("browse_url") or "").strip() or os.environ.get("JIRA_BROWSE_URL", "").strip()
    jira_proxy_url = str(jira_cred_data.get("proxy_url") or "").strip() or os.environ.get("JIRA_PROXY_URL", "").strip()
    jira_url = normalize_service_homepage(
        str(jira_cred_data.get("url") or jira_cred_data.get("homepage") or "").strip()
        or os.environ.get("JIRA_URL", "").strip()
        or os.environ.get("JIRA_HOMEPAGE", "").strip()
        or jira_browse_url
        or jira_api_base
    )
    jira_effective_url = jira_url or str(ws_jira.get("homepage") or "")
    jira_ready = jira_has_token and bool(jira_api_base or jira_url or ws_jira.get("api_base"))

    jenkins_cred_data = _read_json_safe(jenkins_cred_file)
    jenkins_url = normalize_service_homepage(
        str(jenkins_cred_data.get("url") or "").strip() or os.environ.get("JENKINS_URL", "").strip()
    )
    jenkins_effective_url = jenkins_url or str(ws_jenkins.get("url") or "")
    jenkins_user = str(jenkins_cred_data.get("user") or "").strip() or os.environ.get("JENKINS_USER", "").strip()
    jenkins_has_token = bool(str(jenkins_cred_data.get("token") or "").strip() or os.environ.get("JENKINS_API_TOKEN", "").strip())
    jenkins_ready = bool(jenkins_effective_url and jenkins_user and jenkins_has_token)

    return {
        "ok": True,
        "python": {
            "executable": py_exe,
            "version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "supported": sys.version_info >= (3, 10),
            "sqlite_version": sqlite3.sqlite_version,
            "sqlite_ok": True,
            "isolated": bool(py_iso_info["isolated"]),
            "isolated_dir": py_iso_info["dir"] if py_iso_info["isolated"] else "",
            "isolated_meta": py_iso_info["meta"],
            "cli_prefix": py_md_cli,
        },
        "tools": {
            "svn": shutil.which("svn") or "",
            "git": shutil.which("git") or "",
        },
        "project": {
            "root": proj_root_str,
            "found": proj_found,
            "has_arv_docs": (proj_root / "Plugins" / "GameFeatures" / "AgentRuntimeVerification" / "Docs" / "activation-and-readiness.md").is_file(),
            "has_editor_probe_script": (proj_root / "Tools" / "Scripts" / "Get-ProjectRAEditorEnvironment.ps1").is_file(),
            "has_ue_mcp_launcher": (proj_root / ".agents" / "mcp" / "ue-mcp.ps1").is_file(),
            "detected_ue_build_config": detect_latest_ue_build_config(proj_root),
        },
        "agents": {
            "detected": detected_agents,
            "agy": {
                "detected": agy_detected,
                "installed": agy_pipeline_dir.is_dir(),
                "zero_project_id": agy_zero_pid,
                "pipeline_installed": agy_pipeline_dir.is_dir(),
                "pipeline_has_config": (agy_pipeline_dir / "config.json").is_file(),
                "pipeline_diff": agy_pipeline_diff,
                "bridge_installed": agy_bridge_dir.is_dir(),
                "bridge_has_config": (agy_bridge_dir / "sidecars" / "bridge" / "config.json").is_file(),
                "bridge_diff": agy_bridge_diff,
                "diff": agy_pipeline_diff,
            },
            "codex": {
                "detected": codex_detected,
                "installed": codex_diff["installed"],
                "standalone_core_installed": standalone_core_dir.is_dir(),
                "diff": codex_diff,
            },
        },
        "existing_config": {
            "agy": _safe_cfg_summary(agy_pipe_cfg, agy_bridge_cfg),
            "standalone": _safe_cfg_summary(sa_cfg),
        },
        "desktop_shortcut_exists": desktop_lnk.is_file(),
        "credentials": {
            "jira_file_exists": jira_cred_file.is_file(),
            "jira_env_set": bool(os.environ.get("JIRA_AUTHORIZATION", "").strip()),
            "jira_has_token": jira_has_token,
            "jira_url": jira_url,
            "jira_effective_url": jira_effective_url,
            "jira_api_base": jira_api_base,
            "jira_browse_url": jira_browse_url,
            "jira_proxy_url": jira_proxy_url,
            "jira_discovered": {
                "homepage": str(ws_jira.get("homepage") or ""),
                "source": str(ws_jira.get("source") or ""),
                "has_proxy": bool(ws_jira.get("proxy_url")),
            },
            "jira_ready": jira_ready,
            "jenkins_file_exists": jenkins_cred_file.is_file(),
            "jenkins_env_set": bool(
                os.environ.get("JENKINS_URL", "").strip()
                and os.environ.get("JENKINS_USER", "").strip()
                and os.environ.get("JENKINS_API_TOKEN", "").strip()
            ),
            "jenkins_url": jenkins_url,
            "jenkins_effective_url": jenkins_effective_url,
            "jenkins_discovered": {
                "url": str(ws_jenkins.get("url") or ""),
                "source": str(ws_jenkins.get("source") or ""),
            },
            "jenkins_user": jenkins_user,
            "jenkins_has_token": jenkins_has_token,
            "jenkins_ready": jenkins_ready,
        },
        "feishu": feishu_info,
    }


def _read_json_safe(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _merge_config_preserve(
    template_path: Path,
    target_path: Path,
    overrides: Dict[str, Any],
    *,
    dry_run: bool = False,
) -> Tuple[Dict[str, Any], str]:
    """Merge template defaults + existing user config (existing wins!) + explicit non-None overrides."""
    defaults = _read_json_safe(template_path)
    existed = target_path.is_file()
    existing = _read_json_safe(target_path) if existed else {}

    def _deep_merge_defaults(base: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(base)
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(out.get(k), dict):
                out[k] = _deep_merge_defaults(out[k], v)
            else:
                out[k] = v
        return out

    merged = _deep_merge_defaults(defaults, existing)
    for k, v in overrides.items():
        if v is None:
            continue
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            for sk, sv in v.items():
                if sv is not None:
                    merged[k][sk] = sv
        else:
            merged[k] = v

    if not dry_run:
        _write_json_atomic(target_path, merged)
    return merged, ("updated" if existed else "created")


def _render_template(tmpl_path: Path, target_path: Path, variables: Dict[str, str], *, dry_run: bool = False) -> None:
    text = tmpl_path.read_text(encoding="utf-8")
    for k, v in variables.items():
        # JSON-escape backslashes when rendering inside JSON template
        escaped = json.dumps(v, ensure_ascii=False)[1:-1] if target_path.suffix == ".json" else v
        text = text.replace("{{" + k + "}}", escaped)
    if not dry_run:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(text, encoding="utf-8", newline="\n")


def _is_ra_pipeline_owned_skill_dir(skill_dir: Path, sname: str) -> bool:
    """Return True iff `skill_dir` is a skill directory previously installed by ra-task-pipeline."""
    if not skill_dir.is_dir():
        return False
    sm = skill_dir / "SKILL.md"
    if not sm.is_file():
        return False
    try:
        txt = sm.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    m = re.match(r"^---\r?\n(.*?)\r?\n---", txt, re.S)
    if not m:
        return False
    fm = m.group(1)
    if not re.search(rf"(?m)^name:\s*['\"]?{re.escape(sname)}['\"]?\s*$", fm):
        return False
    if sname == "zero-svn-delivery":
        return "Prepare, list, and verify Zero production-task SVN commits" in txt and "Puerts" in txt
    return (".ra-task-pipeline" in txt) or ("ra-task-pipeline" in txt)


def _find_legacy_polluted_skills(skills_root: Path) -> List[str]:
    """Find legacy flat ra-task-pipeline private sub-skills still sitting in a global skills dir."""
    if not skills_root.is_dir():
        return []
    return [sname for sname in PRIVATE_PIPELINE_SKILLS if _is_ra_pipeline_owned_skill_dir(skills_root / sname, sname)]


def _prune_legacy_polluted_skills(skills_root: Path, *, dry_run: bool = False) -> List[str]:
    """Safely remove legacy flat ra-task-pipeline sub-skills from `skills_root` (never touches unrelated user skills)."""
    found = _find_legacy_polluted_skills(skills_root)
    if not dry_run:
        for sname in found:
            shutil.rmtree(skills_root / sname, ignore_errors=False)
    return found


def _adapt_markdown_paths(
    text: str,
    *,
    core_root: Path,
    project_root: str,
    agent_name: str = "agy",
    rel_posix: str = "",
    python_cli: str = "py -3",
    rewrite_private_skill_links: bool = False,
) -> str:
    default_agy_root = r"$env:USERPROFILE\.gemini\config\plugins\ra-task-pipeline"
    core_str = str(core_root).replace(str(Path.home()), "$env:USERPROFILE")
    core_skills_ps = f"{core_str}\\skills"
    core_skills_uri = f"file:///{(core_root / 'skills').as_posix().lstrip('/')}"
    if ".gemini" not in core_root.parts:
        # Point non-AGY skill docs directly to the installed standalone core directory
        text = text.replace(default_agy_root, core_str)

    norm_proj = project_root.rstrip("\\/")
    if norm_proj and os.path.normcase(norm_proj) != os.path.normcase(r"C:\Zero"):
        proj_fwd = norm_proj.replace("\\", "/")
        text = text.replace("file:///C:/Zero/", f"file:///{proj_fwd}/")
        text = text.replace(r"C:\Zero", norm_proj)

    # Keep unified full workflow for all Agents; inject per-Agent Session Bridge self-bootstrap guidance for non-AGY installs
    rel_low = rel_posix.replace("\\", "/").lower()
    if agent_name != "agy":
        is_named_agent = agent_name not in ("", "standalone", "default")
        bridge_rel = f"agent_bridges\\{agent_name}.py" if is_named_agent else "agent_bridges\\<agent>.py"
        bridge_full = f"{core_str}\\{bridge_rel}"
        contract_full = f"{core_str}\\AGENT_BRIDGE_CONTRACT.md"
        agent_flag = f" --agent {agent_name}" if is_named_agent else ""
        agent_env_tip = (
            f"（注册任务时会自动识别或可显式传 `--agent {agent_name}` / 设置 `$env:RA_AGENT_KIND = \"{agent_name}\"`，与其他本地 Agent 的桥接完全隔离）"
            if is_named_agent
            else f"（支持多 Agent 独立接入：每个 Agent 各自维护 `{core_str}\\agent_bridges\\<agent>.py`，互不覆盖）"
        )
        single_entry_line = (
            f"> - **单一显式入口防污染架构**：仅本入口技能 `ra-task-flow` 注册到全局技能目录（不污染其他工程技能池）；其余 7 个内部子技能私有存放在 `{core_skills_ps}\\<skill>\\SKILL.md`（`jira-ra-ops`、`jenkins-ra-ops`、`feishu-content-reader`、`agent-bugfix-verification`、`agent-feature-verification`、`ra-coordinator-control`、`zero-svn-delivery`），各阶段按需直接按路径读取即可（协调器控制与桥接自检手册见 `{core_skills_ps}\\ra-coordinator-control\\SKILL.md`）。\n"
            if rewrite_private_skill_links
            else ""
        )
        if rel_low.endswith("ra-task-flow/skill.md") or (rel_low == "skill.md" and "manager-agent-runbook.md" in text):
            if agent_name == "codex":
                standalone_banner = (
                    "\n> **Codex 桌面版运行与内置会话桥接说明（由 `install.py` 自动适配路径）**：\n"
                    f"{single_entry_line}"
                    "> - 本流水线保留完整的协调器、看门狗、保底大脑与会话归档流程，首次 `ra_coord.py register/acquire` 会自动在当前桌面会话环境下懒拉起（或刷新接管）后台守护进程（也可用 `py -3 $COORD daemon start|status|stop` 管理）；\n"
                    f"> - **已内置预置 Codex 桌面版桥接** `{bridge_full}`（`AGENT_BRIDGE_CONTRACT.md` 位于 `{contract_full}`）：在 Codex 桌面会话内执行时自动通过内置 Desktop MCP 解锁全部 6/6 能力（状态查询、列表、IDLE 根线程投递、保底大脑创建、安全归档、增量日志巡检），并支持原生子 Agent 单命令等租（`py -3 \"{bridge_full}\" acquire ...`，详见 `{core_skills_ps}\\ra-coordinator-control\\references\\coordinator-protocol.md`）；\n"
                    "> - 注册、接管和同步任务时会自动读取 `$env:CODEX_THREAD_ID`（也可显式传 `--agent codex --conv-id $env:CODEX_THREAD_ID`）；可随时运行 `py -3 $COORD bridge-status --agent codex` / `bridge-test --agent codex` 自检。\n"
                )
            else:
                standalone_banner = (
                    "\n> **通用 Agent 运行与独立会话桥接说明（由 `install.py` 自动适配路径）**：\n"
                    f"{single_entry_line}"
                    "> - 本流水线保留完整的协调器、看门狗、保底大脑与会话归档流程（不再按 Agent 裁剪能力），首次 `ra_coord.py register/acquire` 会自动懒拉起后台守护进程（也可用 `py -3 $COORD daemon start|status|stop` 管理）；\n"
                    f"> - 看门狗与本宿主 Agent 的会话交互通过专属桥接文件 `{bridge_full}` 接入{agent_env_tip}（契约见 `{contract_full}`）：**已实现的意图自动启用，未实现的意图自动平滑降级为飞书/看板提醒**；\n"
                    f"> - 可随时运行 `py -3 $COORD bridge-status{agent_flag}` / `bridge-test{agent_flag}` 查看或自检本机已补全的会话桥接能力。\n"
                )
            marker = "# ProjectRA / Zero 全链路研发交付流水线 (`ra-task-flow`)"
            if marker in text:
                text = text.replace(marker, marker + "\n" + standalone_banner, 1)
        elif rel_low.endswith("ra-coordinator-control/skill.md") or "sidecar://dashboard" in text:
            text = text.replace("安装目录下的 `AGENT_BRIDGE_CONTRACT.md`", f"`{contract_full}`")
            text = text.replace("`agent_bridges/<agent>.py`", f"`{bridge_full}`")
            coord_repl = f"- Standalone 后台守护进程通过 `py -3 $COORD daemon start|stop|status` 管理（首次 `register`/`acquire` 会自动懒拉起）；各 Agent 会话控制能力通过 `{contract_full}` 与专属 `{bridge_full}` 独立按需自补全，运行 `py -3 $COORD bridge-status{agent_flag}` 查看。"
            text = re.sub(
                r"- Never hand-edit [^\n]*sidecar://dashboard[^\n]*",
                lambda _m: coord_repl,
                text,
            )
        elif agent_name in ("codex", "standalone") and (rel_low.endswith("coordinator-protocol.md")):
            codex_bridge_full = f"{core_str}\\agent_bridges\\codex.py"
            eff_proj_disp = norm_proj or r"C:\Zero"
            reg_marker = "## 1. 任务登记与复用规则（独立调用 vs 流水线调用）"
            codex_reg_note = (
                "\n**Codex 桌面版**：登记、接管和同步时显式绑定实际执行者，支持时传 `--agent codex --conv-id $env:CODEX_THREAD_ID`。"
                "原生子 Agent 的 `CODEX_SESSION_ID` 可能指向父会话（CLI 默认优先读取 `CODEX_THREAD_ID`）。"
                "只有子 Agent 自己已登记的任务才走下文的子 Agent 等租入口，不能使用父任务的租约。\n"
            )
            if reg_marker in text and codex_reg_note.strip() not in text:
                text = text.replace(reg_marker, reg_marker + "\n" + codex_reg_note, 1)

            seq_marker = "### 标准租约操作序列"
            codex_subagent_sec = (
                "### Codex 桌面版原生子 Agent 的申请与等待\n\n"
                f"通过 `spawn_agent` 创建的子 Agent 由父会话管理。桌面应用无法直接唤醒已结束轮次的子 Agent。子 Agent 在 `{eff_proj_disp}` 运行以下**单条命令**替代标准序列第 1 步，按实际需求选租约级别。\n\n"
                "```powershell\n"
                f"$bridge = \"{codex_bridge_full}\"\n"
                "py -3 $bridge acquire --task-id \"<slug>\" --mode PIE_EXCLUSIVE --purpose \"before 复现取证\"\n"
                "```\n\n"
                "- 桥接委托 `ra_coord.py acquire` 申请一次。入队后在原命令中等待，**保持本轮和该进程运行**。工具返回 `session_id` 时，在同一个 `functions.exec` 脚本内循环等待该进程退出，使用 `tools.write_stdin` 传空 `chars` 并设置长等待时间。若外层脚本挂起，用 `functions.wait` 继续等待。避免模型轮询看板、重复申请和提前进入 IDLE。\n"
                "- 只有退出码 0、`status=GRANTED` 且租约仍有效时才继续。沿用下文第 3 至 5 步登记编辑器、续约和释放。退出码 5 沿用原有占用升级流程。取消、解绑、转人工、过期或无法验证时停止使用资源。\n"
                "- 如果此前已通过标准命令收到 `QUEUED`，或原等待进程意外退出，核对当前任务与看板后，在上述子 Agent 命令追加 `--queue-id <原队列号>`，只接续该队列。若子 Agent 已结束本轮，须由父会话先用 `followup_task` 继续原子任务。不得使用已释放或其他任务的租约。\n\n"
                "### 标准租约操作序列\n\n"
                "独立桌面会话和其他宿主使用完整序列。Codex 原生子 Agent 依照上节申请与等待，跳过下列第 1 步及第 2 步的 IDLE 等待方式。"
            )
            if seq_marker in text and "### Codex 桌面版原生子 Agent 的申请与等待" not in text:
                text = text.replace(seq_marker, codex_subagent_sec, 1)

    if rewrite_private_skill_links:
        # Rewrite relative cross-skill links & bare private sub-skill mentions in the single exposed entry skill
        # so they resolve directly to `<core_root>/skills/<sub-skill>/...` without needing global skill registration.
        private_pat = "|".join(re.escape(s) for s in PRIVATE_PIPELINE_SKILLS)
        text = re.sub(
            rf"\]\((?:\.\./)+((?:{private_pat})/[^)]+)\)",
            lambda m: f"]({core_skills_uri}/{m.group(1)})",
            text,
        )
        pipe_var_line = f'$PIPE  = "{core_str}\\scripts"'
        if pipe_var_line in text and "$SKILLS =" not in text:
            text = text.replace(pipe_var_line, f'{pipe_var_line}\n$SKILLS = "{core_skills_ps}"', 1)
        text = text.replace(
            "读取并遵循同插件内 `jira-ra-ops` Skill：",
            f"读取并遵循私有子技能 [jira-ra-ops]({core_skills_uri}/jira-ra-ops/SKILL.md)（`{core_skills_ps}\\jira-ra-ops\\SKILL.md`）：",
        )
        text = text.replace(
            "读取并遵循同插件内 `feishu-content-reader` Skill，",
            f"读取并遵循私有子技能 [feishu-content-reader]({core_skills_uri}/feishu-content-reader/SKILL.md)（`{core_skills_ps}\\feishu-content-reader\\SKILL.md`），",
        )
        text = text.replace(
            "按 `jira-ra-ops` 拉取实时",
            f"按 [jira-ra-ops]({core_skills_uri}/jira-ra-ops/SKILL.md) 拉取实时",
        )
        text = text.replace(
            "按 `jenkins-ra-ops` 执行",
            f"按 [jenkins-ra-ops]({core_skills_uri}/jenkins-ra-ops/SKILL.md) 执行",
        )
        text = text.replace(
            "按 `jenkins-ra-ops` 用",
            f"按 [jenkins-ra-ops]({core_skills_uri}/jenkins-ra-ops/SKILL.md) 用",
        )
        text = text.replace(
            "读取并严格按 `jira-ra-ops` Skill 执行：",
            f"读取并严格按私有子技能 [jira-ra-ops]({core_skills_uri}/jira-ra-ops/SKILL.md)（`{core_skills_ps}\\jira-ra-ops\\SKILL.md`）执行：",
        )
        if rel_low.endswith("ra-task-flow/skill.md") or (rel_low == "skill.md" and "manager-agent-runbook.md" in text):
            # Rewrite bare sub-skill tokens inside the routing table rows only (never frontmatter or banner prose)
            fm_m = re.match(r"^(---\r?\n.*?\r?\n---\r?\n)(.*)$", text, re.S)
            if fm_m:
                head_fm, body = fm_m.group(1), fm_m.group(2)
                out_lines: List[str] = []
                for ln in body.splitlines(keepends=True):
                    if ln.startswith("|"):
                        for sname in ("jira-ra-ops", "feishu-content-reader", "jenkins-ra-ops", "ra-coordinator-control"):
                            ln = ln.replace(f"| `{sname}` |", f"| [{sname}]({core_skills_uri}/{sname}/SKILL.md) |")
                            ln = ln.replace(f"| `{sname}`、`", f"| [{sname}]({core_skills_uri}/{sname}/SKILL.md)、`")
                            ln = ln.replace(f"、`{sname}` |", f"、[{sname}]({core_skills_uri}/{sname}/SKILL.md) |")
                            ln = ln.replace(f"、`{sname}`、", f"、[{sname}]({core_skills_uri}/{sname}/SKILL.md)、")
                    out_lines.append(ln)
                text = head_fm + "".join(out_lines)

    # When running on isolated private Python (or system Python without `py.exe`), rewrite `py -3 ` invocations in all Markdown docs
    eff_py = (python_cli or "py -3").strip()
    if eff_py and eff_py != "py -3":
        text = re.sub(r"\bpy -3 ", lambda _m: eff_py + " ", text)
        text = text.replace("Windows 使用 `py -3`", f"Windows 使用流水线私有隔离 Python（`{eff_py}`）")
        text = text.replace("Requires Python 3 (`py -3`)", f"Requires isolated pipeline Python (`{eff_py}`)")
        if rel_low.endswith("ra-task-flow/skill.md") or (rel_low == "skill.md" and "manager-agent-runbook.md" in text):
            iso_note = f"\n> **私有隔离 Python 运行时（严格不外溢）**：本机所有流水线脚本统一通过 `{eff_py}` 执行（请勿改用系统 `py -3` 或 `python`）。\n"
            marker = "# ProjectRA / Zero 全链路研发交付流水线 (`ra-task-flow`)"
            if marker in text:
                text = text.replace(marker, marker + "\n" + iso_note, 1)
    return text


def _is_excluded_rel(rel: str, exclude_rel: set[str]) -> bool:
    if rel in exclude_rel:
        return True
    if rel == "agent_bridges" or rel.startswith("agent_bridges/"):
        return True
    return False


def _is_untouched_bridge_stub(path: Path) -> bool:
    """True iff `path` is still an unedited 0/6 template generated from agent_bridge.example.py."""
    try:
        txt = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return (
        "Template scaffold only; ask your AI Agent to implement supported intents per AGENT_BRIDGE_CONTRACT.md." in txt
        and '"inspect_session": False,' in txt
        and '"list_sessions": False,' in txt
        and '"send_message": False,' in txt
        and '"create_session": False,' in txt
        and '"archive_session": False,' in txt
        and '"read_transcript_delta": False,' in txt
    )


def _scaffold_agent_bridge(
    core_dst: Path,
    agent_name: str,
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Scaffold an independent per-Agent bridge at <core_dst>/agent_bridges/<agent_name>.py (never overwrites user edits).

    Uses a built-in full preset from `presets/<agent_name>_bridge.py` when available (e.g. `codex`),
    upgrading untouched 0/6 template stubs automatically while strictly preserving any customized file.
    """
    bridges_dir = core_dst / "agent_bridges"
    bridge_dst = bridges_dir / f"{agent_name}.py"
    preset_src = SRC_PIPELINE / "presets" / f"{agent_name}_bridge.py"
    bridge_tmpl = SRC_PIPELINE / "agent_bridge.example.py"

    if bridge_dst.is_file():
        if preset_src.is_file() and _is_untouched_bridge_stub(bridge_dst):
            if not dry_run:
                shutil.copy2(preset_src, bridge_dst)
            return {"agent": agent_name, "path": str(bridge_dst), "action": "upgraded_from_stub", "preset": True}
        return {"agent": agent_name, "path": str(bridge_dst), "action": "preserved"}

    if preset_src.is_file():
        if not dry_run:
            bridges_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(preset_src, bridge_dst)
        return {"agent": agent_name, "path": str(bridge_dst), "action": "scaffolded_preset", "preset": True}

    if not bridge_tmpl.is_file():
        return {"agent": agent_name, "path": str(bridge_dst), "action": "skipped_missing_template"}
    if not dry_run:
        bridges_dir.mkdir(parents=True, exist_ok=True)
        raw = bridge_tmpl.read_text(encoding="utf-8")
        rendered = raw.replace('AGENT_NAME = "unconfigured"', f'AGENT_NAME = "{agent_name}"', 1)
        rendered = rendered.replace("local agent_bridge.py", f"agent_bridges/{agent_name}.py")
        bridge_dst.write_text(rendered, encoding="utf-8", newline="\n")
    return {"agent": agent_name, "path": str(bridge_dst), "action": "scaffolded", "preset": False}


def _compute_sync_diff(
    src: Path,
    dst: Path,
    *,
    exclude_rel: set[str],
    adapt_md_core_root: Optional[Path] = None,
    adapt_md_project_root: str = "",
    agent_name: str = "agy",
    python_cli: str = "py -3",
    rewrite_private_skill_links: bool = False,
) -> Dict[str, Any]:
    """Compare repo source files against installed destination using identical exclusion/adaptation rules."""
    if not dst.is_dir():
        return {"installed": False, "up_to_date": False, "changed_count": 0, "added": [], "modified": [], "changed_files": []}
    added: List[str] = []
    modified: List[str] = []
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src).as_posix()
        if "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo", ".sqlite", ".sqlite-wal", ".sqlite-shm", ".log"):
            continue
        if _is_excluded_rel(rel, exclude_rel) or p.name.endswith(".tmpl") or (p.name.startswith("test_") and p.suffix == ".py"):
            continue
        if not p.is_file():
            continue
        target = dst / p.relative_to(src)
        if not target.is_file():
            added.append(rel)
            continue
        try:
            if p.suffix.lower() == ".md" and adapt_md_core_root is not None:
                expected = _adapt_markdown_paths(
                    p.read_text(encoding="utf-8"),
                    core_root=adapt_md_core_root,
                    project_root=adapt_md_project_root,
                    agent_name=agent_name,
                    rel_posix=rel,
                    python_cli=python_cli,
                    rewrite_private_skill_links=rewrite_private_skill_links,
                ).replace("\r\n", "\n")
                actual = target.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
                if expected != actual:
                    modified.append(rel)
            else:
                src_b = p.read_bytes()
                dst_b = target.read_bytes()
                if src_b != dst_b and src_b.replace(b"\r\n", b"\n") != dst_b.replace(b"\r\n", b"\n"):
                    modified.append(rel)
        except OSError:
            modified.append(rel)
    changed = sorted(added + modified)
    return {
        "installed": True,
        "up_to_date": len(changed) == 0,
        "changed_count": len(changed),
        "added": added[:30],
        "modified": modified[:30],
        "changed_files": changed[:30],
    }


def _sync_tree(
    src: Path,
    dst: Path,
    *,
    exclude_rel: set[str],
    dry_run: bool = False,
    adapt_md_core_root: Optional[Path] = None,
    adapt_md_project_root: str = "",
    agent_name: str = "agy",
    python_cli: str = "py -3",
    rewrite_private_skill_links: bool = False,
) -> int:
    count = 0
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src).as_posix()
        if "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo", ".sqlite", ".sqlite-wal", ".sqlite-shm", ".log"):
            continue
        if _is_excluded_rel(rel, exclude_rel) or p.name.endswith(".tmpl") or (p.name.startswith("test_") and p.suffix == ".py"):
            continue
        target = dst / p.relative_to(src)
        if p.is_dir():
            if not dry_run:
                target.mkdir(parents=True, exist_ok=True)
        elif p.is_file():
            count += 1
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                if p.suffix.lower() == ".md" and adapt_md_core_root is not None:
                    raw = p.read_text(encoding="utf-8")
                    adapted = _adapt_markdown_paths(
                        raw,
                        core_root=adapt_md_core_root,
                        project_root=adapt_md_project_root,
                        agent_name=agent_name,
                        rel_posix=rel,
                        python_cli=python_cli,
                        rewrite_private_skill_links=rewrite_private_skill_links,
                    )
                    target.write_text(adapted, encoding="utf-8", newline="\n")
                else:
                    shutil.copy2(p, target)
    return count


def _resolve_target_agents(agent_arg: str, probe: Dict[str, Any], *, has_skills_dir: bool = False) -> List[str]:
    raw = (agent_arg or "auto").strip().lower()
    if raw == "auto":
        detected = list(probe["agents"]["detected"])
        return detected or ["agy"]
    parts = [p.strip().lower() for p in raw.split(",") if p.strip()]
    out: List[str] = []
    for p in parts:
        if p == "all":
            return list(SUPPORTED_AGENTS)
        if p not in SUPPORTED_AGENTS:
            if has_skills_dir and CUSTOM_AGENT_RE.match(p):
                if p not in out:
                    out.append(p)
                continue
            raise ValueError(
                f"Unsupported agent preset {p!r}; built-in presets: auto, {', '.join(SUPPORTED_AGENTS)} "
                f"(for a custom Agent, also pass --skills-dir <path>)."
            )
        if p not in out:
            out.append(p)
    return out


def cmd_probe(args: argparse.Namespace) -> int:
    home = _resolve_home(args)
    info = _probe_environment(home, getattr(args, "project_root", ""), explicit_home=bool(args.home))
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    print("=== RA Agent Toolkit Environment Probe ===")
    py_tag = f" [ISOLATED: {info['python']['isolated_dir']}]" if info["python"].get("isolated") else ""
    print(f"Python       : {info['python']['version']} (sqlite {info['python'].get('sqlite_version', '-')}) ({info['python']['executable']}){py_tag}")
    print(f"Project Root : {info['project']['root']} ({'FOUND Zero.uproject' if info['project']['found'] else 'NOT FOUND'})")
    print(f"  ARV Docs   : {'OK' if info['project']['has_arv_docs'] else 'MISSING (run svn update on Plugins/GameFeatures/AgentRuntimeVerification)'}")
    print(f"  EditorProbe: {'OK' if info['project']['has_editor_probe_script'] else 'MISSING'}")
    print(f"  UE-MCP     : {'OK' if info['project']['has_ue_mcp_launcher'] else 'MISSING'}")
    print(f"  UE BuildCfg: {info['project']['detected_ue_build_config'] or '(not detected in Binaries/Win64)'}")
    print(f"Agents Found : {', '.join(info['agents']['detected']) or '(none detected)'}")
    if info["agents"]["agy"]["detected"]:
        print(f"  AGY Zero ID: {info['agents']['agy']['zero_project_id'] or '(not discovered yet)'}")
    print(f"Jira Creds   : {'READY' if info['credentials']['jira_ready'] else 'MISSING (~/.jira/credentials.json or JIRA_AUTHORIZATION)'}")
    print(f"Jenkins Creds: {'READY' if info['credentials']['jenkins_ready'] else 'MISSING (~/.jenkins/credentials.json or JENKINS_*)'}")
    fi = info["feishu"]
    if fi["installed"]:
        profs = ", ".join(f"{p['name']}{'*' if p['active'] else ''}" for p in fi["profiles"]) or ("legacy-layout" if fi["legacy_layout"] else "none")
        print(f"feishu-cli   : OK ({fi['executable']}) | profiles=[{profs}] | active_ws_consumers={len(fi['active_ws_consumers'])}")
    else:
        print(f"feishu-cli   : NOT INSTALLED (use --feishu-mode none, or install from {FEISHU_CLI_REPO_URL})")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    home = _resolve_home(args)
    dry_run = bool(args.dry_run)
    probe = _probe_environment(home, args.project_root or "")
    target_agents = _resolve_target_agents(args.agent, probe, has_skills_dir=bool(getattr(args, "skills_dir", "").strip()))

    proj_root = args.project_root.strip() if args.project_root else probe["project"]["root"]
    feishu_mode = (args.feishu_mode or "").strip().lower()
    if args.with_bridge:
        feishu_mode = "bridge"
    if not feishu_mode:
        feishu_mode = "notify" if probe["feishu"]["installed"] else "none"
    if feishu_mode not in ("none", "notify", "bridge"):
        raise ValueError(f"Unsupported --feishu-mode: {feishu_mode}")

    warnings: List[str] = []
    if feishu_mode == "bridge" and "agy" not in target_agents:
        warnings.append("feishu-bridge only supports Antigravity (AGY); downgrading feishu-mode to 'notify' for non-AGY target.")
        feishu_mode = "notify"

    # Guard against dual WebSocket Bot conflict when installing feishu-bridge
    if feishu_mode == "bridge" and probe["feishu"]["has_active_ws_consumer"] and not args.bridge_profile and not args.force_bridge:
        if not probe["agents"]["agy"]["bridge_installed"]:
            warnings.append(
                "Detected an active feishu-cli WebSocket consumer on this machine! "
                "To prevent dual-Bot message stealing, pass `--bridge-profile <dedicated_bot_profile>` "
                "(or `--force-bridge` if the active consumer belongs to your own feishu-bridge). "
                "Continuing with ra-task-pipeline only (feishu-mode=notify); feishu-bridge skipped."
            )
            feishu_mode = "notify"

    feishu_notify_enabled = feishu_mode in ("notify", "bridge")
    actions: List[Dict[str, Any]] = []

    # Infer default UE build config from latest Binaries/Win64 outputs
    detected_build_cfg = detect_latest_ue_build_config(Path(proj_root))
    py_exe = _console_python_exe()
    pyw_exe = _windowless_python_exe()
    py_is_isolated = is_isolated_python(py_exe)
    py_md_cli = python_cli_prefix(py_exe, prefer_env_var=True)
    hook_py_cmd = f'"{py_exe}"' if (py_is_isolated or (os.name == "nt" and not shutil.which("py"))) else "py -3"
    primary_monitor_bat: Optional[Path] = None

    # 1. Antigravity (AGY) install
    if "agy" in target_agents:
        agy_plugins = home / ".gemini" / "config" / "plugins"
        agy_pipe_dst = agy_plugins / "ra-task-pipeline"
        copied = _sync_tree(
            SRC_PIPELINE,
            agy_pipe_dst,
            exclude_rel={"config.json", "agent_bridge.py", "hooks.json", "sidecars/coordinator/sidecar.json"},
            dry_run=dry_run,
            adapt_md_core_root=agy_pipe_dst,
            adapt_md_project_root=proj_root,
            agent_name="agy",
            python_cli=py_md_cli,
        )
        agy_has_cfg = (agy_pipe_dst / "config.json").is_file()
        pipe_overrides: Dict[str, Any] = {
            "project_root": proj_root if args.project_root or not agy_has_cfg else None,
            "engine_root": args.engine_root if args.engine_root is not None else None,
            "ue_build_config": (
                args.ue_build_config
                if args.ue_build_config is not None
                else (detected_build_cfg if (detected_build_cfg and not agy_has_cfg) else None)
            ),
            "archive_doc_dir": args.archive_doc_dir if args.archive_doc_dir is not None else None,
            "require_pie_visual_evidence": args.pie_evidence_gate,
            "jira_non_technical_comment_policy": args.jira_non_tech_policy,
            "coordinator_mode": "agy",
            "feishu_notify_enabled": feishu_notify_enabled if (args.feishu_mode or not agy_has_cfg) else None,
            "feishu_profile": args.feishu_profile if args.feishu_profile is not None else None,
            "owner_open_id": args.owner_open_id if args.owner_open_id else None,
            "zero_project_id": (
                probe["agents"]["agy"]["zero_project_id"]
                if (probe["agents"]["agy"]["zero_project_id"] and not _read_json_safe(agy_pipe_dst / "config.json").get("zero_project_id"))
                else None
            ),
        }
        pipe_cfg, cfg_state = _merge_config_preserve(
            SRC_PIPELINE / "config.example.json",
            agy_pipe_dst / "config.json",
            pipe_overrides,
            dry_run=dry_run,
        )
        _render_template(
            SRC_PIPELINE / "sidecars" / "coordinator" / "sidecar.json.tmpl",
            agy_pipe_dst / "sidecars" / "coordinator" / "sidecar.json",
            {
                "PYTHON_EXE": py_exe,
                "COORDINATOR_MAIN_PY": str((agy_pipe_dst / "sidecars" / "coordinator" / "main.py").resolve()),
            },
            dry_run=dry_run,
        )
        _render_template(
            SRC_PIPELINE / "hooks.json.tmpl",
            agy_pipe_dst / "hooks.json",
            {"HOOK_PYTHON_CMD": hook_py_cmd},
            dry_run=dry_run,
        )
        agy_monitor_bat = _write_monitor_bat(agy_pipe_dst, py_exe=py_exe, pyw_exe=pyw_exe, dry_run=dry_run)
        if primary_monitor_bat is None:
            primary_monitor_bat = agy_monitor_bat
        actions.append(
            {
                "target": "agy:ra-task-pipeline",
                "dest": str(agy_pipe_dst),
                "files_synced": copied,
                "config_action": cfg_state,
                "sidecar_rendered": True,
                "hooks_rendered": True,
                "python_isolated": py_is_isolated,
                "monitor_shortcut": str(agy_monitor_bat),
            }
        )

        # Optional AGY companion: feishu-bridge
        if feishu_mode == "bridge":
            agy_bridge_dst = agy_plugins / "feishu-bridge"
            bcopied = _sync_tree(
                SRC_BRIDGE,
                agy_bridge_dst,
                exclude_rel={"sidecars/bridge/config.json", "sidecars/bridge/sidecar.json"},
                dry_run=dry_run,
                adapt_md_core_root=agy_bridge_dst,
                adapt_md_project_root=proj_root,
                python_cli=py_md_cli,
            )
            eff_bridge_profile = (
                args.bridge_profile
                if args.bridge_profile is not None
                else (args.feishu_profile if args.feishu_profile is not None else None)
            )
            zpid = str(pipe_cfg.get("zero_project_id") or probe["agents"]["agy"]["zero_project_id"] or "")
            bridge_cfg_path = agy_bridge_dst / "sidecars" / "bridge" / "config.json"
            existing_bridge_cfg = _read_json_safe(bridge_cfg_path)
            bridge_overrides: Dict[str, Any] = {
                "feishu_profile": eff_bridge_profile,
                "owner_open_id": args.owner_open_id if args.owner_open_id else None,
                "owner_name": args.owner_name if args.owner_name else None,
                "default_project_id": zpid if (zpid and not existing_bridge_cfg.get("default_project_id")) else None,
                "ra_pipeline": {
                    "jira_query_script": str((agy_pipe_dst / "scripts" / "jira_query.py").resolve()),
                    "skill_path": str((agy_pipe_dst / "skills" / "ra-task-flow" / "SKILL.md").resolve()),
                    "project_id": zpid if (zpid and not (existing_bridge_cfg.get("ra_pipeline") or {}).get("project_id")) else None,
                },
            }
            _, bcfg_state = _merge_config_preserve(
                SRC_BRIDGE / "sidecars" / "bridge" / "config.example.json",
                bridge_cfg_path,
                bridge_overrides,
                dry_run=dry_run,
            )
            _render_template(
                SRC_BRIDGE / "sidecars" / "bridge" / "sidecar.json.tmpl",
                agy_bridge_dst / "sidecars" / "bridge" / "sidecar.json",
                {
                    "PYTHON_EXE": py_exe,
                    "BRIDGE_MAIN_PY": str((agy_bridge_dst / "sidecars" / "bridge" / "main.py").resolve()),
                },
                dry_run=dry_run,
            )
            actions.append(
                {
                    "target": "agy:feishu-bridge",
                    "dest": str(agy_bridge_dst),
                    "files_synced": bcopied,
                    "config_action": bcfg_state,
                    "sidecar_rendered": True,
                }
            )

    # 2. Non-AGY agents (Claude Code / Codex / Trae) -> shared standalone core ~/.ra-task-pipeline
    non_agy = [a for a in target_agents if a != "agy"]
    if non_agy:
        core_dst = home / ".ra-task-pipeline"
        core_copied = _sync_tree(
            SRC_PIPELINE,
            core_dst,
            exclude_rel={
                "config.json",
                "agent_bridge.py",
                "hooks.json",
                "plugin.json",
                "sidecars/coordinator/sidecar.json",
            },
            dry_run=dry_run,
            adapt_md_core_root=core_dst,
            adapt_md_project_root=proj_root,
            agent_name="standalone",
            python_cli=py_md_cli,
        )
        # Scaffold independent per-Agent bridge files at <core_dst>/agent_bridges/<agent>.py (NEVER overwritten)
        scaffolded_bridges = [_scaffold_agent_bridge(core_dst, a, dry_run=dry_run) for a in non_agy]
        standalone_db = core_dst / "data" / "coordinator.sqlite"
        core_has_cfg = (core_dst / "config.json").is_file()
        core_overrides: Dict[str, Any] = {
            "project_root": proj_root if args.project_root or not core_has_cfg else None,
            "engine_root": args.engine_root if args.engine_root is not None else None,
            "ue_build_config": (
                args.ue_build_config
                if args.ue_build_config is not None
                else (detected_build_cfg if (detected_build_cfg and not core_has_cfg) else None)
            ),
            "archive_doc_dir": args.archive_doc_dir if args.archive_doc_dir is not None else None,
            "require_pie_visual_evidence": args.pie_evidence_gate,
            "jira_non_technical_comment_policy": args.jira_non_tech_policy,
            "coordinator_mode": "standalone",
            "standalone_daemon_autostart": True if not core_has_cfg else None,
            "coordinator_db_path": str(standalone_db) if not core_has_cfg else None,
            "feishu_notify_enabled": feishu_notify_enabled if (args.feishu_mode or not core_has_cfg) else None,
            "feishu_profile": args.feishu_profile if args.feishu_profile is not None else None,
            "owner_open_id": args.owner_open_id if args.owner_open_id else None,
        }
        _, core_cfg_state = _merge_config_preserve(
            SRC_PIPELINE / "config.example.json",
            core_dst / "config.json",
            core_overrides,
            dry_run=dry_run,
        )
        # Generate one-click windowless monitor.bat + daemon control .bat wrappers inside ~/.ra-task-pipeline/
        monitor_bat = _write_monitor_bat(core_dst, py_exe=py_exe, pyw_exe=pyw_exe, dry_run=dry_run)
        daemon_bats = _write_daemon_bats(core_dst, py_exe=py_exe, dry_run=dry_run)
        primary_monitor_bat = monitor_bat
        actions.append(
            {
                "target": "standalone:core",
                "dest": str(core_dst),
                "files_synced": core_copied,
                "config_action": core_cfg_state,
                "agent_bridges": scaffolded_bridges,
                "agent_bridge": scaffolded_bridges[0] if scaffolded_bridges else {},
                "monitor_shortcut": str(monitor_bat),
                "daemon_shortcuts": daemon_bats,
            }
        )

        for agent_name in non_agy:
            if args.skills_dir and len(non_agy) == 1:
                skills_root = Path(args.skills_dir)
            elif agent_name == "codex":
                skills_root = home / ".codex" / "skills"
            else:
                raise ValueError(f"Custom agent {agent_name!r} requires --skills-dir <path>.")

            skills_copied = 0
            for sname in PUBLIC_ENTRY_SKILLS:
                src_skill = SRC_PIPELINE / "skills" / sname
                if src_skill.is_dir():
                    skills_copied += _sync_tree(
                        src_skill,
                        skills_root / sname,
                        exclude_rel=NON_AGY_EXCLUDED_SKILL_RELPATHS,
                        dry_run=dry_run,
                        adapt_md_core_root=core_dst,
                        adapt_md_project_root=proj_root,
                        agent_name=agent_name,
                        python_cli=py_md_cli,
                        rewrite_private_skill_links=True,
                    )
            codex_policy_written = False
            if agent_name == "codex":
                oai_path = skills_root / "ra-task-flow" / "agents" / "openai.yaml"
                if not dry_run:
                    oai_path.parent.mkdir(parents=True, exist_ok=True)
                    oai_path.write_text(CODEX_ENTRY_OPENAI_YAML, encoding="utf-8", newline="\n")
                skills_copied += 1
                codex_policy_written = True
            pruned_legacy = _prune_legacy_polluted_skills(skills_root, dry_run=dry_run)
            actions.append(
                {
                    "target": f"{agent_name}:skills",
                    "dest": str(skills_root),
                    "exposed_skills": list(PUBLIC_ENTRY_SKILLS),
                    "private_skills_dir": str(core_dst / "skills"),
                    "codex_explicit_only_policy": codex_policy_written,
                    "pruned_legacy_skills": pruned_legacy,
                    "files_synced": skills_copied,
                }
            )

        if args.with_standalone_daemon and not dry_run:
            r = subprocess.run(
                [py_exe, str(core_dst / "scripts" / "ra_coord.py"), "daemon", "start", "--mode", "standalone"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                creationflags=_CREATE_NO_WINDOW,
            )
            actions.append(
                {
                    "target": "standalone:daemon",
                    "started": r.returncode == 0,
                    "output": (r.stdout or r.stderr or "").strip()[:300],
                }
            )

    if getattr(args, "desktop_shortcut", False) and primary_monitor_bat is not None:
        desktop_dir = _resolve_desktop_dir(home, explicit_home=bool(args.home))
        lnk_path = desktop_dir / DESKTOP_MONITOR_SHORTCUT_NAME
        sc_res = _create_windows_shortcut(
            lnk_path,
            primary_monitor_bat,
            working_dir=primary_monitor_bat.parent,
            description="RA Task Pipeline Coordinator Live Monitor",
            dry_run=dry_run,
        )
        actions.append({"target": "desktop_shortcut", **sc_res})

    # Optional Jira / Jenkins local credential & endpoint updates (outside repo, never prints tokens)
    ws_jira = discover_workspace_jira_transport(Path(proj_root))
    ws_jenkins = discover_workspace_jenkins_url(Path(proj_root))

    jira_url_arg = getattr(args, "jira_url", None)
    jira_token_arg = getattr(args, "jira_token", None)
    jira_adv_updates: Dict[str, str] = {}
    for attr, key in (
        ("jira_api_base", "api_base"),
        ("jira_browse_url", "browse_url"),
        ("jira_proxy_url", "proxy_url"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            jira_adv_updates[key] = str(val).strip()

    has_jira_change = (
        jira_url_arg is not None
        or bool(jira_token_arg and str(jira_token_arg).strip())
        or bool(jira_adv_updates)
    )
    if has_jira_change:
        jpath = home / ".jira" / "credentials.json"
        existing_j = _read_json_safe(jpath)
        existed_j = jpath.is_file()
        merged_j = dict(existing_j)
        fields_updated: List[str] = []

        def _same_host(u1: str, u2: str) -> bool:
            if not u1 or not u2:
                return False
            return urllib.parse.urlsplit(u1).netloc.lower() == urllib.parse.urlsplit(u2).netloc.lower()

        ws_home = str(ws_jira.get("homepage") or "")
        if jira_url_arg is not None:
            norm_home = normalize_service_homepage(str(jira_url_arg))
            if norm_home:
                merged_j["url"] = norm_home
                if ws_home and _same_host(norm_home, ws_home):
                    merged_j["browse_url"] = str(ws_jira.get("browse_url") or f"{norm_home}/browse")
                    merged_j["api_base"] = str(ws_jira.get("api_base") or f"{norm_home}/rest/api/2")
                    merged_j["proxy_url"] = str(ws_jira.get("proxy_url") or "")
                else:
                    merged_j["browse_url"] = f"{norm_home}/browse"
                    merged_j["api_base"] = f"{norm_home}/rest/api/2"
                    merged_j["proxy_url"] = ""
                fields_updated.extend(["url", "browse_url", "api_base", "proxy_url"])
            else:
                # Cleared explicit URL: re-inherit workspace discovery if available, else clear endpoints
                if ws_home:
                    merged_j["url"] = ws_home
                    merged_j["browse_url"] = str(ws_jira.get("browse_url") or "")
                    merged_j["api_base"] = str(ws_jira.get("api_base") or "")
                    merged_j["proxy_url"] = str(ws_jira.get("proxy_url") or "")
                else:
                    for k in ("url", "browse_url", "api_base", "proxy_url"):
                        merged_j[k] = ""
                fields_updated.extend(["url", "browse_url", "api_base", "proxy_url"])
        elif not str(merged_j.get("api_base") or "").strip() and ws_home:
            # User provided token (or other update) without explicit URL; populate workspace transport automatically
            existing_home = normalize_service_homepage(str(merged_j.get("url") or merged_j.get("homepage") or ""))
            if not existing_home or _same_host(existing_home, ws_home):
                merged_j["url"] = ws_home
                merged_j["browse_url"] = str(ws_jira.get("browse_url") or f"{ws_home}/browse")
                merged_j["api_base"] = str(ws_jira.get("api_base") or f"{ws_home}/rest/api/2")
                merged_j["proxy_url"] = str(ws_jira.get("proxy_url") or "")
                fields_updated.extend(["url", "browse_url", "api_base", "proxy_url"])
            else:
                merged_j["browse_url"] = f"{existing_home}/browse"
                merged_j["api_base"] = f"{existing_home}/rest/api/2"
                merged_j["proxy_url"] = ""
                fields_updated.extend(["browse_url", "api_base", "proxy_url"])

        for k, v in jira_adv_updates.items():
            merged_j[k] = v
            if k not in fields_updated:
                fields_updated.append(k)

        tok_updated = False
        if jira_token_arg is not None and str(jira_token_arg).strip():
            merged_j["token"] = str(jira_token_arg).strip()
            tok_updated = True

        if not dry_run:
            _write_json_atomic(jpath, merged_j)
        actions.append(
            {
                "target": "credentials:jira",
                "dest": str(jpath),
                "action": "updated" if existed_j else "created",
                "fields_updated": list(dict.fromkeys(fields_updated)),
                "token_updated": tok_updated,
                "auto_discovered_from": str(ws_jira.get("source") or "") if (ws_home and merged_j.get("api_base") == ws_jira.get("api_base")) else "",
            }
        )

    jenkins_updates: Dict[str, str] = {}
    for attr, key in (
        ("jenkins_url", "url"),
        ("jenkins_user", "user"),
        ("jenkins_token", "token"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            s = str(val).strip()
            if key == "token":
                if s:
                    jenkins_updates[key] = s
            elif key == "url":
                jenkins_updates[key] = normalize_service_homepage(s) if s else ""
            else:
                jenkins_updates[key] = s
    if jenkins_updates:
        kpath = home / ".jenkins" / "credentials.json"
        existing_k = _read_json_safe(kpath)
        existed_k = kpath.is_file()
        merged_k = dict(existing_k)
        merged_k.update(jenkins_updates)
        if not str(merged_k.get("url") or "").strip() and ws_jenkins.get("url"):
            merged_k["url"] = str(ws_jenkins["url"])
            if "url" not in jenkins_updates:
                jenkins_updates["url"] = merged_k["url"]
        if not dry_run:
            _write_json_atomic(kpath, merged_k)
        actions.append(
            {
                "target": "credentials:jenkins",
                "dest": str(kpath),
                "action": "updated" if existed_k else "created",
                "fields_updated": [k for k in jenkins_updates.keys() if k != "token"],
                "token_updated": "token" in jenkins_updates,
                "auto_discovered_from": str(ws_jenkins.get("source") or "") if (ws_jenkins.get("url") and merged_k.get("url") == ws_jenkins.get("url")) else "",
            }
        )

    result = {
        "ok": True,
        "dry_run": dry_run,
        "agents": target_agents,
        "project_root": proj_root,
        "feishu_mode": feishu_mode,
        "actions": actions,
        "warnings": warnings,
        "next_steps": [
            f'{py_md_cli} "{REPO_ROOT / "install.py"}" doctor --project-root "{proj_root}"'
            + (f' --home "{home}"' if args.home else ""),
        ],
    }
    if "agy" in target_agents:
        result["next_steps"].append("In Antigravity UI: enable plugin [RA Task Delivery Pipeline](customization://ra-task-pipeline) and toggle Sidecar(s) in [Open Automations Dashboard](sidecar://dashboard).")
        result["next_steps"].append(
            f'Optional standalone Coordinator Monitor GUI: double-click "{home / ".gemini" / "config" / "plugins" / "ra-task-pipeline" / "monitor.bat"}"'
        )
        if feishu_mode == "bridge":
            result["next_steps"].append("Enable companion plugin [Feishu Bridge](customization://feishu-bridge) after setting owner_open_id in its config.json.")
    if non_agy and not args.with_standalone_daemon:
        result["next_steps"].append(
            f'Optional standalone daemon: double-click "{home / ".ra-task-pipeline" / "daemon_start.bat"}" (or run ra_coord.py daemon start)'
        )
    if non_agy:
        result["next_steps"].append(
            f'Open live Standalone Coordinator Monitor GUI anytime: double-click "{home / ".ra-task-pipeline" / "monitor.bat"}" (or run ra_coord.py dashboard)'
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    home = _resolve_home(args)
    probe = _probe_environment(home, args.project_root or "")
    checks: List[Dict[str, Any]] = []

    def _add(name: str, status: str, detail: str) -> None:
        checks.append({"check": name, "status": status, "detail": detail})

    py_mode_lbl = f"isolated: {probe['python']['isolated_dir']}" if probe["python"].get("isolated") else "system"
    _add(
        "python",
        "PASS" if probe["python"]["supported"] else "FAIL",
        f"{probe['python']['version']} | sqlite {probe['python'].get('sqlite_version', '-')} | {py_mode_lbl} ({probe['python']['executable']})",
    )
    _add("svn", "PASS" if probe["tools"]["svn"] else "FAIL", probe["tools"]["svn"] or "svn not found in PATH")
    _add("project_root", "PASS" if probe["project"]["found"] else "WARN", probe["project"]["root"])
    _add(
        "agent_runtime_verification_docs",
        "PASS" if probe["project"]["has_arv_docs"] else "WARN",
        "Docs present" if probe["project"]["has_arv_docs"] else "Missing Plugins/GameFeatures/AgentRuntimeVerification/Docs (svn update)",
    )
    _add(
        "editor_probe_script",
        "PASS" if probe["project"]["has_editor_probe_script"] else "WARN",
        "Get-ProjectRAEditorEnvironment.ps1 found" if probe["project"]["has_editor_probe_script"] else "Missing Tools/Scripts/Get-ProjectRAEditorEnvironment.ps1",
    )
    jira_missing = []
    if not (probe["credentials"]["jira_effective_url"] or probe["credentials"]["jira_api_base"]):
        jira_missing.append("url (Jira homepage)")
    if not probe["credentials"]["jira_has_token"]:
        jira_missing.append("token")
    jira_disc = probe["credentials"].get("jira_discovered") or {}
    jira_disp = probe["credentials"]["jira_effective_url"] or probe["credentials"]["jira_api_base"]
    if jira_disc.get("source") and (not probe["credentials"]["jira_api_base"] or jira_disc.get("homepage") == probe["credentials"]["jira_effective_url"]):
        jira_disp = f"{jira_disp} (workspace auto-discovery: {jira_disc['source']})"
    _add(
        "jira_credentials",
        "PASS" if probe["credentials"]["jira_ready"] else "WARN",
        (
            f"Configured ({jira_disp})"
            if probe["credentials"]["jira_ready"]
            else f"Optional/Unconfigured (missing {', '.join(jira_missing)} in ~/.jira/credentials.json; set via install_gui.bat to enable Jira automation)"
        ),
    )
    jk_missing = []
    if not probe["credentials"]["jenkins_effective_url"]:
        jk_missing.append("url")
    if not probe["credentials"]["jenkins_user"]:
        jk_missing.append("user")
    if not probe["credentials"]["jenkins_has_token"]:
        jk_missing.append("token")
    jk_disc = probe["credentials"].get("jenkins_discovered") or {}
    jk_disp = probe["credentials"]["jenkins_effective_url"]
    if jk_disc.get("source") and not probe["credentials"]["jenkins_url"]:
        jk_disp = f"{jk_disp} (workspace auto-discovery: {jk_disc['source']})"
    _add(
        "jenkins_credentials",
        "PASS" if probe["credentials"]["jenkins_ready"] else "WARN",
        (
            f"Configured ({jk_disp})"
            if probe["credentials"]["jenkins_ready"]
            else f"Optional/Unconfigured (missing {', '.join(jk_missing)} in ~/.jenkins/credentials.json; set via install_gui.bat to enable Jenkins watching)"
        ),
    )

    # Inspect installed plugin / standalone core configs
    agy_pipe = home / ".gemini" / "config" / "plugins" / "ra-task-pipeline"
    standalone_core = home / ".ra-task-pipeline"
    active_core = agy_pipe if agy_pipe.is_dir() else (standalone_core if standalone_core.is_dir() else None)

    if active_core is None:
        _add("installation", "FAIL", "Neither AGY plugin nor ~/.ra-task-pipeline installed yet. Run `install.py install`.")
    else:
        cfg = _read_json_safe(active_core / "config.json")
        _add("installation", "PASS", f"Installed at {active_core} (mode={cfg.get('coordinator_mode', 'agy')})")
        if active_core == agy_pipe:
            sc_path = agy_pipe / "sidecars" / "coordinator" / "sidecar.json"
            _add("agy_coordinator_sidecar_json", "PASS" if sc_path.is_file() else "FAIL", str(sc_path))
            hk_path = agy_pipe / "hooks.json"
            _add("agy_pretooluse_hooks_json", "PASS" if hk_path.is_file() else "FAIL", str(hk_path))

        # Feishu check
        notify_on = bool(cfg.get("feishu_notify_enabled", True))
        if not notify_on:
            _add("feishu", "PASS", "Local-only mode (feishu_notify_enabled=false)")
        elif not probe["feishu"]["installed"]:
            _add("feishu", "WARN", f"feishu_notify_enabled=true but feishu-cli not found in PATH (install from {FEISHU_CLI_REPO_URL} or set feishu_notify_enabled=false)")
        else:
            oid = str(cfg.get("owner_open_id") or "").strip()
            if not oid:
                bcfg = _read_json_safe(home / ".gemini" / "config" / "plugins" / "feishu-bridge" / "sidecars" / "bridge" / "config.json")
                oid = str(bcfg.get("owner_open_id") or "").strip()
            _add(
                "feishu",
                "PASS" if oid else "WARN",
                f"feishu-cli OK (profile={cfg.get('feishu_profile') or '<default/active>'}, owner_open_id={'SET' if oid else 'EMPTY'})",
            )

        # Coordinator DB & daemon heartbeat check
        db_path = Path(
            str(
                cfg.get("coordinator_db_path")
                or (home / ".gemini" / "antigravity" / "sidecar_data" / "ra-task-pipeline" / "coordinator" / "data" / "coordinator.sqlite")
            )
        )
        if db_path.is_file():
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
                try:
                    hb = dict(conn.execute("SELECT key, value FROM kv WHERE key IN ('daemon_heartbeat_at','daemon_pid','daemon_mode')").fetchall())
                finally:
                    conn.close()
                hb_at = float(hb.get("daemon_heartbeat_at") or 0)
                age = int(time.time() - hb_at) if hb_at > 0 else -1
                alive = 0 <= age <= 60
                _add(
                    "coordinator_daemon",
                    "PASS" if alive else "WARN",
                    f"{'ALIVE' if alive else 'OFFLINE'} (pid={hb.get('daemon_pid', '-')}, mode={hb.get('daemon_mode', '-')}, hb_age={age}s)",
                )
            except Exception as ex:
                _add("coordinator_daemon", "WARN", f"Could not inspect {db_path}: {ex}")
        else:
            _add("coordinator_daemon", "WARN", f"Coordinator DB not initialized yet ({db_path}); will auto-create on first use.")

        # If BOTH AGY and Standalone are installed, also inspect the Standalone coordinator DB
        if agy_pipe.is_dir() and standalone_core.is_dir():
            sa_cfg = _read_json_safe(standalone_core / "config.json")
            sa_db = Path(str(sa_cfg.get("coordinator_db_path") or (standalone_core / "data" / "coordinator.sqlite")))
            if sa_db.is_file():
                try:
                    conn = sqlite3.connect(f"file:{sa_db}?mode=ro", uri=True, timeout=2.0)
                    try:
                        hb = dict(conn.execute("SELECT key, value FROM kv WHERE key IN ('daemon_heartbeat_at','daemon_pid','daemon_mode')").fetchall())
                    finally:
                        conn.close()
                    hb_at = float(hb.get("daemon_heartbeat_at") or 0)
                    age = int(time.time() - hb_at) if hb_at > 0 else -1
                    alive = 0 <= age <= 60
                    _add(
                        "standalone_coordinator_daemon",
                        "PASS" if alive else "WARN",
                        f"{'ALIVE' if alive else 'OFFLINE'} (pid={hb.get('daemon_pid', '-')}, mode={hb.get('daemon_mode', 'standalone')}, hb_age={age}s)",
                    )
                except Exception as ex:
                    _add("standalone_coordinator_daemon", "WARN", f"Could not inspect {sa_db}: {ex}")
            else:
                _add("standalone_coordinator_daemon", "WARN", f"Standalone DB not initialized yet ({sa_db}); will auto-create on first use.")

        # Codex single-entry skill hygiene check (when Codex installation is present)
        codex_skills_root = home / ".codex" / "skills"
        if (codex_skills_root / "ra-task-flow").is_dir() or (standalone_core.is_dir() and (home / ".codex").is_dir()):
            entry_ok = (codex_skills_root / "ra-task-flow" / "SKILL.md").is_file()
            oai_file = codex_skills_root / "ra-task-flow" / "agents" / "openai.yaml"
            oai_ok = False
            if oai_file.is_file():
                try:
                    oai_txt = oai_file.read_text(encoding="utf-8", errors="replace")
                    oai_ok = "allow_implicit_invocation: false" in oai_txt
                except OSError:
                    oai_ok = False
            missing_priv = [s for s in PRIVATE_PIPELINE_SKILLS if not (standalone_core / "skills" / s / "SKILL.md").is_file()]
            polluted = _find_legacy_polluted_skills(codex_skills_root)
            if entry_ok and oai_ok and not missing_priv and not polluted:
                _add(
                    "codex_skill_isolation",
                    "PASS",
                    f"Single explicit entry ra-task-flow (allow_implicit_invocation: false); {len(PRIVATE_PIPELINE_SKILLS)} private sub-skills isolated in {standalone_core / 'skills'}; 0 polluted global skills",
                )
            else:
                issues = []
                if not entry_ok:
                    issues.append("missing ra-task-flow/SKILL.md")
                if not oai_ok:
                    issues.append("missing agents/openai.yaml (allow_implicit_invocation: false)")
                if missing_priv:
                    issues.append(f"missing private sub-skills: {', '.join(missing_priv)}")
                if polluted:
                    issues.append(f"legacy polluted global sub-skills: {', '.join(polluted)}")
                _add(
                    "codex_skill_isolation",
                    "WARN",
                    "; ".join(issues) + " (run `install.py update --agent codex` to clean & upgrade)",
                )

        if args.live:
            py_exe = _console_python_exe()
            live_env = dict(os.environ)
            if probe["project"]["root"]:
                live_env["RA_PROJECT_ROOT"] = probe["project"]["root"]
            if probe["credentials"]["jira_ready"]:
                r = subprocess.run(
                    [py_exe, str(active_core / "skills" / "jira-ra-ops" / "scripts" / "jira_api.py"), "whoami"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    env=live_env,
                    creationflags=_CREATE_NO_WINDOW,
                )
                _add("jira_live_whoami", "PASS" if r.returncode == 0 else "FAIL", (r.stdout or r.stderr or "").strip()[:160])
            if probe["credentials"]["jenkins_ready"]:
                r = subprocess.run(
                    [py_exe, str(active_core / "skills" / "jenkins-ra-ops" / "scripts" / "jenkins_ra.py"), "whoami"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    env=live_env,
                    creationflags=_CREATE_NO_WINDOW,
                )
                _add("jenkins_live_whoami", "PASS" if r.returncode == 0 else "FAIL", (r.stdout or r.stderr or "").strip()[:160])

    has_fail = any(c["status"] == "FAIL" for c in checks)
    payload = {"ok": not has_fail, "checks": checks}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("=== RA Agent Toolkit Doctor ===")
        for c in checks:
            print(f"  [{c['status']:4s}] {c['check']:32s} {c['detail']}")
    return 1 if has_fail else 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    home = _resolve_home(args)
    probe = _probe_environment(home, "")
    target_agents = _resolve_target_agents(args.agent, probe, has_skills_dir=bool(getattr(args, "skills_dir", "").strip()))
    confirm = bool(args.confirm)
    removed: List[str] = []

    def _rm_dir(p: Path) -> None:
        if not p.exists():
            return
        removed.append(str(p))
        if confirm:
            shutil.rmtree(p)

    if "agy" in target_agents:
        _rm_dir(home / ".gemini" / "config" / "plugins" / "ra-task-pipeline")
        if args.with_bridge:
            _rm_dir(home / ".gemini" / "config" / "plugins" / "feishu-bridge")

    non_agy = [a for a in target_agents if a != "agy"]
    if non_agy:
        core_dst = home / ".ra-task-pipeline"
        remaining_non_agy: set[str] = set()
        if "codex" not in non_agy and (home / ".codex" / "skills" / "ra-task-flow").is_dir():
            remaining_non_agy.add("codex")
        bridges_dir = core_dst / "agent_bridges"
        if bridges_dir.is_dir():
            for fp in bridges_dir.glob("*.py"):
                ak = fp.stem.lower()
                if ak not in non_agy and not ak.startswith("_"):
                    remaining_non_agy.add(ak)
        if not remaining_non_agy and confirm and (core_dst / "scripts" / "ra_coord.py").is_file():
            subprocess.run(
                [_console_python_exe(), str(core_dst / "scripts" / "ra_coord.py"), "daemon", "stop"],
                capture_output=True,
                timeout=10,
                creationflags=_CREATE_NO_WINDOW,
            )
        for a in non_agy:
            if args.skills_dir and len(non_agy) == 1:
                sroot = Path(args.skills_dir)
            elif a == "codex":
                sroot = home / ".codex" / "skills"
            else:
                sroot = home / f".{a}" / "skills"
            for sname in PUBLIC_ENTRY_SKILLS:
                _rm_dir(sroot / sname)
            for sname in PRIVATE_PIPELINE_SKILLS:
                if _is_ra_pipeline_owned_skill_dir(sroot / sname, sname):
                    _rm_dir(sroot / sname)
            if remaining_non_agy:
                br_file = core_dst / "agent_bridges" / f"{a}.py"
                if br_file.is_file():
                    removed.append(str(br_file))
                    if confirm:
                        br_file.unlink()
        if not remaining_non_agy:
            _rm_dir(core_dst)

    # Remove Desktop monitor shortcut if no remaining installation needs it
    desktop_lnk = _resolve_desktop_dir(home, explicit_home=bool(args.home)) / DESKTOP_MONITOR_SHORTCUT_NAME
    if desktop_lnk.is_file():
        agy_still_installed = (home / ".gemini" / "config" / "plugins" / "ra-task-pipeline").is_dir() and "agy" not in target_agents
        sa_still_installed = (home / ".ra-task-pipeline").is_dir() and not non_agy
        if not agy_still_installed and not sa_still_installed:
            removed.append(str(desktop_lnk))
            if confirm:
                desktop_lnk.unlink(missing_ok=True)

    un_hint = "" if confirm else "Pass --confirm to execute removal."
    iso_info = read_isolated_python_info(_console_python_exe())
    if confirm and iso_info["isolated"]:
        agy_left = (home / ".gemini" / "config" / "plugins" / "ra-task-pipeline").is_dir()
        sa_left = (home / ".ra-task-pipeline").is_dir()
        if not agy_left and not sa_left:
            un_hint = (
                f"流水线私有隔离 Python 保留在 {iso_info['dir']}（因当前卸载进程正由其运行，未强删）；"
                f"如需彻底清除，关闭窗口后直接删除该目录即可（未修改任何 PATH 或注册表）。"
            )
    print(
        json.dumps(
            {
                "ok": True,
                "mode": "applied" if confirm else "dry_run",
                "targets": removed,
                "hint": un_hint,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_gui(args: argparse.Namespace) -> int:
    import gui

    sub_argv: List[str] = ["--tab", args.tab]
    if args.port:
        sub_argv.extend(["--port", str(args.port)])
    if args.no_open:
        sub_argv.append("--no-open")
    if args.browser_tab:
        sub_argv.append("--browser-tab")
    if args.home:
        sub_argv.extend(["--home", args.home])
    return gui.main(sub_argv)


def cmd_monitor(args: argparse.Namespace) -> int:
    import coord_dashboard

    sub_argv: List[str] = []
    if args.port:
        sub_argv.extend(["--port", str(args.port)])
    if args.no_open:
        sub_argv.append("--no-open")
    if args.browser_tab:
        sub_argv.append("--browser-tab")
    return coord_dashboard.main(sub_argv)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Installer, upgrader, and health doctor for ra-agent-toolkit.")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_probe = sub.add_parser("probe", help="Inspect local Python, Zero repo, installed agents, credentials, and feishu-cli")
    p_probe.add_argument("--project-root", default="")
    p_probe.add_argument("--home", default="", help=argparse.SUPPRESS)
    p_probe.add_argument("--json", action="store_true")
    p_probe.set_defaults(func=cmd_probe)

    for cname in ("install", "update"):
        pi = sub.add_parser(cname, help=f"{cname.capitalize()} ra-task-pipeline (and optional feishu-bridge) for target Agent(s)")
        pi.add_argument("--agent", default="auto", help="auto | agy | codex | comma-separated (or custom agent name with --skills-dir)")
        pi.add_argument("--project-root", default="", help="Path to Zero SVN checkout (default: auto-detect or C:\\Zero)")
        pi.add_argument("--engine-root", default=None, help="Optional UE engine source dir (e.g. C:\\RAEngine\\ZeroEngine) excluded from root-cause edits")
        pi.add_argument("--ue-build-config", default=None, help="Optional preferred UE C++ build configuration (default: auto-detect latest in Binaries/Win64)")
        pi.add_argument("--archive-doc-dir", default=None, help="Optional personal archive dir relative to project_root or absolute (default: empty)")
        pi.add_argument("--pie-evidence-gate", dest="pie_evidence_gate", action="store_true", default=None, help="Enforce hard gate for PIE after/rounds screenshots at VERIFY_PASSED")
        pi.add_argument("--no-pie-evidence-gate", dest="pie_evidence_gate", action="store_false", help="Downgrade missing PIE after/rounds screenshots from hard gate error to warning")
        pi.add_argument("--jira-non-tech-policy", dest="jira_non_tech_policy", action="store_true", default=None, help="Enable non-technical Jira comment style requirement")
        pi.add_argument("--no-jira-non-tech-policy", dest="jira_non_tech_policy", action="store_false", help="Disable non-technical Jira comment style requirement")
        pi.add_argument("--feishu-mode", default="", choices=["", "none", "notify", "bridge"], help="Tier 0 (none) / Tier 1 (notify) / Tier 2 (bridge, AGY only)")
        pi.add_argument("--with-bridge", action="store_true", help="Alias for --feishu-mode bridge (AGY only)")
        pi.add_argument("--force-bridge", action="store_true", help="Allow installing feishu-bridge even if an active feishu-cli WS consumer is detected")
        pi.add_argument("--feishu-profile", default=None, help="feishu-cli profile name for ra-task-pipeline (empty string uses active/legacy layout)")
        pi.add_argument("--bridge-profile", default=None, help="Dedicated feishu-cli profile for feishu-bridge WebSocket Bot")
        pi.add_argument("--owner-open-id", default="", help="Your Feishu user open_id (ou_xxx) for notifications / bridge Owner AuthZ")
        pi.add_argument("--owner-name", default="", help="Optional display name for feishu-bridge")
        pi.add_argument("--skills-dir", default="", help="Override global skills target dir for codex or custom non-AGY agent")
        pi.add_argument("--with-standalone-daemon", action="store_true", help="Start standalone background coordinator daemon for non-AGY agents")
        pi.add_argument("--desktop-shortcut", action="store_true", help="Create Windows Desktop shortcut for the independent Coordinator Monitor")
        pi.add_argument("--jira-url", default=None, help="Optional Jira homepage URL (API/proxy transport is auto-discovered from workspace or derived as REST v2)")
        pi.add_argument("--jira-api-base", default=None, help=argparse.SUPPRESS)
        pi.add_argument("--jira-browse-url", default=None, help=argparse.SUPPRESS)
        pi.add_argument("--jira-proxy-url", default=None, help=argparse.SUPPRESS)
        pi.add_argument("--jira-token", default=None, help="Optional Jira PAT written to ~/.jira/credentials.json (never echoed)")
        pi.add_argument("--jenkins-url", default=None, help="Optional Jenkins homepage URL written to ~/.jenkins/credentials.json (auto-discovered from workspace if omitted)")
        pi.add_argument("--jenkins-user", default=None, help="Optional Jenkins username written to ~/.jenkins/credentials.json")
        pi.add_argument("--jenkins-token", default=None, help="Optional Jenkins API token written to ~/.jenkins/credentials.json (never echoed)")
        pi.add_argument("--dry-run", action="store_true")
        pi.add_argument("--home", default="", help=argparse.SUPPRESS)
        pi.set_defaults(func=cmd_install)

    p_doc = sub.add_parser("doctor", help="Verify installed plugins, credentials, Feishu config, and Coordinator health")
    p_doc.add_argument("--project-root", default="")
    p_doc.add_argument("--live", action="store_true", help="Also run live Jira/Jenkins whoami checks")
    p_doc.add_argument("--home", default="", help=argparse.SUPPRESS)
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=cmd_doctor)

    p_un = sub.add_parser("uninstall", help="Remove installed plugins/skills/hooks (dry-run unless --confirm)")
    p_un.add_argument("--agent", default="auto")
    p_un.add_argument("--with-bridge", action="store_true")
    p_un.add_argument("--skills-dir", default="")
    p_un.add_argument("--confirm", action="store_true")
    p_un.add_argument("--home", default="", help=argparse.SUPPRESS)
    p_un.set_defaults(func=cmd_uninstall)

    p_gui = sub.add_parser("gui", help="Launch zero-dependency isolated-window Installer & Doctor WebGUI")
    p_gui.add_argument("--tab", default="install", choices=["install", "doctor"])
    p_gui.add_argument("--port", type=int, default=0)
    p_gui.add_argument("--no-open", action="store_true")
    p_gui.add_argument("--browser-tab", action="store_true")
    p_gui.add_argument("--home", default="", help=argparse.SUPPRESS)
    p_gui.set_defaults(func=cmd_gui)

    p_mon = sub.add_parser("monitor", help="Launch the independent Coordinator Monitor WebGUI")
    p_mon.add_argument("--port", type=int, default=0)
    p_mon.add_argument("--no-open", action="store_true")
    p_mon.add_argument("--browser-tab", action="store_true")
    p_mon.set_defaults(func=cmd_monitor)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as ex:
        print(json.dumps({"ok": False, "error": str(ex)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
