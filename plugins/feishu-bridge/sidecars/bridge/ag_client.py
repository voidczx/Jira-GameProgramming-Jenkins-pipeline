#!/usr/bin/env python3
"""
Antigravity Language Server client for feishu-bridge:
  - ConversationService Connect HTTP+JSON RPCs (List, Get, Create, Update)
  - Sidecar-exclusive `agentapi send-message --as-user` for native session continuation
  - Local project discovery (~/.gemini/config/projects/*.json)
  - Incremental `transcript.jsonl` (+ `transcript_full.jsonl` fallback) reader
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class AntigravityError(RuntimeError):
    pass


class AntigravityPermissionError(AntigravityError):
    pass


# Default effective Context Window limits (in tokens) per model family/prefix.
# Can be overridden per-model via `model_context_windows` in config.json.
DEFAULT_MODEL_CONTEXT_WINDOWS: Dict[str, int] = {
    "gemini-4-neon": 512_000,
    "gemini-4-argon": 1_000_000,
    "gemini-4-carbon": 1_000_000,
    "gemini-4-hydrogen": 1_000_000,
    "gemini-4": 1_000_000,
    "gemini-3": 1_000_000,
    "gemini-2.5": 1_000_000,
    "gemini-2": 1_000_000,
    "claude-": 200_000,
    "gpt-5": 400_000,
    "gpt-4.1": 1_000_000,
    "gpt-4o": 128_000,
    "o3": 200_000,
    "o4": 200_000,
}


def resolve_model_context_window(
    model: str,
    overrides: Optional[Dict[str, int]] = None,
) -> Optional[int]:
    """Resolve effective context window token limit for a model ID (exact or longest prefix)."""
    m = (model or "").strip().lower()
    if not m:
        return None

    def _lookup(table: Dict[str, Any]) -> Optional[int]:
        norm: Dict[str, int] = {}
        for k, v in table.items():
            try:
                iv = int(v)
            except (TypeError, ValueError):
                continue
            if iv > 0:
                norm[str(k).strip().lower()] = iv
        if m in norm:
            return norm[m]
        best_len = 0
        best_val: Optional[int] = None
        for prefix, val in norm.items():
            if m.startswith(prefix) and len(prefix) > best_len:
                best_len = len(prefix)
                best_val = val
        return best_val

    if isinstance(overrides, dict) and overrides:
        ov = _lookup(overrides)
        if ov is not None:
            return ov

    if m.startswith("claude-") and ("-1m" in m or "1m" in m.split("-")):
        return 1_000_000

    return _lookup(DEFAULT_MODEL_CONTEXT_WINDOWS)


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def resolve_agy_exe(configured: str = "") -> Optional[str]:
    """Locate the local `agy` CLI executable robustly even when Sidecar PATH is minimal."""
    candidates: List[str] = []
    for raw in (configured, os.environ.get("ANTIGRAVITY_AGY_EXE", "")):
        s = str(raw or "").strip()
        if s:
            candidates.append(s)
    found = shutil.which("agy")
    if found:
        candidates.append(found)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(str(Path(local_app) / "agy" / "bin" / "agy.exe"))
    candidates.append(str(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"))
    candidates.append(str(Path.home() / ".gemini" / "antigravity" / "bin" / "agy.exe"))

    for c in candidates:
        p = Path(c)
        if p.is_file():
            return str(p)
    return None


def parse_agy_usage_json(raw_stdout: str) -> Dict[str, Any]:
    """Parse stdout from `agy usage --json` into a normalized account quota dict."""
    text = (raw_stdout or "").strip()
    if not text:
        return {"ok": False, "groups": [], "error": "empty output from agy usage"}
    payload: Optional[Dict[str, Any]] = None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            payload = obj
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                obj = json.loads(text[start : end + 1])
                if isinstance(obj, dict):
                    payload = obj
            except json.JSONDecodeError:
                payload = None
    if payload is None:
        return {"ok": False, "groups": [], "error": "invalid JSON from agy usage"}

    status = str(payload.get("status") or "").upper()
    if status and status != "SUCCESS":
        return {"ok": False, "groups": [], "error": f"agy usage status={status}"}

    cmd_data = (payload.get("command") or {}).get("data") or {}
    raw_groups = cmd_data.get("groups") or []
    groups: List[Dict[str, Any]] = []
    for g in raw_groups:
        if not isinstance(g, dict):
            continue
        buckets: List[Dict[str, Any]] = []
        for b in g.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            try:
                frac = float(b.get("remaining_fraction", 0.0))
            except (TypeError, ValueError):
                frac = 0.0
            frac = max(0.0, min(1.0, frac))
            buckets.append(
                {
                    "id": str(b.get("id") or ""),
                    "name": str(b.get("name") or ""),
                    "window": str(b.get("window") or ""),
                    "remaining_fraction": frac,
                    "remaining_pct": round(frac * 100.0, 1),
                    "reset_time": str(b.get("reset_time") or ""),
                    "description": str(b.get("description") or ""),
                }
            )
        groups.append(
            {
                "name": str(g.get("name") or ""),
                "description": str(g.get("description") or ""),
                "buckets": buckets,
            }
        )
    return {
        "ok": True,
        "groups": groups,
        "description": str(cmd_data.get("description") or ""),
        "error": "",
    }


def default_app_data_dir() -> Path:
    env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".gemini" / "antigravity"


def discover_projects(config_dir: Optional[Path] = None, include_sidecars: bool = False) -> List[Dict[str, Any]]:
    projects_dir = (config_dir or (Path.home() / ".gemini" / "config")) / "projects"
    if not projects_dir.exists():
        return []
    out: List[Dict[str, Any]] = []
    for p in sorted(projects_dir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        is_sidecar = bool(data.get("sidecar"))
        if is_sidecar and not include_sidecars:
            continue
        resources = ((data.get("projectResources") or {}).get("resources")) or []
        folders = []
        for r in resources:
            uri = str(r.get("folderUri") or "")
            if uri:
                folders.append(urllib.parse.unquote(uri))
        out.append(
            {
                "id": str(data.get("id") or p.stem),
                "name": str(data.get("name") or p.stem),
                "folders": folders,
                "is_sidecar": is_sidecar,
            }
        )
    return out


_FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")


def _file_uri_to_path(uri: str) -> Optional[Path]:
    """Convert a `file:///...` URI or plain local filesystem path into a Path."""
    raw = (uri or "").strip()
    if not raw:
        return None
    if raw.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(raw)
        path_part = urllib.parse.unquote(parsed.path or "")
        netloc = urllib.parse.unquote(parsed.netloc or "")
        if netloc and netloc.lower() != "localhost":
            if len(netloc) == 2 and netloc[1] == ":":
                path_part = f"{netloc}{path_part}"
            else:
                path_part = f"//{netloc}{path_part}"
        elif len(path_part) >= 3 and path_part[0] == "/" and path_part[2] == ":":
            path_part = path_part[1:]
        return Path(path_part) if path_part else None
    if raw.startswith("~/") or raw.startswith("~\\"):
        return Path.home() / raw[2:]
    return Path(raw)


def _strip_yaml_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def parse_skill_frontmatter(skill_md: Path) -> Dict[str, Any]:
    """Parse minimal YAML frontmatter (name, description, disable-model-invocation) from SKILL.md."""
    fallback_name = skill_md.parent.name
    try:
        raw = skill_md.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {
            "name": fallback_name,
            "description": "",
            "disable_model_invocation": False,
        }

    lines = raw.splitlines()
    fm_lines: List[str] = []
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() in ("---", "..."):
                break
            fm_lines.append(line)

    fields: Dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        if not line.strip() or line.lstrip().startswith("#") or line[0].isspace():
            i += 1
            continue
        m = _FRONTMATTER_KEY_RE.match(line)
        if not m:
            i += 1
            continue
        key = m.group(1).strip().lower()
        val = m.group(2).strip()
        if val in (">", ">-", ">+", "|", "|-", "|+"):
            block_parts: List[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if not nxt.strip():
                    i += 1
                    continue
                if nxt[0].isspace():
                    block_parts.append(nxt.strip())
                    i += 1
                else:
                    break
            fields[key] = " ".join(block_parts)
            continue

        # Single-line scalar (with optional indented plain continuation lines)
        if val:
            parts = [_strip_yaml_quotes(val)]
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if nxt and nxt[0].isspace() and nxt.strip():
                    # Stop if continuation looks like nested YAML mapping under a non-scalar key
                    if key not in ("description", "name"):
                        i += 1
                        continue
                    parts.append(nxt.strip())
                    i += 1
                else:
                    break
            fields[key] = " ".join(parts)
        else:
            fields[key] = ""
            i += 1

    name = fields.get("name", "").strip() or fallback_name
    desc = " ".join(fields.get("description", "").split())
    dmi_raw = (fields.get("disable-model-invocation") or fields.get("disable_model_invocation") or "").strip().lower()
    disable_model = dmi_raw in ("true", "yes", "1")
    return {
        "name": name,
        "description": desc,
        "disable_model_invocation": disable_model,
    }


def _load_plugin_enabled_overrides(config_dir: Path) -> Dict[str, bool]:
    cfg_path = config_dir / "config.json"
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        return {}
    out: Dict[str, bool] = {}
    for dir_name, entry in plugins.items():
        if isinstance(entry, dict) and isinstance(entry.get("enabled"), bool):
            out[str(dir_name)] = entry["enabled"]
    return out


def _read_plugin_manifest(plugin_dir: Path) -> Optional[Dict[str, Any]]:
    for rel in (
        Path("plugin.json"),
        Path(".antigravity-plugin") / "plugin.json",
        Path(".gemini-plugin") / "plugin.json",
    ):
        mp = plugin_dir / rel
        if mp.is_file():
            try:
                data = json.loads(mp.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    return data
            except Exception:
                return {}
    return None


def _is_plugin_enabled(plugin_dir: Path, manifest: Dict[str, Any], overrides: Dict[str, bool]) -> bool:
    if plugin_dir.name in overrides:
        return overrides[plugin_dir.name]
    return not bool(manifest.get("disabled", False))


def _matches_patterns(name: str, patterns: Optional[List[str]]) -> bool:
    if not patterns:
        return False
    for pat in patterns:
        try:
            if re.fullmatch(str(pat), name) or re.search(str(pat), name):
                return True
        except re.error:
            if str(pat) == name:
                return True
    return False


def _scan_skills_dir(
    skills_dir: Path,
    scope: str,
    source: str,
    include_only: Optional[List[str]] = None,
    exclude: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    if not skills_dir.is_dir():
        return []
    out: List[Dict[str, Any]] = []
    try:
        children = sorted(skills_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for child in children:
        if not child.is_dir():
            continue
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            continue
        if include_only and not _matches_patterns(child.name, include_only):
            continue
        if exclude and _matches_patterns(child.name, exclude):
            continue
        meta = parse_skill_frontmatter(skill_md)
        out.append(
            {
                "name": meta["name"],
                "dir_name": child.name,
                "description": meta["description"],
                "path": str(skill_md),
                "disable_model_invocation": bool(meta["disable_model_invocation"]),
                "scope": scope,
                "source": source,
            }
        )
    return out


def _resolve_manifest_path(raw_path: str, base_dir: Path, workspace_root: Optional[Path] = None) -> Optional[Path]:
    raw = (raw_path or "").strip()
    if not raw:
        return None
    if raw.startswith("~/") or raw.startswith("~\\"):
        return Path.home() / raw[2:]
    p = Path(raw)
    if p.is_absolute():
        return p
    cand = base_dir / raw
    if cand.exists() or workspace_root is None:
        return cand
    return workspace_root / raw


def _scan_skills_json(
    manifest_path: Path,
    scope: str,
    source: str,
    workspace_root: Optional[Path] = None,
    visited: Optional[set] = None,
) -> List[Dict[str, Any]]:
    if not manifest_path.is_file():
        return []
    seen = visited if visited is not None else set()
    try:
        key = str(manifest_path.resolve()).lower()
    except OSError:
        key = str(manifest_path).lower()
    if key in seen:
        return []
    seen.add(key)

    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    if not isinstance(data, dict):
        return []

    base_dir = manifest_path.parent
    out: List[Dict[str, Any]] = []

    for ent in data.get("entries") or []:
        if not isinstance(ent, dict) or not ent.get("path"):
            continue
        target = _resolve_manifest_path(str(ent["path"]), base_dir, workspace_root=workspace_root)
        if not target:
            continue
        inc = ent.get("include_only") if isinstance(ent.get("include_only"), list) else None
        exc = ent.get("exclude") if isinstance(ent.get("exclude"), list) else None
        out.extend(_scan_skills_dir(target, scope=scope, source=source, include_only=inc, exclude=exc))

    for inh in data.get("inherits") or []:
        if not isinstance(inh, dict) or not inh.get("path"):
            continue
        target = _resolve_manifest_path(str(inh["path"]), base_dir, workspace_root=workspace_root)
        if not target or not target.is_file():
            continue
        inc = inh.get("include_only") if isinstance(inh.get("include_only"), list) else None
        exc = inh.get("exclude") if isinstance(inh.get("exclude"), list) else None
        inherited = _scan_skills_json(target, scope=scope, source=source, workspace_root=workspace_root, visited=seen)
        for sk in inherited:
            dname = sk["dir_name"]
            if inc and not _matches_patterns(dname, inc):
                continue
            if exc and _matches_patterns(dname, exc):
                continue
            out.append(sk)
    return out


def _scan_plugins_dir(
    plugins_dir: Path,
    overrides: Dict[str, bool],
    source_prefix: str = "",
) -> List[Dict[str, Any]]:
    if not plugins_dir.is_dir():
        return []
    out: List[Dict[str, Any]] = []
    try:
        children = sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for pdir in children:
        if not pdir.is_dir():
            continue
        manifest = _read_plugin_manifest(pdir)
        if manifest is None:
            continue
        if not _is_plugin_enabled(pdir, manifest, overrides):
            continue
        pname = str(manifest.get("name") or pdir.name).strip() or pdir.name
        label = f"{source_prefix}/{pname}" if source_prefix else pname
        out.extend(_scan_skills_dir(pdir / "skills", scope="plugin", source=label))
    return out


def discover_skills(
    workspace_folders: Optional[List[str]] = None,
    project_name: str = "",
    config_dir: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
    include_builtin: bool = False,
) -> List[Dict[str, Any]]:
    """
    Discover Antigravity skills across workspace, global config, enabled plugins, and optional built-ins.
    Follows Antigravity precedence (workspace > global > plugins > built-in) and deduplicates by skill name.
    """
    cfg_root = config_dir or (Path.home() / ".gemini" / "config")
    data_root = app_data_dir or default_app_data_dir()
    plugin_overrides = _load_plugin_enabled_overrides(cfg_root)

    raw_items: List[Dict[str, Any]] = []

    # 1. Workspace project skills (.agents / .agent / _agents / _agent)
    for raw_folder in workspace_folders or []:
        root = _file_uri_to_path(str(raw_folder))
        if not root or not root.is_dir():
            continue
        ws_label = (project_name or root.name or str(root)).strip()
        for dot_name in (".agents", ".agent", "_agents", "_agent"):
            dot_dir = root / dot_name
            if not dot_dir.is_dir():
                continue
            raw_items.extend(_scan_skills_dir(dot_dir / "skills", scope="workspace", source=ws_label))
            raw_items.extend(
                _scan_skills_json(dot_dir / "skills.json", scope="workspace", source=ws_label, workspace_root=root)
            )
            raw_items.extend(_scan_plugins_dir(dot_dir / "plugins", plugin_overrides, source_prefix=ws_label))

    # 2. Global user skills (~/.gemini/config/skills & skills.json)
    raw_items.extend(_scan_skills_dir(cfg_root / "skills", scope="global", source="global"))
    raw_items.extend(_scan_skills_json(cfg_root / "skills.json", scope="global", source="global"))

    # 3. Global enabled plugins (~/.gemini/config/plugins/*/skills)
    raw_items.extend(_scan_plugins_dir(cfg_root / "plugins", plugin_overrides))

    # 4. Built-in skills (~/.gemini/antigravity/builtin/skills)
    if include_builtin:
        raw_items.extend(_scan_skills_dir(data_root / "builtin" / "skills", scope="builtin", source="builtin"))

    # Deduplicate by skill name (case-insensitive), preserving highest-priority winner
    deduped: List[Dict[str, Any]] = []
    seen_names: set = set()
    for item in raw_items:
        key = str(item.get("name") or "").strip().lower()
        if not key or key in seen_names:
            continue
        seen_names.add(key)
        deduped.append(item)
    return deduped


class AntigravityClient:
    def __init__(self, app_data_dir: Optional[Path] = None, timeout: int = 20):
        self.app_data_dir = app_data_dir or default_app_data_dir()
        self.timeout = timeout

    def _post_rpc(self, service: str, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not (addr and csrf):
            raise AntigravityError("Missing ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN (must run inside Antigravity Sidecar)")
        req = urllib.request.Request(
            f"http://{addr}/{service}/{method}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:400]
            msg = f"{service.rsplit('.', 1)[-1]}/{method} HTTP {e.code}: {detail}"
            if e.code == 403:
                raise AntigravityPermissionError(msg) from None
            raise AntigravityError(msg) from None
        except urllib.error.URLError as e:
            raise AntigravityError(f"{service.rsplit('.', 1)[-1]}/{method} network error: {e.reason}") from None

    def _rpc(self, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._post_rpc("product.v1.ConversationService", method, payload)

    def _ls_rpc(self, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._post_rpc("exa.language_server_pb.LanguageServerService", method, payload)

    def list_conversations(
        self,
        project_id: Optional[str] = None,
        include_archived: bool = False,
        page_size: int = 20,
    ) -> List[Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "pageSize": max(1, min(int(page_size), 100)),
            "includeArchived": bool(include_archived),
        }
        if project_id:
            payload["projectId"] = project_id
        res = self._rpc("ListConversations", payload)
        return list(res.get("conversations") or [])

    def get_conversation(self, conversation_id: str) -> Dict[str, Any]:
        res = self._rpc("GetConversation", {"conversationId": conversation_id})
        return dict(res.get("conversation") or res)

    def create_conversation(
        self,
        project_id: Optional[str] = None,
        title: Optional[str] = None,
        model: Optional[str] = None,
        prompt_text: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        if project_id:
            payload["projectId"] = project_id
        if title:
            payload["title"] = title
        if model and model != "inherit":
            payload["model"] = model
        if tags:
            payload["tags"] = tags
        if prompt_text:
            payload["prompt"] = [{"text": prompt_text}]
        res = self._rpc("CreateConversation", payload)
        conv = res.get("conversation") or {}
        if not conv.get("id"):
            raise AntigravityError(f"CreateConversation returned no id: {res}")
        return dict(conv)

    def update_conversation(
        self,
        conversation_id: str,
        title: Optional[str] = None,
        archived: Optional[bool] = None,
        pinned: Optional[bool] = None,
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        ann: Dict[str, Any] = {}
        if title is not None:
            ann["title"] = title
        if archived is not None:
            ann["archived"] = bool(archived)
        if pinned is not None:
            ann["pinned"] = bool(pinned)
        if tags is not None:
            ann["tags"] = tags
        res = self._rpc("UpdateConversation", {"conversationId": conversation_id, "annotations": ann})
        return dict(res.get("conversation") or res)

    def send_message_as_user(
        self,
        conversation_id: str,
        content: str,
        model: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Invoke language_server.exe agentapi send-message --as-user directly (no .bat shell)."""
        exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
        if not exe:
            raise AntigravityError("Missing ANTIGRAVITY_AGENTAPI_EXE environment variable")
        args = [exe, "agentapi", "send-message", "--as-user"]
        if model and model != "inherit":
            args.append(f"--model={model}")
        args.extend([conversation_id, content])

        env = dict(os.environ)
        if project_id:
            env["ANTIGRAVITY_PROJECT_ID"] = project_id

        r = subprocess.run(
            args,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if r.returncode != 0:
            raise AntigravityError(
                f"agentapi send-message --as-user failed (rc={r.returncode}): {(r.stderr or r.stdout).strip()[:400]}"
            )
        out = r.stdout.strip()
        if out:
            try:
                return json.loads(out)
            except json.JSONDecodeError:
                return {"raw": out}
        return {"ok": True}

    def get_all_trajectories(self) -> Dict[str, Any]:
        res = self._ls_rpc("GetAllCascadeTrajectories", {})
        return dict(res.get("trajectorySummaries") or {})

    def get_trajectory_summary(self, conversation_id: str) -> Dict[str, Any]:
        return dict(self.get_all_trajectories().get(conversation_id) or {})

    def get_waiting_steps(self, conversation_id: str) -> List[Dict[str, Any]]:
        summary = self.get_trajectory_summary(conversation_id)
        return list(summary.get("waitingSteps") or [])

    def send_user_cascade_message(
        self,
        conversation_id: str,
        content: str,
        steer: bool = True,
        model: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send a user message via LanguageServerService/SendUserCascadeMessage with steer or queue strategy."""
        strategy = (
            "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION"
            if steer
            else "MESSAGE_DELIVERY_STRATEGY_WHEN_IDLE"
        )
        payload: Dict[str, Any] = {
            "cascadeId": conversation_id,
            "items": [{"text": content}],
            "deliveryStrategy": strategy,
        }
        if model and model != "inherit":
            if model.startswith("MODEL_"):
                payload["cascadeConfig"] = {"plannerConfig": {"requestedModel": {"model": model}}}
            elif not steer:
                return self.send_message_as_user(conversation_id, content, model=model, project_id=project_id)
        return self._ls_rpc("SendUserCascadeMessage", payload)

    def cancel_cascade_invocation(
        self,
        conversation_id: str,
        kill_background_tasks: bool = False,
    ) -> Dict[str, Any]:
        return self._ls_rpc(
            "CancelCascadeInvocation",
            {"cascadeId": conversation_id, "killBackgroundTasks": bool(kill_background_tasks)},
        )

    def force_stop_cascade_tree(self, conversation_id: str) -> Dict[str, Any]:
        return self._ls_rpc("ForceStopCascadeTree", {"conversationId": conversation_id})

    def handle_user_interaction(self, conversation_id: str, interaction: Dict[str, Any]) -> Dict[str, Any]:
        return self._ls_rpc(
            "HandleCascadeUserInteraction",
            {"cascadeId": conversation_id, "interaction": interaction},
        )

    def get_account_usage(self, agy_exe: str = "", timeout: int = 15) -> Dict[str, Any]:
        """Fetch live global account quota / TokenUsage via official `agy usage --json` (0 Token)."""
        exe = resolve_agy_exe(agy_exe)
        if not exe:
            return {"ok": False, "groups": [], "error": "未找到 agy CLI 可执行文件"}
        try:
            r = subprocess.run(
                [exe, "usage", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "groups": [], "error": f"agy usage 超时（>{timeout}s）"}
        except OSError as ex:
            return {"ok": False, "groups": [], "error": f"执行 agy 失败：{ex}"}
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "").strip()[:240]
            return {"ok": False, "groups": [], "error": f"agy usage 返回错误 (rc={r.returncode}): {detail}"}
        return parse_agy_usage_json(r.stdout)

    # ---- Transcript helpers ----
    def transcript_paths(self, conversation_id: str) -> Tuple[Path, Path]:
        logs_dir = self.app_data_dir / "brain" / conversation_id / ".system_generated" / "logs"
        return logs_dir / "transcript.jsonl", logs_dir / "transcript_full.jsonl"

    def current_transcript_cursor(self, conversation_id: str) -> Tuple[int, int]:
        """Return (eof_byte_offset, last_step_index) so /watch skips past history."""
        compact, _ = self.transcript_paths(conversation_id)
        if not compact.exists():
            return 0, -1
        raw = compact.read_bytes()
        last_nl = raw.rfind(b"\n")
        if last_nl < 0:
            return 0, -1
        offset = last_nl + 1
        last_step = -1
        # Scan backwards for last valid step_index
        for line in reversed(raw[:offset].splitlines()):
            try:
                obj = json.loads(line.decode("utf-8", errors="replace"))
                if "step_index" in obj:
                    last_step = int(obj["step_index"])
                    break
            except Exception:
                continue
        return offset, last_step

    def _lookup_full_step_content(self, full_path: Path, step_index: int) -> Optional[str]:
        if not full_path.exists():
            return None
        needles = (
            f'"step_index":{step_index},',
            f'"step_index":{step_index}}}',
            f'"step_index": {step_index}',
            f'"step_index":"{step_index}"',
            f'"step_index": "{step_index}"',
        )
        best: Optional[str] = None
        try:
            with full_path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not any(n in line for n in needles):
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    try:
                        si = int(obj.get("step_index", -999))
                    except (TypeError, ValueError):
                        si = -999
                    if si != step_index:
                        continue
                    content = str(obj.get("content") or "")
                    if content:
                        best = content
        except Exception:
            return best
        return best

    def read_new_assistant_messages(
        self,
        conversation_id: str,
        byte_offset: int,
        last_step_index: int,
    ) -> Tuple[List[Dict[str, Any]], int, int]:
        """
        Incrementally read new completed MODEL PLANNER_RESPONSE messages with non-empty user-facing content.
        Returns (messages, new_byte_offset, new_last_step_index).
        """
        compact, full = self.transcript_paths(conversation_id)
        if not compact.exists():
            return [], byte_offset, last_step_index

        size = compact.stat().st_size
        if size < byte_offset:
            byte_offset = 0
        if size == byte_offset:
            return [], byte_offset, last_step_index

        with compact.open("rb") as f:
            f.seek(byte_offset)
            chunk = f.read()

        # Only consume complete newline-terminated lines
        last_nl = chunk.rfind(b"\n")
        if last_nl < 0:
            return [], byte_offset, last_step_index

        consumable = chunk[: last_nl + 1]
        new_offset = byte_offset + len(consumable)
        new_last_step = last_step_index
        messages: List[Dict[str, Any]] = []

        for raw_line in consumable.splitlines():
            if not raw_line.strip():
                continue
            try:
                obj = json.loads(raw_line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            try:
                step_idx = int(obj.get("step_index", -1))
            except (TypeError, ValueError):
                step_idx = -1
            if step_idx >= 0 and step_idx <= new_last_step:
                continue
            if step_idx > new_last_step:
                new_last_step = step_idx

            if (
                obj.get("source") == "MODEL"
                and obj.get("type") == "PLANNER_RESPONSE"
                and obj.get("status") == "DONE"
            ):
                content = str(obj.get("content") or "").strip()
                if not content:
                    continue
                trunc = obj.get("truncated_fields") or []
                if "content" in trunc and step_idx >= 0:
                    full_text = self._lookup_full_step_content(full, step_idx)
                    if full_text:
                        content = full_text.strip()
                messages.append(
                    {
                        "step_index": step_idx,
                        "content": content,
                        "model": str(obj.get("model") or ""),
                        "created_at": str(obj.get("created_at") or ""),
                    }
                )

        return messages, new_offset, new_last_step

    def tail_assistant_messages(self, conversation_id: str, count: int = 1) -> List[Dict[str, Any]]:
        """Read the latest `count` user-facing assistant responses from a conversation."""
        msgs, _, _ = self.read_new_assistant_messages(conversation_id, 0, -1)
        return msgs[-max(1, min(count, 5)) :]

    def list_conversation_artifacts(
        self,
        conversation_id: str,
        user_facing_only: bool = True,
    ) -> List[Dict[str, Any]]:
        """List Artifact files (with `.metadata.json`) under `<appDataDir>/brain/<conversation_id>/`, newest first."""
        conv_dir = self.app_data_dir / "brain" / conversation_id
        if not conv_dir.is_dir():
            return []
        suffix = ".metadata.json"
        out: List[Dict[str, Any]] = []
        for mp in conv_dir.glob(f"*{suffix}"):
            if not mp.is_file():
                continue
            art_name = mp.name[: -len(suffix)]
            if not art_name:
                continue
            art_path = conv_dir / art_name
            if not art_path.is_file():
                continue
            try:
                meta = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}
            user_facing = bool(meta.get("userFacing", meta.get("UserFacing", False)))
            if user_facing_only and not user_facing:
                continue
            try:
                st = art_path.stat()
                size_bytes = int(st.st_size)
                mtime_ns = int(st.st_mtime_ns)
            except OSError:
                continue
            updated_at = str(meta.get("updatedAt") or "").strip()
            version_key = updated_at or f"{size_bytes}:{mtime_ns}"
            out.append(
                {
                    "name": art_name,
                    "path": art_path,
                    "size_bytes": size_bytes,
                    "mtime_ns": mtime_ns,
                    "updated_at": updated_at,
                    "version_key": version_key,
                    "summary": str(meta.get("summary") or meta.get("Summary") or "").strip(),
                    "user_facing": user_facing,
                    "request_feedback": bool(meta.get("requestFeedback", meta.get("RequestFeedback", False))),
                }
            )
        out.sort(key=lambda a: (a["updated_at"], a["mtime_ns"], a["name"]), reverse=True)
        return out

    def artifact_version_snapshot(self, conversation_id: str) -> Dict[str, str]:
        """Return `{artifact_name: version_key}` for currently existing user-facing artifacts."""
        return {
            a["name"]: a["version_key"]
            for a in self.list_conversation_artifacts(conversation_id, user_facing_only=True)
        }

    def get_conversation_usage(
        self,
        conversation_id: str,
        model_context_windows: Optional[Dict[str, int]] = None,
    ) -> Dict[str, Any]:
        """
        Inspect a conversation's `transcript.jsonl` to compute live ContextWindow
        occupancy and cumulative TokenUsage metrics without consuming any tokens.
        """
        compact, _ = self.transcript_paths(conversation_id)
        empty: Dict[str, Any] = {
            "has_transcript": compact.exists(),
            "has_usage": False,
            "model": "",
            "models_used": [],
            "planner_calls": 0,
            "compaction_count": 0,
            "last_step_index": -1,
            "last_step_at": "",
            "just_compacted": False,
            "context_prompt_tokens": 0,
            "context_output_tokens": 0,
            "context_used_tokens": 0,
            "context_limit_tokens": None,
            "context_remaining_tokens": None,
            "context_usage_pct": None,
            "pre_compaction_tokens": 0,
            "last_input_tokens": 0,
            "last_cache_read_tokens": 0,
            "last_cache_creation_tokens": 0,
            "last_output_tokens": 0,
            "total_input_tokens": 0,
            "total_cache_read_tokens": 0,
            "total_cache_creation_tokens": 0,
            "total_prompt_tokens": 0,
            "total_output_tokens": 0,
            "total_tokens": 0,
            "cache_hit_rate_pct": None,
            "window_calls": 0,
            "window_input_tokens": 0,
            "window_cache_read_tokens": 0,
            "window_cache_creation_tokens": 0,
            "window_output_tokens": 0,
        }
        if not compact.exists():
            return empty

        # Fast line scan: skip bulky tool-output lines that contain neither token fields nor CHECKPOINT.
        ordered_records: Dict[Tuple[str, int], Dict[str, Any]] = {}
        anon_seq = 0
        try:
            with compact.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if (
                        '"input_tokens"' not in line
                        and '"output_tokens"' not in line
                        and '"cache_read_tokens"' not in line
                        and '"cache_creation_tokens"' not in line
                        and '"CHECKPOINT"' not in line
                    ):
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    has_tok = any(
                        k in obj
                        for k in ("input_tokens", "cache_read_tokens", "cache_creation_tokens", "output_tokens")
                    )
                    is_ckpt = obj.get("type") == "CHECKPOINT"
                    if not (has_tok or is_ckpt):
                        continue
                    step_idx = _safe_int(obj.get("step_index"), -1)
                    if step_idx >= 0:
                        ordered_records[("step", step_idx)] = obj
                    else:
                        ordered_records[("anon", anon_seq)] = obj
                        anon_seq += 1
        except OSError:
            return empty

        if not ordered_records:
            return empty

        models_used: List[str] = []
        last_model = ""
        planner_calls = 0
        compaction_count = 0
        last_step_index = -1
        last_step_at = ""
        just_compacted = False
        pre_compaction_tokens = 0
        checkpoint_output_tokens = 0

        last_planner_prompt = 0
        last_planner_out = 0
        last_in = 0
        last_cr = 0
        last_cc = 0
        last_out = 0

        tot_in = 0
        tot_cr = 0
        tot_cc = 0
        tot_out = 0

        win_calls = 0
        win_in = 0
        win_cr = 0
        win_cc = 0
        win_out = 0
        has_usage = False

        for obj in ordered_records.values():
            rec_type = str(obj.get("type") or "")
            m = str(obj.get("model") or "").strip()
            if m:
                last_model = m
                if m not in models_used:
                    models_used.append(m)

            in_tok = max(0, _safe_int(obj.get("input_tokens"), 0))
            cr_tok = max(0, _safe_int(obj.get("cache_read_tokens"), 0))
            cc_tok = max(0, _safe_int(obj.get("cache_creation_tokens"), 0))
            out_tok = max(0, _safe_int(obj.get("output_tokens"), 0))
            has_tok = any(
                k in obj
                for k in ("input_tokens", "cache_read_tokens", "cache_creation_tokens", "output_tokens")
            )
            if has_tok:
                has_usage = True
                tot_in += in_tok
                tot_cr += cr_tok
                tot_cc += cc_tok
                tot_out += out_tok

            si = _safe_int(obj.get("step_index"), -1)
            if si >= 0:
                last_step_index = si
            cat = str(obj.get("created_at") or "")
            if cat:
                last_step_at = cat

            if rec_type == "CHECKPOINT":
                compaction_count += 1
                just_compacted = True
                pre_compaction_tokens = in_tok + cr_tok + cc_tok
                checkpoint_output_tokens = out_tok
                win_calls = 0
                win_in = 0
                win_cr = 0
                win_cc = 0
                win_out = 0
                if has_tok:
                    last_in, last_cr, last_cc, last_out = in_tok, cr_tok, cc_tok, out_tok
            elif has_tok:
                planner_calls += 1
                just_compacted = False
                last_planner_prompt = in_tok + cr_tok + cc_tok
                last_planner_out = out_tok
                last_in, last_cr, last_cc, last_out = in_tok, cr_tok, cc_tok, out_tok
                win_calls += 1
                win_in += in_tok
                win_cr += cr_tok
                win_cc += cc_tok
                win_out += out_tok

        if just_compacted:
            ctx_prompt = 0
            ctx_out = checkpoint_output_tokens
            ctx_used = checkpoint_output_tokens
        else:
            ctx_prompt = last_planner_prompt
            ctx_out = last_planner_out
            ctx_used = ctx_prompt + ctx_out

        ctx_limit = resolve_model_context_window(last_model, overrides=model_context_windows)
        ctx_pct: Optional[float] = None
        ctx_rem: Optional[int] = None
        if ctx_limit and ctx_limit > 0 and has_usage:
            ctx_pct = round(ctx_used / ctx_limit * 100.0, 1)
            ctx_rem = max(0, ctx_limit - ctx_used)

        tot_prompt = tot_in + tot_cr + tot_cc
        tot_all = tot_prompt + tot_out
        cache_rate = round(tot_cr / tot_prompt * 100.0, 1) if tot_prompt > 0 else None

        return {
            "has_transcript": True,
            "has_usage": has_usage,
            "model": last_model,
            "models_used": models_used,
            "planner_calls": planner_calls,
            "compaction_count": compaction_count,
            "last_step_index": last_step_index,
            "last_step_at": last_step_at,
            "just_compacted": just_compacted,
            "context_prompt_tokens": ctx_prompt,
            "context_output_tokens": ctx_out,
            "context_used_tokens": ctx_used,
            "context_limit_tokens": ctx_limit,
            "context_remaining_tokens": ctx_rem,
            "context_usage_pct": ctx_pct,
            "pre_compaction_tokens": pre_compaction_tokens,
            "last_input_tokens": last_in,
            "last_cache_read_tokens": last_cr,
            "last_cache_creation_tokens": last_cc,
            "last_output_tokens": last_out,
            "total_input_tokens": tot_in,
            "total_cache_read_tokens": tot_cr,
            "total_cache_creation_tokens": tot_cc,
            "total_prompt_tokens": tot_prompt,
            "total_output_tokens": tot_out,
            "total_tokens": tot_all,
            "cache_hit_rate_pct": cache_rate,
            "window_calls": win_calls,
            "window_input_tokens": win_in,
            "window_cache_read_tokens": win_cr,
            "window_cache_creation_tokens": win_cc,
            "window_output_tokens": win_out,
        }


def conv_display_title(conv: Dict[str, Any]) -> str:
    ann = conv.get("annotations") or {}
    st = conv.get("state") or {}
    title = str(ann.get("title") or st.get("summary") or "").strip()
    return title or "(无标题会话)"


def conv_run_state(conv: Dict[str, Any]) -> str:
    return str((conv.get("state") or {}).get("runState") or "RUN_STATE_IDLE")
