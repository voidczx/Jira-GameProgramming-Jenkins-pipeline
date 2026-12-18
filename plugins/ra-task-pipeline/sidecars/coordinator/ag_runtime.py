#!/usr/bin/env python3
"""Antigravity LS/ConversationService client, transcript tailer, and Editor probe for Coordinator Sidecar."""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent.parent
FEISHU_NOTIFY_PY = PLUGIN_ROOT / "scripts" / "feishu_notify.py"

# Patterns indicating a worker accidentally dropped to IDLE after prose saying "wait N seconds"
MISSED_SCHEDULE_RE = re.compile(
    r"(等待|稍后|秒后|分钟后|后再查|后再检查|定时唤醒|继续检查|等待结果|sleep|wait\s+\d|run_js_scenario|wait_ready|查看执行结果)",
    re.IGNORECASE,
)

CODE_WRITE_TOOL_NAMES = (
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
)

# Background task / schedule timer lifecycle patterns in transcript.jsonl
BG_TASK_START_RE = re.compile(r"background task with task id:\s*([^\s\r\n]+)", re.IGNORECASE)
BG_TIMER_DUR_RE = re.compile(r"Timer:\s*(\d+)\s*([smh])", re.IGNORECASE)
BG_TASK_LOG_RE = re.compile(r"Task logs are available at:\s*(?:file:///)?([^\s\r\n]+)", re.IGNORECASE)
BG_TASK_DESC_RE = re.compile(r"Task Description:\s*(.+)", re.IGNORECASE)
BG_TASK_DONE_SENDER_RE = re.compile(r"sender=([^\s\r\n]+/task-\d+)", re.IGNORECASE)
BG_TASK_DONE_TEXT_RE = re.compile(r'Task id\s+"([^"]+/task-\d+)"\s+finished', re.IGNORECASE)
BG_TASKS_RESET_RE = re.compile(r"All your subagents and background tasks have been stopped", re.IGNORECASE)

# Patterns indicating forbidden offline .uasset/.umap binary hex decoding
OFFLINE_UASSET_PARSE_RE = re.compile(
    r"open\([^)]*\.(?:uasset|umap)[^)]*['\"]rb['\"]"
    r"|(\.uasset|\.umap).{0,160}(struct\.unpack|['\"]rb['\"]|read_bytes|ReadAllBytes|from_bytes|hexdump|decode_uasset)"
    r"|(struct\.unpack|ReadAllBytes|read_bytes|hexdump|decode_uasset).{0,160}(\.uasset|\.umap)"
    r"|decode_uasset\.py",
    re.IGNORECASE | re.DOTALL,
)


_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class AntigravityError(RuntimeError):
    pass


def default_app_data_dir() -> Path:
    env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".gemini" / "antigravity"


def _parse_iso_timestamp(raw: Any) -> Optional[float]:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def _is_scratch_or_internal_path(raw_path: str) -> bool:
    norm = str(raw_path or "").strip().strip('"').strip("'").replace("\\", "/").lower()
    if not norm:
        return True
    if "/.system_generated/" in norm:
        return True
    if "/brain/" in norm and "/scratch/" in norm:
        return True
    return False


