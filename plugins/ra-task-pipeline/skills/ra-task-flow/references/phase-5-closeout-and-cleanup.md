# 阶段 5：验收流转、留档、终止与会话归档 (`CLOSEOUT`)

仅当满足以下触发红线之一时读取并执行本阶段：
1. 用户验收通过并**确认流转 Jira 单**；
2. 用户**明确口头告知**“任务阶段性完成 / 可以清理临时工作区”；
3. 用户**明确声明任务终止 / 取消 / 作废**（走下方 §5 中途终止分支）。

---

## 1. Jira 流转（自主预填原因 + 去技术化评论 + 用户轻审核）

读取并严格按 `jira-ra-ops` Skill 执行：
1. **只读 Preflight 与自主预填**（若在 `BUILD_PASSED` 时尚未执行，立即执行）：
   - 实时查询目标单号的 `transitions` 与 `transitions.fields`（不凭记忆猜按钮与必填字段）；
   - 结合本次排查/修复（或非 Bug/无法复现/转派）的事实，**自主挑选最合适的目标流转按钮与全部必填原因字段**作为主推荐值（仅当存在两个语义接近的枚举项时，括号附 1~2 个备选），不要把空表单或全量枚举清单抛给用户手填；
   - 起草**面向测试/策划可读的去技术化评论**（简明包含：**问题原因** + **修复方案** + 可选 **建议验证点**），**严禁出现源码文件路径、类名、函数名、变量名、代码片段或引擎/框架专业术语**（如 `ASC`、`GameplayTag`、`Puerts`、`Delegate`、`Tick`、`PIE`、空指针等）；技术细节保留在 `report.md` 或项目技术归档目录中。
2. **呈现精简审核预览**：向用户展示单号、拟执行按钮、已选定的流转原因、去技术化评论全文及自动转派副作用提示，等待用户审核确认或微调；
3. **执行并回读验证**：获用户明确确认后执行写入，并立即 `GET /issue/<KEY>` 回读核验实际最终状态、中文评论无乱码及转派结果；
4. **上报 `JIRA_CLOSED`**（自动记录到工作区账本并同步飞书状态）：
   ```powershell
   py -3 $FLOW checkpoint --task-dir "<task_dir>" --code JIRA_CLOSED --jira-status "<final_status>" --summary "<摘要>"
   ```

---

## 2. 技术说明留档（可选，如有代码改动）

若个人 `config.json` 配置了 `archive_doc_dir`（或工作区约定按 `.agents/records/` 归档），将值得长期沉淀的根因分析与修改说明归档至目标目录，避免高价值分析随临时目录清理而丢失；未配置时确认关键结论已沉淀在提交说明即可。

---

## 3. 白名单安全清理与协调器注销

