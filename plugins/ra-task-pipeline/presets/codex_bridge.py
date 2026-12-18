#!/usr/bin/env python3
"""Built-in Codex Desktop bridge preset for the local RA coordinator. One UTF-8 request per process.

Only the bundled desktop MCP talks to the app. The caller comes from the
launching desktop environment; the target is always an explicit RA binding.
No CLI resume, direct session edits, transcript copies, or permanent deletion.

The optional 'acquire' entry point keeps a native worker's current turn alive
while queuing through ra_coord.py. It never opens a new desktop turn.
"""

from __future__ import annotations

import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing, contextmanager

AGENT_NAME = "codex"
LIVE_STEER = False
CAPABILITIES = {
    "inspect_session": True,
    "list_sessions": True,
    "send_message": True,
    "create_session": True,
    "archive_session": True,
    "read_transcript_delta": True,
}
ROOT = Path(__file__).resolve().parents[1]
HOME = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
MANAGER_TITLE = "[RA Manager] 批处理保底调度"
READ_TOOLS = {"read_thread", "list_threads"}
WRITE_TOOLS = {"create_thread", "send_message_to_thread", "set_thread_archived"}
TOOLS = READ_TOOLS | WRITE_TOOLS | {"list_projects"}
MAX_BATCH = 2 * 1024 * 1024
MAX_CALL = 16 * 1024 * 1024
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_LOCAL_DRIVE_RE = re.compile(r"^[a-zA-Z]:\\")
_PROJECT_CACHE: Path | None = None
sys.dont_write_bytecode = True


class Refused(Exception):
    """Only fixed public messages. Never relay raw host errors or user data."""


class Unavailable(Refused):
    pass


def require(ok, message):
    if not ok:
        raise Refused(message)


def uid(value):
    try:
        canonical = str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise Refused("A full desktop thread UUID is required.") from None
    require(canonical == value.lower(), "Invalid thread UUID format.")
    return canonical


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def configured_project():
    global _PROJECT_CACHE
    if _PROJECT_CACHE is not None:
        return _PROJECT_CACHE
    raw = ""
    cfg_file = ROOT / "config.json"
    if cfg_file.is_file():
        try:
            raw = str(read_json(cfg_file).get("project_root") or "").strip()
        except (OSError, ValueError):
            raw = ""
    if not raw:
        raw = os.environ.get("RA_PROJECT_ROOT", "").strip() or r"C:\Zero"
    cleaned = raw.replace("/", "\\").removeprefix("\\\\?\\")
    require(bool(_LOCAL_DRIVE_RE.match(cleaned)), "Invalid RA workspace.")
    _PROJECT_CACHE = Path(cleaned)
    return _PROJECT_CACHE


def local_project(path):
    # The index may use the Windows extended path prefix. Avoid network paths.
    if not isinstance(path, str):
        return False
    path = path.replace("/", "\\").removeprefix("\\\\?\\")
    if not _LOCAL_DRIVE_RE.match(path):
        return False
    try:
        return configured_project().samefile(path)
    except (OSError, ValueError):
        return False


def database(prefix):
    files = (p for p in HOME.glob(prefix + "_*.sqlite") if p.stem[len(prefix) + 1:].isdigit())
    return max(files, key=lambda p: int(p.stem.split("_")[-1]), default=None)