def extract_waiting_key(summary: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Return (waiting_key, kind) if trajectory summary has an active waitingStep."""
    waiting_steps = summary.get("waitingSteps") or []
    if not waiting_steps:
        return None
    entry = waiting_steps[0] or {}
    step = entry.get("step") if isinstance(entry.get("step"), dict) else entry
    if not isinstance(step, dict):
        return None
    meta = step.get("metadata") or {}
    step_info = meta.get("sourceTrajectoryStepInfo") or {}
    traj_id = str(step_info.get("trajectoryId") or summary.get("trajectoryId") or "")
    step_idx = str(step_info.get("stepIndex", -1))
    req = step.get("requestedInteraction") or {}
    kind = "unknown"
    for k, v in req.items():
        if v is not None:
            kind = str(k)
            break
    if kind == "unknown" and isinstance(step.get("askQuestion"), dict):
        kind = "askQuestion"
    return f"{traj_id}:{step_idx}:{kind}", kind


class AntigravityRuntime:
    def __init__(self, app_data_dir: Optional[Path] = None, timeout: int = 15):
        self.app_data_dir = app_data_dir or default_app_data_dir()
        self.timeout = timeout

    def has_ls_env(self) -> bool:
        return bool(
            os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
            and os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        )

    def _post_rpc(self, service: str, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not (addr and csrf):
            raise AntigravityError("Missing ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN")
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
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:300]
            raise AntigravityError(f"{service}/{method} HTTP {e.code}: {detail}") from None
        except urllib.error.URLError as e:
            raise AntigravityError(f"{service}/{method} network error: {e.reason}") from None

    def get_conversation(self, conv_id: str) -> Dict[str, Any]:
        res = self._post_rpc("product.v1.ConversationService", "GetConversation", {"conversationId": conv_id})
        return dict(res.get("conversation") or res)

    def list_conversations(
        self,
        *,
        project_id: str = "",
        page_size: int = 50,
        include_archived: bool = False,
    ) -> List[Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "pageSize": max(1, min(100, int(page_size))),
            "includeArchived": bool(include_archived),
        }
        if project_id:
            payload["projectId"] = project_id
        res = self._post_rpc("product.v1.ConversationService", "ListConversations", payload)
        return list(res.get("conversations") or [])

    def create_conversation(
        self,
        *,
        project_id: str = "",
        title: str = "",
        model: str = "pro",
        tags: Optional[List[str]] = None,
        prompt_text: str = "",
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        if project_id:
            payload["projectId"] = project_id
        if title:
            payload["title"] = title
        if model:
            payload["model"] = model
        if tags:
            payload["tags"] = tags
        if prompt_text:
            payload["prompt"] = [{"text": prompt_text}]
        res = self._post_rpc("product.v1.ConversationService", "CreateConversation", payload)
        conv = res.get("conversation") or {}
        if not conv.get("id"):
            raise AntigravityError(f"CreateConversation returned no id: {res}")
        return dict(conv)

    def update_conversation(
        self,
        conv_id: str,
        *,
        title: Optional[str] = None,
        archived: Optional[bool] = None,
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        ann: Dict[str, Any] = {}
        if title is not None:
            ann["title"] = title
        if archived is not None:
            ann["archived"] = bool(archived)
        if tags is not None:
            ann["tags"] = tags
        res = self._post_rpc(
            "product.v1.ConversationService",
            "UpdateConversation",
            {"conversationId": conv_id, "annotations": ann},
        )
        return dict(res.get("conversation") or res)

    def get_all_trajectories(self) -> Dict[str, Any]:
        res = self._post_rpc("exa.language_server_pb.LanguageServerService", "GetAllCascadeTrajectories", {})
        return dict(res.get("trajectorySummaries") or {})

    def send_message(self, conv_id: str, text: str, *, steer: bool = True) -> Dict[str, Any]:
        """Deliver a message via SendUserCascadeMessage.

        Defaults to steer=True (MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION) so that:
          - If target is IDLE, it wakes immediately;
          - If target is RUNNING, it is injected at the very next invocation instead
            of piling up unread in UI 'Queued Messages'.
        """
        strategy = (
            "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION"
            if steer
            else "MESSAGE_DELIVERY_STRATEGY_WHEN_IDLE"
        )
        try:
            return self._post_rpc(
                "exa.language_server_pb.LanguageServerService",
                "SendUserCascadeMessage",
                {
                    "cascadeId": conv_id,
                    "items": [{"text": text}],
                    "deliveryStrategy": strategy,
                },
            )
        except AntigravityError:
            exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
            if not exe:
                raise
            r = subprocess.run(
                [exe, "agentapi", "send-message", "--as-user", conv_id, text],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=_CREATE_NO_WINDOW,
            )
            if r.returncode != 0:
                raise AntigravityError(f"agentapi send-message failed (rc={r.returncode}): {(r.stderr or r.stdout)[:300]}")
            return {"ok": True, "via": "agentapi"}

    # ---- Incremental Transcript Inspection ----

    def transcript_path(self, conv_id: str) -> Path:
        return self.app_data_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"

    def scan_transcript_delta(self, conv_id: str, offset: int) -> Dict[str, Any]:
        """Read only newly appended lines from transcript.jsonl starting at byte offset."""
        p = self.transcript_path(conv_id)
        result: Dict[str, Any] = {
            "exists": False,
            "new_offset": offset,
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
        if not p.is_file():
            return result
        result["exists"] = True
        try:
            size = p.stat().st_size
            start = max(0, int(offset))
            if start > size:
                start = 0
            with p.open("rb") as fh:
                fh.seek(start)
                raw = fh.read()
        except OSError:
            return result

        if not raw:
            return result

        last_nl = raw.rfind(b"\n")
        if last_nl < 0:
            return result
        chunk = raw[: last_nl + 1]
        result["new_offset"] = start + len(chunk)

        for raw_line in chunk.decode("utf-8", errors="replace").splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                obj = json.loads(raw_line)
            except ValueError:
                continue
            try:
                si = int(obj.get("step_index", -1))
            except (TypeError, ValueError):
                si = -1
            if si > result["max_step_index"]:
                result["max_step_index"] = si

            typ = str(obj.get("type") or "")
            content = str(obj.get("content") or "")
            if typ == "CHECKPOINT":
                if "compaction" in content.lower():
                    result["new_compactions"] += 1
                    parsed_ts = _parse_iso_timestamp(obj.get("created_at") or obj.get("timestamp"))
                    result["compaction_events"].append({"step_index": si, "ts": parsed_ts})
            elif typ == "GENERIC":
                m_start = BG_TASK_START_RE.search(content)
                if m_start:
                    tid = m_start.group(1).strip().rstrip(".,;)")
                    expected_sec = 300
                    kind = "command"
                    m_dur = BG_TIMER_DUR_RE.search(content)
                    m_desc = BG_TASK_DESC_RE.search(content)
                    desc_line = m_desc.group(1).strip() if m_desc else ""
                    if m_dur:
                        kind = "timer"
                        val = int(m_dur.group(1))
                        unit = m_dur.group(2).lower()
                        expected_sec = val * (3600 if unit == "h" else 60 if unit == "m" else 1)
                    elif "jenkins_watch.py" in desc_line.lower():
                        kind = "jenkins_watch"
                        expected_sec = 5400
                    m_log = BG_TASK_LOG_RE.search(content)
                    log_path = m_log.group(1).strip() if m_log else ""
                    if not log_path and "/task-" in tid:
                        task_name = tid.rsplit("/", 1)[-1]
                        log_path = str(self.app_data_dir / "brain" / conv_id / ".system_generated" / "tasks" / f"{task_name}.log")
                    result["bg_tasks_started"].append(
                        {
                            "task_id": tid,
                            "kind": kind,
                            "expected_sec": expected_sec,
                            "is_timer": (kind == "timer"),
                            "started_step": si,
                            "log_path": log_path,
                            "desc": desc_line[:160],
                        }
                    )
            elif typ == "SYSTEM_MESSAGE":
                if BG_TASKS_RESET_RE.search(content):
                    result["bg_tasks_cleared"] = True
                for rx in (BG_TASK_DONE_SENDER_RE, BG_TASK_DONE_TEXT_RE):
                    for m_done in rx.finditer(content):
                        tid = m_done.group(1).strip()
                        if tid not in result["bg_tasks_finished"]:
                            result["bg_tasks_finished"].append(tid)
            elif typ == "PLANNER_RESPONSE":
                tcs = obj.get("tool_calls") or []
                result["last_planner_had_tools"] = bool(tcs)
                result["last_planner_content"] = content[:500]
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "")
                    args = tc.get("args") or tc.get("arguments") or {}
                    if not isinstance(args, dict):
                        args = {}
                    if tname == "run_command":
                        cmd_line = str(args.get("CommandLine") or "")
                        if OFFLINE_UASSET_PARSE_RE.search(cmd_line):
                            result["offline_uasset_hits"].append(cmd_line[:220])
                    elif tname in CODE_WRITE_TOOL_NAMES:
                        raw_p = str(
                            args.get("Path")
                            or args.get("path")
                            or args.get("TargetFile")
                            or args.get("target_file")
                            or ""
                        ).strip()
                        if raw_p and not _is_scratch_or_internal_path(raw_p):
                            result["project_write_count"] += 1
                            if si > result["last_project_write_step"]:
                                result["last_project_write_step"] = si

        if result["last_planner_had_tools"] is False and result["last_planner_content"]:
            if MISSED_SCHEDULE_RE.search(result["last_planner_content"]):
                result["looks_like_missed_schedule"] = True
        return result


def probe_zero_editor_environment(project_root: str = r"C:\Zero", timeout: int = 12) -> Optional[Dict[str, Any]]:
    """Invoke Zero's official Get-ProjectRAEditorEnvironment.ps1 read-only probe."""
    script = Path(project_root) / "Tools" / "Scripts" / "Get-ProjectRAEditorEnvironment.ps1"
    if not script.is_file():
        return None
    try:
        r = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                "-ProjectRoot",
                str(project_root),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
        raw = (r.stdout or "").strip()
        if not raw:
            return None
        s = raw.find("{")
        e = raw.rfind("}")
        if s >= 0 and e > s:
            return json.loads(raw[s : e + 1])
    except Exception:
        return None
    return None


def terminate_agent_editor(pid: int, expected_cmdline: str = "", timeout: int = 15) -> Dict[str, Any]:
    """Safely terminate an Agent-owned UnrealEditor PID after verifying process identity."""
    pid_int = int(pid)
    ps_script = (
        f"$p = Get-CimInstance Win32_Process -Filter \"ProcessId = {pid_int}\" -ErrorAction SilentlyContinue; "
        "if (-not $p) { Write-Output '{\"status\":\"already_gone\"}'; exit 0 }; "
        "$out = @{ status = 'found'; name = [string]$p.Name; cmd = [string]$p.CommandLine }; "
        "$name = [string]$p.Name; $cmd = [string]$p.CommandLine; "
        "if ($name -notmatch '^UnrealEditor' -or ($cmd -and $cmd -notmatch 'Zero\\.uproject')) { "
        "  Write-Output (@{ status = 'mismatch'; name = $name; cmd = $cmd } | ConvertTo-Json -Compress); exit 0 "
        "}; "
        f"Stop-Process -Id {pid_int} -Force -ErrorAction Stop; "
        "Write-Output '{\"status\":\"terminated\"}'"
    )
    try:
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
        raw = (r.stdout or "").strip()
        parsed: Dict[str, Any] = {}
        if raw:
            s = raw.find("{")
            e = raw.rfind("}")
            if s >= 0 and e > s:
                parsed = json.loads(raw[s : e + 1])
        status = str(parsed.get("status") or "")
        if status in ("terminated", "already_gone"):
            return {"ok": True, "pid": pid_int, "status": status}
        if status == "mismatch":
            return {
                "ok": False,
                "pid": pid_int,
                "status": "mismatch",
                "error": f"Refused PID {pid_int}: live process ({parsed.get('name')}) is not Zero UnrealEditor",
            }
        return {
            "ok": False,
            "pid": pid_int,
            "status": "error",
            "error": (r.stderr or raw or f"rc={r.returncode}").strip()[:300],
        }
    except Exception as ex:
        return {"ok": False, "pid": pid_int, "status": "error", "error": str(ex)}


def cleanup_idle_agent_editors(
    store: Any,
    *,
    owner_task_id: str = "",
    reason: str = "",
    kill_fn: Any = terminate_agent_editor,
) -> Dict[str, Any]:
    """Close eligible idle agent_rhi_pool / agent_headless Editors when no task needs them."""
    check = store.list_reapable_agent_editors(owner_task_id=owner_task_id)
    eligible = list(check.get("eligible") or [])
    if not eligible:
        return {
            "closed_pids": [],
            "errors": [],
            "reason": str(check.get("reason") or ""),
            "blocking_tasks": list(check.get("blocking_tasks") or []),
        }

    closed_pids: List[int] = []
    errors: List[Dict[str, Any]] = []
    for ed in eligible:
        pid = int(ed["pid"])
        if str(ed.get("origin") or "") not in ("agent_rhi_pool", "agent_headless"):
            continue
        if not (
            str(ed.get("launched_by_task_id") or "").strip()
            or str(ed.get("launched_by_conv_id") or "").strip()
        ):
            continue
        res = kill_fn(pid, str(ed.get("command_line") or ""))
        if res.get("ok"):
            store.mark_editor_closed(pid, task_id=owner_task_id, reason=reason or str(check.get("reason") or ""))
            closed_pids.append(pid)
        else:
            errors.append(res)
    return {
        "closed_pids": closed_pids,
        "errors": errors,
        "reason": str(check.get("reason") or ""),
        "blocking_tasks": [],
    }


BRAIN_CONV_ID_RE = re.compile(
    r"[/\\]brain[/\\]([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})[/\\]",
    re.IGNORECASE,
)

UNREAL_CMD_EXE_RE = re.compile(r"UnrealEditor[^\s\"']*-Cmd\.exe", re.IGNORECASE)
UNREAL_RUN_FLAG_RE = re.compile(r"(?:^|\s)-run=", re.IGNORECASE)
JIRA_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")


def is_unreal_cmd_process(proc: Dict[str, Any]) -> bool:
    """Return True when a probe process record represents an UnrealEditor*-Cmd.exe or -run= commandlet."""
    if str(proc.get("mode") or "").strip().lower() == "commandlet":
        return True
    name = str(proc.get("name") or "")
    cmd = str(proc.get("commandLine") or proc.get("command_line") or "")
    if UNREAL_CMD_EXE_RE.search(name) or UNREAL_CMD_EXE_RE.search(cmd):
        return True
    if UNREAL_RUN_FLAG_RE.search(cmd):
        return True
    return False


def normalize_editor_probe(probe: Dict[str, Any]) -> Dict[str, Any]:
    """Reclassify UnrealEditor*-Cmd.exe entries misfiled under sameCheckoutEditors into sameCheckoutCommandlets."""
    norm = dict(probe)
    raw_editors = list(probe.get("sameCheckoutEditors") or [])
    raw_cmdlets = list(probe.get("sameCheckoutCommandlets") or [])
    seen_cmdlet_pids = {int(c["pid"]) for c in raw_cmdlets if c.get("pid")}

    real_editors: List[Dict[str, Any]] = []
    reclassified: List[Dict[str, Any]] = []
    for e in raw_editors:
        if is_unreal_cmd_process(e):
            pid = int(e.get("pid") or 0)
            if pid and pid not in seen_cmdlet_pids:
                seen_cmdlet_pids.add(pid)
                ce = dict(e)
                ce["mode"] = "commandlet"
                raw_cmdlets.append(ce)
                reclassified.append(ce)
        else:
            real_editors.append(e)

    norm["sameCheckoutEditors"] = real_editors
    norm["sameCheckoutCommandlets"] = raw_cmdlets
    norm["matchingEditorCount"] = len(real_editors)
    norm["matchingCommandletCount"] = len(raw_cmdlets)
    if reclassified and str(norm.get("topologyStatus") or "") == "clear":
        pids_str = ", ".join(str(c["pid"]) for c in raw_cmdlets if c.get("pid"))
        norm["topologyStatus"] = "conflict"
        norm["blockReason"] = f"Commandlet/Cmd processes may write shared assets or generated files. Matching PIDs: {pids_str}."
    return norm


def inspect_process_chains(pids: List[int], timeout: int = 12) -> Dict[int, List[Dict[str, Any]]]:
    """Return {pid: [self_info, parent_info, grandparent_info, ...]} via read-only Win32_Process query."""
    clean_pids = sorted({int(p) for p in pids if int(p) > 0})
    if not clean_pids:
        return {}
    pid_csv = ",".join(str(p) for p in clean_pids)
    ps_script = (
        "$all = @{}; "
        "foreach ($p in (Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) { $all[[int]$p.ProcessId] = $p }; "
        f"$targets = @({pid_csv}); "
        "$out = @{}; "
        "foreach ($t in $targets) { "
        "  $chain = @(); $cur = $t; $seen = @{}; "
        "  for ($i = 0; $i -lt 4; $i++) { "
        "    if (-not $all.ContainsKey($cur) -or $seen.ContainsKey($cur)) { break }; "
        "    $seen[$cur] = $true; $p = $all[$cur]; "
        "    $chain += [pscustomobject]@{ pid = [int]$p.ProcessId; ppid = [int]$p.ParentProcessId; name = [string]$p.Name; cmd = [string]$p.CommandLine }; "
        "    $cur = [int]$p.ParentProcessId; "
        "  }; "
        "  $out[[string]$t] = $chain; "
        "}; "
        "$out | ConvertTo-Json -Depth 6"
    )
    try:
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
        raw = (r.stdout or "").strip()
        s = raw.find("{")
        e = raw.rfind("}")
        if s < 0 or e <= s:
            return {}
        parsed = json.loads(raw[s : e + 1])
        out: Dict[int, List[Dict[str, Any]]] = {}
        for k, v in parsed.items():
            try:
                out[int(k)] = list(v) if isinstance(v, list) else ([v] if isinstance(v, dict) else [])
            except (TypeError, ValueError):
                continue
        return out
    except Exception:
        return {}


def _read_transcript_tail_text(path: Path, max_bytes: int = 48 * 1024) -> str:
    if not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        start = max(0, size - max_bytes)
        with path.open("rb") as fh:
            fh.seek(start)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _extract_proc_signatures(cmdline: str, pid: int) -> List[Tuple[str, str]]:
    """Return [(label, regex_pattern), ...] for reliable transcript attribution."""
    sigs: List[Tuple[str, str]] = []
    if pid > 0:
        sigs.append((f"pid:{pid}", rf"(?:pid|processid|process\s+id)[\s:=#\"']+{pid}\b"))
    m_script = re.search(r"-script=(?:\"([^\"]+)\"|([^\s]+))", cmdline, re.IGNORECASE)
    if m_script:
        sp = m_script.group(1) or m_script.group(2) or ""
        if sp:
            name = Path(sp).name
            sigs.append((f"script:{name}", re.escape(name)))
    m_run = re.search(r"-run=([A-Za-z0-9_]+)", cmdline, re.IGNORECASE)
    if m_run:
        run_tok = f"-run={m_run.group(1)}"
        sigs.append((f"commandlet:{run_tok}", re.escape(run_tok)))
    for flag, lbl in (
        (r"-AbsLog=(?:\"([^\"]+)\"|([^\s]+))", "abslog"),
        (r"-log=(?:\"([^\"]+)\"|([^\s]+))", "log"),
        (r"-Report(?:Output|Export)Path=(?:\"([^\"]+)\"|([^\s]+))", "report"),
    ):
        m_val = re.search(flag, cmdline, re.IGNORECASE)
        if m_val:
            vp = (m_val.group(1) or m_val.group(2) or "").strip()
            if vp:
                vname = Path(vp).name
                if len(vname) >= 4 and vname.lower() not in ("agentheadlessunreal.log", "automation.log"):
                    sigs.append((f"{lbl}:{vname}", re.escape(vname)))
    return sigs


def _match_pipeline_task_token(
    cmdline: str,
    tasks: List[Dict[str, Any]],
    active_lease_convs: Dict[str, Dict[str, Any]],
) -> Optional[Tuple[str, str, str]]:
    """Match a Jira key (RA-12345 / RA12345) or task_id slug in cmdline to a non-closed pipeline task."""
    if not cmdline or not tasks:
        return None
    hits: List[Tuple[int, str, str, str]] = []
    for t in tasks:
        cid = str(t.get("conv_id") or "").strip()
        tid = str(t.get("task_id") or "").strip()
        jkey = str(t.get("jira_key") or "").strip().upper()
        if not cid:
            continue
        tokens: List[str] = []
        if tid and len(tid) >= 6:
            tokens.append(tid)
        if jkey and JIRA_KEY_RE.match(jkey):
            tokens.append(jkey)
            compact = jkey.replace("-", "")
            if compact not in tokens:
                tokens.append(compact)
        for tok in tokens:
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(tok)}(?![A-Za-z0-9])", cmdline, re.IGNORECASE):
                priority = 0 if cid in active_lease_convs else 1
                hits.append((priority, cid, tid, tok))
                break
    if not hits:
        return None
    hits.sort(key=lambda x: x[0])
    best_prio = hits[0][0]
    top = [h for h in hits if h[0] == best_prio]
    if len(top) == 1:
        _, cid, tid, tok = top[0]
        return cid, tid, tok
    return None


