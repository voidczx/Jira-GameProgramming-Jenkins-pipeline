# Feishu Bridge (`feishu-bridge`)

Cohesive Antigravity plugin that turns your personal Feishu Bot into a cross-device bridge to your local Antigravity instance.

## Components
- **Sidecar (`sidecars/bridge`)**: Persistent WebSocket listener (`feishu-cli event consume im.message.receive_v1`, with optional `--profile <name>`) + real-time `transcript.jsonl` watcher + daily retention GC.
- **Skill `feishu-docs-reader`**: Read Feishu Docs, Wikis, embedded images/boards, and message attachments via `feishu-cli`.
- **Skill `feishu-bridge-control`**: Inspect bridge status, watched conversations, and trigger retention GC from any desktop conversation.
- **Rule `rules/AGENTS.md`**: Teaches Antigravity how to handle Feishu-bridged screenshots, attachments, and Feishu doc URLs.

## Quick Commands in Feishu Bot DM (0 Token)
- `/help` — Full command directory
- `/status [num|id]` — Global account quota/TokenUsage, active session ContextWindow/TokenUsage, watched sessions, and waiting cards
- `/list [N]` / `/list archived [N]` — List active or archived Antigravity conversations
- `/tail [num|id] [N]` / `/tail doc [doc_num|latest|all]` — Inspect recent replies or resend Plan / Artifact summary + `.md` attachment (watched sessions auto-push new/updated artifacts)
- `/use <num|id>` / `/unuse [-u]` — Attach/detach active conversation (auto-watches on attach)
- `/new [title][:: first_prompt]` — Create a new conversation in the active project and auto-attach + watch
- `/watch [num|id]` / `/unwatch <num|id|all>` — Subscribe/unsubscribe live replies from running conversations
- `/stop [num|id|all] [tree|kill]` — Interrupt a running or card-blocked session
- `/steer <text>` / `/queue <text>` / `/mode [steer|queue]` — Inject mid-turn steering, queue until idle, or toggle default mode
- `/pending [num|id]` / `/ans <reply>` / `/approve [once|session|workspace]` / `/deny [reason]` — Inspect and respond to `ask_question`, command, or permission cards
- `/archive <num|id>` / `/unarchive <num|id>` / `/rename <num|id> <title>` — Organize conversations (archiving either via `/archive` or externally in Desktop auto-clears watch & lock)
- `/proj [name|num]` / `/model [inherit|flash_lite|flash|pro]` / `/gc [dry-run|run]` — Project, model, and local storage/cleanup management
- `/jira [mine|related|all|reported|watched|RA-KEY|keyword]` / `/jira info <num|key>` — 0-Token Jira query via `ra-task-pipeline`'s `jira_query.py`, annotated with live coordinator/workspace status and cached `1..N` index
- `/ra [--force] [--bg] [--model <m>] <num|RA-KEY|URL> [extra_note]` — One-command launcher that validates the Jira key (0 Token), guards against duplicate active sessions, creates a new `Zero` conversation (model from `ra_pipeline.default_model`, defaults to `inherit`) explicitly invoking `/ra-task-flow` + `SKILL.md` path, and auto-watches/attaches it
- `/skills [all|builtin|<name|keyword>]` — List available workspace/global/plugin/built-in skills (0 Token) or inspect a skill's `SKILL.md` path and invocation mode
- **Native Antigravity Slash Commands & Skills**: Any non-bridge `/<cmd>` (e.g. `/plan`, `/grill-me`, `/learn`, `/boost`, `/goal`, `/teamwork`, or `/<skill-name>`) is passed directly to the attached/replied conversation; use `//<cmd>` to force literal passthrough. (`/compact` returns a 0-token notice because Desktop runtime compaction cannot be triggered via plain-text RPC.)
- Send any plain text, screenshot, or file to steer the attached conversation (`SendUserCascadeMessage`). Reply directly to any forwarded session message, Plan attachment, or waiting card prompt to route back and auto-watch that exact conversation without changing your locked `/use` session (use `/use` explicitly if you want to lock).
