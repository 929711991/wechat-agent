"""Main entry point for wechat-agent.

Startup sequence:
1. Load config
2. Init logging
3. Instance lock
4. Init database
5. Check Ollama
6. Check WeChat
7. Establish baseline
8. Start listener, processor, sender threads
9. Start recovery monitor
10. Handle shutdown signals
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from agent.config import get_config, resolve_data_dir, reset_config
from agent.context import get_knowledge_dir
from agent.database import close_conn, init_db
from agent.logging_config import get_logger, setup_logging
from agent.recovery import (
    BootManager,
    GracefulShutdown,
    InstanceLock,
    StartupRecovery,
)
from agent.sender import MessageSender
from agent.wechat_adapter import WeChatAdapter, WeChatNotAvailableError

logger = get_logger("main")


def main() -> int:
    """Main entry point. Returns exit code."""
    # Windows may default redirected streams to GBK; chat names can contain emoji.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")

    # ── 1. Load config ──────────────────────────────────────────────
    try:
        config = get_config()
    except (FileNotFoundError, ValueError) as exc:
        print(f"FATAL: Configuration error: {exc}", file=sys.stderr)
        return 1

    # ── 2. Setup logging ────────────────────────────────────────────
    setup_logging(
        log_file=config.logging.log_file,
        log_level=config.logging.log_level,
        log_max_bytes=config.logging.log_max_bytes,
        log_backup_count=config.logging.log_backup_count,
    )
    logger.info("=" * 60)
    logger.info("wechat-agent v%s starting (mode: %s)", config.application.version, config.application.mode)

    # ── 3. Instance lock ────────────────────────────────────────────
    data_dir = resolve_data_dir(config)
    lock_path = data_dir / "instance.lock"
    stop_flag_path = data_dir / "stop.flag"
    instance_lock = InstanceLock(lock_path)
    if not instance_lock.acquire():
        logger.error("Another instance is running. Exiting.")
        return 1
    if stop_flag_path.exists():
        try:
            stop_flag_path.unlink()
            logger.info("Removed stale stop flag")
        except OSError as exc:
            logger.warning("Failed to remove stale stop flag: %s", exc)

    # ── 4. Init database ────────────────────────────────────────────
    db_path = Path(config.storage.db_path)
    if not db_path.is_absolute():
        db_path = data_dir / db_path.name

    try:
        init_db(db_path)
        logger.info("Database initialized at %s", db_path)
    except Exception as exc:
        logger.critical("Database init failed: %s", exc, exc_info=True)
        instance_lock.release()
        return 1

    # ── 5. Check Ollama ─────────────────────────────────────────────
    try:
        from agent.ollama_client import check_ollama_available
        if not check_ollama_available():
            logger.warning(
                "Ollama not available or model not pulled. "
                "Auto-reply will not work. Run: ollama pull %s",
                config.ollama.model,
            )
    except Exception as exc:
        logger.warning("Ollama check failed: %s", exc)

    # ── 6. Check WeChat ─────────────────────────────────────────────
    adapter = WeChatAdapter()
    try:
        adapter.initialize()
        logger.info("WeChat adapter initialized")
    except WeChatNotAvailableError as exc:
        logger.critical("WeChat not available: %s. Exiting.", exc)
        instance_lock.release()
        return 1
    except Exception as exc:
        logger.critical("WeChat init failed: %s", exc, exc_info=True)
        instance_lock.release()
        return 1

    # ── 7. Establish baseline ───────────────────────────────────────
    boot_mgr = BootManager(db_path)
    boot_record = boot_mgr.start()

    try:
        # Get current chat tails for baseline
        chat_list = adapter.get_chat_list()
        logger.info("Available chats: %s", ", ".join(chat_list[:10]))

        # Use first available chat for baseline, or a known one
        # The listener records the current message IDs for every whitelist chat.
        # wxauto4 4.x messages do not expose a reliable timestamp.
    except Exception as exc:
        logger.warning("Baseline establishment failed: %s", exc)

    # ── 8. Startup Recovery ─────────────────────────────────────────
    try:
        recovery = StartupRecovery(db_path, adapter)
        recovered = recovery.recover()
        if recovered:
            logger.info("Recovered %d incomplete tasks", recovered)
    except Exception as exc:
        logger.warning("Startup recovery failed: %s", exc)

    # ── 9. Start components ─────────────────────────────────────────
    from agent.listener import MessageListener, MessageCallback
    from agent.processor import MessageProcessor, TaskAnalyzer
    from agent.sender import MessageSender

    processor = MessageProcessor(db_path)
    analyzer = TaskAnalyzer(db_path)
    sender = MessageSender(adapter, db_path)
    shutdown = GracefulShutdown()

    def on_message(msg: Any) -> None:
        """Callback from listener -> processor."""
        processor.submit(msg)

    def analysis_loop() -> None:
        """Periodic analysis of pending tasks."""
        while not shutdown.should_stop():
            if processor.is_paused() or sender.is_paused():
                time.sleep(2.0)
                continue
            try:
                analyzer.analyze_pending(limit=10)
            except Exception as exc:
                logger.error("Analysis error: %s", exc, exc_info=True)
            time.sleep(2.0)

    listener = MessageListener(adapter, boot_mgr, on_message, db_path)

    try:
        listener.start()
        processor.start()
        sender.start()

        analysis_thread = threading.Thread(target=analysis_loop, daemon=True)
        analysis_thread.start()

        shutdown.setup(instance_lock)

        logger.info("All components started. wechat-agent is running.")
        logger.info("Mode: %s | Model: %s | DB: %s",
                     config.application.mode, config.ollama.model, db_path)
    except Exception as exc:
        logger.critical("Failed to start components: %s", exc, exc_info=True)
        listener.stop()
        processor.stop()
        sender.stop()
        instance_lock.release()
        return 1

    # ── 10. Main loop ───────────────────────────────────────────────
    try:
        while not shutdown.should_stop():
            shutdown.wait(timeout=1.0)

            if stop_flag_path.exists():
                try:
                    stop_flag_path.unlink()
                except OSError as exc:
                    logger.warning("Failed to remove stop flag: %s", exc)
                shutdown.request("data/stop.flag")
                continue

            # Periodic recovery check
            if int(time.time()) % config.recovery.check_interval_seconds == 0:
                try:
                    if listener.reconnect_needed():
                        logger.info("Attempting WeChat reconnection...")
                        listener.stop()
                        adapter.cleanup()
                        time.sleep(2.0)
                        adapter.initialize()
                        listener.reset_reconnect()
                        listener.start()
                except Exception as exc:
                    logger.warning("Recovery check failed: %s", exc)

    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received")
    finally:
        logger.info("Shutting down...")

        # Graceful shutdown
        listener.stop()
        processor.stop()
        sender.stop()
        adapter.cleanup()
        instance_lock.release()
        close_conn()

        logger.info("wechat-agent stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
