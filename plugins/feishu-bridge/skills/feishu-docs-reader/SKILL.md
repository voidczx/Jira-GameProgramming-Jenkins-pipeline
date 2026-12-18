---
name: feishu-docs-reader
description: >-
  Read Feishu cloud documents (docx), Wiki pages, embedded images/whiteboards,
  and Feishu chat image/file attachments via feishu-cli so Antigravity can
  inspect PRDs, design docs, and screenshots directly. Use whenever the user
  shares a Feishu/Lark doc/wiki URL, asks to read a Feishu document or
  screenshot, or references a downloaded Feishu attachment.
---

# Feishu Docs & Screenshot Reader (`feishu-docs-reader`)

Uses the local `feishu-cli` binary to read Feishu docs, wikis, and embedded images into local files that Antigravity can inspect with `read_file`.

## Standard Commands (Read-Only)

If `feishu-bridge`'s `config.json` sets a non-empty `feishu_profile`, pass `--profile <name>`; otherwise omit `--profile` so `feishu-cli` uses its active profile (or legacy single-config layout):

1. **Inspect Document Metadata / Outline (Best first step for large PRDs)**:
   ```powershell
   feishu-cli doc get "<doc_or_wiki_url_or_token>"
   feishu-cli doc read "<doc_or_wiki_url_or_token>" --help
   ```
   - `doc get` / `doc read` / `doc export` accept **both** `/docx/<id>` and
     `/wiki/<token>` URLs directly (wiki nodes are auto-resolved).
2. **Export Full Markdown + Embedded Images & Whiteboards (Recommended for docs with diagrams/screenshots)**:
   ```powershell
   $outDir = "$env:USERPROFILE\.gemini\antigravity\sidecar_data\feishu-bridge\bridge\data\docs"
   New-Item -ItemType Directory -Path $outDir -Force | Out-Null
   feishu-cli doc export "<doc_or_wiki_url_or_token>" --download-images --output "$outDir\doc.md"
   ```
   - Then use `read_file` on `$outDir\doc.md` AND on any downloaded image files
     in `$outDir` that are relevant to the user's question (diagrams, UI mocks,
     error screenshots).
3. **Wiki Space / Subtree Navigation**:
   ```powershell
   feishu-cli wiki get "<wiki_url_or_token>"
   feishu-cli wiki spaces
   feishu-cli wiki nodes --space-id "<space_id>"
   ```
4. **Download Chat Image / File Attachment** (normally done automatically by
   `feishu-bridge`, also usable manually when given `message_id` + `file_key`):
   ```powershell
   feishu-cli msg resource-download "<om_xxx>" "<img_or_file_key>" --type image -o "<local_path>"
   ```
   - Inspect downloaded images or PDFs directly using `read_file`.

## Safety & Hygiene

- Always write exported docs/images under
  `%USERPROFILE%\.gemini\antigravity\sidecar_data\feishu-bridge\bridge\data\docs\` (or
  a scratch directory outside any SVN/Git workspace). Never dump exported docs
  into the game repository root.
- Default to **read-only** operations (`get`, `read`, `export`, `wiki get`,
  `resource-download`). Only create/edit Feishu documents when explicitly
  requested by the user.
- If `feishu-cli` returns an expired User Token error, remind the user to run
  `feishu-cli auth login` (with `--profile <name>` if using a named profile;
  App/Bot token refreshes automatically).
