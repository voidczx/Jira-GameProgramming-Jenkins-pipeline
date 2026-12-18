---
name: jenkins-ra-ops
description: >-
  ProjectRA Jenkins CLI operations and safety guard. Use when inspecting build
  status, diagnosing failures, or running write actions (trigger, rebuild, stop,
  cancel) on RA Jenkins.
---

# ProjectRA Jenkins Operations (`jenkins-ra-ops`)

Machine-local runbook for authenticated read, diagnosis, and guarded write operations against your configured Jenkins server (`~/.jenkins/credentials.json`).

> **原则**：具体 Job 名、阶段名、构建参数、构建机名与分支/仓库路径可能随流水线调整变化，本 Skill **不硬编码流水线细节**；每次操作均通过脚本实时拉取现场元数据，重点约束**凭据安全**、**大日志防护**与**写操作前的二次确认**。

## 1. 本地通道、凭据安全与防踩坑

- **凭据来源**：[jenkins_ra.py](./scripts/jenkins_ra.py) 默认读取本机 `%USERPROFILE%\.jenkins\credentials.json`（`url` / `user` / `token`），或兼容环境变量 `JENKINS_URL` / `JENKINS_USER` / `JENKINS_API_TOKEN`。
- **安全红线**：**严禁**读取/打印 `credentials.json` 内容、回显 Token 或 `Authorization` 头，也不要把凭据复制到工作区或 SVN 目录。
- **大日志红线**：UE 构建日志常超过 40MB，**禁止**直接下载全量裸 `/consoleText`；查错一律使用 `diagnose`（按 `wfapi` 阶段节点）或 `log --node <nodeId>` / `log --tail-bytes <N>`（基于 `X-Text-Size` 截尾）。
- **调用方式（Windows 使用 `py -3`）**：
  ```powershell
  $CLI = "$env:USERPROFILE\.gemini\config\plugins\ra-task-pipeline\skills\jenkins-ra-ops\scripts\jenkins_ra.py"
  py -3 $CLI --help          # 现查全部子命令与选项
  py -3 $CLI whoami          # 校验认证
  py -3 $CLI list --recursive
  py -3 $CLI params <job>    # 现读参数定义与默认值
  py -3 $CLI diagnose <job> [build|lastFailedBuild]
  ```
  - 常用只读子命令：`whoami`、`list`、`status`、`history`、`diagnose`、`log`、`params`、`queue`、`agents`、`artifacts`。
  - 常用写入子命令：`build`、`rebuild`、`stop`、`cancel-queue`（均支持 `--dry-run`）。

## 2. 实时发现原则（不凭记忆猜）

- 每次操作前通过 `list` / `params` / `status` / `agents` / `queue` 实时发现目标 Job 路径、参数列表、默认值、构建机在线状态与当前队列。
- 诊断构建失败时，区分真正的上游失败阶段与下游级联中止；若需核实根因是否已在 SVN 修复，从构建 SCM/日志中取得实际仓库路径与 revision，核对真实 `svn diff`，不凭提交标题臆断。

## 3. 写操作与不可逆操作前的二次确认流程（强制）

### 操作分级

1. **只读操作（可直接执行）**：`whoami`、`list`、`status`、`history`、`diagnose`、`log`、`params`、`queue`、`agents`、查看 `artifacts` 列表。
2. **远程写入 / 不可逆操作（默认必须先二次确认）**：
   - `build`（触发新构建）与 `rebuild`（基于历史构建重打）——可能占用公共构建机，或触发发布、上传、入库等外部副作用
   - `stop`（中止运行中构建，不可恢复）与 `cancel-queue`（取消排队任务）
   - 任何涉及多个 Job 的批量操作

### 二次确认前必须完成的预检（Preflight）

在向用户发起确认前，先完成以下只读检查：
1. **锁定精确目标**：解析并确认具体 Job 路径（及源构建号或队列 ID）；若名称有歧义，列出 `list` 候选结果请用户指定，**禁止自行挑选执行**。
2. **检查并发与环境**：用 `status` / `queue` / `agents` 确认目标 Job 是否已在构建或排队中、目标构建机是否在线。
3. **核对参数并先跑 `--dry-run`**：通过 `params` 或源构建现读完整参数，先执行 `--dry-run` 得到最终将提交的参数清单；对可能触发发布、上传、自动提交等外部副作用的参数，**严禁在用户未指定时擅自修改**。
4. **条件触发先核实前提**：若用户要求“先确认已修复再重打”，必须先核实真实修复依据；未确认修复或存疑时直接汇报并停止。

### 二次确认汇报要素

向用户发起二次确认时，精炼列出以下信息并等待明确同意：
- **目标对象**：精确 Job 路径（+ 源构建号/URL 或队列 ID）及拟执行动作（触发 / 重打 / 停止 / 取消排队）
- **拟提交参数**：`--dry-run` 输出的完整最终参数（重点标出覆盖项、布尔开关及可能引发外部副作用的参数）
- **现场状态与风险提示**：当前是否并发/排队、构建机状态，以及不可逆影响（如中止正在进行的构建无法恢复）

### 免重复确认的边界

- 仅当用户在**当前轮次**已经对**精确目标 + 精确动作 + 全部关键参数/前提**给出明确指令（或刚对你的 `--dry-run` 预览明确回复确认）时，方可立即执行。
- 即便已获授权，执行前仍须先过预检；一旦发现 Job 已在运行、构建机离线、参数定义不匹配或修复前提不成立，立刻暂停并回报差异。

## 4. 写后回读验证（强制）

每次写操作完成后，**必须**立即回读核验并向用户如实汇报：
- **`build` / `rebuild`**：汇报新启动的构建号、可点击 URL 以及回读到的 `verifiedParameters`（若仍在排队，回报队列位置与等待原因）。
- **`stop` / `cancel-queue`**：回读确认目标构建状态已变为中止或队列项已移除。