def inspect_unmanaged_occupants(
    project_root: str = r"C:\Zero",
    *,
    ag: Optional[AntigravityRuntime] = None,
    store: Any = None,
    project_id: str = "",
    target_pid: Optional[int] = None,
    probe_fn: Any = probe_zero_editor_environment,
    chains_fn: Any = inspect_process_chains,
) -> Dict[str, Any]:
    """Attribute unmanaged UE Editors / Commandlets to either a managed pipeline task, external Agent session, or human."""
    ag_rt = ag or AntigravityRuntime()
    raw_probe = probe_fn(project_root) or {}
    probe = normalize_editor_probe(raw_probe)
    board = store.get_board(include_closed=False) if store is not None else {}
    board_tasks = list(board.get("tasks") or [])
    active_leases = list(board.get("active_leases") or [])
    active_lease_by_conv: Dict[str, Dict[str, Any]] = {
        str(l.get("conv_id") or "").strip(): l
        for l in active_leases
        if str(l.get("conv_id") or "").strip()
    }
    managed_task_convs = {
        str(t.get("conv_id") or "").strip(): str(t.get("task_id") or "")
        for t in board_tasks
        if str(t.get("conv_id") or "").strip()
    }
    managed_tasks_by_conv = {
        str(t.get("conv_id") or "").strip(): t
        for t in board_tasks
        if str(t.get("conv_id") or "").strip()
    }
    active_mgr_cid = str(((board.get("manager") or {}).get("active_conv_id") or "")).strip()
    editors_by_pid = {int(e["pid"]): e for e in (board.get("editors") or []) if e.get("pid")}

    # Collect recent non-archived conversations in this project
    all_convs: List[Dict[str, Any]] = []
    if ag_rt.has_ls_env():
        try:
            all_convs = ag_rt.list_conversations(project_id=project_id, page_size=40, include_archived=False)
        except Exception:
            all_convs = []
    conv_by_id: Dict[str, Dict[str, Any]] = {str(c.get("id") or ""): c for c in all_convs if c.get("id")}
    candidate_convs = [
        c
        for c in all_convs
        if str(c.get("id") or "") not in managed_task_convs and str(c.get("id") or "") != active_mgr_cid
    ]

    # Collect recent EXTERNAL_AGENT_OCCUPATION hook events (already carry exact conv_id)
    recent_hook_occupations: List[Dict[str, Any]] = []
    if store is not None:
        for ev in store.recent_events(limit=15, kinds=["EXTERNAL_AGENT_OCCUPATION"]):
            cid = str(ev.get("conv_id") or "").strip()
            cmeta = conv_by_id.get(cid) or {}
            recent_hook_occupations.append(
                {
                    "event_id": ev.get("event_id"),
                    "created_at": ev.get("created_at"),
                    "conv_id": cid,
                    "title": str((cmeta.get("annotations") or {}).get("title") or (cmeta.get("state") or {}).get("summary") or ""),
                    "run_state": str((cmeta.get("state") or {}).get("runState") or ""),
                    "summary": ev.get("summary") or "",
                    "payload": ev.get("payload") or {},
                }
            )

    raw_procs: List[Dict[str, Any]] = []
    for e in list(probe.get("sameCheckoutEditors") or []):
        raw_procs.append({**e, "kind": "editor"})
    for c in list(probe.get("sameCheckoutCommandlets") or []):
        raw_procs.append({**c, "kind": "commandlet"})
    if target_pid is not None:
        raw_procs = [p for p in raw_procs if int(p.get("pid") or 0) == int(target_pid)]

    pids = [int(p["pid"]) for p in raw_procs if p.get("pid")]
    chains = chains_fn(pids) if pids else {}

    # Preload transcript tails: active lease holders FIRST, then other managed pipeline tasks, then recent non-pipeline convs
    ordered_managed_cids = list(active_lease_by_conv.keys()) + [
        cid for cid in managed_task_convs.keys() if cid not in active_lease_by_conv
    ]
    tail_cache: Dict[str, str] = {}
    for cid in ordered_managed_cids:
        if cid:
            tail_cache[cid] = _read_transcript_tail_text(ag_rt.transcript_path(cid))
    for c in candidate_convs[:12]:
        cid = str(c.get("id") or "")
        if cid and cid not in tail_cache:
            tail_cache[cid] = _read_transcript_tail_text(ag_rt.transcript_path(cid))

    attributed: List[Dict[str, Any]] = []
    for proc in raw_procs:
        pid = int(proc.get("pid") or 0)
        cmdline = str(proc.get("commandLine") or "")
        ed_row = editors_by_pid.get(pid) or {}
        origin = str(ed_row.get("origin") or ("commandlet" if proc["kind"] == "commandlet" else ("external_headless" if proc.get("isHeadless") else "user_interactive")))
        chain = chains.get(pid) or []

        # Skip already-managed pipeline editors (still report them as managed_pipeline)
        if origin in ("agent_rhi_pool", "agent_headless") and (
            str(ed_row.get("launched_by_task_id") or "").strip() or str(ed_row.get("launched_by_conv_id") or "").strip()
        ):
            attributed.append(
                {
                    "pid": pid,
                    "kind": proc["kind"],
                    "origin": origin,
                    "owner_type": "managed_pipeline",
                    "matched_task_id": ed_row.get("launched_by_task_id") or "",
                    "matched_conv_id": ed_row.get("launched_by_conv_id") or "",
                    "evidence": "Registered pipeline-managed Editor in coordinator.sqlite",
                    "command_line": cmdline[:300],
                }
            )
            continue

        matched_cid = ""
        evidence = ""

        # 1. Direct brain/<conv_id> match in process or parent command lines
        for item in [{"cmd": cmdline}] + chain:
            m = BRAIN_CONV_ID_RE.search(str(item.get("cmd") or ""))
            if m:
                matched_cid = m.group(1)
                evidence = f"Matched brain/<conv_id> in process/parent command line ({item.get('name') or 'self'})"
                break

        # 2. Pipeline task / Jira key match in process command line (e.g. RA13972-CppTests.log)
        if not matched_cid:
            tok_hit = _match_pipeline_task_token(cmdline, board_tasks, active_lease_by_conv)
            if tok_hit:
                matched_cid, _tid, tok = tok_hit
                evidence = f"Matched active pipeline task token ({tok}) in process command line"

        # 3. Match process signatures against transcript tails (active lease holders -> managed tasks -> non-pipeline convs)
        if not matched_cid:
            sigs = _extract_proc_signatures(cmdline, pid)
            search_cids = ordered_managed_cids + [str(c.get("id") or "") for c in candidate_convs[:12] if c.get("id")]
            for cid in search_cids:
                tail = tail_cache.get(cid) or ""
                if not tail:
                    continue
                for label, pattern in sigs:
                    if re.search(pattern, tail, re.IGNORECASE):
                        matched_cid = cid
                        scope = "pipeline task" if cid in managed_task_convs else "conversation"
                        evidence = f"Matched process signature ({label}) in {scope} transcript tail"
                        break
                if matched_cid:
                    break

        # 4. Active exclusive lease holder match for Antigravity-spawned or headless/commandlet processes
        if not matched_cid and active_leases:
            parent_names_low = [str(x.get("name") or "").lower() for x in chain[1:]]
            spawned_by_ag = any(("antigravity" in n or "language_server" in n) for n in parent_names_low)
            looks_agent_proc = bool(
                spawned_by_ag
                or proc.get("isHeadless")
                or proc["kind"] == "commandlet"
                or "-unattended" in cmdline.lower()
            )
            if looks_agent_proc:
                excl_leases = [
                    l
                    for l in active_leases
                    if str(l.get("resource_mode") or "").upper() in ("EXCLUSIVE_SHUTDOWN_BUILD", "PIE_EXCLUSIVE")
                    and str(l.get("conv_id") or "").strip()
                ]
                # Prefer EXCLUSIVE_SHUTDOWN_BUILD first
                excl_leases.sort(
                    key=lambda l: 0 if str(l.get("resource_mode") or "").upper() == "EXCLUSIVE_SHUTDOWN_BUILD" else 1
                )
                for l in excl_leases:
                    lcid = str(l.get("conv_id") or "").strip()
                    lmode = str(l.get("resource_mode") or "").upper()
                    tail = tail_cache.get(lcid) or ""
                    cmeta = conv_by_id.get(lcid) or {}
                    is_running = str((cmeta.get("state") or {}).get("runState") or "") == "RUN_STATE_RUNNING"
                    has_launch_hint = any(
                        kw in tail
                        for kw in (
                            "UnrealEditor-Win64-DebugGame",
                            "UnrealEditor-Cmd",
                            "Start-ForAIHeadlessMcp",
                            "Automation RunTests",
                            "AgentVerifyRhiMcp",
                        )
                    )
                    if has_launch_hint or (lmode == "EXCLUSIVE_SHUTDOWN_BUILD" and (proc["kind"] == "commandlet" or is_running)):
                        matched_cid = lcid
                        evidence = f"Matched active {lmode} lease holder ({l.get('task_id') or lcid[:8]}, lease={l.get('lease_id')})"
                        break

        # 5. Fallback for non-pipeline headless editors: ONLY attribute to actively RUNNING non-pipeline sessions
        #    (never blindly blame an unrelated RUN_STATE_IDLE conversation for stale transcript keywords).
        if not matched_cid and (proc.get("isHeadless") or "AgentHeadlessMcp" in cmdline):
            for c in candidate_convs[:12]:
                cid = str(c.get("id") or "")
                run_st = str((c.get("state") or {}).get("runState") or "")
                if run_st != "RUN_STATE_RUNNING":
                    continue
                tail = tail_cache.get(cid) or ""
                if "Start-ForAIHeadlessMcp" in tail or "AgentHeadlessMcp" in tail or "UnrealEditor-Win64-DebugGame" in tail:
                    matched_cid = cid
                    evidence = "Matched headless Editor launch command in running non-pipeline conversation transcript"
                    break

        if matched_cid:
            cmeta = conv_by_id.get(matched_cid) or {}
            is_pipeline = matched_cid in managed_task_convs or matched_cid in active_lease_by_conv
            tmeta = managed_tasks_by_conv.get(matched_cid) or {}
            task_id_hit = managed_task_convs.get(matched_cid) or str((active_lease_by_conv.get(matched_cid) or {}).get("task_id") or "")
            attributed.append(
                {
                    "pid": pid,
                    "kind": proc["kind"],
                    "origin": origin,
                    "owner_type": "managed_pipeline" if is_pipeline else "agent_session",
                    "matched_task_id": task_id_hit,
                    "matched_conv_id": matched_cid,
                    "matched_title": str(
                        (cmeta.get("annotations") or {}).get("title")
                        or (cmeta.get("state") or {}).get("summary")
                        or tmeta.get("title")
                        or ""
                    ),
                    "matched_run_state": str((cmeta.get("state") or {}).get("runState") or ""),
                    "evidence": evidence,
                    "command_line": cmdline[:300],
                    "parent_chain": [{"pid": x.get("pid"), "name": x.get("name")} for x in chain],
                }
            )
        else:
            parent_names = [str(x.get("name") or "") for x in chain[1:]]
            attributed.append(
                {
                    "pid": pid,
                    "kind": proc["kind"],
                    "origin": origin,
                    "owner_type": "human_or_external",
                    "matched_task_id": "",
                    "matched_conv_id": "",
                    "matched_title": "",
                    "matched_run_state": "",
                    "evidence": f"No matching Antigravity Agent conversation found (parents={parent_names})",
                    "command_line": cmdline[:300],
                    "parent_chain": [{"pid": x.get("pid"), "name": x.get("name")} for x in chain],
                }
            )

    return {
        "topology_status": probe.get("topologyStatus") or "unknown",
        "block_reason": probe.get("blockReason") or "",
        "processes": attributed,
        "recent_hook_occupations": recent_hook_occupations,
        "active_non_pipeline_conversations": [
            {
                "conv_id": str(c.get("id") or ""),
                "title": str((c.get("annotations") or {}).get("title") or (c.get("state") or {}).get("summary") or ""),
                "run_state": str((c.get("state") or {}).get("runState") or ""),
                "update_time": str((c.get("state") or {}).get("updateTime") or ""),
            }
            for c in candidate_convs[:12]
        ],
    }


def send_feishu_alert(
    *,
    level: str,
    title: str,
    body: str,
    dedup_key: str,
    task_dir: str = "",
    conv_id: str = "",
    skip_if_watched: bool = True,
) -> bool:
    """Delegate Feishu notification to scripts/feishu_notify.py (zero duplicated secrets)."""
    if not FEISHU_NOTIFY_PY.is_file():
        return False
    cmd = [
        sys.executable,
        str(FEISHU_NOTIFY_PY),
        "--level",
        level,
        "--title",
        title,
        "--body",
        body,
        "--dedup-key",
        dedup_key,
    ]
    if task_dir:
        cmd.extend(["--task-dir", task_dir])
    if conv_id:
        cmd.extend(["--conv-id", conv_id])
    if skip_if_watched:
        cmd.append("--skip-if-watched")
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=_CREATE_NO_WINDOW,
        )
        return r.returncode == 0
    except Exception:
        return False
