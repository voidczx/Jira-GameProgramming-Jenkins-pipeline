#!/usr/bin/env python3
"""Zero-token background Jenkins build watcher for ra-task-pipeline (Editor-aware).

Supports ProjectRA's RA/Editor auto-trigger nuances:
  1. Waits a post-commit settle window (default 35s) for upstream triggers.
  2. Inspects BOTH running builds (`history`/`status`) and queued items (`queue`).
  3. If Editor is already running when we commit, waits for that build to finish,
     then verifies whether our commit was included via BOTH checkout SVN revision
     (`scm.svn_revisions`) AND `[commit generated]` output (`Committed revision` +
     `svn log -v`).
  4. If Editor finishes without our commit (or is idle after settle) AND has no
     running or queued follow-up build:
       - Default safe mode: runs `jenkins_ra.py rebuild Editor <last> -o SKIP_FETCH_ENGINE=true --dry-run`
         and exits with code `4` (`NEEDS_MANUAL_REBUILD`) so Agent/User can confirm.
       - Opt-in `--allow-auto-rebuild` mode (explicitly pre-authorized by user):
         triggers `rebuild Editor <last> -o SKIP_FETCH_ENGINE=true` at most once
         (refusing auto-rebuild if the prior missed build already failed) and
         continues watching the newly triggered build to completion.

Exit codes:
  0 = All watched jobs reached SUCCESS covering >= svn_rev
  2 = A build covering >= svn_rev failed (FAILURE / UNSTABLE / ABORTED; auto-diagnosed)
  3 = Timeout or `--once` snapshot while still building/queued
  4 = NEEDS_MANUAL_REBUILD (idle & no build covered svn_rev; includes dry-run preview)
  1 = Configuration, argument, or runtime error
"""

from __future__ import annotations

import argparse
import os
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from common import (  # noqa: E402
    DEFAULT_JENKINS_CLI,
    append_text,
    atomic_write_json,
    configure_utf8_stdio,
    discover_workspace_jenkins_url,
    load_plugin_config,
    now_human,
    now_iso,
    python_cli_prefix,
    read_json,
    sanitize_slug,
)

REV_IN_TEXT_RE = re.compile(r"(?:\br|rev(?:ision)?[=: ]+)(\d{5,9})\b", re.IGNORECASE)
PURE_REV_RE = re.compile(r"^\s*r?(\d{5,9})\s*$", re.IGNORECASE)
COMMITTED_REV_RE = re.compile(r"Committed revision\s+(\d+)\.", re.IGNORECASE)
SVN_LOG_PATH_RE = re.compile(r"^\s+[AMDR]\s+(.+?)(?:\s+\(from .+\))?$")
TERMINAL_FAIL_RESULTS = {"FAILURE", "UNSTABLE", "ABORTED"}


def normalize_job_path(job: str, folder: str) -> str:
    raw = job.strip()
    if raw.startswith("http://") or raw.startswith("https://"):
        parts = raw.split("/job/", 1)
        if len(parts) == 2:
            return "/job/" + parts[1].strip("/")
    if raw.startswith("/job/"):
        return raw.rstrip("/")
    segs: List[str] = []
    if folder.strip():
        segs.extend(s for s in folder.strip("/").split("/") if s)
    segs.extend(s for s in raw.strip("/").split("/") if s)
    return "".join(f"/job/{s}" for s in segs)


def extract_revisions_from_status(status_obj: Dict[str, Any]) -> List[int]:
    revs: List[int] = []

    def _add(val: Any) -> None:
        if val is None:
            return
        try:
            n = int(str(val).lstrip("rR").strip())
            if n > 0 and n not in revs:
                revs.append(n)
        except (TypeError, ValueError):
            pass

    scm = status_obj.get("scm") or {}
    _add(scm.get("description_svn_revision"))
    for entry in scm.get("svn_revisions") or []:
        if isinstance(entry, dict):
            _add(entry.get("revision"))
        else:
            _add(entry)

    desc = str(status_obj.get("description") or "")
    for m in REV_IN_TEXT_RE.finditer(desc):
        _add(m.group(1))

    for param in status_obj.get("parameters") or []:
        if not isinstance(param, dict):
            continue
        pname = str(param.get("name") or "").lower()
        if any(tok in pname for tok in ("svn", "rev", "changelist", "cl")):
            pval = str(param.get("value") or "")
            m = PURE_REV_RE.match(pval) or REV_IN_TEXT_RE.search(pval)
            if m:
                _add(m.group(1))

    return sorted(revs)


def extract_svn_module_url(status_obj: Dict[str, Any]) -> str:
    scm = status_obj.get("scm") or {}
    for entry in scm.get("svn_revisions") or []:
        if isinstance(entry, dict) and entry.get("module"):
            return str(entry["module"]).strip()
    return ""


