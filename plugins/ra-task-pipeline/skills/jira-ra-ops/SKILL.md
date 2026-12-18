---
name: jira-ra-ops
description: >-
  ProjectRA / Zero Jira CLI operations and safety guard.
  Use when reading, triaging, commenting on, transitioning, or updating Jira
  issues.
---

# ProjectRA Jira Operations (`jira-ra-ops`)

Machine-local runbook for authenticated read and guarded write operations against your configured Jira instance (`~/.jira/credentials.json`).

> **原则**：Jira 的字段、状态、工作流和枚举值可能随项目演进变化，本 Skill **不硬编码平台细节**；每次操作均通过 REST API v2 实时发现当前元数据，重点约束**鉴权安全**与**写操作前的二次确认**。

## 1. 本地通道与凭据安全

- **自动发现与直连双模式**：[jira_api.py](./scripts/jira_api.py) 读取本机 `%USERPROFILE%\.jira\credentials.json`（仅需基础字段 `url` 与 `token`，或环境变量 `JIRA_URL` / `JIRA_AUTHORIZATION`）。当本地工程工作区包含项目 Jira 客户端配置（如 `Tools/Scripts/*jira*.py`）且主页匹配或未指定时，脚本会自动静态发现内网 API 地址与 SSO 中转代理；其他标准 Jira 实例自动按主页推导直连 REST API v2（`<url>/rest/api/2`）。
- **未配置缺省处理**：若用户尚未配置 Jira 主页（或工作区未发现）或 `token`，脚本会返回明确的引导提示（建议通过 `install_gui.bat` 或 `~/.jira/credentials.json` 补填主页与 PAT），切勿猜测或硬编码内部地址。
- **安全红线**：**严禁**读取/打印 `credentials.json` 内容、回显 Token 或 `Authorization` 头，也不要把任何凭据复制到工作区或 SVN 目录。
- **调用方式（Windows 使用 `py -3`）**：
  ```powershell
  $CLI = "$env:USERPROFILE\.gemini\config\plugins\ra-task-pipeline\skills\jira-ra-ops\scripts\jira_api.py"
  py -3 $CLI whoami
  py -3 $CLI request get /search -p "jql=project = RA AND assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC" -p maxResults=20 -p fields=summary,status,issuetype,reporter
  py -3 $CLI request get /issue/RA-12345 -p expand=names,editmeta,transitions,transitions.fields
  py -3 $CLI download-attachment 10001 -o "<task_dir>\attachments\video.mp4" --skip-existing
  py -3 $CLI download-issue-attachments RA-12345 -o "<task_dir>\attachments" --skip-existing
  ```
  - **下载 Jira 附件（视频 / 截图 / 日志）硬规则**：
    - 严禁直接 `curl`/HTTP 访问可能被 SSO 拦截的公网 `/secure/attachment/...`（可能返回 302 登录 HTML 页），也不要用普通 `request get` 拉二进制（文本解码会损毁字节流）。
    - 一律使用 `download-attachment <id_or_url> -o <file>` 或 `download-issue-attachments <ISSUE_KEY> -o <dir>`。脚本会自动按配置的 `api_base`（及可选 `proxy_url`）以二进制无损下载，并校验字节数与非 HTML 魔数（命中伪 SSO HTML 直接报错拒绝落盘）。
    - 续跑已有任务时加 `--skip-existing`，已存在且字节数与魔数校验通过的附件会自动跳过不重复拉取；单文件超过 `--max-mb`（默认 100MB）时批量命令会提示大小供按需单下。
  - 写请求（`post` / `put`）建议设置 `$OutputEncoding = [System.Text.Encoding]::UTF8` 并通过 `--data-file -` 管道传入 JSON，避免 PowerShell 5.1 引号剥离与中文转义问题；可先加 `--dry-run` 预检请求体。

## 2. 实时发现原则（不凭记忆猜）

执行任何操作前，均从 Jira 实时拉取事实：
- 查询单子详情时附带 `expand=names,editmeta,transitions,transitions.fields`，直接读取当前状态、实际可用按钮（Transition ID/名称/目标状态）、**所有必填字段及其合法 `allowedValues`**。
- 不依赖历史记忆猜测按钮名、状态名或自定义字段枚举 ID。

## 3. 写操作与不可逆操作前的二次确认流程（强制）