1. **先预览待清理清单（默认 `--dry-run`）**：
   ```powershell
   py -3 $WS cleanup --task-dir "<task_dir>" --dry-run
   ```
   - `task_workspace.py cleanup` 内置强制安全红线，违背任一条立即拒绝删除（非零退出）：
     - `<task_dir>` 真实路径的父目录必须严格等于 `<project_root>\.BugFix` 或 `<project_root>\.RuntimeVerification`（非符号链接/非根目录）；
     - `external_temp_paths` 每项必须严格位于以下白名单子目录内（且不得等于根目录本身）：
       - `<project_root>\Saved\AgentRuntimeVerification\`
       - `<project_root>\Saved\McpTemp\`
       - `<project_root>\Saved\AgentReports\`
       - `%TEMP%\zero-agent\`
     - 若仍有未关闭的 `OPEN` 决策条目，会提示提醒（除非显式 `--force`）。
2. **核对无误且获用户收尾确认后执行清理**（发起清理确认时可顺带一并询问：“是否同意在清理与解绑完成后自动归档本会话？”以减少多轮来回）：
   ```powershell
   py -3 $WS cleanup --task-dir "<task_dir>" --confirm --archived-doc "<可选归档文档路径>"
   ```
3. **上报 `CLOSEOUT_DONE` 注销协调器任务**（支持在 `cleanup --confirm` 删除工作区之后执行，自动释放残留租约、移除拟改文件声明、回收空闲 Agent Editor 并通知收尾）：
   ```powershell
   py -3 $FLOW checkpoint --task-dir "<task_dir>" --code CLOSEOUT_DONE --summary "已完成归档与白名单清理"
   ```
4. **最终工作副本核查**：运行一次轻量 `svn status`，确认 `C:\Zero` 无临时目录、截图或临时复现资产残留。

---

## 4. 会话归档（完成解绑与清理后 + 用户二次确认）

任务完成全部流程（`CLOSEOUT_DONE`）或用户明确终止任务（`TASK_ABORTED`）并完成 Sidecar 解绑与现场核查后，支持通过插件协调脚本归档当前执行会话：

- **红线**：
  - **严禁**声称“AGY cli 不支持归档操作”——归档底层使用 Antigravity 官方 `ConversationService/UpdateConversation`（`annotations.archived = true`），可随时恢复；
  - **严禁**调用不可逆的 `DeleteConversation`；
  - 必须先完成 Sidecar 任务注销与租约释放，且**获得用户明确二次确认**（可在步骤 3 清理确认中一并确认，也可在 `CLOSEOUT_DONE` / `TASK_ABORTED` 汇报后再单独确认）；若同一会话仍绑定其他未闭环任务，禁止归档。
- **执行归档（默认空闲后由 Sidecar 自动归档，兼顾飞书完整推送最终结语）**：
  ```powershell
  py -3 $COORD archive-session --task-id "<slug>" --reason "任务完成并经用户确认归档"
  ```
  - 脚本会先执行硬门禁校验（确认该会话无活跃任务、无活跃租约、无排队项，未满足返回退出码 `3`），随后登记空闲后自动归档队列；
  - 返回 `PENDING_IDLE` 后，Worker 输出最终收尾结语并**立即结束本轮进入 `IDLE`**，Coordinator Sidecar 会在会话进入 `IDLE` 数秒后自动完成归档（`feishu-bridge` 会先完整送达结语，再自动清理监听）；
  - 若 Coordinator Sidecar 离线，脚本会自动回退直连 RPC 完成归档；如需立即归档**其他**已空闲会话，可追加 `--conv-id "<other_cid>" --now`。

---

## 5. 用户中途声明任务终止 / 取消分支 (`TASK_ABORTED`)

当用户在流程中途明确声明“任务终止 / 不做了 / 取消该单”时，**严禁直接丢下脏现场或未解绑就归档**，必须按序收口：

1. **停掉运行中资源**：停止本任务自启的 PIE，并检查清理本会话仍在跑的后台任务（如 `jenkins_watch.py`、`schedule` 定时器）。
2. **向 Sidecar 解绑注销**：
   ```powershell
   py -3 $FLOW checkpoint --task-dir "<task_dir>" --code TASK_ABORTED --summary "<用户终止原因>"
   ```
   （自动释放租约、清除拟改文件声明、注销协调器任务并回收空闲 Agent 自启 Editor；无论 `<task_dir>` 是否已清理均可执行。）
3. **核查现场并请用户拍板处置**：
   - 运行 `svn status` 列出当前可能遗留的未提交源码改动或临时复现资产；
   - 清晰向用户确认两件事：① 遗留代码/临时复现资产需要**还原（revert）还是保留**；② 临时工作区（`.BugFix/<slug>/` 或 `.RuntimeVerification/<slug>/`）需要**立即白名单清理**（`cleanup --dry-run` → `--confirm --force`）还是**保留供后续参考/接管**。
4. **二次确认后归档会话**：按用户指示处置完现场后，再经用户二次确认执行 §4 `py -3 $COORD archive-session --task-id "<slug>" --reason "用户声明任务终止并确认归档"`，输出结语进入 `IDLE`。
