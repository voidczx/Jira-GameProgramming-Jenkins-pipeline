#!/usr/bin/env python3
"""Feishu I/O wrapper using `feishu-cli --profile <name>` (text, markdown, images, files, posts)."""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import json
import logging
from pathlib import Path
import re
import subprocess
from typing import Any, Dict, List, Optional

SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")
DEFAULT_OVERFLOW_DOC_CHARS = 6000
DEFAULT_OVERFLOW_DOC_BYTES = 20000
MAX_FEISHU_POST_BYTES = 24000


@dataclass
class InboundMessage:
    message_id: str
    parent_id: str
    message_type: str
    text: str
    attachments: List[Path] = field(default_factory=list)
    download_errors: List[str] = field(default_factory=list)


def sanitize_filename(name: str, fallback: str = "attachment") -> str:
    cleaned = SAFE_NAME_RE.sub("_", (name or "").strip()).strip("._")
    return (cleaned or fallback)[:80]


def estimate_post_content_bytes(md_text: str) -> int:
    """Estimate UTF-8 byte size of Feishu `post` JSON `content` payload for `--markdown`."""
    payload = {
        "zh_cn": {
            "title": "",
            "content": [[{"tag": "md", "text": md_text}]],
        }
    }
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
    """Take a clean markdown preview without leaving dangling triple-backtick code fences."""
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


def write_overflow_markdown_doc(
    doc_dir: Path,
    content: str,
    *,
    filename_prefix: str = "feishu_output",
    doc_title: str = "",
) -> Path:
    """Persist full markdown output into `doc_dir` with a collision-safe timestamped `.md` filename."""
    doc_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = sanitize_filename(filename_prefix, fallback="feishu_output")
    if prefix.lower().endswith(".md"):
        prefix = prefix[:-3]
    base_name = f"{ts}_{prefix}"
    candidate = doc_dir / f"{base_name}.md"
    idx = 2
    while candidate.exists():
        candidate = doc_dir / f"{base_name}_{idx}.md"
        idx += 1

    body = (content or "").strip()
    if doc_title.strip() and not body.lstrip().startswith("# "):
        body = f"# {doc_title.strip()}\n\n{body}"
    candidate.write_text(body + "\n", encoding="utf-8", newline="\n")
    return candidate


def build_overflow_summary_markdown(
    doc_path: Path,
    full_text: str,
    *,
    summary_header: str = "",
    summary_footer: str = "",
    preview_source: Optional[str] = None,
    preview_chars: int = 900,
    show_doc_path: bool = True,
) -> str:
    """Build a concise mobile-friendly Feishu summary message paired with the `.md` attachment."""
    raw_full = (full_text or "").strip()
    try:
        size_bytes = doc_path.stat().st_size
    except OSError:
        size_bytes = len(raw_full.encode("utf-8"))
    size_str = _format_size_human(size_bytes)
    char_cnt = len(raw_full)

    lines: List[str] = []
    if summary_header.strip():
        lines.append(summary_header.strip())
    lines.append(
        f"📄 **内容较长（`{char_cnt}` 字 / `{size_str}`），已存为文档并附在下方**：`{doc_path.name}`"
    )
    if show_doc_path:
        lines.append(f"- **文档路径**：`{doc_path}`")

    preview_src = (preview_source if preview_source is not None else raw_full).strip()
    preview = _clip_markdown_preview(preview_src, max_chars=preview_chars)
    if preview:
        lines.append("")
        lines.append(preview)

    if summary_footer.strip():
        lines.append("")
        lines.append(summary_footer.strip())
    else:
        lines.append("\n> 完整内容请查看下方 `.md` 文档附件")
    return "\n".join(lines)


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
        # Shrink chunk until Feishu `post` JSON payload fits within max_bytes (handles 3-byte CJK & escapes)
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


