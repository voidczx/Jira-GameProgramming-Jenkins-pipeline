#!/usr/bin/env python3
"""Zero-token pure-Python Jira query helper for ra-task-pipeline & feishu-bridge.

Reuses `skills/jira-ra-ops/scripts/jira_api.py` (no duplicated proxy/PAT logic) and
cross-references local `coordinator.sqlite` (read-only) + `.BugFix/` / `.RuntimeVerification/`
task workspaces so callers can see both Jira status and live local pipeline status in one call.

Never prints or exposes credentials/tokens.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
JIRA_SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "jira-ra-ops" / "scripts"
RA_TASK_FLOW_SKILL_MD = PLUGIN_ROOT / "skills" / "ra-task-flow" / "SKILL.md"

for _p in (SCRIPT_DIR, JIRA_SCRIPTS_DIR):
    _ps = str(_p)
    if _ps not in sys.path:
        sys.path.insert(0, _ps)

from common import (  # noqa: E402
    DEFAULT_COORDINATOR_DB,
    configure_utf8_stdio,
    load_plugin_config,
)
import jira_api  # noqa: E402
from task_workspace import _discover_tasks  # noqa: E402

JIRA_KEY_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9]{1,9}-\d+)\b")

VALID_SCOPES = ("mine", "related", "all", "reported", "watched", "search")

SCOPE_LABELS = {
    "mine": "分配给我（未完成）",
    "related": "与我相关（未完成）",
    "all": "分配给我（含已完成）",
    "reported": "我报告的（未完成）",
    "watched": "我关注的（未完成）",
    "search": "关键词检索",
}

LIST_FIELDS = "summary,status,issuetype,priority,assignee,reporter,updated,created"
ISSUE_FIELDS = (
    "summary,description,status,issuetype,priority,assignee,reporter,"
    "updated,created,attachment,labels,components,parent,subtasks"
)


def extract_jira_key(raw: str) -> Optional[str]:
    """Extract a normalized Jira issue key (e.g. RA-12345) from a key or browse URL."""
    m = JIRA_KEY_RE.search((raw or "").strip())
    return m.group(1).upper() if m else None


def escape_jql_text(text: str) -> str:
    """Escape a user search phrase safely for inclusion in a double-quoted JQL string."""
    cleaned = " ".join((text or "").split())
    cleaned = cleaned.replace("\\", "\\\\").replace('"', '\\"')
    return cleaned


def build_jql(scope: str, *, project: str = "RA", query: str = "") -> str:
    """Build JQL for the requested scope."""
    norm_scope = (scope or "mine").strip().lower()
    if norm_scope not in VALID_SCOPES:
        raise ValueError(f"Unsupported scope {scope!r}; expected one of: {', '.join(VALID_SCOPES)}")

    clauses: List[str] = []
    proj = (project or "").strip().upper()
    if proj and proj not in ("*", "ALL"):
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,19}", proj):
            raise ValueError(f"Invalid Jira project key: {project!r}")
        clauses.append(f"project = {proj}")

    if norm_scope == "mine":
        clauses.append("assignee = currentUser()")
        clauses.append("statusCategory != Done")
    elif norm_scope == "related":
        clauses.append("(assignee = currentUser() OR reporter = currentUser() OR watcher = currentUser())")
        clauses.append("statusCategory != Done")
    elif norm_scope == "all":
        clauses.append("assignee = currentUser()")
    elif norm_scope == "reported":
        clauses.append("reporter = currentUser()")
        clauses.append("statusCategory != Done")
    elif norm_scope == "watched":
        clauses.append("watcher = currentUser()")
        clauses.append("statusCategory != Done")
    elif norm_scope == "search":
        esc = escape_jql_text(query)
        if not esc:
            raise ValueError("Search scope requires a non-empty --query keyword.")
        clauses.append(f'(summary ~ "{esc}" OR description ~ "{esc}")')

    where = " AND ".join(clauses)
    return f"{where} ORDER BY updated DESC" if where else "ORDER BY updated DESC"


def _load_coordinator_index(db_path: Path) -> Dict[str, List[Dict[str, Any]]]:
    """Read-only lookup of non-closed tasks and active leases from coordinator.sqlite, indexed by jira_key."""
    by_key: Dict[str, List[Dict[str, Any]]] = {}
    if not db_path.is_file():
        return by_key
    conn: Optional[sqlite3.Connection] = None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row

        lease_by_task: Dict[str, str] = {}
        lease_by_conv: Dict[str, str] = {}
        try:
            for lr in conn.execute(
                "SELECT task_id, conv_id, resource_mode FROM leases WHERE status = 'ACTIVE'"
            ).fetchall():
                tid = str(lr["task_id"] or "")
                cid = str(lr["conv_id"] or "")
                mode = str(lr["resource_mode"] or "")
                if tid:
                    lease_by_task[tid] = mode
                if cid:
                    lease_by_conv[cid] = mode
        except sqlite3.Error:
            pass

        rows = conn.execute(
            """
            SELECT task_id, jira_key, task_type, task_dir, conv_id, title, summary, phase, status, updated_at
            FROM tasks
            WHERE UPPER(COALESCE(status, '')) NOT IN ('CLOSED', 'ARCHIVED')
              AND UPPER(COALESCE(phase, '')) NOT IN ('CLOSED', 'ARCHIVED')
            ORDER BY updated_at DESC
            """
        ).fetchall()
        for r in rows:
            jk = extract_jira_key(str(r["jira_key"] or "") or str(r["task_id"] or ""))
            if not jk:
                continue
            tid = str(r["task_id"] or "")
            cid = str(r["conv_id"] or "")
            by_key.setdefault(jk, []).append(
                {
                    "task_id": tid,
                    "task_type": str(r["task_type"] or ""),
                    "task_dir": str(r["task_dir"] or ""),
                    "conv_id": cid,
                    "title": str(r["title"] or ""),
                    "summary": str(r["summary"] or ""),
                    "phase": str(r["phase"] or ""),
                    "status": str(r["status"] or ""),
                    "lease_mode": lease_by_task.get(tid) or lease_by_conv.get(cid) or "",
                    "updated_at": r["updated_at"],
                }
            )
    except sqlite3.Error:
        return {}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return by_key


def _load_workspace_index(project_root: Path) -> Dict[str, List[Dict[str, Any]]]:
    """Scan local .BugFix/ and .RuntimeVerification/ dirs and index them by jira_key."""
    by_key: Dict[str, List[Dict[str, Any]]] = {}
    if not project_root.is_dir():
        return by_key
    try:
        tasks = _discover_tasks(project_root, include_untracked=True)
    except Exception:
        return by_key
    tasks.sort(key=lambda t: str(t.get("updated_at") or ""), reverse=True)
    for t in tasks:
        jk = extract_jira_key(str(t.get("jira_key") or "") or str(t.get("task_id") or ""))
        if not jk:
            continue
        by_key.setdefault(jk, []).append(
            {
                "task_id": str(t.get("task_id") or ""),
                "task_type": str(t.get("task_type") or ""),
                "phase": str(t.get("phase") or ""),
                "tracked": bool(t.get("tracked", True)),
                "conv_id": str(t.get("conversation_id") or ""),
                "task_dir": str(t.get("task_dir") or ""),
                "open_decisions": int(t.get("open_decisions") or 0),
                "updated_at": str(t.get("updated_at") or ""),
            }
        )
    return by_key


def collect_pipeline_context(
    plugin_cfg: Dict[str, Any],
    *,
    project_root: Optional[Path] = None,
    coordinator_db: Optional[Path] = None,
) -> Dict[str, Dict[str, Any]]:
    """Build `{JIRA_KEY: {'active_task': ..., 'workspace': ...}}` from local state."""
    root = project_root or Path(str(plugin_cfg.get("project_root") or r"C:\Zero"))
    db = coordinator_db or Path(str(plugin_cfg.get("coordinator_db_path") or DEFAULT_COORDINATOR_DB))
    coord_idx = _load_coordinator_index(db)
    ws_idx = _load_workspace_index(root)

    keys = set(coord_idx.keys()) | set(ws_idx.keys())
    out: Dict[str, Dict[str, Any]] = {}
    for k in keys:
        c_list = coord_idx.get(k) or []
        w_list = ws_idx.get(k) or []
        out[k] = {
            "active_task": c_list[0] if c_list else None,
            "workspace": w_list[0] if w_list else None,
        }
    return out


def _user_display(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    return str(obj.get("displayName") or obj.get("name") or "").strip()


def _clean_description(raw: Any, max_chars: int = 700) -> str:
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    # Collapse excessive blank lines
    text = re.sub(r"\n{3,}", "\n\n", text)
    if len(text) > max_chars:
        text = text[: max(1, max_chars - 3)].rstrip() + "..."
    return text


def normalize_issue(
    raw_issue: Dict[str, Any],
    browse_url: str,
    pipeline_map: Dict[str, Dict[str, Any]],
    *,
    include_detail: bool = False,
) -> Dict[str, Any]:
    key = str(raw_issue.get("key") or "").strip().upper()
    fields = raw_issue.get("fields") or {}
    status_obj = fields.get("status") or {}
    status_cat = (status_obj.get("statusCategory") or {}).get("name") or ""
    itype_obj = fields.get("issuetype") or {}
    prio_obj = fields.get("priority") or {}

    base_browse = browse_url.rstrip("/")
    pipe = pipeline_map.get(key) or {"active_task": None, "workspace": None}

    item: Dict[str, Any] = {
        "key": key,
        "url": f"{base_browse}/{key}" if (key and base_browse) else "",
        "summary": str(fields.get("summary") or "").strip(),
        "issuetype": str(itype_obj.get("name") or "").strip(),
        "status": str(status_obj.get("name") or "").strip(),
        "status_category": str(status_cat).strip(),
        "priority": str(prio_obj.get("name") or "").strip(),
        "assignee": _user_display(fields.get("assignee")),
        "reporter": _user_display(fields.get("reporter")),
        "updated": str(fields.get("updated") or "").strip(),
        "created": str(fields.get("created") or "").strip(),
        "pipeline": pipe,
    }

    if include_detail:
        attachments_raw = fields.get("attachment") or []
        atts: List[Dict[str, Any]] = []
        for a in attachments_raw:
            if not isinstance(a, dict):
                continue
            atts.append(
                {
                    "id": str(a.get("id") or ""),
                    "filename": str(a.get("filename") or ""),
                    "size": int(a.get("size") or 0),
                }
            )
        parent = fields.get("parent") or {}
        comps = [str(c.get("name") or "") for c in (fields.get("components") or []) if isinstance(c, dict) and c.get("name")]
        labels = [str(lb) for lb in (fields.get("labels") or []) if str(lb).strip()]
        item.update(
            {
                "description_preview": _clean_description(fields.get("description")),
                "attachments": atts,
                "attachment_count": len(atts),
                "components": comps,
                "labels": labels,
                "parent_key": str(parent.get("key") or ""),
                "parent_summary": str(((parent.get("fields") or {}).get("summary")) or ""),
                "subtask_count": len(fields.get("subtasks") or []),
            }
        )
    return item


def _extract_http_error(res: Dict[str, Any]) -> str:
    data = res.get("data")
    if isinstance(data, dict):
        errs = data.get("errorMessages") or []
        if errs:
            return "; ".join(str(e) for e in errs)
        if data.get("message"):
            return str(data["message"])
    if res.get("err"):
        return str(res["err"])
    return f"HTTP {res.get('status', 'unknown')}"


def query_issues(
    *,
    scope: str = "mine",
    project: str = "RA",
    query: str = "",
    limit: int = 15,
    credentials: Optional[str] = None,
    timeout: int = 20,
    plugin_cfg: Optional[Dict[str, Any]] = None,
    project_root: Optional[Path] = None,
    coordinator_db: Optional[Path] = None,
) -> Dict[str, Any]:
    cfg = jira_api.load_config(credentials)
    pcfg = plugin_cfg if plugin_cfg is not None else load_plugin_config()

    norm_scope = "search" if (query and scope == "mine") else (scope or "mine").strip().lower()
    jql = build_jql(norm_scope, project=project, query=query)
    clamped = max(1, min(int(limit), 50))

    res = jira_api.proxy_request(
        cfg,
        "get",
        "/search",
        params={"jql": jql, "maxResults": clamped, "fields": LIST_FIELDS},
        timeout=timeout,
    )
    status = int(res.get("status", 0) or 0)
    if status < 200 or status >= 300:
        return {
            "ok": False,
            "http_status": status,
            "error": f"Jira search failed: {_extract_http_error(res)}",
            "jql": jql,
        }

    data = res.get("data") or {}
    raw_issues = data.get("issues") or []
    pipe_map = collect_pipeline_context(pcfg, project_root=project_root, coordinator_db=coordinator_db)
    issues = [normalize_issue(it, cfg["browse_url"], pipe_map, include_detail=False) for it in raw_issues]

    return {
        "ok": True,
        "scope": norm_scope,
        "scope_label": SCOPE_LABELS.get(norm_scope, norm_scope),
        "project": (project or "").strip().upper(),
        "query": query,
        "jql": jql,
        "total": int(data.get("total", len(issues)) or 0),
        "returned": len(issues),
        "browse_url": cfg["browse_url"],
        "skill_path": str(RA_TASK_FLOW_SKILL_MD),
        "zero_project_id": str(pcfg.get("zero_project_id") or ""),
        "issues": issues,
    }


def query_issue_detail(
    raw_key: str,
    *,
    credentials: Optional[str] = None,
    timeout: int = 20,
    plugin_cfg: Optional[Dict[str, Any]] = None,
    project_root: Optional[Path] = None,
    coordinator_db: Optional[Path] = None,
) -> Dict[str, Any]:
    key = extract_jira_key(raw_key)
    if not key:
        return {"ok": False, "http_status": 400, "error": f"无法识别有效的 Jira 单号：{raw_key!r}"}

    cfg = jira_api.load_config(credentials)
    pcfg = plugin_cfg if plugin_cfg is not None else load_plugin_config()

    res = jira_api.proxy_request(
        cfg,
        "get",
        f"/issue/{key}",
        params={"fields": ISSUE_FIELDS},
        timeout=timeout,
    )
    status = int(res.get("status", 0) or 0)
    if status < 200 or status >= 300:
        return {
            "ok": False,
            "http_status": status,
            "key": key,
            "error": f"查询 Jira 单 {key} 失败：{_extract_http_error(res)}",
        }

    raw_issue = res.get("data") or {}
    pipe_map = collect_pipeline_context(pcfg, project_root=project_root, coordinator_db=coordinator_db)
    issue = normalize_issue(raw_issue, cfg["browse_url"], pipe_map, include_detail=True)

    return {
        "ok": True,
        "browse_url": cfg["browse_url"],
        "skill_path": str(RA_TASK_FLOW_SKILL_MD),
        "zero_project_id": str(pcfg.get("zero_project_id") or ""),
        "issue": issue,
    }


def _format_human_list(result: Dict[str, Any]) -> str:
    issues = result.get("issues") or []
    hdr = f"Jira [{result.get('scope_label')}] total={result.get('total')} returned={len(issues)}"
    if not issues:
        return hdr + "\n(no matching issues)"
    lines = [hdr]
    for i, it in enumerate(issues, start=1):
        pipe = it.get("pipeline") or {}
        act = pipe.get("active_task")
        ws = pipe.get("workspace")
        if act:
            p_tag = f" [ACTIVE:{act.get('phase')} conv={str(act.get('conv_id') or '')[:8]}]"
        elif ws:
            p_tag = f" [WORKSPACE:{ws.get('phase')}]"
        else:
            p_tag = ""
        lines.append(
            f"{i:2d}. {it['key']} [{it['issuetype']}/{it['status']}/{it['priority']}] "
            f"{it['summary']}{p_tag}"
        )
    return "\n".join(lines)


def _format_human_issue(result: Dict[str, Any]) -> str:
    it = result["issue"]
    pipe = it.get("pipeline") or {}
    lines = [
        f"{it['key']} — {it['summary']}",
        f"  URL: {it['url']}",
        f"  Type: {it['issuetype']} | Status: {it['status']} | Priority: {it['priority']}",
        f"  Assignee: {it['assignee'] or '-'} | Reporter: {it['reporter'] or '-'} | Updated: {it['updated']}",
        f"  Attachments: {it.get('attachment_count', 0)}",
    ]
    if pipe.get("active_task"):
        act = pipe["active_task"]
        lines.append(
            f"  Pipeline ACTIVE: {act.get('task_id')} phase={act.get('phase')} conv={str(act.get('conv_id') or '')[:8]}"
        )
    elif pipe.get("workspace"):
        ws = pipe["workspace"]
        lines.append(f"  Workspace: {ws.get('task_dir')} phase={ws.get('phase')}")
    if it.get("description_preview"):
        lines.append("  Description:\n    " + it["description_preview"].replace("\n", "\n    "))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Zero-token Jira query + local pipeline status helper.")
    p.add_argument("--credentials", default=None, help="Optional Jira credentials JSON path.")
    p.add_argument("--config", default="", help="Optional ra-task-pipeline config.json override.")
    p.add_argument("--project-root", default="", help="Optional Zero project root override.")
    p.add_argument("--coordinator-db", default="", help="Optional coordinator.sqlite override.")
    p.add_argument("--timeout", type=int, default=20, help="HTTP timeout in seconds (default: 20).")

    sub = p.add_subparsers(dest="command", required=True)

    ls = sub.add_parser("list", help="List Jira issues enriched with local pipeline status.")
    ls.add_argument("--scope", choices=list(VALID_SCOPES), default="mine", help="Query scope (default: mine).")
    ls.add_argument("--project", default="RA", help="Jira project key (default: RA; use '*' for all).")
    ls.add_argument("--query", default="", help="Keyword query for search scope.")
    ls.add_argument("--limit", type=int, default=15, help="Max issues to return (default: 15, max: 50).")
    ls.add_argument("--json", action="store_true", help="Output structured JSON.")

    det = sub.add_parser("issue", help="Fetch single Jira issue detail enriched with local pipeline status.")
    det.add_argument("key", help="Jira key (e.g. RA-12345) or browse URL.")
    det.add_argument("--json", action="store_true", help="Output structured JSON.")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    pcfg = load_plugin_config(Path(args.config) if args.config else None)
    proj_root = Path(args.project_root) if args.project_root else None
    coord_db = Path(args.coordinator_db) if args.coordinator_db else None

    try:
        if args.command == "list":
            res = query_issues(
                scope=args.scope,
                project=args.project,
                query=args.query,
                limit=args.limit,
                credentials=args.credentials,
                timeout=args.timeout,
                plugin_cfg=pcfg,
                project_root=proj_root,
                coordinator_db=coord_db,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif res.get("ok"):
                print(_format_human_list(res))
            else:
                print(res.get("error") or "Jira query failed", file=sys.stderr)
            return 0 if res.get("ok") else 1

        res = query_issue_detail(
            args.key,
            credentials=args.credentials,
            timeout=args.timeout,
            plugin_cfg=pcfg,
            project_root=proj_root,
            coordinator_db=coord_db,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res.get("ok"):
            print(_format_human_issue(res))
        else:
            print(res.get("error") or "Jira issue query failed", file=sys.stderr)
        return 0 if res.get("ok") else 1
    except Exception as ex:  # noqa: BLE001
        err_obj = {"ok": False, "error": str(ex)}
        if getattr(args, "json", False):
            print(json.dumps(err_obj, ensure_ascii=False, indent=2))
        else:
            print(f"Error: {ex}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