@contextmanager
def readonly(path):
    if not path or not path.is_file():
        raise Unavailable("Local index unavailable.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.4)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        yield db


def coordinator_path():
    cfg = read_json(ROOT / "config.json")
    require(local_project(cfg.get("project_root")), "Invalid RA workspace.")
    return Path(cfg.get("coordinator_db_path") or ROOT / "data/coordinator.sqlite")


def coordinator():
    return readonly(coordinator_path())


def thread_row(cid):
    with readonly(database("state")) as db:
        row = db.execute("SELECT cwd,archived,rollout_path,source FROM threads WHERE id=?", (cid,)).fetchone()
    if row is None:
        raise Unavailable("Thread is not indexed locally.")
    require(local_project(row["cwd"]), "Thread is outside the RA workspace.")
    return row


def rollout(cid, row):
    folder = HOME / ("archived_sessions" if row["archived"] else "sessions")
    path = Path(row["rollout_path"]).resolve()
    require(
        path.is_relative_to(folder.resolve()) and path.name.endswith(cid + ".jsonl"),
        "Unverified local transcript.",
    )
    return path


def step_counts(ids):
    if not ids:
        return {}
    try:
        with readonly(database("thread_history")) as db:
            sql = (
                "SELECT thread_id, count(*) FROM thread_items WHERE thread_id IN ("
                + ",".join("?" for _ in ids)
                + ") AND item_type IN "
                "('agentMessage','commandExecution','fileChange','mcpToolCall','webSearch',"
                "'subAgentActivity','contextCompaction') GROUP BY thread_id"
            )
            return dict(db.execute(sql, ids))
    except (Refused, sqlite3.Error, OSError):
        # Pagination storage is version-dependent and can lag the live app.
        return {}


def plugin():
    cache = HOME / "plugins/cache/openai-bundled/codex-app-tools"
    if not cache.is_dir():
        raise Unavailable("Desktop MCP plugin unavailable.")
    versions = sorted(
        (p for p in cache.iterdir() if re.fullmatch(r"\d+(?:\.\d+)+", p.name)),
        key=lambda p: tuple(map(int, p.name.split("."))),
        reverse=True,
    )
    for folder in versions:
        if (folder / "server.mjs").is_file() and (folder / ".mcp.json").is_file():
            require(
                (folder / "server.mjs").resolve().is_relative_to(cache.resolve()),
                "Unexpected desktop plugin location.",
            )
            manifest = read_json(folder / ".mcp.json")["mcpServers"]["codex_app"]
            require(manifest["args"][-1] == "./server.mjs", "Unsupported desktop MCP launcher.")
            return folder, manifest
    raise Unavailable("Desktop MCP plugin unavailable.")


class Desktop:
    """A bounded MCP stdio session. The desktop owns the pipe and all mutations."""

    def __init__(self, timeout):
        self.timeout = timeout
        self.seq = 0
        self.tools = set()

    def __enter__(self):
        if not os.environ.get("CODEX_APP_TOOLS_PIPE_PATH") or not os.environ.get("CODEX_THREAD_ID"):
            raise Unavailable("Launch RA from the local Codex Desktop session.")
        self.caller = uid(os.environ["CODEX_THREAD_ID"])
        node = Path(os.environ.get("CODEX_MCP_NODE_PATH", ""))
        if not (node.is_absolute() and node.name.lower() == "node.exe" and node.is_file()):
            raise Unavailable("Desktop Node runtime unavailable.")
        folder, manifest = plugin()
        # Use the launcher's first choice directly. No shell or extra process to orphan.
        keys = set(manifest["env_vars"]) | {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "APPDATA"}
        env = {k: v for k, v in os.environ.items() if k.upper() in keys}
        binding = manifest.get("env", {}).get("CODEX_MCP_PARENT_BINDING_ID")
        if binding:
            env["CODEX_MCP_PARENT_BINDING_ID"] = binding
        self.proc = subprocess.Popen(
            [str(node), str(folder / "server.mjs")],
            cwd=folder,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
            close_fds=True,
        )
        self.timer = threading.Timer(self.timeout, self.proc.kill)
        self.timer.daemon = True
        self.timer.start()
        try:
            self.rpc(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "ra-task-flow-desktop", "version": "1.0"},
                },
            )
            self.write({"method": "notifications/initialized", "params": {}})
            self.tools = {t["name"] for t in self.rpc("tools/list", {})["tools"]} & TOOLS
            return self
        except Exception:
            self.close()
            raise

    def close(self):
        self.timer.cancel()
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=0.6)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait(timeout=1)
        finally:
            self.proc.stdout.close()

    def __exit__(self, *_):
        self.close()

    def write(self, message):
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        self.proc.stdin.flush()

    def rpc(self, method, params):
        self.seq += 1
        self.write({"method": method, "params": params, "id": self.seq})
        while True:
            raw = self.proc.stdout.readline(MAX_CALL)
            if not raw.endswith(b"\n"):
                raise Unavailable("Desktop MCP connection lost or timed out.")
            packet = json.loads(raw)
            if "id" not in packet:
                continue
            if packet["id"] != self.seq or "error" in packet or "result" not in packet:
                raise Unavailable("Desktop MCP rejected the request.")
            return packet["result"]

    def call(self, name, **args):
        if name not in self.tools:
            raise Unavailable("Requested desktop tool unavailable.")
        result = self.rpc(
            "tools/call",
            {
                "name": name,
                "arguments": args,
                "_meta": {"openai/threadId": self.caller},
            },
        )
        if result.get("isError"):
            if name == "send_message_to_thread":
                raise Unavailable("Desktop rejected message delivery. Verify the turn before retrying.")
            raise Unavailable("Desktop tool reported an error.")
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        for part in result.get("content", []):
            if part.get("type") == "text":
                try:
                    payload = json.loads(part["text"])
                except ValueError:
                    continue
                if isinstance(payload, dict):
                    return payload
        raise Unavailable("Desktop tool returned no verified result.")

    def read(self, cid):
        data = self.call(
            "read_thread",
            threadId=cid,
            includeTurns=False,
            includeOutputs=False,
            maxOutputCharsPerItem=0,
        )
        thread = data.get("thread", {})
        require(thread.get("id") == cid and belongs(thread), "Desktop thread identity mismatch.")
        return thread

    def project_id(self):
        projects = self.call("list_projects").get("projects", [])
        ids = {
            p["projectId"]
            for p in projects
            if p.get("hostId") == "local"
            and p.get("projectKind") == "local"
            and local_project(p.get("path"))
        }
        require(len(ids) == 1, "A unique local workspace project is required.")
        return ids.pop()