_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def run_jenkins_json(
    jenkins_cli: Path,
    folder: str,
    subargs: List[str],
    timeout_sec: int = 45,
) -> Any:
    cmd = [sys.executable, str(jenkins_cli), "--json", "--folder", folder] + subargs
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
        err = (res.stderr or res.stdout or "").strip()[:500]
        raise RuntimeError(f"jenkins_ra.py {' '.join(subargs)} failed (rc={res.returncode}): {err}")
    return json.loads(res.stdout)


def run_jenkins_text(
    jenkins_cli: Path,
    folder: str,
    subargs: List[str],
    timeout_sec: int = 45,
) -> str:
    cmd = [sys.executable, str(jenkins_cli), "--folder", folder] + subargs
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
        err = (res.stderr or res.stdout or "").strip()[:500]
        raise RuntimeError(f"jenkins_ra.py {' '.join(subargs)} failed (rc={res.returncode}): {err}")
    return res.stdout or ""


def get_job_queue_items(jenkins_cli: Path, folder: str, job: str) -> List[Dict[str, Any]]:
    expected_suffix = normalize_job_path(job, folder).rstrip("/") + "/"
    items = run_jenkins_json(jenkins_cli, folder, ["queue"])
    if not isinstance(items, list):
        return []
    matched: List[Dict[str, Any]] = []
    for it in items:
        task = it.get("task") or {}
        url = str(task.get("url") or "").rstrip("/") + "/"
        if expected_suffix in url:
            matched.append(
                {
                    "id": it.get("id"),
                    "blocked": bool(it.get("blocked")),
                    "stuck": bool(it.get("stuck")),
                    "why": it.get("why") or "",
                    "inQueueSince": it.get("inQueueSince"),
                }
            )
    return matched


def fetch_svn_changed_paths(repo_url: str, rev: int, timeout_sec: int = 20) -> List[str]:
    if not repo_url or rev <= 0 or not shutil.which("svn"):
        return []
    res = subprocess.run(
        ["svn", "log", "-v", "-r", str(rev), repo_url],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        creationflags=_CREATE_NO_WINDOW,
    )
    if res.returncode != 0:
        return []
    paths: List[str] = []
    for line in (res.stdout or "").splitlines():
        m = SVN_LOG_PATH_RE.match(line)
        if m:
            paths.append(m.group(1).strip())
    return paths


def match_generated_artifacts(committed_paths: List[str], generated_paths: List[str]) -> List[str]:
    if not committed_paths or not generated_paths:
        return []
    norm_gen = [p.replace("\\", "/") for p in generated_paths]
    hits: List[str] = []

    def _add_hit(path: str) -> None:
        if path not in hits:
            hits.append(path)

    for raw in committed_paths:
        cp = raw.replace("\\", "/").lstrip("/")
        lower = cp.lower()
        stem = Path(cp).stem.lower()
        if lower.endswith(".ts"):
            # TypeScript/Foo/Bar.ts -> Content/JavaScript/Foo/Bar.js or Content/Generated/.../Bar.uasset
            rel_js = re.sub(r"^typescript/", "content/javascript/", lower)
            rel_js = re.sub(r"\.ts$", ".js", rel_js)
            for gp in norm_gen:
                gpl = gp.lower()
                if gpl.endswith(rel_js) or (f"/{stem}.js" in gpl) or (f"/{stem}.uasset" in gpl and "content/generated/" in gpl):
                    _add_hit(gp)
        elif lower.startswith("source/") or lower.endswith((".cpp", ".h", ".cs")):
            for gp in norm_gen:
                gpl = gp.lower()
                if "binaries/win64/unrealeditor-" in gpl or "typing/ue/" in gpl:
                    _add_hit(gp)
        elif "localization/" in lower:
            for gp in norm_gen:
                if "content/localization/" in gp.lower():
                    _add_hit(gp)
    return hits


def inspect_generated_commit(
    jenkins_cli: Path,
    folder: str,
    job: str,
    build_number: int,
    status_obj: Dict[str, Any],
    committed_paths: List[str],
) -> Dict[str, Any]:
    """Read safe log tail (24KB) for `[commit generated]` SVN revision and inspect changed paths."""
    gen_rev: Optional[int] = None
    log_error = ""
    try:
        tail = run_jenkins_text(
            jenkins_cli,
            folder,
            [
                "log",
                job,
                str(build_number),
                "--tail-bytes",
                "24576",
                "--grep",
                "Committed revision|commit generated|Nothing to commit",
            ],
            timeout_sec=30,
        )
        matches = COMMITTED_REV_RE.findall(tail)
        if matches:
            gen_rev = int(matches[-1])
    except Exception as ex:
        log_error = str(ex)

    repo_url = extract_svn_module_url(status_obj)
    gen_paths: List[str] = []
    if gen_rev is not None and repo_url:
        try:
            gen_paths = fetch_svn_changed_paths(repo_url, gen_rev)
        except Exception:
            gen_paths = []

    matched_artifacts = match_generated_artifacts(committed_paths, gen_paths)
    return {
        "generated_commit_rev": gen_rev,
        "generated_paths_count": len(gen_paths),
        "generated_paths_sample": gen_paths[:20],
        "matched_generated_artifacts": matched_artifacts,
        "log_error": log_error,
    }


