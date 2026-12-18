---
name: agent-bugfix-verification
description: Explicit-invocation only. End-to-end Unreal PIE defect investigation, deterministic reproduction, and fix verification workflow using scripted runs, structured runtime traces, temporary repro scene adjustments, and before/after burst screenshot comparisons in an isolated local workspace. Do not infer invocation from ordinary coding or debugging tasks unless the user explicitly invokes this skill.
disable-model-invocation: true
metadata:
  version: 1.0.0
  domain: Development
  keywords: [pie, bugfix, reproduction, deterministic-repro, root-cause, trace, timeline, burst-capture, before-after, scenario-script, visual-evidence]
  anti_keywords: [feature-acceptance, unit-test-only, static-analysis-only, config-table-only, jenkins-only, jira-only]
---

# 缺陷排查、确定性复现与 PIE 验收工作流

本技能面向 **Bug 排查与修复验收**，规范 Agent 在 Unreal PIE 中完成“静态猜想 → 搭建确定性复现场景 → 修改前取证 → 修复 → 修改后对比验收”的闭环；插件底层能力采用**渐进式披露**，实际用到某类能力时再按需阅读对应文档。

## 核心原则

1. **先猜想后进 PIE（假设驱动）**：启动 PIE 前必须先排查源码、蓝图/资产与日志，形成明确可证伪的根因猜想与预期观测指标；严禁盲目进 PIE 试错。
2. **脚本跑 PIE，Agent 只做编排与分析**：真实的 PIE 复现与验收必须封装为自包含脚本一次性提交运行；Agent 负责分析、搭建复现场景、编写剧本与审阅证据，**严禁在 PIE 中逐帧/逐动作手动交互操控**。
3. **跨会话资源与文件协作（插件内建协调器）**：本技能位于 `ra-task-pipeline` 插件内，凡涉及修改源码/资产或使用 Editor/PIE，均须通过插件协调脚本 `ra_coord.py` 声明拟改文件并租还三级租约（详见下方路由表 `coordinator-protocol.md`：若由 `/ra-task-flow` 拉起则沿用其 `task_id`，若独立直接调用则由本技能自行 `register` 并在收尾时 `unregister`）。
4. **允许受控临时改造复现环境**：面对偶现、前置链路极长或依赖窄时序窗口的缺陷，**允许临时修改现有资产**（如改关卡图节点快速触发事件、改怪物行为树固定在目标招式/分支）把偶现转为确定性高概率复现；但必须登记清单并在正式提交前彻底还原隔离。
5. **修改前后连续拍屏双证据门禁**：
   - 确认修复的真实缺陷，**必须产出修改后的连续拍屏证据**并经 `read_file` 亲眼核验；
   - 凡修改前可复现的问题，**必须同时留存修改前的复现连续拍屏证据**以作前后直观对比；
   - 所有前后连续拍屏、关键轨迹摘录、问题根因总结与实际修改思路，统一沉淀至本次问题的临时工作区。

---

## 临时工作区约定（`\.BugFix\`）

每个缺陷在仓库根目录 `.BugFix/` 下独立建子目录（纯本地临时工作区，**严禁提交 SVN**）：

```text
.BugFix/<issue-slug>/              # 例：.BugFix/RA-12345-state-cleanup/
├── report.md                      # 根因猜想、复现环境说明、前后证据对照、最终根因总结与实际修改思路
├── scripts/                       # 本次复现与验收用的自包含脚本（传入 ScriptFile 执行）
├── before/                        # 修改前复现证据：连续拍屏图/拼图（Contact Sheet）与关键轨迹
└── after/                         # 修改后验收证据：连续拍屏图/拼图（Contact Sheet）与关键轨迹
```

> 插件运行期的原始输出位于 `Saved/AgentRuntimeVerification/<RunId>/`；每次有效跑测后，将留证的 Contact Sheet、关键帧与轨迹复制归档至 `.BugFix/<issue-slug>/{before,after}/`，收尾时清理 `Saved/AgentRuntimeVerification/` 临时产物。

