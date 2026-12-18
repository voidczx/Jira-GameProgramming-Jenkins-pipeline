# Agent Session Bridge 意图与执行契约 (`AGENT_BRIDGE_CONTRACT.md`)

> **面向宿主 AI Agent 的自补全规范**：`ra-task-pipeline` 协调器保持**唯一一套完整调度与看门狗流程**（不再为非 AGY 裁剪保底大脑、自动唤醒或自我归档）。看门狗不预设任何特定 Agent 的 CLI 形态或能力边界——所有与宿主 Agent 会话交互的操作均通过下述**「自然语言意图 → 标准 JSON 执行接口」**完成，由你（当前宿主 Agent）按自身当前版本的真实能力自行补足。

---

## 1. 接入位置与升级安全

- **默认位置**：安装器首次安装时会在 `<core_root>/agent_bridge.py`（非 AGY 默认 `%USERPROFILE%\.ra-task-pipeline\agent_bridge.py`）生成一份模板文件。
- **升级永不覆盖**：后续执行 `install.py update` 时，**绝不会覆盖**你已补全的 `agent_bridge.py`。
- **任意语言自定义**：如需使用 Node / PowerShell / Go / 独立二进制替代 Python，可在 `<core_root>/config.json` 中配置：
  ```json
  "agent_bridge_cmd": ["pwsh", "-File", "C:\\path\\to\\my_bridge.ps1"]
  ```
- **热生效**：修改 `agent_bridge.py` 后，运行中的看门狗会在 15 秒内按文件 `mtime` 自动重新探测能力，无需重启。
- **单项优雅降级**：6 项意图彼此独立——**你能安全实现几项就实现几项**；未实现的意图保持返回 `{"ok": false, "supported": false}`，看门狗会自动将对应环节降级为飞书提醒 / 看板提示，绝不影响其他已实现的能力。

---

## 2. 传输协议

- 每次调用：看门狗通过 **stdin** 传入单条 UTF-8 JSON 对象（含 `"action"` 与 `"cwd"`），桥接器向 **stdout** 输出单条 UTF-8 JSON 对象后退出（退出码 `0` 表示正常返回，包括 `supported: false`；非 `0` 表示执行异常）。
- **禁止**在 stdout 混入彩色转义码或提示日志（调试日志请输出到 `stderr`）。
- **严禁**回显或记录任何用户 Token / Secret。

---

## 3. 能力声明 (`describe`) 与 6 个标准意图

### 0) `describe` — 声明本桥接器已实现的能力位
- **自然语言意图**：告诉看门狗、流程脚本 (`ra_flow.py`) 和监控看板 (`coord_dashboard.py`) 当前宿主 Agent 名称、已启用哪几项能力，以及 `send_message` 是否支持向运行中会话安全热插队（`live_steer`）。
- **输入**：`{"action": "describe", "cwd": "<project_root>"}`
- **输出**：
  ```json
  {
    "ok": true,
    "agent": "<your-agent-name>",
    "live_steer": false,
    "capabilities": {
      "inspect_session": false,
      "list_sessions": false,
      "send_message": false,
      "create_session": false,
      "archive_session": false,
      "read_transcript_delta": false
    },
    "notes": "可选：简要说明当前环境限制或生效配置"
  }
  ```

---

### 1) `inspect_session` — 查询单个会话的实时运行态
- **自然语言意图**：看门狗需要知道指定 `conv_id` 此刻是**正在运行 (`RUNNING`)**、**已空闲 (`IDLE`)**、**卡在人工审批/交互提问 (`WAITING_APPROVAL`)**，还是**已归档/关闭 (`ARCHIVED`)**，以及它的标题和当前步数。用于：防并发误接管、持锁空睡检测、空转步数检测、归档前等空闲、以及保底大脑退役判断。
- **输入**：`{"action": "inspect_session", "conv_id": "<id>", "cwd": "<project_root>"}`
- **输出**：
  ```json
  {
    "ok": true,
    "supported": true,
    "conv_id": "<id>",
    "run_state": "RUNNING",
    "archived": false,
    "title": "会话标题",
    "step_count": 42,
    "waiting": null
  }
  ```
  - 当会话正等待人类点审批/回答卡片时，`run_state` 可为 `"WAITING_APPROVAL"` 并返回 `"waiting": {"key": "<唯一等待标识>", "kind": "<approval|question>"}`。

---

### 2) `list_sessions` — 列举当前工作区近期会话（可选）
- **自然语言意图**：看门狗排查未登记 Editor 占用（`inspect-occupant`）或巡检审批卡顿超时时，批量列出当前工作区近期活跃会话及其等待态。
- **输入**：`{"action": "list_sessions", "cwd": "<project_root>", "include_archived": false, "limit": 50}`
- **输出**：
  ```json
  {
    "ok": true,
    "supported": true,
    "sessions": [
      {
        "conv_id": "<id>",
        "title": "会话标题",
        "run_state": "IDLE",
        "archived": false,
        "step_count": 12,
        "waiting": null
      }
    ]
  }
  ```

---

