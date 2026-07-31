"""Message sender for wechat-agent.

Single-threaded sender with comprehensive safety checks:
- Instance lock validation
- Pause flag check
- Contact mode check
- Human takeover check
- Task validity check
- Random delay
- Session verification
- Send verification
- Frequency limiting
- Anti-duplicate-send
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from agent.config import get_config
from agent.database import (
    get_conn,
    get_conversation,
    get_task_by_id,
    get_recent_messages,
    init_db,
    update_task_status,
    upsert_conversation,
)
from agent.models import ReplyTask, TaskStatus
from agent.policy import (
    ContactMode,
    get_contact_config,
    is_in_cooldown,
    is_in_human_takeover,
    record_auto_reply,
)
from agent.wechat_adapter import (
    WeChatAdapter,
    WeChatBusyError,
    WeChatDraftConflictError,
    WeChatError,
    WeChatNotAvailableError,
    WeChatSendError,
    WeChatSwitchError,
)
from agent.logging_config import get_logger

logger = get_logger("sender")


class RateLimiter:
    """Per-contact and global rate limiting."""

    def __init__(self) -> None:
        self._contact_last_send: dict[str, datetime] = {}
        self._global_sends: deque = deque()
        self._group_sends: dict[str, deque] = {}
        self._lock = threading.Lock()

    def can_send(self, chat_name: str, is_group: bool) -> tuple[bool, str]:
        """Check if sending is allowed. Returns (allowed, reason)."""
        with self._lock:
            config = get_config()
            now = datetime.utcnow()

            # Clean old entries
            cutoff = now - timedelta(minutes=1)
            while self._global_sends and self._global_sends[0] < cutoff:
                self._global_sends.popleft()

            if is_group:
                grp = self._group_sends.get(chat_name, deque())
                while grp and grp[0] < cutoff:
                    grp.popleft()
                if len(grp) >= config.reply.group_max_per_minute:
                    return False, "group_rate_limit"
                self._group_sends[chat_name] = grp

            # Contact interval
            last = self._contact_last_send.get(chat_name)
            if last and (now - last).total_seconds() < config.reply.min_interval_seconds:
                return False, "contact_interval"

            # Global rate
            if len(self._global_sends) >= config.reply.global_max_per_minute:
                return False, "global_rate_limit"

            return True, "ok"

    def record_send(self, chat_name: str, is_group: bool) -> None:
        """Record a successful send."""
        now = datetime.utcnow()
        with self._lock:
            self._contact_last_send[chat_name] = now
            self._global_sends.append(now)
            if is_group:
                if chat_name not in self._group_sends:
                    self._group_sends[chat_name] = deque()
                self._group_sends[chat_name].append(now)


class MessageSender:
    """Single-threaded message sender with safety checks."""

    def __init__(self, adapter: WeChatAdapter, db_path: str | Path) -> None:
        self.adapter = adapter
        self.db_path = db_path
        self.config = get_config()
        self.rate_limiter = RateLimiter()
        self._running = False
        self._queue: deque = deque()
        self._queue_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._pause_event = threading.Event()
        self._consecutive_errors = 0

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._send_loop, daemon=True)
        self._thread.start()
        logger.info("Message sender started")

    def stop(self) -> None:
        self._running = False
        self._queue_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        logger.info("Message sender stopped")

    def pause(self) -> None:
        self._pause_event.set()

    def resume(self) -> None:
        self._pause_event.clear()

    def is_paused(self) -> bool:
        return self._pause_event.is_set()

    def enqueue(self, task_id: int) -> None:
        """Add a task to the send queue."""
        self._queue.append(task_id)
        self._queue_event.set()

    def _send_loop(self) -> None:
        while self._running:
            self._queue_event.wait(timeout=1.0)
            self._queue_event.clear()

            if self._pause_event.is_set():
                time.sleep(0.5)
                continue

            conn = get_conn(self.db_path)
            rows = conn.execute(
                """SELECT id FROM reply_task
                   WHERE status IN (?, ?)
                     AND reason_code NOT LIKE 'draft_staged:%'
                   ORDER BY created_at ASC LIMIT 50""",
                (TaskStatus.WAITING_SEND.value, TaskStatus.DRAFT.value),
            ).fetchall()
            queued = set(self._queue)
            for row in rows:
                task_id = int(row["id"])
                if task_id not in queued:
                    self._queue.append(task_id)
                    queued.add(task_id)

            while self._queue:
                task_id = self._queue.popleft()
                try:
                    self._send_task(task_id)
                    self._consecutive_errors = 0
                except Exception as exc:
                    self._consecutive_errors += 1
                    logger.error(
                        "Error sending task %d (%d consecutive)",
                        task_id, self._consecutive_errors, exc_info=True,
                    )
                    if self._consecutive_errors >= self.config.recovery.max_consecutive_errors:
                        logger.critical("Max consecutive send errors, requesting global pause")
                        break

    def _send_task(self, task_id: int) -> None:
        """Execute full send pipeline for a task."""
        conn = get_conn(self.db_path)

        # 1. Re-read task from DB
        task = get_task_by_id(conn, task_id)
        if task is None:
            logger.warning("Task %d not found", task_id)
            return

        # 2. Check pause flag
        if os.path.exists(str(self.config.storage.db_path).replace("wechat_agent.db", "pause.flag")):
            logger.info("Pause flag active, requeueing task %d", task_id)
            self._queue.append(task_id)
            self._queue_event.set()
            time.sleep(2.0)
            return

        # 3. Check task status
        if task.status not in (TaskStatus.WAITING_SEND, TaskStatus.DRAFT):
            logger.debug("Task %d status %s, skipping", task_id, task.status.value)
            return

        # 4. Check contact mode
        contact = get_contact_config(task.chat_name)
        if task.status == TaskStatus.DRAFT:
            if contact is None or contact.mode not in (
                ContactMode.DRAFT,
                ContactMode.MENTION,
            ):
                update_task_status(
                    conn,
                    task_id,
                    TaskStatus.MANUAL,
                    reason_code="draft_mode_changed",
                )
                return
            self._stage_draft(conn, task)
            return

        if contact is None or contact.mode != ContactMode.AUTO:
            logger.info("Task %d: contact %s not in auto mode, marking MANUAL", task_id, task.chat_name)
            update_task_status(conn, task_id, TaskStatus.MANUAL, reason_code="mode_changed")
            return

        # 5. Check human takeover
        if is_in_human_takeover(conn, task.chat_name):
            logger.debug("Task %d: human takeover active, delaying", task_id)
            return

        # 6. Check task validity (5 min window)
        if task.analyzed_at and (datetime.utcnow() - task.analyzed_at) > timedelta(minutes=5):
            logger.info("Task %d: expired, marking MANUAL", task_id)
            update_task_status(conn, task_id, TaskStatus.MANUAL, reason_code="expired")
            return

        # 7. Check for human reply during analysis
        conv = get_conversation(conn, task.chat_name)
        if conv and conv.last_human_reply_at:
            if task.analysis_started_at and conv.last_human_reply_at > task.analysis_started_at:
                logger.info("Task %d: human sent message during analysis, CANCELLED", task_id)
                update_task_status(conn, task_id, TaskStatus.CANCELLED_BY_USER, reason_code="human_reply_during_analysis")
                return

        # 8. Rate limit check
        is_group = self._is_group_chat(task.chat_name)
        allowed, reason = self.rate_limiter.can_send(task.chat_name, is_group)
        if not allowed:
            logger.info("Task %d: rate limited (%s), requeueing", task_id, reason)
            # Don't mark as failed — just requeue
            time.sleep(2.0)
            self._queue.append(task_id)
            self._queue_event.set()
            return

        # 9. Wait until the desktop has been idle for the configured duration.
        auto_send_idle = self.config.wechat.auto_send_idle_seconds
        if not self.adapter.can_automate(
            auto_send_idle,
            allow_wechat_foreground=True,
            allow_missing_foreground=True,
        ):
            logger.debug("Task %d: desktop active, delaying auto-send", task_id)
            return

        try:
            with self.adapter.automation_session(
                auto_send_idle,
                allow_wechat_foreground=True,
                allow_missing_foreground=True,
            ):
                # 10. Switch to chat
                self.adapter.switch_chat(task.chat_name)

                # 11. Verify session
                current = self.adapter.get_current_chat_name()
                if current != task.chat_name:
                    logger.warning(
                        "Task %d: session mismatch (%s != %s), retrying switch",
                        task_id,
                        current,
                        task.chat_name,
                    )
                    time.sleep(0.5)
                    self.adapter.switch_chat(task.chat_name)
                    current = self.adapter.get_current_chat_name()
                    if current != task.chat_name:
                        update_task_status(
                            conn,
                            task_id,
                            TaskStatus.FAILED,
                            error_message="session_mismatch_persistent",
                        )
                        return

                # 12. Send message
                logger.info(
                    "准备发送回复 | 任务=%d | 联系人=%s | 回复=%s",
                    task_id,
                    task.chat_name,
                    task.reply_text.replace("\r", "\\r").replace("\n", "\\n"),
                )
                update_task_status(conn, task_id, TaskStatus.SENDING)
                adapter_confirmed = self.adapter.send_message(
                    task.chat_name,
                    task.reply_text,
                )

                # 13. Verify send
                update_task_status(conn, task_id, TaskStatus.VERIFYING)
                verified = adapter_confirmed is True
                if not verified:
                    verified = self._verify_send(task)
        except WeChatBusyError:
            logger.debug("Task %d: user became active, delaying auto-send", task_id)
            update_task_status(conn, task_id, TaskStatus.WAITING_SEND)
            return
        except WeChatSwitchError as exc:
            logger.error("Task %d: failed to switch chat: %s", task_id, exc)
            update_task_status(conn, task_id, TaskStatus.FAILED, error_message=str(exc))
            return
        except WeChatSendError as exc:
            logger.error("Task %d: send failed: %s", task_id, exc)
            update_task_status(conn, task_id, TaskStatus.FAILED, error_message=str(exc))
            return

        if verified:
            update_task_status(conn, task_id, TaskStatus.SENT, sent_at=datetime.utcnow())
            self.rate_limiter.record_send(task.chat_name, is_group)
            record_auto_reply(conn, task.chat_name)
            logger.info(
                "回复发送成功 | 任务=%d | 联系人=%s | 回复=%s",
                task_id,
                task.chat_name,
                task.reply_text.replace("\r", "\\r").replace("\n", "\\n"),
            )
        else:
            update_task_status(conn, task_id, TaskStatus.SEND_UNCERTAIN)
            logger.warning(
                "回复已提交但验证失败 | 任务=%d | 联系人=%s | 回复=%s",
                task_id,
                task.chat_name,
                task.reply_text.replace("\r", "\\r").replace("\n", "\\n"),
            )

    def _stage_draft(self, conn: Any, task: ReplyTask) -> None:
        if not self.adapter.can_automate():
            return
        try:
            self.adapter.stage_draft(task.chat_name, task.reply_text)
        except WeChatBusyError:
            return
        except WeChatDraftConflictError:
            logger.info(
                "Task %d: input box already contains a human draft; leaving it untouched",
                task.id,
            )
            update_task_status(
                conn,
                task.id,
                TaskStatus.MANUAL,
                reason_code="draft_input_occupied",
            )
            return
        except WeChatError as exc:
            logger.warning("Task %d: failed to stage draft: %s", task.id, exc)
            return

        update_task_status(
            conn,
            task.id,
            TaskStatus.DRAFT,
            reason_code=f"draft_staged:{task.reason_code}",
        )
        logger.info(
            "回复已写入草稿 | 任务=%d | 联系人=%s | 回复=%s",
            task.id,
            task.chat_name,
            task.reply_text.replace("\r", "\\r").replace("\n", "\\n"),
        )

    def _verify_send(
        self,
        task: ReplyTask,
        attempts: int = 10,
        interval_seconds: float = 0.5,
    ) -> bool:
        """Poll briefly until WeChat renders the submitted message."""
        expected = task.reply_text.strip()
        if not expected:
            return False

        for attempt in range(attempts):
            if attempt:
                time.sleep(interval_seconds)
            try:
                recent = self.adapter.get_self_sent_messages(
                    task.chat_name,
                    count=5,
                )
                for msg in recent:
                    content = str(msg.get("content", "")).strip()
                    if content and content == expected:
                        return True
            except Exception as exc:
                logger.debug(
                    "Verification attempt %d/%d failed: %s",
                    attempt + 1,
                    attempts,
                    exc,
                )
        return False

    def _is_group_chat(self, chat_name: str) -> bool:
        return "群" in chat_name or "group" in chat_name.lower()
