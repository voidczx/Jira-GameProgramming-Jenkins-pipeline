#!/usr/bin/env python3
"""Shared helpers for ra-task-pipeline scripts (stdlib only, zero secrets persisted)."""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import urllib.parse
from typing import Any, Dict, List, Optional

_ENV_PIPELINE_HOME = os.environ.get("RA_PIPELINE_HOME", "").strip()
PLUGIN_ROOT = Path(_ENV_PIPELINE_HOME) if _ENV_PIPELINE_HOME else Path(__file__).resolve().parent.parent
DEFAULT_PROJECT_ROOT = Path(os.environ.get("RA_PROJECT_ROOT", "").strip() or r"C:\Zero")
DEFAULT_BRIDGE_CONFIG = (
    Path.home()
    / ".gemini"
    / "config"
    / "plugins"
    / "feishu-bridge"
    / "sidecars"
    / "bridge"
    / "config.json"
)
DEFAULT_BRIDGE_DB = (
    Path.home()
    / ".gemini"
    / "antigravity"
    / "sidecar_data"
    / "feishu-bridge"
    / "bridge"
    / "data"
    / "bridge.sqlite"
)
DEFAULT_COORDINATOR_DATA_DIR = (
    Path.home()
    / ".gemini"
    / "antigravity"
    / "sidecar_data"
    / "ra-task-pipeline"
    / "coordinator"
    / "data"
)
DEFAULT_COORDINATOR_DB = DEFAULT_COORDINATOR_DATA_DIR / "coordinator.sqlite"
DEFAULT_JENKINS_CLI = (
    PLUGIN_ROOT
    / "skills"
    / "jenkins-ra-ops"
    / "scripts"
    / "jenkins_ra.py"
)

VALID_PHASES = (
    "INTAKE",
    "VERIFY_AND_EXEC",
    "BLOCKED_OR_DECISION",
    "READY_FOR_DELIVERY",
    "DELIVERY",
    "BUILD_WATCH",
    "CLOSEOUT_WAIT",
    "CLOSED",
)

TASK_TYPE_ALIASES = {
    "bug": "bug",
    "bugfix": "bug",
    "defect": "bug",
    "缺陷": "bug",
    "feature": "feature",
    "story": "feature",
    "req": "feature",
    "requirement": "feature",
    "需求": "feature",
}

TASK_ROOT_SUBDIR = {
    "bug": ".BugFix",
    "feature": ".RuntimeVerification",
}

SLUG_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._\-]+")


def configure_utf8_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


ISOLATED_PYTHON_MARKER = ".ra-isolated-python.json"


def resolve_console_python_exe(py_exe: Optional[str] = None) -> str:
    """Return console python.exe even when invoked under pythonw.exe on Windows."""
    cur = Path(py_exe) if py_exe else Path(sys.executable)
    if os.name == "nt" and cur.name.lower() == "pythonw.exe":
        cand = cur.with_name("python.exe")
        if cand.is_file():
            return str(cand)
    return str(cur)


def read_isolated_python_info(py_exe: Optional[str] = None) -> Dict[str, Any]:
    """Inspect whether `py_exe` (default: current interpreter) is the pipeline's private isolated runtime."""
    exe = resolve_console_python_exe(py_exe)
    exe_p = Path(exe)
    marker = exe_p.parent / ISOLATED_PYTHON_MARKER
    meta: Dict[str, Any] = {}
    isolated = False
    if marker.is_file():
        try:
            loaded = json.loads(marker.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict) and loaded.get("isolated", True):
                meta = loaded
                isolated = True
        except Exception:
            isolated = True
    return {
        "isolated": isolated,
        "executable": exe,
        "dir": str(exe_p.parent),
        "marker": str(marker),
        "meta": meta,
    }


def is_isolated_python(py_exe: Optional[str] = None) -> bool:
    return bool(read_isolated_python_info(py_exe).get("isolated"))


