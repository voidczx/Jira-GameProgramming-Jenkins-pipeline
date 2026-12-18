# ProjectRA 研发全链路交付流水线工具集 (`Jira-GameProgramming-Jenkins-pipeline`)

面向 ProjectRA / Zero 研发团队的一站式 AI 交付工具链，覆盖 **Jira 需求/缺陷拉取与无损附件下载 → 飞书文档/多维表导出 → 多会话 Editor/PIE 三级租约协调与防冲突护栏 → UE PIE 自动化剧本/连续拍屏验证 → Zero SVN 生产交付（含生成桩远端新鲜度核验）→ Jenkins `RA/Editor` 零 Token 后台监护与失败归因 → Jira 去技术化流转与白名单清理**。

- **Antigravity (AGY) 开箱即用**：内置 `AgySessionBridge`（本地 LS RPC），完整支持防卡死自动轻推、保底 Manager 懒拉起与自动退役、空闲自动归档会话、`PreToolUse` 硬护栏，以及可选伴生插件 **`feishu-bridge`**（手机端飞书双向遥控 `/ra` `/jira` `/coord` `/use` `/approve`）。
- **Codex 桌面版开箱即用 + 零污染单一显式入口 + 多 Agent 独立桥接层**：绝不污染 `C:\Zero\.agents\skills\` SVN，且对非 AGY 全局技能目录**仅暴露单一显式入口 `ra-task-flow`**（Codex 自动附带 `agents/openai.yaml` 的 `allow_implicit_invocation: false` 彻底杜绝跨工程误触发；其余 7 个内部子技能私有隔离在 `%USERPROFILE%\.ra-task-pipeline\skills\` 由流水线按路径读取，升级自动清理旧版平铺子技能）；**内置开箱即用的 Codex Desktop 6/6 完整会话桥接预设**（`agent_bridges/codex.py`，桌面会话内运行自动通过内置 Desktop MCP 解锁状态巡检、IDLE 唤醒、保底大脑、安全归档、增量日志监控与原生子 Agent 等租，首次在桌面内注册/申请租约时自动同步守护进程管道上下文）；同时保留 [AGENT_BRIDGE_CONTRACT.md](plugins/ra-task-pipeline/AGENT_BRIDGE_CONTRACT.md) 6 项意图契约供其他任意 Agent 通过 `--skills-dir` + `agent_bridges/<agent>.py` 独立接入，升级永不覆盖个人修改。

---

## 快速上手（3 分钟安装）

### 方式 1：可视化独立桌面窗（零依赖、无黑框、不污染浏览器历史记录，推荐）
**安装器**与**日常看门狗监控台**为彻底分离的两个独立入口，均自动使用系统预装 Edge/Chrome 的 **`--app` 独立桌面窗 + 临时隔离 `--user-data-dir`**（零浏览器历史污染，双击走 `pythonw.exe` 无残留黑框，关闭窗口自动停服并清理临时目录）：

1. **安装 / 升级 / 卸载 / 体检向导**：双击仓库根目录的 **`install_gui.bat`**（或运行 `py -3 gui.py` / `py -3 install.py gui`）
   - **免手装 Python（零外溢私有隔离兜底）**：`install_gui.bat` 启动前会自动探测本机 Python 3.10+（及内置 `sqlite3`）；若同事本机未装 Python 或版本不符，会自动拉取官方绿色版 Python 3.12.10（约 11 MB，SHA-256 校验）解压至 `%LOCALAPPDATA%\ra-task-pipeline\python\` 并**仅限本流水线使用**（绝不修改 `PATH`、绝不写注册表、绝不覆盖或影响本机其他 Python），同时在安装向导顶部显示明确提示，后续 Sidecar / Hook / Skills / 监控台全链路自动绑定到此私有运行时；
   - 自动探测本机环境与 `Binaries\Win64\` 最新 UE 构建方式；
   - 选中 **AGY** 时动态展开可选的 `feishu-bridge` 飞书 Bot 远程控制配置（含活跃长连接冲突预警）；
   - 选中 **Codex** 时自动部署内置 **Codex Desktop 6/6 完整会话桥接预设**（`agent_bridges\codex.py`）、Standalone 独立守护进程与“创建桌面监控快捷方式”选项；
   - 内置 **环境体检 (Doctor)** 页签（支持 `--live` 实测在线鉴权）与安全卸载区域。
2. **独立看门狗 / 协调器实时监控面板**（装完后脱离本仓库独立使用）：
   - **安装目录快捷入口**：
     - 非 AGY：`%USERPROFILE%\.ra-task-pipeline\monitor.bat`（同目录还自动生成 `daemon_start.bat` / `daemon_stop.bat` / `daemon_status.bat`）
     - AGY：`%USERPROFILE%\.gemini\config\plugins\ra-task-pipeline\monitor.bat`
     - 若安装时勾选了桌面快捷方式（或传 `--desktop-shortcut`），可直接双击桌面 **`RA Coordinator Monitor`** 图标；
   - **仓库内直达入口**：也可直接双击仓库根目录 **`monitor_gui.bat`**（或运行 `py -3 install.py monitor`）；
   - 实时可视化展示 Standalone 守护进程或 AGY Sidecar 的存活心跳、UE Editor 进程遥测、活跃租约/排队与一键撤销、跨会话拟改文件冲突预警、事件时间线及 `coordinator.log` 日志尾部。
3. **一键终端体检**：双击仓库根目录 **`doctor.bat`** 即可直接执行在线体检。

### 方式 2：交给你的 AI Agent 自动引导安装
把本仓库路径发给你的 Antigravity 或 Codex（或任意支持 Skills 的 Agent），直接说：
> “请阅读 `BOOTSTRAP_SKILL.md`，帮我探测本机环境并安装配置 ProjectRA 研发流水线。”

### 方式 3：命令行一键安装

```powershell
# 1. 只读探测本机环境（Python / Zero 路径 / 已装 Agent / 凭据 / feishu-cli）
py -3 install.py probe

