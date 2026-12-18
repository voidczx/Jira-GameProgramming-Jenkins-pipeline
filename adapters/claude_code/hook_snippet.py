#!/usr/bin/env python3
"""Idempotent Claude Code PreToolUse hook installer/uninstaller for ra-task-pipeline.

Safely merges or removes the `coord_hook.py` PreToolUse entry inside
`~/.claude/settings.json` without clobbering any existing user settings or hooks.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Dict, List

HOOK_MARKER = "coord_hook.py"
CLAUDE_MATCHER = "Bash|Edit|MultiEdit|Write|NotebookEdit|mcp__ue-mcp__.*"


def build_claude_hook_entry(python_exe: str, coord_hook_path: Path) -> Dict[str, Any]:
    cmd = f'"{python_exe}" "{coord_hook_path.resolve()}"'
    return {
        "matcher": CLAUDE_MATCHER,
        "hooks": [
            {
                "type": "command",
                "command": cmd,
                "timeout": 5,
            }
        ],
    }


def _is_our_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    for h in entry.get("hooks") or []:
        if isinstance(h, dict) and HOOK_MARKER in str(h.get("command") or ""):
            return True
    return False


def _load_settings(settings_path: Path) -> Dict[str, Any]:
    if not settings_path.is_file():
        return {}
    raw = settings_path.read_text(encoding="utf-8-sig").strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {settings_path}")
    return parsed


def _save_settings_atomic(settings_path: Path, data: Dict[str, Any]) -> None:
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    if settings_path.is_file():
        bak = settings_path.with_suffix(".json.ra-pipeline.bak")
        if not bak.exists():
            shutil.copy2(settings_path, bak)
    tmp = settings_path.with_name(f".{settings_path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, settings_path)


def install_claude_hook(
    settings_path: Path,
    python_exe: str,
    coord_hook_path: Path,
) -> Dict[str, Any]:
    data = _load_settings(settings_path)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"Invalid `hooks` field in {settings_path}; expected object.")
    pre_list: List[Any] = list(hooks.get("PreToolUse") or [])
    new_entry = build_claude_hook_entry(python_exe, coord_hook_path)

    replaced = False
    out_list: List[Any] = []
    for item in pre_list:
        if _is_our_entry(item):
            if not replaced:
                out_list.append(new_entry)
                replaced = True
        else:
            out_list.append(item)
    if not replaced:
        out_list.append(new_entry)

    hooks["PreToolUse"] = out_list
    _save_settings_atomic(settings_path, data)
    return {
        "ok": True,
        "action": "updated" if replaced else "installed",
        "settings_path": str(settings_path),
        "command": new_entry["hooks"][0]["command"],
    }


def uninstall_claude_hook(settings_path: Path) -> Dict[str, Any]:
    if not settings_path.is_file():
        return {"ok": True, "action": "noop", "settings_path": str(settings_path)}
    data = _load_settings(settings_path)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict) or "PreToolUse" not in hooks:
        return {"ok": True, "action": "noop", "settings_path": str(settings_path)}

    pre_list = list(hooks.get("PreToolUse") or [])
    filtered = [item for item in pre_list if not _is_our_entry(item)]
    removed = len(pre_list) - len(filtered)
    if removed == 0:
        return {"ok": True, "action": "noop", "settings_path": str(settings_path)}

    if filtered:
        hooks["PreToolUse"] = filtered
    else:
        hooks.pop("PreToolUse", None)
    if not hooks:
        data.pop("hooks", None)
    _save_settings_atomic(settings_path, data)
    return {
        "ok": True,
        "action": "removed",
        "removed_count": removed,
        "settings_path": str(settings_path),
    }


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("install", "uninstall"):
        print("Usage: hook_snippet.py install <settings.json> <coord_hook.py> | uninstall <settings.json>", file=sys.stderr)
        raise SystemExit(2)
    if sys.argv[1] == "install":
        res = install_claude_hook(Path(sys.argv[2]), sys.executable, Path(sys.argv[3]))
    else:
        res = uninstall_claude_hook(Path(sys.argv[2]))
    print(json.dumps(res, ensure_ascii=False, indent=2))