def belongs(thread):
    return (
        thread.get("kind") == "codex"
        and thread.get("hostId") == "local"
        and local_project(thread.get("cwd"))
    )


def describe(_):
    # No endpoint guessing. A manually started daemon may not have desktop context.
    caps = dict.fromkeys(CAPABILITIES, False)
    notes = []
    indexed = can_check_children = False
    try:
        with readonly(database("state")) as db:
            db.execute("SELECT id,cwd,archived,rollout_path,source FROM threads LIMIT 0")
            indexed = caps["list_sessions"] = True
            caps["read_transcript_delta"] = (HOME / "sessions").is_dir()
            db.execute("SELECT attached_thread_parent_id FROM threads LIMIT 0")
            db.execute("SELECT parent_thread_id,child_thread_id FROM thread_spawn_edges LIMIT 0")
            can_check_children = True
    except (OSError, Refused, sqlite3.Error):
        notes.append("Local desktop index incomplete.")
    try:
        with Desktop(5) as app:
            tools = app.tools
            if "read_thread" in tools:
                app.read(app.caller)
                caps["inspect_session"] = indexed
            caps["list_sessions"] |= "list_threads" in tools
            if "list_projects" in tools:
                try:
                    app.project_id()
                except Refused:
                    tools.discard("list_projects")
                    notes.append("Local desktop project unavailable for creation.")
    except Exception:
        tools = set()
        notes.append("Desktop MCP unavailable here; mutations disabled.")
    try:
        with coordinator() as db:
            db.execute("SELECT conv_id,agent_kind,status,phase FROM tasks LIMIT 0")
            db.execute("SELECT conv_id,status,agent_kind FROM session_archive_requests LIMIT 0")
        if caps["inspect_session"]:
            caps["send_message"] = "send_message_to_thread" in tools
            caps["archive_session"] = can_check_children and "set_thread_archived" in tools
            caps["create_session"] = (
                caps["send_message"]
                and caps["archive_session"]
                and {"create_thread", "list_projects"} <= tools
            )
    except (OSError, Refused, ValueError, sqlite3.Error):
        notes.append("RA ledger unavailable; mutations disabled.")
    enabled = {k: caps[k] and configured for k, configured in CAPABILITIES.items()}
    return dict(
        ok=True,
        agent=AGENT_NAME,
        live_steer=LIVE_STEER,
        capabilities=enabled,
        notes=" ".join(
            [
                "Codex Desktop: direct messages to IDLE root threads only.",
                "Spawned workers wait inside codex.py acquire for lease grants.",
                *notes,
            ]
        ),
    )


def metadata(cid, thread=None, archived=False, steps=0):
    thread = thread or {}
    status = thread.get("status") or {}
    if isinstance(status, str):  # list_threads is flat, read_thread nests the flags.
        status = {"type": status, "activeFlags": thread.get("activeFlags")}
    flags = status.get("activeFlags") or []
    state = {"idle": "IDLE", "active": "RUNNING"}.get(status.get("type"), "UNKNOWN")
    waiting = None
    if archived:
        state = "ARCHIVED"
    elif "waitingOnApproval" in flags or "waitingOnUserInput" in flags:
        state = "WAITING_APPROVAL"
        kind = "approval" if "waitingOnApproval" in flags else "question"
        waiting = {"key": f"{cid}:{kind}", "kind": kind}
    elif flags and state == "IDLE":
        state = "UNKNOWN"
    # Never substitute a user prompt, preview or history summary for a missing title.
    title = str(thread.get("title") or "").strip()
    if (
        len(title) > 120
        or "\n" in title
        or title in (thread.get("preview"), thread.get("summary"))
        or re.search(r"(?i)bearer |token|password|secret|api[_ -]?key|://|[A-Za-z0-9_-]{36,}", title)
    ):
        title = ""
    return dict(
        conv_id=cid,
        title=title,
        run_state=state,
        archived=archived,
        step_count=steps,
        waiting=waiting,
    )


def inspect_session(req):
    cid = uid(req.get("conv_id"))
    record = metadata(cid)
    try:
        row = thread_row(cid)
        steps = step_counts([cid]).get(cid, 0)
        if row["archived"]:
            # A missing thread or a transport error must never unregister an RA task.
            if rollout(cid, row).is_file():
                record = metadata(cid, archived=True, steps=steps)
        else:
            with Desktop(8) as app:
                record = metadata(cid, app.read(cid), steps=steps)
    except (Unavailable, OSError, sqlite3.Error, ValueError, KeyError):
        pass
    return dict(ok=True, supported=True, **record)


