---
name: ra-task-flow
description: >-
  Explicit-invocation only. Thin progressive-disclosure orchestrator for the
  ProjectRA/Zero end-to-end delivery lifecycle: routes Intake (Jira + Feishu),
  Session Takeover (.BugFix/.RuntimeVerification), Coordinated PIE Verification
  (Coordinator Sidecar + bugfix/feature skills), SVN Delivery, zero-token
  Jenkins RA/Editor Watch, Feishu Escalation, and Whitelist Cleanup to dedicated
  on-demand references and domain skills. Do not infer invocation unless the
  user explicitly invokes /ra-task-flow.
disable-model-invocation: true
compatibility: >-
  Requires Python 3 (`py -3`); optional `feishu-cli` for Feishu docs/alerts.
  Bundles `zero-svn-delivery`, `jira-ra-ops`, `jenkins-ra-ops`,
  `feishu-content-reader`, `agent-bugfix-verification`,
  `agent-feature-verification`, `ra-coordinator-control`, and the
  `coordinator` daemon + PreToolUse guard inside `ra-task-pipeline`.
---

# ProjectRA / Zero 全链路研发交付流水线 (`ra-task-flow`)

本文件仅保留**状态机骨架、全局红线与按需加载路由表**。**禁止一次性预读全部参考文档**——仅在真正进入某个阶段或触发升级时，再按路由表读取对应的 `references/` 文档与领域 Skill。

## 全局硬纪律（始终生效）

1. **编排不重复实现**：Jira 读写/附件、飞书导出、PIE 验证、SVN 提交、Jenkins 诊断均委派对应领域 Skill，严格遵守其二次确认与安全红线。
2. **节点只报状态码，流程/门禁/通知收口给 `ra_flow.py`**：
   - 阶段推进、双账本同步（`_pipeline/state.json` + `TIMELINE.md` + `coordinator.sqlite`）、阻塞/待决策自动释锁与飞书分级通知，**统一由 `py -3 $FLOW checkpoint --task-dir "<task_dir>" --code <CODE>` 完成**；
   - 执行会话**不再手动调用 `feishu_notify.py` 或双写 `set-phase`**，只需在每个节点上报对应 `--code` 并**严格遵循脚本返回的 `next_instruction`**（若 `must_stop_for_user == true`，必须立即暂停等待用户回复）；**严禁自行静默/跳过飞书通知**（即便本次是任务流演练/测试，只要用户未明确要求静音，就按本机 `config.json` 的 `feishu_notify_enabled` 正常推送）。
3. **跨会话协作走协调脚本**：改文件前用 `$COORD declare-files` 声明，使用 Editor/PIE 前用 `$COORD acquire`/`release` 租还三级租约；`PreToolUse` Hook 与 Coordinator Sidecar 提供硬护栏与防卡死监督。
4. **根因优先，不绕路（硬红线）**：在不改 UE 引擎源码（按本机 `config.json` 中 `engine_root` 或项目外部引擎目录界定）的前提下于根因层干净正确修复；项目侧 C++（`Source/`、`Plugins/`）构建与 Editor/PIE 排队**不得作为修改成本考量**，严禁为避免延长流程而转向更绕的纯脚本/蓝图补丁；若根因确实位于引擎源码内，必须上报 `NEEDS_DECISION` 呈报利弊请用户拍板。
5. **绝不提前清理、绝不污染 SVN、解绑后二次确认归档**：`.BugFix/` 与 `.RuntimeVerification/` 严禁提交 SVN；仅在用户验收流转 Jira、明确口头告知完成或声明任务终止后执行白名单清理与 Sidecar 解绑（`CLOSEOUT_DONE` / `TASK_ABORTED`），并经用户二次确认通过 `$COORD archive-session` 归档执行会话（严禁声称“AGY cli 不支持归档”，严禁调用删除会话接口）。

## 公共脚本变量

```powershell
$PIPE  = "$env:USERPROFILE\.gemini\config\plugins\ra-task-pipeline\scripts"
$FLOW  = "$PIPE\ra_flow.py"
$WS    = "$PIPE\task_workspace.py"
$COORD = "$PIPE\ra_coord.py"
$NTF   = "$PIPE\feishu_notify.py"
$JWK   = "$PIPE\jenkins_watch.py"
```

---

## 状态机与检查点状态码路由表

