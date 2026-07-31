"""Message processor for wechat-agent.

Handles:
- Message dedup (SHA-256 fingerprint + 5-second short window)
- Consecutive message merging per chat
- Task creation and management
- Model analysis coordination
- Human reply detection and cancellation
- Pause/resume logic
"""

from __future__ import annotations

import logging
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
    init_db,
    insert_message,
    update_task_status,
    upsert_conversation,
)
from agent.models import (
    Action,
    Direction,
    Message,
    MessageType,
    ModelOutput,
    ReplyTask,
    TaskStatus,
    compute_fingerprint,
    normalize_text,
    short_window_fingerprint,
)
from agent.ollama_client import call_ollama
from agent.policy import (
    AutoSendCheck,
    ContactConfig,
    ContactMode,
    check_auto_send_eligibility,
    check_mention,
    check_sensitive,
    get_contact_config,
    is_in_human_takeover,
    is_in_cooldown,
    load_contacts,
    record_human_reply,
    record_auto_reply,
    validate_reply_output,
)
from agent.logging_config import get_logger

logger = get_logger("processor")


# ── Message Dedup ──────────────────────────────────────────────────────

class DedupTracker:
    """Track message fingerprints for dedup."""

    def __init__(self) -> None:
        self._seen: dict[str, datetime] = {}
        self._cleanup_interval = 60  # seconds
        self._last_cleanup = time.monotonic()

    def is_duplicate(self, fingerprint: str, window: timedelta = timedelta(seconds=300)) -> bool:
        """Check if fingerprint was seen recently. Cleanup old entries periodically."""
        now = time.monotonic()
        if now - self._last_cleanup > self._cleanup_interval:
            self._cleanup(now)
            self._last_cleanup = now

        if fingerprint in self._seen:
            seen_time = self._seen[fingerprint]
            if datetime.utcnow() - seen_time < window:
                return True
            del self._seen[fingerprint]

        return False

    def mark_seen(self, fingerprint: str) -> None:
        self._seen[fingerprint] = datetime.utcnow()

    def _cleanup(self, now: float) -> None:
        """Remove entries older than 5 minutes."""
        cutoff = datetime.utcnow() - timedelta(minutes=5)
        to_remove = [k for k, v in self._seen.items() if v < cutoff]
        for k in to_remove:
            del self._seen[k]


# ── Message Merge Buffer ──────────────────────────────────────────────

class MergeBuffer:
    """Buffer consecutive messages per chat for merging."""

    def __init__(self, config: Any) -> None:
        self._config = config
        self._buffers: dict[str, deque] = {}
        self._last_msg_time: dict[str, datetime] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()

    def add_message(self, msg: Message) -> ReplyTask | None:
        """Add a message to the buffer. Returns a task if merge is complete."""
        chat_name = msg.chat_name

        with self._lock:
            if chat_name not in self._buffers:
                self._buffers[chat_name] = deque(maxlen=self._config.merge.max_messages)

            buf = self._buffers[chat_name]
            buf.append(msg)
            self._last_msg_time[chat_name] = msg.received_at

            # Cancel existing timer
            if chat_name in self._timers:
                self._timers[chat_name].cancel()

            # Set timer for merge
            wait = self._config.merge.default_wait_seconds
            timer = threading.Timer(wait, self._flush, args=(chat_name,))
            timer.daemon = True
            self._timers[chat_name] = timer
            timer.start()

            return None

    def _flush(self, chat_name: str) -> None:
        """Flush buffer and create a task."""
        with self._lock:
            buf = self._buffers.get(chat_name)
            if not buf:
                return

            messages = list(buf)
            buf.clear()
            self._timers.pop(chat_name, None)

        if not messages:
            return

        # Create merged content
        merged = self._merge_messages(messages)

        # Create reply task
        task = ReplyTask(
            message_keys=[m.message_key for m in messages],
            chat_name=chat_name,
            contact_mode=self._get_contact_mode(chat_name),
            merged_content=merged,
            action=Action.IGNORE,  # Will be set by analysis
        )

        # Save to DB
        try:
            conn = get_conn(get_config().storage.db_path)
            task_id = self._save_task(conn, task)
            logger.info(
                "消息合并 | 任务=%d | 联系人=%s | 消息数=%d | 内容=%s",
                task_id,
                chat_name,
                len(messages),
                merged.replace("\r", "\\r").replace("\n", "\\n"),
            )
        except Exception as exc:
            logger.error("Failed to save merged task: %s", exc)

    def _merge_messages(self, messages: list[Message]) -> str:
        """Merge messages into a single text block."""
        parts = []
        for msg in messages:
            prefix = f"[{msg.sender_name}]" if msg.sender_name != msg.chat_name else ""
            parts.append(f"{prefix}{msg.content}")
        merged = "\n".join(parts)

        # Truncate if too long
        max_chars = self._config.merge.max_chars
        if len(merged) > max_chars:
            merged = merged[:max_chars] + "\n...[truncated]"

        return merged

    def _get_contact_mode(self, chat_name: str) -> str:
        contact = get_contact_config(chat_name)
        if contact is None:
            return "disabled"
        return contact.mode.value

    def _save_task(self, conn: Any, task: ReplyTask) -> int:
        """Save task to database."""
        from agent.database import create_reply_task
        return create_reply_task(conn, task)

    def shutdown(self) -> None:
        """Flush all buffers and cancel timers."""
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()


