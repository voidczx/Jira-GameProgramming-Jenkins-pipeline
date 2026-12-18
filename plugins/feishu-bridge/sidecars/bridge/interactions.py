#!/usr/bin/env python3
"""Interactive prompt (ask_question / permission / command confirmation) helpers for feishu-bridge."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple


CONFIRM_INTERACTION_KEYS = (
    "runCommand",
    "sendCommandInput",
    "openBrowserUrl",
    "readUrlContent",
    "mcp",
    "approvalInteraction",
    "runExtensionCode",
    "executeBrowserJavascript",
    "captureBrowserScreenshot",
    "clickBrowserPixel",
    "browserAction",
    "openBrowserSetup",
    "confirmBrowserSetup",
    "deploy",
    "taskResolution",
)

ALL_INTERACTION_KEYS = ("askQuestion", "permission", "filePermission", "elicitation") + CONFIRM_INTERACTION_KEYS

YES_WORDS = {"y", "yes", "ok", "okay", "allow", "confirm", "approve", "允许", "同意", "确认", "批准", "执行", "继续", "1"}
NO_WORDS = {"n", "no", "deny", "reject", "cancel", "abort", "0", "拒绝", "不同意", "取消", "禁止", "跳过"}
SESSION_WORDS = {"session", "conv", "conversation", "s", "2", "本会话", "本次会话", "会话"}
WORKSPACE_WORDS = {"workspace", "ws", "project", "w", "3", "工作区", "本项目", "项目"}
CANCEL_WORDS = {"cancel", "abort", "取消", "放弃"}
SKIP_WORDS = {"skip", "跳过"}


def extract_waiting_interaction(summary: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extract normalized active waiting interaction metadata from a trajectorySummary."""
    waiting_steps = summary.get("waitingSteps") or []
    if not waiting_steps:
        return None
    entry = waiting_steps[0] or {}
    step = entry.get("step") if isinstance(entry.get("step"), dict) else entry
    if not isinstance(step, dict):
        return None
    meta = step.get("metadata") or {}
    step_info = meta.get("sourceTrajectoryStepInfo") or {}
    trajectory_id = str(step_info.get("trajectoryId") or summary.get("trajectoryId") or "")
    try:
        step_index = int(step_info.get("stepIndex", -1))
    except (TypeError, ValueError):
        step_index = -1

    req = step.get("requestedInteraction") or {}
    kind = ""
    spec: Dict[str, Any] = {}
    for k in ALL_INTERACTION_KEYS:
        if k in req and req[k] is not None:
            kind = k
            spec = dict(req[k]) if isinstance(req[k], dict) else {}
            break

    # Fallback: check step.askQuestion if requestedInteraction is absent
    if not kind and isinstance(step.get("askQuestion"), dict):
        kind = "askQuestion"
        spec = dict(step["askQuestion"])

    if not kind:
        kind = "unknown"

    # Enrich runCommand / tool details from step payload when spec is empty
    extra: Dict[str, Any] = {}
    if isinstance(step.get("runCommand"), dict):
        rc = step["runCommand"]
        extra["commandLine"] = str(rc.get("commandLine") or rc.get("proposedCommandLine") or "")
        extra["cwd"] = str(rc.get("cwd") or "")
    elif isinstance(step.get("generic"), dict):
        extra["genericArgs"] = (step["generic"].get("args") or {})
    if isinstance(meta.get("toolCall"), dict):
        extra["toolName"] = str(meta["toolCall"].get("name") or "")

    waiting_key = f"{trajectory_id}:{step_index}:{kind}"
    return {
        "waiting_key": waiting_key,
        "trajectory_id": trajectory_id,
        "step_index": step_index,
        "kind": kind,
        "spec": spec,
        "extra": extra,
    }


