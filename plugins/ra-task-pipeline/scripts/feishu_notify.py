#!/usr/bin/env python3
"""Tiered Feishu Bot notifier with event idempotency and feishu-bridge watch dedup.

Uses `feishu-cli --profile <profile> msg send --markdown - -o json` directly
without importing code from feishu-bridge. Never logs or prints owner_open_id.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from common import (  # noqa: E402
    DEFAULT_BRIDGE_DB,
    DEFAULT_COORDINATOR_DB,
    append_text,
    atomic_write_json,
    build_feishu_cli_cmd,
    configure_utf8_stdio,
    load_plugin_config,
    now_human,
    now_iso,
    read_json,
    resolve_owner_open_id,
)

LEVEL_BADGES = {
    "DECISION": "🧭 [需决策]",
    "BLOCKER": "🚧 [任务阻塞]",
    "MILESTONE": "📌 [阶段里程碑]",
    "STATUS": "📋 [任务状态]",
}

SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")
DEFAULT_OVERFLOW_DOC_CHARS = 6000
DEFAULT_OVERFLOW_DOC_BYTES = 20000
MAX_FEISHU_POST_BYTES = 24000


def _sanitize_filename(name: str, fallback: str = "feishu_notify") -> str:
    cleaned = SAFE_NAME_RE.sub("_", (name or "").strip()).strip("._")
    return (cleaned or fallback)[:64]


def estimate_post_content_bytes(md_text: str) -> int:
    payload = {"zh_cn": {"title": "", "content": [[{"tag": "md", "text": md_text}]]}}
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _format_size_human(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.2f} MB"


def _is_feishu_limit_error(err_msg: str) -> bool:
    low = (err_msg or "").lower()
    return "230025" in low or "reaches its limit" in low or "content length" in low


def _clip_markdown_preview(text: str, max_chars: int = 900) -> str:
    src = (text or "").strip()
    if not src:
        return ""
    if len(src) <= max_chars:
        return src
    cut = src.rfind("\n\n", 0, max_chars)
    if cut < max_chars // 3:
        cut = src.rfind("\n", 0, max_chars)
    if cut < max_chars // 3:
        cut = max_chars
    preview = src[:cut].rstrip()
    fence_count = sum(1 for ln in preview.splitlines() if ln.lstrip().startswith("```"))
    if fence_count % 2 == 1:
        preview += "\n```"
    return preview + "\n..."


def split_markdown_chunks(
    text: str,
    max_chars: int = 6000,
    max_bytes: int = MAX_FEISHU_POST_BYTES,
) -> List[str]:
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_chars and (max_bytes <= 0 or estimate_post_content_bytes(text) <= max_bytes):
        return [text]
    chunks: List[str] = []
    remaining = text
    while remaining and (len(remaining) > max_chars or (max_bytes > 0 and estimate_post_content_bytes(remaining) > max_bytes)):
        limit = min(len(remaining), max_chars)
        cut = remaining.rfind("\n\n", 0, limit)
        if cut < limit // 3:
            cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 3:
            cut = limit
        piece = remaining[:cut].rstrip()
        if max_bytes > 0:
            while piece and estimate_post_content_bytes(piece) > max_bytes:
                next_limit = max(1, int(len(piece) * 0.75))
                if next_limit >= len(piece):
                    next_limit = len(piece) - 1
                alt_cut = remaining.rfind("\n", 0, next_limit)
                cut = alt_cut if alt_cut >= max(1, next_limit // 2) else next_limit
                piece = remaining[:cut].rstrip()
        if not piece:
            cut = max(1, min(len(remaining), max_chars))
            piece = remaining[:cut]
        chunks.append(piece)
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def resolve_task_dir_from_coordinator(conv_id: str, coord_db_path: Path) -> Optional[Path]:
    cid = (conv_id or "").strip()
    if not cid or not coord_db_path.is_file():
        return None
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"{coord_db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
        row = conn.execute(
            "SELECT task_dir FROM tasks WHERE conv_id = ? "
            "ORDER BY CASE WHEN status != 'CLOSED' THEN 0 ELSE 1 END, updated_at DESC LIMIT 1",
            (cid,),
        ).fetchone()
        if row and row[0]:
            cand = Path(str(row[0]))
            if cand.is_dir():
                return cand
        return None
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def write_overflow_markdown_doc(
    doc_dir: Path,
    content: str,
    *,
    filename_prefix: str = "feishu_notify",
) -> Path:
    doc_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = _sanitize_filename(filename_prefix, fallback="feishu_notify")
    if prefix.lower().endswith(".md"):
        prefix = prefix[:-3]
    base = f"{ts}_{prefix}"
    candidate = doc_dir / f"{base}.md"
    idx = 2
    while candidate.exists():
        candidate = doc_dir / f"{base}_{idx}.md"
        idx += 1
    candidate.write_text((content or "").strip() + "\n", encoding="utf-8", newline="\n")
    return candidate


def should_overflow_to_doc(md_text: str, cfg: Dict[str, Any]) -> bool:
    max_chars = max(500, int(cfg.get("feishu_overflow_doc_chars", DEFAULT_OVERFLOW_DOC_CHARS) or DEFAULT_OVERFLOW_DOC_CHARS))
    max_bytes = max(2048, int(cfg.get("feishu_overflow_doc_bytes", DEFAULT_OVERFLOW_DOC_BYTES) or DEFAULT_OVERFLOW_DOC_BYTES))
    stripped = (md_text or "").strip()
    if not stripped:
        return False
    return len(stripped) > max_chars or estimate_post_content_bytes(stripped) > max_bytes


def build_overflow_summary_markdown(
    level: str,
    title: str,
    body: str,
    task_state: Optional[Dict[str, Any]],
    conv_id: str,
    doc_path: Path,
    full_markdown: str,
    *,
    has_bridge: bool = True,
) -> str:
    badge = LEVEL_BADGES.get(level, f"[{level}]")
    lines: List[str] = [f"**{badge} {title}**"]

    meta_parts: List[str] = []
    if task_state:
        jira = task_state.get("jira") or {}
        if jira.get("key"):
            if jira.get("url"):
                meta_parts.append(f"Jira: [{jira['key']}]({jira['url']})")
            else:
                meta_parts.append(f"Jira: `{jira['key']}`")
        if task_state.get("task_id"):
            meta_parts.append(f"工作区: `{task_state['task_id']}`")
        if task_state.get("phase"):
            meta_parts.append(f"阶段: `{task_state['phase']}`")
    if meta_parts:
        lines.append(" | ".join(meta_parts))

    try:
        sz_str = _format_size_human(doc_path.stat().st_size)
    except OSError:
        sz_str = _format_size_human(len(full_markdown.encode("utf-8")))
    lines.append(
        f"📄 **内容较长（`{len(full_markdown.strip())}` 字 / `{sz_str}`），已存为文档并附在下方**：`{doc_path.name}`"
    )
    lines.append(f"- **文档路径**：`{doc_path}`")

    preview = _clip_markdown_preview(body or full_markdown, max_chars=900)
    if preview:
        lines.append("")
        lines.append(preview)

    if conv_id:
        short_id = conv_id[:8]
        lines.append("")
        if has_bridge:
            lines.append(f"---\n会话: `{short_id}`（手机端可直接发 `/use {short_id}` 接管当前会话）")
        else:
            lines.append(f"---\n会话: `{short_id}`")
    return "\n".join(lines)


def is_conversation_watched_by_bridge(conv_id: str, bridge_db_path: Path) -> bool:
    if not conv_id or not bridge_db_path.is_file():
        return False
    conn: Optional[sqlite3.Connection] = None
    try:
        uri = f"{bridge_db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        row = conn.execute(
            "SELECT 1 FROM watched_conversations WHERE conv_id = ? LIMIT 1",
            (conv_id,),
        ).fetchone()
        return row is not None
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def record_bridge_msg_routes(bridge_db_path: Path, msg_ids: List[str], conv_id: str) -> int:
    """Best-effort write into feishu-bridge's feishu_msg_routes so replies route back (watch-only, without auto-/use)."""
    if not conv_id or not msg_ids or not bridge_db_path.is_file():
        return 0
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(bridge_db_path), timeout=3.0)
        conn.execute("PRAGMA busy_timeout=3000;")
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feishu_msg_routes' LIMIT 1"
        ).fetchone()
        if not tbl:
            return 0
        cols = {r[1] for r in conn.execute("PRAGMA table_info(feishu_msg_routes)").fetchall()}
        ts = int(time.time())
        recorded = 0
        with conn:
            for mid in msg_ids:
                m = str(mid or "").strip()
                if not m:
                    continue
                if "auto_use" in cols:
                    conn.execute(
                        "INSERT OR REPLACE INTO feishu_msg_routes(feishu_message_id, conv_id, created_at, auto_use) VALUES (?, ?, ?, 0)",
                        (m, conv_id, ts),
                    )
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO feishu_msg_routes(feishu_message_id, conv_id, created_at) VALUES (?, ?, ?)",
                        (m, conv_id, ts),
                    )
                recorded += 1
        return recorded
    except Exception:
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def build_message_markdown(
    level: str,
    title: str,
    body: str,
    task_state: Optional[Dict[str, Any]],
    conv_id: str,
    *,
    has_bridge: bool = True,
) -> str:
    badge = LEVEL_BADGES.get(level, f"[{level}]")
    lines: List[str] = [f"**{badge} {title}**"]

    meta_parts: List[str] = []
    if task_state:
        jira = task_state.get("jira") or {}
        if jira.get("key"):
            if jira.get("url"):
                meta_parts.append(f"Jira: [{jira['key']}]({jira['url']})")
            else:
                meta_parts.append(f"Jira: `{jira['key']}`")
        if task_state.get("task_id"):
            meta_parts.append(f"工作区: `{task_state['task_id']}`")
        if task_state.get("phase"):
            meta_parts.append(f"阶段: `{task_state['phase']}`")
    if meta_parts:
        lines.append(" | ".join(meta_parts))

    if body.strip():
        lines.append("")
        lines.append(body.strip())

    if conv_id:
        short_id = conv_id[:8]
        lines.append("")
        if has_bridge:
            lines.append(f"---\n会话: `{short_id}`（手机端可直接发 `/use {short_id}` 接管当前会话）")
        else:
            lines.append(f"---\n会话: `{short_id}`")
    return "\n".join(lines)