def live_history(app, archived, limit):
    out = []
    cursor = None
    for _ in range(6):
        args = dict(mode="history", archived=archived, limit=50)
        if cursor:
            args["cursor"] = cursor
        page = app.call("list_threads", **args)
        for t in page["threads"]:
            if belongs(t):
                out.append((int(t.get("updatedAt") or 0), metadata(uid(t["id"]), t, archived)))
                if len(out) >= limit:
                    return out
        cursor = page.get("nextCursor")
        if not cursor:
            break
    return out


def indexed_history(include_archived, limit):
    # Offline lists are useful for discovery, never for deciding if a thread is idle.
    proj = str(configured_project())
    with readonly(database("state")) as db:
        query = (
            "SELECT id,archived,rollout_path,updated_at FROM threads "
            "WHERE cwd COLLATE NOCASE IN (?,?) AND (archived=0 OR ?) "
            "ORDER BY updated_at DESC LIMIT ?"
        )
        rows = db.execute(query, (proj, "\\\\?\\" + proj, include_archived, limit))
        out = []
        for r in rows:
            cid = uid(r["id"])
            if r["archived"] and not rollout(cid, r).is_file():
                continue
            out.append((r["updated_at"], metadata(cid, archived=bool(r["archived"]))))
        return out


def list_sessions(req):
    limit = min(200, max(0, int(req.get("limit", 50))))
    archived = bool(req.get("include_archived"))
    if not limit:
        return dict(ok=True, supported=True, sessions=[])
    try:
        with Desktop(14) as app:
            records = live_history(app, False, limit)
            if archived:
                records.extend(live_history(app, True, limit))
    except (Unavailable, OSError, ValueError, KeyError):
        records = indexed_history(archived, limit)
    sessions = {}
    for _, item in sorted(records, key=lambda r: r[0], reverse=True):
        sessions.setdefault(item["conv_id"], item)
        if len(sessions) >= limit:
            break
    for cid, count in step_counts(list(sessions)).items():
        sessions[cid]["step_count"] = count
    return dict(ok=True, supported=True, sessions=list(sessions.values()))


def ledger_state(db):
    return dict(
        db.execute(
            "SELECT key,value FROM kv WHERE key IN "
            "('daemon_pid','active_manager_conv_id','active_manager_agent_kind')"
        )
    )


def is_daemon(state):
    # The installed ExternalCommandSessionBridge spawns this Python file directly.
    return state.get("daemon_pid") == str(os.getppid())


def is_manager(state, cid):
    return (
        state.get("active_manager_agent_kind") == AGENT_NAME
        and state.get("active_manager_conv_id") == cid
    )


def require_idle(app, cid):
    require(not thread_row(cid)["archived"], "Session is archived.")
    live = app.read(cid)
    state = metadata(cid, live)["run_state"]
    require(state != "RUNNING", "Session is running. Live steering is disabled.")
    require(state != "WAITING_APPROVAL", "Session requires human input.")
    require(state == "IDLE", "Desktop session state is unavailable.")


def check_delivery(db, caller, cid):
    state = ledger_state(db)
    bindings = list(
        db.execute(
            "SELECT agent_kind,status,phase FROM tasks WHERE conv_id=? AND status!='CLOSED'",
            (cid,),
        )
    )
    if is_manager(state, cid):
        require(is_daemon(state) and not bindings, "Only the coordinator can notify its Manager.")
    else:
        require(is_daemon(state) or is_manager(state, caller), "Expected RA coordinator or Manager.")
        require(
            bindings
            and all(
                t["agent_kind"] == AGENT_NAME
                and t["status"] == "ACTIVE"
                and t["phase"] not in ("BLOCKED_OR_DECISION", "CLOSEOUT_WAIT")
                for t in bindings
            ),
            "Expected an active Codex task without a user gate.",
        )
    require(
        not db.execute(
            "SELECT 1 FROM session_archive_requests WHERE conv_id=? AND status='PENDING'",
            (cid,),
        ).fetchone(),
        "Session is pending archive.",
    )


# A parent-owned Codex subagent cannot receive turn/start from Desktop. Its
# original turn stays in one local command while RA owns the queue and lease.
MODES = ("READ_ONLY_MCP", "PIE_EXCLUSIVE", "EXCLUSIVE_SHUTDOWN_BUILD")
NOTICE_BYTES = 16384


def spawned(row):
    try:
        src = json.loads(row["source"])
        return isinstance(src["subagent"]["thread_spawn"], dict)
    except (ValueError, TypeError, KeyError):
        return False


def require_worker(cid):
    require(cid == uid(os.environ.get("CODEX_THREAD_ID")), "Expected the current worker thread.")
    row = thread_row(cid)
    require(not row["archived"] and spawned(row), "Expected an unarchived Codex subagent.")