---

## 五阶段闭环

> **续跑已有工作区**：若 `.BugFix/<issue-slug>/` 内已存在前序会话留下的 `report.md`、`scripts/`、`before/`、`after/` 或 `attachments/`，开工前先完整阅读并盘点既有成果与 `svn status`，直接承接未完成阶段增量推进，禁止无视旧报告从零重复排查。

### 阶段 1：静态排查与根因猜想
- 阅读相关 TS/C++ 源码、蓝图、行为树或关卡图，按证据边界自然收敛出 1~2 条清晰可证伪的根因猜想（**不对纯源码静态分析设僵化步数硬上限**，以查清因果链为目标）。
- **防空转与失忆红线**：
  - **禁止离线反解 `.uasset` / `.umap` 二进制**：需要查看蓝图、DataAsset、蒙太奇或属性配置时，一律等待在线 `ue-mcp`（如 `bp.inspect` / `asset.inspect` / `asset.export_t3d`）查询，绝不在 `scratch/` 中编写二进制解码脚本；
  - **阶段性落盘防压缩失忆**：每确认一段关键源码调用链、排除一个分支或提出候选假设，及时将结构化结论增量写入 `.BugFix/<issue-slug>/report.md` 并顺手 `ra_coord.py heartbeat`；一旦静态侧已具备可验证假设或卡在需要实时资产/运行时数据处，立即转入动态实测。
- 在 `.BugFix/<issue-slug>/report.md` 写明猜想与预期观测指标（应出现的事件顺序、标签/状态或画面表现）。

### 阶段 2：搭建高概率复现场景与剧本
- 优先通过纯脚本（GM 指令、房间直达、刷怪、事件注入）构建复现；若仍难稳定触发，按需临时修改关卡节点或怪物行为树等资产锁定条件（具体规范与还原红线见 [references/bugfix-repro-and-report.md](references/bugfix-repro-and-report.md)）。
- 将“前置就绪 → 触发问题 → 打点与连续拍屏 → 断言收口”封装到 `.BugFix/<issue-slug>/scripts/`。

### 阶段 3：修改前复现与取证（可复现问题必做）
- 激活验证插件、校验编辑器与 PIE 就绪后，运行修改前复现剧本。
- **异步等待纪律**：提交异步 `run_js_scenario` / `wait_ready` 等需等待数秒至数十秒的操作时，**必须在同轮工具调用中同时调用 `schedule` 设置唤醒定时器**，严禁仅在回复正文写“等待 XX 秒后查看结果”便结束本轮导致静默 IDLE。
- 在问题窗口期触发连续拍屏，将复现 Contact Sheet、关键单帧及轨迹归档至 `.BugFix/<issue-slug>/before/`。
- 通过 `read_file` 检视连拍图与轨迹时间线，交叉印证或修正猜想；根因未坐实前不盲目改代码。

### 阶段 4：实施干净的根因修复与静态/单测验证
- **根因优先红线**：在不修改 UE 引擎源码的前提下，直接在根因所在层干净正确地修复问题（不扩大无关重构面，涉及跨系统协作前先核对 `scoped-hub-adoption` 技能）。
- **禁止因 C++ 构建/排队绕路**：修改项目侧 C++（`Source/`、`Plugins/`）带来的重新编译、`EXCLUSIVE_SHUTDOWN_BUILD` 排队或 Editor/PIE 重启**不得作为修改成本考量**，严禁为省流程而转向更绕的纯 TS/蓝图补丁（如延迟帧、定时器兜底、状态镜像）；若根因确实在引擎源码内或存在非流程成本的客观限制，暂停并上报用户拍板。
- 完成静态检查、构建与单元/自动化测试，确认基础质量后再进 PIE 复验。

