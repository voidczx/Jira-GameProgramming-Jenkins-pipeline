#!/usr/bin/env python3
"""Local Agent Session Bridge for ra-task-pipeline Coordinator (USER / AGENT OWNED).

This file is scaffolded once by `install.py` and NEVER overwritten on updates.
The Coordinator daemon & CLIs communicate with this script over stdin/stdout JSON
so ANY AI Agent (Codex, Claude Code, Trae, Cursor, OpenCode, or custom tooling)
can implement whichever session-control intents its runtime supports — without
modifying core coordinator code.

Read `AGENT_BRIDGE_CONTRACT.md` in this directory for the full intent descriptions,
JSON schemas, safety rules, and self-test commands:
  py -3 scripts/ra_coord.py bridge-status
  py -3 scripts/ra_coord.py bridge-test --conv-id <your-session-id>

How to enable an intent:
  1. Implement the corresponding `handle_<action>(req)` function below using your
     Agent's own CLI, local session files, or API.
  2. Flip its flag in `CAPABILITIES` from `False` to `True`.
  3. Run `bridge-status` / `bridge-test` to verify. The running coordinator daemon
     automatically reloads capabilities when this file's mtime changes.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Dict

# Set your Agent identifier (e.g. "codex", "claude", "trae", "cursor") once customized.
AGENT_NAME = "unconfigured"

# Set True ONLY if `send_message` can safely steer an actively running session
# without forking or corrupting an interactive terminal session.
LIVE_STEER = False

# Flip each capability to True after implementing its handler below.
CAPABILITIES: Dict[str, bool] = {
    "inspect_session": False,
    "list_sessions": False,
    "send_message": False,
    "create_session": False,
    "archive_session": False,
    "read_transcript_delta": False,
}


def _not_implemented(action: str) -> Dict[str, Any]:
    return {
        "ok": False,
        "supported": False,
        "error": f"Intent '{action}' is not yet implemented in local agent_bridge.py",
    }


def handle_describe(_req: Dict[str, Any]) -> Dict[str, Any]:
    """Intent: Report which session-control intents this local bridge implements."""
    enabled = [k for k, v in CAPABILITIES.items() if v]
    notes = (
        f"Enabled intents: {', '.join(enabled)}"
        if enabled
        else "Template scaffold only; ask your AI Agent to implement supported intents per AGENT_BRIDGE_CONTRACT.md."
    )
    return {
        "ok": True,
        "agent": AGENT_NAME,
        "live_steer": LIVE_STEER,
        "capabilities": dict(CAPABILITIES),
        "notes": notes,
    }


def handle_inspect_session(req: Dict[str, Any]) -> Dict[str, Any]:
    """Intent: Inspect a single session's live execution state.

    Input:  {"action": "inspect_session", "conv_id": "<id>", "cwd": "<project_root>"}
    Output: {
      "ok": true, "supported": true, "conv_id": "<id>",
      "run_state": "RUNNING" | "IDLE" | "WAITING_APPROVAL" | "ARCHIVED" | "UNKNOWN",
      "archived": false, "title": "...", "step_count": 0,
      "waiting": {"key": "...", "kind": "..."} | null
    }
    """
    return _not_implemented("inspect_session")


def handle_list_sessions(req: Dict[str, Any]) -> Dict[str, Any]:
    """Intent: List recent active/waiting sessions in this workspace (optional).

    Input:  {"action": "list_sessions", "cwd": "<project_root>", "include_archived": false, "limit": 50}
    Output: {
      "ok": true, "supported": true,
      "sessions": [{"conv_id": "...", "title": "...", "run_state": "...", "archived": false, "step_count": 0, "waiting": null}]
    }
    """
    return _not_implemented("list_sessions")


def handle_send_message(req: Dict[str, Any]) -> Dict[str, Any]:
    """Intent: Deliver a coordinator wakeup / nudge / directive message into an existing session.

    Safety: If `LIVE_STEER` is False, verify the target session is NOT actively running
    an interactive TUI that could fork or race; return ok=false with a clear error when busy.

    Input:  {"action": "send_message", "conv_id": "<id>", "text": "<prompt>", "steer": true, "cwd": "<project_root>"}
    Output: {"ok": true, "supported": true, "delivered": true, "detail": ""}
    """
    return _not_implemented("send_message")


def handle_create_session(req: Dict[str, Any]) -> Dict[str, Any]:
    """Intent: Launch a new Agent session (e.g., lazy-wake singleton fallback Manager Agent).

    Safety: Never bypass user-configured sandbox/approval policies unless explicitly authorized.

    Input:  {"action": "create_session", "cwd": "<project_root>", "title": "...", "model": "pro", "prompt_text": "...", "tags": [...]}
    Output: {"ok": true, "supported": true, "conv_id": "<new_session_id>"}
    """
    return _not_implemented("create_session")


def handle_archive_session(req: Dict[str, Any]) -> Dict[str, Any]:
    """Intent: Non-destructively archive or close a finished/retired session once idle.

    Safety: Never permanently delete conversation history unless archiving is literally unavailable.

    Input:  {"action": "archive_session", "conv_id": "<id>", "reason": "...", "cwd": "<project_root>"}
    Output: {"ok": true, "supported": true}
    """
    return _not_implemented("archive_session")


def handle_read_transcript_delta(req: Dict[str, Any]) -> Dict[str, Any]:
    """Intent: Incrementally read new session log events starting from byte offset `offset`.

    If `offset < 0` (or `seek_end` is true), return current EOF byte offset without events
    so mid-session registration ignores historical pre-pipeline logs.

    Input:  {"action": "read_transcript_delta", "conv_id": "<id>", "offset": 0, "seek_end": false, "cwd": "<project_root>"}
    Output (Style A - recommended normalized events):
      {
        "ok": true, "supported": true, "new_offset": 12345,
        "events": [
          {"role": "assistant|tool_call|tool_result|system", "tool_name": "", "command": "", "target_path": "", "text": "", "step_index": 1, "ts": 0.0, "is_compaction": false, "had_tools": false}
        ]
      }
    Output (Style B - local transcript file path shortcut):
      {"ok": true, "supported": true, "transcript_path": "C:/path/to/session.jsonl"}
    """
    return _not_implemented("read_transcript_delta")


HANDLERS = {
    "describe": handle_describe,
    "inspect_session": handle_inspect_session,
    "list_sessions": handle_list_sessions,
    "send_message": handle_send_message,
    "create_session": handle_create_session,
    "archive_session": handle_archive_session,
    "read_transcript_delta": handle_read_transcript_delta,
}


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    raw = sys.stdin.read().strip()
    if not raw:
        print(json.dumps({"ok": False, "error": "Empty JSON request on stdin"}, ensure_ascii=False))
        return 1
    try:
        req = json.loads(raw)
        if not isinstance(req, dict):
            raise ValueError("Request root must be a JSON object")
    except Exception as ex:
        print(json.dumps({"ok": False, "error": f"Invalid JSON request: {ex}"}, ensure_ascii=False))
        return 1

    action = str(req.get("action") or "").strip()
    fn = HANDLERS.get(action)
    if fn is None:
        print(json.dumps({"ok": False, "supported": False, "error": f"Unknown action: {action!r}"}, ensure_ascii=False))
        return 0

    try:
        res = fn(req)
    except Exception as ex:
        print(json.dumps({"ok": False, "supported": bool(CAPABILITIES.get(action, False)), "error": str(ex)}, ensure_ascii=False))
        return 1

    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