def check_worker_task(db, cid, task):
    row = db.execute(
        "SELECT status,phase FROM tasks WHERE task_id=? AND conv_id=? AND agent_kind=?",
        (task, cid, AGENT_NAME),
    ).fetchone()
    require(
        row
        and row["status"] == "ACTIVE"
        and row["phase"] not in ("BLOCKED_OR_DECISION", "CLOSEOUT_WAIT"),
        "Worker task closed, paused or reassigned.",
    )


def queued_grant(db, cid, task, mode, queue_id):
    # Single snapshot. A prior lease for the same thread or a later queue entry
    # must never authorize this command to continue.
    row = db.execute(
        "SELECT q.status AS queue_status,l.lease_id,l.resource_mode,l.task_id,l.conv_id,"
        "l.status,l.expires_at,t.status AS task_status,t.phase FROM lease_queue q "
        "JOIN tasks t ON t.task_id=q.task_id AND t.conv_id=q.conv_id AND t.agent_kind=? "
        "LEFT JOIN leases l ON l.lease_id=q.granted_lease_id AND l.conv_id=q.conv_id "
        "AND l.task_id=q.task_id AND l.resource_mode=q.resource_mode "
        "WHERE q.queue_id=? AND q.conv_id=? AND q.task_id=? AND q.resource_mode=?",
        (AGENT_NAME, queue_id, cid, task, mode),
    ).fetchone()
    require(
        row
        and row["task_status"] == "ACTIVE"
        and row["phase"] not in ("BLOCKED_OR_DECISION", "CLOSEOUT_WAIT"),
        "Queue entry or active worker binding changed.",
    )
    if row["queue_status"] == "WAITING":
        return None
    require(row["queue_status"] == "GRANTED", "Queue entry cancelled.")
    require(
        row["status"] == "ACTIVE" and row["expires_at"] > time.time(),
        "Promoted lease expired or was released.",
    )
    return {k: row[k] for k in ("lease_id", "resource_mode", "task_id", "conv_id", "status", "expires_at")}


def grant_channel(lease):
    # Windows paging-file-backed mapping, scoped to this logon and exact lease.
    # No disk mailbox. Both processes can arrive first. Byte 0 publishes the
    # notice (1) or the worker's receipt (2) after writing the corresponding data.
    key = "\0".join((os.path.normcase(str(ROOT)), lease["conv_id"], lease["task_id"], lease["lease_id"]))
    name = "Local\\RA-Codex-" + hashlib.sha256(key.encode()).hexdigest()
    return mmap.mmap(-1, NOTICE_BYTES, tagname=name)


def notice_prefix(lease):
    return (
        f"[RA Coordinator] 已为你授予 `{lease['resource_mode']}` 租约 "
        f"(`{lease['lease_id']}`, 任务 `{lease['task_id']}`)。"
    )


def deliver_worker_grant(cid, prompt):
    with coordinator() as db:
        require(is_daemon(ledger_state(db)), "Native subagents require a parent follow-up.")
        check_delivery(db, "", cid)
        queues = db.execute(
            "SELECT q.queue_id,q.task_id,q.resource_mode FROM lease_queue q "
            "JOIN leases l ON l.lease_id=q.granted_lease_id "
            "WHERE q.conv_id=? AND q.status='GRANTED' AND l.status='ACTIVE'",
            (cid,),
        )
        for qid, task, mode in queues:
            grant = queued_grant(db, cid, task, mode, qid)
            if grant and prompt.startswith(notice_prefix(grant)):
                break
        else:
            raise Refused("Native subagent accepts only a matching queued grant. Use parent follow-up.")
    encoded = prompt.encode("utf-8")
    require(b"\0" not in encoded and len(encoded) < NOTICE_BYTES - 1, "Invalid lease notice.")
    with grant_channel(grant) as channel:
        require(channel[0] == 0, "Grant delivery already in progress.")
        channel[1 : len(encoded) + 2] = encoded + b"\0"
        channel[0] = 1
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if channel[0] == 2:
                return dict(ok=True, supported=True, delivered=True, detail="Worker received lease locally.")
            time.sleep(0.04)
    raise Refused("No local waiter receipt. Native subagents must use codex.py acquire.")


def wait_for_lease(cid, task, mode, queue_id):
    require_worker(cid)
    require(isinstance(queue_id, int) and queue_id > 0, "Expected a queue number.")
    with coordinator() as db:
        last_healthy = time.monotonic()
        while True:
            try:
                grant = queued_grant(db, cid, task, mode, queue_id)
                if grant:
                    break
                hb = db.execute("SELECT value FROM kv WHERE key='daemon_heartbeat_at'").fetchone()
                if hb and time.time() - float(hb[0]) < 60:
                    last_healthy = time.monotonic()
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
            require(time.monotonic() - last_healthy < 120, "Coordinator heartbeat or ledger unavailable.")
            time.sleep(0.5)
        # Manual promotions and late attaches can have no sender. The authoritative
        # grant still lets the worker proceed, never a stale message on its own.
        with grant_channel(grant) as channel:
            deadline = time.monotonic() + 2
            while channel[0] == 0 and time.monotonic() < deadline:
                time.sleep(0.04)
            require_worker(cid)
            current = queued_grant(db, cid, task, mode, queue_id)
            require(current and current["lease_id"] == grant["lease_id"], "Grant changed during handoff.")
            result = dict(ok=True, status="GRANTED", lease=current, queue_id=queue_id)
            if channel[0] == 1:
                notice = channel[1:].split(b"\0", 1)[0].decode("utf-8")
                if notice.startswith(notice_prefix(current)):
                    result["notice"] = notice
            print(json.dumps(result, ensure_ascii=False), flush=True)
            if "notice" in result:
                channel[0] = 2
    return 0


