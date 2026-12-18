# 阶段 3 / 4：SVN 生产交付与 Jenkins `RA/Editor` 零 Token 监护 (`DELIVERY` / `BUILD_WATCH`)

仅在阶段 2 全部验收通过（`READY_FOR_DELIVERY`），准备核验 SVN 提交清单、执行提交或监护 Jenkins 打板时读取本文档。

---

## 1. 阶段 3：`DELIVERY`（SVN 生产交付）

1. **核对隔离项与编码规范**：
   - 确认 `report.md` 中登记的临时复现资产改动已全部还原；
   - 确认 `.BugFix/`、`.RuntimeVerification/` 与导出文档绝不在提交范围内；
   - 确认 TS 已过 `tsc`/`eslint`、`Typing/ue` 补丁未混入提交。
2. **委派 SVN 交付 Skill**：读取插件内置 [zero-svn-delivery](../../zero-svn-delivery/SKILL.md)（若工作区存在 `.agents/shared/coding-rules/svn.md` 或本地 `AGENTS.md` 增量约束则一并遵循）。
   - 产出精确提交清单、生成物排除依据、Puerts 生成桩远端新鲜度/声明面判定结果，写入 `_pipeline/DELIVERY.md`。
3. **强制二次确认门禁**：
   - 向用户呈现精确提交清单与提交说明（若涉及过期桩定点 `revert/update` 同样需用户授权）；
   - 顺带询问用户：**是否预授权本次流水线在 `Editor` 未自动触发（空闲且无排队）时自动执行一次 `SKIP_FETCH_ENGINE=true` 的 rebuild**；
   - 若尚未通过 `$FLOW --code VERIFY_PASSED` 切入等待态并通知飞书，先执行：
     ```powershell
     py -3 $FLOW checkpoint --task-dir "<task_dir>" --code VERIFY_PASSED --expect-ask-question --summary "等待用户确认 SVN 提交清单"
     ```
4. **提交后上报 `SVN_COMMITTED`**：提交成功并核验 `changed paths` 后，上报状态码（自动登记 `DELIVERY.md` / `state.json` / 协调器，并发飞书状态通知及返回下一步后台 `$JWK` 命令）：
   ```powershell
   py -3 $FLOW checkpoint --task-dir "<task_dir>" --code SVN_COMMITTED --rev <REV> --paths-file "<paths_json_or_txt>" --commit-msg "<commit_msg>"
   # 若用户已明确预授权自动重打，追加 --allow-auto-rebuild
   ```

---

## 2. 阶段 4：`BUILD_WATCH`（Jenkins `RA/Editor` 零 Token 打板监护）

### 启动零 Token 后台轮询（禁止主对话内循环轮询或 `sleep`）

插件 `config.json` 已默认配置 `default_jenkins_folder: "RA"`、`default_jenkins_jobs: ["Editor"]` 与 `jenkins_rebuild_overrides: ["SKIP_FETCH_ENGINE=true"]`：

```powershell
# 默认只读安全模式（检测到 Editor 空闲无排队且未覆盖本次提交时，以 exit 4 输出 --dry-run 参数预览等待确认）
py -3 $JWK --task-dir "<task_dir>" --svn-rev <REV>

# 仅当用户在本轮明确预授权“未自动触发时自动点一次不 fetch engine 的 Editor rebuild”时，才追加 --allow-auto-rebuild
py -3 $JWK --task-dir "<task_dir>" --svn-rev <REV> --allow-auto-rebuild

# 单次只读快照排查
py -3 $JWK --task-dir "<task_dir>" --svn-rev <REV> --once
```

- 通过 `run_command` 以后台任务启动（`WaitMsBeforeAsync: 5000`, `NotificationTimeoutSeconds: 5400`），启动后立即告知用户已进入后台监护并结束当前轮次，等待系统唤醒（期间 **0 Token**）。
- **内置 `Editor` 自动触发盲区与在途构建判定**：
  1. 提交后静置约 35s 等上游触发器拉起或入队；
  2. 若提交时 `Editor` 正在运行，不盲目重打，等待该次完成后按 **双信号**（`scm.svn_revisions` Trunk `revision >= svn_rev` + 尾部 24KB 日志 `Committed revision` 对应 `svn log -v` 生成物核验）判定是否包含本次提交；
  3. 若未包含且再静置后仍无运行中/排队中任务，才进入克隆上一轮参数 + `SKIP_FETCH_ENGINE=true` 的 rebuild 判定（上一轮未含本次提交的构建本身已红时，拒绝自动重打并转人工确认）。