### 3) `send_message` — 向已有会话投递协调指令 / 唤醒轻推
- **自然语言意图**：当某任务排队拿到 Editor/PIE 租约、持租约空睡超时、忘设定时器落入 IDLE，或需要给复用中的保底大脑追加新事件时，看门狗将一段指令文本 `text` 投递进指定 `conv_id` 会话唤醒它继续推进。
- **安全红线**：
  - 若你的 Agent 命令行在目标交互式 TUI 会话**仍在运行时**外部 resume 会导致分叉或竞态，务必在 `describe` 中声明 `"live_steer": false`，并在本函数中先确认目标会话已空闲/安全可投递；若此刻不安全，返回 `{"ok": false, "supported": true, "error": "session busy in interactive TUI"}`（看门狗会自动回退飞书提醒而不会破坏现场）。
  - 严禁未经用户明确授权私自附加绕过沙箱/审批的高危参数。
- **输入**：`{"action": "send_message", "conv_id": "<id>", "text": "<directive>", "steer": true, "cwd": "<project_root>"}`
- **输出**：`{"ok": true, "supported": true, "delivered": true, "detail": ""}`

---

### 4) `create_session` — 拉起新会话（用于懒拉起保底 Manager Agent）
- **自然语言意图**：当出现确定性脚本无法自动化解的跨会话文件冲突、Editor 拓扑冲突或疑似死循环时，看门狗按单例模式懒拉起一个新会话作为保底 Manager Agent（传入初始排查指令 `prompt_text`、标题 `title`、工作目录 `cwd` 与模型偏好 `model`），并记录返回的 `conv_id` 供后续事件复用及事后自动退役。
- **安全红线**：新会话必须在非阻塞后台或独立任务中启动，并遵守用户本机的沙箱与审批策略；不要长时间阻塞看门狗主循环（建议在拿到 `conv_id` 后尽快返回，或在 60 秒内返回）。
- **输入**：
  ```json
  {
    "action": "create_session",
    "cwd": "<project_root>",
    "title": "[RA Manager] 批处理保底调度",
    "model": "pro",
    "prompt_text": "...",
    "tags": ["ra-manager"]
  }
  ```
- **输出**：`{"ok": true, "supported": true, "conv_id": "<new_session_id>"}`

---

### 5) `archive_session` — 非破坏性归档 / 关闭已收尾会话
- **自然语言意图**：当用户二次确认任务收尾归档（`ra_coord.py archive-session`）或保底 Manager Agent 完成本批协调且安静到期退役时，将该会话归档收口（隐藏出活跃列表、不删除历史记录）。
- **安全红线**：**禁止**调用不可逆的“彻底删除历史/清空工程数据”命令来冒充归档；如果当前 Agent 确实没有非破坏性归档接口，保持 `"archive_session": false` 即可。
- **输入**：`{"action": "archive_session", "conv_id": "<id>", "reason": "任务完成并经用户确认归档", "cwd": "<project_root>"}`
- **输出**：`{"ok": true, "supported": true}`

---

### 6) `read_transcript_delta` — 增量读取会话执行轨迹
- **自然语言意图**：看门狗定期从上次字节偏移 `offset` 往后增量读取会话记录，以便在看门狗内部统一检测：禁止的离线 `.uasset` 二进制解析、漏设唤醒定时、上下文压缩失忆循环、有效代码写入进展（防误杀正常开发会话）与后台任务静默超时。
- **初始对齐约定**：当输入 `"offset": -1`（或 `"seek_end": true`）时，仅返回当前日志尾字节偏移 `new_offset`（`events: []`），用于中途入线时跳过历史旧账。
- **输入**：`{"action": "read_transcript_delta", "conv_id": "<id>", "offset": 0, "seek_end": false, "cwd": "<project_root>"}`
- **输出（两种写法任选其一）**：
  - **方式 A（推荐，返回标准化事件，所有看门狗规则由协调器统一判定）**：
    ```json
    {
      "ok": true,
      "supported": true,
      "new_offset": 24576,
      "events": [
        {"role": "tool_call", "tool_name": "exec", "command": "...", "target_path": "", "text": "", "step_index": 12, "ts": 1700000000.0},
        {"role": "assistant", "text": "等待 30 秒后查看结果", "had_tools": false, "step_index": 13, "ts": 1700000005.0}
      ]
    }
    ```
  - **方式 B（极简捷径，直接返回该会话本地日志文件路径，由协调器通用扫描器增量读取）**：
    ```json
    {
      "ok": true,
      "supported": true,
      "transcript_path": "C:/Users/.../session.jsonl"
    }
    ```

---

## 4. 自补全与自验工作流（供目标 Agent 执行）

当你作为宿主 Agent 首次部署或希望补全本机桥接能力时，按以下 3 步执行：
1. **探测自身真实能力**：检查你当前环境的 CLI 子命令、会话 ID 环境变量、本地会话存储路径与归档/恢复行为（不要凭记忆猜测，实际跑 `--help` 核实）。
2. **编辑 `<core_root>/agent_bridge.py`**：仅实现你核实可安全工作的意图，把 `AGENT_NAME` 改为你的名称，并在 `CAPABILITIES` 中把对应项置为 `True`（对写操作/高风险动作先向用户说明策略并获确认）。
3. **运行内置自检**：
   ```powershell
   $COORD = "$env:USERPROFILE\.ra-task-pipeline\scripts\ra_coord.py"
   py -3 $COORD bridge-status
   py -3 $COORD bridge-test --conv-id "<你的当前会话ID>"
   ```
   确认 `describe` 及已实现的只读意图均返回 `PASS`，且监控看板（`monitor.bat`）正确亮起对应能力绿灯。