### 阶段 5：修改后脚本化验收、前后对比与收尾
- 运行修改后验收剧本（覆盖主修复路径、边界与防回归场景），**采集修改后连续拍屏证据**归档至 `.BugFix/<issue-slug>/after/`，并亲自 `read_file` 看图核验。
- 将最终根因总结、实际修改思路、前后连拍对比结论与断言结果写入 `.BugFix/<issue-slug>/report.md`。
- 停止本任务自启动的 PIE（绝不强关用户交互式编辑器），还原所有仅用于复现的临时资产改动，清理 `Saved/AgentRuntimeVerification/` 临时文件。

---

## 能力与规范渐进式披露路由表

**仅在真正用到对应能力或规范时再按需读取相应文档，不要一次性预读全部文档**：

| 当前阶段 / 需求 | 按需加载文档 | 涵盖内容 |
| --- | --- | --- |
| **多会话并行、拟改文件冲突检查、Editor/PIE 三级租约与防卡死协作** | [coordinator-protocol.md](../ra-coordinator-control/references/coordinator-protocol.md) | `ra_coord.py` 任务登记/独立注销、`board`、`declare-files`、`READ_ONLY_MCP` / `PIE_EXCLUSIVE` / `EXCLUSIVE_SHUTDOWN_BUILD` 租还与 `editor-register` |
| 搭建临时资产复现环境（改关卡/行为树）与归档 `report.md` | [references/bugfix-repro-and-report.md](references/bugfix-repro-and-report.md) | 临时改资产复现手法与还原红线、`.BugFix/<issue-slug>/report.md` 标准模板 |
| 首次连接编辑器、按需激活插件、排查卡顿误判、等待登录/副本就绪、Editor/PIE 并发安全 | [activation-and-readiness.md](file:///C:/Zero/Plugins/GameFeatures/AgentRuntimeVerification/Docs/activation-and-readiness.md) | 插件激活与能力刷新、`get_health`/`busyFlags`、`wait_ready`、切图真就绪判据、红线守卫 |
| 编写 PIE 自动化剧本、精确输入窗口、确定性时钟、快速复位 | [scripted-scenarios.md](file:///C:/Zero/Plugins/GameFeatures/AgentRuntimeVerification/Docs/scripted-scenarios.md) | `run_js_scenario`（`ctx` 全量 API）、`run_scenario`、输入注入、时钟锁帧、`reset_state` 预设 |
| 配置帧对齐探针、Pre-Arm 环形缓冲抓取偶现窗口、分析 `timeline.jsonl` | [trace-and-probes.md](file:///C:/Zero/Plugins/GameFeatures/AgentRuntimeVerification/Docs/trace-and-probes.md) | 环形缓冲与边沿过滤、`TraceConfigJson`、C++/TS 探针事件字典与时间线分析法 |
| 执行单帧/连续拍屏与 Contact Sheet 对比拼图 | [capture-and-screenshots.md](file:///C:/Zero/Plugins/GameFeatures/AgentRuntimeVerification/Docs/capture-and-screenshots.md) | `ctx.capture.burst` / `capture_burst` 参数、水印与帧号对齐、裁剪、非 `-NullRHI` 要求 |

---

## Example

```text
典型缺陷闭环（以“角色异常状态在切图返回主城后未清理残留”为例）：
1. 建立 .BugFix/RA-12345-state-cleanup/{scripts,before,after} 与 report.md。
2. 静态读码提出猜想：切图离场时未取消受控状态技能，导致旧关卡状态销毁时回调事件跨图残留。
3. 在 scripts/repro_and_verify.js 封装完整流程：等待关卡进入就绪态 → 触发受控状态 → 发起切图返回主城 → 等待到达并关闭结算面板 → 调用 ctx.capture.burst 连续拍屏并输出状态断言。
4. 修复前运行脚本，归档连拍拼图与轨迹至 before/，读图与时间线双确认根因。
5. 落地干净的根因修复（若根因在项目 C++ 直接在 C++ 层修复，不因构建排队改用脚本绕路）并通过静态检查与单测后，重跑主用例、边界与回归剧本，归档修改后连拍至 after/。
6. 在 report.md 沉淀前后对比结论、根因总结与修改思路；停自启 PIE、确认无临时资产残留并清理临时输出。
```