def acquire_worker():
    import argparse

    parser = argparse.ArgumentParser(description="Acquire or wait in the current Codex subagent.")
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--mode", required=True, choices=MODES)
    parser.add_argument("--purpose", default="")
    parser.add_argument("--ttl-sec", type=int, default=0)
    parser.add_argument("--queue-id", type=int, help="Reattach to an existing queue entry without reacquiring.")
    args = parser.parse_args(sys.argv[2:])
    cid = uid(os.environ.get("CODEX_THREAD_ID"))
    require(local_project(os.getcwd()), "Run from the configured project workspace.")
    require_worker(cid)
    with coordinator() as db:
        check_worker_task(db, cid, args.task_id)
    if args.queue_id is not None:
        return wait_for_lease(cid, args.task_id, args.mode, args.queue_id)
    # Delegate all admission, conflict, notification and queue logic to RA.
    cmd = [
        sys.executable,
        "-B",
        str(ROOT / "scripts/ra_coord.py"),
        "--config",
        str(ROOT / "config.json"),
        "--db",
        str(coordinator_path()),
        "acquire",
        "--task-id",
        args.task_id,
        "--conv-id",
        cid,
        "--mode",
        args.mode,
        "--purpose",
        args.purpose,
        "--ttl-sec",
        str(args.ttl_sec),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        creationflags=_CREATE_NO_WINDOW,
    )
    res = json.loads(proc.stdout)
    if proc.returncode == 2 and res.get("status") == "QUEUED":
        return wait_for_lease(cid, args.task_id, args.mode, res.get("queue_id"))
    if proc.returncode == 0:
        lease = res.get("lease") or {}
        require(
            res.get("ok")
            and res.get("status") == "GRANTED"
            and lease.get("conv_id") == cid
            and lease.get("resource_mode") in MODES[MODES.index(args.mode) :]
            and lease.get("task_id") == args.task_id
            and lease.get("status") == "ACTIVE"
            and lease.get("expires_at", 0) > time.time(),
            "Unexpected immediate lease.",
        )
    print(json.dumps(res, ensure_ascii=False), flush=True)
    return proc.returncode


def send_message(req):
    cid = uid(req.get("conv_id"))
    prompt = req.get("text")
    require(isinstance(prompt, str) and prompt.strip(), "Empty directive.")
    row = thread_row(cid)
    if spawned(row):
        require(not row["archived"], "Session is archived.")
        return deliver_worker_grant(cid, prompt)
    with Desktop(32) as app:
        with coordinator() as db:
            check_delivery(db, app.caller, cid)
        # The steer field is only a preference. Never steer a live turn.
        require_idle(app, cid)
        with coordinator() as db:
            check_delivery(db, app.caller, cid)
        reply = app.call("send_message_to_thread", threadId=cid, prompt=prompt)
        require(reply.get("threadId") == cid and reply.get("turnId"), "Delivery not acknowledged.")
    return dict(ok=True, supported=True, delivered=True, detail="")


def create_session(req):
    prompt = req.get("prompt_text")
    require(
        req.get("title") == MANAGER_TITLE
        and isinstance(req.get("tags"), list)
        and "ra-manager" in req["tags"]
        and isinstance(prompt, str)
        and prompt.strip(),
        "Only the RA fallback Manager can be created.",
    )
    with Desktop(45) as app:
        project = app.project_id()
        with coordinator() as db:
            state = ledger_state(db)
            require(is_daemon(state), "Expected RA coordinator.")
            current = state.get("active_manager_conv_id")
            if current:
                require(
                    is_manager(state, current) and thread_row(uid(current))["archived"],
                    "Manager already assigned.",
                )
            pending = db.execute("SELECT event_id FROM events WHERE handled=0 ORDER BY event_id LIMIT 1").fetchone()
            require(pending and f"- **#{pending[0]} " in prompt, "No matching RA escalation.")
        # RA's 'pro' is a preference. Desktop supplies the model, sandbox and approvals.
        target = dict(type="project", projectId=project, environment=dict(type="local"))
        reply = app.call("create_thread", target=target, title=MANAGER_TITLE, prompt=prompt)
        cid = uid(reply.get("threadId"))
        require(reply.get("hostId", "local") == "local" and cid != app.caller, "Invalid creation receipt.")
        # Return the actual receipt immediately; title searches can race indexing.
    return dict(ok=True, supported=True, conv_id=cid)


