# 跨会话协调与 Editor / PIE 租约协议 (`ra_coord.py`)

本文件是 `ra-task-pipeline` 插件内**唯一的协调协议真源**，供 `ra-task-flow`、`agent-bugfix-verification` 与 `agent-feature-verification` 共同按需引用。无论会话是通过 `/ra-task-flow` 拉起，还是独立直接调用 `/agent-bugfix-verification` / `/agent-feature-verification`，只要涉及**文件修改**或**访问/启停 Editor 与 PIE**，均遵循本协议。

```powershell
$COORD = "$env:USERPROFILE\.gemini\config\plugins\ra-task-pipeline\scripts\ra_coord.py"
```

---

## 1. 任务登记与复用规则（独立调用 vs 流水线调用）

- **由 `/ra-task-flow` 拉起**：阶段 0/1 已完成 `register`，本阶段直接沿用同一 `--task-id <slug>`，收尾时由阶段 5 负责 `unregister`。
- **独立直接调用 `/agent-bugfix-verification` 或 `/agent-feature-verification`**：
  - 开工建目录（`.BugFix/<slug>/` 或 `.RuntimeVerification/<slug>/`）后，**立即向协调器登记**：
    ```powershell
    py -3 $COORD register --task-id "<slug>" --jira "<可选KEY>" --type <bug|feature> --task-dir "<abs_task_dir>" --phase VERIFY_AND_EXEC --summary "<任务简述>"
    ```
  - 若接管前序已归档/空闲会话留下的目录，追加 `--takeover`（若旧会话仍在运行或持锁会被拒绝，退出码 `3`）。
  - 独立验证全部完成（且已停止自启 PIE、释放租约）后，执行注销以便 Sidecar 感知批次收尾；若用户二次确认归档该执行会话，随后调用 `archive-session`（默认空闲后由 Sidecar 自动归档）：
    ```powershell
    py -3 $COORD unregister --task-id "<slug>" --final-phase CLOSED
    # 获用户二次确认归档后执行：
    py -3 $COORD archive-session --task-id "<slug>" --reason "独立验证完成并确认归档"
    ```
    （若需暂停等待用户裁决，则用 `py -3 $COORD set-phase --task-id "<slug>" --phase BLOCKED_OR_DECISION --summary "<待决事项>"` 并先 `release` 租约。）

> `ra_coord.py` 默认从环境变量 `ANTIGRAVITY_CONVERSATION_ID` 获取当前会话 ID，也可显式传 `--conv-id`。

---

## 2. 跨会话任务态势与拟改文件声明（防改重文件）

1. **查看全局看板**：了解其他活跃任务、谁正占用 Editor/PIE 以及拟改文件集合：
   ```powershell
   py -3 $COORD board
   ```
2. **改文件前声明写范围**（自动检测与其他非关闭任务的写集合重叠）：
   ```powershell
   py -3 $COORD declare-files --task-id "<slug>" --intent edit --file "Source/Zero/..." --file "TypeScript/..." --note "改动简述"
   ```
   - 退出码 `0`：无冲突，可正常修改。
   - 退出码 `4`（`conflicts` 非空）：存在跨会话文件重叠！**先暂停修改冲突文件**——Coordinator Sidecar 会自动按需懒拉起保底 Manager Agent 协调修改顺序或边界。

---

## 3. Editor / PIE 三级租约协议（PreToolUse Hook 硬保障）

插件 `hooks.json` 的 `PreToolUse` Hook 会自动对已登记任务拦截：未持 `PIE_EXCLUSIVE` 的 PIE/写入型 `ue-mcp`、离线二进制解析 `.uasset`/`.umap`、以及未持 `EXCLUSIVE_SHUTDOWN_BUILD` 的强关 `UnrealEditor` / `ZeroEditor` C++ UBT 构建。