### 退出码与唤醒后处理

| 退出码 | 含义 | Agent 唤醒后动作 |
| --- | --- | --- |
| `0` | 全部监护 Job 覆盖 `>= svn_rev` 且 `SUCCESS` | 核对 `checkout_rev` 与 `generated_commit` → 更新 `_pipeline/DELIVERY.md` → 上报 **`py -3 $FLOW checkpoint --task-dir "<task_dir>" --code BUILD_PASSED --summary "..."`**（自动切 `CLOSEOUT_WAIT` 并发飞书 `[阶段里程碑]`）→ **顺手执行只读 Jira Preflight**（按 `jira-ra-ops` 拉取实时 `transitions`/`transitions.fields`，自主选定最合适的流转原因并起草不含代码/技术术语的业务向评论），在汇报打板通过时一并呈现供用户一键审核，并顺带询问是否确认清理临时工作区及收尾后归档本会话 |
| `4` | `NEEDS_MANUAL_REBUILD`（空闲无排队未覆盖，或前序红盘阻断自动重打） | 向用户展示 `rebuild_dry_run` 参数预览（确认 `SKIP_FETCH_ENGINE=true`）→ 上报 **`py -3 $FLOW checkpoint --task-dir "<task_dir>" --code NEEDS_DECISION --title "..." --summary "..."`** → 获确认后按 `jenkins-ra-ops` 执行 `rebuild` 并重启 `$JWK` |
| `2` | 覆盖本次提交的构建失败（`FAILURE`/`UNSTABLE`/`ABORTED`） | 读取 `_pipeline/jenkins_diagnose_*.json`（需细节按 `jenkins-ra-ops` 用 `diagnose`/`log --node`，**严禁拉全量裸 consoleText**）→ 按下方三步法归因后上报 `BUILD_FAILED` 或 `BUILD_PASSED`（若确认无关） |
| `3` | 超过 `--timeout-min` 超时 | 上报 **`py -3 $FLOW checkpoint --task-dir "<task_dir>" --code BLOCKED --title "Jenkins 监护超时" --summary "..."`** |
| `1` | 参数/配置/认证异常 | 核查凭据或网络，无法恢复则上报 `--code BLOCKED` |

### 失败归因三步判定法

1. **核对版本区间**：确认 `diagnose` 的 `detectedSvnRevisions` 确实 `>= svn_rev`；若 `< svn_rev` 则尚未包含本次提交，继续等下一轮构建。
2. **比对报错靶点 vs 本次改动**：将 `failedStages[].nodes[].errorLines` 涉及的 `.ts`/`.cpp`/`.h`/`.uasset`/蓝图节点，与 `state.json` 中 `svn.changed_paths` 及其直接蓝图/生成桩依赖比对：
   - **归因为本次提交**：如 `PuertsGen`/Cook 漏提生成桩（`In use pin ... no longer exists`）、本地 `Typing/ue` 宽签名导致 `TS2345`、本次改动引发编译错误 → 更新 `DELIVERY.md` → 上报 **`--code BUILD_FAILED --summary "..."`** 等待决定或回退阶段 2 修复。
   - **确认非本次提交引起**：报错完全属于他人改动模块或构建机基础设施故障 → 在 `DELIVERY.md` 写明排除依据 → 上报 **`--code BUILD_PASSED --summary "非本次提交导致（详见 DELIVERY.md）"`**。
3. **存疑不硬判**：存在间接耦合且无法 100% 排除时，标为 `SUSPECTED_RELATED` 并上报 **`--code BUILD_FAILED --summary "SUSPECTED_RELATED: ..."`** 附上两方证据请用户定夺。
