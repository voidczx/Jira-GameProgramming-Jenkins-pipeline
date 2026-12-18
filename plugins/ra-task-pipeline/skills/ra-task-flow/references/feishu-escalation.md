# 飞书分级升级与幂等去重规范 (`feishu_notify.py`)

> **对于 `/ra-task-flow` 执行会话**：日常流转与升级已收口至 `ra_flow.py checkpoint --code ...`，脚本会自动按状态码触发飞书通知，**无需手动拼接 `$NTF` 命令**。本文件仅作为底层规范供 `ra_flow.py`、保底 Manager Agent 或独立脚本直接调用时参考。

---

## 1. 触发矩阵

| 级别 (`--level`) | 典型触发场景 | `--skip-if-watched` 建议 | 消息必备要素 |
| --- | --- | --- | --- |
| `DECISION` | 需求歧义、重大方案取舍、需关闭用户交互式 Editor、SVN 正式提交/过期桩定点回退确认、Editor 未自动触发需确认重打、Jira 流转确认 | 若本轮紧接着会发 `ask_question` 交互卡片，传 `--skip-if-watched` 让位给 `feishu-bridge`；若以普通文本暂停等待回复，则不跳过 | 问题摘要 + 2~3 个可选方案与推荐项 + 对应文件路径 + `/use <short_id>` |
| `BLOCKER` | 连续 3 轮复现/修复未收敛、UE 持续崩溃、认证 Token 过期、SVN 远端锁/冲突、Jenkins 构建因本次提交失败、构建监护超时 | **不跳过**（主动告警） | 卡点阶段 + 报错核心行 + 已尝试动作 + 需要用户介入的明确事项 |
| `MILESTONE` | 后台 Jenkins 打板终态（全部通过，或确认非本次提交导致的红盘） | **不跳过**（异步终态提醒） | Job + 构建号/URL + 匹配 `svn_rev` + 归因结论 + 下一步建议（Jira 流转/清理） |

---

## 2. 幂等去重与调用方式

- 每次发送必须提供语义化 `--dedup-key`（如 `decision:svn_commit_r1`、`blocker:editor_busy_01`、`jenkins:Editor:1001`）。
- 发送成功后 `message_id` 写入 `_pipeline/state.json` 的 `notifications_sent`，重复调用同 key 自动跳过（除非 `--force`）。
- 若跨会话接管过任务，务必已执行 `task_workspace.py takeover`（或显式传当前 `--conv-id`），确保消息里的 `/use <short_id>` 与 `feishu-bridge` 监听检测指向当前活跃会话。

```powershell
py -3 $NTF --task-dir "<task_dir>" --level DECISION --dedup-key "decision:svn_commit_1" --title "请确认 RA-12345 SVN 提交清单" --body "已通过前后连拍对比验证，待提交 3 个文件，详情见 _pipeline/DELIVERY.md" --conv-id "$env:ANTIGRAVITY_CONVERSATION_ID"
```
