---
name: feishu-bridge-control
description: >-
  Inspect and manage the local feishu-bridge Sidecar (status, active attached
  conversation, watched conversations, storage usage, and retention GC) from
  any Antigravity conversation. Use when the user asks about the Feishu Bot
  bridge status, logs, watched sessions, or cleanup.
---

# Feishu Bridge Control (`feishu-bridge-control`)

Inspects or maintains the local `feishu-bridge` Sidecar without touching any
code workspace.

## Helper CLI

```powershell
$BRIDGE = "$env:USERPROFILE\.gemini\config\plugins\feishu-bridge\sidecars\bridge\main.py"
py -3 $BRIDGE --status          # Show active session, watched conversations, projects, and storage
py -3 $BRIDGE --gc --dry-run    # Preview retention cleanup (attachments, logs, SQLite audits)
py -3 $BRIDGE --gc              # Execute retention cleanup now
```

## Diagnostics

- **Runtime data**: `%USERPROFILE%\.gemini\antigravity\sidecar_data\feishu-bridge\bridge\data\` (`main.py --status` prints the exact active path).
- **Daemon log**: `<data_dir>\logs\bridge.log` (rotating 10 MB × 5).
- **Check live process**:
  ```powershell
  Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python|feishu-cli' -and $_.CommandLine -match 'feishu-bridge|event consume' } | Select-Object ProcessId, Name, CommandLine
  ```
- Never hand-edit `~/.gemini/config/config.json`; to enable/disable the plugin
  or Sidecar, direct the user to `[Feishu Bridge](customization://feishu-bridge)`
  and `[Open Automations Dashboard](sidecar://dashboard)`.