def _ask_questions_list(info: Dict[str, Any]) -> List[Dict[str, Any]]:
    spec = info.get("spec") or {}
    qs = spec.get("questions") or []
    if qs:
        return list(qs)
    # Fallback from generic.args.questions JSON string if needed
    raw_qs = ((info.get("extra") or {}).get("genericArgs") or {}).get("questions")
    if isinstance(raw_qs, str):
        try:
            parsed = json.loads(raw_qs)
            if isinstance(parsed, list):
                out = []
                for q in parsed:
                    opts = [{"id": str(i + 1), "text": str(o)} for i, o in enumerate(q.get("options") or [])]
                    out.append(
                        {
                            "question": str(q.get("question") or ""),
                            "isMultiSelect": bool(q.get("is_multi_select")),
                            "options": opts,
                        }
                    )
                return out
        except Exception:
            pass
    return []


def format_waiting_prompt_markdown(title: str, conv_id: str, info: Dict[str, Any]) -> str:
    """Format a pending waiting interaction into mobile-friendly Feishu Markdown."""
    kind = info.get("kind") or "unknown"
    spec = info.get("spec") or {}
    extra = info.get("extra") or {}
    header = f"⏸️ **等待你的操作 · {title or conv_id[:8]}** (`{conv_id[:8]}`)"

    if kind == "askQuestion":
        qs = _ask_questions_list(info)
        lines = [header, "会话弹出了 **选择卡片（ask_question）**：\n"]
        for qi, q in enumerate(qs, start=1):
            multi = " `[多选]`" if q.get("isMultiSelect") else ""
            lines.append(f"**Q{qi}. {q.get('question', '')}**{multi}")
            for oi, opt in enumerate(q.get("options") or [], start=1):
                oid = str(opt.get("id") or oi)
                lines.append(f"  `{oid}.` {opt.get('text', '')}")
            lines.append("")
        if len(qs) <= 1:
            hint = (
                "> 回复本消息输入选项编号即可（如 `1`；多选用 `1,2`；也可直接发自定义文本，或发 `cancel` 取消 / `/stop` 打断）"
            )
        else:
            sample = "; ".join(["1"] * len(qs))
            hint = (
                f"> 共 {len(qs)} 题，回复本消息按顺序作答（用 `;` 或换行分隔，如 `{sample}`；"
                f"也可发 `/ans {sample}`、`cancel` 取消或 `/stop` 打断）"
            )
        lines.append(hint)
        return "\n".join(lines)

    if kind == "permission":
        res = spec.get("resource") or {}
        action = str(res.get("action") or spec.get("actionDescription") or "permission")
        target = str(res.get("target") or "")
        reason = str(spec.get("reason") or "")
        lines = [header, "会话请求 **权限确认（permission）**："]
        lines.append(f"- **操作**：`{action}`")
        if target:
            lines.append(f"- **目标**：`{target[:500]}`")
        if reason:
            lines.append(f"- **原因**：{reason[:300]}")
        lines.append("\n> 回复本消息：`y`（本次允许）/ `session`（本会话允许）/ `workspace`（工作区允许）/ `n`（拒绝）/ `/stop`（打断）")
        return "\n".join(lines)

    if kind == "filePermission":
        uri = str(spec.get("absolutePathUri") or "")
        reason = str(spec.get("blockReason") or "")
        lines = [header, "会话请求 **文件访问权限（file_permission）**："]
        if uri:
            lines.append(f"- **路径**：`{uri}`")
        if reason:
            lines.append(f"- **原因**：`{reason}`")
        lines.append("\n> 回复本消息：`y`（本次允许）/ `session`（本会话允许）/ `n`（拒绝）/ `/stop`（打断）")
        return "\n".join(lines)

    if kind == "runCommand":
        cmd = str(extra.get("commandLine") or "")
        cwd = str(extra.get("cwd") or "")
        lines = [header, "会话请求 **确认执行命令（run_command）**："]
        if cmd:
            lines.append(f"```text\n{cmd[:800]}\n```")
        if cwd:
            lines.append(f"- **目录**：`{cwd}`")
        lines.append("\n> 回复本消息：`y`（允许执行）/ `n`（拒绝）/ `/stop`（打断会话）")
        return "\n".join(lines)

    if kind == "taskResolution":
        lines = [header, "会话请求 **任务确认（task_resolution）**："]
        if spec.get("title"):
            lines.append(f"- **标题**：{spec['title']}")
        if spec.get("description"):
            lines.append(f"- **说明**：{str(spec['description'])[:400]}")
        lines.append("\n> 回复本消息：`y`（确认）/ `n`（拒绝）/ `/stop`（打断）")
        return "\n".join(lines)

    # Generic confirmation prompt
    detail = ""
    if extra.get("toolName"):
        detail = f"工具 `{extra['toolName']}`"
    elif spec:
        detail = json.dumps(spec, ensure_ascii=False)[:400]
    lines = [header, f"会话正在等待交互确认（`{kind}`）{('：' + detail) if detail else ''}。"]
    lines.append("\n> 回复本消息：`y`（确认）/ `n`（拒绝）/ `/stop`（打断会话）")
    return "\n".join(lines)