def evaluate_build_coverage(
    target_rev: int,
    status_obj: Dict[str, Any],
    gen_info: Optional[Dict[str, Any]] = None,
) -> Tuple[str, Optional[int], str]:
    """Return (verdict, checkout_rev, reason).

    verdict in {"COVERED", "COVERED_BY_GENERATED_ARTIFACTS", "MISSED", "UNCERTAIN"}.
    """
    revs = extract_revisions_from_status(status_obj)
    checkout_rev = max(revs) if revs else None

    if checkout_rev is not None:
        if checkout_rev >= target_rev:
            return "COVERED", checkout_rev, f"checkout_rev r{checkout_rev} >= target r{target_rev}"
        return "MISSED", checkout_rev, f"checkout_rev r{checkout_rev} < target r{target_rev}"

    if gen_info:
        gen_rev = gen_info.get("generated_commit_rev")
        hits = gen_info.get("matched_generated_artifacts") or []
        if gen_rev is not None and gen_rev < target_rev:
            return "MISSED", None, f"generated_commit r{gen_rev} < target r{target_rev}"
        if gen_rev is not None and gen_rev > target_rev and hits:
            return (
                "COVERED_BY_GENERATED_ARTIFACTS",
                None,
                f"generated_commit r{gen_rev} matched artifacts: {', '.join(hits[:5])}",
            )
    return "UNCERTAIN", None, "SCM checkout revision unavailable and generated artifacts inconclusive"


def collect_diagnose_summary(
    job: str,
    build_number: int,
    jenkins_cli: Path,
    folder: str,
    task_dir: Optional[Path],
) -> Dict[str, Any]:
    diag = run_jenkins_json(
        jenkins_cli,
        folder,
        ["diagnose", job, str(build_number), "--errors-only"],
        timeout_sec=60,
    )
    saved_file = ""
    if task_dir is not None:
        safe_job = sanitize_slug(job.replace("/", "-"))
        out_path = task_dir / "_pipeline" / f"jenkins_diagnose_{safe_job}_{build_number}.json"
        atomic_write_json(out_path, diag)
        saved_file = str(out_path.resolve())

    compact_stages: List[Dict[str, Any]] = []
    for stg in diag.get("failedStages") or []:
        err_lines: List[str] = []
        for nd in stg.get("nodes") or []:
            for ln in (nd.get("errorLines") or [])[:15]:
                err_lines.append(str(ln))
        compact_stages.append(
            {
                "name": stg.get("name"),
                "status": stg.get("status"),
                "error_lines_sample": err_lines[:20],
            }
        )
    return {
        "diagnose_file": saved_file,
        "detected_svn_revisions": diag.get("detectedSvnRevisions") or [],
        "failed_stages": compact_stages,
    }


def build_rebuild_args(job: str, source_build: str, overrides: List[str], dry_run: bool, wait_start: int = 25) -> List[str]:
    cmd = ["rebuild", job, source_build]
    for ov in overrides:
        cmd.extend(["--override", ov])
    if dry_run:
        cmd.append("--dry-run")
    else:
        cmd.extend(["--wait-start", str(wait_start)])
    return cmd


def _record_watch_results(task_dir: Path, target_rev: int, results: Dict[str, Dict[str, Any]], overall: str) -> None:
    sp = task_dir / "_pipeline" / "state.json"
    if not sp.is_file():
        return
    st = read_json(sp)
    st.setdefault("jenkins", {})["watches"] = list(results.values())
    st["jenkins"]["last_overall"] = overall
    st["jenkins"]["last_checked_at"] = now_iso()
    if overall == "SUCCESS":
        st["phase"] = "CLOSEOUT_WAIT"
    elif overall == "NEEDS_MANUAL_REBUILD":
        st["phase"] = "BLOCKED_OR_DECISION"
    st["updated_at"] = now_iso()
    atomic_write_json(sp, st)

    dlv = task_dir / "_pipeline" / "DELIVERY.md"
    lines = [f"## Jenkins 打板监护结果 ({now_human()} | 目标 `r{target_rev}` | 总结: `{overall}`)\n"]
    for job, info in results.items():
        bnum = f"#{info['build_number']}" if info.get("build_number") is not None else "#-"
        url = info.get("url") or "-"
        ck = f"r{info['checkout_rev']}" if info.get("checkout_rev") else "未上报"
        gen = info.get("generated_commit") or {}
        gen_rev = f"r{gen['generated_commit_rev']}" if gen.get("generated_commit_rev") else "无"
        lines.append(
            f"- **{job}** {bnum}: `{info['state']}` | verdict=`{info.get('coverage_verdict', '-')}` "
            f"| checkout={ck} | 生成物提交={gen_rev} | 耗时={info.get('duration', '-')} | {url}\n"
        )
        if info.get("skipped_builds"):
            sk_str = ", ".join(
                f"#{s['build_number']}({s['result']}, checkout=r{s.get('checkout_rev') or '?'}, gen=r{s.get('generated_commit_rev') or '-'})"
                for s in info["skipped_builds"]
            )
            lines.append(f"  - 已跳过未包含本次提交的在途构建：{sk_str}\n")
        if info.get("manual_rebuilds"):
            for mr in info["manual_rebuilds"]:
                lines.append(
                    f"  - 已自动触发非 fetch-engine rebuild（源 #{mr.get('sourceBuildNumber')} -> 新 #{mr.get('startedBuildNumber') or 'queued'}）\n"
                )
        if info.get("state") == "NEEDS_MANUAL_REBUILD":
            lines.append(f"  - 待确认手动 Rebuild：`{info.get('recommended_command', '-')}`\n")
            if info.get("warning"):
                lines.append(f"  - ⚠️ 风险提示：{info['warning']}\n")
        diag = info.get("diagnose")
        if isinstance(diag, dict) and diag.get("diagnose_file"):
            lines.append(f"  - 诊断详情：`{diag['diagnose_file']}`\n")
    lines.append("\n")
    append_text(dlv, "".join(lines))

    tl = task_dir / "_pipeline" / "TIMELINE.md"
    if tl.exists():
        summary = f"Jenkins 监护结束: {overall} (r{target_rev}, {','.join(results.keys())})"
        append_text(tl, f"| {now_human()} | `{st.get('phase', 'BUILD_WATCH')}` | {summary} | _pipeline/DELIVERY.md |\n")