class FeishuIO:
    def __init__(
        self,
        profile: str,
        attachments_dir: Path,
        logger: logging.Logger,
        max_chunk_chars: int = 6000,
        *,
        default_docs_dir: Optional[Path] = None,
        overflow_doc_chars: int = DEFAULT_OVERFLOW_DOC_CHARS,
        overflow_doc_bytes: int = DEFAULT_OVERFLOW_DOC_BYTES,
        overflow_to_doc_enabled: bool = True,
    ):
        self.profile = (profile or "").strip()
        self.attachments_dir = attachments_dir
        self.attachments_dir.mkdir(parents=True, exist_ok=True)
        self.default_docs_dir = default_docs_dir or (attachments_dir.parent / "docs" / "outbound")
        self.logger = logger
        self.max_chunk_chars = max(500, int(max_chunk_chars or 6000))
        self.overflow_doc_chars = max(500, int(overflow_doc_chars or DEFAULT_OVERFLOW_DOC_CHARS))
        self.overflow_doc_bytes = max(2048, int(overflow_doc_bytes or DEFAULT_OVERFLOW_DOC_BYTES))
        self.overflow_to_doc_enabled = bool(overflow_to_doc_enabled)

    def _base_cmd(self) -> List[str]:
        if self.profile:
            return ["feishu-cli", "--profile", self.profile]
        return ["feishu-cli"]

    def should_overflow_to_doc(self, md_text: str) -> bool:
        if not self.overflow_to_doc_enabled:
            return False
        stripped = (md_text or "").strip()
        if not stripped:
            return False
        if len(stripped) > self.overflow_doc_chars:
            return True
        return estimate_post_content_bytes(stripped) > self.overflow_doc_bytes

    def send_text(self, open_id: str, text: str) -> str:
        cmd = self._base_cmd() + [
            "msg", "send",
            "--receive-id-type", "open_id",
            "--receive-id", open_id,
            "--text", text,
            "-o", "json",
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
        if r.returncode != 0:
            raise RuntimeError(f"feishu-cli send_text failed (rc={r.returncode}): {(r.stderr or r.stdout).strip()[:400]}")
        return str(json.loads(r.stdout).get("message_id") or "")

    def _send_markdown_chunks(self, open_id: str, md_text: str) -> List[str]:
        chunks = split_markdown_chunks(md_text, self.max_chunk_chars, max_bytes=MAX_FEISHU_POST_BYTES)
        msg_ids: List[str] = []
        total = len(chunks)
        for idx, chunk in enumerate(chunks, start=1):
            body = f"（第 {idx}/{total} 段）\n\n{chunk}" if total > 1 else chunk
            cmd = self._base_cmd() + [
                "msg", "send",
                "--receive-id-type", "open_id",
                "--receive-id", open_id,
                "--markdown", "-",
                "-o", "json",
            ]
            r = subprocess.run(
                cmd,
                input=body,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            if r.returncode != 0:
                raise RuntimeError(f"feishu-cli send_markdown failed (rc={r.returncode}): {(r.stderr or r.stdout).strip()[:400]}")
            mid = str(json.loads(r.stdout).get("message_id") or "")
            if mid:
                msg_ids.append(mid)
        return msg_ids

    def _send_as_overflow_doc(
        self,
        open_id: str,
        md_text: str,
        *,
        doc_dir: Optional[Path] = None,
        filename_prefix: str = "feishu_output",
        doc_content: Optional[str] = None,
        doc_title: str = "",
        summary_header: str = "",
        summary_footer: str = "",
        preview_source: Optional[str] = None,
        show_doc_path: bool = True,
    ) -> List[str]:
        target_dir = doc_dir or self.default_docs_dir
        content_to_save = doc_content if doc_content is not None else md_text
        doc_path = write_overflow_markdown_doc(
            target_dir,
            content_to_save,
            filename_prefix=filename_prefix,
            doc_title=doc_title,
        )
        preview_budget = min(900, max(160, self.max_chunk_chars - 380))
        summary_md = build_overflow_summary_markdown(
            doc_path,
            content_to_save,
            summary_header=summary_header,
            summary_footer=summary_footer,
            preview_source=preview_source,
            preview_chars=preview_budget,
            show_doc_path=show_doc_path,
        )
        self.logger.info(
            "Message exceeded inline limit (chars=%d, bytes=%d); wrote doc %s",
            len(md_text.strip()),
            estimate_post_content_bytes(md_text.strip()),
            doc_path,
        )
        return self.send_markdown_with_attachments(open_id, summary_md, [doc_path])

    def send_markdown(
        self,
        open_id: str,
        md_text: str,
        *,
        doc_dir: Optional[Path] = None,
        filename_prefix: str = "feishu_output",
        doc_content: Optional[str] = None,
        doc_title: str = "",
        summary_header: str = "",
        summary_footer: str = "",
        preview_source: Optional[str] = None,
        show_doc_path: bool = True,
        allow_doc_overflow: bool = True,
    ) -> List[str]:
        if allow_doc_overflow and self.should_overflow_to_doc(md_text):
            return self._send_as_overflow_doc(
                open_id,
                md_text,
                doc_dir=doc_dir,
                filename_prefix=filename_prefix,
                doc_content=doc_content,
                doc_title=doc_title,
                summary_header=summary_header,
                summary_footer=summary_footer,
                preview_source=preview_source,
                show_doc_path=show_doc_path,
            )
        try:
            return self._send_markdown_chunks(open_id, md_text)
        except RuntimeError as ex:
            if allow_doc_overflow and _is_feishu_limit_error(str(ex)):
                self.logger.warning("feishu-cli hit length limit (%s); falling back to doc attachment", ex)
                return self._send_as_overflow_doc(
                    open_id,
                    md_text,
                    doc_dir=doc_dir,
                    filename_prefix=filename_prefix,
                    doc_content=doc_content,
                    doc_title=doc_title,
                    summary_header=summary_header,
                    summary_footer=summary_footer,
                    preview_source=preview_source,
                    show_doc_path=show_doc_path,
                )
            raise

    def send_markdown_with_attachments(
        self,
        open_id: str,
        md_text: str,
        attachments: List[Path],
    ) -> List[str]:
        """Send Markdown post with local files attached in the post attachment bar; fallback to markdown + file."""
        max_bytes = 30 * 1024 * 1024
        valid_files: List[Path] = []
        oversize_notes: List[str] = []
        for p in attachments or []:
            try:
                if not p.is_file():
                    continue
                sz = p.stat().st_size
                if sz <= 0:
                    continue
                if sz > max_bytes:
                    oversize_notes.append(f"`{p.name}`（{round(sz / 1024 / 1024, 1)} MB，超过飞书 30 MB 上限，未附带）")
                    continue
                valid_files.append(p)
            except OSError:
                continue

        body_md = md_text.strip()
        if oversize_notes:
            body_md += "\n\n> ⚠️ 以下文件超限未能上传：" + "；".join(oversize_notes)
        if not valid_files:
            return self.send_markdown(open_id, body_md)

        chunks = split_markdown_chunks(body_md, self.max_chunk_chars, max_bytes=MAX_FEISHU_POST_BYTES)
        if not chunks:
            chunks = ["（附件）"]

        msg_ids: List[str] = []
        total = len(chunks)
        for idx, chunk in enumerate(chunks, start=1):
            body = f"（第 {idx}/{total} 段）\n\n{chunk}" if total > 1 else chunk
            is_last = idx == total
            cmd = self._base_cmd() + [
                "msg", "send",
                "--receive-id-type", "open_id",
                "--receive-id", open_id,
                "--markdown", "-",
            ]
            if is_last:
                for fp in valid_files:
                    cmd.extend(["--attachment", str(fp)])
            cmd.extend(["-o", "json"])
            r = subprocess.run(
                cmd,
                input=body,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60 if is_last else 30,
            )
            if r.returncode == 0:
                mid = str(json.loads(r.stdout).get("message_id") or "")
                if mid:
                    msg_ids.append(mid)
                continue

            err_detail = (r.stderr or r.stdout).strip()[:400]
            if not is_last:
                raise RuntimeError(f"feishu-cli send_markdown failed (rc={r.returncode}): {err_detail}")

            # Fallback on last chunk: send markdown body first, then individual --file messages
            self.logger.warning("send_markdown --attachment failed (%s); falling back to markdown + send_file", err_detail)
            msg_ids.extend(self.send_markdown(open_id, body, allow_doc_overflow=False))
            for fp in valid_files:
                try:
                    fmid = self.send_file(open_id, fp)
                    if fmid:
                        msg_ids.append(fmid)
                except Exception as fex:
                    self.logger.error("Fallback send_file(%s) failed: %s", fp.name, fex)
                    try:
                        msg_ids.append(
                            self.send_text(open_id, f"⚠️ 附件 `{fp.name}` 上传失败：{str(fex)[:200]}")
                        )
                    except Exception:
                        pass
        return msg_ids

    def send_image(self, open_id: str, image_path: Path) -> str:
        cmd = self._base_cmd() + [
            "msg", "send",
            "--receive-id-type", "open_id",
            "--receive-id", open_id,
            "--image", str(image_path),
            "-o", "json",
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"feishu-cli send_image failed (rc={r.returncode}): {(r.stderr or r.stdout).strip()[:400]}")
        return str(json.loads(r.stdout).get("message_id") or "")

    def send_file(self, open_id: str, file_path: Path) -> str:
        cmd = self._base_cmd() + [
            "msg", "send",
            "--receive-id-type", "open_id",
            "--receive-id", open_id,
            "--file", str(file_path),
            "-o", "json",
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"feishu-cli send_file failed (rc={r.returncode}): {(r.stderr or r.stdout).strip()[:400]}")
        return str(json.loads(r.stdout).get("message_id") or "")

    def download_resource(self, message_id: str, resource_key: str, res_type: str, desired_name: str = "") -> Path:
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        short_id = sanitize_filename(message_id[-8:], "msg")
        if desired_name:
            fname = f"{ts}_{short_id}_{sanitize_filename(desired_name)}"
        else:
            ext = ".png" if res_type == "image" else ""
            fname = f"{ts}_{short_id}_{sanitize_filename(resource_key)}{ext}"
        out_path = self.attachments_dir / fname
        cmd = self._base_cmd() + [
            "msg", "resource-download",
            message_id,
            resource_key,
            "--type", res_type,
            "-o", str(out_path),
            "--timeout", "2m",
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=130)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[:300])
        if out_path.exists():
            return out_path
        # feishu-cli may auto-append file extension when desired_name had none
        matches = list(self.attachments_dir.glob(out_path.name + ".*"))
        if matches:
            return matches[0]
        return out_path

    def parse_inbound_message(self, event: Dict[str, Any]) -> InboundMessage:
        msg = event.get("message") or {}
        message_id = str(msg.get("message_id") or "")
        parent_id = str(msg.get("parent_id") or "")
        mtype = str(msg.get("message_type") or "")
        raw_content = msg.get("content") or "{}"
        try:
            body = json.loads(raw_content)
        except json.JSONDecodeError:
            body = {}

        result = InboundMessage(message_id=message_id, parent_id=parent_id, message_type=mtype, text="")

        if mtype == "text":
            result.text = str(body.get("text") or "").strip()
            return result

        if mtype == "image":
            img_key = str(body.get("image_key") or "").strip()
            if img_key:
                try:
                    p = self.download_resource(message_id, img_key, "image")
                    result.attachments.append(p)
                except Exception as ex:
                    result.download_errors.append(f"图片下载失败 ({img_key}): {ex}")
            return result

        if mtype == "file":
            file_key = str(body.get("file_key") or "").strip()
            file_name = str(body.get("file_name") or "").strip()
            if file_key:
                try:
                    p = self.download_resource(message_id, file_key, "file", desired_name=file_name)
                    result.attachments.append(p)
                except Exception as ex:
                    result.download_errors.append(f"文件下载失败 ({file_name or file_key}): {ex}")
            return result

        if mtype == "post":
            # Feishu post may be either {"zh_cn": {"title":..., "content":[[...]]}} or directly {"title":..., "content":[[...]]}
            post_obj = body
            if "content" not in post_obj:
                for lang_val in body.values():
                    if isinstance(lang_val, dict) and "content" in lang_val:
                        post_obj = lang_val
                        break
            lines: List[str] = []
            title = str(post_obj.get("title") or "").strip()
            if title:
                lines.append(title)
            for para in post_obj.get("content") or []:
                if not isinstance(para, list):
                    continue
                seg_texts: List[str] = []
                for el in para:
                    if not isinstance(el, dict):
                        continue
                    tag = el.get("tag")
                    if tag == "text":
                        seg_texts.append(str(el.get("text") or ""))
                    elif tag == "a":
                        href = str(el.get("href") or "")
                        txt = str(el.get("text") or href)
                        seg_texts.append(f"[{txt}]({href})" if href else txt)
                    elif tag == "md":
                        seg_texts.append(str(el.get("text") or ""))
                    elif tag == "img":
                        img_key = str(el.get("image_key") or "").strip()
                        if img_key:
                            try:
                                p = self.download_resource(message_id, img_key, "image")
                                result.attachments.append(p)
                            except Exception as ex:
                                result.download_errors.append(f"富文本图片下载失败 ({img_key}): {ex}")
                joined = "".join(seg_texts).strip()
                if joined:
                    lines.append(joined)
            result.text = "\n".join(lines).strip()
            return result

        result.text = ""
        return result
