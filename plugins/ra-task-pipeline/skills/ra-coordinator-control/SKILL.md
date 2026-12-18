---
name: ra-coordinator-control
description: >-
  Inspect and manage the local ra-task-pipeline Coordinator Sidecar / Standalone
  Daemon (active pipeline tasks, declared edit file scopes and overlaps, UE
  Editor/PIE leases and queue, watchdog events, manual lease revocation,
  fallback Manager Agent retirement) and configure or self-bootstrap the host
  Agent's Session Bridge (AGENT_BRIDGE_CONTRACT.md / agent_bridges/<agent>.py).
  Use when the user asks about RA pipeline coordinator status, who holds the
  Editor/PIE lock, cross-task file conflicts, Sidecar diagnostics, or connecting
  Codex / another AI Agent to the Coordinator's session-control bridge.
---

# RA Task Coordinator Control (`ra-coordinator-control`)

Inspects or maintains the local `ra-task-pipeline/coordinator` Sidecar and shared SQLite coordination board without modifying any code workspace.

## Helper CLI

```powershell
$COORD  = "$env:USERPROFILE\.gemini\config\plugins\ra-task-pipeline\scripts\ra_coord.py"
$DAEMON = "$env:USERPROFILE\.gemini\config\plugins\ra-task-pipeline\sidecars\coordinator\main.py"

# 1. 查看全局态势（活跃任务、拟改文件与冲突、UE Editor 进程、租约持有者、排队队列、保底大脑状态）
py -3 $COORD board
py -3 $COORD board --json --events 20

# 2. 查看 Sidecar 状态与路径 / 手动执行单次巡检
py -3 $DAEMON --status
py -3 $DAEMON --once

# 3. 人工应急与会话归档操作（仅在用户明确要求或二次确认后执行）
py -3 $COORD release --task-id "<slug>" --revoke --promote-now --note "manual revoke"
py -3 $COORD archive-session --task-id "<slug>" --reason "用户确认归档已完成/终止的任务会话"   # 默认空闲后由守护进程通过 Agent Session Bridge 自动归档；--now 可立即归档其他已空闲会话
py -3 $DAEMON --retire-manager   # 强制归档并退役当前保底 Manager Agent

# 4. Agent Session Bridge 能力查看与自检（支持单机多 Agent 独立接入）
py -3 $COORD bridge-status                         # 查看全部已注册 Agent 桥接及 6 项标准意图启用状态
py -3 $COORD bridge-status --agent "<agent_name>"  # 查看指定 Agent（如 codex / claude / agy）
py -3 $COORD bridge-test --agent "<agent_name>" --conv-id "<session_id>"   # 只读契约自验（不触发写入）
```

## 接入 / 自补全宿主 Agent 会话桥接（非 AGY）

当用户要求“调研并接入协调器会话桥接 / 解锁唤醒、保底大脑或会话归档能力”时，严格按两步执行：
1. **只读调研并先请用户确认**：阅读安装目录下的 `AGENT_BRIDGE_CONTRACT.md` 与当前 Agent 专属骨架 `agent_bridges/<agent>.py`；实测本机当前 Agent CLI 的 `--help` 子命令、会话 ID 环境变量与本地会话日志存储（严禁读取或回显任何 Token/Secret），逐项评估 6 个标准意图的可行性与安全边界（如 `LIVE_STEER` 与沙箱策略），汇报给用户确认后再改代码。
2. **仅补全专属桥接并自检**：只修改当前 Agent 专属的 `agent_bridges/<agent>.py`（勿改动核心协调器或其他 Agent 的桥接文件），完成后运行上方 `bridge-status --agent <agent>` 与 `bridge-test --agent <agent> --conv-id "<session_id>"` 验证并汇报结果。

## References & Diagnostics

- **Worker 侧完整协调与租约协议**：[references/coordinator-protocol.md](references/coordinator-protocol.md)（`ra-task-flow`、`agent-bugfix-verification`、`agent-feature-verification` 共用真源）。
- **Agent Session Bridge 意图契约（多 Agent 独立自补全指南）**：安装目录下的 `AGENT_BRIDGE_CONTRACT.md` 与各 Agent 专属桥接 `agent_bridges/<agent>.py`（升级永不覆盖，看门狗按文件 `mtime` 自动热发现与重载；也支持在 `config.json` 的 `agent_bridges` 字典中按 Agent 指向任意语言桥接命令）。
- **Runtime data**: `%USERPROFILE%\.gemini\antigravity\sidecar_data\ra-task-pipeline\coordinator\data\` (`coordinator.sqlite`, `logs/coordinator.log`, `batch_history/*.json`; standalone mode uses the configured `coordinator_db_path`).
- **Check live Sidecar process**:
  ```powershell
  Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' -and $_.CommandLine -match 'ra-task-pipeline\\sidecars\\coordinator' } | Select-Object ProcessId, Name, CommandLine
  ```
- Never hand-edit `~/.gemini/config/config.json`; to enable/disable the plugin or toggle the `RA Task Coordinator` Sidecar, direct the user to `[RA Task Delivery Pipeline](customization://ra-task-pipeline)` and `[Open Automations Dashboard](sidecar://dashboard)`.
