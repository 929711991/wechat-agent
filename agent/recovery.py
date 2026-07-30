"""Recovery and resilience logic for wechat-agent.

Handles:
- Instance lock (single instance enforcement)
- Boot baseline establishment
- Startup recovery of incomplete tasks
- Graceful shutdown
- Error tracking and global pause
"""

from __future__ import annotations

import os
import signal
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from agent.config import get_config
from agent.database import (
    get_conn,
    get_latest_boot,
    get_recoverable_tasks,
    init_db,
    insert_message,
    save_boot,
    update_task_status,
)
from agent.models import (
    BootRecord,
    Direction,
    Message,
    MessageType,
    TaskStatus,
)
from agent.logging_config import get_logger

logger = get_logger("recovery")


# ── Instance Lock ──────────────────────────────────────────────────────

class InstanceLock:
    """File-based single instance lock."""

    def __init__(self, lock_path: str | Path = "data/instance.lock") -> None:
        self.lock_path = Path(lock_path)
        self.pid = os.getpid()
        self.acquired = False

    def acquire(self) -> bool:
        """Try to acquire the lock. Returns True if acquired."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)

        # Check if lock file exists and process is alive
        if self.lock_path.exists():
            try:
                content = self.lock_path.read_text(encoding="utf-8").strip()
                existing_pid = int(content.split("\n")[0].strip())
                if self._is_pid_alive(existing_pid):
                    logger.error(
                        "Another instance is running (PID %d). Aborting.",
                        existing_pid,
                    )
                    return False
                logger.warning("Stale lock found (PID %d), cleaning up.", existing_pid)
                self.lock_path.unlink()
            except (ValueError, OSError) as exc:
                logger.warning("Invalid lock file, removing: %s", exc)
                try:
                    self.lock_path.unlink()
                except OSError:
                    pass

        # Write lock
        now = datetime.utcnow().isoformat()
        self.lock_path.write_text(
            f"{self.pid}\n{now}\nwechat-agent 1.0.0\n",
            encoding="utf-8",
        )
        self.acquired = True
        logger.info("Instance lock acquired (PID %d)", self.pid)
        return True

    def release(self) -> None:
        if self.acquired and self.lock_path.exists():
            try:
                self.lock_path.unlink()
                logger.info("Instance lock released")
            except OSError as exc:
                logger.warning("Failed to remove lock file: %s", exc)
        self.acquired = False

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        """Check if a PID is still running (Windows compatible)."""
        try:
            # On Windows, os.kill with signal 0 checks if process exists
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False
        except OSError:
            return False


# ── Boot Baseline ──────────────────────────────────────────────────────

class BootManager:
    """Manages boot ID and message baseline."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = db_path
        self.boot_id: str = ""
        self.started_at: datetime = datetime.utcnow()
        self.baseline_message_key: str | None = None
        self.baseline_message_time: datetime | None = None

    def start(self) -> BootRecord:
        """Create a new boot record and return it."""
        self.boot_id = f"boot_{int(self.started_at.timestamp())}_{os.getpid()}"
        logger.info("Starting boot %s", self.boot_id)

        conn = get_conn(self.db_path)
        save_boot(conn, self.boot_id, self.started_at)
        return BootRecord(
            boot_id=self.boot_id,
            started_at=self.started_at,
        )

    def get_current_boot(self) -> BootRecord | None:
        """Get the latest boot record."""
        conn = get_conn(self.db_path)
        row = get_latest_boot(conn)
        if row is None:
            return None
        return BootRecord(
            boot_id=row["boot_id"],
            started_at=datetime.fromisoformat(row["started_at"]),
            baseline_message_key=row.get("baseline_message_key"),
            baseline_message_time=(
                datetime.fromisoformat(row["baseline_message_time"])
                if row.get("baseline_message_time")
                else None
            ),
        )

    def save_baseline(
        self,
        message_key: str,
        message_time: datetime,
    ) -> None:
        """Update boot record with baseline message."""
        self.baseline_message_key = message_key
        self.baseline_message_time = message_time
        conn = get_conn(self.db_path)
        conn.execute(
            "UPDATE boot SET baseline_message_key = ?, baseline_message_time = ? WHERE boot_id = ?",
            (message_key, message_time.isoformat(), self.boot_id),
        )
        logger.info("Baseline set: %s @ %s", message_key, message_time.isoformat())


# ── Startup Recovery ──────────────────────────────────────────────────