# 2. 按需安装（自动保留已有 config.json，绝不覆盖个人配置）
# AGY + 单向飞书通知（推荐默认，不与已有飞书 Bot 抢长连接）
py -3 install.py install --agent agy --feishu-mode notify --owner-open-id "ou_xxx"

# AGY + 飞书双向遥控（使用独立 Bot profile 防冲突）
py -3 install.py install --agent agy --feishu-mode bridge --bridge-profile "agy-bot" --owner-open-id "ou_xxx"

# AGY 或非 AGY 纯本地无飞书模式
py -3 install.py install --agent auto --feishu-mode none

# Codex（仅暴露单一显式入口 ~/.codex/skills/ra-task-flow + 专属 agent_bridges/codex.py + 可选 standalone 守护进程）
py -3 install.py install --agent codex --feishu-mode notify --with-standalone-daemon

# 3. 体检核验（加 --live 顺带实测 Jira/Jenkins whoami）
py -3 install.py doctor --live
```

### 日常升级
```powershell
git pull
py -3 install.py update --agent agy    # 或 codex；保留所有本机 config.json、agent_bridges/*.py 与凭据
```

---

## 仓库结构

| 路径 | 职责 |
| --- | --- |
| `install_gui.bat` / `gui.py` | 零依赖独立安装器 WebGUI（启动前经 `scripts/ensure_python.ps1` 自动探测/按需拉取零外溢私有 Python 3.12；无黑框 `--app` 窗口，零历史污染） |
| `scripts/ensure_python.ps1` | Windows 原生 PowerShell 引导器：探测合规 Python 3.10+ + `sqlite3`，不符时自动拉取 SHA-256 校验的私有隔离 Python 3.12（支持 `RA_PYTHON_LOCAL_ZIP` 离线包，绝不改 PATH/注册表） |
| `monitor_gui.bat` | 零依赖独立看门狗监控面板入口（直连 `coord_dashboard.py`，安装后也可直接双击安装目录 `monitor.bat` 或桌面快捷方式） |
| `doctor.bat` | 一键命令行环境体检入口（默认执行 `install.py doctor --live`） |
| `install.py` | 跨 Agent 幂等安装/升级/环境探测/健康体检/卸载 CLI（零第三方依赖；支持 `install.py gui` / `install.py monitor` / `--desktop-shortcut`） |
| `BOOTSTRAP_SKILL.md` | 给任意 AI Agent 阅读的 4 步互动装机引导 Skill |
| `plugins/ra-task-pipeline/` | 核心交付流水线插件（8 个渐进式披露 Skills + `scripts/` 含独立看板 `coord_dashboard.py` + `coordinator` Sidecar/Standalone Daemon + `PreToolUse` Hook） |
| `plugins/feishu-bridge/` | AGY 可选伴生插件：飞书 Bot 双向远程遥控与实时回复转发 |

---

## 已有 `feishu-cli` / 已有飞书 Bot 兼容与安装说明

`feishu-cli` 来自开源项目 [riba2534/feishu-cli](https://github.com/riba2534/feishu-cli)（本仓库不直接打包二进制 `.exe`，按需探测复用）：

- **尚未安装 `feishu-cli` 时**：
  - 方式 A（推荐）：从 [GitHub Releases](https://github.com/riba2534/feishu-cli/releases) 下载 `windows-amd64` 压缩包，解压 `feishu-cli.exe` 放入 `%USERPROFILE%\.local\bin\` 并加入 `PATH`；
  - 方式 B（已有 Go）：`go install github.com/riba2534/feishu-cli@latest`；
  - 首次初始化：`feishu-cli config create-app --save` + `feishu-cli auth login`（已有 `feishu-cli` 的同事可跳过，直接复用现有配置或用 `feishu-cli profile add` 新增独立 profile）。

| 飞书档位 (`--feishu-mode`) | 行为 | 是否与已有飞书 Bot 冲突 |
| --- | --- | --- |
| `none` | 完全关闭飞书通知，纯本地运行 | 否（无需 `feishu-cli`） |
| `notify`（默认） | 读文档 + 关键节点单向推送，支持空 profile（旧单布局/当前 active）或指定 `--feishu-profile` | **否**（纯 REST API，不连 WebSocket） |
| `bridge`（仅 AGY） | 开启 `feishu-bridge` 长连接双向遥控 | 需使用**独占 Bot 的 profile**（`install.py` 会自动探测活跃 `event consume` 防止双 Bot 抢消息） |

---

## 个人可调配置项（`config.json`，升级永不覆盖）

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `project_root` / `engine_root` | `C:\Zero` / `""` | Zero 工作区与可选引擎源码目录（排除根因修改范围） |
| `ue_build_config` | `""` | 可选偏好构建目标（如 `DebugGame` / `Development`）；留空时自动从 `<project_root>\Binaries\Win64\` 最新 `.target`/`.modules`/DLL 推断 |
| `require_pie_visual_evidence` | `true` | 提交前是否强制要求 PIE 验收截图（`true`：任务目录 `after/` 或 `rounds/` 缺截图且未注明非 PIE 原因时直接拦截，防 AI 跳过实机验证；`false`：缺截图不拦截，仅打印提醒，适合纯逻辑/单测任务） |
| `jira_non_technical_comment_policy` | `true` | 是否在 `BUILD_PASSED` 要求起草面向测试/策划的去技术化评论 |
| `archive_doc_dir` | `""` | 可选个人技术留档目录（如 `.History`），默认留空不强制要求 |
| `standalone_daemon_autostart` | `true` | 非 AGY 模式下，首次 `ra_coord.py register/acquire` 时自动懒拉起独立守护进程 |
| `agent_bridges` / `default_agent_bridge` | `{}` / `""` | 多 Agent 独立会话桥接映射（`{"codex": [...], "claude": [...]}`）与默认桥接名；留空时自动热发现 `<core_root>/agent_bridges/<agent>.py`，AGY 默认用内置 `AgySessionBridge`（详见 [AGENT_BRIDGE_CONTRACT.md](plugins/ra-task-pipeline/AGENT_BRIDGE_CONTRACT.md)） |
| `agent_bridge_cmd` | `[]` | 向下兼容的旧版单桥接命令数组（当未按 `agent_bridges` 配置时作为全局默认兜底） |
| `feishu_notify_enabled` / `feishu_profile` / `owner_open_id` | `true` / `""` / `""` | 飞书单向通知总开关、profile（空值走 active/旧布局）与接收人 |
| `feishu_bridge` → `ra_pipeline.default_model` | `"inherit"` | 手机端 `/ra` 新建会话默认模型（可在个人 `bridge/config.json` 覆盖） |

---

## 可选外部服务配置（Jira 与 Jenkins）

本仓库不硬编码任何内部 Jira / Jenkins 服务地址，均可直接在 `install_gui.bat` 的「Jira 与 Jenkins 服务接入」卡片填写，或通过本机用户目录凭据文件配置（均**选填**；未配置时仅跳过 Jira/Jenkins 自动化并在调用时提示补填，不影响本地代码排查、PIE 验证与看门狗）：

- **Jira (`%USERPROFILE%\.jira\credentials.json`)**：只需提供 **Jira 主页地址 (`url`)** 与 **Personal Access Token (`token`)**。工具会自动从本地工程工作区发现底层的内网 API / SSO 代理通道（如 ProjectRA 工程内的 `Tools/Scripts/*jira*.py`），其他标准 Jira 则自动按主页推导直连 REST API v2（`<url>/rest/api/2`），无需手动配置底层接口或代理。
- **Jenkins (`%USERPROFILE%\.jenkins\credentials.json`)**：只需提供 **Jenkins 主页地址 (`url`)**（可从工程工作区自动发现）、**用户名 (`user`)** 与 **API Token (`token`)**（或设置环境变量 `JENKINS_URL` / `JENKINS_USER` / `JENKINS_API_TOKEN`）。