def check_archive(db, cid, reason):
    busy = db.execute(
        "SELECT 1 FROM tasks WHERE conv_id=? AND status!='CLOSED' "
        "UNION ALL SELECT 1 FROM leases WHERE conv_id=? AND status='ACTIVE' "
        "UNION ALL SELECT 1 FROM lease_queue WHERE conv_id=? AND status='WAITING' LIMIT 1",
        (cid, cid, cid),
    ).fetchone()
    require(not busy, "Session still has work, a lease or a queued request.")
    state = ledger_state(db)
    if is_manager(state, cid):
        require(is_daemon(state) and reason == "batch settled", "Expected Manager retirement.")
        return
    # User confirmation is collected upstream. A reason string alone is insufficient.
    pending = db.execute(
        "SELECT 1 FROM session_archive_requests r JOIN tasks t ON t.conv_id=r.conv_id "
        "WHERE r.conv_id=? AND r.status='PENDING' AND r.agent_kind=? AND r.reason=? "
        "AND t.agent_kind=r.agent_kind AND t.status='CLOSED' AND t.updated_at<=r.requested_at "
        "AND (r.task_id='' OR r.task_id=t.task_id) LIMIT 1",
        (cid, AGENT_NAME, reason),
    ).fetchone()
    require(pending, "Expected an after-idle request for a closed Codex task.")


def check_children(cid):
    with readonly(database("state")) as db:
        child = db.execute(
            "SELECT 1 FROM threads t WHERE t.archived=0 AND (t.attached_thread_parent_id=? "
            "OR t.id IN (SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=?)) LIMIT 1",
            (cid, cid),
        ).fetchone()
    require(not child, "An unarchived child session requires separate review.")


def confirmed_archive(cid):
    row = thread_row(cid)
    return row["archived"] and rollout(cid, row).is_file()


def archive_session(req):
    cid = uid(req.get("conv_id"))
    reason = req.get("reason", "")
    with coordinator() as db:
        check_archive(db, cid, reason)
    if confirmed_archive(cid):
        return dict(ok=True, supported=True)
    with Desktop(18) as app:
        check_children(cid)
        require_idle(app, cid)
        with coordinator() as db:
            check_archive(db, cid, reason)
        reply = app.call("set_thread_archived", source="codex", threadId=cid, archived=True)
        require(reply.get("threadId") == cid and reply.get("archived") is True, "Archive not acknowledged.")
    for _ in range(10):
        if confirmed_archive(cid):
            return dict(ok=True, supported=True)
        time.sleep(0.15)
    raise Refused("Archive state not yet verified.")


# Consume one canonical item_completed event per step. response_item contains
# full messages and duplicate tool output; none of that is exported to RA.
ITEM_TYPES = {
    "CommandExecution",
    "McpToolCall",
    "SubAgentActivity",
    "WebSearch",
    "FileChange",
    "AgentMessage",
    "ContextCompaction",
}


def completed(line):
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or row.get("type") != "event_msg":
        return None
    payload = row.get("payload") or {}
    kind = payload.get("type")
    if kind == "context_compacted":
        item = {"type": "ContextCompaction"}
    elif kind == "item_completed":
        item = payload.get("item") or {}
        if item.get("type") not in ITEM_TYPES:
            return None
    else:
        return None
    return item, row.get("timestamp")


def project_path(value):
    if not isinstance(value, str) or not value or re.search(r"[\x00-\x1f]", value):
        return ""
    path = Path(value.removeprefix("\\\\?\\"))
    if path.is_absolute():
        try:
            proj = configured_project().resolve()
            resolved = path.resolve()
            if not resolved.is_relative_to(proj):
                return ""
            path = resolved.relative_to(proj)
        except (OSError, ValueError):
            return ""
    if (
        path.anchor
        or ".." in path.parts
        or not path.parts
        or path.parts[0].lower()
        in {
            ".bugfix",
            ".runtimeverification",
            ".codex",
            ".svn",
            ".agents",
            ".git",
            "saved",
            "intermediate",
        }
    ):
        return ""
    return path.as_posix()


