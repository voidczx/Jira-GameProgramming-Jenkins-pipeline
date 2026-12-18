#!/usr/bin/env python3
"""Managed task workspace ledger and whitelist-safe cleanup for ra-task-pipeline.

Aligns directly with Zero's existing verification directories:
  - bug     -> <project_root>/.BugFix/<issue-slug>/
  - feature -> <project_root>/.RuntimeVerification/<feature-slug>/

All pipeline metadata lives under <task_dir>/_pipeline/ so it never conflicts with
agent-bugfix-verification or agent-feature-verification artifacts.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from common import (  # noqa: E402
    DEFAULT_COORDINATOR_DB,
    TASK_ROOT_SUBDIR,
    VALID_PHASES,
    append_text,
    atomic_write_json,
    configure_utf8_stdio,
    discover_workspace_jira_transport,
    load_plugin_config,
    normalize_service_homepage,
    normalize_task_type,
    now_human,
    now_iso,
    read_json,
    sanitize_slug,
    validate_external_temp_path,
    validate_task_dir_for_cleanup,
)

def _resolve_jira_browse_prefix(project_root: Optional[Path] = None) -> str:
    """Resolve optional Jira browse URL prefix from env, ~/.jira/credentials.json, or workspace discovery."""
    env_url = os.environ.get("JIRA_BROWSE_URL", "").strip()
    if env_url:
        return env_url.rstrip("/") + "/"
    env_home = normalize_service_homepage(os.environ.get("JIRA_URL", "") or os.environ.get("JIRA_HOMEPAGE", ""))
    if env_home:
        return env_home + "/browse/"
    cred_path = Path(os.environ.get("JIRA_CREDENTIALS_FILE", "").strip() or (Path.home() / ".jira" / "credentials.json"))
    if cred_path.is_file():
        try:
            raw = json.loads(cred_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                b = str(raw.get("browse_url") or "").strip()
                if b:
                    return b.rstrip("/") + "/"
                h = normalize_service_homepage(str(raw.get("url") or raw.get("homepage") or ""))
                if h:
                    return h + "/browse/"
                api_base = str(raw.get("api_base") or "").strip()
                if api_base:
                    origin = normalize_service_homepage(api_base)
                    if origin:
                        return origin + "/browse/"
        except Exception:
            pass
    if project_root is not None:
        ws = discover_workspace_jira_transport(project_root)
        b = str(ws.get("browse_url") or "").strip()
        if b:
            return b.rstrip("/") + "/"
    return ""
JIRA_KEY_RE = re.compile(r"\b([A-Z]{2,10}-\d+)\b", re.IGNORECASE)


def pipeline_dir(task_dir: Path) -> Path:
    return task_dir / "_pipeline"


def state_path(task_dir: Path) -> Path:
    return pipeline_dir(task_dir) / "state.json"


def load_state(task_dir: Path) -> Dict[str, Any]:
    sp = state_path(task_dir)
    if not sp.is_file():
        raise FileNotFoundError(f"Pipeline state not found: {sp}")
    return read_json(sp)


def save_state(task_dir: Path, state: Dict[str, Any]) -> None:
    state["updated_at"] = now_iso()
    atomic_write_json(state_path(task_dir), state)


def _dir_stats(path: Path) -> Tuple[int, int]:
    if not path.exists():
        return 0, 0
    if path.is_file():
        return 1, path.stat().st_size
    count = 0
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            fp = Path(root) / fn
            try:
                total += fp.stat().st_size
                count += 1
            except OSError:
                pass
    return count, total


def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


def _write_if_missing(path: Path, content: str) -> bool:
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return True


def _bug_report_stub(slug: str, jira_key: str, title: str) -> str:
    heading = f"{jira_key} {title}".strip() or slug
    return (
        f"# {heading} 缺陷排查与验证报告\n\n"
        f"## 1. 问题描述与前期猜想\n"
        f"- **现象 / 单号**：{jira_key or slug} {title}\n"
        f"- **静态分析与根因猜想**：待补充\n"
        f"- **预期观测指标**：待补充\n\n"
        f"## 2. 复现场景设计与脚本\n"
        f"- **复现剧本**：`scripts/`\n"
        f"- **临时复现环境改造**：无（如有临时资产改动须在此登记并在提交前还原）\n\n"
        f"## 3. 修改前复现证据\n"
        f"- **连续拍屏证据**：`before/`\n\n"
        f"## 4. 确认根因与实际修改思路\n"
        f"- **最终根因总结**：待补充\n"
        f"- **根因所在层 vs 拟修改层**：待补充（明确标注项目 C++ / TS / 蓝图 / 配置 / 引擎；严禁因规避项目 C++ 构建或 Editor/PIE 排队而在脚本/蓝图绕路，引擎根因须走 `NEEDS_DECISION`）\n"
        f"- **实际修改方案与取舍**：待补充\n\n"
        f"## 5. 修改后验收证据与前后对比\n"
        f"- **静态检查与单测**：待补充\n"
        f"- **修改后连续拍屏证据**：`after/`\n"
        f"- **临时环境清理确认**：待确认\n"
    )


def _feature_spec_stub(slug: str, jira_key: str, title: str) -> str:
    heading = f"{jira_key} {title}".strip() or slug
    return (
        f"# {heading} 需求原文与改动范围\n\n"
        f"- **单号**：{jira_key or slug}\n"
        f"- **飞书文档/表格导出目录**：`feishu/`\n\n"
        f"## 需求要点\n\n"
        f"（由阶段 1 从 Jira 与飞书文档/云表格整理）\n\n"
        f"## 本次改动范围\n\n"
        f"- 待补充\n"
    )


def _feature_report_stub(slug: str, jira_key: str, title: str) -> str:
    heading = f"{jira_key} {title}".strip() or slug
    return (
        f"# {heading} 需求开发自检报告\n\n"
        f"## 1. 需求与改动范围\n"
        f"- **需求来源**：`spec.md`\n"
        f"- **开发改动范围**：待补充\n"
        f"- **自检环境**：待补充\n\n"
        f"## 2. 验收矩阵总表（AC Matrix）\n\n"
        f"| AC 编号 | 需求验收要点 | 验证剧本 | 最终结论 | 最终通过证据 | 备注 |\n"
        f"| --- | --- | --- | --- | --- | --- |\n\n"
        f"## 3. 自检过程暴露问题与打回修复记录\n\n"
        f"（如有问题，按 Issue-1 递增记录 `rounds/r<N>/fail/` 与修复后 `rounds/r<N+1>/pass/` 对照，并写明根因所在层 vs 拟修改层；不因规避项目 C++ 重编/排队而在脚本或蓝图绕路）\n\n"
        f"## 4. 未覆盖项与环境边界披露\n\n"
        f"- 待补充\n\n"
        f"## 5. 环境清理确认\n"
        f"- [ ] 已停止本任务自启动的 PIE（未影响用户编辑器）\n"
        f"- [ ] 未对被测功能业务资产留存临时测试桩改动\n"
        f"- [ ] 已清理 `Saved/AgentRuntimeVerification/` 临时运行输出，且 `.RuntimeVerification/` 未纳入 SVN\n"
    )


def _append_timeline(task_dir: Path, phase: str, summary: str, detail: str = "") -> None:
    tl = pipeline_dir(task_dir) / "TIMELINE.md"
    if not tl.exists():
        tl.write_text(
            "# 全链路执行时间线\n\n"
            "| 时间 | 阶段 | 摘要 | 详情 / 路径 |\n"
            "| --- | --- | --- | --- |\n",
            encoding="utf-8",
            newline="\n",
        )
    s_clean = summary.replace("|", "\\|").replace("\n", " ").strip()
    d_clean = detail.replace("|", "\\|").replace("\n", " ").strip() or "-"
    append_text(tl, f"| {now_human()} | `{phase}` | {s_clean} | {d_clean} |\n")


def _build_artifact_inventory(task_dir: Path) -> Dict[str, Any]:
    """Summarize existing workspace files so a resuming session inherits prior work cleanly."""
    key_files: Dict[str, Any] = {}
    for rel in (
        "report.md",
        "spec.md",
        "_pipeline/state.json",
        "_pipeline/TIMELINE.md",
        "_pipeline/DECISIONS.md",
        "_pipeline/DELIVERY.md",
    ):
        fp = task_dir / rel
        if fp.is_file():
            st = fp.stat()
            entry: Dict[str, Any] = {
                "exists": True,
                "bytes": st.st_size,
                "size_human": _fmt_bytes(st.st_size),
                "mtime": datetime.datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
            }
            if rel in ("report.md", "spec.md"):
                try:
                    txt = fp.read_text(encoding="utf-8-sig", errors="replace")
                    entry["substantive"] = ("待补充" not in txt or len(txt) > 900)
                except OSError:
                    entry["substantive"] = st.st_size > 900
            key_files[rel] = entry

    subdirs: Dict[str, Any] = {}
    for sub in ("scripts", "before", "after", "rounds", "feishu", "attachments", "scratch"):
        dp = task_dir / sub
        if not dp.is_dir():
            continue
        files_list: List[str] = []
        total_bytes = 0
        total_count = 0
        for root, _, files in os.walk(dp):
            for fn in sorted(files):
                fp = Path(root) / fn
                try:
                    total_bytes += fp.stat().st_size
                except OSError:
                    pass
                total_count += 1
                if len(files_list) < 30:
                    files_list.append(str(fp.relative_to(task_dir)).replace("\\", "/"))
        if total_count > 0 or sub != "scratch":
            subdirs[sub] = {
                "file_count": total_count,
                "bytes": total_bytes,
                "size_human": _fmt_bytes(total_bytes),
                "files": files_list,
                "truncated": total_count > len(files_list),
            }

    return {
        "task_dir": str(task_dir.resolve()),
        "key_files": key_files,
        "subdirs": subdirs,
        "has_scratch_residue": bool((subdirs.get("scratch") or {}).get("file_count", 0) > 0),
    }


def _detect_agent_kind_safe(explicit: str, cfg: Dict[str, Any]) -> str:
    coord_dir = SCRIPT_DIR.parent / "sidecars" / "coordinator"
    if coord_dir.is_dir() and str(coord_dir) not in sys.path:
        sys.path.insert(0, str(coord_dir))
    try:
        from agent_bridge import detect_agent_kind  # type: ignore

        return str(detect_agent_kind(explicit, cfg) or "")
    except Exception:
        return (explicit or "").strip().lower()


def _check_previous_conversation_active(
    prev_conv_id: str,
    cfg: Dict[str, Any],
    agent_kind: str = "",
) -> Tuple[bool, str]:
    """Check whether prev_conv_id is still actively running or holding a coordinator lease.

    Returns (is_active, reason). Best-effort read-only check; fails safe (False) if LS/DB unavailable.
    """
    cid = (prev_conv_id or "").strip()
    if not cid:
        return False, ""

    # 1. Check coordinator SQLite for active leases owned by prev_conv_id
    db_path = Path(str(cfg.get("coordinator_db_path") or DEFAULT_COORDINATOR_DB))
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            try:
                row = conn.execute(
                    "SELECT resource_mode, task_id FROM leases WHERE conv_id = ? AND status = 'ACTIVE' LIMIT 1",
                    (cid,),
                ).fetchone()
                if row:
                    return True, f"previous conversation {cid[:8]} still holds active {row[0]} lease for {row[1]}"
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    # 2. Check active session via Agent Session Bridge (works for AGY LS RPC and any external agent_bridges/<agent>.py)
    coord_dir = SCRIPT_DIR.parent / "sidecars" / "coordinator"
    if coord_dir.is_dir() and str(coord_dir) not in sys.path:
        sys.path.insert(0, str(coord_dir))
    try:
        from agent_bridge import build_session_bridge  # type: ignore

        bridge = build_session_bridge(cfg, core_root=SCRIPT_DIR.parent, agent_kind=agent_kind)
        if bridge.supports("inspect_session"):
            insp = bridge.inspect_session(cid)
            if insp.get("ok") and (not bool(insp.get("archived", False))) and str(insp.get("run_state") or "") == "RUNNING":
                return True, f"previous conversation {cid[:8]} is still RUNNING (via {bridge.driver_name} bridge)"
    except Exception:
        pass

    return False, ""


def _apply_conversation_takeover(
    task_dir: Path,
    state: Dict[str, Any],
    new_conv_id: str,
    cfg: Dict[str, Any],
    *,
    force: bool = False,
    note: str = "",
    new_agent_kind: str = "",
) -> Tuple[bool, str, str]:
    """Transfer conversation_id ownership from old_conv_id to new_conv_id with concurrency guard.

    Returns (ok, error_message, prev_conv_id).
    """
    new_cid = (new_conv_id or "").strip()
    prev_cid = str(state.get("conversation_id") or "").strip()
    if not new_cid:
        return False, "Missing new conversation_id (pass --conv-id or run inside an Agent session).", prev_cid
    if prev_cid == new_cid:
        if new_agent_kind and not state.get("agent_kind"):
            state["agent_kind"] = new_agent_kind
            save_state(task_dir, state)
        return True, "", prev_cid

    if prev_cid and not force:
        prev_agent = str(state.get("agent_kind") or "").strip()
        active, reason = _check_previous_conversation_active(prev_cid, cfg, agent_kind=prev_agent)
        if active:
            return False, f"Concurrent takeover blocked: {reason}. Pass --force only after confirming the prior session stopped.", prev_cid

    prev_list: List[str] = list(state.get("previous_conversation_ids") or [])
    if prev_cid and prev_cid not in prev_list:
        prev_list.append(prev_cid)
    state["previous_conversation_ids"] = prev_list
    state["conversation_id"] = new_cid
    if new_agent_kind:
        state["agent_kind"] = new_agent_kind
    save_state(task_dir, state)
    summary = f"会话接管：{prev_cid[:8] or 'none'} -> {new_cid[:8]}"
    detail = note or ("force=true" if force else "verified prior session idle/archived")
    _append_timeline(task_dir, state.get("phase") or "INTAKE", summary, detail)
    return True, "", prev_cid


def cmd_init(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_type = normalize_task_type(args.type)
    slug = sanitize_slug(args.slug)
    project_root = Path(args.project_root or cfg["project_root"])
    task_dir = project_root / TASK_ROOT_SUBDIR[task_type] / slug

    # Create directories compatible with agent-bugfix-verification / agent-feature-verification
    subdirs = ["scripts", "feishu", "attachments", "_pipeline"]
    if task_type == "bug":
        subdirs.extend(["before", "after"])
    else:
        subdirs.append("rounds")
    for sub in subdirs:
        (task_dir / sub).mkdir(parents=True, exist_ok=True)

    jira_key = (args.jira or "").strip().upper()
    browse_prefix = _resolve_jira_browse_prefix(project_root)
    jira_url = f"{browse_prefix}{jira_key}" if (jira_key and browse_prefix) else ""
    title = (args.title or "").strip()
    conv_id = (
        args.conv_id
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
        or os.environ.get("CODEX_THREAD_ID", "")
        or os.environ.get("CLAUDE_SESSION_ID", "")
        or os.environ.get("CODEX_SESSION_ID", "")
        or os.environ.get("RA_SESSION_ID", "")
    ).strip()
    agent_kind = _detect_agent_kind_safe(getattr(args, "agent", ""), cfg)

    if task_type == "bug":
        _write_if_missing(task_dir / "report.md", _bug_report_stub(slug, jira_key, title))
    else:
        _write_if_missing(task_dir / "spec.md", _feature_spec_stub(slug, jira_key, title))
        _write_if_missing(task_dir / "report.md", _feature_report_stub(slug, jira_key, title))

    _write_if_missing(
        pipeline_dir(task_dir) / "TIMELINE.md",
        "# 全链路执行时间线\n\n| 时间 | 阶段 | 摘要 | 详情 / 路径 |\n| --- | --- | --- | --- |\n",
    )
    _write_if_missing(
        pipeline_dir(task_dir) / "DECISIONS.md",
        "# 待决策项与阻塞上报台账\n\n",
    )
    _write_if_missing(
        pipeline_dir(task_dir) / "DELIVERY.md",
        "# SVN 交付与 Jenkins 打板监护记录\n\n",
    )

    sp = state_path(task_dir)
    created = False
    handoff_warning = ""
    takeover_done = False
    if sp.is_file():
        state = read_json(sp)
        existing_cid = str(state.get("conversation_id") or "").strip()
        if title and not state.get("title"):
            state["title"] = title
        if jira_key and not (state.get("jira") or {}).get("key"):
            state.setdefault("jira", {})["key"] = jira_key
            state["jira"]["url"] = jira_url
        if conv_id and not existing_cid:
            state["conversation_id"] = conv_id
            if agent_kind and not state.get("agent_kind"):
                state["agent_kind"] = agent_kind
            save_state(task_dir, state)
        elif conv_id and existing_cid and conv_id != existing_cid:
            if getattr(args, "takeover", False):
                ok, err_msg, _ = _apply_conversation_takeover(
                    task_dir,
                    state,
                    conv_id,
                    cfg,
                    force=bool(getattr(args, "force", False)),
                    note="init --takeover",
                    new_agent_kind=agent_kind,
                )
                if not ok:
                    print(
                        json.dumps(
                            {
                                "ok": False,
                                "error": err_msg,
                                "task_dir": str(task_dir.resolve()),
                                "existing_conversation_id": existing_cid,
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        file=sys.stderr,
                    )
                    return 3
                takeover_done = True
            else:
                save_state(task_dir, state)
                handoff_warning = (
                    f"Workspace already owned by conversation {existing_cid[:8]}; "
                    f"run `task_workspace.py takeover --task-dir \"{task_dir.resolve()}\" --conv-id \"{conv_id}\"` "
                    f"to transfer ownership cleanly."
                )
        else:
            if agent_kind and not state.get("agent_kind"):
                state["agent_kind"] = agent_kind
            save_state(task_dir, state)
    else:
        created = True
        state = {
            "schema_version": 2,
            "task_id": slug,
            "task_type": task_type,
            "task_dir": str(task_dir.resolve()),
            "project_root": str(project_root.resolve()),
            "conversation_id": conv_id,
            "agent_kind": agent_kind,
            "previous_conversation_ids": [],
            "title": title,
            "phase": "INTAKE",
            "jira": {
                "key": jira_key,
                "url": jira_url,
                "issue_type": task_type,
                "status_at_intake": (args.jira_status or "").strip(),
                "closed_status": "",
            },
            "feishu_sources": [],
            "decisions": [],
            "svn": {
                "revision": None,
                "changed_paths": [],
                "commit_summary": "",
                "committed_at": None,
            },
            "jenkins": {
                "default_jobs": list(cfg.get("default_jenkins_jobs") or []),
                "watches": [],
            },
            "external_temp_paths": [],
            "notifications_sent": {},
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        save_state(task_dir, state)
        _append_timeline(
            task_dir,
            "INTAKE",
            f"初始化 {task_type} 任务工作区 ({slug})",
            str(task_dir.resolve()),
        )

    out: Dict[str, Any] = {
        "created": created,
        "takeover_done": takeover_done,
        "task_id": state["task_id"],
        "task_type": state["task_type"],
        "task_dir": state["task_dir"],
        "phase": state["phase"],
        "conversation_id": state.get("conversation_id") or "",
        "agent_kind": state.get("agent_kind") or "",
        "state_file": str(sp.resolve()),
    }
    if handoff_warning:
        out["handoff_warning"] = handoff_warning
    if not created:
        out["artifact_inventory"] = _build_artifact_inventory(task_dir)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_takeover(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    new_cid = (
        args.conv_id
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
        or os.environ.get("CODEX_THREAD_ID", "")
        or os.environ.get("CLAUDE_SESSION_ID", "")
        or os.environ.get("CODEX_SESSION_ID", "")
        or os.environ.get("RA_SESSION_ID", "")
    ).strip()
    new_agent_kind = _detect_agent_kind_safe(getattr(args, "agent", ""), cfg)
    sp = state_path(task_dir)
    if not sp.is_file():
        raise FileNotFoundError(
            f"Pipeline state not found in {task_dir}. If this is an untracked existing directory, "
            f"run `task_workspace.py init --type <bug|feature> --slug \"{task_dir.name}\" --takeover` first."
        )
    st = load_state(task_dir)
    ok, err_msg, prev_cid = _apply_conversation_takeover(
        task_dir,
        st,
        new_cid,
        cfg,
        force=bool(args.force),
        note=args.note or "",
        new_agent_kind=new_agent_kind,
    )
    if not ok:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": err_msg,
                    "task_id": st.get("task_id"),
                    "existing_conversation_id": prev_cid,
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 3

    print(
        json.dumps(
            {
                "ok": True,
                "task_id": st.get("task_id"),
                "task_dir": str(task_dir.resolve()),
                "phase": st.get("phase"),
                "previous_conversation_id": prev_cid,
                "conversation_id": st.get("conversation_id"),
                "previous_conversation_ids": st.get("previous_conversation_ids") or [],
                "artifact_inventory": _build_artifact_inventory(task_dir),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_inventory(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    if not task_dir.is_dir():
        raise FileNotFoundError(f"Task directory not found: {task_dir}")
    print(json.dumps(_build_artifact_inventory(task_dir), ensure_ascii=False, indent=2))
    return 0


def _infer_jira_key_from_dir(child: Path) -> str:
    m = JIRA_KEY_RE.search(child.name)
    if m:
        return m.group(1).upper()
    for fname in ("report.md", "spec.md"):
        fp = child / fname
        if fp.is_file():
            try:
                head = fp.read_text(encoding="utf-8-sig", errors="replace")[:600]
                m2 = JIRA_KEY_RE.search(head)
                if m2:
                    return m2.group(1).upper()
            except OSError:
                pass
    return ""


def _discover_tasks(project_root: Path, *, include_untracked: bool = True) -> List[Dict[str, Any]]:
    tasks: List[Dict[str, Any]] = []
    for ttype, subdir in TASK_ROOT_SUBDIR.items():
        base = project_root / subdir
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if not child.is_dir() or child.is_symlink():
                continue
            sp = state_path(child)
            if not sp.is_file():
                if not include_untracked:
                    continue
                cnt, sz = _dir_stats(child)
                mtime = datetime.datetime.fromtimestamp(child.stat().st_mtime).astimezone().isoformat(timespec="seconds")
                tasks.append(
                    {
                        "tracked": False,
                        "task_id": child.name,
                        "task_type": ttype,
                        "phase": "UNTRACKED_EXISTING",
                        "jira_key": _infer_jira_key_from_dir(child),
                        "title": "",
                        "conversation_id": "",
                        "svn_rev": None,
                        "open_decisions": 0,
                        "files": cnt,
                        "size_human": _fmt_bytes(sz),
                        "updated_at": mtime,
                        "task_dir": str(child.resolve()),
                    }
                )
                continue
            try:
                st = read_json(sp)
                open_dec = sum(1 for d in st.get("decisions", []) if d.get("status") == "OPEN")
                tasks.append(
                    {
                        "tracked": True,
                        "task_id": st.get("task_id") or child.name,
                        "task_type": st.get("task_type") or ttype,
                        "phase": st.get("phase") or "UNKNOWN",
                        "jira_key": (st.get("jira") or {}).get("key") or "",
                        "title": st.get("title") or "",
                        "conversation_id": st.get("conversation_id") or "",
                        "svn_rev": (st.get("svn") or {}).get("revision"),
                        "open_decisions": open_dec,
                        "updated_at": st.get("updated_at") or "",
                        "task_dir": str(child.resolve()),
                    }
                )
            except Exception as ex:
                tasks.append(
                    {
                        "tracked": True,
                        "task_id": child.name,
                        "task_type": ttype,
                        "phase": "CORRUPT_STATE",
                        "error": str(ex),
                        "task_dir": str(child.resolve()),
                    }
                )
    return tasks


def cmd_list(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    project_root = Path(args.project_root or cfg["project_root"])
    tasks = _discover_tasks(project_root, include_untracked=not bool(getattr(args, "tracked_only", False)))
    if args.phase:
        tasks = [t for t in tasks if t.get("phase") == args.phase]
    if args.json:
        print(json.dumps(tasks, ensure_ascii=False, indent=2))
        return 0
    if not tasks:
        print(f"No active pipeline workspaces found under {project_root} (.BugFix / .RuntimeVerification).")
        return 0
    print(f"Task workspaces ({len(tasks)}):")
    for t in tasks:
        jira = f" [{t['jira_key']}]" if t.get("jira_key") else ""
        rev = f" r{t['svn_rev']}" if t.get("svn_rev") else ""
        dec = f" open_decisions={t['open_decisions']}" if t.get("open_decisions") else ""
        cid = f" conv={str(t['conversation_id'])[:8]}" if t.get("conversation_id") else ""
        tag = "" if t.get("tracked", True) else " (untracked bare dir)"
        print(
            f"- {t['task_type']:7s} | {t['phase']:19s} | {t['task_id']}{jira}{rev}{dec}{cid}{tag}\n"
            f"  dir: {t['task_dir']} (updated: {t.get('updated_at', '-')})"
        )
    return 0


def cmd_find(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    project_root = Path(args.project_root or cfg["project_root"])
    q = (args.query or "").strip().lower()
    if not q:
        raise ValueError("Missing --query")
    matches: List[Dict[str, Any]] = []
    for t in _discover_tasks(project_root, include_untracked=True):
        haystack = " ".join(
            [
                str(t.get("task_id") or ""),
                str(t.get("jira_key") or ""),
                str(t.get("title") or ""),
                str(t.get("task_dir") or ""),
            ]
        ).lower()
        if q in haystack:
            enriched = dict(t)
            enriched["artifact_inventory"] = _build_artifact_inventory(Path(t["task_dir"]))
            matches.append(enriched)
    print(
        json.dumps(
            {
                "query": args.query,
                "match_count": len(matches),
                "matches": matches,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_status(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    st = load_state(task_dir)
    tl_path = pipeline_dir(task_dir) / "TIMELINE.md"
    recent_timeline: List[str] = []
    if tl_path.is_file():
        lines = [ln for ln in tl_path.read_text(encoding="utf-8").splitlines() if ln.startswith("| 20")]
        recent_timeline = lines[-10:]
    out = {
        "state": st,
        "open_decisions": [d for d in st.get("decisions", []) if d.get("status") == "OPEN"],
        "recent_timeline": recent_timeline,
        "artifact_inventory": _build_artifact_inventory(task_dir),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_set_phase(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    if args.phase not in VALID_PHASES:
        raise ValueError(f"Invalid phase {args.phase!r}; allowed: {', '.join(VALID_PHASES)}")
    task_dir = Path(args.task_dir)
    st = load_state(task_dir)
    prev = st.get("phase")
    st["phase"] = args.phase
    save_state(task_dir, st)
    note = args.note or f"阶段切换: {prev} -> {args.phase}"
    _append_timeline(task_dir, args.phase, note)
    print(json.dumps({"task_id": st["task_id"], "prev_phase": prev, "phase": args.phase}, ensure_ascii=False))
    return 0


def cmd_log(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    st = load_state(task_dir)
    phase = args.phase or st.get("phase") or "INTAKE"
    if args.phase:
        if args.phase not in VALID_PHASES:
            raise ValueError(f"Invalid phase {args.phase!r}; allowed: {', '.join(VALID_PHASES)}")
        st["phase"] = args.phase
        save_state(task_dir, st)
    _append_timeline(task_dir, phase, args.summary, args.detail or "")
    print(json.dumps({"logged": True, "phase": phase, "summary": args.summary}, ensure_ascii=False))
    return 0


def cmd_add_source(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    st = load_state(task_dir)
    sources = st.setdefault("feishu_sources", [])
    entry = {
        "kind": args.kind,
        "url": args.url,
        "title": args.title or "",
        "exported_to": args.exported_to or "",
        "recorded_at": now_iso(),
    }
    updated = False
    for idx, cur in enumerate(sources):
        if cur.get("kind") == args.kind and cur.get("url") == args.url:
            sources[idx] = entry
            updated = True
            break
    if not updated:
        sources.append(entry)
    save_state(task_dir, st)
    _append_timeline(
        task_dir,
        st.get("phase", "INTAKE"),
        f"登记来源 ({args.kind}): {args.title or args.url}",
        args.exported_to or args.url,
    )
    print(json.dumps({"recorded": True, "count": len(sources), "entry": entry}, ensure_ascii=False, indent=2))
    return 0


def cmd_add_decision(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    st = load_state(task_dir)
    decisions = st.setdefault("decisions", [])
    prefix = "BLK" if args.kind == "blocker" else "DEC"
    seq = sum(1 for d in decisions if str(d.get("id", "")).startswith(prefix)) + 1
    did = f"{prefix}-{seq:02d}"
    item = {
        "id": did,
        "kind": args.kind,
        "status": "OPEN",
        "title": args.title,
        "summary": args.summary,
        "options": list(args.options or []),
        "created_at": now_iso(),
        "resolved_at": None,
        "resolution": "",
    }
    decisions.append(item)
    if args.block:
        st["phase"] = "BLOCKED_OR_DECISION"
    save_state(task_dir, st)

    dec_md = pipeline_dir(task_dir) / "DECISIONS.md"
    opts_block = ""
    if item["options"]:
        opts_block = "\n".join(f"  - 选项 {i + 1}: {opt}" for i, opt in enumerate(item["options"])) + "\n"
    append_text(
        dec_md,
        f"## [{did}] ({args.kind.upper()} / OPEN) {args.title}\n"
        f"- **登记时间**：{now_human()}\n"
        f"- **详情**：{args.summary}\n"
        + (f"- **候选项**：\n{opts_block}" if opts_block else "")
        + "\n",
    )
    _append_timeline(task_dir, st["phase"], f"新增 {did}: {args.title}", "_pipeline/DECISIONS.md")
    print(json.dumps(item, ensure_ascii=False, indent=2))
    return 0


def cmd_resolve_decision(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    st = load_state(task_dir)
    target = None
    for d in st.get("decisions", []):
        if d.get("id") == args.id:
            target = d
            break
    if target is None:
        raise ValueError(f"Decision ID not found: {args.id}")
    target["status"] = "RESOLVED"
    target["resolution"] = args.resolution
    target["resolved_at"] = now_iso()
    if args.next_phase:
        if args.next_phase not in VALID_PHASES:
            raise ValueError(f"Invalid next phase: {args.next_phase}")
        st["phase"] = args.next_phase
    save_state(task_dir, st)
    append_text(
        pipeline_dir(task_dir) / "DECISIONS.md",
        f"### [{args.id}] 已决议 ({now_human()})\n- **结论**：{args.resolution}\n\n",
    )
    _append_timeline(task_dir, st["phase"], f"决议 {args.id}: {args.resolution}", "_pipeline/DECISIONS.md")
    print(json.dumps(target, ensure_ascii=False, indent=2))
    return 0


def cmd_record_svn(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    st = load_state(task_dir)
    paths: List[str] = list(args.path or [])
    if args.paths_file:
        raw = Path(args.paths_file).read_text(encoding="utf-8-sig").strip()
        if raw.startswith("["):
            parsed = json.loads(raw)
            paths.extend(str(p).strip() for p in parsed if str(p).strip())
        else:
            paths.extend(ln.strip() for ln in raw.splitlines() if ln.strip())
    # Preserve order, deduplicate
    dedup_paths = list(dict.fromkeys(paths))
    committed_at = int(datetime.datetime.now().timestamp())
    st["svn"] = {
        "revision": int(args.rev),
        "changed_paths": dedup_paths,
        "commit_summary": args.summary or "",
        "committed_at": committed_at,
    }
    st["phase"] = "BUILD_WATCH"
    save_state(task_dir, st)

    dlv = pipeline_dir(task_dir) / "DELIVERY.md"
    paths_md = "\n".join(f"- `{p}`" for p in dedup_paths) if dedup_paths else "- （未列明路径）"
    append_text(
        dlv,
        f"## SVN 提交记录 ({now_human()})\n"
        f"- **Revision**：`r{args.rev}`\n"
        f"- **提交说明**：{args.summary or '-'}\n"
        f"- **变更文件（{len(dedup_paths)}）**：\n{paths_md}\n\n",
    )
    _append_timeline(task_dir, "BUILD_WATCH", f"SVN 提交成功 r{args.rev}（{len(dedup_paths)} 文件）", "_pipeline/DELIVERY.md")
    print(json.dumps(st["svn"], ensure_ascii=False, indent=2))
    return 0


def cmd_record_jira_close(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    st = load_state(task_dir)
    st.setdefault("jira", {})["closed_status"] = args.status
    st["phase"] = "CLOSED"
    save_state(task_dir, st)
    _append_timeline(task_dir, "CLOSED", f"Jira 流转完成 -> {args.status}", args.comment or "")
    print(json.dumps(st["jira"], ensure_ascii=False, indent=2))
    return 0


def cmd_register_temp(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    st = load_state(task_dir)
    project_root = Path(st.get("project_root") or cfg["project_root"])
    existing = list(st.get("external_temp_paths") or [])
    added: List[str] = []
    for raw in args.path:
        p = Path(raw)
        err = validate_external_temp_path(p, project_root)
        if err:
            raise ValueError(err)
        resolved = str(p.resolve())
        if resolved not in existing:
            existing.append(resolved)
            added.append(resolved)
    st["external_temp_paths"] = existing
    save_state(task_dir, st)
    print(json.dumps({"added": added, "external_temp_paths": existing}, ensure_ascii=False, indent=2))
    return 0


def cmd_cleanup(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    st = load_state(task_dir)
    project_root = Path(st.get("project_root") or cfg["project_root"])

    err = validate_task_dir_for_cleanup(task_dir, project_root)
    if err:
        print(json.dumps({"ok": False, "error": err}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    open_decisions = [d for d in st.get("decisions", []) if d.get("status") == "OPEN"]
    if open_decisions and args.confirm and not args.force:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "Refusing cleanup while OPEN decisions/blockers exist; resolve them first or pass --force.",
                    "open_decisions": [d["id"] for d in open_decisions],
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 3

    targets: List[Dict[str, Any]] = []
    rejected: List[Dict[str, str]] = []

    for ext_str in st.get("external_temp_paths") or []:
        ext_p = Path(ext_str)
        ext_err = validate_external_temp_path(ext_p, project_root)
        if ext_err:
            rejected.append({"path": ext_str, "reason": ext_err})
            continue
        cnt, sz = _dir_stats(ext_p)
        targets.append(
            {
                "kind": "external_temp",
                "path": str(ext_p.resolve()),
                "exists": ext_p.exists(),
                "files": cnt,
                "bytes": sz,
                "size_human": _fmt_bytes(sz),
            }
        )

    main_cnt, main_sz = _dir_stats(task_dir)
    targets.append(
        {
            "kind": "task_workspace",
            "path": str(task_dir.resolve()),
            "exists": task_dir.exists(),
            "files": main_cnt,
            "bytes": main_sz,
            "size_human": _fmt_bytes(main_sz),
        }
    )

    total_files = sum(t["files"] for t in targets)
    total_bytes = sum(t["bytes"] for t in targets)

    if not args.confirm:
        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": "dry_run",
                    "task_id": st.get("task_id"),
                    "phase": st.get("phase"),
                    "open_decisions": [d["id"] for d in open_decisions],
                    "archived_doc": args.archived_doc or "",
                    "total_files": total_files,
                    "total_bytes": total_bytes,
                    "total_size_human": _fmt_bytes(total_bytes),
                    "targets": targets,
                    "rejected_external_paths": rejected,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if rejected and not args.force:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "One or more registered external_temp_paths failed whitelist validation.",
                    "rejected_external_paths": rejected,
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2

    deleted: List[str] = []
    for t in targets:
        p = Path(t["path"])
        if not p.exists():
            continue
        if p.is_file():
            p.unlink()
        else:
            shutil.rmtree(p)
        deleted.append(str(p))

    remaining = [t["path"] for t in targets if Path(t["path"]).exists()]
    print(
        json.dumps(
            {
                "ok": len(remaining) == 0,
                "mode": "confirmed_cleanup",
                "task_id": st.get("task_id"),
                "archived_doc": args.archived_doc or "",
                "deleted_paths": deleted,
                "remaining_paths": remaining,
                "reclaimed_files": total_files,
                "reclaimed_size_human": _fmt_bytes(total_bytes),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if not remaining else 1


def cmd_gc(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    """Read-only stale workspace report (never deletes automatically)."""
    project_root = Path(args.project_root or cfg["project_root"])
    cutoff = datetime.datetime.now().astimezone() - datetime.timedelta(days=args.older_than_days)
    stale: List[Dict[str, Any]] = []
    for t in _discover_tasks(project_root):
        updated_raw = t.get("updated_at") or ""
        try:
            dt = datetime.datetime.fromisoformat(updated_raw)
            if dt.tzinfo is None:
                dt = dt.astimezone()
        except Exception:
            p = Path(t["task_dir"])
            dt = datetime.datetime.fromtimestamp(p.stat().st_mtime).astimezone()
        if dt < cutoff:
            cnt, sz = _dir_stats(Path(t["task_dir"]))
            entry = dict(t)
            entry["files"] = cnt
            entry["size_human"] = _fmt_bytes(sz)
            stale.append(entry)
    print(
        json.dumps(
            {
                "mode": "dry_run_only",
                "older_than_days": args.older_than_days,
                "stale_count": len(stale),
                "stale_workspaces": stale,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Manage .BugFix / .RuntimeVerification pipeline task workspaces.")
    p.add_argument("--config", help="Optional path to ra-task-pipeline config.json")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize or attach a bug/feature task workspace")
    p_init.add_argument("--type", required=True, help="bug | feature")
    p_init.add_argument("--slug", required=True, help="Task folder slug, e.g. RA-12345-shop-refresh")
    p_init.add_argument("--jira", default="", help="Optional Jira key, e.g. RA-12345")
    p_init.add_argument("--jira-status", default="", help="Optional Jira status at intake")
    p_init.add_argument("--title", default="", help="Task title")
    p_init.add_argument("--conv-id", default="", help="Session/conversation ID (auto-detected from env if omitted)")
    p_init.add_argument("--agent", default="", help="Host Agent identifier (e.g. agy, codex, claude, trae; auto-detected if omitted)")
    p_init.add_argument("--takeover", action="store_true", help="Transfer conversation_id ownership if workspace already exists")
    p_init.add_argument("--force", action="store_true", help="Bypass active-session concurrency guard during --takeover")
    p_init.add_argument("--project-root", default="", help="Override project root (default C:\\Zero)")
    p_init.set_defaults(func=cmd_init)

    p_tk = sub.add_parser("takeover", help="Transfer workspace ownership from an idle/archived session to the current session")
    p_tk.add_argument("--task-dir", required=True)
    p_tk.add_argument("--conv-id", default="", help="New session/conversation ID (auto-detected from env if omitted)")
    p_tk.add_argument("--agent", default="", help="Host Agent identifier for the taking-over session")
    p_tk.add_argument("--note", default="", help="Optional handoff note logged to TIMELINE.md")
    p_tk.add_argument("--force", action="store_true", help="Bypass active-session concurrency guard")
    p_tk.set_defaults(func=cmd_takeover)

    p_inv = sub.add_parser("inventory", help="List existing artifacts inside a task workspace")
    p_inv.add_argument("--task-dir", required=True)
    p_inv.set_defaults(func=cmd_inventory)

    p_list = sub.add_parser("list", help="List active and untracked existing task workspaces")
    p_list.add_argument("--project-root", default="")
    p_list.add_argument("--phase", default="")
    p_list.add_argument("--tracked-only", action="store_true", help="Only show workspaces that have _pipeline/state.json")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_find = sub.add_parser("find", help="Search existing task workspaces (tracked + untracked) by Jira key or keyword")
    p_find.add_argument("--query", required=True, help="Jira key (e.g. RA-12345) or keyword")
    p_find.add_argument("--project-root", default="")
    p_find.set_defaults(func=cmd_find)

    p_st = sub.add_parser("status", help="Show detailed state for a task workspace")
    p_st.add_argument("--task-dir", required=True)
    p_st.set_defaults(func=cmd_status)

    p_ph = sub.add_parser("set-phase", help="Update task pipeline phase")
    p_ph.add_argument("--task-dir", required=True)
    p_ph.add_argument("--phase", required=True)
    p_ph.add_argument("--note", default="")
    p_ph.set_defaults(func=cmd_set_phase)

    p_log = sub.add_parser("log", help="Append an entry to _pipeline/TIMELINE.md")
    p_log.add_argument("--task-dir", required=True)
    p_log.add_argument("--summary", required=True)
    p_log.add_argument("--phase", default="")
    p_log.add_argument("--detail", default="")
    p_log.set_defaults(func=cmd_log)

    p_src = sub.add_parser("add-source", help="Register a Feishu/Jira source document or table")
    p_src.add_argument("--task-dir", required=True)
    p_src.add_argument("--kind", required=True, choices=["jira", "docx", "wiki", "bitable", "sheet", "attachment", "other"])
    p_src.add_argument("--url", required=True)
    p_src.add_argument("--title", default="")
    p_src.add_argument("--exported-to", default="")
    p_src.set_defaults(func=cmd_add_source)

    p_dec = sub.add_parser("add-decision", help="Record an open decision or blocker")
    p_dec.add_argument("--task-dir", required=True)
    p_dec.add_argument("--kind", required=True, choices=["decision", "blocker"])
    p_dec.add_argument("--title", required=True)
    p_dec.add_argument("--summary", required=True)
    p_dec.add_argument("--options", action="append", default=[])
    p_dec.add_argument("--block", action="store_true", help="Also set phase to BLOCKED_OR_DECISION")
    p_dec.set_defaults(func=cmd_add_decision)

    p_rdec = sub.add_parser("resolve-decision", help="Mark a recorded decision/blocker resolved")
    p_rdec.add_argument("--task-dir", required=True)
    p_rdec.add_argument("--id", required=True)
    p_rdec.add_argument("--resolution", required=True)
    p_rdec.add_argument("--next-phase", default="")
    p_rdec.set_defaults(func=cmd_resolve_decision)

    p_svn = sub.add_parser("record-svn", help="Record committed SVN revision and changed paths")
    p_svn.add_argument("--task-dir", required=True)
    p_svn.add_argument("--rev", required=True, type=int)
    p_svn.add_argument("--summary", default="")
    p_svn.add_argument("--path", action="append", default=[])
    p_svn.add_argument("--paths-file", default="")
    p_svn.set_defaults(func=cmd_record_svn)

    p_jc = sub.add_parser("record-jira-close", help="Record final Jira transition status")
    p_jc.add_argument("--task-dir", required=True)
    p_jc.add_argument("--status", required=True)
    p_jc.add_argument("--comment", default="")
    p_jc.set_defaults(func=cmd_record_jira_close)

    p_rt = sub.add_parser("register-temp", help="Register whitelisted external temp path (e.g. Saved/AgentRuntimeVerification/<RunId>)")
    p_rt.add_argument("--task-dir", required=True)
    p_rt.add_argument("--path", required=True, action="append")
    p_rt.set_defaults(func=cmd_register_temp)

    p_cl = sub.add_parser("cleanup", help="Preview (--dry-run) or execute (--confirm) whitelist-safe cleanup")
    p_cl.add_argument("--task-dir", required=True)
    p_cl.add_argument("--dry-run", action="store_true", help="Preview deletion targets without removing files (default)")
    p_cl.add_argument("--confirm", action="store_true", help="Actually delete validated targets")
    p_cl.add_argument("--force", action="store_true", help="Allow cleanup despite OPEN decisions")
    p_cl.add_argument("--archived-doc", default="", help="Optional archived doc path recorded before cleanup")
    p_cl.set_defaults(func=cmd_cleanup)

    p_gc = sub.add_parser("gc", help="Read-only preview of stale workspaces older than N days")
    p_gc.add_argument("--project-root", default="")
    p_gc.add_argument("--older-than-days", type=int, default=7)
    p_gc.set_defaults(func=cmd_gc)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_plugin_config(Path(args.config) if args.config else None)
    try:
        return int(args.func(args, cfg))
    except Exception as ex:
        print(json.dumps({"ok": False, "error": str(ex)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
