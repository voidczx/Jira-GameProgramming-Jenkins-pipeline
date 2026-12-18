---
name: agent-feature-verification
description: Explicit-invocation only. End-to-end Unreal PIE self-verification workflow for newly developed requirements and features: decomposes requirement documents into an acceptance matrix, executes scripted PIE checks, captures continuous burst screenshots for both passing criteria and iterative fail-fix-reverify cycles, and produces an acceptance report in an isolated local workspace. Do not infer invocation from ordinary feature implementation tasks unless the user explicitly invokes this skill.
disable-model-invocation: true
metadata:
  version: 1.0.0
  domain: Development
  keywords: [pie, feature-verification, requirement-acceptance, self-check, prd, acceptance-matrix, scenario-script, burst-capture, iterative-fix, visual-evidence]
  anti_keywords: [bugfix-triage-only, unit-test-only, static-analysis-only, config-table-only, jenkins-only, jira-only]
---

# 需求开发自动化自检与 PIE 验收工作流

本技能面向 **新需求/功能开发完成后的自动化自检验收**，规范 Agent 从需求文档出发拆解验收矩阵、编写脚本在 Unreal PIE 中逐项自检、对自检暴露的问题执行“失败留证 → 打回修复 → 重验留证”多轮闭环，并产出带完整连续拍屏证据的验收报告；插件底层能力采用**渐进式披露**，实际用到某类能力时再按需读取对应文档。

## 核心原则

1. **需求文档先行，矩阵驱动覆盖**：进 PIE 前先将用户提供的需求文档（直贴正文、本地文档或飞书文档）完整归档，结合本次开发改动拆解出结构化验收条目（`AC-01`、`AC-02`…），覆盖主流程、状态切换、边界条件、异常/打断与关联回归，不靠临场拍脑袋漏项。
2. **脚本跑 PIE，Agent 只做编排、判别与修复闭环**：每个验收条目或场景组均封装为自包含脚本提交 PIE 执行；Agent 专注需求拆解、脚本编排、读图与轨迹判别以及发现问题后的代码修复，**严禁在 PIE 中逐帧/逐动作手动点测**。
3. **跨会话资源与文件协作（插件内建协调器）**：本技能位于 `ra-task-pipeline` 插件内，凡涉及修改代码/资产或使用 Editor/PIE，均须通过插件协调脚本 `ra_coord.py` 声明拟改文件并租还三级租约（详见下方路由表 `coordinator-protocol.md`：若由 `/ra-task-flow` 拉起则沿用其 `task_id`，若独立直接调用则由本技能自行 `register` 并在收尾时 `unregister`）。
4. **默认不破坏被测功能资产**：需求自检的目标是验证真实实现与真实配置；环境速达优先采用脚本、GM、传送、数据构造与刷怪，**默认不修改被测功能本身的业务蓝图/配置/行为树**（防止掩盖真实配置缺漏）。若确需搭建临时测试桩环境，必须在报告中显式标注并在交付前彻底清除。
5. **可视化结果全量连续拍屏留证（通过与打回重验均留证）**：
   - 只要某验收点存在可视化结果（UI 交互与面板切换、角色/怪物动作表现、特效、关卡物件状态等），**无论是一次验收通过，还是自检中途暴露问题后“打回修复 → 再次验证通过”，都必须留存连续拍屏证据**并经 `read_file` 亲自核验；
   - 每一轮的失败现场连拍与修复后通过连拍均按轮次留档，形成完整可审计的自检演化链。

---

## 临时工作区约定（`\.RuntimeVerification\`）

每次需求自检在仓库根目录 `.RuntimeVerification/` 下独立建子目录（纯本地临时工作区，**严禁提交 SVN**）：

```text
.RuntimeVerification/<feature-slug>/   # 例：.RuntimeVerification/RA-12345-shop-refresh/
├── spec.md                            # 原始需求文档摘录/全文（或飞书文档导出副本）及本次改动清单
├── report.md                          # AC 验收总表、多轮自检问题打回与修复记录、证据索引与未覆盖项披露
├── scripts/                           # 按 AC 或场景组编排的自包含验收脚本（传入 ScriptFile 执行）
└── rounds/
    ├── r1/                            # 第 1 轮自检证据
    │   ├── pass/                      # 通过项的连续拍屏 Contact Sheet / 关键单帧与轨迹
    │   └── fail/                      # 暴露缺陷项的失败现场连续拍屏与轨迹（供打回修复对照）
    └── r2/                            # 修复后第 2 轮重验与回归证据（依实际轮次递增）
        ├── pass/
        └── fail/
```