class StartupRecovery:
    """Recover incomplete tasks on startup."""

    def __init__(self, db_path: str | Path, wechat_adapter: Any) -> None:
        self.db_path = db_path
        self.adapter = wechat_adapter

    def recover(self) -> int:
        """Recover incomplete tasks. Returns count of recovered tasks."""
        conn = get_conn(self.db_path)
        tasks = get_recoverable_tasks(conn, limit=200)
        recovered = 0

        # Group tasks by chat for tail checking
        chat_tails: dict[str, list[dict[str, Any]]] = {}
        for task in tasks:
            if task.status == TaskStatus.SENDING or task.status == TaskStatus.VERIFYING:
                chat_name = task.chat_name
                if chat_name not in chat_tails:
                    try:
                        chat_tails[chat_name] = self.adapter.get_chat_tail(chat_name, 10)
                    except Exception as exc:
                        logger.warning("Cannot get tail for %s: %s", chat_name, exc)
                        chat_tails[chat_name] = []

        for task in tasks:
            try:
                if self._recover_task(conn, task, chat_tails.get(task.chat_name, [])):
                    recovered += 1
            except Exception as exc:
                logger.error("Failed to recover task %d: %s", task.id, exc)

        logger.info("Recovered %d tasks", recovered)
        return recovered

    def _recover_task(
        self,
        conn: Any,
        task: Any,
        chat_tail: list[dict[str, Any]],
    ) -> bool:
        """Recover a single task. Returns True if state was changed."""
        if task.status == TaskStatus.ANALYZING:
            # Reset to pending for re-analysis
            update_task_status(conn, task.id, TaskStatus.PENDING)
            logger.info("Task %d: ANALYZING -> PENDING", task.id)
            return True

        elif task.status == TaskStatus.WAITING_SEND:
            # Check if still valid for auto-reply
            if not self._is_valid_for_auto_send(task):
                update_task_status(conn, task.id, TaskStatus.MANUAL)
                logger.info("Task %d: WAITING_SEND -> MANUAL (expired)", task.id)
                return True
            logger.info("Task %d: WAITING_SEND kept", task.id)
            return True

        elif task.status == TaskStatus.SENDING or task.status == TaskStatus.VERIFYING:
            # Check if message was actually sent by looking at chat tail
            if self._was_already_sent(task, chat_tail):
                update_task_status(conn, task.id, TaskStatus.SENT)
                logger.info("Task %d: %s -> SENT (verified in tail)", task.id, task.status.value)
            else:
                update_task_status(conn, task.id, TaskStatus.SEND_UNCERTAIN)
                logger.info("Task %d: %s -> SEND_UNCERTAIN (not found in tail)", task.id, task.status.value)
            return True

        return False

    def _is_valid_for_auto_send(self, task: Any) -> bool:
        """Check if a WAITING_SEND task is still valid for auto-reply."""
        # Check if within valid reply window (e.g., 5 minutes)
        if task.analyzed_at:
            age = datetime.utcnow() - task.analyzed_at
            if age > timedelta(minutes=5):
                return False

        # Check if contact still in auto mode
        try:
            from agent.policy import get_contact_config, ContactMode
            contact = get_contact_config(task.chat_name)
            if contact.mode != ContactMode.AUTO:
                return False
        except Exception:
            pass

        return True

    def _was_already_sent(
        self, task: Any, chat_tail: list[dict[str, Any]]
    ) -> bool:
        """Check if the task's reply text appears in recent self-sent messages."""
        if not task.reply_text or not chat_tail:
            return False

        reply_text = task.reply_text.strip()
        for msg in chat_tail:
            if (
                msg.get("type") == "self"
                or msg.get("attr") == "self"
                or msg.get("direction") == "sent"
            ):
                msg_content = msg.get("content", "").strip()
                if reply_text in msg_content or msg_content in reply_text:
                    return True
        return False


# ── Shutdown Handler ──────────────────────────────────────────────────

class GracefulShutdown:
    """Handle graceful shutdown on signals."""

    def __init__(self) -> None:
        self._shutdown_event = threading.Event()
        self._lock: InstanceLock | None = None
        self._orig_handlers: dict[int, Any] = {}

    def setup(self, lock: InstanceLock) -> None:
        self._lock = lock
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self._orig_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, self._handle_signal)
            except (OSError, ValueError):
                pass  # Some signals not available on all platforms

    def _handle_signal(self, signum: int, frame: Any) -> None:
        sig_name = signal.Signals(signum).name if hasattr(signal, "Signals") else str(signum)
        logger.info("Received signal %s, initiating graceful shutdown...", sig_name)
        self._shutdown_event.set()
        if self._lock:
            self._lock.release()

    def request(self, reason: str = "external request") -> None:
        """Request a graceful shutdown from inside the running application."""
        logger.info("Graceful shutdown requested: %s", reason)
        self._shutdown_event.set()

    def should_stop(self) -> bool:
        return self._shutdown_event.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._shutdown_event.wait(timeout)