# ── Main Processor ────────────────────────────────────────────────────

class MessageProcessor:
    """Process messages: dedup, merge, analyze, decide."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = db_path
        self.config = get_config()
        self.dedup = DedupTracker()
        self.merge_buffer = MergeBuffer(self.config)
        self._running = False
        self._queue: deque[Message] = deque()
        self._queue_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._pause_event = threading.Event()
        self._analyzing_chats: set[str] = set()

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._process_loop, daemon=True)
        self._thread.start()
        logger.info("Message processor started")

    def stop(self) -> None:
        self._running = False
        self._queue_event.set()
        self.merge_buffer.shutdown()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        logger.info("Message processor stopped")

    def pause(self) -> None:
        self._pause_event.set()

    def resume(self) -> None:
        self._pause_event.clear()

    def is_paused(self) -> bool:
        return self._pause_event.is_set()

    def submit(self, msg: Message) -> None:
        """Submit a message for processing."""
        self._queue.append(msg)
        self._queue_event.set()

    def _process_loop(self) -> None:
        while self._running:
            if self._pause_event.is_set():
                time.sleep(0.5)
                continue

            # Wait for messages
            self._queue_event.wait(timeout=1.0)
            self._queue_event.clear()

            while self._queue:
                msg = self._queue.popleft()
                try:
                    self._process_single(msg)
                except Exception as exc:
                    logger.error("Error processing message: %s", exc, exc_info=True)

    def _process_single(self, msg: Message) -> None:
        """Process a single message through the pipeline."""
        # A manual reply owns the conversation and cancels unsent automation.
        if msg.direction == Direction.SENT:
            conn = get_conn(self.db_path)
            recent_auto = conn.execute(
                """SELECT id, status FROM reply_task
                   WHERE chat_name = ?
                     AND status IN (?, ?, ?, ?)
                     AND reply_text = ?
                     AND updated_at >= ?
                   ORDER BY updated_at DESC
                   LIMIT 1""",
                (
                    msg.chat_name,
                    TaskStatus.SENDING.value,
                    TaskStatus.VERIFYING.value,
                    TaskStatus.SEND_UNCERTAIN.value,
                    TaskStatus.SENT.value,
                    msg.content,
                    (datetime.utcnow() - timedelta(minutes=2)).isoformat(),
                ),
            ).fetchone()
            if recent_auto is not None:
                if recent_auto["status"] != TaskStatus.SENT.value:
                    task_id = int(recent_auto["id"])
                    update_task_status(
                        conn,
                        task_id,
                        TaskStatus.SENT,
                        sent_at=msg.received_at,
                    )
                    record_auto_reply(conn, msg.chat_name)
                    logger.info(
                        "监听确认回复发送成功 | 任务=%d | 联系人=%s | 回复=%s",
                        task_id,
                        msg.chat_name,
                        msg.content.replace("\r", "\\r").replace("\n", "\\n"),
                    )
                return

            record_human_reply(conn, msg.chat_name)
            conn.execute(
                """UPDATE reply_task
                   SET status = ?, reason_code = ?, updated_at = ?
                   WHERE chat_name = ? AND status IN (?, ?, ?, ?)""",
                (
                    TaskStatus.CANCELLED_BY_USER.value,
                    "human_reply",
                    datetime.utcnow().isoformat(),
                    msg.chat_name,
                    TaskStatus.PENDING.value,
                    TaskStatus.ANALYZING.value,
                    TaskStatus.DRAFT.value,
                    TaskStatus.WAITING_SEND.value,
                ),
            )
            logger.info(
                "Manual reply detected for %s; unsent tasks cancelled",
                msg.chat_name,
            )
            return

        # Skip non-text
        if msg.message_type != MessageType.TEXT:
            return

        # Check contact whitelist
        contact = get_contact_config(msg.chat_name)
        if contact is None:
            logger.debug("Contact %s not in whitelist, skipping", msg.chat_name)
            return

        if contact.mode == ContactMode.DISABLED:
            logger.debug("Contact %s disabled, skipping", msg.chat_name)
            return

        # Check mention mode
        if contact.mode == ContactMode.MENTION:
            if not self._is_group_chat(msg):
                # Non-group mention mode: skip non-group messages
                pass  # still process for DMs

        # Dedup — try stable fingerprint first
        stable_fp = compute_fingerprint(
            msg.chat_name, msg.sender_name, msg.message_type,
            msg.message_time, msg.content,
        )
        if not self.dedup.is_duplicate(stable_fp):
            self.dedup.mark_seen(stable_fp)
        else:
            logger.debug("Duplicate message (stable fp), skipping")
            return

        # Also check 5-second short window
        short_fp = short_window_fingerprint(msg.chat_name, msg.sender_name, msg.content)
        if self.dedup.is_duplicate(short_fp, window=timedelta(seconds=5)):
            logger.debug("Duplicate message (5s window), skipping")
            return
        self.dedup.mark_seen(short_fp)

        # Update conversation
        self._update_conversation(msg)

        # Add to merge buffer
        self.merge_buffer.add_message(msg)

    def _update_conversation(self, msg: Message) -> None:
        """Update conversation state."""
        conn = get_conn(self.db_path)
        state = get_conversation(conn, msg.chat_name)
        if state is None:
            from agent.models import ConversationState
            state = ConversationState(chat_name=msg.chat_name)

        if msg.direction == Direction.RECEIVED:
            state.last_received_at = msg.received_at
        upsert_conversation(conn, state)

    def _is_group_chat(self, msg: Message) -> bool:
        """Heuristic: group chats typically have senders different from chat name."""
        return msg.sender_name != msg.chat_name and "群" in msg.chat_name


# ── Task Analyzer ─────────────────────────────────────────────────────

class TaskAnalyzer:
    """Analyze reply tasks using Ollama."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = db_path

    def analyze_pending(self, limit: int = 10) -> int:
        """Analyze pending tasks. Returns count analyzed."""
        conn = get_conn(self.db_path)
        tasks = self._get_analyzable_tasks(conn, limit)
        analyzed = 0

        for task in tasks:
            try:
                if self._analyze_task(conn, task):
                    analyzed += 1
            except Exception as exc:
                logger.error("Failed to analyze task %d: %s", task.id, exc)
                update_task_status(conn, task.id, TaskStatus.FAILED, error_message=str(exc))

        return analyzed

    def _analyze_task(self, conn: Any, task: ReplyTask) -> bool:
        """Analyze a single task."""
        # Mark as analyzing
        analysis_started_at = datetime.utcnow()
        update_task_status(
            conn,
            task.id,
            TaskStatus.ANALYZING,
            analysis_started_at=analysis_started_at,
        )

        # Check contact config
        contact = get_contact_config(task.chat_name)
        if contact is None:
            update_task_status(conn, task.id, TaskStatus.IGNORED)
            return False

        # Check for sensitive content
        is_sensitive, rule = check_sensitive(task.merged_content)
        if is_sensitive:
            logger.warning(
                "回复决策 | 任务=%d | 联系人=%s | 状态=MANUAL | 动作=MANUAL | "
                "风险=HIGH | 原因=sensitive:%s | 说明=检测到敏感内容，"
                "已转人工处理，不会自动回复 | 回复=(无)",
                task.id,
                task.chat_name,
                rule,
            )
            update_task_status(
                conn, task.id, TaskStatus.MANUAL,
                action=Action.MANUAL.value, risk_level="HIGH",
                reason_code=f"sensitive:{rule}",
            )
            return True

        # Check mention mode
        if contact.mode == ContactMode.MENTION:
            if not check_mention(task.merged_content, contact.trigger_words, task.chat_name):
                logger.info("Task %d: not triggered in mention mode, IGNORED", task.id)
                update_task_status(conn, task.id, TaskStatus.IGNORED)
                return False

        # Build context
        from agent.context import build_context, format_context_for_prompt
        ctx = build_context(task.chat_name)
        context_str = format_context_for_prompt(ctx)

        # Load and format prompt
        prompt = self._build_prompt(task, context_str, contact)

        # Call Ollama
        result = call_ollama(prompt)
        if result is None:
            logger.warning(
                "回复决策 | 任务=%d | 联系人=%s | 状态=MANUAL | 动作=MANUAL | "
                "原因=ollama_failed | 说明=模型请求失败或输出解析失败，"
                "已转人工处理，不会自动回复 | 回复=(无)",
                task.id,
                task.chat_name,
            )
            update_task_status(conn, task.id, TaskStatus.MANUAL, reason_code="ollama_failed")
            return True

        conversation = get_conversation(conn, task.chat_name)
        if (
            conversation
            and conversation.last_human_reply_at
            and conversation.last_human_reply_at >= analysis_started_at
        ):
            logger.info(
                "Task %d cancelled because a human replied during analysis",
                task.id,
            )
            update_task_status(
                conn,
                task.id,
                TaskStatus.CANCELLED_BY_USER,
                reason_code="human_reply_during_analysis",
            )
            return True

        # Validate output
        is_valid, reason = validate_reply_output(result.reply)
        if not is_valid and result.action == Action.REPLY:
            logger.warning("Task %d: invalid reply output (%s), downgrading to MANUAL", task.id, reason)
            result.action = Action.MANUAL
            result.reasonCode = f"invalid_reply:{reason}"

        if result.action == Action.IGNORE:
            next_status = TaskStatus.IGNORED
        elif result.action == Action.MANUAL:
            next_status = TaskStatus.MANUAL
        elif contact.mode in (ContactMode.DRAFT, ContactMode.MENTION):
            next_status = TaskStatus.DRAFT
        else:
            check = check_auto_send_eligibility(
                conn,
                task.chat_name,
                task.contact_mode,
                result.action.value,
                result.riskLevel.value,
                result.confidence,
            )
            if check.allowed or check.reason in {"human_takeover", "cooldown"}:
                next_status = TaskStatus.WAITING_SEND
            else:
                next_status = TaskStatus.MANUAL

        logger.info(
            "回复决策 | 任务=%d | 联系人=%s | 状态=%s | 动作=%s | 风险=%s | "
            "置信度=%.2f | 意图=%s | 原因=%s | 回复=%s",
            task.id,
            task.chat_name,
            next_status.value,
            result.action.value,
            result.riskLevel.value,
            result.confidence,
            result.intent,
            result.reasonCode,
            result.reply.replace("\r", "\\r").replace("\n", "\\n") or "(无)",
        )

        now = datetime.utcnow()
        update_task_status(
            conn, task.id, next_status,
            action=result.action.value,
            risk_level=result.riskLevel.value,
            confidence=result.confidence,
            intent=result.intent,
            reply_text=result.reply,
            reason_code=result.reasonCode,
            analyzed_at=now,
        )

        return True

    def _get_analyzable_tasks(self, conn: Any, limit: int) -> list[ReplyTask]:
        """Get tasks ready for analysis."""
        from agent.database import get_pending_tasks
        return get_pending_tasks(conn, limit)

    def _build_prompt(self, task: ReplyTask, context_str: str, contact: ContactConfig) -> str:
        """Build the LLM prompt from the system template."""
        prompt_path = Path(__file__).resolve().parent.parent / "prompts" / "reply-system.txt"
        template = prompt_path.read_text(encoding="utf-8")

        return template.replace("{contact_profile}", contact.name)\
                       .replace("{conversation_context}", context_str)\
                       .replace("{merged_message}", task.merged_content)