> 插件运行期原始产物位于 `Saved/AgentRuntimeVerification/<RunId>/`；每轮验收脚本结束后，及时将留证的 Contact Sheet、关键单帧与轨迹整理归档到 `rounds/r<N>/{pass,fail}/`，任务收尾后清理 `Saved/AgentRuntimeVerification/` 临时大文件。

---

## 五阶段闭环

> **续跑已有工作区**：若 `.RuntimeVerification/<feature-slug>/` 内已存在前序会话留下的 `spec.md`、`report.md`、`scripts/` 或 `rounds/`，开工前先完整阅读并盘点既有 AC 矩阵与已通过轮次，增量承接未闭环或待重验条目，禁止忽略已有成果从零重做。

### 阶段 1：沉淀需求文档与改动范围
- 将用户提供的需求说明（或经飞书文档工具读取的原文）沉淀至 `.RuntimeVerification/<feature-slug>/spec.md`，同时记录本次开发涉及的关键代码与资产范围。
- 若需求文档存在歧义或关键预期未写明，先暂停该条目并向用户确认，其余明确条目可并行推进只读拆解。
- **防空转与失忆红线**：禁止离线二进制解析 `.uasset`/`.umap`（需要查蓝图/DA 时一律走在线 `ue-mcp`）；每完成关键拆解或一轮自检即增量落盘更新 `report.md` 并顺手 `ra_coord.py heartbeat`。

### 阶段 2：拆解验收矩阵（AC Matrix）
- 按 [references/feature-ac-and-report.md](references/feature-ac-and-report.md) 拆出编号化验收矩阵（正常主流程、边界值、状态切换/打断、关联回归），明确每条 AC 的前置条件、触发方式、逻辑断言与**可视化连续拍屏窗口**。
- 先把验收矩阵初稿写入 `.RuntimeVerification/<feature-slug>/report.md`。

### 阶段 3：编写验收剧本与搭建无侵入前置环境
- 将相近前置条件的 AC 合理合并或分场景写成自包含脚本，落盘于 `.RuntimeVerification/<feature-slug>/scripts/`。
- 脚本内置：前置状态速达（GM / 传送 / 构造数据 / 进房等）→ 执行交互/战斗/状态操作 → 在所有可视化节点调用 `ctx.capture.burst` 连续拍屏 → 记录结构化快照与断言。

### 阶段 4：多轮 PIE 自检与“发现问题 → 打回修复 → 重验”闭环
- 激活验证插件、校验编辑器与 PIE 就绪后，按轮次执行剧本（`r1` → `r2` → …）：
  - **异步等待纪律**：提交异步 `run_js_scenario` / `wait_ready` 时，**必须在同轮工具调用中同时调用 `schedule` 设置唤醒定时器**，严禁只在文本里写“等待 XX 秒”便结束本轮导致静默 IDLE。
  - **一次通过的 AC**：将连续拍屏拼图与关键轨迹归档至 `rounds/r<N>/pass/`，用 `read_file` 亲眼核对画面与断言一致后标为 `PASS`。
  - **自检暴露问题的 AC**：先将失败现场的连续拍屏拼图与 `timeline.jsonl` 归档至 `rounds/r<N>/fail/` 并记录为自检缺陷（`Issue-1`…）→ 结合轨迹与代码定位根因并**在根因层干净修复**（不改 UE 引擎源码，但项目侧 C++ 编译/排队不得作为回避成本，严禁为了省流程而改用绕路的脚本/蓝图补丁；若根因在引擎源码内则升级用户拍板）→ 跑完静态检查与单测 → 进入下一轮 `r<N+1>` 重跑该项及受影响回归项，留存修复后的通过连续拍屏至 `rounds/r<N+1>/pass/`。