### 操作分级

1. **只读操作（可直接执行）**：查本人名下待办、读单子详情/描述/评论/附件、查流转按钮与字段元数据、核对历史同类单子习惯。
2. **远程写入 / 不可逆操作（默认必须先二次确认）**：
   - 状态流转（如已解决、无须解决、挂起、完成、关闭、重新打开等——此类操作常触发自动转派经办人、发通知或锁定后续状态）
   - 修改字段（经办人、优先级、修复版本、原因分类等）
   - 新增/修改/删除评论、附件、关联关系或新建单子
   - 任何涉及多条单子的批量写入

### 二次确认前必须完成的预检（Preflight）

在向用户发起确认前，先完成以下只读检查：
1. **锁定精确单号**：将用户给出的模糊描述解析为具体单号（Key）；若命中多条或存在歧义，列出候选清单请用户指定，**禁止自行挑一条执行**。
2. **核验可执行性**：读取目标单子当前的 `status` 与 `transitions`（含 `transitions.fields`），确认期望操作在当前状态下真实可用；若不可用，直接汇报现状与当前实际可用按钮并停止。
3. **自主预填最佳流转方案与去技术化评论草案（区分“预填草案”与“直接写入”）**：
   - **严禁未经确认直接向 Jira 写入**；但**不得**把空表单或全量枚举表反推给用户手动编写。
   - 检查目标动作的全部必填字段（`required: true`，如缺陷原因、解决结果 `Resolution` 等）及潜在副作用（如自动转派经办人），**结合本次排查根因、修复事实或非 Bug/转派结论，从实时查到的 `allowedValues` 中自主挑选最匹配的一项作为主推荐值**（仅当存在两个语义高度接近的枚举值时，在括号内附 1~2 个备选枚举供用户参考）。
   - **评论写作硬规范（去技术化，面向测试/策划可读）**：
     - 自主起草精炼评论，建议结构为：**问题原因**（用玩家可见现象/业务流程语言说明触发原因）+ **修复方案**（用功能行为变化说明修复效果）+ 可选 **建议验证点**（一句话提示 QA 复测方式与边界场景）；
     - **严禁在 Jira 评论中出现代码与技术专业用语**：不得写入源码文件路径、类名、函数名、变量名、代码片段、引擎或框架黑话（如 `ASC`、`GameplayTag`、`Puerts`、`Delegate`、`Tick`、`PIE`、空指针、`NullPtr` 等）；技术分析留存在本地 `report.md` 或项目技术归档目录中。
     - 无法复现、非 Bug、重复单、转派策划/美术等非“已解决”流转同样适用上述自主选原因与去技术化说明规则。

### 二次确认汇报要素（轻量一键审核）

向用户发起二次确认时，直接给出完整的预填结果供快速审核（用户只需回复“确认”或指出需要微调的项）：
- **目标单子**：`Key` + 浏览链接（由配置 `browse_url` 生成，未配则显示单号）+ 标题 + 当前状态/经办人
- **拟执行动作**：精确按钮/接口与预期状态变更（如 `进行中 --已解决--> 自检中`）
- **拟写入字段**：已挑选的最合适原因/必填字段值（若有语义接近备选，括号简列 1~2 个）
- **拟发布评论全文**：已完成去技术化润色的完整评论文本
- **风险/副作用提示**（如有）：不可逆状态（如关闭/否决）、批量影响条数、或可能触发自动转派/通知

### 免重复确认的边界

- 仅当用户在**当前轮次**已经对**精确单号 + 精确动作 + 全部必填项与文本内容**给出明确指令（或刚对你的预填预览明确回复确认）时，才可直接执行写入。
- 即便用户已给齐信息，执行前仍须先做 API 预检；一旦发现单子当前状态、可用按钮或必填字段与预期不符，立刻暂停并回报差异，不得强行提交或改走其他按钮。

## 4. 写后回读验证（强制）

每次写操作完成后，**必须**立即执行一次 `GET /issue/<KEY>` 回读核验，并向用户如实回报：
- 实际最终状态与变更后的字段值
- 新写入的评论 ID 与内容（确认中文未乱码、无漏写）
- Jira 工作流自动产生的副作用（如 `assignee` 被后置规则自动转派给了谁、`resolution` 是否变化）
