---
name: ra-coordinator-control
description: >-
  Inspect and manage the local ra-task-pipeline Coordinator Sidecar (active
  pipeline tasks, declared edit file scopes and overlaps, UE Editor/PIE leases
  and queue, watchdog events, manual lease revocation, and fallback Manager
  Agent retirement). Use when the user asks about RA pipeline coordinator
  status, who holds the Editor/PIE lock, cross-task file conflicts, or Sidecar
  diagnostics.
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
py -3 $COORD archive-session --task-id "<slug>" --reason "用户确认归档已完成/终止的任务会话"   # 默认空闲后由 Sidecar 自动归档；--now 可立即归档其他已空闲会话
py -3 $DAEMON --retire-manager   # 强制归档并退役当前保底 Manager Agent
```

## References & Diagnostics

- **Worker 侧完整协调与租约协议**：[references/coordinator-protocol.md](references/coordinator-protocol.md)（`ra-task-flow`、`agent-bugfix-verification`、`agent-feature-verification` 共用真源）。
- **Runtime data**: `%USERPROFILE%\.gemini\antigravity\sidecar_data\ra-task-pipeline\coordinator\data\` (`coordinator.sqlite`, `logs/coordinator.log`, `batch_history/*.json`; standalone mode uses the configured `coordinator_db_path`).
- **Check live Sidecar process**:
  ```powershell
  Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' -and $_.CommandLine -match 'ra-task-pipeline\\sidecars\\coordinator' } | Select-Object ProcessId, Name, CommandLine
  ```
- Never hand-edit `~/.gemini/config/config.json`; to enable/disable the plugin or toggle the `RA Task Coordinator` Sidecar, direct the user to `[RA Task Delivery Pipeline](customization://ra-task-pipeline)` and `[Open Automations Dashboard](sidecar://dashboard)`.
