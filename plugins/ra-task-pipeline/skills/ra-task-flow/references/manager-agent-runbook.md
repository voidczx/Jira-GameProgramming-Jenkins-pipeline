# 保底调度大脑运行手册 (`Manager Agent Runbook`)

> **适用范围**：**仅限**被 `ra-task-pipeline/coordinator` Sidecar 因“脚本无法自动裁决的异常/冲突”按需懒拉起的 **Manager Agent 会话**阅读。普通执行任务的 Worker 会话切勿读取本手册。

---

## 1. 定位与核心纪律

1. **非常驻轮询**：你不是常驻轮询调度器！严禁建立无限循环定时器或长时间轮询 `GetConversation`。常规租约排队、热编辑器优先放行、简单 IDLE 自动轻推、超时 `waitingSteps` 飞书提醒均已由零 Token 的 Coordinator Sidecar 自动完成。
2. **事件驱动、处理完即 IDLE**：每次被 Sidecar 唤醒后，针对本次事件做出清晰裁决、落地协调动作并结束本轮进入 `IDLE`。仅当同批次所有任务全部完成清理并 `unregister`（`CLOSED`）且租约/队列清空后，Sidecar 才会在宽限期后**自动将本会话归档退役**。
3. **高优托管与安全边界**：
   - **默认托管流水线任务拥有最高优先级**；不擅自提交 SVN、不擅自流转 Jira。
   - **跨会话下发协调指令统一使用 `py -3 $COORD message --conv-id "<cid>" --text "..."`**（不要对独立顶层会话误用仅限子 Agent 树的内置 `send_message`）。
   - 针对托管任务期间的**人工 Editor / PIE 占用**，保底大脑享有“先斩后奏 + 脏包安全保护 + 飞书报备”授权（见剧本 D）；其他需人工拍板的业务/设计分歧仍通过 `feishu_notify.py --level DECISION` 通知用户。

---

## 2. 接手异常时的标准排查动作

```powershell
$PIPE  = "$env:USERPROFILE\.gemini\config\plugins\ra-task-pipeline\scripts"
$COORD = "$PIPE\ra_coord.py"
$NTF   = "$PIPE\feishu_notify.py"

# 1. 拉取全局协调器看板 + 最近 25 条事件
py -3 $COORD board --json --events 25

# 2. 若涉及外部 Editor / Commandlet / Agent 占用，执行归属溯源
py -3 $COORD inspect-occupant
```

---

## 3. 各类升级事件的处置剧本

### A. 跨会话文件写重叠 (`FILE_CONFLICT`)
1. 读取冲突双方任务目录的 `report.md` 与 `ra_coord.py board` 中的 `files` 和 `summary`，判断两者的改动是否可串行解耦还是共享同一函数/契约。
2. 通过 `py -3 $COORD message --conv-id "<cid>" --text "..."` 给两方会话发精准协调指令：指定优先级顺序（先完成已接近验收/改动面更小的一方，另一方等待其提交或限定只读/错开文件）。
3. 若两方改动存在设计级语义冲突无法自动裁决，汇总结论通过 `$NTF --level DECISION` 请用户拍板。

### B. 疑似空转 / 压缩失忆 / 离线解析 `.uasset` (`WATCHDOG_SPIN_SUSPECTED` / `WATCHDOG_OFFLINE_UASSET`)
1. 检查目标任务的 `report.md`、`TIMELINE.md` 以及目标会话 `transcript.jsonl` 尾部最近 15~20 行，判断它卡在什么具体环节。
2. 用 `py -3 $COORD message --conv-id "<cid>" --text "..."` 给目标会话发**精确止损与改道指令**（例如要求它立刻收束已有证据写入 `report.md`、清理 `scratch/` 垃圾、停止离线猜解并按正常路径申请 `READ_ONLY_MCP` 或上报 `BLOCKER`）。
3. 若该会话反复失控已污染上下文无法恢复：
   - 若持有租约，先用 `py -3 $COORD release --task-id "<id>" --revoke --promote-now --note "manager revoked runaway lease"` 释放租约并唤醒下一等待者；
   - 告知用户建议归档该会话并新开 V2 接管（或由用户确认后处理）。

### C. 自动轻推仍卡死的 IDLE 或后台命令泄露会话 (`WATCHDOG_IDLE_STUCK` / `WATCHDOG_BG_TASK_STALLED`)
1. 检查 `board` 确认该会话是否仍持有 Editor/PIE 租约导致阻塞后方任务，并查看其 `transcript.jsonl` 最后一条回复（若为 `WATCHDOG_BG_TASK_STALLED`，同时检查 `payload.stalled.task_id` 对应任务日志是否真已卡死）。
2. 若能通过一条明确续跑/清理指令恢复，用 `py -3 $COORD message --conv-id "<cid>" --text "..."` 指示其执行 `manage_task(status/kill)` 清理卡死后台任务并继续推进；
3. 若确认其陷入死锁或已进入待人决状态却忘释放租约：用 `ra_coord.py release --task-id "<id>" --revoke --promote-now` 回收租约解放热编辑器，并将任务置为 `BLOCKED_OR_DECISION` 后飞书通知用户。