def send_feishu_markdown(profile: str, owner_open_id: str, md_text: str, timeout_sec: int = 30) -> List[str]:
    if not shutil.which("feishu-cli"):
        raise RuntimeError("`feishu-cli` not found in PATH.")
    chunks = split_markdown_chunks(md_text)
    msg_ids: List[str] = []
    total = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        payload = f"（第 {idx}/{total} 段）\n\n{chunk}" if total > 1 else chunk
        cmd = build_feishu_cli_cmd(
            profile,
            "--error-format",
            "json",
            "msg",
            "send",
            "--receive-id-type",
            "open_id",
            "--receive-id",
            owner_open_id,
            "--markdown",
            "-",
            "-o",
            "json",
        )
        res = subprocess.run(
            cmd,
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        if res.returncode != 0:
            err_detail = (res.stderr or res.stdout or "").strip()[:500]
            raise RuntimeError(f"feishu-cli msg send failed (rc={res.returncode}): {err_detail}")
        try:
            parsed = json.loads(res.stdout or "{}")
            mid = str(parsed.get("message_id") or "")
        except json.JSONDecodeError:
            mid = ""
        if mid:
            msg_ids.append(mid)
    return msg_ids


_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def send_feishu_file(profile: str, owner_open_id: str, file_path: Path, timeout_sec: int = 60) -> str:
    if not shutil.which("feishu-cli"):
        raise RuntimeError("`feishu-cli` not found in PATH.")
    cmd = build_feishu_cli_cmd(
        profile,
        "--error-format",
        "json",
        "msg",
        "send",
        "--receive-id-type",
        "open_id",
        "--receive-id",
        owner_open_id,
        "--file",
        str(file_path),
        "-o",
        "json",
    )
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        creationflags=_CREATE_NO_WINDOW,
    )
    if res.returncode != 0:
        err_detail = (res.stderr or res.stdout or "").strip()[:500]
        raise RuntimeError(f"feishu-cli msg send --file failed (rc={res.returncode}): {err_detail}")
    try:
        parsed = json.loads(res.stdout or "{}")
        return str(parsed.get("message_id") or "")
    except json.JSONDecodeError:
        return ""


