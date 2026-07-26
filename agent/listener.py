"""Message listener for WeChat.

Wraps wxauto4's listening mechanism. Callback only does:
1. Extract fields
2. Normalize message
3. Determine if self-sent
4. Generate fingerprint
5. Write to SQLite
6. Notify processing thread

No Ollama calls, no WeChat send operations in callback.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Callable, Any

from agent.config import get_config
from agent.database import get_conn, init_db, insert_message
from agent.models import (
    BootManager,
    Direction,
    Message,
    MessageType,
    compute_fingerprint,
    normalize_text,
)
from agent.wechat_adapter import WeChatAdapter, WeChatError
from agent.logging_config import get_logger

logger = get_logger("listener")


MessageCallback = Callable[[Message], None]


class MessageListener:
    """Listen for new WeChat messages and persist them."""

    def __init__(
        self,
        adapter: WeChatAdapter,
        boot_mgr: BootManager,
        on_message: MessageCallback,
        db_path: str | Path,
    ) -> None:
        self.adapter = adapter
        self.boot_mgr = boot_mgr
        self.on_message = on_message
        self.db_path = db_path
        self._running = False
        self._thread: threading.Thread | None = None
        self._known_keys: set[str] = set()
        self._error_count = 0
        self._max_consecutive_errors = 3
        self._pause_event = threading.Event()
        self._reconnect_required = False

    def start(self) -> None:
        """Start listening in a background thread."""
        if self._running:
            logger.warning("Listener already running")
            return

        init_db(self.db_path)
        self._running = True
        self._thread = threading.Thread(target=self._listen_loop, daemon=True)
        self._thread.start()
        logger.info("Message listener started")

    def stop(self) -> None:
        """Stop listening."""
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        logger.info("Message listener stopped")

    def pause(self) -> None:
        """Pause processing (keep listening)."""
        self._pause_event.set()

    def resume(self) -> None:
        """Resume processing."""
        self._pause_event.clear()

    def is_paused(self) -> bool:
        return self._pause_event.is_set()

    def reconnect_needed(self) -> bool:
        return self._reconnect_required

    def reset_reconnect(self) -> None:
        self._reconnect_required = False

    def _listen_loop(self) -> None:
        """Main listen loop using wxauto4's built-in listener."""
        while self._running:
            try:
                self._listen_once()
                self._error_count = 0
            except WeChatError as exc:
                self._error_count += 1
                logger.error(
                    "WeChat error in listener (%d/%d): %s",
                    self._error_count,
                    self._max_consecutive_errors,
                    exc,
                )
                if self._error_count >= self._max_consecutive_errors:
                    logger.critical(
                        "Max consecutive errors reached, requesting reconnect"
                    )
                    self._reconnect_required = True
                    time.sleep(self._get_config().recovery.check_interval_seconds)
            except Exception as exc:
                self._error_count += 1
                logger.error("Unexpected error in listener: %s", exc, exc_info=True)
                time.sleep(1.0)

        logger.info("Listen loop exited")

    def _listen_once(self) -> None:
        """One iteration of the listen loop."""
        from wxauto import WeChat  # type: ignore[import-untyped]

        wx = WeChat()
        boot = self.boot_mgr.get_current_boot()

        # Build baseline from current chat tail
        baseline_time = boot.started_at if boot else datetime.utcnow() - __import__("datetime").timedelta(seconds=300)

        # Use wxauto4's GetListenMessage or polling approach
        # Since wxauto4's listening is callback-based, we poll periodically
        poll_interval = 1.0  # 1 second

        known_messages = set()
        # Initial scan of recent messages
        self._initial_scan(wx, baseline_time, known_messages)

        logger.info("Entering polling mode (baseline: %s)", baseline_time.isoformat())

        while self._running:
            if self._pause_event.is_set():
                time.sleep(poll_interval)
                continue

            try:
                new_msgs = self._poll_new_messages(wx, known_messages, baseline_time)
                for msg in new_msgs:
                    self._process_message(msg)
            except Exception as exc:
                logger.debug("Poll iteration error: %s", exc)

            time.sleep(poll_interval)

    def _initial_scan(
        self, wx: Any, baseline: datetime, known: set[str]
    ) -> None:
        """Initial scan to populate known messages and detect post-baseline messages."""
        try:
            chat_list = wx.GetChatList()
        except Exception:
            chat_list = []

        config = get_config()
        listen_chats = config.wechat.listen_chats if config.wechat.listen_chats else None

        for chat_name in chat_list[:20]:  # Limit to 20 chats for initial scan
            if listen_chats and chat_name not in listen_chats:
                # Still need to check contacts list
                continue

            try:
                msgs = wx.GetAllMessage(chat_name, last_msg_count=20)
                for m in msgs:
                    msg_time = self._parse_message_time(m)
                    if msg_time and msg_time < baseline:
                        continue
                    key = self._make_key(m, chat_name)
                    known.add(key)
            except Exception as exc:
                logger.debug("Initial scan for %s failed: %s", chat_name, exc)

    def _poll_new_messages(
        self, wx: Any, known: set[str], baseline: datetime
    ) -> list[dict[str, Any]]:
        """Poll for new messages. Returns list of new raw message dicts."""
        result = []
        try:
            chat_list = wx.GetListenMessage()
        except Exception:
            return result

        for chat_name, msgs in (chat_list or []):
            if isinstance(msgs, list):
                for m in msgs:
                    key = self._make_key(m, chat_name)
                    if key in known:
                        continue
                    known.add(key)
                    result.append({"chat": chat_name, "msg": m})

        return result

    def _process_message(self, raw: dict[str, Any]) -> None:
        """Process a new message: create Message object, persist, notify."""
        chat_name = raw["chat"]
        m = raw["msg"]

        msg_type = self._classify_message(m)
        direction = Direction.SENT if m.get("type") == "self" else Direction.RECEIVED
        sender_name = m.get("sender", chat_name) if direction == Direction.RECEIVED else "self"

        msg = Message(
            message_key=self._make_key(m, chat_name),
            boot_id=self.boot_mgr.boot_id,
            chat_name=chat_name,
            sender_name=sender_name,
            message_type=msg_type,
            content=m.get("content", ""),
            direction=direction,
            message_time=self._parse_message_time(m),
            received_at=datetime.utcnow(),
        )

        if msg_type != MessageType.TEXT or not msg.content.strip():
            # Save but mark as unsupported/system
            if msg_type != MessageType.TEXT:
                msg.content = f"[{msg_type.value}]"
            self._persist_and_notify(msg)
            return

        # Skip self-sent messages from auto-processing
        if direction == Direction.SENT:
            self._persist_and_notify(msg)
            return

        # Check if message is from baseline or too old
        if msg.message_time and self.boot_mgr.baseline_message_time:
            if msg.message_time < self.boot_mgr.baseline_message_time:
                # Message predates baseline — save but don't process
                msg.status = "pre_baseline"
                self._persist_and_notify(msg)
                return

        # Check age
        config = get_config()
        if msg.message_time:
            age = datetime.utcnow() - msg.message_time
            if age.total_seconds() > config.storage.old_message_max_age_seconds:
                msg.status = "too_old"
                self._persist_and_notify(msg)
                return

        # Normal processing
        self._persist_and_notify(msg)

    def _persist_and_notify(self, msg: Message) -> None:
        """Persist message to DB and notify callback."""
        try:
            conn = get_conn(self.db_path)
            inserted = insert_message(conn, msg)
            if inserted:
                logger.debug(
                    "New message: %s/%s [%s] %s",
                    msg.chat_name,
                    msg.sender_name,
                    msg.message_type.value,
                    msg.content[:80],
                )
                # Notify processing thread
                self.on_message(msg)
        except Exception as exc:
            logger.error("Failed to persist message: %s", exc, exc_info=True)

    def _classify_message(self, raw: dict[str, Any]) -> MessageType:
        """Classify a raw wxauto4 message into our MessageType."""
        msg_type = raw.get("type", "text")
        if msg_type in ("text", "self"):
            return MessageType.TEXT
        elif msg_type in ("sys", "system", "notification"):
            return MessageType.SYSTEM
        else:
            return MessageType.UNSUPPORTED

    def _parse_message_time(self, raw: dict[str, Any]) -> datetime | None:
        """Parse message time from wxauto4 message."""
        time_str = raw.get("time") or raw.get("message_time")
        if not time_str:
            return None
        try:
            return datetime.fromisoformat(time_str)
        except (ValueError, TypeError):
            return None

    def _make_key(self, raw: dict[str, Any], chat_name: str) -> str:
        """Create a unique message key."""
        content = raw.get("content", "")
        sender = raw.get("sender", "unknown")
        msg_time = self._parse_message_time(raw)
        time_str = msg_time.isoformat() if msg_time else "no-time"
        payload = f"{chat_name}\x00{sender}\x00{content}\x00{time_str}"
        import hashlib
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _get_config(self):
        return get_config()


import time as _time  # noqa: E402
