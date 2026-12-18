#!/usr/bin/env python3
"""
Feishu Bridge Sidecar Daemon (`feishu-bridge/bridge`).

Architecture:
  - Single outbound Feishu WebSocket long-connection (`feishu-cli --profile <name> event consume im.message.receive_v1`)
  - Strict Owner-only AuthZ (owner_open_id)
  - Real-time `transcript.jsonl` incremental watcher pushing Agent responses from watched conversations
  - Native `agentapi send-message --as-user` continuation into any existing local Antigravity conversation
  - Daily automated local retention GC for attachments, exported docs, logs, and SQLite audit/route tables
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from ag_client import AntigravityClient, AntigravityError, conv_display_title, conv_run_state, discover_projects  # noqa: E402
from commands import BridgeController, format_artifact_markdown  # noqa: E402
from feishu_io import FeishuIO  # noqa: E402
from interactions import extract_waiting_interaction, format_waiting_prompt_markdown  # noqa: E402
from store import BridgeStore, now_ts  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def resolve_dirs() -> Tuple[Path, List[Path]]:
    env_data = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if env_data:
        data_dir = Path(env_data)
    else:
        data_dir = Path.home() / ".gemini" / "antigravity" / "sidecar_data" / "feishu-bridge" / "bridge" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    daemon_logs = data_dir / "logs"
    daemon_logs.mkdir(parents=True, exist_ok=True)
    sidecar_logs = data_dir.parent / "logs"
    return data_dir, [daemon_logs, sidecar_logs]


def setup_logging(log_dir: Path) -> logging.Logger:
    logger = logging.getLogger("feishu_bridge")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(threadName)s: %(message)s")

    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    fh = RotatingFileHandler(
        log_dir / "bridge.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


def load_config(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


class FeishuBridgeDaemon:
    def __init__(self, cfg: Dict[str, Any], data_dir: Path, log_dirs: List[Path], logger: logging.Logger):
        self.cfg = cfg
        self.data_dir = data_dir
        self.log_dirs = log_dirs
        self.logger = logger
        self.stop_event = threading.Event()
        self._ws_proc: Optional[subprocess.Popen] = None

        self.store = BridgeStore(data_dir / "bridge.sqlite")
        self.ag = AntigravityClient()
        self.feishu = FeishuIO(
            profile=str(cfg.get("feishu_profile") or "").strip(),
            attachments_dir=data_dir / "attachments",
            logger=logger,
            max_chunk_chars=int(cfg.get("max_chunk_chars", 6000)),
            default_docs_dir=data_dir / "docs" / "outbound",
            overflow_doc_chars=int(cfg.get("overflow_doc_chars", 6000)),
            overflow_doc_bytes=int(cfg.get("overflow_doc_bytes", 20000)),
            overflow_to_doc_enabled=bool(cfg.get("overflow_to_doc_enabled", True)),
        )
        self.controller = BridgeController(cfg, self.store, self.ag, self.feishu, data_dir, log_dirs)

    def handle_ws_event(self, payload: Dict[str, Any]) -> None:
        header = payload.get("header") or {}
        if header.get("event_type") != "im.message.receive_v1":
            return
        event = payload.get("event") or {}
        sender = event.get("sender") or {}
        actor_oid = str(((sender.get("sender_id") or {}).get("open_id")) or "")
        chat_type = str((event.get("message") or {}).get("chat_type") or "")
        if chat_type != "p2p" or sender.get("sender_type") != "user" or actor_oid != self.cfg["owner_open_id"]:
            self.store.record_audit("IGNORED_MSG", actor_oid, f"chat_type={chat_type} sender_type={sender.get('sender_type')}")
            return

        try:
            inbound = self.feishu.parse_inbound_message(event)
            self.store.record_audit(
                "OWNER_MSG",
                actor_oid,
                f"type={inbound.message_type} att={len(inbound.attachments)} text={inbound.text[:160]}",
            )
            self.controller.handle_inbound(inbound)
        except Exception as ex:
            self.logger.exception("Failed handling inbound message: %s", ex)
            try:
                self.feishu.send_text(self.cfg["owner_open_id"], f"⚠️ 处理消息时出错：{ex}")
            except Exception:
                pass

    def _notify_archived_cleanup(self, cid: str, title: str, *, was_watched: bool, was_active: bool) -> None:
        if was_watched and was_active:
            action_lbl = "监听与锁定"
        elif was_active:
            action_lbl = "锁定"
        else:
            action_lbl = "监听"
        try:
            mid = self.feishu.send_text(
                self.cfg["owner_open_id"],
                f"📦 会话 **{title or cid[:8]}** (`{cid[:8]}`) 已归档，已自动解除{action_lbl}。",
            )
            if isinstance(mid, str) and mid:
                self.store.record_msg_route(mid, cid)
        except Exception as ex:
            self.logger.warning("Failed sending archive notice for %s: %s", cid[:8], ex)

    def poll_watched_once(self) -> int:
        """Scan watched (and active locked) conversations for new replies, archive cleanup, waiting cards, or IDLE."""
        watches = self.store.list_watches()
        active_cid = self.store.get_kv("active_conv_id", "") or ""
        if not watches and not active_cid:
            return 0
        pushed = 0
        trajs: Dict[str, Any] = {}
        if watches:
            try:
                raw_trajs = self.ag.get_all_trajectories()
                if isinstance(raw_trajs, dict):
                    trajs = raw_trajs
            except Exception as ex:
                self.logger.debug("GetAllCascadeTrajectories error: %s", ex)

        watched_cids = set()
        for w in watches:
            cid = w["conv_id"]
            watched_cids.add(cid)
            byte_offset = int(w["byte_offset"])
            last_step = int(w["last_step_index"])
            prev_state = str(w["last_run_state"] or "")
            prev_waiting_key = str(w.get("last_waiting_key") or "")
            title = str(w["title"] or "")

            try:
                conv = self.ag.get_conversation(cid)
                cur_state = conv_run_state(conv)
                cur_title = conv_display_title(conv)
                if cur_title and cur_title != "(无标题会话)":
                    title = cur_title
                is_archived, _was_watched, was_active = self.controller.cleanup_if_archived(cid, conv)
                if is_archived:
                    self.logger.info(
                        "Watched conversation %s is archived; removed watch%s",
                        cid,
                        " and cleared active_conv_id" if was_active else "",
                    )
                    self._notify_archived_cleanup(cid, title, was_watched=True, was_active=was_active)
                    continue
            except AntigravityError as ex:
                if "404" in str(ex) or "not_found" in str(ex).lower():
                    self.logger.info("Watched conversation %s no longer exists; removing watch", cid)
                    self.store.remove_watch(cid)
                    if self.store.get_kv("active_conv_id") == cid:
                        self.store.delete_kv("active_conv_id")
                    continue
                self.logger.warning("GetConversation(%s) error: %s", cid[:8], ex)
                cur_state = prev_state

            new_msgs, new_offset, new_step = self.ag.read_new_assistant_messages(cid, byte_offset, last_step)
            if new_msgs:
                sent_last_step = last_step
                all_sent = True
                for m in new_msgs:
                    label = f"💬 **{title or cid[:8]}** (`{cid[:8]}`)"
                    body = f"{label}\n\n{m['content']}\n\n> 回复本消息可直接续聊此会话"
                    step_idx = m.get("step_index", -1)
                    doc_dir, _ = self.controller.resolve_doc_output_dir(cid)
                    fname_prefix = f"reply_step{step_idx}" if step_idx >= 0 else "reply"
                    doc_hdr = f"# {title or cid[:8]} (Step {step_idx})\n\n- **会话**：`{cid}`\n\n{m['content']}\n"
                    try:
                        mids = self.feishu.send_markdown(
                            self.cfg["owner_open_id"],
                            body,
                            doc_dir=doc_dir,
                            filename_prefix=fname_prefix,
                            doc_content=doc_hdr,
                            summary_header=label,
                            summary_footer="> 回复本消息可直接续聊此会话",
                            preview_source=m["content"],
                        )
                        for mid in mids:
                            self.store.record_msg_route(mid, cid)
                        if m["step_index"] > sent_last_step:
                            sent_last_step = m["step_index"]
                        pushed += 1
                    except Exception as ex:
                        self.logger.error("Failed forwarding message for %s: %s", cid[:8], ex)
                        all_sent = False
                        break
                self.store.update_watch_cursor(
                    cid,
                    new_offset if all_sent else byte_offset,
                    new_step if all_sent else sent_last_step,
                    cur_state,
                    title=title,
                )

            # Check for newly created or updated user-facing Plan / Artifact documents
            pushed_artifacts = 0
            try:
                raw_arts = self.ag.list_conversation_artifacts(cid, user_facing_only=True)
            except Exception as ex:
                self.logger.debug("list_conversation_artifacts(%s) error: %s", cid[:8], ex)
                raw_arts = None
            if isinstance(raw_arts, list):
                raw_seen = str(w.get("artifact_versions_json") or "")
                current_map = {a["name"]: a["version_key"] for a in raw_arts}
                if not raw_seen:
                    # Baseline legacy watches on first tick to avoid retroactively spamming old artifacts
                    self.store.update_watch_artifacts(cid, current_map)
                else:
                    try:
                        seen_map = json.loads(raw_seen)
                        if not isinstance(seen_map, dict):
                            seen_map = {}
                    except json.JSONDecodeError:
                        seen_map = {}
                    # Send oldest-updated first when multiple artifacts changed in one tick
                    changed = [
                        a
                        for a in reversed(raw_arts)
                        if int(a.get("size_bytes") or 0) > 0 and seen_map.get(a["name"]) != a["version_key"]
                    ]
                    for art in changed:
                        is_update = art["name"] in seen_map
                        md = format_artifact_markdown(title or cid[:8], cid, art, is_update=is_update)
                        try:
                            mids = self.feishu.send_markdown_with_attachments(
                                self.cfg["owner_open_id"], md, [art["path"]]
                            )
                            for mid in mids:
                                self.store.record_msg_route(mid, cid)
                            seen_map[art["name"]] = art["version_key"]
                            self.store.update_watch_artifacts(cid, seen_map)
                            pushed += 1
                            pushed_artifacts += 1
                        except Exception as ex:
                            self.logger.error(
                                "Failed forwarding artifact %s for %s: %s", art["name"], cid[:8], ex
                            )
                            break

            # Check for newly appeared or cleared waiting interaction cards (ask_question / permission / run_command)
            waiting_info = extract_waiting_interaction(trajs.get(cid) or {}) if trajs else None
            if waiting_info:
                wkey = waiting_info["waiting_key"]
                if wkey != prev_waiting_key:
                    try:
                        md = format_waiting_prompt_markdown(title or cid[:8], cid, waiting_info)
                        doc_dir, _ = self.controller.resolve_doc_output_dir(cid)
                        mids = self.feishu.send_markdown(
                            self.cfg["owner_open_id"],
                            md,
                            doc_dir=doc_dir,
                            filename_prefix=f"waiting_{cid[:8]}",
                        )
                        for mid in mids:
                            self.store.record_msg_route(mid, cid)
                        self.store.upsert_pending_interaction(
                            cid, wkey, mids[-1] if mids else "", waiting_info
                        )
                        self.store.update_watch_waiting_key(cid, wkey)
                        pushed += 1
                    except Exception as ex:
                        self.logger.error("Failed pushing waiting interaction for %s: %s", cid[:8], ex)
            elif trajs and prev_waiting_key:
                self.store.remove_pending_interaction(cid)
                self.store.update_watch_waiting_key(cid, "")

            if not new_msgs:
                if (
                    prev_state == "RUN_STATE_RUNNING"
                    and cur_state == "RUN_STATE_IDLE"
                    and not waiting_info
                    and not pushed_artifacts
                ):
                    try:
                        mid = self.feishu.send_text(
                            self.cfg["owner_open_id"],
                            f"✅ 会话 **{title or cid[:8]}** (`{cid[:8]}`) 已进入空闲状态。",
                        )
                        if isinstance(mid, str) and mid:
                            self.store.record_msg_route(mid, cid)
                    except Exception as ex:
                        self.logger.warning("Failed sending IDLE notice for %s: %s", cid[:8], ex)
                if new_offset != byte_offset or new_step != last_step or cur_state != prev_state or title != w["title"]:
                    self.store.update_watch_cursor(cid, new_offset, new_step, cur_state, title=title)

        if active_cid and active_cid not in watched_cids:
            try:
                conv = self.ag.get_conversation(active_cid)
                is_archived, _was_watched, was_active = self.controller.cleanup_if_archived(active_cid, conv)
                if is_archived and was_active:
                    cur_title = conv_display_title(conv)
                    title = cur_title if cur_title and cur_title != "(无标题会话)" else active_cid[:8]
                    self.logger.info("Active conversation %s is archived; cleared active_conv_id", active_cid)
                    self._notify_archived_cleanup(active_cid, title, was_watched=False, was_active=True)
            except AntigravityError as ex:
                if "404" in str(ex) or "not_found" in str(ex).lower():
                    self.logger.info("Active conversation %s no longer exists; clearing active_conv_id", active_cid)
                    self.store.delete_kv("active_conv_id")
                    self.store.remove_pending_interaction(active_cid)
            except Exception as ex:
                self.logger.debug("GetConversation(%s) error checking active lock: %s", active_cid[:8], ex)
        return pushed

    def _watch_loop(self) -> None:
        self.logger.info("Transcript watch loop started")
        interval = max(1.0, float(self.cfg.get("watch_poll_interval_sec", 2.5)))
        while not self.stop_event.is_set():
            try:
                self.poll_watched_once()
            except Exception as ex:
                self.logger.exception("Watch loop tick error: %s", ex)
            self.stop_event.wait(timeout=interval)

    def _gc_loop(self) -> None:
        self.logger.info("Retention GC loop started")
        while not self.stop_event.is_set():
            try:
                ret = self.cfg.get("retention") or {}
                last_gc = int(self.store.get_kv("last_gc_at") or "0")
                now_dt = datetime.datetime.now()
                cur_ts = now_ts()
                due_daily = (
                    now_dt.hour == int(ret.get("gc_hour", 3))
                    and now_dt.minute >= int(ret.get("gc_minute", 30))
                    and (cur_ts - last_gc) > 12 * 3600
                )
                due_overdue = (cur_ts - last_gc) > 24 * 3600
                if due_daily or due_overdue:
                    res = self.controller.run_gc(dry_run=False)
                    self.logger.info("Automated GC completed: %s", json.dumps(res, ensure_ascii=False))
            except Exception as ex:
                self.logger.exception("GC loop error: %s", ex)
            self.stop_event.wait(timeout=600)

    def _ws_loop(self, serve_seconds: Optional[int] = None) -> None:
        profile = str(self.cfg.get("feishu_profile") or "").strip()
        backoff = 5
        deadline = (time.time() + serve_seconds) if serve_seconds else None

        while not self.stop_event.is_set():
            if deadline and time.time() >= deadline:
                break
            cmd = (["feishu-cli", "--profile", profile] if profile else ["feishu-cli"]) + [
                "event",
                "consume",
                "im.message.receive_v1",
            ]
            if deadline:
                rem = max(2, int(deadline - time.time()))
                cmd.extend(["--timeout", f"{rem}s"])
            self.logger.info("Starting Feishu WS consumer: %s", " ".join(cmd))
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            self._ws_proc = proc

            def _drain_stderr(p: subprocess.Popen):
                assert p.stderr is not None
                for line in p.stderr:
                    line = line.strip()
                    if line:
                        self.logger.info("[feishu-ws] %s", line)

            threading.Thread(target=_drain_stderr, args=(proc,), name="feishu-ws-stderr", daemon=True).start()

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                backoff = 5
                try:
                    ev = json.loads(raw_line)
                    threading.Thread(
                        target=self.handle_ws_event,
                        args=(ev,),
                        name="feishu-msg-handler",
                        daemon=True,
                    ).start()
                except Exception as ex:
                    self.logger.exception("Failed parsing WS NDJSON: %s", ex)

            rc = proc.wait()
            self._ws_proc = None
            if deadline or self.stop_event.is_set():
                break
            self.logger.warning("Feishu WS consumer exited (rc=%s), restarting in %ds", rc, backoff)
            self.stop_event.wait(timeout=backoff)
            backoff = min(backoff * 2, 60)

    def shutdown(self) -> None:
        self.stop_event.set()
        proc = self._ws_proc
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=4)
            except Exception:
                proc.terminate()
        self.store.close()

    def run_forever(self, serve_seconds: Optional[int] = None) -> None:
        threading.Thread(target=self._watch_loop, name="transcript-watcher", daemon=True).start()
        threading.Thread(target=self._gc_loop, name="retention-gc", daemon=True).start()
        try:
            self._ws_loop(serve_seconds=serve_seconds)
        finally:
            self.shutdown()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Feishu Bridge Sidecar Daemon for Antigravity")
    parser.add_argument("--status", action="store_true", help="Print bridge status JSON and exit")
    parser.add_argument("--gc", action="store_true", help="Run retention GC once and exit")
    parser.add_argument("--dry-run", action="store_true", help="Dry-run mode for --gc")
    parser.add_argument("--serve-seconds", type=int, help="Run bounded seconds for testing")
    args = parser.parse_args(argv)

    cfg = load_config(SCRIPT_DIR / "config.json")
    data_dir, log_dirs = resolve_dirs()
    logger = setup_logging(log_dirs[0])
    daemon = FeishuBridgeDaemon(cfg, data_dir, log_dirs, logger)

    def _sig_handler(signum, _frame):
        logger.info("Signal %s received, shutting down...", signum)
        daemon.shutdown()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    try:
        if args.status:
            active_cid = daemon.controller.active_conv_id()
            out = {
                "data_dir": str(data_dir),
                "feishu_profile": cfg.get("feishu_profile"),
                "active_conv_id": active_cid,
                "active_conv_usage": daemon.controller._safe_conv_usage(active_cid) if active_cid else None,
                "account_usage": daemon.controller._safe_account_usage(),
                "default_project_id": daemon.controller.default_project_id(),
                "chat_model": daemon.controller.chat_model(),
                "watches": daemon.store.list_watches(),
                "projects": discover_projects(),
                "storage": daemon.store.db_stats(),
            }
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.gc:
            res = daemon.controller.run_gc(dry_run=args.dry_run)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        daemon.run_forever(serve_seconds=args.serve_seconds)
        return 0
    finally:
        daemon.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