```text
阶段 0/1 (INTAKE) ─[INTAKE_DONE]─► 阶段 2 (ROOT_CAUSE_CONFIRMED ─► FIX_APPLIED ─► VERIFY_STARTED)
                                         │                                            │
                                         ├─[NEEDS_DECISION / BLOCKED]─────────────────┤
                                         ▼                                            ▼
                                  BLOCKED_OR_DECISION ◄──────[VERIFY_PASSED]──────────┘
                                         │
                             (用户确认后提交 SVN)
                                         ▼
                               [SVN_COMMITTED] ─► 阶段 4 (BUILD_WATCH)
                                                      │
                                    ┌─────────────────┴─────────────────┐
                              [BUILD_PASSED]                      [BUILD_FAILED]
                                    ▼                                   ▼
                              CLOSEOUT_WAIT                    BLOCKED_OR_DECISION
                                    │
                       [JIRA_CLOSED] ─► 清理 ─► [CLOSEOUT_DONE] ─► (二次确认) $COORD archive-session
  (任一阶段用户明确声明终止) ──► 现场核查 ─► [TASK_ABORTED]  ─► (二次确认) $COORD archive-session
```

进入对应阶段时，**只读取该行指明的文档与 Skill**：

| 当前阶段 / 触发条件 | 先读本阶段参考文档 | 同期按需委派的领域 Skill | 本阶段 `$FLOW` 状态码与闭环目标 |
| --- | --- | --- | --- |
| **阶段 0 / 1：工作区发现、接管与信息收集 (`INTAKE`)** | [references/phase-0-1-intake-and-handoff.md](references/phase-0-1-intake-and-handoff.md) | `jira-ra-ops`、`feishu-content-reader` | 先查旧目录/接管已有产物 → 补齐 Jira/飞书资料 → 初始化与 `register` → 上报 **`INTAKE_DONE`** |
| **阶段 2：排查、修复与 PIE 验证 (`VERIFY_AND_EXEC`)** | [references/phase-2-coordination-and-guard.md](references/phase-2-coordination-and-guard.md) | 缺陷读 [agent-bugfix-verification](../agent-bugfix-verification/SKILL.md)；需求读 [agent-feature-verification](../agent-feature-verification/SKILL.md) | 按节点上报 **`ROOT_CAUSE_CONFIRMED`** → **`FIX_APPLIED`** → **`VERIFY_STARTED`** → 停 PIE 释锁后报 **`VERIFY_PASSED`**（强门禁+通知用户确认提交） |
| **阶段 3 / 4：SVN 交付与 Jenkins 监护 (`DELIVERY` / `BUILD_WATCH`)** | [references/phase-3-4-delivery-and-watch.md](references/phase-3-4-delivery-and-watch.md) | [zero-svn-delivery](../zero-svn-delivery/SKILL.md)、`jenkins-ra-ops`、`jira-ra-ops` | 获用户确认提交后报 **`SVN_COMMITTED`** → 后台启动 `$JWK` → 唤醒后报 **`BUILD_PASSED`**（顺手完成只读 Jira Preflight 并附预填原因与去技术化评论草案）或 **`BUILD_FAILED`** / **`NEEDS_DECISION`** |
| **阶段 5：验收流转、留档、终止与会话归档 (`CLOSEOUT`)** | [references/phase-5-closeout-and-cleanup.md](references/phase-5-closeout-and-cleanup.md) | `jira-ra-ops` | 自主预填原因与去技术化评论经用户审核后流转 Jira 报 **`JIRA_CLOSED`** → 可选留档 + 白名单 `cleanup` → 报 **`CLOSEOUT_DONE`**（或中途终止报 **`TASK_ABORTED`**）→ AGY 环境二次确认后调 **`$COORD archive-session`** 归档会话 |
| **任何阶段需人工决策或阻塞** | （无需额外读文档，直接调 `$FLOW`） | — | 直接上报 **`NEEDS_DECISION`** 或 **`BLOCKED`**（自动释锁、落盘 `DECISIONS.md` 并发飞书，随后暂停等待） |
| **仅限被 Sidecar 懒拉起的保底大脑 (`Manager Agent`)** | [references/manager-agent-runbook.md](references/manager-agent-runbook.md) | `ra-coordinator-control` | 普通任务会话**切勿读取**；仅保底调度会话用于处理文件冲突、卡死干预与用户交互编辑器协调 |
