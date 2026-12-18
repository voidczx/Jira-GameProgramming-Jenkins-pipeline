# RA Task Delivery Pipeline (`ra-task-pipeline` v2.0.0)

Self-contained ProjectRA / Zero delivery plugin consolidating the end-to-end delivery toolchain into one toggleable unit with strict progressive disclosure, deterministic resource coordination (`agy` Sidecar or `standalone` daemon), and a PreToolUse safety guard (AGY & Claude Code).

## Bundled Components

### Skills (7)
- **`ra-task-flow`** (`/ra-task-flow`, explicit-invocation only): Thin progressive-disclosure state-machine router (~70 lines) indexing six on-demand `references/` playbooks (`phase-0-1-intake-and-handoff`, `phase-2-coordination-and-guard`, `phase-3-4-delivery-and-watch`, `phase-5-closeout-and-cleanup`, `feishu-escalation`, and `manager-agent-runbook`).
- **`jira-ra-ops`**: ProjectRA Jira REST API v2 read, guarded write, and lossless binary attachment download (`download-attachment` & `download-issue-attachments` via FaaS `arraybuffer` + `Range` chunks + non-HTML magic check + `--skip-existing`).
- **`jenkins-ra-ops`**: ProjectRA Jenkins inspect, stage-node diagnose, and guarded build/rebuild CLI (`skills/jenkins-ra-ops/scripts/jenkins_ra.py`).
- **`feishu-content-reader`**: Read-only Feishu docx, wiki, bitable (`base/v3`), sheet, and attachment exporter via `feishu-cli` (uses active profile or configured `feishu_profile`).
- **`agent-bugfix-verification`** (explicit-invocation only): Unreal PIE defect reproduction, before/after burst capture, `.BugFix/<slug>/` workspace inheritance, signal-based anti-spin rules, and same-turn `schedule` discipline.
- **`agent-feature-verification`** (explicit-invocation only): Unreal PIE requirement AC matrix, multi-round fail-fix-reverify, `.RuntimeVerification/<slug>/` workspace inheritance, and same-turn `schedule` discipline.
- **`ra-coordinator-control`**: Inspects and maintains the local Coordinator Sidecar (active tasks, declared file scopes & overlaps, Editor/PIE leases & queue, watchdog events, manual revoke & Manager retirement).

### Coordinator Sidecar (`sidecars/coordinator/`)
- **`RA Task Coordinator`** (`sidecar.json`): Zero-token persistent control plane over shared SQLite WAL (`sidecar_data/ra-task-pipeline/coordinator/data/coordinator.sqlite`).
  - Reconciles live UE Editor processes (`agent_rhi_pool` vs `user_interactive`) via `Get-ProjectRAEditorEnvironment.ps1`.
  - Promotes queued 3-tier leases (`READ_ONLY_MCP` / `PIE_EXCLUSIVE` / `EXCLUSIVE_SHUTDOWN_BUILD`) using warm-Editor-first ordering with starvation prevention and auto-wakes newly granted waiter sessions.
  - Runs 0-token anti-stall watchdog (auto-nudges silent-IDLE / missed-`schedule` sessions, sends deduped Feishu `DECISION` on stale `waitingSteps`, catches offline `.uasset` parsing and compaction/step spin loops).
  - Controls a **lazy-wake singleton Fallback Manager Agent**: spawned ONLY when deterministic scripts encounter an unresolvable conflict/anomaly, and **automatically archived & retired** once the batch settles (all tasks closed or waiting on user + empty leases/queue).
  - Processes user-confirmed **post-IDLE worker session archival** (`session_archive_requests`) via `ConversationService/UpdateConversation(archived=true)` once unbound tasks settle to `RUN_STATE_IDLE`.

### PreToolUse Hook (`hooks.json` + `scripts/coord_hook.py`)
- Fast-path `allow` (<10 ms) for non-pipeline conversations when no exclusive pipeline lease conflicts exist.
- Hard-blocks registered pipeline tasks from unleased PIE/mutating `ue-mcp` calls, offline `.uasset`/`.umap` binary parsing, and unleased `UnrealEditor` kills or `ZeroEditor` UBT builds. Fail-open on unexpected errors.

### Shared Pipeline Scripts (`scripts/`)
- `ra_flow.py`: Unified checkpoint & directive driver (`checkpoint --code ...` / `status` / `codes`, including `TASK_ABORTED`) that atomically syncs `_pipeline/state.json`, `TIMELINE.md`, and `coordinator.sqlite`, enforces phase gates, auto-releases leases on blockers/decisions/aborts, dispatches tiered `feishu_notify.py` messages without duplicate daemon pushes, and returns deterministic `next_instruction` directives (root-cause layer check, proactive Jira Preflight, and post-closeout archival) to Worker sessions.
- `task_workspace.py`: `.BugFix/<slug>/` & `.RuntimeVerification/<slug>/` ledger, V1→V2 `takeover` (updates `conversation_id` with active-owner guard & history), `find`/`list` including bare `UNTRACKED_EXISTING` dirs, `inventory`, and whitelist-safe `cleanup`.
- `jira_query.py`: Zero-token pure-Python Jira query helper (`list` / `issue`, reusing `jira_api.py` without duplicating secrets) enriched with read-only `coordinator.sqlite` active-task/lease status and local `.BugFix/` / `.RuntimeVerification/` workspace discovery; used by CLI and `feishu-bridge`'s `/jira` & `/ra` commands.
- `ra_coord.py`: Atomic SQLite CLI for `register`, `heartbeat`, `set-phase`, `declare-files`, `acquire`, `renew`, `release`, `editor-register`, `escalate`, `unregister`, `archive-session`, and `board`.
- `feishu_notify.py`: Tiered Feishu alerts (`DECISION`, `BLOCKER`, `MILESTONE`) with event-level dedup and `feishu-bridge` watch detection.
- `jenkins_watch.py`: Zero-token background `RA/Editor` watcher with post-commit settle, in-flight dual coverage verification, `SKIP_FETCH_ENGINE=true` rebuild preview (`exit 4`) or opt-in auto-rebuild, and `diagnose` capture on failure.

## Notes
- Enable the `RA Task Coordinator` Sidecar from `[Open Automations Dashboard](sidecar://dashboard)` (even while off, `ra_coord.py` and `coord_hook.py` still enforce atomic SQLite leasing and hard guards).
- Never commit `config.json`, `.BugFix/`, or `.RuntimeVerification/` to SVN.
- When syncing updates to `agent-bugfix-verification` or `agent-feature-verification` back into `C:\Zero\.agents\skill-library\` for SVN team submission, restore the relative `../../../Plugins/GameFeatures/AgentRuntimeVerification/Docs/...` links.