def _match_option_ids(token: str, options: List[Dict[str, Any]], multi: bool) -> Tuple[Optional[List[str]], str]:
    """Match comma/space-separated option numbers or IDs against question options."""
    valid_ids = [str(o.get("id") or i) for i, o in enumerate(options, start=1)]
    parts = [p.strip() for p in re.split(r"[\s,，、]+", token.strip()) if p.strip()]
    if not parts:
        return None, ""
    if not multi and len(parts) > 1:
        return None, ""
    matched: List[str] = []
    for p in parts:
        # Exact ID match
        if p in valid_ids:
            if p not in matched:
                matched.append(p)
            continue
        # 1-based ordinal fallback
        if p.isdigit():
            idx = int(p)
            if 1 <= idx <= len(options):
                oid = valid_ids[idx - 1]
                if oid not in matched:
                    matched.append(oid)
                continue
        return None, ""
    return matched, ""


def parse_interaction_reply(
    raw_text: str,
    info: Dict[str, Any],
    allow_free_text_ask: bool = True,
) -> Tuple[Optional[Dict[str, Any]], str, str]:
    """
    Parse user reply text into (interaction_rpc_payload, summary_text, error_msg).
    If parsed successfully, error_msg == ''.
    """
    text = (raw_text or "").strip()
    if not text:
        return None, "", "回复内容不能为空。"

    kind = info.get("kind") or "unknown"
    spec = info.get("spec") or {}
    low = text.lower()
    base = {
        "trajectoryId": info.get("trajectory_id") or "",
        "stepIndex": int(info.get("step_index", 0)),
    }

    if kind == "askQuestion":
        qs = _ask_questions_list(info)
        if low in CANCEL_WORDS:
            payload = dict(base, askQuestion={"responses": [], "cancelled": True})
            return payload, "取消该问题卡片", ""

        if not qs:
            if allow_free_text_ask:
                payload = dict(
                    base,
                    askQuestion={
                        "responses": [{"question": "", "options": [], "writeInResponse": text, "skipped": False}],
                        "cancelled": False,
                    },
                )
                return payload, f"文本回复：{text}", ""
            return None, "", "未解析到题目结构，请发 `/stop` 或 `/steer <指令>`。"

        n_q = len(qs)
        # Split multi-question answers
        if n_q == 1:
            segments = [text]
        else:
            if ";" in text or "；" in text or "\n" in text:
                segments = [s.strip() for s in re.split(r"[;；\n]+", text) if s.strip()]
            else:
                ws_parts = [s.strip() for s in re.split(r"[\s,，]+", text) if s.strip()]
                if len(ws_parts) == n_q and all(
                    (p.lower() in SKIP_WORDS or p.isdigit()) for p in ws_parts
                ):
                    segments = ws_parts
                else:
                    segments = [text]

        if len(segments) == n_q:
            responses: List[Dict[str, Any]] = []
            desc_parts: List[str] = []
            all_valid = True
            for qi, (seg, q) in enumerate(zip(segments, qs), start=1):
                q_text = str(q.get("question") or "")
                q_opts = list(q.get("options") or [])
                is_multi = bool(q.get("isMultiSelect"))
                if seg.lower() in SKIP_WORDS:
                    responses.append(
                        {
                            "question": q_text,
                            "options": q_opts,
                            "isMultiSelect": is_multi,
                            "selectedOptionIds": [],
                            "writeInResponse": "",
                            "skipped": True,
                        }
                    )
                    desc_parts.append(f"Q{qi}: 跳过")
                    continue

                matched_ids, _ = _match_option_ids(seg, q_opts, multi=is_multi)
                if matched_ids:
                    id_to_text = {str(o.get("id") or i): str(o.get("text") or "") for i, o in enumerate(q_opts, start=1)}
                    chosen_txt = " + ".join(f"[{oid}] {id_to_text.get(oid, '')}" for oid in matched_ids)
                    responses.append(
                        {
                            "question": q_text,
                            "options": q_opts,
                            "isMultiSelect": is_multi,
                            "selectedOptionIds": matched_ids,
                            "writeInResponse": "",
                            "skipped": False,
                        }
                    )
                    desc_parts.append(f"Q{qi}: {chosen_txt}")
                elif allow_free_text_ask:
                    responses.append(
                        {
                            "question": q_text,
                            "options": q_opts,
                            "isMultiSelect": is_multi,
                            "selectedOptionIds": [],
                            "writeInResponse": seg,
                            "skipped": False,
                        }
                    )
                    desc_parts.append(f"Q{qi}: 自定义「{seg}」")
                else:
                    all_valid = False
                    break

            if all_valid:
                payload = dict(base, askQuestion={"responses": responses, "cancelled": False})
                return payload, "\n".join(desc_parts), ""

        # Multiple questions but user gave a single free-form text instruction
        if allow_free_text_ask:
            responses = []
            for qi, q in enumerate(qs):
                responses.append(
                    {
                        "question": str(q.get("question") or ""),
                        "options": list(q.get("options") or []),
                        "isMultiSelect": bool(q.get("isMultiSelect")),
                        "selectedOptionIds": [],
                        "writeInResponse": text if qi == 0 else "",
                        "skipped": qi > 0,
                    }
                )
            payload = dict(base, askQuestion={"responses": responses, "cancelled": False})
            return payload, f"自由文本回复：{text}", ""

        sample = "; ".join(["1"] * n_q)
        return None, "", f"当前有 {n_q} 个问题，请按顺序作答（例如 `{sample}`），或发 `cancel` / `/stop`。"

    if kind in ("permission", "filePermission"):
        first_tok = low.split()[0]
        rest = text[len(text.split()[0]) :].strip()
        allow: Optional[bool] = None
        scope = "PERMISSION_SCOPE_ONCE"
        if first_tok in YES_WORDS:
            allow = True
            scope = "PERMISSION_SCOPE_ONCE"
        elif first_tok in SESSION_WORDS:
            allow = True
            scope = "PERMISSION_SCOPE_CONVERSATION"
        elif first_tok in WORKSPACE_WORDS:
            allow = True
            scope = "PERMISSION_SCOPE_WORKSPACE"
        elif first_tok in NO_WORDS:
            allow = False

        if allow is None:
            return (
                None,
                "",
                "会话正在等待权限确认，请回复 `y`（本次允许）、`session`（本会话允许）、`workspace`（工作区允许）或 `n`（拒绝），也可发 `/stop` 打断。",
            )

        if kind == "permission":
            payload = dict(
                base,
                permission={
                    "allow": allow,
                    "scope": scope,
                    "userDenyInstruction": rest if not allow else "",
                },
            )
        else:
            payload = dict(
                base,
                filePermission={
                    "allow": allow,
                    "scope": scope,
                    "absolutePathUri": str(spec.get("absolutePathUri") or ""),
                },
            )
        lbl = f"允许（{scope}）" if allow else (f"拒绝（{rest}）" if rest else "拒绝")
        return payload, lbl, ""

    # Confirm-based interactions (runCommand, mcp, openBrowserUrl, approvalInteraction, etc.)
    first_tok = low.split()[0]
    rest = text[len(text.split()[0]) :].strip()
    if first_tok in YES_WORDS:
        confirm = True
    elif first_tok in NO_WORDS:
        confirm = False
    else:
        return (
            None,
            "",
            f"会话正在等待确认（`{kind}`），请回复 `y`（允许）或 `n`（拒绝），或发 `/stop` 打断 / `/steer <指令>` 强制引导。",
        )

    if kind == "runCommand":
        cmd_line = str((info.get("extra") or {}).get("commandLine") or "")
        body: Dict[str, Any] = {"confirm": confirm}
        if cmd_line:
            body["proposedCommandLine"] = cmd_line
            body["submittedCommandLine"] = cmd_line
        payload = dict(base, runCommand=body)
    elif kind in CONFIRM_INTERACTION_KEYS:
        payload = dict(base, **{kind: {"confirm": confirm}})
    else:
        payload = dict(base, approvalInteraction={"confirm": confirm})

    lbl = "确认允许" if confirm else (f"拒绝（{rest}）" if rest else "拒绝")
    return payload, lbl, ""