def signals(item, ts, step):
    from ag_runtime import MISSED_SCHEDULE_RE, OFFLINE_UASSET_PARSE_RE

    base = dict(step_index=step, ts=ts)
    kind = item["type"]
    if kind == "ContextCompaction":
        yield dict(base, role="system", is_compaction=True)
    elif kind == "AgentMessage":
        final = item.get("phase") == "final_answer"
        waiting = final and any(
            MISSED_SCHEDULE_RE.search(str(c.get("text", "")))
            for c in item.get("content", [])
            if isinstance(c, dict)
        )
        yield dict(base, role="assistant", had_tools=not final, text="等待" if waiting else "")
    elif kind == "CommandExecution":
        cmd = item.get("command") or ""
        if isinstance(cmd, list):
            cmd = " ".join(str(part) for part in cmd)
        # The coordinator persists detector samples. Preserve only the match class.
        marker = "[redacted] .uasset read_bytes" if OFFLINE_UASSET_PARSE_RE.search(str(cmd)) else ""
        yield dict(base, role="tool_call", tool_name="exec_command", command=marker)
    elif kind == "FileChange":
        changes = item.get("changes") or {}
        names = (
            changes
            if isinstance(changes, dict)
            else (c.get("path") for c in changes if isinstance(c, dict))
        )
        paths = set()
        if item.get("status") == "completed":
            paths = {p for name in names if (p := project_path(name))}
        for path in sorted(paths) or [""]:
            yield dict(base, role="tool_call", tool_name="apply_patch", target_path=path)
    else:
        yield dict(base, role="tool_call", tool_name=kind)


def next_step(cid, stream, offset):
    if offset == 0:
        return 0
    with coordinator() as db:
        row = db.execute(
            "SELECT last_step_index FROM watchdog_state WHERE conv_id=? AND transcript_offset=?",
            (cid, offset),
        ).fetchone()
    if row is not None:
        return row[0] + 1
    # Standalone reads have no watchdog cursor. Count items, never use bytes as steps.
    stream.seek(0)
    count = 0
    while stream.tell() < offset:
        line = stream.readline(MAX_CALL)
        if not line:
            break
        if completed(line):
            count += 1
    return count


def read_transcript_delta(req):
    cid = uid(req.get("conv_id"))
    offset = int(req.get("offset", 0))
    require(offset >= -1, "Invalid transcript offset.")
    path = rollout(cid, thread_row(cid))
    sys.path.insert(0, str(ROOT / "sidecars/coordinator"))
    with path.open("rb") as stream:
        header = json.loads(stream.readline(MAX_CALL))
        info = header.get("payload") or {}
        require(
            header.get("type") == "session_meta"
            and info.get("id") == cid
            and local_project(info.get("cwd")),
            "Transcript identity mismatch.",
        )
        size = os.fstat(stream.fileno()).st_size
        if req.get("seek_end") or offset == -1 or offset >= size:
            return dict(ok=True, supported=True, new_offset=size, events=[])
        step = next_step(cid, stream, offset)
        if offset:
            stream.seek(offset - 1)
            if stream.read(1) != b"\n":
                # EOF registration can land in a half-written record. Skip its tail.
                tail = stream.readline(MAX_CALL)
                if not tail.endswith(b"\n"):
                    return dict(ok=True, supported=True, new_offset=offset, events=[])
                offset = stream.tell()
        stream.seek(offset)
        end = min(size, offset + MAX_BATCH)
        events = []
        seen = set()
        while offset < end:
            line = stream.readline(MAX_CALL)
            if not line.endswith(b"\n"):
                if len(line) == MAX_CALL:
                    # Ignore oversized payloads without keeping them in memory.
                    while line and not line.endswith(b"\n"):
                        line = stream.readline(MAX_BATCH)
                    if line:
                        offset = stream.tell()
                break
            offset = stream.tell()
            event = completed(line)
            if not event:
                continue
            item, ts = event
            key = item.get("id")
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            events.extend(signals(item, ts, step))
            step += 1
    return dict(ok=True, supported=True, new_offset=offset, events=events)


HANDLERS = {
    "describe": describe,
    "inspect_session": inspect_session,
    "list_sessions": list_sessions,
    "send_message": send_message,
    "create_session": create_session,
    "archive_session": archive_session,
    "read_transcript_delta": read_transcript_delta,
}


def dispatch(req):
    action = req.get("action") if isinstance(req, dict) else None
    if not isinstance(action, str) or action not in HANDLERS or not CAPABILITIES.get(action, True):
        return dict(ok=False, supported=False, error="Unsupported bridge action.")
    try:
        require(local_project(req.get("cwd")), "Expected the configured local workspace.")
        return HANDLERS[action](req)
    except Refused as exc:
        error = str(exc)
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        error = "Desktop transport or local storage unavailable."
    except Exception:
        error = "Invalid request or unsupported desktop data format."
    return dict(ok=False, supported=True, error=error, delivered=False)


def main():
    sys.stdin.reconfigure(encoding="utf-8-sig")
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:2] == ["acquire"]:
        try:
            return acquire_worker()
        except Refused as exc:
            error = str(exc)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
            error = "Cannot verify RA queue or lease. Check the board before retrying."
        print(json.dumps(dict(ok=False, status="NOT_GRANTED", error=error)), flush=True)
        return 1
    try:
        result = dispatch(json.load(sys.stdin))
    except (ValueError, RecursionError):
        result = dict(ok=False, supported=False, error="Invalid bridge JSON.")
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    sys.exit(main())
