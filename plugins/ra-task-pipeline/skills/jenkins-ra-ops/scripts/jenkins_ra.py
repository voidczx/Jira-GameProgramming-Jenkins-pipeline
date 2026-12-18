#!/usr/bin/env python3
"""
Local Jenkins CLI helper for ProjectRA (reads base URL & credentials from ~/.jenkins/credentials.json).

Uses Python 3 standard library only. Loads credentials from:
  1. ~/.jenkins/credentials.json  (keys: url, user, token)
  2. Environment variables JENKINS_URL / JENKINS_USER / JENKINS_API_TOKEN
Never prints tokens or Authorization headers.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_CRED_PATH = os.path.expanduser("~/.jenkins/credentials.json")
DEFAULT_FOLDER = "RA"
TAG_RE = re.compile(r"<[^>]+>")
ERROR_LINE_RE = re.compile(
    r"(\berror\b\s*[:(\[]|\bfatal error\b|\bfailed\b|exception|exitcode=[1-9]|assertion failed|build failed|returned exit code [1-9]|\[-\s*werror)",
    re.IGNORECASE,
)
SVN_REV_RE = re.compile(r"(?:SVNRevision|SVN_REVISION)[=:]\s*(\d+)")


class JenkinsError(RuntimeError):
    pass


def _normalize_homepage(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "http://" + s
    p = urllib.parse.urlsplit(s)
    if p.scheme in ("http", "https") and p.netloc:
        return f"{p.scheme}://{p.netloc}".rstrip("/")
    return s.rstrip("/")


def _discover_workspace_jenkins_url() -> str:
    """Best-effort static discovery of Jenkins homepage URL from local project workspace files."""
    roots: List[str] = []
    env_root = os.environ.get("RA_PROJECT_ROOT", "").strip()
    if env_root:
        roots.append(env_root)
    for cfg_path in (
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "config.json"),
        os.path.expanduser("~/.gemini/config/plugins/ra-task-pipeline/config.json"),
        os.path.expanduser("~/.ra-task-pipeline/config.json"),
    ):
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8-sig") as f:
                    pr = str((json.load(f) or {}).get("project_root") or "").strip()
                if pr:
                    roots.append(pr)
            except Exception:
                pass
    cwd = os.getcwd()
    roots.append(cwd)
    for drv in ("C", "D", "E", "F"):
        roots.append(f"{drv}:\\Zero")

    url_re = re.compile(r"https?://[^\s'\"`<>()]*jenkins[^\s'\"`<>()]*", re.IGNORECASE)
    seen = set()
    for r in roots:
        nr = os.path.normcase(os.path.abspath(r))
        if nr in seen or not os.path.isdir(r):
            continue
        seen.add(nr)
        candidates: List[str] = []
        for sub, ext, limit in (
            (os.path.join(".agents", "wiki", "jenkins"), ".md", 10),
            (os.path.join("Tools", "Jenkins"), ".py", 220),
        ):
            base = os.path.join(r, sub)
            if not os.path.isdir(base):
                continue
            found = 0
            for dirpath, _, filenames in os.walk(base):
                for fn in sorted(filenames):
                    if not fn.lower().endswith(ext):
                        continue
                    if ext == ".py" and fn.lower().startswith("test_"):
                        continue
                    candidates.append(os.path.join(dirpath, fn))
                    found += 1
                    if found >= limit:
                        break
                if found >= limit:
                    break
        for fp in candidates:
            try:
                with open(fp, "r", encoding="utf-8-sig", errors="replace") as f:
                    txt = f.read(65536)
            except OSError:
                continue
            for m in url_re.finditer(txt):
                raw = m.group(0).rstrip(".,;:)]}>")
                if any(tok in raw.lower() for tok in ("example.com", "your-jenkins", "<", ">", "{", "}")):
                    continue
                home = _normalize_homepage(raw)
                if home:
                    return home
    return ""


def load_credentials(cred_path: Optional[str] = None) -> Tuple[str, str, str]:
    path = cred_path or os.environ.get("JENKINS_CREDENTIALS_FILE") or DEFAULT_CRED_PATH
    url = os.environ.get("JENKINS_URL", "").strip()
    user = os.environ.get("JENKINS_USER", "").strip()
    token = os.environ.get("JENKINS_API_TOKEN", "").strip()

    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as f:
            cfg = json.load(f)
        url = url or str(cfg.get("url", "")).strip()
        user = user or str(cfg.get("user", "")).strip()
        token = token or str(cfg.get("token", "")).strip()

    if url:
        url = _normalize_homepage(url)
    else:
        url = _discover_workspace_jenkins_url()

    if not (url and user and token):
        raise JenkinsError(
            f"Missing Jenkins credentials. Configure {path} (url/user/token) "
            "or set JENKINS_URL, JENKINS_USER, JENKINS_API_TOKEN."
        )
    return url.rstrip("/"), user, token


class JenkinsClient:
    def __init__(self, base_url: str, user: str, token: str, timeout: int = 20):
        self.base_url = base_url.rstrip("/")
        self.user = user
        self._auth_header = "Basic " + base64.b64encode(f"{user}:{token}".encode("utf-8")).decode("ascii")
        self.timeout = timeout

    def _full_url(self, path_or_url: str) -> str:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            return path_or_url
        if not path_or_url.startswith("/"):
            path_or_url = "/" + path_or_url
        return self.base_url + path_or_url

    def request(
        self,
        path_or_url: str,
        method: str = "GET",
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, Dict[str, str], bytes]:
        url = self._full_url(path_or_url)
        req_headers = {"Authorization": self._auth_header}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp_headers, resp.read()
        except urllib.error.HTTPError as e:
            body_preview = ""
            try:
                body_preview = strip_html(e.read().decode("utf-8", errors="replace")).strip()[:400]
            except Exception:
                pass
            raise JenkinsError(f"HTTP {e.code} {e.reason} for {method} {url}" + (f": {body_preview}" if body_preview else "")) from None
        except urllib.error.URLError as e:
            raise JenkinsError(f"Network error for {method} {url}: {e.reason}") from None

    def get_json(self, path_or_url: str) -> Any:
        _, _, body = self.request(path_or_url, method="GET")
        return json.loads(body.decode("utf-8"))

    def normalize_job_path(self, job_spec: str, default_folder: str = DEFAULT_FOLDER) -> str:
        """Convert 'PS5', 'RA/PS5', '/job/RA/job/PS5', or full URL to '/job/RA/job/PS5'."""
        spec = job_spec.strip()
        if spec.startswith("http://") or spec.startswith("https://"):
            parsed = urllib.parse.urlparse(spec)
            path = parsed.path.rstrip("/")
            # Strip trailing build number if a build URL was pasted
            parts = path.split("/")
            if parts and parts[-1].isdigit():
                path = "/".join(parts[:-1])
            return path
        spec = spec.strip("/")
        if spec.startswith("job/"):
            return "/" + spec
        segments = [s for s in spec.split("/") if s]
        if default_folder and (not segments or segments[0] != default_folder):
            folder_segs = [s for s in default_folder.strip("/").split("/") if s]
            segments = folder_segs + segments
        return "".join(f"/job/{urllib.parse.quote(seg, safe='')}" for seg in segments)

    def normalize_folder_path(self, folder: str) -> str:
        folder = folder.strip("/")
        if not folder:
            return ""
        if folder.startswith("job/"):
            return "/" + folder
        return "".join(f"/job/{urllib.parse.quote(seg, safe='')}" for seg in folder.split("/") if seg)


def strip_html(text: str) -> str:
    return html.unescape(TAG_RE.sub("", text))


def fmt_ts(ms: Optional[int]) -> str:
    if not ms:
        return "-"
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def fmt_dur(ms: Optional[int]) -> str:
    if ms is None:
        return "-"
    sec = int(round(ms / 1000))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m{s:02d}s"


def extract_params(build_json: Dict[str, Any]) -> List[Dict[str, Any]]:
    for act in build_json.get("actions", []):
        if "ParametersAction" in act.get("_class", ""):
            return [
                {"name": p.get("name"), "value": p.get("value"), "class": p.get("_class", "").split(".")[-1]}
                for p in act.get("parameters", [])
            ]
    return []


def extract_causes(build_json: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for act in build_json.get("actions", []):
        if "CauseAction" in act.get("_class", ""):
            for c in act.get("causes", []):
                desc = c.get("shortDescription")
                if desc:
                    out.append(desc)
    return out


def extract_scm_summary(build_json: Dict[str, Any]) -> Dict[str, Any]:
    info: Dict[str, Any] = {"svn_revisions": [], "git_revisions": [], "changes_count": 0}
    desc = build_json.get("description") or ""
    m = SVN_REV_RE.search(desc)
    if m:
        info["description_svn_revision"] = m.group(1)
    for cs in build_json.get("changeSets", []):
        items = cs.get("items", [])
        info["changes_count"] += len(items)
        for rev in cs.get("revisions", []) or []:
            info["svn_revisions"].append(rev)
    for act in build_json.get("actions", []):
        if "BuildData" in act.get("_class", ""):
            lbr = act.get("lastBuiltRevision") or {}
            if lbr.get("SHA1"):
                info["git_revisions"].append(
                    {
                        "sha1": lbr["SHA1"][:12],
                        "branches": [b.get("name") for b in lbr.get("branch", [])],
                    }
                )
    return info


def get_job_param_defs(client: JenkinsClient, job_path: str) -> List[Dict[str, Any]]:
    data = client.get_json(
        f"{job_path}/api/json?tree=property[parameterDefinitions[name,type,description,choices,defaultParameterValue[value]]]"
    )
    for prop in data.get("property", []):
        if "parameterDefinitions" in prop:
            return prop["parameterDefinitions"]
    return []


def resolve_build_ref(client: JenkinsClient, job_path: str, build_ref: str) -> Tuple[int, Dict[str, Any]]:
    if build_ref.isdigit():
        num = int(build_ref)
        return num, client.get_json(f"{job_path}/{num}/api/json")
    data = client.get_json(f"{job_path}/{build_ref}/api/json")
    return int(data["number"]), data


# ---------- Commands ----------


def cmd_whoami(client: JenkinsClient, args: argparse.Namespace) -> None:
    who = client.get_json("/whoAmI/api/json")
    if args.json:
        print(json.dumps({"url": client.base_url, "whoAmI": who}, ensure_ascii=False, indent=2))
    else:
        print(f"URL: {client.base_url}")
        print(f"Authenticated: {who.get('authenticated')} | Name: {who.get('name')} | Authorities: {who.get('authorities')}")


def _collect_jobs(client: JenkinsClient, folder_path: str, recursive: bool, prefix: str = "") -> List[Dict[str, Any]]:
    tree = (
        "jobs[name,_class,color,inQueue,url,"
        "lastBuild[number,building,result,timestamp,duration,estimatedDuration,url,description],"
        "lastCompletedBuild[number,result,timestamp]]"
    )
    data = client.get_json(f"{folder_path}/api/json?tree={tree}")
    rows: List[Dict[str, Any]] = []
    for j in data.get("jobs", []):
        cls = (j.get("_class") or "").split(".")[-1]
        full_name = f"{prefix}{j['name']}"
        if cls == "Folder":
            rows.append({"name": full_name, "class": cls, "status": "FOLDER", "url": j.get("url")})
            if recursive:
                sub_path = f"{folder_path}/job/{urllib.parse.quote(j['name'], safe='')}"
                rows.extend(_collect_jobs(client, sub_path, True, prefix=f"{full_name}/"))
            continue
        lb = j.get("lastBuild") or {}
        building = bool(lb.get("building"))
        status = "BUILDING" if building else (lb.get("result") or j.get("color") or "NOTBUILT")
        elapsed_ms = (
            int(time.time() * 1000) - lb["timestamp"]
            if building and lb.get("timestamp")
            else lb.get("duration")
        )
        rows.append(
            {
                "name": full_name,
                "class": cls,
                "number": lb.get("number"),
                "status": status,
                "building": building,
                "inQueue": bool(j.get("inQueue")),
                "timestamp": lb.get("timestamp"),
                "startTime": fmt_ts(lb.get("timestamp")),
                "durationMs": elapsed_ms,
                "estimatedDurationMs": lb.get("estimatedDuration"),
                "description": lb.get("description") or "",
                "url": lb.get("url") or j.get("url"),
            }
        )
    return rows


def cmd_list(client: JenkinsClient, args: argparse.Namespace) -> None:
    folder_path = client.normalize_folder_path(args.folder)
    rows = _collect_jobs(client, folder_path, args.recursive)
    flt = args.status.lower()
    if flt != "all":
        if flt == "building":
            rows = [r for r in rows if r.get("building") or r.get("inQueue")]
        elif flt == "failed":
            rows = [r for r in rows if str(r.get("status", "")).upper() in ("FAILURE", "UNSTABLE", "ABORTED")]
        elif flt == "success":
            rows = [r for r in rows if str(r.get("status", "")).upper() == "SUCCESS"]

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return

    print(f"Folder: {folder_path or '/'} | Count: {len(rows)}")
    for r in rows:
        if r["class"] == "Folder":
            print(f"  [Folder] {r['name']}/")
            continue
        num = f"#{r['number']}" if r.get("number") is not None else "#-"
        qtag = " [IN_QUEUE]" if r.get("inQueue") else ""
        dur = fmt_dur(r.get("durationMs"))
        est = f" / est {fmt_dur(r.get('estimatedDurationMs'))}" if r.get("building") and r.get("estimatedDurationMs", -1) > 0 else ""
        print(f"  - {r['name']:28s} {num:7s} {r['status']:10s}{qtag} | {r['startTime']} | {dur}{est}")


def cmd_status(client: JenkinsClient, args: argparse.Namespace) -> None:
    job_path = client.normalize_job_path(args.job, args.folder)
    num, b = resolve_build_ref(client, job_path, args.build)
    wf: Optional[Dict[str, Any]] = None
    try:
        wf = client.get_json(f"{job_path}/{num}/wfapi/describe")
    except JenkinsError:
        wf = None

    summary = {
        "jobPath": job_path,
        "number": num,
        "url": b.get("url"),
        "building": b.get("building"),
        "result": b.get("result") or ("BUILDING" if b.get("building") else None),
        "startTime": fmt_ts(b.get("timestamp")),
        "duration": fmt_dur(
            int(time.time() * 1000) - b["timestamp"] if b.get("building") and b.get("timestamp") else b.get("duration")
        ),
        "estimatedDuration": fmt_dur(b.get("estimatedDuration")) if b.get("estimatedDuration", -1) > 0 else "-",
        "description": b.get("description") or "",
        "causes": extract_causes(b),
        "scm": extract_scm_summary(b),
        "parameters": extract_params(b),
        "stages": [
            {
                "id": s.get("id"),
                "name": s.get("name"),
                "status": s.get("status"),
                "duration": fmt_dur(s.get("durationMillis")),
                "error": s.get("error"),
            }
            for s in (wf.get("stages", []) if wf else [])
        ],
    }

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    print(f"Build: {job_path} #{num} | Status: {summary['result']} | URL: {summary['url']}")
    print(f"Started: {summary['startTime']} | Duration: {summary['duration']} (est: {summary['estimatedDuration']})")
    if summary["description"]:
        print(f"Description: {summary['description']}")
    if summary["causes"]:
        print("Causes: " + " ; ".join(summary["causes"]))
    if summary["scm"]["svn_revisions"] or summary["scm"]["git_revisions"]:
        print("SCM: " + json.dumps(summary["scm"], ensure_ascii=False))
    if summary["parameters"]:
        print("Parameters:")
        for p in summary["parameters"]:
            print(f"  - {p['name']} = {json.dumps(p['value'], ensure_ascii=False)}")
    if summary["stages"]:
        print("Stages:")
        for s in summary["stages"]:
            err = f" | ERR: {s['error'].get('message')}" if isinstance(s.get("error"), dict) else ""
            print(f"  - [{s['id']}] {s['name']}: {s['status']} ({s['duration']}){err}")


def cmd_history(client: JenkinsClient, args: argparse.Namespace) -> None:
    job_path = client.normalize_job_path(args.job, args.folder)
    data = client.get_json(
        f"{job_path}/api/json?tree=builds[number,building,result,timestamp,duration,description,actions[causes[shortDescription]]]{{0,{args.limit}}}"
    )
    builds = data.get("builds", [])
    if args.json:
        print(json.dumps(builds, ensure_ascii=False, indent=2))
        return
    print(f"History: {job_path} (latest {len(builds)})")
    for b in builds:
        building = bool(b.get("building"))
        st = "BUILDING" if building else (b.get("result") or "-")
        dur_ms = int(time.time() * 1000) - b["timestamp"] if building and b.get("timestamp") else b.get("duration")
        causes = extract_causes(b)
        cause_str = causes[0] if causes else ""
        desc = f" | {b['description']}" if b.get("description") else ""
        print(f"  #{b['number']:<6} {st:10s} | {fmt_ts(b.get('timestamp'))} | {fmt_dur(dur_ms):8s} | {cause_str}{desc}")


def cmd_diagnose(client: JenkinsClient, args: argparse.Namespace) -> None:
    job_path = client.normalize_job_path(args.job, args.folder)
    num, b = resolve_build_ref(client, job_path, args.build)
    wf = client.get_json(f"{job_path}/{num}/wfapi/describe")

    report: Dict[str, Any] = {
        "jobPath": job_path,
        "number": num,
        "url": b.get("url"),
        "result": b.get("result") or ("BUILDING" if b.get("building") else None),
        "startTime": fmt_ts(b.get("timestamp")),
        "causes": extract_causes(b),
        "parameters": extract_params(b),
        "scm": extract_scm_summary(b),
        "detectedSvnRevisions": [],
        "failedStages": [],
    }
    svn_revs = set()
    if report["scm"].get("description_svn_revision"):
        svn_revs.add(report["scm"]["description_svn_revision"])
    for r in report["scm"].get("svn_revisions", []):
        if r.get("revision"):
            svn_revs.add(str(r["revision"]))

    target_statuses = {"FAILED", "UNSTABLE", "ABORTED"}
    if args.include_in_progress:
        target_statuses.add("IN_PROGRESS")

    for s in wf.get("stages", []):
        if s.get("status") not in target_statuses:
            continue
        stage_entry: Dict[str, Any] = {
            "id": s.get("id"),
            "name": s.get("name"),
            "status": s.get("status"),
            "duration": fmt_dur(s.get("durationMillis")),
            "error": s.get("error"),
            "nodes": [],
        }
        try:
            detail = client.get_json(f"{job_path}/{num}/execution/node/{s['id']}/wfapi/describe")
        except JenkinsError as ex:
            stage_entry["describeError"] = str(ex)
            report["failedStages"].append(stage_entry)
            continue

        for node in detail.get("stageFlowNodes", []):
            if node.get("status") not in target_statuses and not node.get("error"):
                continue
            param_desc = node.get("parameterDescription") or ""
            for m in SVN_REV_RE.finditer(param_desc):
                svn_revs.add(m.group(1))
            node_entry: Dict[str, Any] = {
                "id": node.get("id"),
                "name": node.get("name"),
                "status": node.get("status"),
                "error": node.get("error"),
                "command": param_desc.strip()[:1000],
                "errorLines": [],
                "logTail": "",
            }
            try:
                nlog = client.get_json(f"{job_path}/{num}/execution/node/{node['id']}/wfapi/log")
                clean = strip_html(nlog.get("text", ""))
                for m in SVN_REV_RE.finditer(clean):
                    svn_revs.add(m.group(1))
                err_lines = [ln.strip() for ln in clean.splitlines() if ERROR_LINE_RE.search(ln)]
                node_entry["logLength"] = len(clean)
                node_entry["errorLines"] = err_lines[-60:]
                node_entry["logTail"] = clean[-args.tail_chars :]
            except JenkinsError as ex:
                node_entry["logError"] = str(ex)
            stage_entry["nodes"].append(node_entry)
        report["failedStages"].append(stage_entry)

    report["detectedSvnRevisions"] = sorted(svn_revs)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    print(f"=== DIAGNOSE {job_path} #{num} ({report['result']}) ===")
    print(f"URL: {report['url']} | Started: {report['startTime']}")
    if report["detectedSvnRevisions"]:
        print(f"Detected SVN Revisions: {', '.join(report['detectedSvnRevisions'])}")
    if report["causes"]:
        print("Causes: " + " ; ".join(report["causes"]))
    if report["parameters"]:
        kv = ", ".join(f"{p['name']}={p['value']}" for p in report["parameters"])
        print(f"Parameters: {kv}")
    if not report["failedStages"]:
        print("No FAILED/UNSTABLE/ABORTED stages found in wfapi/describe.")
        return

    for st in report["failedStages"]:
        print(f"\n--- Stage [{st['id']}] {st['name']} ({st['status']}, {st['duration']}) ---")
        if st.get("error"):
            print(f"Stage Error: {st['error']}")
        for nd in st["nodes"]:
            print(f"  Node [{nd['id']}] {nd['name']} ({nd['status']})")
            if nd.get("command"):
                print(f"  Command: {nd['command']}")
            if nd.get("errorLines"):
                print("  Key Error Lines:")
                for ln in nd["errorLines"][-25:]:
                    print("    " + ln)
            if nd.get("logTail") and not args.errors_only:
                print(f"  Log Tail (last {args.tail_chars} chars of {nd.get('logLength', 0)}):")
                print(nd["logTail"])


def cmd_log(client: JenkinsClient, args: argparse.Namespace) -> None:
    job_path = client.normalize_job_path(args.job, args.folder)
    num, _ = resolve_build_ref(client, job_path, args.build)

    if args.node:
        nlog = client.get_json(f"{job_path}/{num}/execution/node/{args.node}/wfapi/log")
        text = strip_html(nlog.get("text", ""))
        if args.grep:
            rx = re.compile(args.grep, re.IGNORECASE)
            text = "\n".join(ln for ln in text.splitlines() if rx.search(ln))
        print(text[-args.tail_bytes :] if args.tail_bytes and not args.grep else text)
        return

    if args.offset is not None:
        _, hdrs, body = client.request(f"{job_path}/{num}/logText/progressiveText?start={args.offset}")
        text = body.decode("utf-8", errors="replace")
        next_size = hdrs.get("x-text-size", "?")
        more = hdrs.get("x-more-data", "false")
        if args.grep:
            rx = re.compile(args.grep, re.IGNORECASE)
            text = "\n".join(ln for ln in text.splitlines() if rx.search(ln))
        print(f"# offset={args.offset} next_offset={next_size} more_data={more}")
        print(text)
        return

    # Safe tail fetch without downloading tens of MB: probe X-Text-Size first
    size = 0
    try:
        _, hdrs, _ = client.request(f"{job_path}/{num}/logText/progressiveText?start=0", method="HEAD")
        size = int(hdrs.get("x-text-size", "0"))
    except Exception:
        size = 0
    if size <= 0:
        _, hdrs, _ = client.request(f"{job_path}/{num}/logText/progressiveText?start=9999999999", method="GET")
        size = int(hdrs.get("x-text-size", "0"))

    start = max(0, size - args.tail_bytes)
    _, hdrs, body = client.request(f"{job_path}/{num}/logText/progressiveText?start={start}", method="GET")
    text = body.decode("utf-8", errors="replace")
    if args.grep:
        rx = re.compile(args.grep, re.IGNORECASE)
        text = "\n".join(ln for ln in text.splitlines() if rx.search(ln))
    print(f"# build={job_path}#{num} total_bytes={size} fetched_from={start} more_data={hdrs.get('x-more-data', 'false')}")
    print(text)


def cmd_params(client: JenkinsClient, args: argparse.Namespace) -> None:
    job_path = client.normalize_job_path(args.job, args.folder)
    defs = get_job_param_defs(client, job_path)
    if args.json:
        print(json.dumps(defs, ensure_ascii=False, indent=2))
        return
    print(f"Parameter Definitions for {job_path} ({len(defs)}):")
    for d in defs:
        default_val = (d.get("defaultParameterValue") or {}).get("value")
        choices = f" choices={d['choices']}" if d.get("choices") else ""
        desc = f" — {d['description']}" if d.get("description") else ""
        print(f"  - {d['name']} ({d.get('type')}) default={json.dumps(default_val, ensure_ascii=False)}{choices}{desc}")


def cmd_queue(client: JenkinsClient, args: argparse.Namespace) -> None:
    data = client.get_json("/queue/api/json?tree=items[id,blocked,buildable,stuck,why,inQueueSince,task[name,url]]")
    items = data.get("items", [])
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return
    print(f"Queue items: {len(items)}")
    for it in items:
        task = it.get("task") or {}
        print(
            f"  - id={it.get('id')} | {task.get('name')} | since={fmt_ts(it.get('inQueueSince'))} "
            f"| blocked={it.get('blocked')} stuck={it.get('stuck')} | why={it.get('why')}"
        )


def cmd_agents(client: JenkinsClient, args: argparse.Namespace) -> None:
    if args.name:
        qname = urllib.parse.quote(args.name, safe="")
        data = client.get_json(
            f"/computer/{qname}/api/json?tree=displayName,offline,temporarilyOffline,offlineCauseReason,idle,numExecutors,"
            "executors[currentExecutable[fullDisplayName,url,timestamp]]"
        )
        computers = [data]
    else:
        data = client.get_json(
            "/computer/api/json?tree=computer[displayName,offline,temporarilyOffline,offlineCauseReason,idle,numExecutors,"
            "executors[currentExecutable[fullDisplayName,url,timestamp]]]"
        )
        computers = data.get("computer", [])

    if args.json:
        print(json.dumps(computers, ensure_ascii=False, indent=2))
        return
    for c in computers:
        state = "OFFLINE" if c.get("offline") else ("IDLE" if c.get("idle") else "BUSY")
        running = [
            e["currentExecutable"]["fullDisplayName"]
            for e in c.get("executors", [])
            if e.get("currentExecutable")
        ]
        busy_str = f" | running: {', '.join(running)}" if running else ""
        reason = f" | reason: {c.get('offlineCauseReason')}" if c.get("offline") and c.get("offlineCauseReason") else ""
        print(f"  - {c.get('displayName'):24s} {state:8s} ({len(running)}/{c.get('numExecutors', 0)}){busy_str}{reason}")


def cmd_artifacts(client: JenkinsClient, args: argparse.Namespace) -> None:
    job_path = client.normalize_job_path(args.job, args.folder)
    num, b = resolve_build_ref(client, job_path, args.build)
    arts = b.get("artifacts", [])
    if args.download:
        rel = args.download.lstrip("/")
        _, _, content = client.request(f"{job_path}/{num}/artifact/{urllib.parse.quote(rel, safe='/')}")
        out_path = args.out or os.path.basename(rel)
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "wb") as f:
            f.write(content)
        print(f"Downloaded {rel} ({len(content)} bytes) -> {out_path}")
        return
    if args.json:
        print(json.dumps(arts, ensure_ascii=False, indent=2))
        return
    print(f"Artifacts for {job_path} #{num} ({len(arts)}):")
    for a in arts:
        print(f"  - {a.get('relativePath')}")


def _parse_kv_pairs(pairs: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for item in pairs:
        if "=" not in item:
            raise JenkinsError(f"Invalid parameter '{item}', expected KEY=VALUE")
        k, v = item.split("=", 1)
        out[k.strip()] = v
    return out


def _format_param_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if val is None:
        return ""
    return str(val)


def _trigger_build(
    client: JenkinsClient,
    job_path: str,
    params: Dict[str, str],
    has_params: bool,
    dry_run: bool,
    wait_start: int,
) -> Dict[str, Any]:
    endpoint = f"{job_path}/buildWithParameters" if has_params else f"{job_path}/build"
    result: Dict[str, Any] = {
        "jobPath": job_path,
        "endpoint": endpoint,
        "parameters": params,
        "dryRun": dry_run,
    }
    if dry_run:
        return result

    body = urllib.parse.urlencode(params).encode("utf-8") if has_params else b""
    headers = {"Content-Type": "application/x-www-form-urlencoded"} if has_params else {}
    status, resp_headers, _ = client.request(endpoint, method="POST", data=body, headers=headers)
    loc = resp_headers.get("location")
    result["httpStatus"] = status
    result["queueLocation"] = loc

    if loc and wait_start > 0:
        q_url = loc.rstrip("/") + "/api/json"
        deadline = time.time() + wait_start
        while time.time() < deadline:
            time.sleep(1.5)
            try:
                q = client.get_json(q_url)
            except JenkinsError:
                continue
            exe = q.get("executable")
            if exe and exe.get("url"):
                result["startedBuildNumber"] = exe.get("number")
                result["startedBuildUrl"] = exe.get("url")
                b = client.get_json(exe["url"].rstrip("/") + "/api/json")
                result["verifiedParameters"] = extract_params(b)
                result["verifiedCauses"] = extract_causes(b)
                break
            result["queueWhy"] = q.get("why")
            if q.get("cancelled"):
                result["cancelled"] = True
                break
    return result


def cmd_build(client: JenkinsClient, args: argparse.Namespace) -> None:
    job_path = client.normalize_job_path(args.job, args.folder)
    defs = get_job_param_defs(client, job_path)
    def_map = {d["name"]: d for d in defs}
    overrides = _parse_kv_pairs(args.param or [])

    if not args.allow_unknown_params:
        unknown = [k for k in overrides if k not in def_map]
        if unknown:
            raise JenkinsError(f"Unknown parameter(s) for {job_path}: {', '.join(unknown)}. Valid: {', '.join(def_map.keys())}")

    final_params: Dict[str, str] = {}
    for d in defs:
        default_val = (d.get("defaultParameterValue") or {}).get("value")
        final_params[d["name"]] = _format_param_value(default_val)
    final_params.update(overrides)

    res = _trigger_build(client, job_path, final_params, bool(defs or final_params), args.dry_run, args.wait_start)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if args.dry_run:
        print(f"[DRY-RUN] POST {res['endpoint']}")
        for k, v in final_params.items():
            print(f"  {k} = {json.dumps(v, ensure_ascii=False)}")
        return
    print(f"Triggered {job_path} -> HTTP {res.get('httpStatus')} | Queue: {res.get('queueLocation')}")
    if res.get("startedBuildNumber"):
        print(f"Started Build: #{res['startedBuildNumber']} ({res['startedBuildUrl']})")
        print("Verified Parameters:")
        for p in res.get("verifiedParameters", []):
            print(f"  - {p['name']} = {json.dumps(p['value'], ensure_ascii=False)}")
    elif res.get("queueWhy"):
        print(f"Still in queue: {res['queueWhy']}")


def cmd_rebuild(client: JenkinsClient, args: argparse.Namespace) -> None:
    job_path = client.normalize_job_path(args.job, args.folder)
    num, b = resolve_build_ref(client, job_path, args.build)
    orig_params = extract_params(b)
    params = {p["name"]: _format_param_value(p["value"]) for p in orig_params}
    overrides = _parse_kv_pairs(args.override or [])

    defs = get_job_param_defs(client, job_path)
    def_names = {d["name"] for d in defs}
    if def_names:
        unknown = [k for k in overrides if k not in def_names]
        if unknown:
            raise JenkinsError(f"Unknown override parameter(s) for {job_path}: {', '.join(unknown)}")
    params.update(overrides)

    res = _trigger_build(client, job_path, params, bool(defs or params), args.dry_run, args.wait_start)
    res["sourceBuildNumber"] = num
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if args.dry_run:
        print(f"[DRY-RUN] Rebuild {job_path} from #{num} -> POST {res['endpoint']}")
        for k, v in params.items():
            print(f"  {k} = {json.dumps(v, ensure_ascii=False)}")
        return
    print(f"Rebuilt {job_path} from #{num} -> HTTP {res.get('httpStatus')} | Queue: {res.get('queueLocation')}")
    if res.get("startedBuildNumber"):
        print(f"Started Build: #{res['startedBuildNumber']} ({res['startedBuildUrl']})")
        print("Verified Parameters:")
        for p in res.get("verifiedParameters", []):
            print(f"  - {p['name']} = {json.dumps(p['value'], ensure_ascii=False)}")
    elif res.get("queueWhy"):
        print(f"Still in queue: {res['queueWhy']}")


def cmd_stop(client: JenkinsClient, args: argparse.Namespace) -> None:
    job_path = client.normalize_job_path(args.job, args.folder)
    num, b = resolve_build_ref(client, job_path, args.build)
    if not b.get("building"):
        print(f"{job_path} #{num} is not currently building (result={b.get('result')}).")
        return
    endpoint = f"{job_path}/{num}/stop"
    if args.dry_run:
        print(f"[DRY-RUN] POST {endpoint}")
        return
    status, _, _ = client.request(endpoint, method="POST", data=b"")
    print(f"Stop requested for {job_path} #{num} -> HTTP {status}")


def cmd_cancel_queue(client: JenkinsClient, args: argparse.Namespace) -> None:
    endpoint = f"/queue/cancelItem?id={args.queue_id}"
    if args.dry_run:
        print(f"[DRY-RUN] POST {endpoint}")
        return
    status, _, _ = client.request(endpoint, method="POST", data=b"")
    print(f"Cancel queue item {args.queue_id} -> HTTP {status}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="ProjectRA Jenkins CLI helper (read/diagnose/build/rebuild/stop).")
    p.add_argument("--creds", help="Optional path to credentials JSON (default: ~/.jenkins/credentials.json)")
    p.add_argument("--folder", default=DEFAULT_FOLDER, help="Default Jenkins folder prefix (default: RA; use '' for root)")
    p.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("whoami", help="Verify Jenkins authentication")
    sp.set_defaults(func=cmd_whoami)

    sp = sub.add_parser("list", help="List jobs and latest build status in a folder")
    sp.add_argument("--recursive", action="store_true", help="Recurse into subfolders (e.g. Trigger)")
    sp.add_argument("--status", default="all", choices=["all", "building", "failed", "success"], help="Filter by status")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("status", help="Inspect detailed build status, parameters, SCM, and stages")
    sp.add_argument("job", help="Job name (e.g. PS5, Win, Editor) or full path/URL")
    sp.add_argument("build", nargs="?", default="lastBuild", help="Build number or lastBuild/lastFailedBuild/lastSuccessfulBuild")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("history", help="Show recent build history for a job")
    sp.add_argument("job")
    sp.add_argument("--limit", type=int, default=10)
    sp.set_defaults(func=cmd_history)

    sp = sub.add_parser("diagnose", help="Inspect failed stages, error lines, SVN revision, and clean node log tails")
    sp.add_argument("job")
    sp.add_argument("build", nargs="?", default="lastFailedBuild", help="Default: lastFailedBuild")
    sp.add_argument("--tail-chars", type=int, default=6000, help="Characters of clean node log tail per failed node")
    sp.add_argument("--errors-only", action="store_true", help="Print only matched error lines without raw tail")
    sp.add_argument("--include-in-progress", action="store_true", help="Also inspect currently IN_PROGRESS stages")
    sp.set_defaults(func=cmd_diagnose)

    sp = sub.add_parser("log", help="Read stage node log or safe tail of console log")
    sp.add_argument("job")
    sp.add_argument("build", nargs="?", default="lastBuild")
    sp.add_argument("--node", help="Specific wfapi execution node ID (preferred for pipeline stage logs)")
    sp.add_argument("--tail-bytes", type=int, default=32768, help="Tail byte count for console log (default: 32768)")
    sp.add_argument("--offset", type=int, help="Explicit byte offset for incremental progressiveText polling")
    sp.add_argument("--grep", help="Case-insensitive regex filter")
    sp.set_defaults(func=cmd_log)

    sp = sub.add_parser("params", help="Inspect job parameter definitions and defaults")
    sp.add_argument("job")
    sp.set_defaults(func=cmd_params)

    sp = sub.add_parser("queue", help="List Jenkins build queue")
    sp.set_defaults(func=cmd_queue)

    sp = sub.add_parser("agents", help="Inspect Jenkins build agents and executors")
    sp.add_argument("name", nargs="?", help="Optional specific agent name (e.g. MS_Win_Trunk_01)")
    sp.set_defaults(func=cmd_agents)

    sp = sub.add_parser("artifacts", help="List or download build artifacts")
    sp.add_argument("job")
    sp.add_argument("build", nargs="?", default="lastBuild")
    sp.add_argument("--download", help="Relative artifact path to download")
    sp.add_argument("--out", help="Output file path when using --download")
    sp.set_defaults(func=cmd_artifacts)

    sp = sub.add_parser("build", help="Trigger a parameterized build")
    sp.add_argument("job")
    sp.add_argument("--param", "-p", action="append", help="KEY=VALUE override (repeatable)")
    sp.add_argument("--allow-unknown-params", action="store_true")
    sp.add_argument("--wait-start", type=int, default=20, help="Seconds to wait for queue item to start (default: 20)")
    sp.add_argument("--dry-run", action="store_true", help="Print request without triggering")
    sp.set_defaults(func=cmd_build)

    sp = sub.add_parser("rebuild", help="Rebuild a job using exact parameters from a previous build")
    sp.add_argument("job")
    sp.add_argument("build", nargs="?", default="lastFailedBuild", help="Source build number or ref (default: lastFailedBuild)")
    sp.add_argument("--override", "-o", action="append", help="Optional KEY=VALUE override (repeatable)")
    sp.add_argument("--wait-start", type=int, default=20, help="Seconds to wait for queue item to start (default: 20)")
    sp.add_argument("--dry-run", action="store_true", help="Print cloned parameters without triggering")
    sp.set_defaults(func=cmd_rebuild)

    sp = sub.add_parser("stop", help="Stop a currently running build")
    sp.add_argument("job")
    sp.add_argument("build", nargs="?", default="lastBuild")
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(func=cmd_stop)

    sp = sub.add_parser("cancel-queue", help="Cancel a queued item by queue ID")
    sp.add_argument("queue_id", type=int)
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(func=cmd_cancel_queue)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        base_url, user, token = load_credentials(args.creds)
        client = JenkinsClient(base_url, user, token)
        args.func(client, args)
        return 0
    except JenkinsError as ex:
        print(f"ERROR: {ex}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
