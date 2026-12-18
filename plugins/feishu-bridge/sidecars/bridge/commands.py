#!/usr/bin/env python3
"""0-Token remote session management commands and message routing for feishu-bridge."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

from ag_client import (
    AntigravityClient,
    AntigravityError,
    AntigravityPermissionError,
    _file_uri_to_path,
    conv_display_title,
    conv_run_state,
    discover_projects,
    discover_skills,
)
from feishu_io import FeishuIO, InboundMessage
from interactions import (
    build_fallback_decision_text,
    extract_waiting_interaction,
    format_waiting_prompt_markdown,
    parse_interaction_reply,
)
from store import BridgeStore, dir_stats, fmt_ts, now_ts, prune_directory

BRIDGE_COMMANDS = {
    "/help",
    "/list",
    "/ls",
    "/use",
    "/unuse",
    "/new",
    "/watch",
    "/unwatch",
    "/status",
    "/tail",
    "/stop",
    "/steer",
    "/queue",
    "/mode",
    "/pending",
    "/ans",
    "/approve",
    "/deny",
    "/archive",
    "/unarchive",
    "/rename",
    "/proj",
    "/model",
    "/skills",
    "/skill",
    "/jira",
    "/ra",
    "/coord",
    "/board",
    "/gc",
}

_JIRA_KEY_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9]{1,9}-\d+)\b")
_JIRA_LIST_SCOPES = {"mine", "related", "all", "reported", "watched"}
_DEFAULT_RA_MODEL = "inherit"
_DEFAULT_COORD_DB = (
    Path.home()
    / ".gemini"
    / "antigravity"
    / "sidecar_data"
    / "ra-task-pipeline"
    / "coordinator"
    / "data"
    / "coordinator.sqlite"
)


def resolve_pipeline_task_dir(
    conv_id: str,
    cfg: Dict[str, Any],
    projects: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Path]:
    """Resolve an active or existing ra-task-pipeline workspace dir (.BugFix / .RuntimeVerification) for `conv_id`."""
    cid = (conv_id or "").strip()
    if not cid:
        return None

    ra_cfg = cfg.get("ra_pipeline") if isinstance(cfg.get("ra_pipeline"), dict) else {}
    db_raw = str(ra_cfg.get("coordinator_db_path") or "").strip()
    coord_db = Path(db_raw) if db_raw else _DEFAULT_COORD_DB

    # 1. Fast path: query coordinator.sqlite tasks table (read-only)
    if coord_db.is_file():
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"{coord_db.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
            row = conn.execute(
                "SELECT task_dir FROM tasks WHERE conv_id = ? "
                "ORDER BY CASE WHEN status != 'CLOSED' THEN 0 ELSE 1 END, updated_at DESC LIMIT 1",
                (cid,),
            ).fetchone()
            if row and row[0]:
                cand = Path(str(row[0]))
                if cand.is_dir():
                    return cand
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # 2. Fallback: scan <project_root>/.BugFix/*/_pipeline/state.json & .RuntimeVerification/*/_pipeline/state.json
    roots: List[Path] = []
    seen_roots: set = set()

    def _add_root(p: Optional[Path]) -> None:
        if p is None:
            return
        try:
            key = str(p.resolve()).lower()
        except OSError:
            key = str(p).lower()
        if key not in seen_roots and p.is_dir():
            seen_roots.add(key)
            roots.append(p)

    cfg_root = str(ra_cfg.get("project_root") or "").strip()
    if cfg_root:
        _add_root(Path(cfg_root))
    ra_proj_id = str(ra_cfg.get("project_id") or cfg.get("default_project_id") or "").strip()
    for p in projects or []:
        if not isinstance(p, dict):
            continue
        if ra_proj_id and str(p.get("id") or "") != ra_proj_id:
            continue
        for raw_uri in p.get("folders") or []:
            _add_root(_file_uri_to_path(str(raw_uri)))
    _add_root(Path(r"C:\Zero"))

    for root in roots:
        for sub in (".BugFix", ".RuntimeVerification"):
            base = root / sub
            if not base.is_dir():
                continue
            try:
                children = sorted(base.iterdir())
            except OSError:
                continue
            for child in children:
                if not child.is_dir() or child.is_symlink():
                    continue
                sp = child / "_pipeline" / "state.json"
                if not sp.is_file():
                    continue
                try:
                    st = json.loads(sp.read_text(encoding="utf-8-sig"))
                except Exception:
                    continue
                if isinstance(st, dict) and str(st.get("conversation_id") or "").strip() == cid:
                    return child
    return None


def extract_jira_key(raw: str) -> Optional[str]:
    """Extract a normalized Jira issue key (e.g. RA-12345) from a key or browse URL."""
    m = _JIRA_KEY_RE.search((raw or "").strip())
    return m.group(1).upper() if m else None


def _jira_type_icon(issuetype: str) -> str:
    low = (issuetype or "").strip().lower()
    if any(k in low for k in ("缺陷", "bug", "defect")):
        return "🐞"
    if any(k in low for k in ("需求", "story", "feature", "epic", "开发")):
        return "✨"
    if any(k in low for k in ("子任务", "sub-task", "subtask")):
        return "🧩"
    if any(k in low for k in ("任务", "task")):
        return "📋"
    return "🎫"


def _format_jira_updated(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return "-"
    norm = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(norm)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%m-%d %H:%M")
    except ValueError:
        return s[:16].replace("T", " ")


def _format_jira_pipeline_badge(pipe: Optional[Dict[str, Any]]) -> str:
    if not isinstance(pipe, dict):
        return "⚪ 未开工"
    act = pipe.get("active_task")
    if isinstance(act, dict) and act:
        phase = str(act.get("phase") or "ACTIVE")
        cid = str(act.get("conv_id") or "")
        lease = str(act.get("lease_mode") or "")
        parts = [f"`{phase}`"]
        if cid:
            parts.append(f"会话 `{cid[:8]}`")
        if lease:
            parts.append(f"租约 `{lease}`")
        return f"🟢 流水线活跃（{' · '.join(parts)}）"
    ws = pipe.get("workspace")
    if isinstance(ws, dict) and ws:
        phase = str(ws.get("phase") or "LOCAL")
        return f"🗂️ 已有本地工作区（`{phase}` · 可接管）"
    return "⚪ 未开工"


def format_jira_list_markdown(result: Dict[str, Any]) -> str:
    """Format JSON result from `jira_query.py list --json` for mobile-friendly Feishu Markdown."""
    scope_lbl = str(result.get("scope_label") or result.get("scope") or "Jira")
    query_kw = str(result.get("query") or "").strip()
    total = int(result.get("total") or 0)
    issues = result.get("issues") or []
    hdr_scope = f"{scope_lbl}「{query_kw}」" if query_kw else scope_lbl
    if not issues:
        return (
            f"**🎫 Jira 列表 · {hdr_scope}**\n"
            "- （暂无匹配的 Jira 单）\n\n"
            "> 切换范围：`/jira`（分配给我）· `/jira related`（与我相关）· `/jira all`（含已完成）· `/jira <关键词>`"
        )

    lines = [f"**🎫 Jira 列表 · {hdr_scope}**（共 {total} 条，当前显示 {len(issues)} 条）\n"]
    for idx, it in enumerate(issues, start=1):
        key = str(it.get("key") or "")
        url = str(it.get("url") or "")
        summary = " ".join(str(it.get("summary") or "").split())
        if len(summary) > 68:
            summary = summary[:65].rstrip() + "..."
        itype = str(it.get("issuetype") or "-")
        status = str(it.get("status") or "-")
        prio = str(it.get("priority") or "-")
        upd = _format_jira_updated(str(it.get("updated") or ""))
        icon = _jira_type_icon(itype)
        key_link = f"[`{key}`]({url})" if url else f"`{key}`"
        pipe_badge = _format_jira_pipeline_badge(it.get("pipeline"))
        lines.append(f"`{idx}.` {icon} **{key_link}** `[ {status} ]` {summary}")
        lines.append(f"   · {itype} · {prio} · 更新 `{upd}` · {pipe_badge}")

    lines.append(
        "\n> 快捷操作：发 `/ra <编号|单号> [补充说明]` 一键建会话按 `ra-task-flow` 开工 · "
        "发 `/jira <单号>` 或 `/jira info <编号>` 看详情 · "
        "切换范围：`/jira related|all|reported|watched|<关键词>`"
    )
    return "\n".join(lines)


def format_jira_issue_markdown(result: Dict[str, Any]) -> str:
    """Format JSON result from `jira_query.py issue <KEY> --json` for Feishu Markdown."""
    it = result.get("issue") or {}
    key = str(it.get("key") or "")
    url = str(it.get("url") or "")
    summary = " ".join(str(it.get("summary") or "").split())
    itype = str(it.get("issuetype") or "-")
    status = str(it.get("status") or "-")
    prio = str(it.get("priority") or "-")
    assignee = str(it.get("assignee") or "-")
    reporter = str(it.get("reporter") or "-")
    upd = _format_jira_updated(str(it.get("updated") or ""))
    icon = _jira_type_icon(itype)
    key_link = f"[{key}]({url})" if url else key

    lines = [
        f"**{icon} Jira 详情 · {key_link}**",
        f"- **标题**：{summary or '-'}",
        f"- **状态**：`{status}` · **类型**：`{itype}` · **优先级**：`{prio}`",
        f"- **经办人**：{assignee} · **报告人**：{reporter} · **更新**：`{upd}`",
    ]
    if it.get("parent_key"):
        p_sum = str(it.get("parent_summary") or "").strip()
        p_extra = f" — {p_sum[:50]}" if p_sum else ""
        lines.append(f"- **父单**：`{it['parent_key']}`{p_extra}")

    atts = it.get("attachments") or []
    if atts:
        att_preview = "、".join(
            f"`{a.get('filename')}` ({format_bytes(int(a.get('size') or 0))})" for a in atts[:5]
        )
        more = f" 等共 {len(atts)} 个" if len(atts) > 5 else f"（共 {len(atts)} 个）"
        lines.append(f"- **附件**：{att_preview}{more}")

    pipe = it.get("pipeline") or {}
    act = pipe.get("active_task")
    ws = pipe.get("workspace")
    if isinstance(act, dict) and act:
        cid = str(act.get("conv_id") or "")
        lease = f" · 租约 `{act['lease_mode']}`" if act.get("lease_mode") else ""
        summary_txt = str(act.get("summary") or "").strip()
        sum_part = f"\n  · 进展：{summary_txt[:120]}" if summary_txt else ""
        lines.append(
            f"- **本地流水线**：🟢 活跃中 · 任务 `{act.get('task_id')}` · 阶段 `{act.get('phase')}`{lease}"
            + (f" · 会话 `{cid[:8]}`" if cid else "")
            + sum_part
        )
    elif isinstance(ws, dict) and ws:
        lines.append(
            f"- **本地工作区**：🗂️ `{ws.get('task_dir')}`（阶段 `{ws.get('phase')}`，新会话将自动接管）"
        )
    else:
        lines.append("- **本地流水线**：⚪ 未开工")

    desc = str(it.get("description_preview") or "").strip()
    if desc:
        if len(desc) > 500:
            desc = desc[:497].rstrip() + "..."
        lines.append(f"\n**描述摘要**\n{desc}")

    if isinstance(act, dict) and act.get("conv_id"):
        short_cid = str(act["conv_id"])[:8]
        lines.append(
            f"\n> 发 `/use {short_cid}` 接入已有活跃会话；或发 `/ra --force {key} [补充说明]` 强开新会话"
        )
    else:
        lines.append(f"\n> 发 `/ra {key} [补充说明]` 一键新建会话并按 `ra-task-flow` 开工")
    return "\n".join(lines)


def parse_ra_command(rest: str) -> Tuple[Optional[str], str, Dict[str, Any], str]:
    """Parse `/ra [--force] [--bg] [--model <m>] <index|RA-KEY|URL> [::] [extra_note]`."""
    raw = (rest or "").strip()
    opts: Dict[str, Any] = {"force": False, "bg": False, "model": ""}
    if not raw or raw.lower() in ("help", "-h", "--help"):
        return None, "", opts, "HELP"

    # Preserve free-text note spacing by consuming tokens from the left using regex spans
    pos = 0
    n = len(raw)

    def _next_token(start: int) -> Tuple[Optional[str], int]:
        while start < n and raw[start].isspace():
            start += 1
        if start >= n:
            return None, n
        end = start
        while end < n and not raw[end].isspace():
            end += 1
        return raw[start:end], end

    def _consume_flag(tok: str, after_tok: int) -> Tuple[bool, int, str]:
        low = tok.lower()
        if low in ("--force", "-f", "--new"):
            opts["force"] = True
            return True, after_tok, ""
        if low in ("--bg", "--no-use", "--background"):
            opts["bg"] = True
            return True, after_tok, ""
        if low.startswith("--model="):
            val = tok.split("=", 1)[1].strip()
            if not val:
                return True, after_tok, "`--model=` 后缺少模型名。"
            opts["model"] = val
            return True, after_tok, ""
        if low in ("--model", "-m"):
            val, next_pos = _next_token(after_tok)
            if not val or val == "::":
                return True, next_pos, f"`{tok}` 后缺少模型名（如 `gemini-4-neon-xhigh` 或 `pro`）。"
            opts["model"] = val
            return True, next_pos, ""
        return False, after_tok, ""

    # 1. Leading flags before target ref
    target_ref: Optional[str] = None
    while pos < n:
        tok, end = _next_token(pos)
        if tok is None:
            break
        if tok == "::":
            return None, "", opts, "缺少 Jira 单号或编号；用法：`/ra <编号|RA-12345> [补充说明]`。"
        matched, new_pos, ferr = _consume_flag(tok, end)
        if ferr:
            return None, "", opts, ferr
        if matched:
            pos = new_pos
            continue
        target_ref = tok
        pos = end
        break

    if not target_ref:
        return None, "", opts, "缺少 Jira 单号或编号；用法：`/ra <编号|RA-12345> [补充说明]`。"

    # 2. Optional trailing flags immediately after target ref (before note or `::`)
    while pos < n:
        tok, end = _next_token(pos)
        if tok is None:
            break
        if tok == "::":
            pos = end
            break
        matched, new_pos, ferr = _consume_flag(tok, end)
        if ferr:
            return None, "", opts, ferr
        if matched:
            pos = new_pos
            continue
        break

    extra_note = raw[pos:].strip()
    if extra_note.startswith("::"):
        extra_note = extra_note[2:].strip()
    return target_ref, extra_note, opts, ""


def build_ra_task_prompt(
    issue: Dict[str, Any],
    skill_path: str,
    *,
    extra_note: str = "",
) -> str:
    """Build initial prompt for a new Antigravity conversation running `ra-task-flow`."""
    key = str(issue.get("key") or "").strip().upper()
    url = str(issue.get("url") or "").strip()
    summary = " ".join(str(issue.get("summary") or "").split())
    itype = str(issue.get("issuetype") or "-")
    status = str(issue.get("status") or "-")
    prio = str(issue.get("priority") or "-")

    key_part = f"{key}（{url}）" if url else key
    lines = [
        f"/ra-task-flow 请立即用 `read_file` 阅读并严格遵循 `{skill_path}`"
        f"（`ra-task-pipeline` 的主流程技能 `ra-task-flow`），按其状态机与按需加载路由表从阶段 0/1 开始推进以下 Jira 任务：",
        "",
        f"- **Jira 单号**：{key_part}",
        f"- **标题**：{summary or '-'}",
        f"- **类型 / 状态 / 优先级**：{itype} / {status} / {prio}",
    ]

    pipe = issue.get("pipeline") or {}
    ws = pipe.get("workspace")
    if isinstance(ws, dict) and ws.get("task_dir"):
        lines.append(
            f"- **已有本地工作区**：`{ws['task_dir']}`（阶段 `{ws.get('phase') or 'UNKNOWN'}`），"
            "请在阶段 0 先执行 `task_workspace.py status` / `takeover` 盘点并继承已有产物，避免重复劳动。"
        )

    if extra_note.strip():
        lines.append(f"- **用户附加指令**：{extra_note.strip()}")

    return "\n".join(lines)


def format_tokens(count: Optional[int]) -> str:
    if count is None:
        return "-"
    n = int(count)
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        if n % 1000 == 0:
            return f"{n // 1000}K"
        return f"{n / 1000:.1f}K"
    if n % 1_000_000 == 0:
        return f"{n // 1_000_000}M"
    if n < 10_000_000:
        return f"{n / 1_000_000:.2f}M"
    return f"{n / 1_000_000:.1f}M"


def render_progress_bar(pct: float, width: int = 10) -> str:
    clamped = max(0.0, min(float(pct), 100.0))
    if clamped <= 0.0:
        filled = 0
    else:
        filled = min(width, max(1, round(clamped / 100.0 * width)))
    return "█" * filled + "░" * (width - filled)


def format_usage_markdown_lines(usage: Optional[Dict[str, Any]]) -> List[str]:
    """Render ContextWindow and TokenUsage summary lines for Feishu Markdown."""
    if not isinstance(usage, dict):
        return []
    if not usage.get("has_usage"):
        note = "暂无模型调用记录（等待首轮响应）" if usage.get("has_transcript") else "暂无 transcript 记录（会话尚未开始）"
        return [
            f"- **🧠 ContextWindow**：{note}",
            "- **📊 TokenUsage**：`0` tokens",
        ]

    lines: List[str] = []
    model = str(usage.get("model") or "").strip()
    model_tag = f" · 模型 `{model}`" if model else ""
    used = int(usage.get("context_used_tokens") or 0)
    limit = usage.get("context_limit_tokens")
    pct = usage.get("context_usage_pct")
    rem = usage.get("context_remaining_tokens")

    if usage.get("just_compacted"):
        pre = int(usage.get("pre_compaction_tokens") or 0)
        limit_tag = f" / 上限 `{format_tokens(limit)}`" if limit else ""
        lines.append(
            f"- **🧠 ContextWindow**：🟢 刚完成压缩（摘要 `~{format_tokens(used)}`{limit_tag}，压缩前 `{format_tokens(pre)}`{model_tag}；下轮调用后刷新实测占用）"
        )
    elif limit and pct is not None:
        badge = "🔴" if pct >= 85.0 else ("🟡" if pct >= 65.0 else "🟢")
        bar = render_progress_bar(pct)
        lines.append(
            f"- **🧠 ContextWindow**：{badge} `[{bar}]` `{pct:.1f}%` · `{format_tokens(used)} / {format_tokens(limit)}`（剩余 `{format_tokens(rem)}`{model_tag}）"
        )
    else:
        lines.append(f"- **🧠 ContextWindow**：⚪ 当前占用 `{format_tokens(used)}`（上限未知{model_tag}）")

    tot = int(usage.get("total_tokens") or 0)
    tot_in = int(usage.get("total_input_tokens") or 0)
    tot_cr = int(usage.get("total_cache_read_tokens") or 0)
    tot_cc = int(usage.get("total_cache_creation_tokens") or 0)
    tot_out = int(usage.get("total_output_tokens") or 0)
    hit = usage.get("cache_hit_rate_pct")
    calls = int(usage.get("planner_calls") or 0)
    ckpts = int(usage.get("compaction_count") or 0)

    cache_part = f"缓存读取 `{format_tokens(tot_cr)}`"
    if hit is not None:
        cache_part += f" (`{hit:.1f}%`)"
    if tot_cc > 0:
        cache_part += f" + 缓存写入 `{format_tokens(tot_cc)}`"
    meta_part = f"`{calls}` 次调用" + (f" · 压缩 `{ckpts}` 次" if ckpts > 0 else "")
    lines.append(
        f"- **📊 会话 TokenUsage**：累计 `{format_tokens(tot)}`（新输入 `{format_tokens(tot_in)}` + {cache_part} + 输出 `{format_tokens(tot_out)}` · {meta_part}）"
    )

    last_step = int(usage.get("last_step_index", -1))
    if last_step >= 0:
        li = int(usage.get("last_input_tokens") or 0)
        lcr = int(usage.get("last_cache_read_tokens") or 0)
        lcc = int(usage.get("last_cache_creation_tokens") or 0)
        lo = int(usage.get("last_output_tokens") or 0)
        step_lbl = "最近压缩" if usage.get("just_compacted") else "最近一步"
        cc_sub = f" / 缓存写入 `{format_tokens(lcc)}`" if lcc > 0 else ""
        lines.append(
            f"  · {step_lbl}（Step `{last_step}`）：新输入 `+{format_tokens(li)}` / 缓存 `{format_tokens(lcr)}`{cc_sub} / 输出 `{format_tokens(lo)}`"
        )
    return lines


def _format_pct(pct: float) -> str:
    return f"{pct:.0f}%" if abs(pct - round(pct)) < 0.05 else f"{pct:.1f}%"


def _format_reset_time(
    reset_time: str,
    remaining_pct: float,
    now_utc: Optional[datetime.datetime] = None,
) -> str:
    s = (reset_time or "").strip()
    if not s:
        return "满额" if remaining_pct >= 99.9 else ""
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return ""
    if dt.year <= 1971:
        return "满额" if remaining_pct >= 99.9 else ""
    now = now_utc or datetime.datetime.now(datetime.timezone.utc)
    delta_sec = int((dt - now).total_seconds())
    if delta_sec <= 0:
        return "即将刷新"
    dt_local = dt.astimezone()
    total_mins = max(1, delta_sec // 60)
    days = total_mins // (24 * 60)
    hours = (total_mins % (24 * 60)) // 60
    mins = total_mins % 60
    if days > 0:
        cd = f"{days}d{hours}h" if hours > 0 else f"{days}d"
        wall = dt_local.strftime("%m-%d %H:%M")
    elif hours > 0:
        cd = f"{hours}h{mins}m" if mins > 0 else f"{hours}h"
        wall = dt_local.strftime("%H:%M")
    else:
        cd = f"{mins}m"
        wall = dt_local.strftime("%H:%M")
    return f"{cd} 后 · {wall} 刷新"


def format_account_usage_markdown_lines(
    acct_usage: Optional[Dict[str, Any]],
    now_utc: Optional[datetime.datetime] = None,
) -> List[str]:
    """Render global Antigravity account quota / TokenUsage lines for Feishu Markdown."""
    if not isinstance(acct_usage, dict):
        return []
    if not acct_usage.get("ok"):
        err = str(acct_usage.get("error") or "未知错误")
        return [f"- ⚠️ 额度查询失败：{err}"]
    groups = acct_usage.get("groups") or []
    if not groups:
        return ["- （暂无可用配额组数据）"]

    win_order = {"5h": 0, "weekly": 1}
    win_labels = {"5h": "5h 剩余", "weekly": "周剩余"}
    lines: List[str] = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        g_name = str(g.get("name") or "Models")
        lines.append(f"- **{g_name}**")
        buckets = sorted(
            [b for b in (g.get("buckets") or []) if isinstance(b, dict)],
            key=lambda b: (win_order.get(str(b.get("window") or "").lower(), 99), str(b.get("id") or "")),
        )
        for b in buckets:
            win = str(b.get("window") or "").lower()
            w_lbl = win_labels.get(win) or str(b.get("name") or win or "剩余")
            pct = float(b.get("remaining_pct", 0.0))
            badge = "🟢" if pct > 35.0 else ("🟡" if pct > 15.0 else "🔴")
            bar = render_progress_bar(pct)
            reset_str = _format_reset_time(str(b.get("reset_time") or ""), pct, now_utc=now_utc)
            suffix = f"（{reset_str}）" if reset_str else ""
            lines.append(f"  · `{w_lbl}`：{badge} `[{bar}]` `{_format_pct(pct)}`{suffix}")
    return lines


def format_bytes(size: int) -> str:
    n = max(0, int(size or 0))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.2f} MB"


def format_artifact_markdown(
    title: str,
    conv_id: str,
    artifact: Dict[str, Any],
    is_update: bool = False,
) -> str:
    """Format a user-facing Plan / Artifact summary card to pair with the attached `.md` file."""
    name = str(artifact.get("name") or "artifact.md")
    size_str = format_bytes(int(artifact.get("size_bytes") or 0))
    summary = str(artifact.get("summary") or "").strip()
    req_fb = bool(artifact.get("request_feedback"))

    if req_fb:
        prefix = "📋 **待确认计划（已更新）**" if is_update else "📋 **待确认计划**"
    else:
        prefix = "📄 **文档已更新**" if is_update else "📄 **文档已生成**"

    lines = [
        f"{prefix} · **{title or conv_id[:8]}** (`{conv_id[:8]}`)",
        f"- **文件**：`{name}`（`{size_str}`）",
    ]
    if summary:
        compact_summary = "\n".join(ln.strip() for ln in summary.splitlines() if ln.strip())
        if len(compact_summary) > 800:
            compact_summary = compact_summary[:797] + "..."
        lines.append(f"- **摘要**：{compact_summary}")

    if req_fb:
        lines.append("\n> 已附带完整文件；回复本消息可直接确认执行（如「继续执行」）或提出修改意见。")
    else:
        lines.append("\n> 已附带完整文件；回复本消息可直接针对该文档继续追问。")
    return "\n".join(lines)


_LEASE_EVENT_BADGES = {
    "LEASE_GRANT": "🔓 授锁",
    "LEASE_QUEUE": "⏳ 入队",
    "LEASE_PROMOTE": "⚡ 递补唤醒",
    "LEASE_RELEASE": "🔑 归还",
    "LEASE_REVOKE": "🛑 回收",
    "LEASE_EXPIRE": "⌛ 超时",
}

_ANOMALY_EVENT_BADGES = {
    "FILE_CONFLICT": "⚠️ 文件冲突",
    "USER_EDITOR_BLOCK": "🚧 用户编辑器阻塞",
    "EDITOR_TOPOLOGY_CONFLICT": "💥 编辑器拓扑冲突",
    "WATCHDOG_OFFLINE_UASSET": "🚫 离线解析告警",
    "WATCHDOG_SPIN_SUSPECTED": "🌀 空转告警",
    "WATCHDOG_BG_TASK_STALLED": "🪵 后台任务卡死",
    "WATCHDOG_IDLE_STUCK": "🧊 IDLE 卡死",
    "AUTO_NUDGE": "👉 自动轻推",
    "AUTO_NUDGE_BG_STALL": "👉 后台卡死轻推",
    "MANUAL_ESCALATION": "🆘 人工升级",
    "MANAGER_SPAWN": "🧠 拉起保底大脑",
    "MANAGER_RETIRE": "🌙 退役保底大脑",
}


def _fmt_coord_event_time(ts_val: Any) -> str:
    try:
        dt = datetime.datetime.fromtimestamp(float(ts_val)).astimezone()
        return dt.strftime("%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return "-"


def _format_coord_event_lines(
    events: List[Dict[str, Any]],
    badges: Dict[str, str],
    *,
    limit: int = 6,
) -> List[str]:
    lines: List[str] = []
    for ev in events[:limit]:
        kind = str(ev.get("kind") or "").upper()
        badge = badges.get(kind, f"`{kind}`")
        tid = str(ev.get("task_id") or "").strip()
        ts_str = _fmt_coord_event_time(ev.get("created_at"))
        summary = " ".join(str(ev.get("summary") or "").split())
        if len(summary) > 85:
            summary = summary[:82].rstrip() + "..."
        target = f"`{tid}` · " if tid else ""
        lines.append(f"  · `{ts_str}` {badge} · {target}{summary or '-'}")
    return lines


def format_coord_board_markdown(
    board: Dict[str, Any],
    *,
    event_limit: int = 6,
    include_closed: bool = False,
) -> str:
    """Format `ra_coord.py board --json` output for mobile-friendly Feishu Markdown."""
    daemon = board.get("daemon") or {}
    manager = board.get("manager") or {}
    editors = board.get("editors") or []
    leases = board.get("active_leases") or []
    queue = board.get("lease_queue") or []
    tasks = board.get("tasks") or []
    overlaps = board.get("file_overlaps") or []

    alive = bool(daemon.get("alive"))
    pid = daemon.get("pid")
    hb_age = daemon.get("last_heartbeat_age_sec")
    daemon_str = (
        f"🟢 ALIVE（PID `{pid}` · 心跳 `{hb_age}s` 前）"
        if alive
        else f"🔴 OFFLINE（上次 PID `{pid or '-'}`）"
    )

    mgr_cid = str(manager.get("active_conv_id") or "").strip()
    mgr_str = f"🧠 活跃（`{mgr_cid[:8]}`）" if mgr_cid else "⚪ 空闲 / 未拉起"

    lines: List[str] = [
        "**🧭 RA Task Coordinator 调度看板**",
        f"- **守护进程**：{daemon_str}",
        f"- **保底大脑**：{mgr_str}",
    ]

    if editors:
        ed_parts = [
            f"PID `{e.get('pid')}` (`{e.get('origin')}`"
            + (f", by `{e['launched_by_task_id']}`" if e.get("launched_by_task_id") else "")
            + ")"
            for e in editors
        ]
        lines.append(f"- **UE Editor（{len(editors)}）**：" + "；".join(ed_parts))
    else:
        lines.append("- **UE Editor**：无运行中实例")

    # Active leases & queue
    if leases:
        lines.append(f"\n**🔐 活跃租约（{len(leases)}）**")
        now_epoch = now_ts()
        for l in leases:
            exp_at = l.get("expires_at")
            ttl_part = ""
            if exp_at is not None:
                try:
                    rem_min = max(0, round((float(exp_at) - now_epoch) / 60))
                    ttl_part = f" · 剩余 `{rem_min}m`"
                except (TypeError, ValueError):
                    pass
            purpose = " ".join(str(l.get("purpose") or "").split())
            if len(purpose) > 65:
                purpose = purpose[:62].rstrip() + "..."
            cid = str(l.get("conv_id") or "")
            lines.append(
                f"  · `{l.get('resource_mode')}` · `{l.get('task_id')}` (`{cid[:8]}`{ttl_part})"
                + (f" — {purpose}" if purpose else "")
            )
    else:
        lines.append("\n**🔐 活跃租约**：当前空闲")

    if queue:
        lines.append(f"**⏳ 租约排队（{len(queue)}）**")
        for q in queue:
            purpose = " ".join(str(q.get("purpose") or "").split())
            if len(purpose) > 60:
                purpose = purpose[:57].rstrip() + "..."
            cid = str(q.get("conv_id") or "")
            lines.append(
                f"  · `#{q.get('queue_id')}` `{q.get('resource_mode')}` · `{q.get('task_id')}` "
                f"(`{cid[:8]}` · skips=`{q.get('skip_count', 0)}`)"
                + (f" — {purpose}" if purpose else "")
            )

    # Tasks
    hdr_scope = "全部任务（含已关闭）" if include_closed else "活跃任务"
    lines.append(f"\n**📋 {hdr_scope}（{len(tasks)}）**")
    if tasks:
        for t in tasks:
            cid = str(t.get("conv_id") or "")
            st = str(t.get("status") or "-")
            ph = str(t.get("phase") or "-")
            edit_cnt = sum(1 for f in (t.get("files") or []) if f.get("intent") == "edit")
            edit_part = f" · 拟改 `{edit_cnt}` 文件" if edit_cnt else ""
            lines.append(
                f"  · `[{st}]` `{ph}` · **`{t.get('task_id')}`** (`{cid[:8]}`{edit_part})"
            )
            summary = " ".join(str(t.get("summary") or "").split())
            if summary:
                if len(summary) > 100:
                    summary = summary[:97].rstrip() + "..."
                lines.append(f"    {summary}")
    else:
        lines.append("  · （暂无登记任务）")

    if overlaps:
        lines.append(f"\n**⚠️ 文件写冲突（{len(overlaps)}）**")
        for ov in overlaps:
            lines.append(f"  · `{ov.get('rel_path')}` ↔ {', '.join(f'`{x}`' for x in (ov.get('task_ids') or []))}")

    # Recent lease transitions & anomaly/manager events
    lease_events = list(board.get("recent_lease_events") or [])
    anomaly_events = list(board.get("recent_anomaly_events") or [])
    if not lease_events and not anomaly_events and board.get("recent_events"):
        for ev in board.get("recent_events") or []:
            k = str(ev.get("kind") or "").upper()
            if k in _LEASE_EVENT_BADGES:
                lease_events.append(ev)
            elif k in _ANOMALY_EVENT_BADGES:
                anomaly_events.append(ev)

    lines.append(f"\n**🔄 近期租约流转（最多 {event_limit} 条）**")
    if lease_events:
        lines.extend(_format_coord_event_lines(lease_events, _LEASE_EVENT_BADGES, limit=event_limit))
    else:
        lines.append("  · （暂无租约流转记录）")

    lines.append(f"\n**🛡️ 近期异常与保底调度（最多 {event_limit} 条）**")
    if anomaly_events:
        lines.extend(_format_coord_event_lines(anomaly_events, _ANOMALY_EVENT_BADGES, limit=event_limit))
    else:
        lines.append("  · （近期无异常或保底调度事件）")

    lines.append("\n> 发 `/use <会话短ID>` 接入对应任务 · `/coord [N]` 调整事件条数 · `/coord all` 含已关闭任务")
    return "\n".join(lines)


class BridgeController:
    def __init__(
        self,
        cfg: Dict[str, Any],
        store: BridgeStore,
        ag: AntigravityClient,
        feishu: FeishuIO,
        data_dir: Path,
        log_dirs: List[Path],
        projects_loader: Callable[[], List[Dict[str, Any]]] = discover_projects,
        skills_loader: Callable[..., List[Dict[str, Any]]] = discover_skills,
        ra_query_runner: Optional[Callable[[List[str]], Dict[str, Any]]] = None,
        coord_board_runner: Optional[Callable[[List[str]], Dict[str, Any]]] = None,
    ):
        self.cfg = cfg
        self.store = store
        self.ag = ag
        self.feishu = feishu
        self.data_dir = data_dir
        self.log_dirs = log_dirs
        self.projects_loader = projects_loader
        self.skills_loader = skills_loader
        self.ra_query_runner = ra_query_runner
        self.coord_board_runner = coord_board_runner

    @property
    def owner_oid(self) -> str:
        return str(self.cfg["owner_open_id"])

    def active_conv_id(self) -> str:
        return self.store.get_kv("active_conv_id", "") or ""

    def default_project_id(self) -> str:
        return self.store.get_kv("default_project_id") or str(self.cfg.get("default_project_id") or "")

    def chat_model(self) -> str:
        return self.store.get_kv("chat_model") or str(self.cfg.get("default_model") or "inherit")

    def delivery_mode(self) -> str:
        mode = (self.store.get_kv("delivery_mode") or str(self.cfg.get("default_delivery_mode") or "steer")).strip().lower()
        return mode if mode in ("steer", "queue") else "steer"

    def _project_name_map(self) -> Dict[str, str]:
        return {p["id"]: p["name"] for p in self.projects_loader()}

    def _safe_trajectories(self) -> Dict[str, Any]:
        try:
            trajs = self.ag.get_all_trajectories()
            return trajs if isinstance(trajs, dict) else {}
        except Exception:
            return {}

    def _safe_conv_usage(self, conv_id: str) -> Optional[Dict[str, Any]]:
        if not conv_id:
            return None
        try:
            overrides = self.cfg.get("model_context_windows")
            usage = self.ag.get_conversation_usage(
                conv_id,
                model_context_windows=overrides if isinstance(overrides, dict) else None,
            )
            return usage if isinstance(usage, dict) else None
        except Exception:
            return None

    def _safe_account_usage(self) -> Optional[Dict[str, Any]]:
        try:
            agy_exe = str(self.cfg.get("agy_exe") or "")
            res = self.ag.get_account_usage(agy_exe=agy_exe)
            return res if isinstance(res, dict) else None
        except Exception as ex:
            return {"ok": False, "groups": [], "error": str(ex)}

    def _safe_artifact_snapshot(self, conv_id: str) -> Dict[str, str]:
        try:
            snap = self.ag.artifact_version_snapshot(conv_id)
            return snap if isinstance(snap, dict) else {}
        except Exception:
            return {}

    def _live_waiting_info(self, conv_id: str) -> Optional[Dict[str, Any]]:
        try:
            summary = self.ag.get_trajectory_summary(conv_id)
            if isinstance(summary, dict) and summary:
                return extract_waiting_interaction(summary)
        except Exception:
            pend = self.store.get_pending_interaction(conv_id)
            if pend and isinstance(pend.get("info"), dict) and pend["info"]:
                return pend["info"]
        return None

    def _resolve_target_conv(
        self, parent_id: str = "", explicit_ref: str = ""
    ) -> Tuple[Optional[str], bool, str]:
        """Resolve target conversation from explicit ref, reply parent_id, or active_conv_id."""
        if explicit_ref:
            cid, err = self._resolve_conv_ref(explicit_ref)
            return cid, False, err
        if parent_id:
            pend = self.store.get_pending_interaction_by_msg(parent_id)
            if pend and pend.get("conv_id"):
                return str(pend["conv_id"]), True, ""
            detail = self.store.lookup_msg_route_detail(parent_id)
            if detail and detail.get("conv_id"):
                return str(detail["conv_id"]), True, ""
        cid = self.active_conv_id()
        if cid:
            return cid, False, ""
        return (
            None,
            False,
            "📌 当前未绑定目标 Antigravity 会话。\n"
            "- 发 `/list` 查看本机已有会话并用 `/use <编号>` 接入；\n"
            "- 或发 `/new [标题]` 新建一个会话并自动绑定。",
        )

    def cleanup_if_archived(self, conv_id: str, conv: Dict[str, Any]) -> Tuple[bool, bool, bool]:
        """If `conv` is archived, clear watch, pending interaction, and active lock."""
        if not bool((conv.get("annotations") or {}).get("archived", False)):
            return False, False, False
        was_watched = self.store.remove_watch(conv_id)
        self.store.remove_pending_interaction(conv_id)
        was_active = self.active_conv_id() == conv_id
        if was_active:
            self.store.delete_kv("active_conv_id")
        return True, was_watched, was_active

    def _ensure_watched(self, conv_id: str, conv: Dict[str, Any]) -> Tuple[str, str, str, bool]:
        """Ensure non-archived conversation is watched. Returns (title, proj_id, rstate, newly_watched)."""
        title = conv_display_title(conv)
        proj_id = str((conv.get("metadata") or {}).get("projectId") or "")
        rstate = conv_run_state(conv)
        if bool((conv.get("annotations") or {}).get("archived", False)):
            self.cleanup_if_archived(conv_id, conv)
            return title, proj_id, rstate, False
        if not self.store.get_watch(conv_id):
            eof, last_step = self.ag.current_transcript_cursor(conv_id)
            self.store.upsert_watch(
                conv_id,
                title=title,
                project_id=proj_id,
                byte_offset=eof,
                last_step_index=last_step,
                last_run_state=rstate,
                artifact_versions=self._safe_artifact_snapshot(conv_id),
            )
            return title, proj_id, rstate, True
        return title, proj_id, rstate, False

    def _clear_pending_state(self, conv_id: str) -> None:
        self.store.remove_pending_interaction(conv_id)
        if self.store.get_watch(conv_id):
            self.store.update_watch_waiting_key(conv_id, "")

    def _resolve_conv_ref(self, token: str) -> Tuple[Optional[str], str]:
        """Resolve 'current'/'.', numeric index from last /list, or conversation ID/prefix."""
        ref = (token or "").strip()
        if not ref or ref in (".", "current", "cur"):
            cid = self.active_conv_id()
            return (cid, "") if cid else (None, "当前没有锁定的会话，请先 `/list` 再 `/use <编号>`。")

        if ref.isdigit():
            idx = int(ref)
            cached = self.store.get_kv_json("last_list_ids", []) or []
            if 1 <= idx <= len(cached):
                return str(cached[idx - 1]), ""
            return None, f"编号 `{idx}` 超出最近 `/list` 范围（当前共 {len(cached)} 条），请先发 `/list` 刷新。"

        low = ref.lower()
        # Exact UUID
        if len(low) >= 32 and "-" in low:
            return ref, ""

        # Prefix match across last_list_ids, watched_conversations, and live list
        candidates: List[str] = []
        for cid in (self.store.get_kv_json("last_list_ids", []) or []):
            if str(cid).lower().startswith(low) and cid not in candidates:
                candidates.append(str(cid))
        for w in self.store.list_watches():
            cid = w["conv_id"]
            if cid.lower().startswith(low) and cid not in candidates:
                candidates.append(cid)
        if not candidates and len(low) >= 4:
            try:
                for c in self.ag.list_conversations(include_archived=True, page_size=50):
                    cid = str(c.get("id") or "")
                    if cid.lower().startswith(low) and cid not in candidates:
                        candidates.append(cid)
            except Exception:
                pass

        if len(candidates) == 1:
            return candidates[0], ""
        if len(candidates) > 1:
            short = ", ".join(f"`{c[:8]}`" for c in candidates[:5])
            return None, f"前缀 `{ref}` 匹配到多个会话（{short}），请多输几位或使用 `/list` 编号。"
        return None, f"找不到匹配 `{ref}` 的会话，请先发 `/list` 或 `/list archived` 查看。"

    def resolve_doc_output_dir(self, conv_id: str = "") -> Tuple[Path, bool]:
        """Return (doc_dir, is_pipeline_workspace) for overflow Markdown documents."""
        cid = (conv_id or "").strip()
        if cid:
            try:
                projs = self.projects_loader()
            except Exception:
                projs = []
            task_dir = resolve_pipeline_task_dir(cid, self.cfg, projects=projs)
            if task_dir is not None:
                return task_dir, True
            return self.data_dir / "docs" / "outbound" / cid[:8], False
        return self.data_dir / "docs" / "outbound" / "global", False

    def _send_and_route(
        self,
        md_text: str,
        conv_id: Optional[str] = None,
        *,
        filename_prefix: str = "bridge_output",
        doc_content: Optional[str] = None,
        doc_title: str = "",
        summary_header: str = "",
        summary_footer: str = "",
        preview_source: Optional[str] = None,
    ) -> List[str]:
        doc_dir, _ = self.resolve_doc_output_dir(conv_id or "")
        mids = self.feishu.send_markdown(
            self.owner_oid,
            md_text,
            doc_dir=doc_dir,
            filename_prefix=filename_prefix,
            doc_content=doc_content,
            doc_title=doc_title,
            summary_header=summary_header,
            summary_footer=summary_footer,
            preview_source=preview_source,
        )
        if conv_id:
            for mid in mids:
                self.store.record_msg_route(mid, conv_id)
        return mids

    def _send_markdown_global(
        self,
        md_text: str,
        *,
        filename_prefix: str = "bridge_output",
        doc_title: str = "",
    ) -> List[str]:
        doc_dir, _ = self.resolve_doc_output_dir("")
        return self.feishu.send_markdown(
            self.owner_oid,
            md_text,
            doc_dir=doc_dir,
            filename_prefix=filename_prefix,
            doc_title=doc_title,
        )

    def _send_with_attachments_and_route(
        self, md_text: str, attachments: List[Path], conv_id: Optional[str] = None
    ) -> List[str]:
        mids = self.feishu.send_markdown_with_attachments(self.owner_oid, md_text, attachments)
        if conv_id:
            for mid in mids:
                self.store.record_msg_route(mid, conv_id)
        return mids

    # ---------- Main Inbound Entry ----------

    def handle_inbound(self, msg: InboundMessage) -> None:
        text = msg.text.strip()

        # If pure text slash command (no attachments), execute 0-Token command
        if not msg.attachments and text:
            low = text.lower()
            if text.startswith("/") or low in ("help", "帮助", "指令", "指令列表"):
                self._handle_command(text, parent_id=msg.parent_id)
                return

        if msg.download_errors and not text and not msg.attachments:
            self.feishu.send_text(self.owner_oid, "⚠️ 附件下载失败：\n" + "\n".join(msg.download_errors))
            return

        if not text and not msg.attachments:
            self.feishu.send_text(self.owner_oid, "暂不支持该消息类型，请发送文字、截图、文件或飞书文档链接（发 `/help` 查看指令）。")
            return

        target_cid, routed_by_reply, err = self._resolve_target_conv(parent_id=msg.parent_id)
        if not target_cid:
            self.feishu.send_text(self.owner_oid, err)
            return

        # If target conversation has an active waiting interaction card and user sent pure text, handle it cleanly
        if not msg.attachments and text:
            live_info = self._live_waiting_info(target_cid)
            if live_info:
                allow_free = (live_info.get("kind") == "askQuestion")
                self._submit_interaction_response(target_cid, live_info, text, allow_free_text_ask=allow_free)
                return

        # Build payload forwarded to Antigravity conversation
        parts: List[str] = []
        if text:
            parts.append(text)
        if msg.attachments:
            att_lines = [f"- `{p}`" for p in msg.attachments]
            parts.append(
                "用户在飞书发送了以下本地已下载附件/截图，请直接用 `read_file` 查看后再作答：\n"
                + "\n".join(att_lines)
            )
        if msg.download_errors:
            parts.append("（部分附件下载失败：" + "; ".join(msg.download_errors) + "）")
        full_prompt = "\n\n".join(parts)

        steer = (self.delivery_mode() == "steer")
        self._send_to_conv(
            target_cid,
            full_prompt,
            steer=steer,
            routed_by_reply=routed_by_reply,
            att_count=len(msg.attachments),
            force_unblock=False,
        )

    def _send_to_conv(
        self,
        target_cid: str,
        full_prompt: str,
        steer: bool = True,
        routed_by_reply: bool = False,
        att_count: int = 0,
        force_unblock: bool = False,
        native_cmd: str = "",
    ) -> None:
        conv = self.ag.get_conversation(target_cid)
        is_archived, _was_watched, _was_active = self.cleanup_if_archived(target_cid, conv)
        if is_archived:
            title = conv_display_title(conv)
            self.feishu.send_text(
                self.owner_oid,
                f"📦 会话 **{title}** (`{target_cid[:8]}`) 已归档，已自动解除锁定与监听（本次消息未发送）。\n"
                f"如需恢复并继续对话，请发 `/unarchive {target_cid[:8]}` 或 `/use {target_cid[:8]}`。",
            )
            return

        title, proj_id, rstate, newly_watched = self._ensure_watched(target_cid, conv)

        unblocked_card = False
        if force_unblock:
            waiting_info = self._live_waiting_info(target_cid)
            if waiting_info:
                self.ag.cancel_cascade_invocation(target_cid)
                self._clear_pending_state(target_cid)
                unblocked_card = True

        model = self.chat_model()
        self.ag.send_user_cascade_message(
            target_cid,
            full_prompt,
            steer=steer,
            model=model,
            project_id=proj_id or self.default_project_id() or None,
        )
        # Mark state as RUNNING locally so watcher watches for completion transition cleanly
        w = self.store.get_watch(target_cid)
        if w:
            self.store.update_watch_cursor(
                target_cid, int(w["byte_offset"]), int(w["last_step_index"]), "RUN_STATE_RUNNING", title=title
            )

        if routed_by_reply and newly_watched:
            route_tag = "（按引用回复精准路由，已开启监听）"
        elif routed_by_reply:
            route_tag = "（按引用回复精准路由）"
        else:
            route_tag = ""
        att_tag = f"（附 {att_count} 个文件/截图）" if att_count else ""
        model_tag = f" · 模型 `{model}`" if model != "inherit" else ""

        if unblocked_card:
            prefix = f"🛑+🧭 已打断阻塞卡片并引导会话 **{title}** (`{target_cid[:8]}`)"
        elif native_cmd:
            prefix = f"⚡ 已透传原生命令 `{native_cmd}` 到会话 **{title}** (`{target_cid[:8]}`)"
        elif rstate == "RUN_STATE_RUNNING" and steer:
            prefix = f"🧭 已注入引导发言（Steer）到会话 **{title}** (`{target_cid[:8]}`)"
        elif rstate == "RUN_STATE_RUNNING" and not steer:
            prefix = f"⏳ 会话运行中，已加入队列（Queue）等待空闲后执行：**{title}** (`{target_cid[:8]}`)"
        else:
            prefix = f"📨 已送入会话 **{title}** (`{target_cid[:8]}`)"

        ack_mid = self.feishu.send_text(
            self.owner_oid,
            f"{prefix}{route_tag}{att_tag}{model_tag}，完成后自动推送回复。",
        )
        self.store.record_msg_route(ack_mid, target_cid)

    def _submit_interaction_response(
        self,
        conv_id: str,
        info: Dict[str, Any],
        reply_text: str,
        allow_free_text_ask: bool = True,
    ) -> bool:
        payload, summary_text, err = parse_interaction_reply(reply_text, info, allow_free_text_ask=allow_free_text_ask)
        if err or payload is None:
            mid = self.feishu.send_text(self.owner_oid, f"⚠️ {err}")
            self.store.record_msg_route(mid, conv_id)
            return False

        conv = self.ag.get_conversation(conv_id)
        is_archived, _was_watched, _was_active = self.cleanup_if_archived(conv_id, conv)
        if is_archived:
            title = conv_display_title(conv)
            self.feishu.send_text(
                self.owner_oid,
                f"📦 会话 **{title}** (`{conv_id[:8]}`) 已归档，已自动解除锁定与监听。",
            )
            return False

        title, proj_id, _, newly_watched = self._ensure_watched(conv_id, conv)
        watch_tag = "（已开启监听）" if newly_watched else ""

        try:
            self.ag.handle_user_interaction(conv_id, payload)
            self._clear_pending_state(conv_id)
            w = self.store.get_watch(conv_id)
            if w:
                self.store.update_watch_cursor(
                    conv_id, int(w["byte_offset"]), int(w["last_step_index"]), "RUN_STATE_RUNNING", title=title
                )
            self._send_and_route(
                f"✅ 已提交操作到 **{title}** (`{conv_id[:8]}`){watch_tag}：\n{summary_text}\n\n会话将继续执行。",
                conv_id=conv_id,
            )
            return True
        except AntigravityPermissionError:
            # Sidecar principal lacks HandleCascadeUserInteraction permission -> cleanly cancel card + steer continuation
            self.ag.cancel_cascade_invocation(conv_id)
            self._clear_pending_state(conv_id)
            aq = payload.get("askQuestion") or {}
            if info.get("kind") == "askQuestion" and aq.get("cancelled"):
                w = self.store.get_watch(conv_id)
                if w:
                    self.store.update_watch_cursor(
                        conv_id, int(w["byte_offset"]), int(w["last_step_index"]), "RUN_STATE_IDLE", title=title
                    )
                self._send_and_route(
                    f"🛑 已打断并取消 **{title}** (`{conv_id[:8]}`) 的选择卡片，会话已恢复空闲。",
                    conv_id=conv_id,
                )
                return True

            cont_text = build_fallback_decision_text(info, payload, summary_text)
            self.ag.send_user_cascade_message(
                conv_id,
                cont_text,
                steer=True,
                model=self.chat_model(),
                project_id=proj_id or self.default_project_id() or None,
            )
            w = self.store.get_watch(conv_id)
            if w:
                self.store.update_watch_cursor(
                    conv_id, int(w["byte_offset"]), int(w["last_step_index"]), "RUN_STATE_RUNNING", title=title
                )
            self._send_and_route(
                f"⚡ 远端卡片直答权限受限，已自动打断阻塞卡片并引导 **{title}** (`{conv_id[:8]}`){watch_tag} 按你的决定继续：\n{summary_text}",
                conv_id=conv_id,
            )
            return True

    # ---------- 0-Token Bridge Commands & Native AGY Slash Passthrough ----------

    def _forward_native_slash(self, raw_text: str, parent_id: str = "", force_raw: bool = False) -> None:
        text = raw_text.strip()
        cmd = text.split()[0].lower() if text else ""
        if cmd == "/compact" and not force_raw:
            self.feishu.send_markdown(
                self.owner_oid,
                "⚠️ **`/compact` 暂无法通过远程消息直接触发运行时压缩**\n"
                "- 实测 Antigravity Desktop 的 `/compact` 属于客户端运行时动作，经 Sidecar 发送纯文本 `/compact` 不会生成 `CHECKPOINT` 压缩节点，反而会额外消耗 Token。\n"
                "- 远程替代方案：\n"
                "  · 发 `/status` 查看 ContextWindow 占用（接近上限时服务端会自动压缩）；\n"
                "  · 或先让当前会话整理交接摘要，再发 `/new` 开启新上下文。\n"
                "  · 如需强制将字面 `/compact` 送入会话，请发 `//compact`。",
            )
            return

        cid, routed_by_reply, err = self._resolve_target_conv(parent_id=parent_id)
        if not cid:
            self.feishu.send_text(
                self.owner_oid,
                f"未识别为 Bridge 指令，且当前未挂载会话，无法作为 Antigravity 原生命令 `{cmd}` 透传。\n"
                "- 请先 `/list` + `/use <编号>` 挂载会话，或发 `/help` 查看 Bridge 指令表。",
            )
            return

        self._send_to_conv(
            cid,
            text,
            steer=(self.delivery_mode() == "steer"),
            routed_by_reply=routed_by_reply,
            force_unblock=False,
            native_cmd=cmd,
        )

    def _handle_command(self, raw: str, parent_id: str = "") -> None:
        stripped = raw.strip()
        # `//cmd ...` forces literal `/cmd ...` passthrough to Antigravity (even if colliding with a Bridge command)
        if stripped.startswith("//") and len(stripped) > 2 and not stripped[2].isspace():
            self._forward_native_slash(stripped[1:], parent_id=parent_id, force_raw=True)
            return

        parts = stripped.split()
        cmd = parts[0].lower()
        args = parts[1:]
        rest = stripped[len(parts[0]) :].strip()

        if cmd in ("/help", "help", "帮助", "指令", "指令列表"):
            self._cmd_help()
        elif cmd in ("/list", "/ls"):
            self._cmd_list(args)
        elif cmd == "/use":
            self._cmd_use(args, parent_id=parent_id)
        elif cmd == "/unuse":
            self._cmd_detach(args)
        elif cmd == "/new":
            self._cmd_new(rest)
        elif cmd == "/watch":
            self._cmd_watch(args)
        elif cmd == "/unwatch":
            self._cmd_unwatch(args)
        elif cmd == "/status":
            self._cmd_watching(args)
        elif cmd == "/tail":
            self._cmd_tail(args, parent_id=parent_id)
        elif cmd == "/stop":
            self._cmd_stop(args, parent_id=parent_id)
        elif cmd == "/steer":
            self._cmd_steer_or_queue(rest, steer=True, parent_id=parent_id)
        elif cmd == "/queue":
            self._cmd_steer_or_queue(rest, steer=False, parent_id=parent_id)
        elif cmd == "/mode":
            self._cmd_mode(args)
        elif cmd == "/pending":
            self._cmd_pending(args, parent_id=parent_id)
        elif cmd == "/ans":
            self._cmd_ans(rest, parent_id=parent_id)
        elif cmd == "/approve":
            self._cmd_confirm_decision(rest or "y", parent_id=parent_id)
        elif cmd == "/deny":
            self._cmd_confirm_decision(("n " + rest).strip() if rest else "n", parent_id=parent_id)
        elif cmd == "/archive":
            self._cmd_archive(args, archived=True)
        elif cmd == "/unarchive":
            self._cmd_archive(args, archived=False)
        elif cmd == "/rename":
            self._cmd_rename(rest)
        elif cmd == "/proj":
            self._cmd_set_project(args)
        elif cmd == "/model":
            self._cmd_model(args)
        elif cmd in ("/skills", "/skill"):
            self._cmd_skills(args, parent_id=parent_id)
        elif cmd == "/jira":
            self._cmd_jira(args)
        elif cmd == "/ra":
            self._cmd_ra(rest)
        elif cmd in ("/coord", "/board"):
            self._cmd_coord(args)
        elif cmd == "/gc":
            if not args:
                self._cmd_storage()
            elif args[0].lower() in ("dry-run", "dry", "preview"):
                self._cmd_gc(dry_run=True)
            elif args[0].lower() in ("run", "now", "exec", "--run"):
                self._cmd_gc(dry_run=False)
            else:
                self.feishu.send_text(self.owner_oid, "用法：`/gc`（查看占用）、`/gc dry-run`（预览清理）、`/gc run`（立即清理）")
        else:
            # Non-bridge `/command` -> pass straight through to Antigravity (e.g. /plan, /grill-me, /learn, /boost, /<skill>)
            self._forward_native_slash(stripped, parent_id=parent_id, force_raw=False)

    def _cmd_help(self) -> None:
        proj_map = self._project_name_map()
        def_proj = proj_map.get(self.default_project_id(), self.default_project_id()[:8] or "-")
        active = self.active_conv_id()
        active_str = f"`{active[:8]}`" if active else "未绑定"
        watches = self.store.list_watches()
        md = (
            "**📖 Feishu Bridge · 个人远程 Antigravity 控制台**\n"
            f"> 当前锁定：{active_str} | 监听中：`{len(watches)}` 个 | 发送模式：`{self.delivery_mode()}` | 默认项目：`{def_proj}` | 模型：`{self.chat_model()}`\n\n"
            "**1. 状态与查看（0 Token）**\n"
            "- `/status [编号|ID]` — 账号额度（TokenUsage）、当前挂载 ContextWindow、监听列表与等待卡片\n"
            "- `/list [N|archived]` — 列出活跃或已归档会话（带短编号 `1..N`）\n"
            "- `/tail [编号|ID] [N]` — 查看最近 N 条回复与文档清单；`/tail doc [编号|latest|all]` 拉取 Plan/Artifact 摘要与 `.md` 附件\n\n"
            "**2. 挂载与会话管理（0 Token）**\n"
            "- `/use <编号|ID>` / `/unuse [-u]` — 挂载或退出挂载\n"
            "- `/new [标题][:: 首句]` — 在默认项目新建并挂载\n"
            "- `/watch [编号|ID]` / `/unwatch <编号|ID|all>` — 订阅或取消实时推送（含 Plan 摘要+附件自动推送）\n"
            "- `/archive <编号|ID>` / `/unarchive <编号|ID>` / `/rename <编号|ID> <新标题>`\n\n"
            "**3. 运行控制与卡片交互（0 Token）**\n"
            "- `/stop [编号|ID|all] [tree|kill]` — 打断运行或阻塞卡片\n"
            "- `/steer [编号 ::] <内容>` / `/queue <内容>` / `/mode [steer|queue]`\n"
            "- `/pending [编号|ID]` / `/ans <回答>` / `/approve [once|session|workspace]` / `/deny [原因]`\n\n"
            "**4. Jira 查单 & RA 流水线调度**\n"
            "- `/jira [mine|related|all|reported|watched|单号|关键词]` — 0 Token 纯脚本查 Jira 单与本地流水线状态（`/jira info <编号>` 看详情）\n"
            f"- `/ra [--force] [--bg] [--model <m>] <编号|单号|URL> [补充说明]` — 一键新建 `Zero` 会话（默认 `{self._resolve_ra_default_model()}`）并按 `ra-task-flow` 开工\n"
            "- `/coord [N|all]` — 查看 RA Coordinator 全局调度看板（守护进程、活跃租约/队列、任务状态、近期租约流转与异常保底调度简述）\n\n"
            "**5. AGY 原生命令直通 & 环境维护**\n"
            "- `/skills [all|builtin|名或词]` — 查看当前项目/全局/插件可用 Skills（0 Token；传精确名查看 `SKILL.md` 路径与调用示例）\n"
            "- 直接发 `/plan`、`/grill-me`、`/learn`、`/boost`、`/goal`、`/teamwork` 或任意 `/<skill>`：自动透传给当前会话（`//<cmd>` 强制透传）\n"
            "- `/proj [名或编号]` / `/model [inherit|flash_lite|flash|pro]` / `/gc [dry-run|run]`\n"
            "- 直接发 **截图/文件** 或 **引用回复** 任意推送消息，精准路由回原会话"
        )
        self._send_markdown_global(md, filename_prefix="help")

    def _cmd_list(self, args: List[str]) -> None:
        include_archived = False
        only_archived = False
        limit = 15
        for a in args:
            al = a.lower()
            if al in ("archived", "arch", "-a"):
                include_archived = True
                only_archived = True
            elif al == "all":
                include_archived = True
            elif a.isdigit():
                limit = max(1, min(int(a), 50))

        convs = self.ag.list_conversations(include_archived=include_archived, page_size=min(limit * 2 if only_archived else limit, 100))
        if only_archived:
            convs = [c for c in convs if bool((c.get("annotations") or {}).get("archived"))]
        convs = convs[:limit]

        if not convs:
            self.feishu.send_text(self.owner_oid, "暂无符合条件的 Antigravity 会话。")
            return

        proj_map = self._project_name_map()
        active_cid = self.active_conv_id()
        watched_set = {w["conv_id"] for w in self.store.list_watches()}
        trajs = self._safe_trajectories()
        ordered_ids: List[str] = []
        lines: List[str] = []

        for idx, c in enumerate(convs, start=1):
            cid = str(c["id"])
            ordered_ids.append(cid)
            is_archived = bool((c.get("annotations") or {}).get("archived"))
            if is_archived:
                self.cleanup_if_archived(cid, c)
                if cid == active_cid:
                    active_cid = ""
                watched_set.discard(cid)
            rstate = conv_run_state(c)
            waiting = extract_waiting_interaction(trajs.get(cid) or {})
            if waiting:
                icon = "⏸️"
            elif rstate == "RUN_STATE_RUNNING":
                icon = "🔵"
            else:
                icon = "⚪"
            flags = ""
            if cid == active_cid:
                flags += "📌"
            if cid in watched_set:
                flags += "👁"
            if is_archived:
                flags += "📦"
            pid = str((c.get("metadata") or {}).get("projectId") or "")
            pname = proj_map.get(pid, "")
            ptag = f"[{pname}] " if pname else ""
            title = conv_display_title(c).replace("\n", " ")[:60]
            lines.append(f"`{idx}.` {icon}{flags} {ptag}**{title}** (`{cid[:8]}`)")

        self.store.set_kv_json("last_list_ids", ordered_ids)
        hdr = "已归档 Antigravity 会话" if only_archived else "本机活跃 Antigravity 会话"
        footer = "\n\n> 图例：⏸️等待操作 🔵运行中 ⚪空闲 📌当前锁定 👁监听中 📦已归档 · 发 `/use <编号>` 接入或 `/stop <编号>` 打断"
        self._send_markdown_global(
            f"**{hdr}（共 {len(convs)} 条）**\n" + "\n".join(lines) + footer,
            filename_prefix="conv_list",
        )

    def _cmd_use(self, args: List[str], parent_id: str = "") -> None:
        if not args:
            if parent_id:
                rcid, routed, _ = self._resolve_target_conv(parent_id=parent_id)
                if routed and rcid:
                    cid = rcid
                else:
                    self.feishu.send_text(self.owner_oid, "用法：`/use <编号|ID前缀>`（先发 `/list` 看编号，或引用带会话路由的消息回复 `/use`）")
                    return
            else:
                self.feishu.send_text(self.owner_oid, "用法：`/use <编号|ID前缀>`（先发 `/list` 看编号）")
                return
        else:
            cid, err = self._resolve_conv_ref(args[0])
            if not cid:
                self.feishu.send_text(self.owner_oid, err)
                return
        conv = self.ag.get_conversation(cid)
        is_archived, _, _ = self.cleanup_if_archived(cid, conv)
        if is_archived:
            title = conv_display_title(conv)
            self.feishu.send_text(
                self.owner_oid,
                f"📦 会话 **{title}** (`{cid[:8]}`) 已归档，无法开启监听；请先 `/unarchive {cid[:8]}` 或 `/use {cid[:8]}` 恢复。",
            )
            return
        title = conv_display_title(conv)
        proj_id = str((conv.get("metadata") or {}).get("projectId") or "")
        rstate = conv_run_state(conv)

        # Auto-unarchive if archived
        if (conv.get("annotations") or {}).get("archived"):
            self.ag.update_conversation(cid, archived=False)

        self.store.set_kv("active_conv_id", cid)
        if not self.store.get_watch(cid):
            eof, last_step = self.ag.current_transcript_cursor(cid)
            self.store.upsert_watch(
                cid,
                title=title,
                project_id=proj_id,
                byte_offset=eof,
                last_step_index=last_step,
                last_run_state=rstate,
                artifact_versions=self._safe_artifact_snapshot(cid),
            )
        waiting = self._live_waiting_info(cid)
        if waiting:
            state_lbl = f"⏸️ 等待操作（`{waiting['kind']}`）"
        elif rstate == "RUN_STATE_RUNNING":
            state_lbl = "🔵 运行中"
        else:
            state_lbl = "⚪ 空闲"
        self._send_and_route(
            f"📌 已锁定并开启监听：**{title}** (`{cid[:8]}`)\n"
            f"- 当前状态：{state_lbl} | 投递模式：`{self.delivery_mode()}`\n"
            f"- 现在直接发文字/截图即可续聊该会话；发 `/tail` 可查看上一条回复，发 `/stop` 可打断。",
            conv_id=cid,
        )
        if waiting:
            self._push_waiting_prompt(cid, title, waiting)

    def _cmd_detach(self, args: List[str]) -> None:
        cid = self.active_conv_id()
        if not cid:
            self.feishu.send_text(self.owner_oid, "当前未锁定任何会话。")
            return
        also_unwatch = any(a.lower() in ("-u", "--unwatch", "unwatch") for a in args)
        self.store.delete_kv("active_conv_id")
        if also_unwatch:
            self.store.remove_watch(cid)
            self.feishu.send_text(self.owner_oid, f"🔓 已退出锁定并取消监听会话 `{cid[:8]}`。")
        else:
            self.feishu.send_text(
                self.owner_oid,
                f"🔓 已退出会话 `{cid[:8]}` 的锁定状态（后续直接发消息不会误发进该会话）。\n"
                f"该会话仍保留后台监听；如需一并停收推送，发 `/unwatch {cid[:8]}` 或下次直接用 `/unuse -u`。",
            )

    def _cmd_new(self, rest: str) -> None:
        title = ""
        first_prompt = ""
        if "::" in rest:
            t_part, p_part = rest.split("::", 1)
            title = t_part.strip()
            first_prompt = p_part.strip()
        elif rest:
            title = rest.strip()

        proj_id = self.default_project_id() or None
        model = self.chat_model()
        conv = self.ag.create_conversation(
            project_id=proj_id,
            title=title or None,
            model=model,
            prompt_text=first_prompt or None,
            tags=["feishu-bridge"],
        )
        cid = str(conv["id"])
        disp_title = title or conv_display_title(conv)
        self.store.set_kv("active_conv_id", cid)
        self.store.upsert_watch(
            cid,
            title=disp_title,
            project_id=proj_id or "",
            byte_offset=0,
            last_step_index=-1,
            last_run_state="RUN_STATE_RUNNING" if first_prompt else "RUN_STATE_IDLE",
            artifact_versions={},
        )
        proj_name = self._project_name_map().get(proj_id or "", proj_id[:8] if proj_id else "默认")
        extra = "，首条指令已发出，完成后将自动推送回复。" if first_prompt else "，现在直接发文字或截图即可开始对话。"
        self._send_and_route(
            f"🆕 已在项目 **`{proj_name}`** 新建并锁定会话：**{disp_title}** (`{cid[:8]}`){extra}",
            conv_id=cid,
        )

    def _cmd_watch(self, args: List[str]) -> None:
        if not args:
            self._cmd_watching()
            return
        cid, err = self._resolve_conv_ref(args[0])
        if not cid:
            self.feishu.send_text(self.owner_oid, err)
            return
        conv = self.ag.get_conversation(cid)
        is_archived, _, _ = self.cleanup_if_archived(cid, conv)
        if is_archived:
            title = conv_display_title(conv)
            self.feishu.send_text(
                self.owner_oid,
                f"📦 会话 **{title}** (`{cid[:8]}`) 已归档，无法开启监听；请先 `/unarchive {cid[:8]}` 或 `/use {cid[:8]}` 恢复。",
            )
            return
        title = conv_display_title(conv)
        proj_id = str((conv.get("metadata") or {}).get("projectId") or "")
        rstate = conv_run_state(conv)
        eof, last_step = self.ag.current_transcript_cursor(cid)
        self.store.upsert_watch(
            cid,
            title=title,
            project_id=proj_id,
            byte_offset=eof,
            last_step_index=last_step,
            last_run_state=rstate,
            artifact_versions=self._safe_artifact_snapshot(cid),
        )
        state_lbl = "🔵 运行中" if rstate == "RUN_STATE_RUNNING" else "⚪ 空闲"
        self._send_and_route(
            f"👁 已开始实时监听：**{title}** (`{cid[:8]}`) · 当前 {state_lbl}\n"
            f"（仅推送此刻之后的新回复与完成通知；发 `/tail {cid[:8]}` 可看历史最后一条）",
            conv_id=cid,
        )

    def _cmd_unwatch(self, args: List[str]) -> None:
        if not args:
            self.feishu.send_text(self.owner_oid, "用法：`/unwatch <编号|ID前缀|all>`")
            return
        if args[0].lower() == "all":
            cnt = self.store.clear_watches()
            self.feishu.send_text(self.owner_oid, f"🔕 已解除全部 {cnt} 个会话的监听。")
            return
        cid, err = self._resolve_conv_ref(args[0])
        if not cid:
            self.feishu.send_text(self.owner_oid, err)
            return
        removed = self.store.remove_watch(cid)
        if removed:
            self.feishu.send_text(self.owner_oid, f"🔕 已解除会话 `{cid[:8]}` 的实时监听。")
        else:
            self.feishu.send_text(self.owner_oid, f"会话 `{cid[:8]}` 当前不在监听列表中。")

    def _cmd_watching(self, args: Optional[List[str]] = None) -> None:
        proj_map = self._project_name_map()
        trajs = self._safe_trajectories()

        if args:
            cid, err = self._resolve_conv_ref(args[0])
            if not cid:
                self.feishu.send_text(self.owner_oid, err)
                return
            conv = self.ag.get_conversation(cid)
            is_archived, _, _ = self.cleanup_if_archived(cid, conv)
            rstate = conv_run_state(conv)
            waiting = extract_waiting_interaction(trajs.get(cid) or {})
            if waiting:
                st_lbl = f"⏸️等待操作({waiting['kind']})"
            elif rstate == "RUN_STATE_RUNNING":
                st_lbl = "🔵运行中"
            else:
                st_lbl = "⚪空闲"
            title = conv_display_title(conv)[:60]
            pid = str((conv.get("metadata") or {}).get("projectId") or "")
            pname = proj_map.get(pid, "")
            ptag = f"[{pname}] " if pname else ""
            flags = ""
            if cid == self.active_conv_id():
                flags += "📌"
            if self.store.get_watch(cid):
                flags += "👁"
            if is_archived:
                flags += "📦"
            usage = self._safe_conv_usage(cid)
            detail_lines = [f"- {st_lbl}{flags} {ptag}**{title}** (`{cid[:8]}`)"]
            detail_lines.extend(format_usage_markdown_lines(usage))
            self._send_and_route(
                "**📡 会话状态详情**\n\n" + "\n".join(detail_lines),
                conv_id=cid,
            )
            return

        active = self.active_conv_id()
        watches = self.store.list_watches()
        def_proj = proj_map.get(self.default_project_id(), self.default_project_id()[:8] or "-")

        active_block: List[str] = [
            "- （未挂载；直接发消息不会发进任何会话，可用 `/use <编号>` 挂载）"
        ]
        if active:
            try:
                ac = self.ag.get_conversation(active)
                is_arch, _, _ = self.cleanup_if_archived(active, ac)
                if is_arch:
                    active = ""
                else:
                    ar_state = conv_run_state(ac)
                    waiting = extract_waiting_interaction(trajs.get(active) or {})
                    if waiting:
                        ar = f"⏸️等待操作({waiting['kind']})"
                    elif ar_state == "RUN_STATE_RUNNING":
                        ar = "🔵运行中"
                    else:
                        ar = "⚪空闲"
                    at = conv_display_title(ac)[:55]
                    ap = proj_map.get(str((ac.get("metadata") or {}).get("projectId") or ""), "")
                    ptag = f"[{ap}] " if ap else ""
                    active_line = f"{ar} {ptag}**{at}** (`{active[:8]}`)"
                    active_block = [f"- {active_line}"]
                    active_block.extend(format_usage_markdown_lines(self._safe_conv_usage(active)))
            except AntigravityError as ex:
                if "404" in str(ex) or "not_found" in str(ex).lower():
                    self.store.delete_kv("active_conv_id")
                    self.store.remove_watch(active)
                    active = ""
                else:
                    active_block = [f"- `{active[:8]}`"]
                    active_block.extend(format_usage_markdown_lines(self._safe_conv_usage(active)))
            except Exception:
                active_block = [f"- `{active[:8]}`"]
                active_block.extend(format_usage_markdown_lines(self._safe_conv_usage(active)))

        watch_lines: List[str] = []
        for w in watches:
            cid = w["conv_id"]
            try:
                c = self.ag.get_conversation(cid)
                is_arch, _, _ = self.cleanup_if_archived(cid, c)
                if is_arch:
                    if active == cid:
                        active = ""
                    continue
                rstate = conv_run_state(c)
                title = conv_display_title(c)
                pid = str((c.get("metadata") or {}).get("projectId") or "")
            except AntigravityError as ex:
                if "404" in str(ex) or "not_found" in str(ex).lower():
                    self.store.remove_watch(cid)
                    if active == cid:
                        self.store.delete_kv("active_conv_id")
                        active = ""
                    continue
                rstate = w.get("last_run_state") or ""
                title = w.get("title") or "(无标题)"
                pid = w.get("project_id") or ""
            except Exception:
                rstate = w.get("last_run_state") or ""
                title = w.get("title") or "(无标题)"
                pid = w.get("project_id") or ""
            waiting = extract_waiting_interaction(trajs.get(cid) or {})
            if waiting:
                icon = "⏸️"
            elif rstate == "RUN_STATE_RUNNING":
                icon = "🔵"
            else:
                icon = "⚪"
            pin = "📌" if cid == active else ""
            pname = proj_map.get(pid, "")
            ptag = f"[{pname}] " if pname else ""
            watch_lines.append(f"- {icon}{pin} {ptag}**{title[:55]}** (`{cid[:8]}`)")

        acct_lines = format_account_usage_markdown_lines(self._safe_account_usage())
        lines = [
            "**📌 当前挂载（直接发消息将送入，最多 1 个）**\n" + "\n".join(active_block),
        ]
        if acct_lines:
            lines.append("\n**⚡ 账号 TokenUsage / 额度状态**\n" + "\n".join(acct_lines))
        lines.append(f"\n**👁 正在监听（有新回复/等待卡片/结束将自动推送，共 {len(watch_lines)} 个）**")
        if not watch_lines:
            lines.append("- （暂无；发 `/list` 后用 `/watch <编号>` 或 `/use <编号>` 添加）")
        else:
            lines.extend(watch_lines)

        lines.append(
            f"\n> 默认投递：`{self.delivery_mode()}` | 默认项目：`{def_proj}` | 模型：`{self.chat_model()}` · "
            "可用 `/tail doc` 拉文档、`/stop` 打断、`/steer` 引导、`/pending` 查看阻塞卡片"
        )
        self._send_markdown_global(
            "**📡 Feishu Bridge 当前状态**\n\n" + "\n".join(lines),
            filename_prefix="status",
        )

    def _push_waiting_prompt(self, conv_id: str, title: str, info: Dict[str, Any]) -> None:
        md = format_waiting_prompt_markdown(title, conv_id, info)
        mids = self._send_and_route(md, conv_id=conv_id)
        last_mid = mids[-1] if mids else ""
        self.store.upsert_pending_interaction(conv_id, info["waiting_key"], last_mid, info)
        if self.store.get_watch(conv_id):
            self.store.update_watch_waiting_key(conv_id, info["waiting_key"])

    def _cmd_stop(self, args: List[str], parent_id: str = "") -> None:
        stop_tree = False
        kill_bg = False
        stop_all = False
        refs: List[str] = []
        for a in args:
            al = a.lower()
            if al in ("tree", "--tree", "-t"):
                stop_tree = True
            elif al in ("kill", "--kill", "-k"):
                kill_bg = True
            elif al == "all":
                stop_all = True
            else:
                refs.append(a)

        if stop_all:
            watches = self.store.list_watches()
            trajs = self._safe_trajectories()
            stopped: List[str] = []
            for w in watches:
                cid = w["conv_id"]
                t_status = str((trajs.get(cid) or {}).get("status") or "")
                waiting = extract_waiting_interaction(trajs.get(cid) or {})
                try:
                    c = self.ag.get_conversation(cid)
                    rstate = conv_run_state(c)
                    title = conv_display_title(c)
                except Exception:
                    rstate = w.get("last_run_state") or ""
                    title = w.get("title") or cid[:8]
                if rstate == "RUN_STATE_RUNNING" or t_status == "CASCADE_RUN_STATUS_RUNNING" or waiting:
                    if stop_tree:
                        self.ag.force_stop_cascade_tree(cid)
                    else:
                        self.ag.cancel_cascade_invocation(cid, kill_background_tasks=kill_bg)
                    self._clear_pending_state(cid)
                    self.store.update_watch_cursor(
                        cid, int(w["byte_offset"]), int(w["last_step_index"]), "RUN_STATE_IDLE", title=title
                    )
                    stopped.append(f"**{title}** (`{cid[:8]}`)")
            if not stopped:
                self.feishu.send_text(self.owner_oid, "当前监听的会话均为空闲状态，无需打断。")
            else:
                self.feishu.send_markdown(self.owner_oid, "🛑 已打断以下会话：\n- " + "\n- ".join(stopped))
            return

        explicit_ref = refs[0] if refs else ""
        cid, _, err = self._resolve_target_conv(parent_id=parent_id, explicit_ref=explicit_ref)
        if not cid:
            self.feishu.send_text(self.owner_oid, err)
            return

        conv = self.ag.get_conversation(cid)
        title, _, _, _ = self._ensure_watched(cid, conv)
        if stop_tree:
            res = self.ag.force_stop_cascade_tree(cid)
            extra = ""
            n_sub = len(res.get("stoppedConversationIds") or [])
            if n_sub > 1:
                extra = f"（含子会话共 {n_sub} 个）"
            mode_lbl = f"已强制停止会话树{extra}"
        else:
            self.ag.cancel_cascade_invocation(cid, kill_background_tasks=kill_bg)
            mode_lbl = "已打断会话（含后台任务）" if kill_bg else "已打断会话"

        self._clear_pending_state(cid)
        w = self.store.get_watch(cid)
        if w:
            self.store.update_watch_cursor(
                cid, int(w["byte_offset"]), int(w["last_step_index"]), "RUN_STATE_IDLE", title=title
            )
        self._send_and_route(f"🛑 {mode_lbl}：**{title}** (`{cid[:8]}`)（当前状态：⚪ 空闲）。", conv_id=cid)

    def _cmd_steer_or_queue(self, rest: str, steer: bool, parent_id: str = "") -> None:
        verb = "/steer" if steer else "/queue"
        if not rest:
            self.feishu.send_text(
                self.owner_oid,
                f"用法：`{verb} <引导内容>` 或 `{verb} <编号|ID> :: <引导内容>`",
            )
            return

        explicit_ref = ""
        text = rest
        if "::" in rest:
            left, right = rest.split("::", 1)
            if left.strip() and right.strip():
                explicit_ref = left.strip()
                text = right.strip()

        cid, routed_by_reply, err = self._resolve_target_conv(parent_id=parent_id, explicit_ref=explicit_ref)
        if not cid:
            self.feishu.send_text(self.owner_oid, err)
            return

        self._send_to_conv(
            cid,
            text,
            steer=steer,
            routed_by_reply=routed_by_reply,
            force_unblock=steer,
        )

    def _cmd_mode(self, args: List[str]) -> None:
        cur = self.delivery_mode()
        if not args:
            self.feishu.send_text(
                self.owner_oid,
                f"当前直接发消息的默认投递模式：`{cur}`\n"
                "- `steer`（默认）：会话运行中直接注入下一轮思考（NEXT_INVOCATION）\n"
                "- `queue`：等待会话空闲后再发送（WHEN_IDLE）\n"
                "用法：`/mode steer` 或 `/mode queue`",
            )
            return
        m = args[0].strip().lower()
        if m not in ("steer", "queue"):
            self.feishu.send_text(self.owner_oid, "用法：`/mode steer` 或 `/mode queue`")
            return
        self.store.set_kv("delivery_mode", m)
        lbl = "引导发言（Steer / NEXT_INVOCATION）" if m == "steer" else "空闲排队（Queue / WHEN_IDLE）"
        self.feishu.send_text(self.owner_oid, f"✅ 默认消息投递模式已切换为：`{m}` — {lbl}")

    def _cmd_pending(self, args: List[str], parent_id: str = "") -> None:
        if args or parent_id or self.active_conv_id():
            cid, _, err = self._resolve_target_conv(parent_id=parent_id, explicit_ref=args[0] if args else "")
            if not cid:
                self.feishu.send_text(self.owner_oid, err)
                return
            info = self._live_waiting_info(cid)
            if not info:
                self._clear_pending_state(cid)
                self.feishu.send_text(self.owner_oid, f"会话 `{cid[:8]}` 当前没有等待处理的交互卡片。")
                return
            conv = self.ag.get_conversation(cid)
            title, _, _, _ = self._ensure_watched(cid, conv)
            self._push_waiting_prompt(cid, title, info)
            return

        # No active session: scan all watched conversations
        trajs = self._safe_trajectories()
        found = 0
        for w in self.store.list_watches():
            cid = w["conv_id"]
            info = extract_waiting_interaction(trajs.get(cid) or {})
            if info:
                title = w.get("title") or cid[:8]
                self._push_waiting_prompt(cid, title, info)
                found += 1
        if not found:
            self.feishu.send_text(self.owner_oid, "当前所有监听会话均无待处理交互卡片。")

    def _cmd_ans(self, rest: str, parent_id: str = "") -> None:
        if not rest:
            self.feishu.send_text(self.owner_oid, "用法：`/ans <选项编号或文本>`（多题用 `;` 分隔，如 `/ans 1; 1; 1`，或 `/ans cancel`）")
            return
        cid, _, err = self._resolve_target_conv(parent_id=parent_id)
        if not cid:
            self.feishu.send_text(self.owner_oid, err)
            return
        info = self._live_waiting_info(cid)
        if not info:
            self._clear_pending_state(cid)
            self.feishu.send_text(self.owner_oid, f"会话 `{cid[:8]}` 当前没有等待确认/选择的交互卡片；如需引导请直接发 `/steer <内容>`。")
            return
        self._submit_interaction_response(cid, info, rest, allow_free_text_ask=True)

    def _cmd_confirm_decision(self, decision_text: str, parent_id: str = "") -> None:
        cid, _, err = self._resolve_target_conv(parent_id=parent_id)
        if not cid:
            self.feishu.send_text(self.owner_oid, err)
            return
        info = self._live_waiting_info(cid)
        if not info:
            self._clear_pending_state(cid)
            self.feishu.send_text(self.owner_oid, f"会话 `{cid[:8]}` 当前没有等待确认的卡片。")
            return
        self._submit_interaction_response(cid, info, decision_text, allow_free_text_ask=False)

    def _cmd_tail(self, args: List[str], parent_id: str = "") -> None:
        doc_tokens = {"doc", "docs", "file", "files", "plan", "artifact", "artifacts"}
        # Subcommand form: `/tail doc [selector]` or `/tail <conv_ref> doc [selector]`
        if args and args[0].lower() in doc_tokens:
            self._cmd_tail_docs(args[1:], parent_id=parent_id, explicit_conv="")
            return
        if len(args) >= 2 and args[1].lower() in doc_tokens:
            self._cmd_tail_docs(args[2:], parent_id=parent_id, explicit_conv=args[0])
            return

        explicit_ref = ""
        count = 1
        if len(args) >= 1:
            explicit_ref = args[0]
        if len(args) >= 2 and args[1].isdigit():
            count = max(1, min(int(args[1]), 5))
        cid, _, err = self._resolve_target_conv(parent_id=parent_id, explicit_ref=explicit_ref)
        if not cid:
            self.feishu.send_text(self.owner_oid, err)
            return
        conv = self.ag.get_conversation(cid)
        is_archived, _, _ = self.cleanup_if_archived(cid, conv)
        if is_archived:
            title = conv_display_title(conv)
            self.feishu.send_text(
                self.owner_oid,
                f"📦 会话 **{title}** (`{cid[:8]}`) 已归档，无法开启监听；请先 `/unarchive {cid[:8]}` 或 `/use {cid[:8]}` 恢复。",
            )
            return
        title = conv_display_title(conv)
        msgs = self.ag.tail_assistant_messages(cid, count=count)
        arts = self.ag.list_conversation_artifacts(cid, user_facing_only=True)
        if not isinstance(arts, list):
            arts = []

        if not msgs and not arts:
            self.feishu.send_text(self.owner_oid, f"会话 **{title}** (`{cid[:8]}`) 暂无已完成的 Agent 回复或 Plan 文档。")
            return
        if not msgs and arts:
            md = format_artifact_markdown(title, cid, arts[0], is_update=False)
            self._send_with_attachments_and_route(md, [arts[0]["path"]], conv_id=cid)
            return

        blocks = [f"### Step {m['step_index']}\n{m['content']}" for m in msgs]
        header = f"**📜 最近 {len(msgs)} 条回复 · {title} (`{cid[:8]}`)**"
        body = f"{header}\n\n" + "\n\n---\n\n".join(blocks)
        if arts:
            art_items = "、".join(f"`{i}.` `{a['name']}` ({format_bytes(int(a.get('size_bytes') or 0))})" for i, a in enumerate(arts[:5], start=1))
            body += f"\n\n> 📚 本会话文档（共 {len(arts)} 份）：{art_items} · 发 `/tail doc` 发送摘要与 `.md` 文件"
        self._send_and_route(
            body,
            conv_id=cid,
            filename_prefix=f"tail_{cid[:8]}",
            summary_header=header,
        )

    def _cmd_tail_docs(self, doc_args: List[str], parent_id: str = "", explicit_conv: str = "") -> None:
        selector = doc_args[0].strip() if doc_args else ""
        cid, _, err = self._resolve_target_conv(parent_id=parent_id, explicit_ref=explicit_conv)
        if not cid:
            self.feishu.send_text(self.owner_oid, err)
            return

        conv = self.ag.get_conversation(cid)
        is_archived, _, _ = self.cleanup_if_archived(cid, conv)
        if is_archived:
            title = conv_display_title(conv)
            self.feishu.send_text(
                self.owner_oid,
                f"📦 会话 **{title}** (`{cid[:8]}`) 已归档，无法开启监听；请先 `/unarchive {cid[:8]}` 或 `/use {cid[:8]}` 恢复。",
            )
            return
        title = conv_display_title(conv)
        arts = self.ag.list_conversation_artifacts(cid, user_facing_only=True)
        if not isinstance(arts, list) or not arts:
            self.feishu.send_text(self.owner_oid, f"会话 **{title}** (`{cid[:8]}`) 暂无 Plan / Artifact 文档。")
            return

        chosen: List[Dict[str, Any]] = []
        low_sel = selector.lower()
        if not low_sel and len(arts) == 1:
            chosen = [arts[0]]
        elif low_sel in ("latest", "last"):
            chosen = [arts[0]]
        elif low_sel == "all":
            chosen = arts[:5]
        elif low_sel.isdigit():
            idx = int(low_sel)
            if 1 <= idx <= len(arts):
                chosen = [arts[idx - 1]]
            else:
                self.feishu.send_text(
                    self.owner_oid,
                    f"文档编号 `{idx}` 超出范围（会话 `{cid[:8]}` 共 {len(arts)} 份文档），请发 `/tail doc` 查看列表。",
                )
                return
        elif low_sel:
            matches = [a for a in arts if low_sel in str(a.get("name") or "").lower()]
            if matches:
                chosen = [matches[0]]
            else:
                self.feishu.send_text(
                    self.owner_oid,
                    f"会话 `{cid[:8]}` 中找不到包含 `{selector}` 的文档，请发 `/tail doc` 查看列表。",
                )
                return

        if chosen:
            for art in chosen:
                md = format_artifact_markdown(title, cid, art, is_update=False)
                self._send_with_attachments_and_route(md, [art["path"]], conv_id=cid)
            return

        lines = [f"**📚 会话 Plan / Artifact 列表 · {title} (`{cid[:8]}`，共 {len(arts)} 份)**"]
        for i, a in enumerate(arts, start=1):
            tag = "📋待确认" if a.get("request_feedback") else "📄文档"
            sz = format_bytes(int(a.get("size_bytes") or 0))
            summ = str(a.get("summary") or "").replace("\n", " ").strip()
            summ_part = f"\n  · {summ[:90]}{'...' if len(summ) > 90 else ''}" if summ else ""
            lines.append(f"`{i}.` {tag} **`{a['name']}`**（`{sz}`）{summ_part}")
        lines.append("\n> 发 `/tail doc 1` 或 `/tail doc latest` 获取摘要与 `.md` 文件；发 `/tail doc all` 依次发送最近 5 份")
        self._send_and_route("\n".join(lines), conv_id=cid)

    def _cmd_archive(self, args: List[str], archived: bool) -> None:
        if not args:
            verb = "/archive" if archived else "/unarchive"
            self.feishu.send_text(self.owner_oid, f"用法：`{verb} <编号|ID前缀>`")
            return
        cid, err = self._resolve_conv_ref(args[0])
        if not cid:
            self.feishu.send_text(self.owner_oid, err)
            return
        conv = self.ag.update_conversation(cid, archived=archived)
        title = conv_display_title(conv)
        if archived:
            self.store.remove_watch(cid)
            if self.active_conv_id() == cid:
                self.store.delete_kv("active_conv_id")
            self.feishu.send_text(self.owner_oid, f"📦 已归档会话：**{title}** (`{cid[:8]}`)，并已解除监听与锁定。")
        else:
            self.feishu.send_text(self.owner_oid, f"♻️ 已恢复会话：**{title}** (`{cid[:8]}`)，发 `/use {cid[:8]}` 可重新接入。")

    def _cmd_rename(self, rest: str) -> None:
        parts = rest.split(None, 1)
        if len(parts) < 2 or not parts[1].strip():
            self.feishu.send_text(self.owner_oid, "用法：`/rename <编号|ID前缀> <新标题>`")
            return
        cid, err = self._resolve_conv_ref(parts[0])
        if not cid:
            self.feishu.send_text(self.owner_oid, err)
            return
        new_title = parts[1].strip()
        self.ag.update_conversation(cid, title=new_title)
        w = self.store.get_watch(cid)
        if w:
            self.store.update_watch_cursor(
                cid, int(w["byte_offset"]), int(w["last_step_index"]), w["last_run_state"], title=new_title
            )
        self.feishu.send_text(self.owner_oid, f"✏️ 会话 `{cid[:8]}` 已重命名为：**{new_title}**")

    def _cmd_projects(self) -> None:
        projs = self.projects_loader()
        if not projs:
            self.feishu.send_text(self.owner_oid, "未在本机发现 Antigravity 工作区项目。")
            return
        cur = self.default_project_id()
        lines = []
        for i, p in enumerate(projs, start=1):
            mark = " ✅" if p["id"] == cur else ""
            folders = ", ".join(p.get("folders") or []) or "(无绑定文件夹)"
            lines.append(f"`{i}.` **{p['name']}**{mark} (`{p['id'][:8]}`) — `{folders}`")
        self._send_markdown_global(
            "**📁 本机 Antigravity 项目**\n" + "\n".join(lines) + "\n\n> 发 `/proj <名称或编号>` 切换 `/new` 的默认项目",
            filename_prefix="projects",
        )

    def _cmd_set_project(self, args: List[str]) -> None:
        if not args:
            self._cmd_projects()
            return
        key = args[0].strip()
        projs = self.projects_loader()
        chosen = None
        if key.isdigit() and 1 <= int(key) <= len(projs):
            chosen = projs[int(key) - 1]
        else:
            for p in projs:
                if p["name"].lower() == key.lower() or p["id"].lower().startswith(key.lower()):
                    chosen = p
                    break
        if not chosen:
            self.feishu.send_text(self.owner_oid, f"找不到项目 `{key}`，请发 `/proj` 查看可用列表。")
            return
        self.store.set_kv("default_project_id", chosen["id"])
        self.feishu.send_text(self.owner_oid, f"✅ 默认新建会话项目已切换为：**{chosen['name']}** (`{chosen['id'][:8]}`)")

    def _cmd_model(self, args: List[str]) -> None:
        if not args:
            self.feishu.send_text(
                self.owner_oid,
                f"当前远程消息模型覆盖：`{self.chat_model()}`\n用法：`/model inherit|flash_lite|flash|pro|<model_id>`",
            )
            return
        m = args[0].strip()
        self.store.set_kv("chat_model", m)
        self.feishu.send_text(self.owner_oid, f"✅ 远程消息模型已设为：`{m}`")

    def _resolve_skills_context(self, parent_id: str = "") -> Tuple[Optional[str], str, List[str], str]:
        """Resolve (target_conv_id, project_name, workspace_folders, context_label) for /skills."""
        target_cid: Optional[str] = None
        proj_id = ""

        if parent_id:
            pend = self.store.get_pending_interaction_by_msg(parent_id)
            if pend and pend.get("conv_id"):
                target_cid = str(pend["conv_id"])
            else:
                routed = self.store.lookup_msg_route(parent_id)
                if routed:
                    target_cid = routed
        if not target_cid:
            active = self.active_conv_id()
            if active:
                target_cid = active

        if target_cid:
            w = self.store.get_watch(target_cid)
            if w and w.get("project_id"):
                proj_id = str(w["project_id"])
            else:
                try:
                    conv = self.ag.get_conversation(target_cid)
                    proj_id = str((conv.get("metadata") or {}).get("projectId") or "")
                except Exception:
                    proj_id = ""

        used_default = False
        if not proj_id:
            proj_id = self.default_project_id()
            used_default = bool(proj_id)

        projs = self.projects_loader()
        proj_name = ""
        folders: List[str] = []
        for p in projs:
            if p.get("id") == proj_id:
                proj_name = str(p.get("name") or "")
                folders = list(p.get("folders") or [])
                break

        if proj_name:
            ctx_lbl = f"{'默认项目' if used_default else '当前项目'} `{proj_name}`"
        elif proj_id:
            ctx_lbl = f"项目 `{proj_id[:8]}`"
        else:
            ctx_lbl = "仅全局（未绑定项目）"
        return target_cid, proj_name, folders, ctx_lbl

    @staticmethod
    def _format_skill_cmd(name: str) -> Tuple[str, bool]:
        raw_cmd = f"/{name}"
        collides = raw_cmd.lower() in BRIDGE_COMMANDS
        return (f"//{name}" if collides else raw_cmd), collides

    @staticmethod
    def _compact_skill_desc(desc: str, limit: int = 68) -> str:
        s = " ".join((desc or "").split())
        if not s:
            return ""
        if len(s) <= limit:
            return s
        return s[: max(1, limit - 3)].rstrip() + "..."

    def _format_skill_row(self, sk: Dict[str, Any], show_scope_tag: bool = False) -> str:
        name = str(sk.get("name") or "")
        cmd_txt, collides = self._format_skill_cmd(name)
        badges: List[str] = []
        if sk.get("disable_model_invocation"):
            badges.append("🔒仅手动")
        if collides:
            badges.append("双斜杠透传")
        scope = str(sk.get("scope") or "")
        source = str(sk.get("source") or "")
        if show_scope_tag:
            if scope == "workspace":
                badges.append(f"项目:{source}" if source else "项目")
            elif scope == "global":
                badges.append("全局")
            elif scope == "plugin":
                badges.append(f"插件:{source}" if source else "插件")
            elif scope == "builtin":
                badges.append("内置")
        elif scope == "plugin" and source:
            badges.append(source)

        badge_str = f"（{' · '.join(badges)}）" if badges else ""
        desc = self._compact_skill_desc(str(sk.get("description") or ""))
        desc_part = f" — {desc}" if desc else ""
        return f"- `{cmd_txt}`{badge_str}{desc_part}"

    def _cmd_skills(self, args: List[str], parent_id: str = "") -> None:
        target_cid, proj_name, folders, ctx_lbl = self._resolve_skills_context(parent_id=parent_id)
        all_skills = self.skills_loader(
            workspace_folders=folders,
            project_name=proj_name,
            include_builtin=True,
        )

        raw_query = " ".join(args).strip()
        low_query = raw_query.lower()

        if low_query and low_query not in ("all", "-a", "--all", "builtin", "built-in"):
            norm_name = low_query.lstrip("/")
            exact = next(
                (
                    s
                    for s in all_skills
                    if str(s.get("name") or "").lower() == norm_name
                    or str(s.get("dir_name") or "").lower() == norm_name
                ),
                None,
            )
            if exact:
                name = str(exact.get("name") or "")
                cmd_txt, collides = self._format_skill_cmd(name)
                scope = str(exact.get("scope") or "")
                source = str(exact.get("source") or "")
                if scope == "workspace":
                    scope_lbl = f"📁 项目 `{source}`（仅该工作区会话自动可见）"
                elif scope == "global":
                    scope_lbl = "🌐 全局（跨项目可用）"
                elif scope == "plugin":
                    scope_lbl = f"🧩 插件 `{source}`（跨项目可用）"
                else:
                    scope_lbl = "⚙️ 内置（跨项目可用）"

                dmi = bool(exact.get("disable_model_invocation"))
                mode_lbl = (
                    "🔒 仅显式调用（`disable-model-invocation: true`，不注入默认列表）"
                    if dmi
                    else "✅ 常规（自动匹配或 `/<name>` 显式调用均可）"
                )
                path_str = str(exact.get("path") or "")
                desc = " ".join(str(exact.get("description") or "").split())
                if len(desc) > 500:
                    desc = desc[:497] + "..."

                lines = [
                    f"**🧩 Skill 详情 · `{cmd_txt}`**",
                    f"- **作用域**：{scope_lbl}",
                    f"- **触发模式**：{mode_lbl}",
                    f"- **路径**：`{path_str}`",
                ]
                if desc:
                    lines.append(f"- **说明**：{desc}")
                collide_note = "（与 Bridge 指令重名，已改用 `//` 强制透传）" if collides else ""
                if dmi:
                    lines.append(f"- **调用方式**{collide_note}：")
                    lines.append(f"  · 短命令：`{cmd_txt} <你的任务>`")
                    lines.append(f"  · 最稳妥（带路径）：`请读取并按 {path_str} 执行：<你的任务>`")
                else:
                    lines.append(f"- **调用方式**{collide_note}：`{cmd_txt} <你的任务>`")
                self._send_and_route("\n".join(lines), conv_id=target_cid)
                return

            tokens = [t.lstrip("/") for t in low_query.split() if t.lstrip("/")]
            matches: List[Dict[str, Any]] = []
            for sk in all_skills:
                hay = " ".join(
                    [
                        str(sk.get("name") or ""),
                        str(sk.get("dir_name") or ""),
                        str(sk.get("source") or ""),
                        str(sk.get("description") or ""),
                    ]
                ).lower()
                if all(tok in hay for tok in tokens):
                    matches.append(sk)

            if not matches:
                self.feishu.send_text(
                    self.owner_oid,
                    f"未找到匹配 `{raw_query}` 的 Skill（上下文：{ctx_lbl}）。\n"
                    "- 发 `/skills` 查看项目/全局/插件 Skills，或 `/skills all` 查看全部（含内置）。",
                )
                return

            shown = matches[:25]
            lines = [f"**🔍 匹配 `{raw_query}` 的 Skills（共 {len(matches)} 个 · {ctx_lbl}）**\n"]
            for sk in shown:
                lines.append(self._format_skill_row(sk, show_scope_tag=True))
            if len(matches) > len(shown):
                lines.append(f"\n> 仅显示前 {len(shown)} 项，请输入更精确的关键词。")
            lines.append("\n> 发 `/skills <完整名>` 可查看 `SKILL.md` 路径与精确调用方式")
            self._send_and_route("\n".join(lines), conv_id=target_cid)
            return

        include_builtin = low_query in ("all", "-a", "--all", "builtin", "built-in")
        only_builtin = low_query in ("builtin", "built-in")

        ws_skills = [s for s in all_skills if s.get("scope") == "workspace"]
        global_skills = [s for s in all_skills if s.get("scope") == "global"]
        plugin_skills = [s for s in all_skills if s.get("scope") == "plugin"]
        builtin_skills = [s for s in all_skills if s.get("scope") == "builtin"]

        sections: List[str] = []
        total_shown = 0

        if not only_builtin:
            if ws_skills:
                ws_hdr = f"**📁 项目 Skills（{proj_name or '工作区'} · {len(ws_skills)}）**"
                sections.append(ws_hdr + "\n" + "\n".join(self._format_skill_row(s) for s in ws_skills))
                total_shown += len(ws_skills)
            if global_skills:
                sections.append(
                    f"**🌐 全局 Skills（{len(global_skills)}）**\n"
                    + "\n".join(self._format_skill_row(s) for s in global_skills)
                )
                total_shown += len(global_skills)
            if plugin_skills:
                sections.append(
                    f"**🧩 插件 Skills（{len(plugin_skills)}）**\n"
                    + "\n".join(self._format_skill_row(s) for s in plugin_skills)
                )
                total_shown += len(plugin_skills)

        if include_builtin and builtin_skills:
            sections.append(
                f"**⚙️ 内置 Skills（{len(builtin_skills)}）**\n"
                + "\n".join(self._format_skill_row(s) for s in builtin_skills)
            )
            total_shown += len(builtin_skills)

        if not sections:
            self.feishu.send_text(
                self.owner_oid,
                f"当前上下文（{ctx_lbl}）下未发现可用 Skills。发 `/skills all` 可查看内置 Skills。",
            )
            return

        has_dmi = any(
            s.get("disable_model_invocation")
            for s in (builtin_skills if only_builtin else (all_skills if include_builtin else ws_skills + global_skills + plugin_skills))
        )
        footer_parts = ["直接发 `/<skill名> <任务>` 透传调用", "发 `/skills <名或词>` 查路径与详情"]
        if not include_builtin and builtin_skills:
            footer_parts.append(f"另有 `{len(builtin_skills)}` 个内置 Skill（发 `/skills all` 查看）")
        if has_dmi:
            footer_parts.append("`🔒仅手动` 不会自动加载，建议用 `/skills <名>` 获取完整路径调用")

        title_tag = "内置 Skills" if only_builtin else ("全部可用 Skills" if include_builtin else "可用 Skills")
        header = f"**🧰 Antigravity {title_tag}（共 {total_shown} 个 · {ctx_lbl}）**\n\n"
        body = header + "\n\n".join(sections) + "\n\n> " + " · ".join(footer_parts)
        self._send_and_route(body, conv_id=target_cid)

    # ---------- Jira (0-Token Script) & RA Task Pipeline Launcher ----------

    def _ra_cfg(self) -> Dict[str, Any]:
        raw = self.cfg.get("ra_pipeline")
        return raw if isinstance(raw, dict) else {}

    def _resolve_ra_script(self, cfg_key: str, script_name: str) -> Optional[Path]:
        configured = str(self._ra_cfg().get(cfg_key) or "").strip()
        candidates: List[Path] = []
        if configured:
            candidates.append(Path(configured))
        candidates.append(
            Path.home() / ".gemini" / "config" / "plugins" / "ra-task-pipeline" / "scripts" / script_name
        )
        for p in candidates:
            if p.is_file():
                return p
        return None

    def _resolve_ra_jira_script(self) -> Optional[Path]:
        return self._resolve_ra_script("jira_query_script", "jira_query.py")

    def _resolve_ra_coord_script(self) -> Optional[Path]:
        return self._resolve_ra_script("coord_script", "ra_coord.py")

    def _resolve_ra_skill_path(self, issue_resp: Optional[Dict[str, Any]] = None) -> str:
        configured = str(self._ra_cfg().get("skill_path") or "").strip()
        if configured:
            return configured
        from_script = str((issue_resp or {}).get("skill_path") or "").strip()
        if from_script:
            return from_script
        return str(
            Path.home()
            / ".gemini"
            / "config"
            / "plugins"
            / "ra-task-pipeline"
            / "skills"
            / "ra-task-flow"
            / "SKILL.md"
        )

    def _resolve_ra_project_id(self, issue_resp: Optional[Dict[str, Any]] = None) -> Optional[str]:
        configured = str(self._ra_cfg().get("project_id") or "").strip()
        if configured:
            return configured
        from_script = str((issue_resp or {}).get("zero_project_id") or "").strip()
        if from_script:
            return from_script
        return self.default_project_id() or None

    def _resolve_ra_default_model(self) -> str:
        m = str(self._ra_cfg().get("default_model") or "").strip()
        return m or _DEFAULT_RA_MODEL

    def _run_ra_json_script(
        self,
        script: Optional[Path],
        cli_args: List[str],
        *,
        label: str,
        missing_msg: str,
    ) -> Dict[str, Any]:
        if not script:
            return {"ok": False, "error": missing_msg}
        timeout = max(5, int(self._ra_cfg().get("script_timeout_sec", 25) or 25))
        cmd = [sys.executable, str(script), *cli_args, "--json"]
        try:
            r = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"{label}脚本执行超时（>{timeout}s），请稍后重试。"}
        except OSError as ex:
            return {"ok": False, "error": f"执行{label}脚本失败：{ex}"}

        raw_out = (r.stdout or "").strip()
        parsed: Optional[Dict[str, Any]] = None
        if raw_out:
            try:
                obj = json.loads(raw_out)
                if isinstance(obj, dict):
                    parsed = obj
            except json.JSONDecodeError:
                s = raw_out.find("{")
                e = raw_out.rfind("}")
                if s >= 0 and e > s:
                    try:
                        obj = json.loads(raw_out[s : e + 1])
                        if isinstance(obj, dict):
                            parsed = obj
                    except json.JSONDecodeError:
                        parsed = None
        if parsed is not None:
            return parsed
        detail = (r.stderr or raw_out or f"exit code {r.returncode}").strip()[:300]
        return {"ok": False, "error": f"{label}脚本返回异常：{detail}"}

    def _run_ra_jira_query(self, cli_args: List[str]) -> Dict[str, Any]:
        if self.ra_query_runner is not None:
            return self.ra_query_runner(list(cli_args))
        return self._run_ra_json_script(
            self._resolve_ra_jira_script(),
            cli_args,
            label="Jira 查询",
            missing_msg="未找到 `ra-task-pipeline` 的纯脚本 `jira_query.py`，请确认插件已安装或检查 `config.json` 的 `ra_pipeline.jira_query_script`。",
        )

    def _run_ra_coord_board(self, cli_args: List[str]) -> Dict[str, Any]:
        if self.coord_board_runner is not None:
            return self.coord_board_runner(["board", *cli_args])
        return self._run_ra_json_script(
            self._resolve_ra_coord_script(),
            ["board", *cli_args],
            label="协调器看板",
            missing_msg="未找到 `ra-task-pipeline` 的 `ra_coord.py`，请确认插件已安装或检查 `config.json` 的 `ra_pipeline.coord_script`。",
        )

    def _cmd_coord(self, args: List[str]) -> None:
        if args and args[0].lower() in ("help", "-h", "--help"):
            self.feishu.send_markdown(
                self.owner_oid,
                "**🧭 `/coord` 全局调度看板用法（0 Token）**\n"
                "- `/coord` — 查看守护进程、活跃租约/队列、活跃任务，及近期 6 条租约流转与异常保底调度事件\n"
                "- `/coord <N>` — 调整近期事件显示条数（1~25）\n"
                "- `/coord all [N]` — 同时包含已关闭/归档的任务",
            )
            return

        include_closed = False
        event_limit = 6
        for a in args:
            low = a.lower()
            if low in ("all", "-a", "--all"):
                include_closed = True
            elif a.isdigit():
                event_limit = max(1, min(int(a), 25))

        cli_args = ["--events", str(event_limit)]
        if include_closed:
            cli_args.append("--include-closed")

        board = self._run_ra_coord_board(cli_args)
        if board.get("ok") is False or "daemon" not in board:
            self.feishu.send_text(
                self.owner_oid,
                f"⚠️ {board.get('error') or '读取 RA Coordinator 看板失败'}",
            )
            return
        self._send_markdown_global(
            format_coord_board_markdown(board, event_limit=event_limit, include_closed=include_closed),
            filename_prefix="coord_board",
        )

    def _resolve_jira_ref(self, token: str) -> Tuple[Optional[str], str]:
        ref = (token or "").strip()
        if not ref:
            return None, "缺少 Jira 单号或编号，请先发 `/jira` 查看列表。"
        key = extract_jira_key(ref)
        if key:
            return key, ""
        if ref.isdigit():
            idx = int(ref)
            cached = self.store.get_kv_json("last_jira_items", []) or []
            if 1 <= idx <= len(cached):
                item = cached[idx - 1]
                k = str(item.get("key") or "").strip().upper() if isinstance(item, dict) else str(item).strip().upper()
                if k:
                    return k, ""
            if cached:
                return (
                    None,
                    f"编号 `{idx}` 超出最近 `/jira` 列表范围（当前共 {len(cached)} 条）。\n"
                    "- 请先发 `/jira` 刷新编号，或直接输入完整单号（如 `RA-12345`）。",
                )
            return None, "当前暂无缓存的 `/jira` 编号列表，请先发 `/jira` 查询，或直接输入完整单号（如 `RA-12345`）。"
        return None, f"无法识别 Jira 目标 `{ref}`，请输入 `/jira` 短编号、单号（如 `RA-12345`）或 Jira 链接。"

    def _check_live_active_ra_session(self, issue: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        pipe = issue.get("pipeline") or {}
        act = pipe.get("active_task")
        if not isinstance(act, dict) or not act:
            return None
        cid = str(act.get("conv_id") or "").strip()
        if not cid:
            return None
        run_state = ""
        waiting_kind = ""
        title = str(act.get("title") or "")
        try:
            conv = self.ag.get_conversation(cid)
            if bool((conv.get("annotations") or {}).get("archived", False)):
                return None
            run_state = conv_run_state(conv)
            title = conv_display_title(conv)
            waiting = self._live_waiting_info(cid)
            if waiting:
                waiting_kind = str(waiting.get("kind") or "")
        except AntigravityError as ex:
            msg = str(ex).lower()
            if "404" in msg or "not_found" in msg or "not found" in msg:
                return None
            # Transient error: trust coordinator status conservatively
            run_state = "RUN_STATE_RUNNING" if str(act.get("status") or "").upper() == "ACTIVE" else "RUN_STATE_IDLE"
        except Exception:
            run_state = "RUN_STATE_RUNNING" if str(act.get("status") or "").upper() == "ACTIVE" else "RUN_STATE_IDLE"

        return {
            "conv_id": cid,
            "task_id": str(act.get("task_id") or ""),
            "phase": str(act.get("phase") or ""),
            "status": str(act.get("status") or ""),
            "lease_mode": str(act.get("lease_mode") or ""),
            "run_state": run_state,
            "waiting_kind": waiting_kind,
            "title": title,
        }

    def _cmd_jira(self, args: List[str]) -> None:
        default_proj = str(self._ra_cfg().get("default_jira_project") or "RA").strip() or "RA"
        if args and args[0].lower() in ("help", "-h", "--help"):
            self.feishu.send_markdown(
                self.owner_oid,
                "**🎫 `/jira` 0-Token 查单用法**\n"
                "- `/jira [N]` — 分配给我且未完成（默认最多 15 条）\n"
                "- `/jira related [N]` — 与我相关（经办人/报告人/关注者）且未完成\n"
                "- `/jira all [N]` — 分配给我（含已完成，按更新时间倒序）\n"
                "- `/jira reported [N]` / `/jira watched [N]` — 我报告 / 我关注的未完成单\n"
                "- `/jira <RA-12345|URL>` 或 `/jira info <编号>` — 查看单条 Jira 详情与本地流水线状态\n"
                "- `/jira <关键词>` — 在项目 `RA` 中按标题/描述检索\n\n"
                "> 查完后可直接发 `/ra <编号|单号> [补充说明]` 一键新建会话开工。",
            )
            return

        # Single issue detail by explicit subcommand: `/jira info|detail|show <num|key|url>`
        if args and args[0].lower() in ("info", "detail", "show", "get"):
            if len(args) < 2:
                self.feishu.send_text(self.owner_oid, "用法：`/jira info <编号|RA-12345|URL>`")
                return
            jira_key, err = self._resolve_jira_ref(args[1])
            if not jira_key:
                self.feishu.send_text(self.owner_oid, err)
                return
            res = self._run_ra_jira_query(["issue", jira_key])
            if not res.get("ok"):
                self.feishu.send_text(self.owner_oid, f"⚠️ {res.get('error') or '查询 Jira 详情失败'}")
                return
            self._send_markdown_global(format_jira_issue_markdown(res), filename_prefix=f"jira_{jira_key}")
            return

        # Direct single issue detail: `/jira RA-12345` or `/jira https://.../browse/RA-12345`
        if len(args) == 1:
            direct_key = extract_jira_key(args[0])
            if direct_key:
                res = self._run_ra_jira_query(["issue", direct_key])
                if not res.get("ok"):
                    self.feishu.send_text(self.owner_oid, f"⚠️ {res.get('error') or '查询 Jira 详情失败'}")
                    return
                self._send_markdown_global(format_jira_issue_markdown(res), filename_prefix=f"jira_{direct_key}")
                return

        scope = "mine"
        limit = 15
        query_kw = ""

        if not args:
            pass
        elif len(args) == 1 and args[0].isdigit() and 1 <= int(args[0]) <= 50:
            limit = int(args[0])
        elif args[0].lower() in _JIRA_LIST_SCOPES:
            scope = args[0].lower()
            if len(args) >= 2 and args[1].isdigit():
                limit = max(1, min(int(args[1]), 50))
        elif args[0].lower() in ("search", "find", "q"):
            scope = "search"
            query_kw = " ".join(args[1:]).strip()
            if not query_kw:
                self.feishu.send_text(self.owner_oid, "用法：`/jira search <关键词>` 或直接 `/jira <关键词>`")
                return
        else:
            scope = "search"
            query_kw = " ".join(args).strip()

        cli_args = ["list", "--scope", scope, "--project", default_proj, "--limit", str(limit)]
        if query_kw:
            cli_args.extend(["--query", query_kw])

        res = self._run_ra_jira_query(cli_args)
        if not res.get("ok"):
            self.feishu.send_text(self.owner_oid, f"⚠️ {res.get('error') or '查询 Jira 列表失败'}")
            return

        issues = res.get("issues") or []
        cached_items = [
            {
                "key": str(it.get("key") or ""),
                "summary": str(it.get("summary") or ""),
                "issuetype": str(it.get("issuetype") or ""),
                "status": str(it.get("status") or ""),
                "url": str(it.get("url") or ""),
            }
            for it in issues
            if it.get("key")
        ]
        self.store.set_kv_json("last_jira_items", cached_items)
        self._send_markdown_global(format_jira_list_markdown(res), filename_prefix=f"jira_list_{scope}")

    def _cmd_ra(self, rest: str) -> None:
        target_ref, extra_note, opts, parse_err = parse_ra_command(rest)
        if parse_err == "HELP":
            def_model = self._resolve_ra_default_model()
            self.feishu.send_markdown(
                self.owner_oid,
                "**🚀 `/ra` 一键新建会话并启动 `ra-task-flow`**\n"
                "- `/ra <编号|RA-12345|URL> [补充说明]` — 查验单号 → 新建 `Zero` 会话 → 注入 `/ra-task-flow` 技能开工\n"
                "- 可选参数：\n"
                "  · `--force` / `-f` — 忽略已有活跃会话拦截，强制新开会话\n"
                "  · `--bg` — 后台创建并自动监听，不切走当前 `/use` 挂载会话\n"
                f"  · `--model <m>` / `-m <m>` — 临时覆盖模型（默认 `{def_model}`）\n"
                "- 示例：`/ra 3` · `/ra RA-12345 先排查根因出方案，暂不改代码`",
            )
            return
        if parse_err or not target_ref:
            self.feishu.send_text(self.owner_oid, f"⚠️ {parse_err or '参数解析失败'}")
            return

        jira_key, ref_err = self._resolve_jira_ref(target_ref)
        if not jira_key:
            self.feishu.send_text(self.owner_oid, f"⚠️ {ref_err}")
            return

        # 0-Token preflight: validate Jira issue exists & check coordinator/workspace state
        issue_resp = self._run_ra_jira_query(["issue", jira_key])
        if not issue_resp.get("ok"):
            self.feishu.send_text(
                self.owner_oid,
                f"⚠️ 无法启动 `{jira_key}`：{issue_resp.get('error') or 'Jira 单号查询失败'}（未创建会话）。",
            )
            return

        issue = issue_resp.get("issue") or {}
        key = str(issue.get("key") or jira_key).strip().upper()
        url = str(issue.get("url") or "").strip()
        summary = " ".join(str(issue.get("summary") or "").split())

        # Active-session duplicate guard (unless --force)
        if not opts["force"]:
            active_sess = self._check_live_active_ra_session(issue)
            if active_sess:
                ecid = active_sess["conv_id"]
                short_ecid = ecid[:8]
                if active_sess["waiting_kind"]:
                    st_lbl = f"⏸️ 等待操作（`{active_sess['waiting_kind']}`）"
                elif active_sess["run_state"] == "RUN_STATE_RUNNING":
                    st_lbl = "🔵 运行中"
                else:
                    st_lbl = "⚪ 空闲"
                lease_part = f" · 租约 `{active_sess['lease_mode']}`" if active_sess["lease_mode"] else ""
                key_link = f"[{key}]({url})" if url else f"`{key}`"
                force_suffix = f" {extra_note}" if extra_note else ""
                md = (
                    f"⚠️ **`{key}` 已有活跃的流水线会话，已拦截重复启动**\n"
                    f"- **Jira**：{key_link} — {summary or '-'}\n"
                    f"- **已有会话**：{st_lbl} · 阶段 `{active_sess['phase']}`{lease_part} · 会话 `{short_ecid}`（任务 `{active_sess['task_id']}`）\n"
                    f"- **快捷操作**：\n"
                    f"  · 发 `/use {short_ecid}` 接入并监听该会话\n"
                    f"  · 发 `/status {short_ecid}` 或 `/tail {short_ecid}` 查看进度与最新回复\n"
                    f"  · 如确需强开新会话，发 `/ra --force {key}{force_suffix}`"
                )
                self._send_and_route(md, conv_id=ecid)
                return

        proj_id = self._resolve_ra_project_id(issue_resp)
        model = opts["model"] or self._resolve_ra_default_model()
        skill_path = self._resolve_ra_skill_path(issue_resp)

        conv_title = f"[{key}] {summary}" if summary else f"[{key}] RA Task"
        if len(conv_title) > 80:
            conv_title = conv_title[:77].rstrip() + "..."
        prompt = build_ra_task_prompt(issue, skill_path, extra_note=extra_note)

        conv = self.ag.create_conversation(
            project_id=proj_id,
            title=conv_title,
            model=model,
            prompt_text=prompt,
            tags=["feishu-bridge", "ra-task-pipeline", key],
        )
        cid = str(conv["id"])
        if not opts["bg"]:
            self.store.set_kv("active_conv_id", cid)
        self.store.upsert_watch(
            cid,
            title=conv_title,
            project_id=proj_id or "",
            byte_offset=0,
            last_step_index=-1,
            last_run_state="RUN_STATE_RUNNING",
            artifact_versions={},
        )

        proj_name = self._project_name_map().get(proj_id or "", proj_id[:8] if proj_id else "默认")
        key_link = f"[{key}]({url})" if url else f"`{key}`"
        pipe = issue.get("pipeline") or {}
        ws = pipe.get("workspace")
        ws_line = (
            f"\n- **已有工作区**：`{ws['task_dir']}`（阶段 `{ws.get('phase')}`，已提示新会话在阶段 0 自动接管）"
            if isinstance(ws, dict) and ws.get("task_dir")
            else ""
        )
        note_line = f"\n- **附加指令**：{extra_note}" if extra_note else ""
        mode_note = (
            "已开启后台实时监听（未切走当前挂载会话）；直接引用回复本消息即可引导该会话。"
            if opts["bg"]
            else "已自动锁定并开启实时监听；后续进展、Plan 文档与待决策卡片将自动推送至此。"
        )
        self._send_and_route(
            f"🚀 **已启动 `ra-task-flow` 新会话**\n"
            f"- **Jira**：{key_link} `[ {issue.get('issuetype') or '-'} · {issue.get('status') or '-'} ]` {summary or '-'}\n"
            f"- **会话**：**{conv_title}** (`{cid[:8]}`)\n"
            f"- **项目 / 模型**：`{proj_name}` · `{model}`"
            f"{ws_line}{note_line}\n\n"
            f"> {mode_note}",
            conv_id=cid,
        )

    def _collect_storage_text(self, gc_note: str = "") -> str:
        db_st = self.store.db_stats()
        att_cnt, att_bytes = dir_stats(self.data_dir / "attachments")
        doc_cnt, doc_bytes = dir_stats(self.data_dir / "docs")
        log_cnt = 0
        log_bytes = 0
        for d in self.log_dirs:
            c, b = dir_stats(d)
            log_cnt += c
            log_bytes += b
        last_gc = self.store.get_kv("last_gc_at")
        last_gc_str = fmt_ts(int(last_gc)) if last_gc and last_gc.isdigit() else "-"
        ret = self.cfg.get("retention") or {}
        return (
            (f"✅ {gc_note}\n\n" if gc_note else "")
            + "**🧹 Feishu Bridge 本机存储占用**\n"
            + f"- **SQLite**：`{round(db_st['db_bytes']/1024, 1)} KB`（watch={db_st['tables']['watched_conversations']}, routes={db_st['tables']['feishu_msg_routes']}, audit={db_st['tables']['audit_events']}）\n"
            + f"- **聊天附件/截图**：`{att_cnt}` 份 / `{round(att_bytes/1024, 1)} KB`（保留 {ret.get('attachments_days', 7)} 天，上限 {ret.get('attachments_max_mb', 200)} MB）\n"
            + f"- **导出的飞书文档**：`{doc_cnt}` 份 / `{round(doc_bytes/1024, 1)} KB`（保留 {ret.get('docs_days', 14)} 天，上限 {ret.get('docs_max_mb', 200)} MB）\n"
            + f"- **运行日志**：`{log_cnt}` 份 / `{round(log_bytes/1024, 1)} KB`（保留 {ret.get('logs_days', 14)} 天）\n"
            + f"- **上次自动清理**：`{last_gc_str}` · 发 `/gc dry-run` 预览或 `/gc run` 立即清理"
        )

    def _cmd_storage(self) -> None:
        self._send_markdown_global(self._collect_storage_text(), filename_prefix="gc_storage")

    def run_gc(self, dry_run: bool = False) -> Dict[str, Any]:
        ret = self.cfg.get("retention") or {}
        db_res = self.store.run_db_gc(
            routes_days=int(ret.get("routes_days", 30)),
            audit_days=int(ret.get("audit_days", 14)),
            dry_run=dry_run,
        )
        att_res = prune_directory(
            self.data_dir / "attachments",
            max_days=int(ret.get("attachments_days", 7)),
            max_mb=int(ret.get("attachments_max_mb", 200)),
            dry_run=dry_run,
        )
        doc_res = prune_directory(
            self.data_dir / "docs",
            max_days=int(ret.get("docs_days", 14)),
            max_mb=int(ret.get("docs_max_mb", 200)),
            dry_run=dry_run,
        )
        logs_del = 0
        logs_freed = 0
        for d in self.log_dirs:
            lr = prune_directory(
                d,
                max_days=int(ret.get("logs_days", 14)),
                max_mb=int(ret.get("logs_max_mb", 100)),
                skip_names={"bridge.log"},
                keep_newest=True,
                dry_run=dry_run,
            )
            logs_del += lr["deleted_files"]
            logs_freed += lr["freed_bytes"]
        if not dry_run:
            self.store.set_kv("last_gc_at", str(now_ts()))
        return {
            "dry_run": dry_run,
            "db": db_res,
            "attachments": att_res,
            "docs": doc_res,
            "logs": {"deleted_files": logs_del, "freed_bytes": logs_freed},
        }

    def _cmd_gc(self, dry_run: bool = False) -> None:
        res = self.run_gc(dry_run=dry_run)
        freed_kb = round(
            (res["attachments"]["freed_bytes"] + res["docs"]["freed_bytes"] + res["logs"]["freed_bytes"]) / 1024, 1
        )
        prefix = "[Dry-Run 预览] 将清理" if dry_run else "清理完成：已清理"
        note = (
            f"{prefix} DB {sum(res['db'].values())} 条、"
            f"附件 {res['attachments']['deleted_files']} 份、"
            f"文档 {res['docs']['deleted_files']} 份、"
            f"日志 {res['logs']['deleted_files']} 份（{freed_kb} KB）"
        )
        self._send_markdown_global(self._collect_storage_text(gc_note=note), filename_prefix="gc_report")
