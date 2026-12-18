# 阶段 0 / 1：工作区定位、跨会话接管与信息收集 (`INTAKE`)

仅在任务启动、跨会话续跑/接管（如 V2 接手已归档的 V1）或收集 Jira/飞书需求与缺陷信息时读取本文档。

---

## 1. 阶段 0：发现既有工作区与跨会话接管（必做）

开工前**必须先检索**是否已有同单号或同主题的临时工作区（同时覆盖带 `_pipeline/state.json` 的受管目录，以及未初始化状态文件的裸 `.BugFix/` / `.RuntimeVerification/` 目录）：

```powershell
py -3 $WS find --query "<RA-12345 或主题关键词>"
# 如需查看全局清单（含未纳管的 UNTRACKED_EXISTING 目录）：
py -3 $WS list
```

### 命中既有目录时的接管流程（严禁无视旧产物从头重做）

1. **已受管目录（存在 `_pipeline/state.json`）**：
   - 先核对状态与产物清单：
     ```powershell
     py -3 $WS status --task-dir "<task_dir>"
     ```
   - 若 `state.conversation_id` 不是当前会话 ID（例如 V2 接手 V1），**必须执行显式接管**（脚本会自动核验旧会话是否仍在运行或持有租约；若旧会话仍在运行会拒绝并退出码 `3`，从机制上防止双会话并发处理同一任务）：
     ```powershell
     py -3 $WS takeover --task-dir "<task_dir>" --note "新会话接手继续推进"
     ```
   - 同步在协调器完成接管登记：
     ```powershell
     py -3 $COORD register --task-id "<slug>" --jira "<KEY>" --type <bug|feature> --task-dir "<task_dir>" --phase "<current_phase>" --summary "<当前概况>" --takeover
     ```
2. **未纳管既有目录（`phase == "UNTRACKED_EXISTING"`）**：
   - 原地纳管（**不要新建重复 slug 目录**，`_write_if_missing` 会完整保留已有 `report.md`/`spec.md`/`scripts/`）：
     ```powershell
     py -3 $WS init --type <bug|feature> --slug "<existing_dir_name>" --jira "<KEY>" --title "<标题>" --takeover
     ```
3. **盘点并增量继承已有内容（核心！）**：
   - 根据 `takeover` / `status` 输出的 `artifact_inventory`，**逐项阅读已有实质文件**：
     - 必读：`_pipeline/state.json`、`_pipeline/TIMELINE.md`、`_pipeline/DECISIONS.md`、`_pipeline/DELIVERY.md`；
     - 必读（若存在且非模板占位）：`report.md`、`spec.md`；
     - 按需核查已有 `scripts/`（已有复现/验收剧本）、`before/`/`after/`/`rounds/`（已有连拍证据）、`feishu/`（已导出文档/表格）、`attachments/`（已下载的 Jira 视频/截图）。
   - **跳过已完成的重复步骤**：已在 `attachments/` 且字节完整的附件直接复用（调用 `jira_api.py` 时加 `--skip-existing`）；已在 `feishu/` 导出过的文档直接读取本地副本；已在 `report.md` 坐实的代码定位直接承接推进。
   - **审计前序遗留现场**：运行一次轻量 `svn status` 核查上一会话是否留下半成品源码改动或未还原的临时复现资产；若 `artifact_inventory.has_scratch_residue == true`，确认无价值的大体积临时解析残渣可按需清理后再继续。

---

## 2. 阶段 1：`INTAKE`（新任务初始化与信息收集）

若阶段 0 确认无既有工作区（或已有工作区仍处于 `INTAKE` 且资料不齐），按序执行：

1. **拉取 Jira 事实**：读取并遵循同插件内 `jira-ra-ops` Skill：
   - 查询目标单号详情（附 `expand=names,editmeta,transitions,transitions.fields`）、评论与附件列表。
   - 若用户未给精确单号且检索命中多条，暂停并登记 `DECISIONS.md` 请用户选定，严禁猜测。
   - 若单子含视频/截图/日志附件，统一用 `jira_api.py download-issue-attachments <KEY> -o "<task_dir>\attachments" --skip-existing` 无损下载，并用 `read_file` 审阅关键图片/视频帧。
