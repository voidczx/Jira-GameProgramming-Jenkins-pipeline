#!/usr/bin/env python3
"""Minimal, schema-free Jira REST API v2 transport for RA Task Pipeline.

Loads endpoint URLs and Personal Access Token from ~/.jira/credentials.json
(or JIRA_API_BASE / JIRA_PROXY_URL / JIRA_BROWSE_URL / JIRA_AUTHORIZATION env vars).
Supports BOTH:
  - Direct Jira REST API v2 mode (when "proxy_url" is empty), and
  - Optional FaaS proxy mode (when "proxy_url" is configured for SSO-gated Jira hosts).

Never prints tokens or Authorization headers.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_CRED_PATH = os.path.expanduser("~/.jira/credentials.json")
DEFAULT_PROXY_URL = ""
DEFAULT_API_BASE = ""
DEFAULT_BROWSE_URL = ""

_ASSIGN_STR_RE = re.compile(r"""^\s*([A-Z][A-Z0-9_]*)\s*=\s*(f?)(["'])(.*?)\3""", re.MULTILINE)


def _normalize_homepage(raw_url: str) -> str:
    txt = (raw_url or "").strip()
    if not txt:
        return ""
    if "://" not in txt:
        txt = "https://" + txt
    p = urlparse(txt)
    if p.scheme in ("http", "https") and p.netloc:
        path = (p.path or "").strip()
        for cut in ("/browse", "/rest/", "/secure/"):
            idx = path.lower().find(cut)
            if idx >= 0:
                path = path[:idx]
                break
        return f"{p.scheme}://{p.netloc}{path.rstrip('/')}"
    return txt.rstrip("/")


def _derive_browse_url(api_base_or_home: str) -> str:
    home = _normalize_homepage(api_base_or_home)
    return (home + "/browse") if home else ""


def _resolve_project_roots() -> list[Path]:
    roots: list[Path] = []
    env_proj = os.environ.get("RA_PROJECT_ROOT", "").strip()
    if env_proj:
        roots.append(Path(env_proj))
    # Check nearby/installed plugin config.json files for project_root
    here = Path(__file__).resolve()
    cfg_candidates = [
        here.parents[3] / "config.json" if len(here.parents) > 3 else None,
        Path.home() / ".gemini" / "config" / "plugins" / "ra-task-pipeline" / "config.json",
        Path.home() / ".ra-task-pipeline" / "config.json",
    ]
    for cp in cfg_candidates:
        if cp and cp.is_file():
            try:
                data = json.loads(cp.read_text(encoding="utf-8-sig"))
                pr = str((data or {}).get("project_root") or "").strip()
                if pr:
                    roots.append(Path(pr))
            except Exception:
                pass
    cwd = Path.cwd()
    roots.extend([cwd, *cwd.parents[:3]])
    out: list[Path] = []
    seen: set[str] = set()
    for r in roots:
        if r.is_dir():
            key = os.path.normcase(str(r.resolve()))
            if key not in seen:
                seen.add(key)
                out.append(r)
    return out


def _discover_workspace_jira_transport() -> dict[str, str]:
    """Statically discover Jira transport constants from workspace scripts (e.g. Tools/Scripts/*jira*.py)."""
    for root in _resolve_project_roots():
        candidates: list[Path] = []
        sdir = root / "Tools" / "Scripts"
        if sdir.is_dir():
            candidates.extend(sorted(sdir.glob("*jira*.py")))
        slib = root / ".agents" / "skill-library"
        if slib.is_dir():
            candidates.extend(sorted(slib.glob("*jira*/scripts/*.py")))
        for fp in candidates[:12]:
            if not fp.is_file():
                continue
            try:
                text = fp.read_text(encoding="utf-8-sig", errors="ignore")[:16384]
            except OSError:
                continue
            vals: dict[str, str] = {}
            for m in _ASSIGN_STR_RE.finditer(text):
                name, is_f, _, val = m.group(1), m.group(2), m.group(3), m.group(4)
                if is_f:
                    val = re.sub(r"\{([A-Z][A-Z0-9_]*)\}", lambda mm: vals.get(mm.group(1), mm.group(0)), val)
                if "{" not in val:
                    vals[name] = val.strip()
            proxy_url = vals.get("JIRA_PROXY_URL", "")
            api_base = vals.get("JIRA_API_BASE", "").rstrip("/")
            if not api_base and vals.get("JIRA_HOST"):
                api_base = vals["JIRA_HOST"].rstrip("/") + "/rest/api/2"
            browse_url = vals.get("JIRA_BROWSE_URL", "").rstrip("/")
            if api_base or browse_url or proxy_url:
                homepage = _normalize_homepage(browse_url or api_base)
                if not browse_url and homepage:
                    browse_url = homepage + "/browse"
                return {
                    "homepage": homepage,
                    "browse_url": browse_url,
                    "api_base": api_base,
                    "proxy_url": proxy_url,
                }
    return {"homepage": "", "browse_url": "", "api_base": "", "proxy_url": ""}


def load_config(cred_path: str | None = None) -> dict[str, str]:
    path = cred_path or os.environ.get("JIRA_CREDENTIALS_FILE") or DEFAULT_CRED_PATH
    cfg: dict[str, Any] = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
            if not isinstance(raw, dict):
                raise RuntimeError(f"Invalid credentials JSON object in {path}")
            cfg = raw

    token = str(cfg.get("token", "")).strip() or os.environ.get("JIRA_AUTHORIZATION", "").strip()
    user_homepage = _normalize_homepage(
        str(cfg.get("url") or cfg.get("homepage") or "").strip()
        or os.environ.get("JIRA_URL", "").strip()
        or os.environ.get("JIRA_HOMEPAGE", "").strip()
    )
    explicit_api_base = (
        str(cfg.get("api_base") or "").strip()
        or os.environ.get("JIRA_API_BASE", "").strip()
        or DEFAULT_API_BASE
    ).rstrip("/")
    explicit_proxy_url = (
        str(cfg.get("proxy_url") or "").strip()
        or os.environ.get("JIRA_PROXY_URL", "").strip()
        or DEFAULT_PROXY_URL
    )
    explicit_browse_url = (
        str(cfg.get("browse_url") or "").strip()
        or os.environ.get("JIRA_BROWSE_URL", "").strip()
        or DEFAULT_BROWSE_URL
    ).rstrip("/")

    # Auto-discover workspace transport (e.g. proxy + internal origin) ONLY when user has not pointed to a different host
    ws = {"homepage": "", "browse_url": "", "api_base": "", "proxy_url": ""}
    if not explicit_api_base or (not explicit_proxy_url and not explicit_api_base):
        cand_ws = _discover_workspace_jira_transport()
        ws_host = urlparse(cand_ws.get("homepage") or "").netloc.lower()
        user_host = urlparse(user_homepage or explicit_browse_url or "").netloc.lower()
        if cand_ws.get("api_base") and (not user_host or not ws_host or user_host == ws_host):
            ws = cand_ws

    api_base = explicit_api_base or ws.get("api_base") or (f"{user_homepage}/rest/api/2" if user_homepage else "")
    proxy_url = explicit_proxy_url or (ws.get("proxy_url") if not explicit_api_base else "")
    browse_url = (
        explicit_browse_url
        or (f"{user_homepage}/browse" if user_homepage else "")
        or ws.get("browse_url")
        or _derive_browse_url(api_base)
    ).rstrip("/")

    missing: list[str] = []
    if not token:
        missing.append("token (or JIRA_AUTHORIZATION)")
    if not api_base:
        missing.append("url (Jira homepage, e.g. https://jira.example.com, or JIRA_URL)")
    if missing:
        raise RuntimeError(
            f"Jira is not configured ({', '.join(missing)} missing). "
            f"Configure your Jira homepage & PAT via install_gui.bat or {path}."
        )
    auth = token if token.lower().startswith("bearer ") else f"Bearer {token}"

    return {
        "authorization": auth,
        "proxy_url": proxy_url,
        "api_base": api_base,
        "browse_url": browse_url,
    }


def _direct_request(
    cfg: dict[str, str],
    method: str,
    api_path: str,
    *,
    params: dict[str, Any] | None = None,
    data: Any = None,
    timeout: int = 30,
) -> dict[str, Any]:
    path = api_path if api_path.startswith("/") else f"/{api_path}"
    url = f"{cfg['api_base']}{path}"
    if params:
        qs = urlencode([(k, v) for k, v in params.items() if v is not None], doseq=True)
        if qs:
            url = f"{url}{'&' if '?' in url else '?'}{qs}"
    headers = {
        "Authorization": cfg["authorization"],
        "Accept": "application/json",
    }
    encoded: bytes | None = None
    if data is not None:
        encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = Request(url, data=encoded, headers=headers, method=method.upper())
    try:
        with urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            raw = resp.read().decode("utf-8", errors="replace")
    except HTTPError as err:
        raw_err = err.read().decode("utf-8", errors="replace")
        try:
            err_data = json.loads(raw_err) if raw_err.strip() else {}
        except json.JSONDecodeError:
            err_data = raw_err
        return {"status": int(err.code), "data": err_data}
    except URLError as err:
        raise RuntimeError(f"Jira request failed ({url}): {err}") from err

    if not raw.strip():
        return {"status": status, "data": {}}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = raw
    return {"status": status, "data": parsed}


def proxy_request(
    cfg: dict[str, str],
    method: str,
    api_path: str,
    *,
    params: dict[str, Any] | None = None,
    data: Any = None,
    timeout: int = 30,
) -> dict[str, Any]:
    if not str(cfg.get("proxy_url") or "").strip():
        return _direct_request(cfg, method, api_path, params=params, data=data, timeout=timeout)

    path = api_path if api_path.startswith("/") else f"/{api_path}"
    payload: dict[str, Any] = {
        "method": method.lower(),
        "url": f"{cfg['api_base']}{path}",
        "headers": {
            "Authorization": cfg["authorization"],
            "Content-Type": "application/json",
        },
    }
    if params:
        payload["params"] = params
    if data is not None:
        payload["data"] = data

    # Keep proxy body ASCII-only so Chinese survives every gateway hop.
    encoded = json.dumps(payload, ensure_ascii=True).encode("ascii")
    req = Request(
        cfg["proxy_url"],
        data=encoded,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except HTTPError as err:
        body = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Jira proxy HTTP {err.code}: {body}") from err
    except URLError as err:
        raise RuntimeError(f"Jira proxy request failed: {err}") from err

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as err:
        raise RuntimeError(f"Jira proxy returned invalid JSON: {raw}") from err
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Jira proxy returned non-object response: {raw}")
    return parsed


def parse_json_arg(text: str | None, label: str) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text.lstrip("\ufeff"))
    except json.JSONDecodeError as err:
        raise SystemExit(f"Invalid JSON for {label}: {err}") from err


def load_data_arg(data_str: str | None, data_file: str | None) -> Any:
    if data_str is not None and data_file is not None:
        raise SystemExit("Use either --data or --data-file, not both.")
    if data_file is not None:
        if data_file == "-":
            raw_bytes = sys.stdin.buffer.read()
            try:
                content = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                content = raw_bytes.decode(sys.stdin.encoding or "utf-8", errors="replace")
        else:
            with open(data_file, "r", encoding="utf-8-sig") as f:
                content = f.read()
        return parse_json_arg(content, "--data-file")
    return parse_json_arg(data_str, "--data")


def cmd_whoami(cfg: dict[str, str], timeout: int) -> int:
    res = proxy_request(cfg, "get", "/myself", timeout=timeout)
    status = int(res.get("status", 0) or 0)
    if status < 200 or status >= 300:
        print(json.dumps({"ok": False, "status": status, "response": res}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    d = res.get("data") or {}
    summary = {
        "ok": True,
        "displayName": d.get("displayName"),
        "name": d.get("name"),
        "key": d.get("key"),
        "emailAddress": d.get("emailAddress"),
        "browseUrl": cfg["browse_url"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def parse_query_params(raw_json: str | None, kv_list: list[str] | None) -> dict[str, Any] | None:
    params: dict[str, Any] = {}
    if raw_json is not None:
        parsed = parse_json_arg(raw_json, "--params")
        if not isinstance(parsed, dict):
            raise SystemExit("--params must be a JSON object.")
        params.update(parsed)
    for item in kv_list or []:
        if "=" not in item:
            raise SystemExit(f"Invalid --param (expected KEY=VALUE): {item}")
        k, v = item.split("=", 1)
        params[k.strip()] = v
    return params or None


def cmd_request(cfg: dict[str, str], args: argparse.Namespace) -> int:
    params = parse_query_params(args.params, args.param)
    data = load_data_arg(args.data, args.data_file)
    path = args.path if args.path.startswith("/") else f"/{args.path}"

    if args.dry_run:
        preview = {
            "dryRun": True,
            "method": args.method.upper(),
            "url": f"{cfg['api_base']}{path}",
            "params": params,
            "data": data,
        }
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0

    res = proxy_request(cfg, args.method, path, params=params, data=data, timeout=args.timeout)
    status = int(res.get("status", 0) or 0)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if status and (status < 200 or status >= 300):
        return 1
    if not status and "err" in res:
        return 1
    return 0


def _internal_origin(cfg: dict[str, str]) -> str:
    base = cfg["api_base"]
    if "/rest/" in base:
        return base.split("/rest/", 1)[0].rstrip("/")
    return base.rstrip("/")


def _sanitize_filename(name: str, fallback: str = "attachment.bin") -> str:
    cleaned = os.path.basename((name or "").replace("\\", "/")).strip()
    for ch in '<>:"/\\|?*':
        cleaned = cleaned.replace(ch, "_")
    cleaned = cleaned.strip(" .")
    return cleaned or fallback


def _is_suspicious_sso_html(head_bytes: bytes, filename: str) -> bool:
    ext = os.path.splitext((filename or "").lower())[1]
    if ext in (".html", ".htm", ".xhtml"):
        return False
    probe = head_bytes.lstrip()[:96].lower()
    return probe.startswith(b"<!doctype html") or probe.startswith(b"<html")


def _resolve_attachment_source(
    cfg: dict[str, str],
    url_or_id: str,
    *,
    expected_size: int | None = None,
    filename: str = "",
) -> tuple[str, int | None, str]:
    raw = url_or_id.strip()
    origin = _internal_origin(cfg)
    if raw.isdigit():
        meta = proxy_request(cfg, "get", f"/attachment/{raw}", timeout=20)
        status = int(meta.get("status", 0) or 0)
        if status < 200 or status >= 300:
            raise RuntimeError(f"Failed to query attachment metadata {raw}: HTTP {status} {meta}")
        d = meta.get("data") or {}
        content_url = str(d.get("content") or "").strip()
        if not content_url:
            raise RuntimeError(f"Attachment {raw} metadata missing content URL")
        if expected_size is None and d.get("size") is not None:
            expected_size = int(d["size"])
        if not filename and d.get("filename"):
            filename = str(d["filename"])
        raw = content_url

    if "/secure/attachment/" in raw:
        suffix = raw.split("/secure/attachment/", 1)[1]
        return f"{origin}/secure/attachment/{suffix}", expected_size, filename
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw, expected_size, filename
    path = raw if raw.startswith("/") else f"/{raw}"
    return f"{origin}{path}", expected_size, filename


def download_attachment_binary(
    cfg: dict[str, str],
    url_or_id: str,
    out_path: str,
    *,
    chunk_bytes: int = 524288,
    timeout: int = 60,
    skip_existing: bool = False,
    expected_size: int | None = None,
    filename: str = "",
) -> dict[str, Any]:
    internal_url, expected_size, resolved_name = _resolve_attachment_source(
        cfg,
        url_or_id,
        expected_size=expected_size,
        filename=filename,
    )
    final_name = resolved_name or os.path.basename(out_path)
    abs_out = os.path.abspath(out_path)

    if skip_existing and os.path.isfile(abs_out):
        existing_size = os.path.getsize(abs_out)
        size_ok = (expected_size is not None and existing_size == expected_size) or (
            expected_size is None and existing_size > 0
        )
        if size_ok:
            with open(abs_out, "rb") as existing_fh:
                head = existing_fh.read(128)
            if not _is_suspicious_sso_html(head, final_name):
                return {
                    "ok": True,
                    "skipped_existing": True,
                    "attachment": url_or_id,
                    "filename": final_name,
                    "output": abs_out,
                    "bytes_written": existing_size,
                    "expected_size": expected_size,
                    "size_match": True,
                    "chunks": 0,
                }

    os.makedirs(os.path.dirname(abs_out), exist_ok=True)
    tmp_path = f"{abs_out}.tmp.{os.getpid()}"
    written = 0
    chunks = 0
    first_head = b""
    try:
        with open(tmp_path, "wb") as fh:
            if not str(cfg.get("proxy_url") or "").strip():
                req = Request(
                    internal_url,
                    headers={"Authorization": cfg["authorization"]},
                    method="GET",
                )
                with urlopen(req, timeout=timeout) as resp:
                    while True:
                        raw_chunk = resp.read(chunk_bytes)
                        if not raw_chunk:
                            break
                        if chunks == 0:
                            first_head = raw_chunk[:128]
                            if _is_suspicious_sso_html(first_head, final_name):
                                raise RuntimeError(
                                    f"Attachment {url_or_id} ({final_name}) returned HTML/SSO content instead of binary bytes; "
                                    f"check PAT validity or configure proxy_url if behind an SSO gateway."
                                )
                        fh.write(raw_chunk)
                        written += len(raw_chunk)
                        chunks += 1
            else:
                offset = 0
                while True:
                    if expected_size is not None and offset >= expected_size:
                        break
                    end = offset + chunk_bytes - 1
                    if expected_size is not None and end >= expected_size:
                        end = expected_size - 1
                    payload: dict[str, Any] = {
                        "method": "get",
                        "url": internal_url,
                        "headers": {
                            "Authorization": cfg["authorization"],
                            "Range": f"bytes={offset}-{end}",
                        },
                        "responseType": "arraybuffer",
                    }
                    encoded = json.dumps(payload, ensure_ascii=True).encode("ascii")
                    req = Request(
                        cfg["proxy_url"],
                        data=encoded,
                        headers={"Content-Type": "application/json; charset=utf-8"},
                        method="POST",
                    )
                    with urlopen(req, timeout=timeout) as resp:
                        parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
                    status = int(parsed.get("status", 0) or 0)
                    if status == 416:
                        break
                    if status not in (200, 206):
                        raise RuntimeError(f"Attachment chunk download failed at offset {offset}: HTTP {status}")
                    data_obj = parsed.get("data")
                    if isinstance(data_obj, dict) and data_obj.get("type") == "Buffer" and isinstance(data_obj.get("data"), list):
                        raw_chunk = bytes(data_obj["data"])
                    else:
                        raise RuntimeError(f"Unexpected non-Buffer payload from FaaS proxy at offset {offset}: {type(data_obj).__name__}")
                    if not raw_chunk:
                        break
                    if chunks == 0:
                        first_head = raw_chunk[:128]
                        if _is_suspicious_sso_html(first_head, final_name):
                            raise RuntimeError(
                                f"Attachment {url_or_id} ({final_name}) returned HTML/SSO content instead of binary bytes; "
                                f"check PAT validity or internal origin."
                            )
                    fh.write(raw_chunk)
                    written += len(raw_chunk)
                    chunks += 1
                    offset += len(raw_chunk)
                    if status == 200 or len(raw_chunk) < (end - (offset - len(raw_chunk)) + 1):
                        break
        os.replace(tmp_path, abs_out)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    return {
        "ok": True,
        "skipped_existing": False,
        "attachment": url_or_id,
        "filename": final_name,
        "output": abs_out,
        "bytes_written": written,
        "expected_size": expected_size,
        "size_match": (expected_size is None or written == expected_size),
        "chunks": chunks,
    }


def cmd_download_attachment(cfg: dict[str, str], args: argparse.Namespace) -> int:
    res = download_attachment_binary(
        cfg,
        args.attachment,
        args.output,
        chunk_bytes=max(65536, int(args.chunk_bytes)),
        timeout=max(args.timeout, 60),
        skip_existing=bool(args.skip_existing),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("size_match") else 1


def cmd_download_issue_attachments(cfg: dict[str, str], args: argparse.Namespace) -> int:
    issue_key = args.issue_key.strip().upper()
    res = proxy_request(cfg, "get", f"/issue/{issue_key}", params={"fields": "attachment"}, timeout=args.timeout)
    status = int(res.get("status", 0) or 0)
    if status < 200 or status >= 300:
        raise RuntimeError(f"Failed to query issue {issue_key} attachments: HTTP {status} {res}")
    attachments = ((res.get("data") or {}).get("fields") or {}).get("attachment") or []
    out_dir = os.path.abspath(args.output_dir)
    os.makedirs(out_dir, exist_ok=True)
    max_bytes = int(float(args.max_mb) * 1024 * 1024) if args.max_mb and float(args.max_mb) > 0 else 0

    used_names: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    all_ok = True
    for att in attachments:
        att_id = str(att.get("id") or "").strip()
        raw_name = str(att.get("filename") or f"attachment_{att_id}")
        safe_name = _sanitize_filename(raw_name, fallback=f"attachment_{att_id}.bin")
        lower_key = safe_name.lower()
        if lower_key in used_names:
            used_names[lower_key] += 1
            stem, ext = os.path.splitext(safe_name)
            safe_name = f"{stem}_{att_id}{ext}"
        else:
            used_names[lower_key] = 1
        size = int(att.get("size") or 0) if att.get("size") is not None else None
        content_url = str(att.get("content") or att_id).strip()
        target_path = os.path.join(out_dir, safe_name)

        if max_bytes > 0 and size is not None and size > max_bytes:
            items.append(
                {
                    "ok": True,
                    "status": "skipped_too_large",
                    "id": att_id,
                    "filename": safe_name,
                    "size_bytes": size,
                    "size_mb": round(size / (1024 * 1024), 2),
                    "max_mb": float(args.max_mb),
                    "hint": f"Use `download-attachment {att_id} -o \"{target_path}\"` if needed.",
                }
            )
            continue

        try:
            dl = download_attachment_binary(
                cfg,
                content_url,
                target_path,
                chunk_bytes=max(65536, int(args.chunk_bytes)),
                timeout=max(args.timeout, 60),
                skip_existing=bool(args.skip_existing),
                expected_size=size,
                filename=safe_name,
            )
            dl["id"] = att_id
            dl["status"] = "skipped_existing" if dl.get("skipped_existing") else "downloaded"
            if not dl.get("size_match"):
                all_ok = False
            items.append(dl)
        except Exception as err:  # noqa: BLE001
            all_ok = False
            items.append(
                {
                    "ok": False,
                    "status": "error",
                    "id": att_id,
                    "filename": safe_name,
                    "error": str(err),
                }
            )

    print(
        json.dumps(
            {
                "ok": all_ok,
                "issue_key": issue_key,
                "output_dir": out_dir,
                "total": len(attachments),
                "items": items,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if all_ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="ProjectRA Jira REST API v2 helper (PAT via ~/.jira/credentials.json).")
    p.add_argument("--credentials", help="Optional path to credentials JSON (default: ~/.jira/credentials.json).")
    p.add_argument("--timeout", type=int, default=30, help="HTTP timeout in seconds (default: 30).")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("whoami", help="Verify PAT authentication against /rest/api/2/myself.")

    req = sub.add_parser("request", help="Send a Jira REST API v2 request via the team FaaS proxy.")
    req.add_argument("method", choices=["get", "post", "put", "delete", "GET", "POST", "PUT", "DELETE"])
    req.add_argument("path", help="REST API v2 path, e.g. /myself, /search, /issue/RA-12345.")
    req.add_argument("-p", "--param", action="append", help="Query parameter as KEY=VALUE (repeatable, PowerShell-safe).")
    req.add_argument("--params", help="Query string parameters as a JSON object.")
    req.add_argument("--data", help="Request body as JSON string.")
    req.add_argument("--data-file", help="Read JSON request body from file path (or '-' for stdin).")
    req.add_argument("--dry-run", action="store_true", help="Print sanitized request preview without sending.")

    dl = sub.add_parser("download-attachment", help="Losslessly download a Jira attachment via FaaS proxy (responseType=arraybuffer + Range chunks).")
    dl.add_argument("attachment", help="Jira attachment ID (e.g. 10001) or attachment content URL.")
    dl.add_argument("-o", "--output", required=True, help="Local output file path.")
    dl.add_argument("--chunk-bytes", type=int, default=524288, help="Range chunk size in bytes (default 524288 = 512KB).")
    dl.add_argument("--skip-existing", action="store_true", help="Skip download if output already exists with matching byte size and valid header.")

    dl_all = sub.add_parser("download-issue-attachments", help="Batch-download all attachments of a Jira issue into a directory.")
    dl_all.add_argument("issue_key", help="Jira issue key, e.g. RA-12345.")
    dl_all.add_argument("-o", "--output-dir", required=True, help="Local destination directory (e.g. <task_dir>/attachments).")
    dl_all.add_argument("--skip-existing", action="store_true", help="Skip attachments already present locally with matching byte size.")
    dl_all.add_argument("--max-mb", type=float, default=100.0, help="Skip single attachments larger than this MB threshold (0 = unlimited, default 100).")
    dl_all.add_argument("--chunk-bytes", type=int, default=524288, help="Range chunk size in bytes (default 524288 = 512KB).")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.credentials)
        if args.command == "whoami":
            return cmd_whoami(cfg, args.timeout)
        if args.command == "download-attachment":
            return cmd_download_attachment(cfg, args)
        if args.command == "download-issue-attachments":
            return cmd_download_issue_attachments(cfg, args)
        return cmd_request(cfg, args)
    except Exception as err:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