| 租约级别 (`--mode`) | 并发语义 | 适用操作 | 释放原则 |
| --- | --- | --- | --- |
| `READ_ONLY_MCP` | **共享读锁**（多读共存，与独占锁互斥） | `bp.inspect`、`asset.inspect`、`asset.export_t3d` 等只读在线资产查询 | 查询完立即 `release`，不长占 |
| `PIE_EXCLUSIVE` | **独占 PIE 锁**（单持有者） | 启停 PIE、`run_js_scenario`、连拍截图、临时复现资产编辑、拉起热 RHI 编辑器 | 停掉本任务 PIE 后立即 `release`，**默认保留热 RHI 编辑器供下一任务复用** |
| `EXCLUSIVE_SHUTDOWN_BUILD` | **全局独占锁**（内置 `warm_editor_max_skips` 防饿死机制，自动阻断误杀用户交互式编辑器） | 关闭 Agent 自启编辑器、项目 C++ UBT 构建（按本机 `ue_build_config` 或项目默认）、写 `Typing/ue/`、对 `.uasset` 执行 `svn revert/update` | 构建/操作完成立即 `release`（**严禁因担心本锁排队而放弃项目 C++ 根因修复**） |

### 标准租约操作序列

```powershell
# 1. 申请租约（若忙则自动入队并返回 exit 2）
py -3 $COORD acquire --task-id "<slug>" --mode PIE_EXCLUSIVE --purpose "before 复现取证"

# 2. 常见返回码处理：
#    - exit 0 (GRANTED)：获得租约，记录 lease_id 后执行操作。
#    - exit 2 (QUEUED) ：已入队等待。严禁强闯 ue-mcp 或写脚本离线解 .uasset！
#                        可继续纯源码静态分析或将结论落盘至 report.md 后直接结束本轮进入 IDLE；
#                        租约释放时 Sidecar 会按“热编辑器优先”自动授锁并唤醒本会话。
#    - exit 5 (BLOCKED_USER_EDITOR / BLOCKED_EXTERNAL_EDITOR)：检测到未托管的交互式或外部 headless Editor！
#                        严禁 Worker 自行强杀；协调器已自动唤醒保底调度大脑调研归属（外部 Agent 纳管 / 人工占用先斩后奏并飞书报备）。
#                        暂停等待保底大脑清理后发消息唤醒，或在获其放行指令后追加 --allow-user-editor-shutdown / --allow-external-editor-preempt 重新申请。

# 3. 若本任务在 matchingEditorCount==0 时自启了 RHI 编辑器，立刻登记 PID：
py -3 $COORD editor-register --pid <PID> --origin agent_rhi_pool --task-id "<slug>"

# 4. 长耗时排查/自检期间按需续约与刷新防空转锚点：
py -3 $COORD renew --lease-id "<LEASE_ID>"
py -3 $COORD heartbeat --task-id "<slug>" --summary "已完成修改前复现，开始修复"

# 5. 用完立即归还租约（保留热编辑器供同批下一任务复用）：
py -3 $COORD release --lease-id "<LEASE_ID>" --note "验证完成，PIE 已停止，热编辑器保留"
```

---

## 4. 异常升级与防卡死协作

- **异步等待同轮必设 `schedule`**：提交异步 `run_js_scenario` / `wait_ready` 时必须在同轮附带 `schedule` 定时器；若意外漏设进入静默 IDLE，Sidecar Watchdog 会自动轻推唤醒，屡次未恢复才懒拉起保底 Manager Agent。
- **阶段性落盘防压缩失忆**：每形成关键结论及时写入 `report.md` 并顺手 `ra_coord.py heartbeat`；禁止离线二进制解析 `.uasset`/`.umap`。
- **发现外部 PIE 或脏包占用立即升级**：持租约调用 `EditorToolset.EditorAppToolset.IsPIERunning` / `GetOpenAssets`（以及脏包检查 `EditorToolset.AssetToolset.IsDirty` 或只读 Python 查 `get_dirty_content_packages` / `get_dirty_map_packages`）若发现非本任务发起的 PIE 正在运行或非本任务未保存脏包，勿自行强停/覆盖，立即调用 `ra_coord.py escalate --task-id "<slug>" --reason "EXTERNAL_PIE_OR_ASSET_OCCUPATION" --detail "..."` 交由保底大脑按高优规则处置。
- **主动升级脚本无法解决的异常**（如多编辑器拓扑冲突、复杂文件冲突、死锁）：
  ```powershell
  py -3 $COORD escalate --task-id "<slug>" --reason "<简述原因>" --detail "<现场详情>"
  ```
