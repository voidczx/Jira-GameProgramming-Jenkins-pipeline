---
name: setup-ra-task-pipeline
description: Interactive deployment runbook for installing, upgrading, or troubleshooting ProjectRA's ra-task-pipeline (and optional feishu-bridge) for Antigravity (AGY) and Codex (plus custom skills-compatible Agents).
---

# ProjectRA 交付流水线互动装机指南（给任意 AI Agent 阅读执行）

当研发同事把本仓库路径发给你并要求“帮我安装/配置/升级 RA 任务交付流水线”时，严格按以下 **4 步**执行，**严禁手工硬改配置文件或打印任何个人 Token/Secret**：

---

## 第 1 步：确认 Python 运行时并做只读环境探测（0 副作用）

先通过引导脚本解析合规 Python 3.10+（若本机未装或版本不符会自动拉取严格隔离的私有 Python 3.12 到 `%LOCALAPPDATA%\ra-task-pipeline\python\`，绝不修改 `PATH` / 注册表 / 本机其他 Python），再运行只读探测：

```powershell
$pyInfo = (powershell -NoProfile -ExecutionPolicy Bypass -File scripts\ensure_python.ps1) -split ";", 2
$PY = $pyInfo[1]
& $PY install.py probe --json
```

> 若 `pyInfo[0] == "ISOLATED"`，向同事明确说明已自动启用私有隔离 Python（不污染系统环境），且后续所有 `install.py` 命令继续用 `& $PY` 执行（安装器会自动将 Skills、Sidecar、Hook、监控台全部绑定到此私有运行时）。

向同事简明汇报探测结果并确认 3 个选项：
1. **目标 Agent**：从 `agents.detected` 确认要装到哪几个环境（内置预设：`agy` / `codex`；其他支持 Skills 的 Agent 可配合 `--agent <name> --skills-dir "<目录>"` 安装）。
2. **Zero SVN 根目录**：确认 `project.root`（如 `C:\Zero`、`D:\Zero`）；若 `project.has_arv_docs == false`，提示同事先在 Zero 仓库执行 `svn update Plugins\GameFeatures\AgentRuntimeVerification\Docs`。
3. **飞书模式（三选一，避免与同事已有 Bot 冲突）**：
   - **`none`（纯本地无飞书）**：没装 `feishu-cli` 或不想接任何飞书通知，流水线全流程照常运行；
   - **`notify`（读文档 + 单向飞书通知，推荐默认）**：安全复用同事已有 `feishu-cli`（支持旧单布局或自定义 profile 名），走 REST API **不抢已有飞书 Bot 的 WebSocket 长连接**；
   - **`bridge`（仅 AGY：全量单向通知 + 飞书手机端双向遥控 `/ra` `/use` `/approve`）**：若 `feishu.has_active_ws_consumer == true`，**必须**提示同事用单独的飞书自建应用 profile（`--bridge-profile <name>`）以免双消费者抢消息，或改选 `notify`。

---

## 第 2 步：幂等安装 / 升级

先预览再执行（或用户确认选项后直接执行）：

```powershell
# 示例 A：AGY 全量安装（含飞书单向通知，复用现有 feishu-cli active profile）
py -3 install.py install --agent agy --project-root "<ZeroRoot>" --feishu-mode notify --owner-open-id "<ou_xxx>"

# 示例 B：AGY + 飞书双向遥控（独立 Bot profile）
py -3 install.py install --agent agy --project-root "<ZeroRoot>" --feishu-mode bridge --bridge-profile "<bot_profile>" --owner-open-id "<ou_xxx>"

# 示例 C：Codex（仅暴露单一显式入口 ra-task-flow 防技能池污染 + 独立守护进程 + 专属 agent_bridges/codex.py）
py -3 install.py install --agent codex --project-root "<ZeroRoot>" --feishu-mode notify --with-standalone-daemon

# 示例 D：Codex 纯本地无飞书
py -3 install.py install --agent codex --project-root "<ZeroRoot>" --feishu-mode none