2. **判定类型并初始化目录**：
   - **缺陷 / Bug**：`--type bug` → `C:\Zero\.BugFix\<issue-slug>\`
   - **需求 / Feature / Story**：`--type feature` → `C:\Zero\.RuntimeVerification\<feature-slug>\`
   ```powershell
   py -3 $WS init --type <bug|feature> --slug "<RA-12345-short-slug>" --jira "<RA-12345>" --title "<标题>"
   py -3 $COORD register --task-id "<RA-12345-short-slug>" --jira "<RA-12345>" --type <bug|feature> --task-dir "<task_dir>" --title "<标题>" --phase INTAKE --summary "开始信息收集"
   ```
   > `task_workspace.py` 与 `ra_coord.py` 会默认从环境变量 `ANTIGRAVITY_CONVERSATION_ID` 读取当前会话 ID，也可显式传 `--conv-id`。
3. **导出关联飞书文档与云表格**：读取并遵循同插件内 `feishu-content-reader` Skill，将 Jira 正文/评论及用户提供的 `/docx/`、`/wiki/`、`/base/`、`/sheets/` 导出至 `<task_dir>\feishu\` 并用 `read_file` 审阅；执行 `py -3 $WS add-source` 登记来源。
4. **沉淀阶段 1 产物并上报 `INTAKE_DONE`**：
   - 缺陷：将现象、单号、初步静态猜想与预期观测指标写入 `<task_dir>\report.md`。
   - 需求：将需求要点与改动范围写入 `<task_dir>\spec.md`，拆出编号化 AC 矩阵初稿写入 `<task_dir>\report.md`。
   - 上报检查点（脚本会自动同步双账本、通知飞书并返回下一步应读的 Skill 与指令）：
     ```powershell
     py -3 $FLOW checkpoint --task-dir "<task_dir>" --code INTAKE_DONE --summary "完成 Jira 与飞书信息收集"
     ```
5. **歧义升级**：若需求存在矛盾、飞书无权限或关键验收预期缺失，直接上报 `NEEDS_DECISION` 后暂停（自动写 `DECISIONS.md`、切状态并发飞书）：
   ```powershell
   py -3 $FLOW checkpoint --task-dir "<task_dir>" --code NEEDS_DECISION --title "<歧义标题>" --summary "<问题与候选项>" --options "方案A" --options "方案B"
   ```

---

## 3. 临时工作区目录与 `_pipeline/` 账本约定

| 任务类型 | 根目录 | 既有核心目录 | 流水线目录 |
| --- | --- | --- | --- |
| `bug` | `C:\Zero\.BugFix\<slug>\` | `report.md`、`scripts/`、`before/`、`after/` | `attachments/`、`feishu/`、`_pipeline/` |
| `feature` | `C:\Zero\.RuntimeVerification\<slug>\` | `spec.md`、`report.md`、`scripts/`、`rounds/` | `attachments/`、`feishu/`、`_pipeline/` |

- `_pipeline/state.json`（schema v2）：机器可读真源，记录 `conversation_id`、`previous_conversation_ids`、`phase`、`jira`、`feishu_sources`、`decisions`、`svn`、`jenkins`、`external_temp_paths`、`notifications_sent`。
- `_pipeline/TIMELINE.md`：按时间追加阶段切换、会话接管、重要发现与构建结果。
- `_pipeline/DECISIONS.md`：集中记录 `DEC-xx`（待决策）与 `BLK-xx`（不可抗力阻塞）及决议。
- `_pipeline/DELIVERY.md`：记录 SVN 提交清单、排除项、过期桩判定、提交 revision 与 Jenkins 归因。