def python_cli_prefix(py_exe: Optional[str] = None, *, prefer_env_var: bool = False) -> str:
    """Return a PowerShell-safe Python command prefix for generated commands & Skill docs.

    - Normal system Python with `py` launcher on PATH: returns `py -3` (clean & unchanged).
    - Private isolated runtime (or system Python without `py.exe`): returns `& "<python.exe>"`
      (or `& "$env:LOCALAPPDATA\\..."` when `prefer_env_var=True`).
    """
    exe = resolve_console_python_exe(py_exe)
    iso = is_isolated_python(exe)
    if iso or (os.name == "nt" and not shutil.which("py")):
        if prefer_env_var and os.name == "nt":
            local_app = os.environ.get("LOCALAPPDATA", "").strip()
            if local_app:
                norm_local = os.path.normcase(os.path.normpath(local_app)).rstrip("\\/")
                norm_exe = os.path.normcase(os.path.normpath(exe))
                if norm_exe.startswith(norm_local + "\\"):
                    rel = os.path.normpath(exe)[len(os.path.normpath(local_app).rstrip("\\/")) :]
                    return f'& "$env:LOCALAPPDATA{rel}"'
        return f'& "{exe}"'
    return "py -3"


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def now_human() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sanitize_slug(raw: str) -> str:
    cleaned = SLUG_UNSAFE_RE.sub("-", (raw or "").strip())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("._-")
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"Invalid task slug: {raw!r}")
    return cleaned[:96]


def normalize_task_type(raw: str) -> str:
    key = (raw or "").strip().lower()
    if key not in TASK_TYPE_ALIASES:
        raise ValueError(f"Unsupported task type {raw!r}; expected one of: bug, feature")
    return TASK_TYPE_ALIASES[key]


def read_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, path)


def append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def build_feishu_cli_cmd(profile: str, *subargs: str) -> List[str]:
    """Build `feishu-cli` argv, omitting `--profile` when profile is empty (supports legacy layout & active-profile)."""
    prof = (profile or "").strip()
    if prof:
        return ["feishu-cli", "--profile", prof, *subargs]
    return ["feishu-cli", *subargs]