def watch_single_job(
    job: str,
    target_rev: int,
    commit_epoch: float,
    committed_paths: List[str],
    jenkins_cli: Path,
    folder: str,
    poll_sec: int,
    settle_sec: int,
    timeout_min: int,
    once: bool,
    auto_diagnose: bool,
    allow_auto_rebuild: bool,
    max_auto_rebuilds: int,
    rebuild_overrides: List[str],
    task_dir: Optional[Path],
) -> Dict[str, Any]:
    start_ts = time.time()
    deadline = start_ts + max(1, timeout_min) * 60

    skipped_builds: List[Dict[str, Any]] = []
    skipped_build_nums: set[int] = set()
    evaluated_missed: Dict[int, Dict[str, Any]] = {}
    seen_inflight_nums: set[int] = set()
    manual_rebuilds: List[Dict[str, Any]] = []
    prior_missed_failed = False

    def _ensure_gen_info(entry: Dict[str, Any]) -> Dict[str, Any]:
        gi = entry.get("gen_info")
        if gi is None:
            gi = inspect_generated_commit(
                jenkins_cli,
                folder,
                job,
                entry["build_number"],
                entry["status"],
                committed_paths,
            )
            entry["gen_info"] = gi
        return gi

    def _record_skipped(entry: Dict[str, Any], *, mark_prior_failed: bool) -> bool:
        nonlocal prior_missed_failed
        bnum = entry["build_number"]
        if bnum in skipped_build_nums:
            return False
        gi = _ensure_gen_info(entry)
        skipped_build_nums.add(bnum)
        if mark_prior_failed and entry["result"] in TERMINAL_FAIL_RESULTS:
            prior_missed_failed = True
        skipped_builds.append(
            {
                "build_number": bnum,
                "result": entry["result"],
                "url": entry["status"].get("url") or "",
                "checkout_rev": entry["checkout_rev"],
                "coverage_verdict": entry["verdict"],
                "coverage_reason": entry["reason"],
                "generated_commit_rev": gi.get("generated_commit_rev"),
                "generated_paths_count": gi.get("generated_paths_count"),
                "matched_generated_artifacts": gi.get("matched_generated_artifacts") or [],
            }
        )
        return True

    def _finalize_covering(entry: Dict[str, Any], current_queue: List[Dict[str, Any]]) -> Dict[str, Any]:
        gi = _ensure_gen_info(entry)
        bnum = entry["build_number"]
        b_status = entry["status"]
        b_result = entry["result"]
        out: Dict[str, Any] = {
            "job": job,
            "state": b_result,
            "build_number": bnum,
            "url": b_status.get("url") or "",
            "checkout_rev": entry["checkout_rev"],
            "coverage_verdict": entry["verdict"],
            "coverage_reason": entry["reason"],
            "duration": b_status.get("duration") or "-",
            "generated_commit": gi,
            "queue_items": current_queue,
            "skipped_builds": skipped_builds,
            "manual_rebuilds": manual_rebuilds,
        }
        if b_result in TERMINAL_FAIL_RESULTS and auto_diagnose:
            try:
                out["diagnose"] = collect_diagnose_summary(job, bnum, jenkins_cli, folder, task_dir)
            except Exception as ex:
                out["diagnose_error"] = str(ex)
        return out

    # Initial post-commit settle window so upstream triggers can fire
    if not once and settle_sec > 0:
        elapsed_since_commit = time.time() - commit_epoch
        if elapsed_since_commit < settle_sec:
            wait_s = min(settle_sec - elapsed_since_commit, max(0.0, deadline - time.time()))
            if wait_s > 0:
                time.sleep(wait_s)

    while True:
        history = run_jenkins_json(jenkins_cli, folder, ["history", job, "--limit", "6"])
        if not isinstance(history, list):
            history = []
        queue_items = get_job_queue_items(jenkins_cli, folder, job)

        if not history:
            if once or time.time() >= deadline:
                return {
                    "job": job,
                    "state": "TIMEOUT" if not once else "NO_HISTORY",
                    "build_number": None,
                    "url": "",
                    "checkout_rev": None,
                    "coverage_verdict": "UNCERTAIN",
                    "queue_items": queue_items,
                    "skipped_builds": skipped_builds,
                    "manual_rebuilds": manual_rebuilds,
                }
            time.sleep(min(max(5, poll_sec), max(1.0, deadline - time.time())))
            continue

        # 1. Scan completed builds in recent history BEFORE sleeping on an in-flight latest build,
        # so back-to-back queued builds cannot mask an already-completed build covering target_rev.
        latest_num = int(history[0]["number"])
        covering_successes: List[Dict[str, Any]] = []
        covering_failures: List[Dict[str, Any]] = []
        covering_others: List[Dict[str, Any]] = []
        inflight_status_cache: Dict[int, Dict[str, Any]] = {}

        for item in history:
            bnum = int(item["number"])
            if bool(item.get("building")):
                continue

            cached_missed = evaluated_missed.get(bnum)
            if cached_missed is not None:
                if bnum in seen_inflight_nums and bnum != latest_num:
                    _record_skipped(cached_missed, mark_prior_failed=False)
                ck_cached = cached_missed["checkout_rev"]
                if ck_cached is not None and ck_cached < target_rev:
                    break
                continue

            b_status = run_jenkins_json(jenkins_cli, folder, ["status", job, str(bnum)])
            if bool(b_status.get("building")):
                inflight_status_cache[bnum] = b_status
                continue

            b_result = str(b_status.get("result") or "UNKNOWN").upper()
            verdict, ck_rev, reason = evaluate_build_coverage(target_rev, b_status)
            gen_info_entry: Optional[Dict[str, Any]] = None
            if verdict == "UNCERTAIN":
                gen_info_entry = inspect_generated_commit(
                    jenkins_cli, folder, job, bnum, b_status, committed_paths
                )
                verdict, ck_rev, reason = evaluate_build_coverage(target_rev, b_status, gen_info_entry)

            entry = {
                "build_number": bnum,
                "status": b_status,
                "result": b_result,
                "verdict": verdict,
                "checkout_rev": ck_rev,
                "reason": reason,
                "gen_info": gen_info_entry,
            }

            if verdict in ("COVERED", "COVERED_BY_GENERATED_ARTIFACTS"):
                if b_result == "SUCCESS":
                    covering_successes.append(entry)
                elif b_result in TERMINAL_FAIL_RESULTS:
                    covering_failures.append(entry)
                else:
                    covering_others.append(entry)
                continue

            evaluated_missed[bnum] = entry
            if bnum in seen_inflight_nums and bnum != latest_num:
                _record_skipped(entry, mark_prior_failed=False)
            if ck_rev is not None and ck_rev < target_rev:
                break

        # Earliest covering SUCCESS wins even if a newer build is BUILDING or a later unrelated build FAILED.
        if covering_successes:
            winner = min(covering_successes, key=lambda e: e["build_number"])
            return _finalize_covering(winner, queue_items)
        if covering_failures:
            non_aborted = [e for e in covering_failures if e["result"] != "ABORTED"]
            winner = max(non_aborted or covering_failures, key=lambda e: e["build_number"])
            return _finalize_covering(winner, queue_items)
        if covering_others:
            winner = max(covering_others, key=lambda e: e["build_number"])
            return _finalize_covering(winner, queue_items)

        # 2. No completed build covered target_rev yet -> inspect latest build (history[0])
        latest_entry = evaluated_missed.get(latest_num)
        if latest_entry is None:
            latest_status = inflight_status_cache.get(latest_num)
            if latest_status is None:
                latest_status = run_jenkins_json(jenkins_cli, folder, ["status", job, str(latest_num)])
            latest_building = bool(latest_status.get("building"))
            latest_result = str(latest_status.get("result") or ("BUILDING" if latest_building else "UNKNOWN")).upper()

            if latest_building:
                seen_inflight_nums.add(latest_num)
                verdict, ck_rev, reason = evaluate_build_coverage(target_rev, latest_status)
                if once:
                    return {
                        "job": job,
                        "state": "BUILDING",
                        "build_number": latest_num,
                        "url": latest_status.get("url") or "",
                        "checkout_rev": ck_rev,
                        "coverage_verdict": verdict if verdict == "COVERED" else "IN_FLIGHT",
                        "coverage_reason": reason,
                        "duration": latest_status.get("duration") or "-",
                        "queue_items": queue_items,
                        "skipped_builds": skipped_builds,
                        "manual_rebuilds": manual_rebuilds,
                    }
                if time.time() >= deadline:
                    return {
                        "job": job,
                        "state": "TIMEOUT",
                        "build_number": latest_num,
                        "url": latest_status.get("url") or "",
                        "checkout_rev": ck_rev,
                        "coverage_verdict": verdict if verdict == "COVERED" else "IN_FLIGHT",
                        "coverage_reason": "Timed out while Editor build still running",
                        "duration": latest_status.get("duration") or "-",
                        "queue_items": queue_items,
                        "skipped_builds": skipped_builds,
                        "manual_rebuilds": manual_rebuilds,
                    }
                # Wait for this running build to finish (whether it covers our commit or not!)
                time.sleep(min(max(5, poll_sec), max(1.0, deadline - time.time())))
                continue

            # Rare race: history[0] reported building=True, but status already reflects completion.
            gen_info_latest = inspect_generated_commit(
                jenkins_cli, folder, job, latest_num, latest_status, committed_paths
            )
            verdict_latest, ck_rev_latest, reason_latest = evaluate_build_coverage(
                target_rev, latest_status, gen_info_latest
            )
            latest_entry = {
                "build_number": latest_num,
                "status": latest_status,
                "result": latest_result,
                "verdict": verdict_latest,
                "checkout_rev": ck_rev_latest,
                "reason": reason_latest,
                "gen_info": gen_info_latest,
            }
            if verdict_latest in ("COVERED", "COVERED_BY_GENERATED_ARTIFACTS"):
                return _finalize_covering(latest_entry, queue_items)
            evaluated_missed[latest_num] = latest_entry

        # 3. Latest build finished WITHOUT covering our commit -> record as skipped (once per build number)
        latest_status = latest_entry["status"]
        latest_result = latest_entry["result"]
        verdict = latest_entry["verdict"]
        ck_rev = latest_entry["checkout_rev"]
        reason = latest_entry["reason"]
        newly_skipped = _record_skipped(latest_entry, mark_prior_failed=True)
        gen_info = _ensure_gen_info(latest_entry)

        # If an in-flight build we were watching JUST finished and missed our commit,
        # wait a post-finish settle window before deciding whether to trigger rebuild.
        if newly_skipped and (latest_num in seen_inflight_nums) and not once and settle_sec > 0 and not queue_items:
            wait_s = min(float(settle_sec), max(0.0, deadline - time.time()))
            if wait_s > 0:
                time.sleep(wait_s)
                # Re-check if a new build started or queued during the post-finish settle window
                re_hist = run_jenkins_json(jenkins_cli, folder, ["history", job, "--limit", "3"])
                re_queue = get_job_queue_items(jenkins_cli, folder, job)
                if re_queue or (isinstance(re_hist, list) and re_hist and int(re_hist[0]["number"]) > latest_num):
                    continue
                queue_items = re_queue

        # 4. If a build is ALREADY queued for this job -> do NOT double-trigger; keep waiting!
        if queue_items:
            if once or time.time() >= deadline:
                return {
                    "job": job,
                    "state": "QUEUED" if once else "TIMEOUT",
                    "build_number": latest_num,
                    "url": latest_status.get("url") or "",
                    "checkout_rev": ck_rev,
                    "coverage_verdict": "WAITING_IN_QUEUE",
                    "coverage_reason": f"Build queued for {job} ({len(queue_items)} item(s))",
                    "queue_items": queue_items,
                    "skipped_builds": skipped_builds,
                    "manual_rebuilds": manual_rebuilds,
                }
            time.sleep(min(max(5, poll_sec), max(1.0, deadline - time.time())))
            continue

        # 5. Idle (no running build AND no queued item) AND latest build did NOT include target_rev!
        dry_run_args = build_rebuild_args(job, str(latest_num), rebuild_overrides, dry_run=True)
        dry_run_preview = run_jenkins_json(jenkins_cli, folder, dry_run_args)
        ov_cli = " ".join(f"--override {ov}" for ov in rebuild_overrides)
        rec_cmd = f"{python_cli_prefix()} \"{jenkins_cli}\" --folder {folder} rebuild {job} {latest_num} {ov_cli}".strip()

        can_auto_trigger = (
            allow_auto_rebuild
            and (not once)
            and len(manual_rebuilds) < max_auto_rebuilds
            and (not prior_missed_failed)
        )

        if can_auto_trigger:
            # Final race check right before POST
            re_queue = get_job_queue_items(jenkins_cli, folder, job)
            re_latest = run_jenkins_json(jenkins_cli, folder, ["status", job, "lastBuild"])
            if re_queue or bool(re_latest.get("building")) or int(re_latest.get("number") or 0) > latest_num:
                continue
            trig_args = build_rebuild_args(job, str(latest_num), rebuild_overrides, dry_run=False, wait_start=25)
            trig_res = run_jenkins_json(jenkins_cli, folder, trig_args, timeout_sec=60)
            manual_rebuilds.append(trig_res)
            if time.time() >= deadline:
                return {
                    "job": job,
                    "state": "TIMEOUT",
                    "build_number": trig_res.get("startedBuildNumber") or latest_num,
                    "url": trig_res.get("startedBuildUrl") or "",
                    "checkout_rev": None,
                    "coverage_verdict": "REBUILD_TRIGGERED_TIMEOUT",
                    "queue_items": [],
                    "skipped_builds": skipped_builds,
                    "manual_rebuilds": manual_rebuilds,
                }
            time.sleep(min(max(5, poll_sec), max(1.0, deadline - time.time())))
            continue

        warning = ""
        if prior_missed_failed:
            warning = (
                f"Prior build #{latest_num} (before r{target_rev}) finished {latest_result}; "
                "refused automatic rebuild without explicit user confirmation."
            )
        elif allow_auto_rebuild and len(manual_rebuilds) >= max_auto_rebuilds:
            warning = f"Reached max_auto_rebuilds ({max_auto_rebuilds}); manual intervention required."

        return {
            "job": job,
            "state": "NEEDS_MANUAL_REBUILD",
            "build_number": latest_num,
            "url": latest_status.get("url") or "",
            "checkout_rev": ck_rev,
            "coverage_verdict": verdict,
            "coverage_reason": reason,
            "generated_commit": gen_info,
            "queue_items": [],
            "skipped_builds": skipped_builds,
            "manual_rebuilds": manual_rebuilds,
            "rebuild_dry_run": dry_run_preview,
            "recommended_command": rec_cmd,
            "warning": warning,
        }


