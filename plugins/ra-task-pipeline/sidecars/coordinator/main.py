#!/usr/bin/env python3
"""RA Task Pipeline Coordinator Sidecar entrypoint (`ra-task-pipeline/coordinator`)."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import sys
import threading
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
for p in (SCRIPT_DIR, SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from ag_runtime import AntigravityRuntime  # noqa: E402
from common import DEFAULT_COORDINATOR_DATA_DIR, configure_utf8_stdio, load_plugin_config  # noqa: E402
from daemon import CoordinatorDaemon  # noqa: E402
from store import CoordinatorStore  # noqa: E402


def resolve_dirs() -> Tuple[Path, Path]:
    env_data = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    data_dir = Path(env_data) if env_data else DEFAULT_COORDINATOR_DATA_DIR
    data_dir.mkdir(parents=True, exist_ok=True)
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return data_dir, log_dir


def setup_logging(log_dir: Path) -> logging.Logger:
    logger = logging.getLogger("ra_coordinator")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    fh = RotatingFileHandler(
        log_dir / "coordinator.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


class ConfigReloader:
    """Watches plugin config.json / override files by (mtime_ns, size) and reloads safely."""

    def __init__(self, config_override: Optional[Path] = None, logger: Optional[logging.Logger] = None):
        self.config_override = config_override
        self.logger = logger
        self._watched_paths: List[Path] = self._resolve_paths()
        self._fingerprint = self._compute_fingerprint()
        self.cfg: Dict[str, Any] = load_plugin_config(self.config_override)

    def _resolve_paths(self) -> List[Path]:
        paths: List[Path] = [PLUGIN_ROOT / "config.json"]
        env_cfg = os.environ.get("RA_PIPELINE_CONFIG", "").strip()
        if env_cfg:
            paths.append(Path(env_cfg))
        if self.config_override is not None:
            paths.append(self.config_override)
        return paths

    def _compute_fingerprint(self) -> Tuple[Tuple[str, int, int], ...]:
        fp: List[Tuple[str, int, int]] = []
        for p in self._watched_paths:
            try:
                st = p.stat()
                fp.append((str(p), int(st.st_mtime_ns), int(st.st_size)))
            except OSError:
                fp.append((str(p), -1, -1))
        return tuple(fp)

    def maybe_reload(self) -> bool:
        cur_fp = self._compute_fingerprint()
        if cur_fp == self._fingerprint:
            return False
        try:
            new_cfg = load_plugin_config(self.config_override)
        except Exception as ex:
            # Keep last known good config if file is mid-edit / invalid JSON; retry on next tick
            if self.logger is not None:
                self.logger.warning("Failed reloading config.json (keeping previous config): %s", ex)
            return False
        self.cfg = new_cfg
        self._fingerprint = cur_fp
        if self.logger is not None:
            self.logger.info(
                "Hot-reloaded coordinator config (poll=%ss)",
                max(3, int(new_cfg.get("coordinator_poll_sec", 10))),
            )
        return True


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="RA Task Pipeline Coordinator Sidecar")
    parser.add_argument("--config", default="", help="Optional path to ra-task-pipeline config.json")
    parser.add_argument("--mode", default="", choices=["", "agy", "standalone"], help="Override coordinator_mode (agy or standalone)")
    parser.add_argument("--status", action="store_true", help="Print live coordinator board JSON and exit")
    parser.add_argument("--once", action="store_true", help="Run a single coordinator tick and exit")
    parser.add_argument("--retire-manager", action="store_true", help="Force-retire & archive active Manager Agent")
    args = parser.parse_args(argv)

    cfg_override = Path(args.config) if args.config else None
    cfg: Dict[str, Any] = load_plugin_config(cfg_override)
    if args.mode:
        cfg["coordinator_mode"] = args.mode
    data_dir, log_dir = resolve_dirs()
    db_path = Path(str(cfg.get("coordinator_db_path") or (data_dir / "coordinator.sqlite")))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = CoordinatorStore(db_path)

    if args.status:
        board = store.get_board(include_closed=False)
        board["db_path"] = str(db_path)
        board["log_file"] = str(log_dir / "coordinator.log")
        board["mode"] = store.get_kv("daemon_mode", str(cfg.get("coordinator_mode") or "agy"))
        board["recent_events"] = store.recent_events(limit=15)
        print(json.dumps(board, ensure_ascii=False, indent=2))
        return 0

    logger = setup_logging(log_dir)
    cfg_reloader = ConfigReloader(config_override=cfg_override, logger=logger)
    if args.mode:
        cfg_reloader.cfg["coordinator_mode"] = args.mode
    ag = AntigravityRuntime()
    daemon = CoordinatorDaemon(store=store, ag=ag, cfg=cfg_reloader.cfg, data_dir=data_dir, logger=logger)

    if args.retire_manager:
        retired = daemon.evaluate_manager_retirement(force=True)
        print(json.dumps({"ok": True, "retired": retired}, ensure_ascii=False, indent=2))
        return 0

    if args.once:
        res = daemon.tick(force_editor_probe=True)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    stop_event = threading.Event()

    def _on_signal(signum: int, _frame: Any) -> None:
        logger.info("Received signal %s; shutting down coordinator sidecar", signum)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    poll_sec = max(3, int(cfg_reloader.cfg.get("coordinator_poll_sec", 10)))
    eff_mode = "standalone" if daemon.is_standalone() else "agy"
    pipe_val = os.environ.get("CODEX_APP_TOOLS_PIPE_PATH", "").strip()
    pipe_hash = hashlib.sha256(pipe_val.encode("utf-8")).hexdigest()[:16] if pipe_val else ""
    store.set_kv("daemon_codex_pipe_hash", pipe_hash)
    logger.info(
        "RA Coordinator started (mode=%s, pid=%s, db=%s, poll=%ss, codex_desktop_pipe=%s)",
        eff_mode,
        os.getpid(),
        db_path,
        poll_sec,
        bool(pipe_hash),
    )

    first = True
    while not stop_event.is_set():
        try:
            if cfg_reloader.maybe_reload():
                if args.mode:
                    cfg_reloader.cfg["coordinator_mode"] = args.mode
                daemon.cfg = cfg_reloader.cfg
                daemon.router.refresh(cfg_reloader.cfg)
                daemon.bridge = daemon.router.for_agent("")
                poll_sec = max(3, int(cfg_reloader.cfg.get("coordinator_poll_sec", 10)))
            daemon.tick(force_editor_probe=first)
            first = False
        except Exception as ex:
            logger.exception("Coordinator tick error: %s", ex)
        stop_event.wait(poll_sec)

    logger.info("RA Coordinator Sidecar stopped cleanly")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