# 示例 E：其他任意自定义 Agent（显式指定 Skills 目录）
py -3 install.py install --agent "<custom_name>" --skills-dir "<AgentSkillsDir>" --project-root "<ZeroRoot>" --feishu-mode notify
```

- **后续升级**：只需 `git pull` 后运行 `py -3 install.py update --agent <agy|codex>`，**绝不会覆盖已有 `config.json`、`agent_bridges/*.py` 与个人凭据**。

---

## 第 2.5 步（可选，仅面向自定义第三方 Agent）：按意图契约独立自补全专属会话桥接 (`agent_bridges/<agent>.py`)

`ra-task-pipeline` 保留完整的协调器、看门狗、保底大脑与会话归档流程，且**支持单机多 Agent 独立配置**——所有“看门狗 ↔ 宿主 Agent 会话”的交互均收敛在 **`%USERPROFILE%\.ra-task-pipeline\AGENT_BRIDGE_CONTRACT.md`** 的 6 个标准「自然语言意图 → JSON 执行」接口中：

- 若你是 **Antigravity (AGY)**：内置 `AgySessionBridge` 驱动开箱即用，跳过本步。
- 若你是 **Codex 桌面版**：安装器已自动部署内置 **Codex Desktop 6/6 完整预置桥接**（`%USERPROFILE%\.ra-task-pipeline\agent_bridges\codex.py`，升级绝不覆盖你的个人修改）；在 Codex 桌面会话内首次 `register`/`acquire` 时会自动把守护进程对齐到桌面 MCP 管道，无需手工编写桥接，直接执行 `bridge-status --agent codex` / `bridge-test --agent codex --conv-id "$env:CODEX_THREAD_ID"` 即可自检。
- 若你是 **其他任意自定义 Agent**：
  1. 阅读 `%USERPROFILE%\.ra-task-pipeline\AGENT_BRIDGE_CONTRACT.md`；
  2. 自行实测当前环境下你真实具备的 CLI / 会话日志 / 归档与恢复能力（不要猜测）；
  3. 向用户确认安全边界后，**仅编辑属于你自己的桥接文件 `%USERPROFILE%\.ra-task-pipeline\agent_bridges\<your_agent>.py`**（与其他 Agent 完全隔离且升级永不覆盖；也可在 `config.json` 的 `agent_bridges` 字典指定任意语言命令），补全你能安全实现的意图并在 `CAPABILITIES` 中置为 `True`；暂不具备的保持 `False`（看门狗自动单项降级为飞书/看板提醒）；
  4. 运行自检确认契约合规：
     ```powershell
     py -3 "$env:USERPROFILE\.ra-task-pipeline\scripts\ra_coord.py" bridge-status --agent <your_agent>
     py -3 "$env:USERPROFILE\.ra-task-pipeline\scripts\ra_coord.py" bridge-test --agent <your_agent> --conv-id "<你的当前会话ID>"
     ```

---

## 第 3 步：补齐缺失凭据（安全引导，严禁回显密钥）

根据 `probe` 结果，若以下项为缺失，引导同事自行写入（**切勿在对话中要求同事粘贴明文 Token；让同事直接在终端/编辑器写入文件**）：

1. **Jira 凭据（可选；未配置时跳过 Jira 自动化，不影响本地排查与验证）**：
   - 同事只需提供 **Jira 主页地址** 与 **Personal Access Token**（底层 REST API 路径或团队 SSO 代理会自动从本地工程工作区发现，或按主页推导直连 REST v2，无需让同事手动找 `api_base`/`proxy_url`）。
   - 方式 A（推荐）：在 `install_gui.bat` 的「Jira 与 Jenkins 服务接入」卡片填写，或手动创建 `%USERPROFILE%\.jira\credentials.json`：
     ```json
     {
       "url": "https://<your-jira-host>",
       "token": "<你的 Jira Personal Access Token>"
     }
     ```
     （若工作区中已有项目 Jira 客户端脚本，如 `Tools/Scripts/*jira*.py`，甚至仅填 `token` 也能自动发现主页与内网代理通道。）
   - 方式 B：设置环境变量 `JIRA_URL`、`JIRA_AUTHORIZATION`。
2. **Jenkins 凭据（可选；未配置时跳过 Jenkins 监护与查错）**：
   - 同事只需提供 **Jenkins 主页地址**（可从工程工作区自动发现）、**用户名** 与 **API Token**。
   - 方式 A（推荐）：在 `install_gui.bat` 填写，或手动创建 `%USERPROFILE%\.jenkins\credentials.json`：
     ```json
     {
       "url": "http://<your-jenkins-host>:8080",
       "user": "<你的 Jenkins 用户名>",
       "token": "<你的 Jenkins API Token>"
     }
     ```
   - 方式 B：设置环境变量 `JENKINS_URL`、`JENKINS_USER`、`JENKINS_API_TOKEN`。
3. **飞书安装与配置（仅 `notify` / `bridge` 模式）**：
   - 若本机尚未安装 `feishu-cli`（开源上游：[riba2534/feishu-cli](https://github.com/riba2534/feishu-cli)），引导同事二选一安装：
     - **方式 A（推荐，GitHub Releases 预编译包）**：从 [Releases 页面](https://github.com/riba2534/feishu-cli/releases) 下载 `feishu-cli_*_windows-amd64.tar.gz`（或 `.zip`），解压 `feishu-cli.exe` 到 `%USERPROFILE%\.local\bin\` 并将该目录加入用户 `PATH`；
     - **方式 B（已装 Go 环境）**：运行 `go install github.com/riba2534/feishu-cli@latest`（确保 `$env:GOPATH\bin` 在 `PATH` 中）。
   - 首次初始化飞书应用/配置：
     - 全新用户可运行 `feishu-cli config create-app --save` 扫码自动创建个人自建应用并保存配置，再运行 `feishu-cli auth login` 完成用户授权；
     - **本机已有 `feishu-cli` / 已有飞书 Bot 的同事**：`notify` 模式可直接复用现有 profile（不抢长连接）；`bridge` 模式建议运行 `feishu-cli profile add agy-bot --app-id <id> --app-secret <secret>` 建独立 profile，避免与已有 Bot 冲突。
   - 获取自己的 `owner_open_id`（`ou_...`）写入 `config.json`（可通过 `feishu-cli auth status -o json` 查看）；
   - 若开启 `feishu-bridge`，需在飞书开放平台为**独占 Bot**开启「事件订阅 → 使用长连接接收事件」并订阅 `im.message.receive_v1`。

---

## 第 4 步：一键体检与激活提示

运行健康体检：

```powershell
py -3 install.py doctor --project-root "<ZeroRoot>" --live
```

- **AGY 同事最后一步**：提醒同事在 Antigravity 界面启用插件并打开 Sidecar：
  - `[RA Task Delivery Pipeline](customization://ra-task-pipeline)`
  - `[Open Automations Dashboard](sidecar://dashboard)`（开启 `RA Task Coordinator`；如装了桥接则同时开启 `Feishu Bridge`）
- **非 AGY 同事**：直接开新会话输入 `/ra-task-flow 处理 RA-xxxxx` 即可开始；多会话并行时首次 `register`/`acquire` 会自动懒拉起独立守护进程，日常可直接双击 `%USERPROFILE%\.ra-task-pipeline\monitor.bat`（或桌面 `RA Coordinator Monitor` 快捷方式）查看看门狗状态、租约、UE Editor 与冲突预警，或用同目录 `daemon_start.bat` / `daemon_stop.bat` / `daemon_status.bat` 管理守护进程。
- **可视化独立入口**：安装/升级/体检双击仓库根目录 `install_gui.bat`；随时查看看门狗实时状态双击 `monitor_gui.bat`（或已安装目录下的 `monitor.bat`）；快速终端体检双击 `doctor.bat`。