def watch_jobs(
    jobs: List[str],
    target_rev: int,
    commit_epoch: float,
    committed_paths: List[str],
    jenkins_cli: Path,
    folder: str,
    poll_sec: int,
    settle_sec: int,
    timeout_min: int,
    once: bool,
    auto_diagnose: bool,
    allow_auto_rebuild: bool,
    max_auto_rebuilds: int,
    rebuild_overrides: List[str],
    task_dir: Optional[Path],
) -> Tuple[int, Dict[str, Any]]:
    start_ts = time.time()
    final_results: Dict[str, Dict[str, Any]] = {}
    for job in jobs:
        final_results[job] = watch_single_job(
            job=job,
            target_rev=target_rev,
            commit_epoch=commit_epoch,
            committed_paths=committed_paths,
            jenkins_cli=jenkins_cli,
            folder=folder,
            poll_sec=poll_sec,
            settle_sec=settle_sec,
            timeout_min=timeout_min,
            once=once,
            auto_diagnose=auto_diagnose,
            allow_auto_rebuild=allow_auto_rebuild,
            max_auto_rebuilds=max_auto_rebuilds,
            rebuild_overrides=rebuild_overrides,
            task_dir=task_dir,
        )

    states = [r["state"] for r in final_results.values()]
    if states and all(s == "SUCCESS" for s in states):
        overall = "SUCCESS"
        rc = 0
    elif any(s in TERMINAL_FAIL_RESULTS for s in states):
        overall = "FAILED"
        rc = 2
    elif any(s == "NEEDS_MANUAL_REBUILD" for s in states):
        overall = "NEEDS_MANUAL_REBUILD"
        rc = 4
    else:
        overall = "PENDING_OR_TIMEOUT"
        rc = 3

    if task_dir is not None and not once:
        _record_watch_results(task_dir, target_rev, final_results, overall)

    payload = {
        "ok": rc == 0,
        "overall": overall,
        "target_svn_rev": target_rev,
        "folder": folder,
        "once": once,
        "allow_auto_rebuild": allow_auto_rebuild,
        "elapsed_sec": int(time.time() - start_ts),
        "jobs": final_results,
    }
    return rc, payload