def send_feishu_markdown_with_attachments(
    profile: str,
    owner_open_id: str,
    md_text: str,
    attachments: List[Path],
    timeout_sec: int = 60,
) -> List[str]:
    if not shutil.which("feishu-cli"):
        raise RuntimeError("`feishu-cli` not found in PATH.")
    max_bytes = 30 * 1024 * 1024
    valid_files = [p for p in (attachments or []) if p.is_file() and 0 < p.stat().st_size <= max_bytes]
    if not valid_files:
        return send_feishu_markdown(profile, owner_open_id, md_text, timeout_sec=timeout_sec)

    chunks = split_markdown_chunks(md_text) or ["（附件）"]
    msg_ids: List[str] = []
    total = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        payload = f"（第 {idx}/{total} 段）\n\n{chunk}" if total > 1 else chunk
        is_last = idx == total
        cmd = build_feishu_cli_cmd(
            profile,
            "--error-format",
            "json",
            "msg",
            "send",
            "--receive-id-type",
            "open_id",
            "--receive-id",
            owner_open_id,
            "--markdown",
            "-",
        )
        if is_last:
            for fp in valid_files:
                cmd.extend(["--attachment", str(fp)])
        cmd.extend(["-o", "json"])
        res = subprocess.run(
            cmd,
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec if is_last else 30,
            creationflags=_CREATE_NO_WINDOW,
        )
        if res.returncode == 0:
            try:
                mid = str(json.loads(res.stdout or "{}").get("message_id") or "")
            except json.JSONDecodeError:
                mid = ""
            if mid:
                msg_ids.append(mid)
            continue

        err_detail = (res.stderr or res.stdout or "").strip()[:500]
        if not is_last:
            raise RuntimeError(f"feishu-cli msg send failed (rc={res.returncode}): {err_detail}")

        # Fallback: send markdown body then individual --file attachments
        msg_ids.extend(send_feishu_markdown(profile, owner_open_id, payload, timeout_sec=timeout_sec))
        for fp in valid_files:
            fmid = send_feishu_file(profile, owner_open_id, fp, timeout_sec=timeout_sec)
            if fmid:
                msg_ids.append(fmid)
    return msg_ids


