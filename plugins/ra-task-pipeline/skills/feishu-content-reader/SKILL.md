---
name: feishu-content-reader
description: >-
  Read Feishu cloud documents (docx), Wiki pages, Bitable multi-dimensional
  tables (base/v3), Spreadsheets (sheets), and embedded images/boards via
  feishu-cli into a task workspace directory. Use when gathering requirement
  specs, bug repro tables, QA checklists, or design docs from Feishu/Lark URLs.
compatibility: Requires `feishu-cli` in PATH (uses active profile / legacy layout, or `--profile <name>` if configured in `config.json`).
---

# Feishu Cloud Document & Table Reader (`feishu-content-reader`)

Read-only slice of `feishu-cli` for exporting Feishu **docx**, **wiki**, **bitable**, and **sheet** content into a task workspace so the agent can inspect text, tables, and embedded images with `read_file`.

## 0. Preflight & Output Directory Discipline

- Check `feishu_profile` in `ra-task-pipeline/config.json`: if set to a non-empty profile name (e.g. `work`), pass `--profile <name>`; if empty, omit `--profile` so `feishu-cli` uses its active profile or legacy single-config layout. Always pass `--error-format json` when scripting.
- Always write exported files into the active task's `feishu/` directory (e.g. `C:\Zero\.BugFix\<slug>\feishu\` or `C:\Zero\.RuntimeVerification\<slug>\feishu\`), or into a non-workspace scratch directory if no pipeline task is active. Never dump exports into the repository root or tracked source folders.
- If `feishu-cli` fails with an expired User Token error (exit 3), stop and ask the user to run `feishu-cli auth login` (with `--profile <name>` if configured; do not silently drop required permissions).

## 1. Cloud Documents & Wiki (`/docx/`, `/wiki/`)

1. **Inspect metadata / outline first** (recommended for large PRDs):
   ```powershell
   feishu-cli doc get "<url_or_token>"
   ```
2. **Export full Markdown + embedded images & whiteboards**:
   ```powershell
   New-Item -ItemType Directory -Path "<out_dir>" -Force | Out-Null
   feishu-cli doc export "<url_or_token>" --download-images --output "<out_dir>\<name>.md"
   ```
   - `doc get` and `doc export` auto-resolve both `/docx/<id>` and `/wiki/<token>` URLs.
   - Read `<out_dir>\<name>.md` AND inspect relevant downloaded images/whiteboards via `read_file`.
3. **Wiki subtree navigation** (when a requirement spans child pages):
   ```powershell
   feishu-cli wiki get "<wiki_url>"
   feishu-cli wiki nodes --space-id "<space_id>"
   ```

## 2. Multi-Dimensional Tables / Bitable (`/base/`, wiki-wrapped base)

`feishu-cli bitable` uses `base/v3` API with `--base-token`.

1. **Resolve URL to coordinates (`base_token`, `table_id`, `view_id`)**:
   ```powershell
   feishu-cli bitable resolve "<bitable_or_wiki_url>"
   ```
2. **List tables & fields before pulling records** (avoid dumping massive unfiltered tables):
   ```powershell
   feishu-cli bitable table list --base-token "<base_token>"
   feishu-cli bitable field list --base-token "<base_token>" --table-id "<table_id>"
   ```
3. **Export target records to the task workspace**:
   ```powershell
   feishu-cli bitable record list --base-token "<base_token>" --table-id "<table_id>" > "<out_dir>\<table_name>.json"
   ```
   - For filtered/targeted queries or aggregation, inspect `feishu-cli bitable record search --help` or `feishu-cli bitable data-query --help`.
   - For advanced Bitable workflows, read on demand: `feishu-cli skills read feishu-cli-data references/workflows/bitable/workflow.md`.

## 3. Cloud Spreadsheets (`/sheets/`, `/spreadsheets/`, wiki-wrapped sheet)

`feishu-cli sheet` accepts raw token, `/sheets/` URL, or `/wiki/` URL directly.

1. **List sheets & inspect metadata**:
   ```powershell
   feishu-cli sheet list-sheets "<sheet_url_or_token>"
   feishu-cli sheet meta "<sheet_url_or_token>"
   ```
2. **Export to Markdown / CSV or read a specific range**:
   ```powershell
   feishu-cli sheet export "<sheet_url_or_token>" --help
   feishu-cli sheet read "<sheet_url_or_token>" "<SheetName>!A1:Z100" > "<out_dir>\<sheet_name>.txt"
   ```
   - For large sheets, read header rows first (`A1:Z5`) and slice only the relevant rows/columns.
   - For advanced Sheet options, read on demand: `feishu-cli skills read feishu-cli-data references/workflows/sheet/workflow.md`.

## 4. Safety Rules

- Strictly **read-only** by default (`get`, `export`, `resolve`, `list`, `read`, `search`, `meta`). Never modify or delete Feishu docs, records, or rows unless explicitly instructed by the user.
- Register every fetched Feishu URL and local export path into the active task's `_pipeline/state.json` (via `task_workspace.py add-source`) so everything stays traceable and gets cleaned up together.