def main(argv: Optional[List[str]] = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="Zero-token Jenkins build watcher (RA/Editor-aware, queue + generated-commit + rebuild gate)."
    )
    parser.add_argument("--task-dir", default="", help="Optional task workspace dir (.BugFix/<slug> or .RuntimeVerification/<slug>)")
    parser.add_argument("--svn-rev", type=int, default=0, help="Target SVN revision (falls back to state.json svn.revision)")
    parser.add_argument("--jobs", nargs="*", default=[], help="Jenkins job names (default from config, e.g. Editor)")
    parser.add_argument("--folder", default="", help="Jenkins folder prefix (default from config or 'RA')")
    parser.add_argument("--poll-sec", type=int, default=0, help="Polling interval in seconds")
    parser.add_argument("--settle-sec", type=int, default=-1, help="Post-commit / post-finish settle window in seconds (default 35)")
    parser.add_argument("--timeout-min", type=int, default=0, help="Max total watch time in minutes")
    parser.add_argument("--commit-epoch", type=float, default=0.0, help="Unix timestamp of commit")
    parser.add_argument("--changed-path", action="append", default=[], help="Optional committed file paths for generated-artifact matching")
    parser.add_argument("--override", "-o", action="append", default=[], help="Rebuild parameter override KEY=VALUE (default: SKIP_FETCH_ENGINE=true)")
    parser.add_argument(
        "--allow-auto-rebuild",
        action="store_true",
        help="Automatically trigger rebuild (with SKIP_FETCH_ENGINE=true) once when Editor is idle without our commit (ONLY pass when explicitly authorized by user).",
    )
    parser.add_argument("--max-auto-rebuilds", type=int, default=1, help="Maximum automatic rebuild attempts per watch run (default 1)")
    parser.add_argument("--no-diagnose", action="store_true", help="Skip auto `diagnose` call on failed builds")
    parser.add_argument("--once", action="store_true", help="Perform a single check pass and exit immediately")
    parser.add_argument("--jenkins-cli", default="", help="Override path to jenkins_ra.py")
    parser.add_argument("--config", default="", help="Override path to plugin config.json")
    args = parser.parse_args(argv)

    cfg = load_plugin_config(Path(args.config) if args.config else None)
    task_dir = Path(args.task_dir) if args.task_dir else None
    task_state: Optional[Dict[str, Any]] = None
    if task_dir is not None and (task_dir / "_pipeline" / "state.json").is_file():
        task_state = read_json(task_dir / "_pipeline" / "state.json")

    target_rev = args.svn_rev or int(((task_state or {}).get("svn") or {}).get("revision") or 0)
    if target_rev <= 0:
        print(
            json.dumps(
                {"ok": False, "error": "Missing --svn-rev and no svn.revision found in state.json."},
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 1

    jobs = list(args.jobs or []) or list(cfg.get("default_jenkins_jobs") or ["Editor"])
    jenkins_cli = Path(args.jenkins_cli) if args.jenkins_cli else DEFAULT_JENKINS_CLI
    if not jenkins_cli.is_file():
        print(
            json.dumps({"ok": False, "error": f"jenkins_ra.py not found: {jenkins_cli}"}, ensure_ascii=False, indent=2),
            file=sys.stderr,
        )
        return 1

    # Fail fast with actionable guidance if Jenkins credentials/URL are not configured yet
    if not args.jenkins_cli:
        jcred_path = Path(os.environ.get("JENKINS_CREDENTIALS_FILE", "").strip() or (Path.home() / ".jenkins" / "credentials.json"))
        j_url = os.environ.get("JENKINS_URL", "").strip()
        j_user = os.environ.get("JENKINS_USER", "").strip()
        j_token = os.environ.get("JENKINS_API_TOKEN", "").strip()
        if jcred_path.is_file():
            try:
                jd = read_json(jcred_path)
                j_url = j_url or str(jd.get("url") or "").strip()
                j_user = j_user or str(jd.get("user") or "").strip()
                j_token = j_token or str(jd.get("token") or "").strip()
            except Exception:
                pass
        if not j_url:
            proj_cfg = str(cfg.get("project_root") or "").strip()
            if proj_cfg:
                j_url = str(discover_workspace_jenkins_url(Path(proj_cfg)).get("url") or "").strip()
        if not (j_url and j_user and j_token):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "status": "JENKINS_NOT_CONFIGURED",
                        "error": (
                            f"Jenkins is not configured (missing url/user/token in {jcred_path} or JENKINS_* env). "
                            "Configure via install_gui.bat or ~/.jenkins/credentials.json to enable automated build watching."
                        ),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                file=sys.stderr,
            )
            return 1

    folder = args.folder if args.folder != "" else str(cfg.get("default_jenkins_folder") or "RA")
    poll_sec = args.poll_sec or int(cfg.get("jenkins_poll_sec") or 30)
    settle_sec = args.settle_sec if args.settle_sec >= 0 else int(cfg.get("jenkins_settle_sec") or 35)
    timeout_min = args.timeout_min or int(cfg.get("jenkins_timeout_min") or 90)
    rebuild_overrides = list(args.override or []) or list(cfg.get("jenkins_rebuild_overrides") or ["SKIP_FETCH_ENGINE=true"])

    state_paths = list(((task_state or {}).get("svn") or {}).get("changed_paths") or [])
    committed_paths = list(dict.fromkeys(list(args.changed_path or []) + state_paths))
    commit_epoch = (
        args.commit_epoch
        or float(((task_state or {}).get("svn") or {}).get("committed_at") or 0)
        or (time.time() - float(settle_sec))
    )

    try:
        rc, payload = watch_jobs(
            jobs=jobs,
            target_rev=target_rev,
            commit_epoch=commit_epoch,
            committed_paths=committed_paths,
            jenkins_cli=jenkins_cli,
            folder=folder,
            poll_sec=poll_sec,
            settle_sec=settle_sec,
            timeout_min=timeout_min,
            once=args.once,
            auto_diagnose=not args.no_diagnose,
            allow_auto_rebuild=bool(args.allow_auto_rebuild),
            max_auto_rebuilds=max(0, args.max_auto_rebuilds),
            rebuild_overrides=rebuild_overrides,
            task_dir=task_dir,
        )
    except Exception as ex:
        print(json.dumps({"ok": False, "error": str(ex)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