def _uri_to_norm_path(uri: str) -> str:
    raw = (uri or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(raw)
        path_part = urllib.parse.unquote(parsed.path or "")
        if len(path_part) >= 3 and path_part[0] == "/" and path_part[2] == ":":
            path_part = path_part[1:]
        raw = path_part
    return os.path.normcase(os.path.normpath(raw)).rstrip("\\/")


def discover_agy_project_id(project_root: Path, config_dir: Optional[Path] = None) -> str:
    """Auto-discover local Antigravity project UUID matching `project_root` from ~/.gemini/config/projects/*.json."""
    projects_dir = (config_dir or (Path.home() / ".gemini" / "config")) / "projects"
    if not projects_dir.is_dir():
        return ""
    target_norm = _uri_to_norm_path(str(project_root))
    target_name = project_root.name.strip().lower()
    fallback_by_name = ""
    for p in sorted(projects_dir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("sidecar"):
            continue
        pid = str(data.get("id") or p.stem).strip()
        if not pid:
            continue
        resources = ((data.get("projectResources") or {}).get("resources")) or []
        for r in resources:
            uri = str((r or {}).get("folderUri") or "")
            if uri and _uri_to_norm_path(uri) == target_norm:
                return pid
        if not fallback_by_name and str(data.get("name") or "").strip().lower() == target_name:
            fallback_by_name = pid
    return fallback_by_name


_UE_TARGET_CFG_RE = re.compile(r'"Configuration"\s*:\s*"([A-Za-z0-9_]+)"')
_UE_TARGET_TYPE_RE = re.compile(r'"TargetType"\s*:\s*"([A-Za-z0-9_]+)"')
_UE_BIN_CFG_SUFFIX_RE = re.compile(r"-Win64-(DebugGame|Debug|Development|Shipping|Test)\.(?:target|modules|dll)$", re.IGNORECASE)


def detect_latest_ue_build_config(project_root: Path) -> str:
    """Infer the most recently built UE Editor configuration (e.g. DebugGame / Development / Debug)
    by inspecting `<project_root>/Binaries/Win64/` `.target`, `.modules`, and Editor DLL mtimes.
    Returns "" if no Editor binaries are found.
    """
    bin_dir = project_root / "Binaries" / "Win64"
    if not bin_dir.is_dir():
        return ""

    latest_mtime_by_cfg: Dict[str, float] = {}

    def _record(cfg_name: str, mtime: float) -> None:
        c = cfg_name.strip()
        if not c:
            return
        # Canonicalize common UE casing
        canon_map = {
            "debuggame": "DebugGame",
            "development": "Development",
            "debug": "Debug",
            "shipping": "Shipping",
            "test": "Test",
        }
        canon = canon_map.get(c.lower(), c)
        prev = latest_mtime_by_cfg.get(canon, -1.0)
        if mtime > prev:
            latest_mtime_by_cfg[canon] = mtime

    # 1. Inspect *Editor*.target receipts (authoritative UBT metadata)
    for fp in bin_dir.glob("*Editor*.target"):
        if not fp.is_file():
            continue
        try:
            mtime = fp.stat().st_mtime
            head = fp.read_text(encoding="utf-8-sig", errors="ignore")[:2048]
        except OSError:
            continue
        tm = _UE_TARGET_TYPE_RE.search(head)
        if tm and tm.group(1).lower() != "editor":
            continue
        cm = _UE_TARGET_CFG_RE.search(head)
        if cm:
            _record(cm.group(1), mtime)
        else:
            sm = _UE_BIN_CFG_SUFFIX_RE.search(fp.name)
            _record(sm.group(1) if sm else "Development", mtime)

    # 2. Also consider UnrealEditor*.modules and main UnrealEditor-<Project>*.dll mtimes
    proj_name = project_root.name
    for pattern in ("UnrealEditor*.modules", f"UnrealEditor-{proj_name}*.dll", "UnrealEditor-Zero*.dll"):
        for fp in bin_dir.glob(pattern):
            if not fp.is_file() or ".patch_" in fp.name.lower():
                continue
            try:
                mtime = fp.stat().st_mtime
            except OSError:
                continue
            sm = _UE_BIN_CFG_SUFFIX_RE.search(fp.name)
            if sm:
                _record(sm.group(1), mtime)
            elif fp.name.lower() in ("unrealeditor.modules", f"unrealeditor-{proj_name.lower()}.dll", "unrealeditor-zero.dll"):
                _record("Development", mtime)

    if not latest_mtime_by_cfg:
        return ""
    return max(latest_mtime_by_cfg.items(), key=lambda kv: kv[1])[0]


def load_plugin_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    defaults: Dict[str, Any] = {
        "project_root": str(DEFAULT_PROJECT_ROOT),
        "engine_root": "",
        "ue_build_config": "",
        "zero_project_id": "",
        "coordinator_mode": "agy",
        "agent_bridges": {},
        "default_agent_bridge": "",
        "agent_bridge_cmd": [],
        "standalone_daemon_autostart": True,
        "require_pie_visual_evidence": True,
        "jira_non_technical_comment_policy": True,
        "archive_doc_dir": "",
        "feishu_notify_enabled": True,
        "feishu_profile": "",
        "owner_open_id": "",
        "feishu_coord_notify_enabled": True,
        "feishu_coord_notify_events": ["TASK_REGISTER", "TASK_PHASE_CHANGE", "TASK_CLOSE"],
        "feishu_overflow_doc_chars": 6000,
        "feishu_overflow_doc_bytes": 20000,
        "bridge_db_path": str(DEFAULT_BRIDGE_DB),
        "coordinator_db_path": str(DEFAULT_COORDINATOR_DB),
        "coordinator_poll_sec": 10,
        "editor_probe_interval_sec": 20,
        "lease_ttl_sec": 1800,
        "idle_with_lease_sec": 120,
        "missed_schedule_grace_sec": 30,
        "bg_cmd_silent_sec": 180,
        "waiting_alert_sec": 180,
        "max_auto_nudges": 2,
        "spin_step_threshold": 450,
        "spin_emergency_threshold": 700,
        "compaction_loop_count": 2,
        "compaction_window_sec": 1800,
        "compaction_loop_min_steps": 80,
        "external_editor_grace_sec": 15,
        "manager_model": "pro",
        "manager_retire_grace_sec": 180,
        "manager_waiting_retire_grace_sec": 0,
        "session_archive_idle_grace_sec": 5,
        "agent_editor_idle_reap_sec": 120,
        "warm_editor_max_skips": 3,
        "default_jenkins_folder": "RA",
        "default_jenkins_jobs": ["Editor"],
        "jenkins_poll_sec": 30,
        "jenkins_settle_sec": 35,
        "jenkins_timeout_min": 90,
        "jenkins_max_wait_trigger_min": 20,
        "jenkins_rebuild_overrides": ["SKIP_FETCH_ENGINE=true"],
    }
    if config_path is not None:
        candidates: List[Path] = [config_path]
    else:
        candidates = [PLUGIN_ROOT / "config.json"]
        env_cfg = os.environ.get("RA_PIPELINE_CONFIG", "").strip()
        if env_cfg:
            candidates.append(Path(env_cfg))

    merged = dict(defaults)
    for p in candidates:
        if p.is_file():
            loaded = read_json(p)
            if isinstance(loaded, dict):
                merged.update(loaded)

    proj_path = Path(str(merged.get("project_root") or DEFAULT_PROJECT_ROOT))
    zpid = str(merged.get("zero_project_id") or "").strip()
    if not zpid or (zpid.startswith("<") and zpid.endswith(">")):
        discovered = discover_agy_project_id(proj_path)
        merged["zero_project_id"] = discovered or ""

    if not str(merged.get("ue_build_config") or "").strip():
        detected_cfg = detect_latest_ue_build_config(proj_path)
        if detected_cfg:
            merged["ue_build_config"] = detected_cfg

    # Backward compatibility if a user's legacy local config.json still sets history_archive_enabled=true
    if not str(merged.get("archive_doc_dir") or "").strip() and bool(merged.get("history_archive_enabled")):
        merged["archive_doc_dir"] = ".History"
    return merged


def resolve_owner_open_id(
    cfg: Dict[str, Any],
    bridge_config_path: Optional[Path] = None,
) -> str:
    oid = str(cfg.get("owner_open_id") or "").strip()
    if oid:
        return oid
    bpath = bridge_config_path or DEFAULT_BRIDGE_CONFIG
    if bpath.is_file():
        try:
            bcfg = read_json(bpath)
            return str(bcfg.get("owner_open_id") or "").strip()
        except Exception:
            return ""
    return ""


def _norm_resolved(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path.resolve())))