### 阶段 5：产出签收报告与收尾清理
- 汇总最终 `report.md`：顶部给出 AC 验收总表（含最终状态与拍屏路径），紧跟“自检期间打回修复问题一览（含 `fail` vs `pass` 连拍对照）”，并诚实披露任何受 PIE 环境限制未能覆盖的验证项。
- 停止本任务自启动的 PIE（绝不强关用户交互式编辑器），确认无未还原的临时测试桩改动，清理 `Saved/AgentRuntimeVerification/` 临时产物。

---

## 能力与规范渐进式披露路由表

**仅在真正用到对应能力或规范时再按需读取相应文档，不要一次性预读全部文档**：

| 当前阶段 / 需求 | 按需加载文档 | 涵盖内容 |
| --- | --- | --- |
| **多会话并行、拟改文件冲突检查、Editor/PIE 三级租约与防卡死协作** | [coordinator-protocol.md](../ra-coordinator-control/references/coordinator-protocol.md) | `ra_coord.py` 任务登记/独立注销、`board`、`declare-files`、`READ_ONLY_MCP` / `PIE_EXCLUSIVE` / `EXCLUSIVE_SHUTDOWN_BUILD` 租还与 `editor-register` |
| 拆解 PRD 验收矩阵、组织多轮打回修复证据与填写验收报告 | [references/feature-ac-and-report.md](references/feature-ac-and-report.md) | AC 拆解维度、多轮 `Fail -> Fix -> Re-verify` 留证规范、`.RuntimeVerification/<feature-slug>/report.md` 签收模板 |
| 首次连接编辑器、按需激活插件、排查卡顿误判、等待登录/副本就绪、Editor/PIE 并发安全 | [activation-and-readiness.md](file:///C:/Zero/Plugins/GameFeatures/AgentRuntimeVerification/Docs/activation-and-readiness.md) | 插件激活与能力刷新、`get_health`/`busyFlags`、`wait_ready`、切图真就绪判据、红线守卫 |
| 编写 PIE 自动化剧本、精确输入窗口、确定性时钟、快速复位 | [scripted-scenarios.md](file:///C:/Zero/Plugins/GameFeatures/AgentRuntimeVerification/Docs/scripted-scenarios.md) | `run_js_scenario`（`ctx` 全量 API）、`run_scenario`、输入注入、时钟锁帧、`reset_state` 预设 |
| 配置帧对齐探针、采集战斗/动画/特效/UI/Rogue 轨迹并分析异常 | [trace-and-probes.md](file:///C:/Zero/Plugins/GameFeatures/AgentRuntimeVerification/Docs/trace-and-probes.md) | 环形缓冲与边沿过滤、`TraceConfigJson`、C++/TS 探针事件字典与时间线分析法 |
| 执行单帧/连续拍屏与 Contact Sheet 对比拼图 | [capture-and-screenshots.md](file:///C:/Zero/Plugins/GameFeatures/AgentRuntimeVerification/Docs/capture-and-screenshots.md) | `ctx.capture.burst` / `capture_burst` 参数、水印与帧号对齐、裁剪、非 `-NullRHI` 要求 |

---

## Example

```text
典型需求自检闭环（以“商店免费刷新与保底提示需求”为例）：
1. 建立 .RuntimeVerification/RA-12345-shop-refresh/{scripts,rounds}，将用户提供的需求文档全文写入 spec.md。
2. 拆出 4 条验收项（AC-01 首次免费刷新 UI 刷新与扣次、AC-02 免费次数耗尽后切为货币消耗、AC-03 余额不足拦截提示、AC-04 关闭重开面板状态保持），写入 report.md。
3. 编写 scripts/verify_shop_refresh.js，脚本内直达商店房间、打开商店面板、依次触发各 AC 并在每次交互后执行 ctx.capture.burst 连续拍屏与状态断言。
4. 第 1 轮（r1）跑测：AC-01/02/04 一次通过，连续拍屏归档至 rounds/r1/pass/；AC-03 暴露提示弹窗未关闭旧焦点，失败连拍与轨迹归档至 rounds/r1/fail/。
5. 定位修复焦点问题并通过静态/单测后，执行第 2 轮（r2）重验 AC-03 及关联项，全部通过并将新连拍归档至 rounds/r2/pass/。
6. 更新 report.md 验收总表与 r1 fail vs r2 pass 对照结论；停自启 PIE 并清理临时运行文件。
```