def build_fallback_decision_text(info: Dict[str, Any], payload: Dict[str, Any], summary_text: str) -> str:
    """Build a crisp continuation prompt when HandleCascadeUserInteraction is unavailable (e.g. HTTP 403)."""
    kind = info.get("kind") or "unknown"
    if kind == "askQuestion":
        aq = payload.get("askQuestion") or {}
        if aq.get("cancelled"):
            return "用户取消了刚才的选择卡片，请暂停等待进一步指示。"
        qs = _ask_questions_list(info)
        resps = aq.get("responses") or []
        if len(resps) == len(qs) and qs:
            # If every response is write-in text without any option selected, forward cleanly
            selected_any = any(r.get("selectedOptionIds") for r in resps)
            if not selected_any and resps[0].get("writeInResponse") and all(r.get("skipped") or i == 0 for i, r in enumerate(resps)):
                return str(resps[0]["writeInResponse"])
            lines = ["针对刚才的选择卡片，我的选择如下（已通过远程控制作答）："]
            for i, (q, r) in enumerate(zip(qs, resps), start=1):
                q_t = q.get("question") or f"问题{i}"
                if r.get("skipped"):
                    ans = "跳过"
                elif r.get("selectedOptionIds"):
                    id_map = {str(o.get("id") or idx): str(o.get("text") or "") for idx, o in enumerate(q.get("options") or [], start=1)}
                    ans = ", ".join(f"[{oid}] {id_map.get(oid, oid)}" for oid in r["selectedOptionIds"])
                else:
                    ans = str(r.get("writeInResponse") or "")
                lines.append(f"- {q_t} -> {ans}")
            lines.append("\n请直接按以上确认结果继续执行；若仍需确认，请用纯文本列表提问（不要弹 ask_question 卡片）。")
            return "\n".join(lines)
        return summary_text

    if kind in ("permission", "filePermission"):
        perm = payload.get("permission") or payload.get("filePermission") or {}
        if perm.get("allow"):
            return f"针对刚才的权限请求（{kind}），用户已确认允许（{summary_text}），请继续执行。"
        reason = perm.get("userDenyInstruction") or ""
        extra = f"原因：{reason}。" if reason else ""
        return f"用户拒绝了刚才的权限请求（{kind}）。{extra}请不要执行该操作，改用其他方案或向用户说明。"

    inner = payload.get(kind) or payload.get("approvalInteraction") or {}
    if inner.get("confirm"):
        return f"针对刚才的确认请求（{kind}），用户已确认允许，请继续执行。"
    return f"用户拒绝了刚才的确认请求（{kind}：{summary_text}），请停止该操作并调整方案或询问用户。"