def is_strict_subpath(child: Path, parent: Path) -> bool:
    """True iff child resolves strictly inside parent (not equal to parent, not a symlink)."""
    if child.is_symlink():
        return False
    try:
        c_str = _norm_resolved(child)
        p_str = _norm_resolved(parent)
    except OSError:
        return False
    if c_str == p_str:
        return False
    prefix = p_str if p_str.endswith(os.sep) else (p_str + os.sep)
    return c_str.startswith(prefix)


def is_direct_child(child: Path, parent: Path) -> bool:
    """True iff child's immediate resolved parent equals parent's resolved path and child is not a symlink."""
    if child.is_symlink():
        return False
    try:
        c_parent = _norm_resolved(child.resolve().parent)
        p_norm = _norm_resolved(parent)
    except OSError:
        return False
    return c_parent == p_norm and _norm_resolved(child) != p_norm


def allowed_external_temp_roots(project_root: Path) -> List[Path]:
    return [
        project_root / "Saved" / "AgentRuntimeVerification",
        project_root / "Saved" / "McpTemp",
        project_root / "Saved" / "AgentReports",
        Path(tempfile.gettempdir()) / "zero-agent",
    ]


def validate_task_dir_for_cleanup(task_dir: Path, project_root: Path) -> Optional[str]:
    """Return error string if task_dir is NOT a safe direct child of .BugFix or .RuntimeVerification."""
    if task_dir.is_symlink():
        return f"Refusing symlink task directory: {task_dir}"
    allowed_parents = [
        project_root / TASK_ROOT_SUBDIR["bug"],
        project_root / TASK_ROOT_SUBDIR["feature"],
    ]
    if any(is_direct_child(task_dir, p) for p in allowed_parents):
        return None
    return (
        f"Refusing path outside allowed task roots (.BugFix / .RuntimeVerification direct child): "
        f"{task_dir} (project_root={project_root})"
    )


def validate_external_temp_path(target: Path, project_root: Path) -> Optional[str]:
    """Return error string if target is NOT strictly under an approved temporary directory root."""
    if target.is_symlink():
        return f"Refusing symlink temp path: {target}"
    roots = allowed_external_temp_roots(project_root)
    if any(is_strict_subpath(target, r) for r in roots):
        return None
    allowed_str = ", ".join(str(r) for r in roots)
    return f"Refusing external temp path outside whitelist ({allowed_str}): {target}"


_ASSIGN_STR_RE = re.compile(r"""^\s*([A-Z][A-Z0-9_]*)\s*=\s*(f?)(["'])(.*?)\3""", re.MULTILINE)
_JENKINS_URL_RE = re.compile(r"""https?://[A-Za-z0-9._-]+(?::\d+)?(?:/job/[^\s"'<>)]*)?""", re.IGNORECASE)


def normalize_service_homepage(raw_url: str) -> str:
    """Normalize a Jira or Jenkins URL (even a /browse/KEY, /rest/api/2, or /job/... URL) to scheme://netloc."""
    txt = (raw_url or "").strip()
    if not txt:
        return ""
    if "://" not in txt:
        txt = "https://" + txt
    p = urllib.parse.urlparse(txt)
    if p.scheme in ("http", "https") and p.netloc:
        # Preserve optional context path if it isn't /browse, /rest, or /job
        path = (p.path or "").strip()
        for cut in ("/browse", "/rest/", "/job/", "/secure/"):
            idx = path.lower().find(cut)
            if idx >= 0:
                path = path[:idx]
                break
        path = path.rstrip("/")
        return f"{p.scheme}://{p.netloc}{path}"
    return txt.rstrip("/")