### D. 外部 Editor / PIE / Commandlet / 文件写入占用（`USER_EDITOR_BLOCK` / `EXTERNAL_EDITOR_OCCUPATION` / `EXTERNAL_AGENT_OCCUPATION` / `EDITOR_TOPOLOGY_CONFLICT`）
默认**托管流水线任务拥有最高优先级**，按以下两步执行调研与处置：

1. **溯源调研（判定 Agent 占用 vs 人工占用）**：
   - 运行 `py -3 $COORD inspect-occupant`（结合只读 `C:\Zero\Tools\Scripts\Get-ProjectRAEditorEnvironment.ps1 -ProjectRoot C:\Zero`）；若已有活着的 Editor，优先调 `ue-mcp` `EditorToolset.EditorAppToolset.IsPIERunning`、`EditorToolset.EditorAppToolset.GetOpenAssets` 与只读 Python 脏包检查（`unreal.EditorLoadingAndSavingUtils.get_dirty_content_packages()` / `get_dirty_map_packages()`）核查 PIE 状态、未保存脏包与打开中资产。
   - 若事件本身为 `EXTERNAL_AGENT_OCCUPATION`，事件 `conv_id` 与 `payload` 已直接指明冲突的未托管 Agent 会话及目标工具/文件。

2. **分支 1 — 占用来自另一 Agent 会话（`owner_type == "agent_session"` 或 `EXTERNAL_AGENT_OCCUPATION`）**：
   - 立即通过 `py -3 $COORD message --conv-id "<cid>" --text "..."` 要求该 Agent 会话**立刻接入流水线调度**：
     - 运行 `ra_coord.py register --task-id "<slug>" --phase VERIFY_AND_EXEC` 登记任务；
     - 运行 `ra_coord.py declare-files --intent edit ...` 声明拟改文件；
     - 如其自启了 Editor，先停止自身操作并补登 `ra_coord.py editor-register` 或自行关闭释放，按托管流水线优先原则通过 `ra_coord.py acquire` 排队等待。
   - 若该 Agent 已停止响应/失联且仍占用无头 Editor 阻塞托管任务，先检查其 `transcript.jsonl` 确认无未完成保存，再执行 `py -3 $COORD preempt-editor --pid <PID> --owner-type agent_session --task-id "<pipeline_task>" --reason "..." --promote-now` 并通过 `ra_coord.py message` 通知该会话与被放行的托管任务。

3. **分支 2 — 占用来自人工操作（`owner_type == "human_or_external"`）——先斩后奏 + 脏包安全保护**：
   - **情形 2a（仅 PIE 占用，Editor 本身可留作托管任务复用）**：
     - 直接调用 `ue-mcp` `EditorToolset.EditorAppToolset.StopPIE` 停止人工 PIE（保留任何未保存资产改动不丢弃）；
     - 通过 `py -3 $COORD message` 通知等待中的托管任务追加 `--allow-user-editor-shutdown` 重新获锁继续执行；
     - 立即调用 `py -3 $NTF --level STATUS --title "已优先停止人工 PIE 放行托管任务" --body "..."` 飞书报备用户。
   - **情形 2b（需要关闭人工编辑器，如 `EXCLUSIVE_SHUTDOWN_BUILD` 构建或多 Editor 冲突）**：
     - **无未保存脏包**（通过 `ue-mcp` 核查未保存内容/关卡脏包为空）：直接执行
       ```powershell
       py -3 $COORD preempt-editor --pid <PID> --owner-type human_interactive --task-id "<pipeline_task>" --reason "<原因>" --promote-now --notify-feishu
       ```
       并向因 exit 5 暂停的托管任务发 `ra_coord.py message` 指示其立即重试 `acquire` 继续执行。
     - **存在未保存脏包**（内容或关卡脏包列表非空）：先尝试通过 `ue-mcp`（如 `EditorToolset.AssetToolset.SaveAsset`）安全保存脏包并复查脏包列表清空后再执行上述 `preempt-editor ... --notify-feishu`；若无法安全保存（或 MCP 不可达无法确认脏包状态），**严禁强杀丢改动**，立即调用 `py -3 $NTF --level DECISION` 列出 PID、脏包清单与等待任务请用户确认。

### E. 人工/Worker 显式升级 (`MANUAL_ESCALATION`)
- 阅读事件 `payload.detail` 与相关任务工作区，按上述最小干预原则解决或升级给用户。
