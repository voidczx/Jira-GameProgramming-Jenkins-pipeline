#!/usr/bin/env python3
"""Deterministic checkpoint & directive driver for /ra-task-flow.

Unifies workspace ledger (`task_workspace`), coordinator board (`coordinator.sqlite`),
gate validation, and tiered Feishu notifications (`feishu_notify.py`) behind a single
checkpoint command so Worker sessions only report fine-grained status codes and follow
the returned `next_instruction`.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
COORDINATOR_DIR = PLUGIN_ROOT / "sidecars" / "coordinator"
for p in (SCRIPT_DIR, COORDINATOR_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from agent_bridge import build_session_bridge, detect_agent_kind, normalize_agent_kind  # noqa: E402
from ag_runtime import cleanup_idle_agent_editors  # noqa: E402
from common import (  # noqa: E402
    DEFAULT_BRIDGE_DB,
    DEFAULT_COORDINATOR_DB,
    append_text,
    configure_utf8_stdio,
    load_plugin_config,
    now_human,
    now_iso,
    python_cli_prefix,
)
import feishu_notify  # noqa: E402
from store import CoordinatorStore  # noqa: E402
import task_workspace  # noqa: E402

CHECKPOINT_CODES = (
    "INTAKE_DONE",
    "ROOT_CAUSE_CONFIRMED",
    "FIX_APPLIED",
    "VERIFY_STARTED",
    "VERIFY_PASSED",
    "NEEDS_DECISION",
    "BLOCKED",
    "SVN_COMMITTED",
    "BUILD_PASSED",
    "BUILD_FAILED",
    "JIRA_CLOSED",
    "CLOSEOUT_DONE",
    "TASK_ABORTED",
)

CODE_DESCRIPTIONS = {
    "INTAKE_DONE": "阶段 1 信息收集完成（Jira/附件/飞书资料已落盘），进入排查与开发",
    "ROOT_CAUSE_CONFIRMED": "根因已定位或方案确认（含根因层 vs 修改层自审与修改前复现取证），准备改代码",
    "FIX_APPLIED": "根因修复代码已完成，准备编译/单测/PIE 复验",
    "VERIFY_STARTED": "已取得所需租约并开始编译/单测/PIE 复验",
    "VERIFY_PASSED": "全部验证通过且租约已释放，等待用户确认 SVN 提交清单",
    "NEEDS_DECISION": "需要用户拍板决策（自动释放租约并挂起等待）",
    "BLOCKED": "遇到不可抗力或 3 轮未收敛阻塞（自动释放租约并挂起等待）",
    "SVN_COMMITTED": "已完成 SVN 提交（需 --rev），准备后台启动 Jenkins 打板监护",
    "BUILD_PASSED": "Jenkins RA/Editor 打板通过（或确认红盘无关），附只读 Jira 预填草案待用户验收流转",
    "BUILD_FAILED": "Jenkins 构建因本次提交或疑似相关失败，挂起等待处置",
    "JIRA_CLOSED": "Jira 已流转完成（需 --jira-status），准备留档与白名单清理",
    "CLOSEOUT_DONE": "已完成清理与协调器注销，核查工作副本后可经用户二次确认归档会话",
    "TASK_ABORTED": "用户明确声明终止/取消任务：释放租约、注销协调器任务并回收空闲编辑器，核对现场后可二次确认归档会话",
}


def _resolve_store(args: argparse.Namespace, cfg: Dict[str, Any]) -> CoordinatorStore:
    db_override = getattr(args, "db", "") or ""
    db_path = Path(db_override or cfg.get("coordinator_db_path") or DEFAULT_COORDINATOR_DB)
    return CoordinatorStore(db_path)


def _resolve_conv_id(args: argparse.Namespace, st: Dict[str, Any]) -> str:
    for raw in (
        getattr(args, "conv_id", ""),
        str(st.get("conversation_id") or ""),
        os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""),
        os.environ.get("CODEX_THREAD_ID", ""),
        os.environ.get("CLAUDE_SESSION_ID", ""),
        os.environ.get("CODEX_SESSION_ID", ""),
        os.environ.get("RA_SESSION_ID", ""),
    ):
        s = str(raw or "").strip()
        if s:
            return s
    return ""


def _count_real_files(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    count = 0
    for root, _, files in os.walk(directory):
        for fn in files:
            if not fn.startswith("."):
                count += 1
    return count


def _sync_coordinator_task(
    store: CoordinatorStore,
    *,
    task_id: str,
    conv_id: str,
    st: Dict[str, Any],
    task_dir: Path,
    phase: str,
    summary: str,
    note: str = "",
    feishu_handled: bool = True,
    agent_kind: str = "",
) -> Dict[str, Any]:
    board = store.get_board(include_closed=True)
    exists = any(t.get("task_id") == task_id for t in (board.get("tasks") or []))
    if not exists:
        if not conv_id:
            return {"ok": False, "skipped": "missing_conv_id"}
        jira = st.get("jira") or {}
        return store.register_task(
            task_id=task_id,
            conv_id=conv_id,
            jira_key=str(jira.get("key") or ""),
            task_type=str(st.get("task_type") or "bug"),
            task_dir=str(task_dir.resolve()),
            title=str(st.get("title") or ""),
            summary=summary,
            phase=phase,
            takeover=True,
            feishu_handled=feishu_handled,
            agent_kind=agent_kind,
        )
    return store.update_task_phase(
        task_id=task_id,
        phase=phase,
        summary=summary,
        note=note,
        feishu_handled=feishu_handled,
    )


def _find_active_leases(store: CoordinatorStore, task_id: str, conv_id: str) -> List[Dict[str, Any]]:
    board = store.get_board(include_closed=False)
    return [
        l
        for l in (board.get("active_leases") or [])
        if (task_id and l.get("task_id") == task_id) or (conv_id and l.get("conv_id") == conv_id)
    ]


def _release_task_leases(store: CoordinatorStore, task_id: str, conv_id: str, note: str) -> List[str]:
    released: List[str] = []
    if task_id:
        res = store.release_lease(task_id=task_id, note=note)
        released.extend(res.get("released") or [])
    if conv_id:
        res2 = store.release_lease(conv_id=conv_id, note=note)
        for lid in (res2.get("released") or []):
            if lid not in released:
                released.append(lid)
    return released


def _send_feishu(
    *,
    args: argparse.Namespace,
    cfg: Dict[str, Any],
    task_dir: Path,
    conv_id: str,
    level: str,
    title: str,
    body: str,
    dedup_key: str,
    skip_if_watched: bool = False,
) -> Dict[str, Any]:
    if getattr(args, "no_notify", False):
        return {"ok": True, "status": "skipped_no_notify"}

    argv = [
        "--level",
        level,
        "--title",
        title,
        "--body",
        body,
        "--dedup-key",
        dedup_key,
    ]
    if task_workspace.state_path(task_dir).is_file():
        argv.extend(["--task-dir", str(task_dir)])
    if conv_id:
        argv.extend(["--conv-id", conv_id])
    if skip_if_watched:
        argv.append("--skip-if-watched")
    if getattr(args, "config", ""):
        argv.extend(["--config", str(args.config)])
    is_agy_mode = str(cfg.get("coordinator_mode") or "agy").strip().lower() == "agy"
    bridge_db = getattr(args, "bridge_db", "") or (str(cfg.get("bridge_db_path") or DEFAULT_BRIDGE_DB) if is_agy_mode else "")
    if bridge_db:
        argv.extend(["--bridge-db", bridge_db])
    if getattr(args, "owner_open_id", ""):
        argv.extend(["--owner-open-id", str(args.owner_open_id)])
    if getattr(args, "dry_run", False):
        argv.append("--dry-run")

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = feishu_notify.main(argv)
    except Exception as ex:
        return {"ok": False, "error": str(ex)}

    raw_out = out_buf.getvalue().strip()
    if raw_out:
        try:
            parsed = json.loads(raw_out)
            if isinstance(parsed, dict):
                parsed.setdefault("ok", rc == 0)
                return parsed
        except ValueError:
            pass
    return {
        "ok": rc == 0,
        "rc": rc,
        "stdout": raw_out[:300],
        "error": err_buf.getvalue().strip()[:300],
    }


def _script_vars() -> Dict[str, str]:
    return {
        "PY": python_cli_prefix(),
        "FLOW": str(SCRIPT_DIR / "ra_flow.py"),
        "WS": str(SCRIPT_DIR / "task_workspace.py"),
        "COORD": str(SCRIPT_DIR / "ra_coord.py"),
        "JWK": str(SCRIPT_DIR / "jenkins_watch.py"),
        "JIRA_CLI": str(PLUGIN_ROOT / "skills" / "jira-ra-ops" / "scripts" / "jira_api.py"),
        "REF_DIR": str(PLUGIN_ROOT / "skills" / "ra-task-flow" / "references"),
        "SKILL_DIR": str(PLUGIN_ROOT / "skills"),
    }


def _record_decision_item(
    task_dir: Path,
    st: Dict[str, Any],
    *,
    kind: str,
    title: str,
    summary: str,
    options: List[str],
) -> Dict[str, Any]:
    decisions = st.setdefault("decisions", [])
    prefix = "BLK" if kind == "blocker" else "DEC"
    seq = sum(1 for d in decisions if str(d.get("id", "")).startswith(prefix)) + 1
    did = f"{prefix}-{seq:02d}"
    item = {
        "id": did,
        "kind": kind,
        "status": "OPEN",
        "title": title,
        "summary": summary,
        "options": list(options),
        "created_at": now_iso(),
        "resolved_at": None,
        "resolution": "",
    }
    decisions.append(item)
    st["phase"] = "BLOCKED_OR_DECISION"

    dec_md = task_workspace.pipeline_dir(task_dir) / "DECISIONS.md"
    opts_block = ""
    if options:
        opts_block = "\n".join(f"  - 选项 {i + 1}: {opt}" for i, opt in enumerate(options)) + "\n"
    append_text(
        dec_md,
        f"## [{did}] ({kind.upper()} / OPEN) {title}\n"
        f"- **登记时间**：{now_human()}\n"
        f"- **详情**：{summary}\n"
        + (f"- **候选项**：\n{opts_block}" if opts_block else "")
        + "\n",
    )
    return item


def _record_svn_commit(
    task_dir: Path,
    st: Dict[str, Any],
    *,
    rev: int,
    paths: List[str],
    summary: str,
) -> Dict[str, Any]:
    dedup_paths = list(dict.fromkeys(p.strip() for p in paths if p.strip()))
    committed_at = int(datetime.datetime.now().timestamp())
    st["svn"] = {
        "revision": int(rev),
        "changed_paths": dedup_paths,
        "commit_summary": summary,
        "committed_at": committed_at,
    }
    st["phase"] = "BUILD_WATCH"
    dlv = task_workspace.pipeline_dir(task_dir) / "DELIVERY.md"
    paths_md = "\n".join(f"- `{p}`" for p in dedup_paths) if dedup_paths else "- （未列明路径）"
    append_text(
        dlv,
        f"## SVN 提交记录 ({now_human()})\n"
        f"- **Revision**：`r{rev}`\n"
        f"- **提交说明**：{summary or '-'}\n"
        f"- **变更文件（{len(dedup_paths)}）**：\n{paths_md}\n\n",
    )
    return st["svn"]


def _fail_gate(
    code: str,
    task_id: str,
    phase: str,
    errors: List[str],
    *,
    next_commands: Optional[List[str]] = None,
) -> Tuple[int, Dict[str, Any]]:
    return 2, {
        "ok": False,
        "code": code,
        "task_id": task_id,
        "phase": phase,
        "gate_errors": errors,
        "next_instruction": "门禁未通过，请先按 `gate_errors` 与 `next_commands` 处理后再重新上报同一状态码。",
        "next_commands": next_commands or [],
        "must_stop_for_user": False,
    }


def cmd_checkpoint(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    code = str(args.code or "").strip().upper()
    if code not in CHECKPOINT_CODES:
        raise ValueError(f"Unsupported checkpoint code {code!r}; expected one of: {', '.join(CHECKPOINT_CODES)}")

    task_dir = Path(args.task_dir)
    store = _resolve_store(args, cfg)
    has_state = task_workspace.state_path(task_dir).is_file()
    if not has_state:
        if code not in ("CLOSEOUT_DONE", "TASK_ABORTED"):
            raise FileNotFoundError(f"Task directory or state.json not found: {task_dir}")
        board = store.get_board(include_closed=True)
        matched_t = next(
            (t for t in (board.get("tasks") or []) if t.get("task_id") == task_dir.name or str(t.get("task_dir") or "") == str(task_dir)),
            None,
        )
        st = {
            "task_id": str((matched_t or {}).get("task_id") or task_dir.name),
            "task_type": str((matched_t or {}).get("task_type") or "bug"),
            "jira": {"key": str((matched_t or {}).get("jira_key") or "")},
            "conversation_id": str((matched_t or {}).get("conv_id") or ""),
            "phase": str((matched_t or {}).get("phase") or "CLOSEOUT_WAIT"),
            "flow_seq": 0,
        }
    else:
        st = task_workspace.load_state(task_dir)

    task_id = str(st.get("task_id") or task_dir.name)
    task_type = str(st.get("task_type") or "bug")
    jira_key = str((st.get("jira") or {}).get("key") or task_id)
    conv_id = _resolve_conv_id(args, st)
    agent_kind = (
        normalize_agent_kind(getattr(args, "agent", ""))
        or normalize_agent_kind(str(st.get("agent_kind") or ""))
        or detect_agent_kind("", cfg)
    )
    if agent_kind and not st.get("agent_kind"):
        st["agent_kind"] = agent_kind
    bridge_hint_file = f"agent_bridges/{agent_kind}.py" if (agent_kind and agent_kind not in ("agy", "default")) else "agent_bridges/<agent>.py"
    summary = (args.summary or "").strip()
    detail = (args.detail or "").strip()
    dry_run = bool(getattr(args, "dry_run", False))
    sv = _script_vars()

    gate_warnings: List[str] = []
    actions_taken: List[str] = []
    next_commands: List[str] = []
    must_stop_for_user = False

    # ---- Pre-mutation Gate Validation ----
    if code == "VERIFY_PASSED":
        active_leases = _find_active_leases(store, task_id, conv_id)
        if active_leases and not getattr(args, "auto_release_lease", False):
            rel_cmds = [
                f"{sv['PY']} \"{sv['COORD']}\" release --lease-id \"{l['lease_id']}\" --note \"验证完成，PIE 已停止\""
                for l in active_leases
            ]
            lease_summary = ", ".join(f"{l['lease_id']}({l['resource_mode']})" for l in active_leases)
            rc, payload = _fail_gate(
                code,
                task_id,
                str(st.get("phase") or ""),
                [
                    f"仍持有活跃租约: {lease_summary}。"
                    "请先确认已停止本任务 PIE 并归还租约（或确认已停 PIE 后追加 --auto-release-lease）。"
                ],
                next_commands=rel_cmds,
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return rc

        rep_path = task_dir / "report.md"
        no_pie_reason = (getattr(args, "no_pie_reason", "") or "").strip()
        require_visual = bool(cfg.get("require_pie_visual_evidence", True))
        gate_errs: List[str] = []
        if not rep_path.is_file() or rep_path.stat().st_size < 150:
            gate_errs.append("`report.md` 缺失或内容过短，请先将根因总结与验收结论写入 `report.md`。")
        if not no_pie_reason:
            if task_type == "bug":
                if _count_real_files(task_dir / "after") == 0:
                    msg = "`after/` 下暂无修改后连续拍屏证据（纯非 PIE 改动请传 `--no-pie-reason \"...\"`）。"
                    if require_visual:
                        gate_errs.append(msg)
                    else:
                        gate_warnings.append(msg)
                if _count_real_files(task_dir / "before") == 0:
                    gate_warnings.append("`before/` 为空；如缺陷修改前可复现，请确认已在 report.md 说明或补齐对比证据。")
            else:
                if _count_real_files(task_dir / "rounds") == 0 and _count_real_files(task_dir / "after") == 0:
                    msg = "`rounds/` 下暂无自检通过证据（纯非 PIE 改动请传 `--no-pie-reason \"...\"`）。"
                    if require_visual:
                        gate_errs.append(msg)
                    else:
                        gate_warnings.append(msg)
        if gate_errs:
            rc, payload = _fail_gate(code, task_id, str(st.get("phase") or ""), gate_errs)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return rc

    if code == "SVN_COMMITTED":
        if not getattr(args, "rev", None) or int(args.rev) <= 0:
            rc, payload = _fail_gate(
                code,
                task_id,
                str(st.get("phase") or ""),
                ["`SVN_COMMITTED` 必须传入正整数 `--rev <REV>`。"],
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return rc

    if code == "JIRA_CLOSED":
        if not (getattr(args, "jira_status", "") or "").strip():
            rc, payload = _fail_gate(
                code,
                task_id,
                str(st.get("phase") or ""),
                ["`JIRA_CLOSED` 必须传入 `--jira-status \"<实际回读状态>\"`。"],
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return rc

    # ---- Monotonic sequence & phase/notify resolution ----
    seq = int(st.get("flow_seq") or 0) + 1
    st["flow_seq"] = seq
    target_phase = str(st.get("phase") or "INTAKE")
    notify_spec: Optional[Dict[str, Any]] = None
    next_instruction = ""

    if code == "INTAKE_DONE":
        target_phase = "VERIFY_AND_EXEC"
        eff_summary = summary or "已完成 Jira 与飞书信息收集，进入排查与验证"
        ver_skill = (
            f"{sv['SKILL_DIR']}\\agent-bugfix-verification\\SKILL.md"
            if task_type == "bug"
            else f"{sv['SKILL_DIR']}\\agent-feature-verification\\SKILL.md"
        )
        coord_proto = f"{sv['SKILL_DIR']}\\ra-coordinator-control\\references\\coordinator-protocol.md"
        notify_spec = {
            "level": "STATUS",
            "title": f"{jira_key} 信息收集完成",
            "body": f"阶段 `INTAKE` → `VERIFY_AND_EXEC`\n\n{eff_summary}",
            "dedup_key": f"flow:{task_id}:INTAKE_DONE:{seq}",
            "skip_if_watched": False,
        }
        next_instruction = (
            f"1) 用 `read_file` 阅读 `{ver_skill}` 与 `{coord_proto}`；\n"
            "2) 静态排查后将根因猜想写入 `report.md`（feature 同时整理 `spec.md` 与 AC 矩阵）；\n"
            "3) 定位根因/方案确认后执行下一步 `ra_flow.py checkpoint --code ROOT_CAUSE_CONFIRMED`。"
        )
        next_commands = [
            f"{sv['PY']} \"{sv['FLOW']}\" checkpoint --task-dir \"{task_dir}\" --code ROOT_CAUSE_CONFIRMED --summary \"<根因与改动思路>\""
        ]

    elif code == "ROOT_CAUSE_CONFIRMED":
        target_phase = "VERIFY_AND_EXEC"
        eff_summary = summary or "根因/方案已确认，准备实施修复并声明拟改文件"
        notify_spec = {
            "level": "STATUS",
            "title": f"{jira_key} 根因已定位",
            "body": eff_summary,
            "dedup_key": f"flow:{task_id}:ROOT_CAUSE_CONFIRMED:{seq}",
            "skip_if_watched": False,
        }
        engine_root_str = str(cfg.get("engine_root") or "").strip()
        engine_hint = f"UE 引擎源码（`{engine_root_str}`）" if engine_root_str else "UE 引擎源码目录"
        next_instruction = (
            f"1) **根因修复自审（硬规则）**：确认方案是在不改{engine_hint}的前提下于根因层干净正确修复；"
            "**严禁**因规避项目 C++（`Source/`、`Plugins/`）重新构建或 Editor/PIE 排队，而改用更绕的纯 TS/蓝图补丁（如延迟帧、定时器兜底、状态镜像）；"
            "若根因确实在引擎源码内或存在非流程成本的客观限制，立即改报 `--code NEEDS_DECISION` 呈报利弊请用户拍板；\n"
            "2) 改代码前先执行 `ra_coord.py declare-files --task-id <slug> --intent edit --file ...` 检查跨会话写冲突（exit 4 则暂停冲突文件）；\n"
            "3) 跨系统协作前核对 `scoped-hub-adoption` 技能，并将“根因所在层 vs 拟修改层”写入 `report.md`；\n"
            "4) 修改完成后报 `--code FIX_APPLIED`，或若直接进验证则报 `--code VERIFY_STARTED`。"
        )
        next_commands = [
            f"{sv['PY']} \"{sv['COORD']}\" declare-files --task-id \"{task_id}\" --intent edit --file \"<rel_path>\"",
            f"{sv['PY']} \"{sv['FLOW']}\" checkpoint --task-dir \"{task_dir}\" --code FIX_APPLIED --summary \"<改动简述>\"",
        ]

    elif code == "FIX_APPLIED":
        target_phase = "VERIFY_AND_EXEC"
        eff_summary = summary or "根因修复代码已落地，准备编译与复验"
        notify_spec = {
            "level": "STATUS",
            "title": f"{jira_key} 修改已落地",
            "body": eff_summary,
            "dedup_key": f"flow:{task_id}:FIX_APPLIED:{seq}",
            "skip_if_watched": False,
        }
        build_cfg_str = str(cfg.get("ue_build_config") or "").strip()
        build_label = f"{build_cfg_str} 编译" if build_cfg_str else "项目 C++ 编译"
        bridge = build_session_bridge(cfg, core_root=PLUGIN_ROOT, agent_kind=agent_kind)
        is_agy_target = (agent_kind == "agy") or (
            (not agent_kind) and str(cfg.get("coordinator_mode") or "agy").strip().lower() == "agy" and bridge.driver_name == "agy"
        )
        can_wake = is_agy_target or bridge.supports("send_message")
        queue_hint = (
            "协调器内置防饿死排队与自动唤醒，正常排队即可"
            if can_wake
            else f"协调器提供原子锁与排队晋升通知（补全 `{bridge_hint_file}` 的 `send_message` 后可自动唤醒）"
        )
        next_instruction = (
            f"1) 如涉及项目 C++ 修改、{build_label}或停编辑器，直接申请 `ra_coord.py acquire --mode EXCLUSIVE_SHUTDOWN_BUILD`（{queue_hint}）；\n"
            "2) 如需跑 PIE 复验，申请 `ra_coord.py acquire --mode PIE_EXCLUSIVE`；\n"
            "3) 取得租约开始验证时上报 `--code VERIFY_STARTED`。"
        )
        next_commands = [
            f"{sv['PY']} \"{sv['COORD']}\" acquire --task-id \"{task_id}\" --mode PIE_EXCLUSIVE --purpose \"修复后 PIE 复验\"",
            f"{sv['PY']} \"{sv['FLOW']}\" checkpoint --task-dir \"{task_dir}\" --code VERIFY_STARTED --summary \"开始编译/单测/PIE复验\"",
        ]

    elif code == "VERIFY_STARTED":
        target_phase = "VERIFY_AND_EXEC"
        eff_summary = summary or "开始执行编译、单测与 PIE 复验"
        active_leases = _find_active_leases(store, task_id, conv_id)
        build_cfg_str = str(cfg.get("ue_build_config") or "").strip()
        build_label = f"{build_cfg_str} 构建" if build_cfg_str else "项目 C++ 构建"
        if not active_leases:
            gate_warnings.append(f"当前未检测到活跃租约；若本轮将调用 PIE/写入型 `ue-mcp` 或 {build_label}，请先执行 `ra_coord.py acquire`。")
        notify_spec = {
            "level": "STATUS",
            "title": f"{jira_key} 开始复验",
            "body": eff_summary,
            "dedup_key": f"flow:{task_id}:VERIFY_STARTED:{seq}",
            "skip_if_watched": False,
        }
        is_agy_mode = str(cfg.get("coordinator_mode") or "agy").strip().lower() == "agy"
        wait_step = (
            "1) 异步 `run_js_scenario`/`wait_ready` 必须在同轮调用 `schedule`；\n"
            if is_agy_mode
            else "1) 提交异步 `run_js_scenario`/`wait_ready` 后按需轮询 `PollJob` 直至收敛；\n"
        )
        next_instruction = (
            wait_step
            + "2) 核验 `after/`（或 `rounds/`）连拍图与日志、还原全部临时复现资产改动、停自启 PIE；\n"
            + "3) 调用 `ra_coord.py release` 释放租约后，上报 `--code VERIFY_PASSED`。"
        )
        next_commands = [
            f"{sv['PY']} \"{sv['COORD']}\" release --task-id \"{task_id}\" --note \"验证完成，PIE 已停止\"",
            f"{sv['PY']} \"{sv['FLOW']}\" checkpoint --task-dir \"{task_dir}\" --code VERIFY_PASSED --summary \"<验收结论与修改文件数>\"",
        ]

    elif code == "VERIFY_PASSED":
        target_phase = "BLOCKED_OR_DECISION"
        no_pie_reason = (getattr(args, "no_pie_reason", "") or "").strip()
        eff_summary = summary or "全部验收通过，等待用户确认 SVN 提交清单"
        if not dry_run and getattr(args, "auto_release_lease", False):
            rel = _release_task_leases(store, task_id, conv_id, "auto-released on VERIFY_PASSED")
            if rel:
                actions_taken.append(f"released_leases:{','.join(rel)}")
        if no_pie_reason:
            detail = f"{detail} | no_pie_reason={no_pie_reason}".strip(" |")
        notify_spec = {
            "level": "DECISION",
            "title": f"请确认 {jira_key} SVN 提交清单",
            "body": (
                f"{eff_summary}\n\n"
                f"- 交付记录：`{task_dir / '_pipeline' / 'DELIVERY.md'}`\n"
                f"- 验收报告：`{task_dir / 'report.md'}`\n"
                "- 请确认是否提交上述变更，并告知是否预授权在 `RA/Editor` 未自动触发时自动执行一次 `SKIP_FETCH_ENGINE=true` rebuild。"
            ),
            "dedup_key": f"flow:{task_id}:VERIFY_PASSED:{seq}",
            "skip_if_watched": bool(getattr(args, "expect_ask_question", False)),
        }
        must_stop_for_user = True
        zsd_skill = Path(sv["SKILL_DIR"]) / "zero-svn-delivery" / "SKILL.md"
        next_instruction = (
            f"1) 用 `read_file` 阅读 `phase-3-4-delivery-and-watch.md` §1 与 `{zsd_skill}`（若工作区存在自定义版本则一并遵循），"
            "产出精确提交清单与排除项写入 `_pipeline/DELIVERY.md`；\n"
            "2) 向用户展示精确提交清单，并顺带询问是否预授权自动触发 `SKIP_FETCH_ENGINE=true` rebuild；\n"
            "3) **立即暂停等待用户明确确认**（严禁未确认直接 `svn commit`）。提交成功后上报 `--code SVN_COMMITTED --rev <REV>`。"
        )
        next_commands = [
            f"{sv['PY']} \"{sv['FLOW']}\" checkpoint --task-dir \"{task_dir}\" --code SVN_COMMITTED --rev <REV> --paths-file \"<paths_file>\" --summary \"<commit_msg>\""
        ]

    elif code in ("NEEDS_DECISION", "BLOCKED"):
        target_phase = "BLOCKED_OR_DECISION"
        kind = "blocker" if code == "BLOCKED" else "decision"
        dec_title = (getattr(args, "title", "") or "").strip() or (
            f"{jira_key} 任务阻塞待介入" if code == "BLOCKED" else f"{jira_key} 需要用户决策"
        )
        eff_summary = summary or dec_title
        options = list(getattr(args, "options", None) or [])
        if not dry_run:
            rel = _release_task_leases(store, task_id, conv_id, f"auto-released on {code}")
            if rel:
                actions_taken.append(f"released_leases:{','.join(rel)}")
            dec_item = _record_decision_item(
                task_dir, st, kind=kind, title=dec_title, summary=eff_summary, options=options
            )
            actions_taken.append(f"recorded_decision:{dec_item['id']}")

        opts_md = "\n".join(f"- 选项 {i + 1}：{o}" for i, o in enumerate(options))
        body = eff_summary + (f"\n\n{opts_md}" if opts_md else "")
        notify_spec = {
            "level": "BLOCKER" if code == "BLOCKED" else "DECISION",
            "title": dec_title,
            "body": body,
            "dedup_key": f"flow:{task_id}:{code}:{seq}",
            "skip_if_watched": bool(code == "NEEDS_DECISION" and getattr(args, "expect_ask_question", False)),
        }
        must_stop_for_user = True
        next_instruction = (
            "已自动释放所持租约并写入 `_pipeline/DECISIONS.md` 与飞书通知。\n"
            "请向用户清晰说明卡点/选项后**直接结束本轮进入 IDLE 等待回复**。"
        )

    elif code == "SVN_COMMITTED":
        target_phase = "BUILD_WATCH"
        rev = int(args.rev)
        paths: List[str] = list(getattr(args, "path", None) or [])
        paths_file = (getattr(args, "paths_file", "") or "").strip()
        if paths_file:
            raw_pf = Path(paths_file).read_text(encoding="utf-8-sig").strip()
            if raw_pf.startswith("["):
                paths.extend(str(p).strip() for p in json.loads(raw_pf) if str(p).strip())
            else:
                paths.extend(ln.strip() for ln in raw_pf.splitlines() if ln.strip())
        commit_msg = (getattr(args, "commit_msg", "") or summary or f"SVN commit r{rev}").strip()
        eff_summary = f"已提交 r{rev}（{len(dict.fromkeys(paths))} 文件），后台零 Token 监护 RA/Editor 打板中"
        if not dry_run:
            rel = _release_task_leases(store, task_id, conv_id, "auto-released on SVN_COMMITTED")
            if rel:
                actions_taken.append(f"released_leases:{','.join(rel)}")
            _record_svn_commit(task_dir, st, rev=rev, paths=paths, summary=commit_msg)
            actions_taken.append(f"recorded_svn:r{rev}")

        allow_rebuild = bool(getattr(args, "allow_auto_rebuild", False))
        jwk_cmd = f"{sv['PY']} \"{sv['JWK']}\" --task-dir \"{task_dir}\" --svn-rev {rev}"
        if allow_rebuild:
            jwk_cmd += " --allow-auto-rebuild"

        notify_spec = {
            "level": "STATUS",
            "title": f"{jira_key} 已提交 r{rev}",
            "body": eff_summary,
            "dedup_key": f"flow:{task_id}:SVN_COMMITTED:r{rev}",
            "skip_if_watched": False,
        }
        next_instruction = (
            f"1) 用 `run_command(WaitMsBeforeAsync=5000, NotificationTimeoutSeconds=5400)` 后台启动：\n"
            f"   `{jwk_cmd}`\n"
            "2) 启动后立即告知用户已进入后台零 Token 打板监护，**直接结束本轮等待唤醒**；\n"
            "3) 唤醒后按退出码上报：`0` → `--code BUILD_PASSED`；`2` 且归因/疑似本次提交 → `--code BUILD_FAILED`；"
            "`2` 且确认非本次提交 → `--code BUILD_PASSED --summary \"红盘已排除与本次提交无关\"`；`4` → `--code NEEDS_DECISION`。"
        )
        next_commands = [
            jwk_cmd,
            f"{sv['PY']} \"{sv['FLOW']}\" checkpoint --task-dir \"{task_dir}\" --code BUILD_PASSED --summary \"RA/Editor 打板通过\"",
        ]

    elif code == "BUILD_PASSED":
        target_phase = "CLOSEOUT_WAIT"
        svn_rev = (st.get("svn") or {}).get("revision")
        rev_tag = f"（r{svn_rev}）" if svn_rev else ""
        eff_summary = summary or f"Jenkins RA/Editor 打板校验完成{rev_tag}，待用户验收与审核 Jira 流转草案"
        bridge = build_session_bridge(cfg, core_root=PLUGIN_ROOT, agent_kind=agent_kind)
        is_agy_target = (agent_kind == "agy") or (
            (not agent_kind) and str(cfg.get("coordinator_mode") or "agy").strip().lower() == "agy" and bridge.driver_name == "agy"
        )
        can_archive = is_agy_target or bridge.supports("archive_session")
        close_tail = "清理临时工作区及归档会话。" if can_archive else "清理临时工作区。"
        notify_spec = {
            "level": "MILESTONE",
            "title": f"{jira_key} 打板通过{rev_tag}，待验收流转",
            "body": (
                f"{eff_summary}\n\n"
                f"- 交付详情：`{task_dir / '_pipeline' / 'DELIVERY.md'}`\n"
                f"- 请查看会话中预填的 Jira 流转原因与评论草案，验收后回复确认即可执行流转并{close_tail}"
            ),
            "dedup_key": f"flow:{task_id}:BUILD_PASSED:r{svn_rev or seq}",
            "skip_if_watched": False,
        }
        must_stop_for_user = True
        jira_preflight_cmd = (
            f"{sv['PY']} \"{sv['JIRA_CLI']}\" request get /issue/{jira_key} -p expand=names,editmeta,transitions,transitions.fields"
        )
        non_tech_policy = bool(cfg.get("jira_non_technical_comment_policy", True))
        comment_style = (
            "起草**不含代码/文件路径/类名/技术专业用语**的业务向评论（问题原因 + 修复方案 + 可选建议验证点）"
            if non_tech_policy
            else "起草简明的修复说明评论（问题原因 + 修复方案 + 可选建议验证点）"
        )
        close_ask = (
            "并顺带询问是否确认在流转与白名单清理完成后归档本会话"
            if can_archive
            else "并顺带询问是否确认在流转完成后清理临时工作区"
        )
        next_instruction = (
            f"1) **立即执行只读 Jira Preflight**（若本任务关联有效 Jira 单号）：先阅读 `{sv['SKILL_DIR']}\\jira-ra-ops\\SKILL.md` 并运行下方只读查询拉取实时 `transitions` 与 `transitions.fields`；\n"
            f"2) 按 `jira-ra-ops` 规范**自主挑选最合适的流转按钮与必填原因字段**，{comment_style}；\n"
            f"3) 将打板核验结论 + 预填 Jira 流转预览（原因与评论全文，供一键审核）一并呈现给用户，{close_ask}，随后**直接结束本轮等待用户确认**；获批后再读取 `phase-5-closeout-and-cleanup.md` 执行收尾。"
        )
        next_commands = [
            jira_preflight_cmd,
            f"{sv['PY']} \"{sv['FLOW']}\" checkpoint --task-dir \"{task_dir}\" --code JIRA_CLOSED --jira-status \"<回读最终状态>\" --summary \"<流转备注>\"",
        ]

    elif code == "BUILD_FAILED":
        target_phase = "BLOCKED_OR_DECISION"
        eff_summary = summary or "Jenkins RA/Editor 构建因本次提交或疑似相关原因失败，需人工定夺或修复"
        if not dry_run:
            rel = _release_task_leases(store, task_id, conv_id, "auto-released on BUILD_FAILED")
            if rel:
                actions_taken.append(f"released_leases:{','.join(rel)}")
            dec_item = _record_decision_item(
                task_dir,
                st,
                kind="blocker",
                title=f"{jira_key} Jenkins 构建失败",
                summary=eff_summary,
                options=["回退阶段 2 修复后重新验证提交", "确认具体原因后再决定处置"],
            )
            actions_taken.append(f"recorded_decision:{dec_item['id']}")
        notify_spec = {
            "level": "BLOCKER",
            "title": f"{jira_key} Jenkins 构建失败",
            "body": f"{eff_summary}\n\n- 交付/诊断记录：`{task_dir / '_pipeline' / 'DELIVERY.md'}`",
            "dedup_key": f"flow:{task_id}:BUILD_FAILED:{seq}",
            "skip_if_watched": False,
        }
        must_stop_for_user = True
        next_instruction = (
            "1) 确保三步归因证据已写入 `_pipeline/DELIVERY.md`；\n"
            "2) 向用户汇报失败原因与选项，**停止执行并等待用户决定**。"
        )

    elif code == "JIRA_CLOSED":
        target_phase = "CLOSEOUT_WAIT"
        j_status = (getattr(args, "jira_status", "") or "").strip()
        eff_summary = summary or f"Jira 已流转至 {j_status}，准备归档与白名单清理"
        if not dry_run:
            st.setdefault("jira", {})["closed_status"] = j_status
            actions_taken.append(f"recorded_jira_close:{j_status}")
        notify_spec = {
            "level": "STATUS",
            "title": f"{jira_key} Jira 已流转 ({j_status})",
            "body": eff_summary,
            "dedup_key": f"flow:{task_id}:JIRA_CLOSED:{seq}",
            "skip_if_watched": False,
        }
        proj_root = Path(str(cfg.get("project_root") or st.get("project_root") or r"C:\Zero"))
        arch_raw = str(cfg.get("archive_doc_dir") or "").strip()
        if arch_raw:
            arch_path = Path(arch_raw) if Path(arch_raw).is_absolute() else (proj_root / arch_raw)
            hist_step = f"1) 如有源码改动，将根因与修改说明留档至 `{arch_path}`；\n"
        else:
            hist_step = "1) 如有值得沉淀的根因与修改说明，确认关键结论已完整留存（可按项目 `.agents/records/` 规范留档，或在个人 `config.json` 配置 `archive_doc_dir`）；\n"
        bridge = build_session_bridge(cfg, core_root=PLUGIN_ROOT, agent_kind=agent_kind)
        is_agy_target = (agent_kind == "agy") or (
            (not agent_kind) and str(cfg.get("coordinator_mode") or "agy").strip().lower() == "agy" and bridge.driver_name == "agy"
        )
        can_archive = is_agy_target or bridge.supports("archive_session")
        archive_hint = (
            "3) 上报 `--code CLOSEOUT_DONE` 注销协调器任务并做最终 `svn status` 检查，随后按用户二次确认执行 `ra_coord.py archive-session` 归档本会话。"
            if can_archive
            else f"3) 上报 `--code CLOSEOUT_DONE` 注销协调器任务并做最终 `svn status` 检查即可收口（若已在 `{bridge_hint_file}` 补全 `archive_session` 可自动解锁会话归档）。"
        )
        next_instruction = (
            hist_step
            + "2) 运行 `task_workspace.py cleanup --dry-run` 核对；若用户尚未确认清理，发起确认，获确认后执行 `--confirm`；\n"
            + archive_hint
        )
        next_commands = [
            f"{sv['PY']} \"{sv['WS']}\" cleanup --task-dir \"{task_dir}\" --dry-run",
            f"{sv['PY']} \"{sv['WS']}\" cleanup --task-dir \"{task_dir}\" --confirm",
            f"{sv['PY']} \"{sv['FLOW']}\" checkpoint --task-dir \"{task_dir}\" --code CLOSEOUT_DONE --summary \"已完成归档与清理\"",
        ]

    elif code == "CLOSEOUT_DONE":
        target_phase = "CLOSED"
        eff_summary = summary or "工作区已清理，任务正式收尾注销"
        notify_spec = {
            "level": "STATUS",
            "title": f"{jira_key} 已完成收尾",
            "body": eff_summary,
            "dedup_key": f"flow:{task_id}:CLOSEOUT_DONE:{seq}",
            "skip_if_watched": False,
        }
        proj_root = str(cfg.get("project_root") or st.get("project_root") or r"C:\Zero")
        bridge = build_session_bridge(cfg, core_root=PLUGIN_ROOT, agent_kind=agent_kind)
        is_agy_target = (agent_kind == "agy") or (
            (not agent_kind) and str(cfg.get("coordinator_mode") or "agy").strip().lower() == "agy" and bridge.driver_name == "agy"
        )
        can_archive = is_agy_target or bridge.supports("archive_session")
        archive_cmd = (
            f"{sv['PY']} \"{sv['COORD']}\" archive-session --task-id \"{task_id}\" --reason \"任务完成并经用户确认归档\""
        )
        if can_archive:
            next_instruction = (
                f"1) 运行一次轻量 `svn status` 确认 `{proj_root}` 无临时目录或测试桩残留；\n"
                "2) 若用户已明确二次确认归档本会话，执行下方 `ra_coord.py archive-session`（默认空闲后由协调器守护进程通过 Agent Session Bridge 自动归档），随后输出最终结语并立即结束本轮进入 `IDLE`；\n"
                "3) 若用户尚未确认归档，向用户总结收尾结果并二次确认“任务已解绑与清理完毕，是否现在归档本会话？”（严禁调用不可逆的删除会话接口）。"
            )
            next_commands = [archive_cmd]
        else:
            next_instruction = (
                f"1) 运行一次轻量 `svn status` 确认 `{proj_root}` 无临时目录或测试桩残留；\n"
                f"2) 向用户总结收尾结果即可完成本任务（如需支持自动归档，可按 `AGENT_BRIDGE_CONTRACT.md` 补全 `{bridge_hint_file}` 的 `archive_session`）。"
            )
            next_commands = []

    elif code == "TASK_ABORTED":
        target_phase = "CLOSED"
        eff_summary = summary or "用户明确声明任务终止，已释放租约并向协调器注销解绑"
        if not dry_run:
            rel = _release_task_leases(store, task_id, conv_id, "auto-released on TASK_ABORTED")
            if rel:
                actions_taken.append(f"released_leases:{','.join(rel)}")
            st["aborted"] = True
            st["aborted_at"] = now_iso()
            st["aborted_reason"] = eff_summary
        notify_spec = {
            "level": "STATUS",
            "title": f"{jira_key} 任务已终止解绑",
            "body": eff_summary,
            "dedup_key": f"flow:{task_id}:TASK_ABORTED:{seq}",
            "skip_if_watched": False,
        }
        bridge = build_session_bridge(cfg, core_root=PLUGIN_ROOT, agent_kind=agent_kind)
        is_agy_target = (agent_kind == "agy") or (
            (not agent_kind) and str(cfg.get("coordinator_mode") or "agy").strip().lower() == "agy" and bridge.driver_name == "agy"
        )
        can_archive = is_agy_target or bridge.supports("archive_session")
        archive_cmd = (
            f"{sv['PY']} \"{sv['COORD']}\" archive-session --task-id \"{task_id}\" --reason \"用户声明任务终止并确认归档\""
        )
        next_instruction = (
            "1) 确认已停掉本任务自启 PIE 与仍在运行的后台任务（如 `jenkins_watch.py`、`schedule` 定时器）；\n"
            "2) 运行 `svn status` 向用户清晰汇报遗留的未提交代码/临时复现资产及临时工作区目录，确认代码/资产还原或保留、临时工作区白名单清理或保留；\n"
            + (
                "3) 现场处置妥当并**经用户二次确认归档**后，执行下方 `ra_coord.py archive-session` 登记空闲后自动归档，随后输出最终结语并立即结束本轮进入 `IDLE`（严禁调用不可逆的删除会话接口）。"
                if can_archive
                else "3) 现场处置妥当后向用户汇报收口结论即可结束本任务。"
            )
        )
        next_commands = []
        if task_dir.exists():
            next_commands.append(f"{sv['PY']} \"{sv['WS']}\" cleanup --task-dir \"{task_dir}\" --dry-run")
        if can_archive:
            next_commands.append(archive_cmd)

    # ---- Send Feishu notification & persist dual ledgers ----
    feishu_res: Dict[str, Any] = {"ok": True, "status": "none"}
    feishu_handled_by_flow = False
    if notify_spec is not None:
        feishu_res = _send_feishu(
            args=args,
            cfg=cfg,
            task_dir=task_dir,
            conv_id=conv_id,
            level=notify_spec["level"],
            title=notify_spec["title"],
            body=notify_spec["body"],
            dedup_key=notify_spec["dedup_key"],
            skip_if_watched=bool(notify_spec.get("skip_if_watched")),
        )
        feishu_handled_by_flow = bool(feishu_res.get("ok"))

    editor_cleanup: Optional[Dict[str, Any]] = None
    if not dry_run:
        if has_state and task_workspace.state_path(task_dir).is_file():
            latest_st = task_workspace.load_state(task_dir)
            if "notifications_sent" in latest_st:
                st["notifications_sent"] = latest_st["notifications_sent"]
            st["phase"] = target_phase
            st["last_checkpoint"] = {"code": code, "at": now_iso(), "summary": eff_summary}
            task_workspace.save_state(task_dir, st)
            task_workspace._append_timeline(
                task_dir,
                target_phase,
                f"[{code}] {eff_summary}",
                detail or "",
            )
            actions_taken.append(f"workspace_phase:{target_phase}")
        elif not has_state:
            actions_taken.append("workspace_already_cleaned")

        if code in ("CLOSEOUT_DONE", "TASK_ABORTED"):
            coord_res = store.unregister_task(
                task_id=task_id,
                final_phase="CLOSED",
                feishu_handled=feishu_handled_by_flow,
            )
            actions_taken.append("coord_unregistered" if coord_res.get("ok") else "coord_unregister_skipped")
            if not getattr(args, "keep_editor", False):
                editor_cleanup = cleanup_idle_agent_editors(
                    store,
                    owner_task_id=task_id,
                    reason="task_aborted" if code == "TASK_ABORTED" else "closeout_done",
                )
                if editor_cleanup.get("closed_pids"):
                    actions_taken.append(
                        f"closed_editors:{','.join(str(p) for p in editor_cleanup['closed_pids'])}"
                    )
        else:
            coord_res = _sync_coordinator_task(
                store,
                task_id=task_id,
                conv_id=conv_id,
                st=st,
                task_dir=task_dir,
                phase=target_phase,
                summary=eff_summary,
                note=f"[{code}] {detail}".strip(),
                feishu_handled=feishu_handled_by_flow,
                agent_kind=agent_kind,
            )
            actions_taken.append(f"coord_synced:{target_phase}" if coord_res.get("ok") else "coord_sync_skipped")

    out_payload: Dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "code": code,
        "task_id": task_id,
        "jira_key": jira_key,
        "phase": target_phase,
        "conv_id": conv_id,
        "agent_kind": agent_kind,
        "actions_taken": actions_taken,
        "gate_warnings": gate_warnings,
        "feishu": feishu_res,
        "must_stop_for_user": must_stop_for_user,
        "next_instruction": next_instruction,
        "next_commands": next_commands,
    }
    if editor_cleanup is not None:
        out_payload["editor_cleanup"] = editor_cleanup
    print(json.dumps(out_payload, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    task_dir = Path(args.task_dir)
    st = task_workspace.load_state(task_dir)
    task_id = str(st.get("task_id") or task_dir.name)
    conv_id = _resolve_conv_id(args, st)
    store = _resolve_store(args, cfg)
    leases = _find_active_leases(store, task_id, conv_id)
    open_dec = [d for d in (st.get("decisions") or []) if d.get("status") == "OPEN"]
    print(
        json.dumps(
            {
                "ok": True,
                "task_id": task_id,
                "phase": st.get("phase"),
                "last_checkpoint": st.get("last_checkpoint"),
                "active_leases": leases,
                "open_decisions": open_dec,
                "svn": st.get("svn"),
                "jenkins": st.get("jenkins"),
                "available_codes": CODE_DESCRIPTIONS,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_codes(_args: argparse.Namespace, _cfg: Dict[str, Any]) -> int:
    print(json.dumps(CODE_DESCRIPTIONS, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Unified checkpoint & directive driver for /ra-task-flow.")
    p.add_argument("--config", default="", help="Optional path to ra-task-pipeline config.json")
    p.add_argument("--db", default="", help="Optional override path to coordinator.sqlite")
    p.add_argument("--bridge-db", default="", help="Optional override path to bridge.sqlite")
    p.add_argument("--owner-open-id", default="", help="Optional override recipient open_id")
    sub = p.add_subparsers(dest="cmd", required=True)

    for alias in ("checkpoint", "report"):
        pc = sub.add_parser(alias, help="Report a fine-grained checkpoint code, sync ledgers/Feishu, and get next instruction")
        pc.add_argument("--task-dir", required=True)
        pc.add_argument("--code", required=True, choices=list(CHECKPOINT_CODES))
        pc.add_argument("--summary", default="", help="Concise milestone/finding summary")
        pc.add_argument("--detail", default="", help="Extra detail for TIMELINE.md / coordinator note")
        pc.add_argument("--title", default="", help="Title for NEEDS_DECISION / BLOCKED")
        pc.add_argument("--options", action="append", default=[], help="Repeatable option for NEEDS_DECISION")
        pc.add_argument("--rev", type=int, default=0, help="SVN revision for SVN_COMMITTED")
        pc.add_argument("--path", action="append", default=[], help="Committed path for SVN_COMMITTED")
        pc.add_argument("--paths-file", default="", help="File listing committed paths for SVN_COMMITTED")
        pc.add_argument("--commit-msg", default="", help="Commit summary for SVN_COMMITTED")
        pc.add_argument("--allow-auto-rebuild", action="store_true", help="Include --allow-auto-rebuild in returned jenkins_watch command")
        pc.add_argument("--jira-status", default="", help="Verified final Jira status for JIRA_CLOSED")
        pc.add_argument("--no-pie-reason", default="", help="Explicit reason why PIE before/after screenshots are N/A on VERIFY_PASSED")
        pc.add_argument("--auto-release-lease", action="store_true", help="Auto-release active lease on VERIFY_PASSED")
        pc.add_argument("--keep-editor", action="store_true", help="Do not auto-close idle agent-owned Editors on CLOSEOUT_DONE")
        pc.add_argument("--expect-ask-question", action="store_true", help="Pass --skip-if-watched when Worker immediately follows with ask_question")
        pc.add_argument("--conv-id", default="")
        pc.add_argument("--agent", default="", help="Optional host Agent kind (e.g. agy, codex, claude, trae; auto-detected if omitted)")
        # Test-harness only: agents MUST NOT pass --no-notify unless the user explicitly asks to mute Feishu;
        # whether Feishu notifications are enabled is controlled by config.json `feishu_notify_enabled`.
        pc.add_argument("--no-notify", action="store_true", help=argparse.SUPPRESS)
        pc.add_argument("--dry-run", action="store_true", help="Validate gates & preview Feishu/next_instruction without mutating state")
        pc.set_defaults(func=cmd_checkpoint)

    ps = sub.add_parser("status", help="Inspect current flow state, leases, and open decisions")
    ps.add_argument("--task-dir", required=True)
    ps.add_argument("--conv-id", default="")
    ps.set_defaults(func=cmd_status)

    pk = sub.add_parser("codes", help="List supported checkpoint codes")
    pk.set_defaults(func=cmd_codes)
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