def discover_workspace_jira_transport(project_root: Path) -> Dict[str, str]:
    """Statically inspect workspace Jira helper scripts (without executing them) to auto-discover
    project-defined Jira endpoints (browse_url / api_base / optional proxy_url).
    Returns empty strings when no workspace transport metadata exists.
    """
    empty = {"homepage": "", "browse_url": "", "api_base": "", "proxy_url": "", "source": ""}
    if not project_root or not project_root.is_dir():
        return empty

    candidates: List[Path] = []
    scripts_dir = project_root / "Tools" / "Scripts"
    if scripts_dir.is_dir():
        candidates.extend(sorted(scripts_dir.glob("*jira*.py")))
    skill_lib = project_root / ".agents" / "skill-library"
    if skill_lib.is_dir():
        candidates.extend(sorted(skill_lib.glob("*jira*/scripts/*.py")))

    for fp in candidates[:12]:
        if not fp.is_file():
            continue
        try:
            text = fp.read_text(encoding="utf-8-sig", errors="ignore")[:16384]
        except OSError:
            continue
        vars_found: Dict[str, str] = {}
        for m in _ASSIGN_STR_RE.finditer(text):
            name, is_f, _, val = m.group(1), m.group(2), m.group(3), m.group(4)
            if is_f:
                val = re.sub(r"\{([A-Z][A-Z0-9_]*)\}", lambda mm: vars_found.get(mm.group(1), mm.group(0)), val)
            if "{" not in val:
                vars_found[name] = val.strip()
        proxy_url = vars_found.get("JIRA_PROXY_URL", "")
        api_base = vars_found.get("JIRA_API_BASE", "").rstrip("/")
        if not api_base and vars_found.get("JIRA_HOST"):
            api_base = vars_found["JIRA_HOST"].rstrip("/") + "/rest/api/2"
        browse_url = vars_found.get("JIRA_BROWSE_URL", "").rstrip("/")
        if api_base or browse_url or proxy_url:
            homepage = normalize_service_homepage(browse_url or api_base)
            if not browse_url and homepage:
                browse_url = homepage + "/browse"
            try:
                rel_src = fp.relative_to(project_root).as_posix()
            except ValueError:
                rel_src = str(fp)
            return {
                "homepage": homepage,
                "browse_url": browse_url,
                "api_base": api_base,
                "proxy_url": proxy_url,
                "source": rel_src,
            }
    return empty


def discover_workspace_jenkins_url(project_root: Path) -> Dict[str, str]:
    """Statically scan workspace Jenkins scripts/docs to auto-discover the project's Jenkins root URL."""
    empty = {"url": "", "source": ""}
    if not project_root or not project_root.is_dir():
        return empty

    scan_files: List[Path] = []
    for sub, pat in (
        (project_root / ".agents" / "wiki" / "jenkins", "*.md"),
        (project_root / "Tools" / "Jenkins", "*.py"),
        (project_root / "Tools" / "Jenkins", "*.ps1"),
        (project_root / "Tools" / "Jenkins" / "AICodeReview", "*Jenkins*.py"),
        (project_root / "Tools" / "Jenkins" / "AICodeReview", "*.py"),
    ):
        if sub.is_dir():
            scan_files.extend(sorted(sub.glob(pat)))

    seen: set[Path] = set()
    for fp in scan_files[:220]:
        if fp in seen or not fp.is_file() or fp.name.startswith("test_"):
            continue
        seen.add(fp)
        try:
            text = fp.read_text(encoding="utf-8-sig", errors="ignore")[:8192]
        except OSError:
            continue
        for m in _JENKINS_URL_RE.finditer(text):
            raw = m.group(0)
            low = raw.lower()
            if "jenkins" in low or "/job/" in low:
                parsed = urllib.parse.urlparse(raw)
                if parsed.scheme in ("http", "https") and parsed.netloc and "example" not in parsed.netloc.lower() and "127.0.0.1" not in parsed.netloc:
                    try:
                        rel_src = fp.relative_to(project_root).as_posix()
                    except ValueError:
                        rel_src = str(fp)
                    return {"url": f"{parsed.scheme}://{parsed.netloc}", "source": rel_src}
    return empty
