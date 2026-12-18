# 阶段 2：多会话协调与验证阶段护栏 (`VERIFY_AND_EXEC`)

仅在 `/ra-task-flow` 进入中期代码排查、修复与 PIE 验证时读取本文档。

---

## 1. 委派对应验证 Skill 与共享协调协议

1. **按任务类型显式读取验证 Skill**（二者为 `disable-model-invocation: true`，必须主动读取）：
   - **缺陷（`bug`）**：[agent-bugfix-verification/SKILL.md](../../agent-bugfix-verification/SKILL.md)
   - **需求（`feature`）**：[agent-feature-verification/SKILL.md](../../agent-feature-verification/SKILL.md)
2. **跨会话文件声明与 Editor/PIE 三级租约**：统一遵循插件共享协议 [coordinator-protocol.md](../../ra-coordinator-control/references/coordinator-protocol.md)（阶段 0/1 已以 `--task-id <slug>` 完成 `register`，本阶段直接复用同一 `task_id`，**收尾前不 `unregister`**，留给阶段 5 统一注销）。

---

## 2. `ra-task-flow` 阶段 2 专属流水线护栏

1. **严守工程与构建规范**：遵守工作区 `AGENTS.md` 与项目 `.agents/shared/` 规范（UE 构建目标按 `config.json` 中 `ue_build_config` 或自动从 `Binaries/Win64/` 探测的最新构建配置执行；Worker 绝不擅自关闭用户交互式 Editor、绝不抢占他人运行中 PIE）。
2. **根因优先修复原则（硬红线，严禁因 C++ 构建/排队绕路）**：
   - **干净修复根因**：在不修改 UE 引擎源码（按本机 `engine_root` 或项目外部引擎目录界定）的前提下，直接在根因所在层干净正确地修复问题；不做无关重构，但**严禁**把“减少改动范围”误解为回避项目 C++（`Source/`、`Plugins/`）修改。
   - **构建与排队不计入方案取舍成本**：修改项目 C++ 带来的重新编译、`EXCLUSIVE_SHUTDOWN_BUILD` 排队、Editor 重启与 PIE 重跑**不得作为选择修复方案的成本考量**（协调器内置 `warm_editor_max_skips` 防饿死机制，按正常租约排队即可）。
   - **跨层规避红旗**：禁止为避免改项目 C++ 而在 TS/蓝图层编写绕路补丁（例如延迟一帧、定时器轮询兜底、状态镜像副本、外部拦截擦屁股）。在 `report.md` 与 `ROOT_CAUSE_CONFIRMED` 中必须写清**根因所在层 vs 拟修改层**；若二者不一致（或根因确实落在不可修改的 UE 引擎源码内），**禁止静默落地**，必须上报 `NEEDS_DECISION` 呈报根因、规避方案及副作用交用户拍板。
   - 若项目 C++ 改动涉及暴露给 Puerts 的接口签名，按 [zero-svn-delivery](../../zero-svn-delivery/SKILL.md) 规范处理生成桩与禁止提交本地 `Typing/ue` 补丁。
3. **登记运行期临时路径**：所有关联的 `Saved\AgentRuntimeVerification\<RunId>` 或 `Saved\McpTemp\<slug>` 通过以下命令登记到 `_pipeline/state.json`，便于阶段 5 白名单统一清理：
   ```powershell
   py -3 $WS register-temp --task-dir "<task_dir>" --path "<abs_path>"
   ```
4. **阶段节点上报状态码（替代手动双写与发飞书）**：
   - 确认根因 / 方案（含“根因所在层 vs 拟修改层”自审与修改前复现证据）后：
     ```powershell
     py -3 $FLOW checkpoint --task-dir "<task_dir>" --code ROOT_CAUSE_CONFIRMED --summary "<根因所在层、拟修改层与修改思路>"
     ```
   - 改动代码落地后：
     ```powershell
     py -3 $FLOW checkpoint --task-dir "<task_dir>" --code FIX_APPLIED --summary "<改动简述>"
     ```
   - 取得租约开始编译/单测/PIE 复验时：
     ```powershell
     py -3 $FLOW checkpoint --task-dir "<task_dir>" --code VERIFY_STARTED --summary "开始编译与 PIE 复验"
     ```
5. **有界重试熔断（最多 3 轮）**：同一卡点连续 3 轮无法复现/修复，或遇到环境损坏、认证失效等不可抗力时停止试错，**一条命令自动释放租约、记录 `DECISIONS.md` 并推送飞书 `BLOCKER`**：
   ```powershell
   py -3 $FLOW checkpoint --task-dir "<task_dir>" --code BLOCKED --title "<阻塞标题>" --summary "<卡点与已尝试动作>"
   ```

---

## 3. 退出阶段 2 的就绪门禁

全部验证通过、修改前后连续拍屏经 `read_file` 核验、临时复现资产已彻底还原、自启 PIE 已停止且租约已释放后，上报 `VERIFY_PASSED`（脚本会强校验租约已释放及 `report.md`/`after/` 证据，并自动向飞书发送待确认提交通知）：

```powershell
py -3 $FLOW checkpoint --task-dir "<task_dir>" --code VERIFY_PASSED --summary "<验收结论与拟提交文件简述>"
# 若本次修改属纯配置/文档/纯 C++ 单测、无需 PIE 截图，显式说明原因：
# py -3 $FLOW checkpoint --task-dir "<task_dir>" --code VERIFY_PASSED --no-pie-reason "<原因>" --summary "..."
```
