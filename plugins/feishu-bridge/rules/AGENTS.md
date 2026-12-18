# Feishu Bridge Remote Interaction Guidelines

When responding inside a conversation receiving messages bridged from Feishu Bot (or when the user references Feishu links/screenshots):

- **Local Feishu Attachments & Screenshots**: If a user message includes downloaded local file/image paths under `~/.gemini/antigravity/sidecar_data/` (or `attachments/`), immediately inspect them with `read_file` before answering.
- **Feishu Docs / Wiki Links**: If the user shares a `feishu.cn/docx/...`, `feishu.cn/wiki/...`, or `larkoffice.com/...` URL, use the `feishu-docs-reader` skill (`feishu-cli doc read` / `doc export --download-images`, adding `--profile <name>` if configured in `config.json`) to read the actual content instead of guessing.
- **Mobile-Friendly Clarity**: When replying to a Feishu-bridged turn, keep structure crisp (clear headings, bullet points, concrete conclusions first) so it reads cleanly on mobile Feishu.
- **Workspace Safety**: Always obey workspace `AGENTS.md` and Editor/PIE concurrency & confirmation guards; never force-close a user's interactive Editor or run destructive VCS operations unless explicitly instructed.