def _read_body(args: argparse.Namespace) -> str:
    if args.body_file:
        if args.body_file == "-":
            return sys.stdin.read()
        return Path(args.body_file).read_text(encoding="utf-8-sig")
    return args.body or ""


def main(argv: Optional[List[str]] = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Send tiered Feishu Bot alert with dedup and bridge watch detection.")
    parser.add_argument("--level", required=True, choices=["DECISION", "BLOCKER", "MILESTONE", "STATUS"])
    parser.add_argument("--title", required=True)
    parser.add_argument("--body", default="")
    parser.add_argument("--body-file", default="", help="Read markdown body from file path or '-' for stdin")
    parser.add_argument("--dedup-key", default="", help="Idempotency key stored in _pipeline/state.json")
    parser.add_argument("--task-dir", default="", help="Optional task workspace dir (.BugFix/<slug> or .RuntimeVerification/<slug>)")
    parser.add_argument("--conv-id", default="", help="Antigravity conversationId")
    parser.add_argument("--skip-if-watched", action="store_true", help="Skip sending when feishu-bridge is already watching this conversation")
    parser.add_argument("--force", action="store_true", help="Bypass dedup and bridge watch skip")
    parser.add_argument("--profile", default="", help="Override feishu-cli profile")
    parser.add_argument("--owner-open-id", default="", help="Override recipient open_id")
    parser.add_argument("--bridge-db", default="", help="Override bridge.sqlite path")
    parser.add_argument("--config", default="", help="Override plugin config.json path")
    parser.add_argument("--dry-run", action="store_true", help="Preview payload and dedup checks without calling feishu-cli")
    args = parser.parse_args(argv)

    cfg = load_plugin_config(Path(args.config) if args.config else None)
    if not bool(cfg.get("feishu_notify_enabled", True)) and not args.force and not args.dry_run:
        print(
            json.dumps(
                {
                    "ok": True,
                    "status": "skipped_disabled",
                    "reason": "feishu_notify_enabled=false",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    profile = (args.profile if args.profile else str(cfg.get("feishu_profile") or "")).strip()
    is_agy_mode = str(cfg.get("coordinator_mode") or "agy").strip().lower() == "agy"
    bridge_db = Path(args.bridge_db or cfg.get("bridge_db_path") or DEFAULT_BRIDGE_DB)
    has_bridge = is_agy_mode and bridge_db.is_file()
    coord_db = Path(cfg.get("coordinator_db_path") or DEFAULT_COORDINATOR_DB)

    task_dir: Optional[Path] = Path(args.task_dir) if args.task_dir else None
    state_file: Optional[Path] = None
    task_state: Optional[Dict[str, Any]] = None
    if task_dir is not None:
        state_file = task_dir / "_pipeline" / "state.json"
        if state_file.is_file():
            task_state = read_json(state_file)

    conv_id = (
        args.conv_id
        or (task_state.get("conversation_id") if task_state else "")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
        or os.environ.get("CODEX_THREAD_ID", "")
        or os.environ.get("CLAUDE_SESSION_ID", "")
        or os.environ.get("CODEX_SESSION_ID", "")
        or os.environ.get("RA_SESSION_ID", "")
        or ""
    ).strip()
    if task_dir is None and conv_id:
        resolved_dir = resolve_task_dir_from_coordinator(conv_id, coord_db)
        if resolved_dir is not None:
            task_dir = resolved_dir
            state_file = task_dir / "_pipeline" / "state.json"
            if state_file.is_file():
                task_state = read_json(state_file)
    dedup_key = (args.dedup_key or "").strip()

    # 1. Event-level idempotency check
    if task_state is not None and dedup_key and not args.force:
        sent_map = task_state.get("notifications_sent") or {}
        if dedup_key in sent_map:
            prev = sent_map[dedup_key]
            print(
                json.dumps(
                    {
                        "ok": True,
                        "status": "skipped_duplicate",
                        "dedup_key": dedup_key,
                        "previous": prev,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

    # 2. Bridge watch dedup check (AGY + feishu-bridge only; standalone/non-AGY never touches bridge.sqlite)
    watched = has_bridge and is_conversation_watched_by_bridge(conv_id, bridge_db)
    if args.skip_if_watched and watched and not args.force:
        print(
            json.dumps(
                {
                    "ok": True,
                    "status": "skipped_bridge_watched",
                    "conv_id": conv_id,
                    "bridge_watched": True,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    body = _read_body(args)
    markdown = build_message_markdown(args.level, args.title, body, task_state, conv_id, has_bridge=has_bridge)
    overflow = should_overflow_to_doc(markdown, cfg)
    doc_dir = (
        task_dir
        if (task_dir is not None and task_dir.is_dir())
        else (Path(tempfile.gettempdir()) / "zero-agent" / "feishu_notify")
    )
    fname_prefix = f"feishu_notify_{args.level.lower()}_{dedup_key or args.title}"

    owner_oid = (args.owner_open_id or "").strip() or resolve_owner_open_id(cfg)
    if args.dry_run:
        print(
            json.dumps(
                {
                    "ok": True,
                    "status": "dry_run",
                    "profile": profile,
                    "feishu_notify_enabled": bool(cfg.get("feishu_notify_enabled", True)),
                    "owner_configured": bool(owner_oid),
                    "bridge_watched": watched,
                    "dedup_key": dedup_key,
                    "overflow_to_doc": overflow,
                    "overflow_doc_dir": str(doc_dir) if overflow else "",
                    "chunks": 1 if overflow else len(split_markdown_chunks(markdown)),
                    "preview_markdown": markdown,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not owner_oid:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": (
                        "owner_open_id is not configured. Set `owner_open_id` in "
                        "ra-task-pipeline/config.json (or set `feishu_notify_enabled: false` for local-only mode)."
                    ),
                },
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 1

    overflow_doc_path: Optional[Path] = None

    def _send_overflow() -> Tuple[List[str], Path]:
        doc_path = write_overflow_markdown_doc(doc_dir, markdown, filename_prefix=fname_prefix)
        summary_md = build_overflow_summary_markdown(
            args.level,
            args.title,
            body,
            task_state,
            conv_id,
            doc_path,
            markdown,
            has_bridge=has_bridge,
        )
        mids = send_feishu_markdown_with_attachments(profile, owner_oid, summary_md, [doc_path])
        return mids, doc_path

    try:
        if overflow:
            msg_ids, overflow_doc_path = _send_overflow()
        else:
            try:
                msg_ids = send_feishu_markdown(profile, owner_oid, markdown)
            except Exception as ex:
                if _is_feishu_limit_error(str(ex)):
                    msg_ids, overflow_doc_path = _send_overflow()
                else:
                    raise
    except Exception as ex:
        print(json.dumps({"ok": False, "error": str(ex)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    routes_recorded = record_bridge_msg_routes(bridge_db, msg_ids, conv_id) if has_bridge else 0

    if task_state is not None and state_file is not None:
        if dedup_key:
            sent_entry: Dict[str, Any] = {
                "level": args.level,
                "title": args.title,
                "message_ids": msg_ids,
                "sent_at": now_iso(),
            }
            if overflow_doc_path is not None:
                sent_entry["doc_path"] = str(overflow_doc_path)
            task_state.setdefault("notifications_sent", {})[dedup_key] = sent_entry
            task_state["updated_at"] = now_iso()
            atomic_write_json(state_file, task_state)
        tl = task_dir / "_pipeline" / "TIMELINE.md"
        if tl.exists():
            safe_title = args.title.replace("|", "\\|").replace("\n", " ")
            doc_note = f" | doc={overflow_doc_path.name}" if overflow_doc_path is not None else ""
            append_text(
                tl,
                f"| {now_human()} | `{task_state.get('phase', '-')}` | "
                f"飞书通知 [{args.level}]: {safe_title} | msg_id={','.join(msg_ids) or '-'}{doc_note} |\n",
            )

    out_payload: Dict[str, Any] = {
        "ok": True,
        "status": "sent",
        "level": args.level,
        "profile": profile,
        "bridge_watched": watched,
        "dedup_key": dedup_key,
        "message_ids": msg_ids,
        "routes_recorded": routes_recorded,
    }
    if overflow_doc_path is not None:
        out_payload["overflow_doc_path"] = str(overflow_doc_path)
    print(json.dumps(out_payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
