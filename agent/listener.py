"""Whitelist message polling for wxauto4 free edition."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from agent.config import get_config
from agent.database import (
    get_conn,
    init_db,
    insert_message,
    load_listener_checkpoint,
    save_listener_checkpoint,
)
from agent.models import Direction, Message, MessageType
from agent.policy import ContactMode, load_contacts
from agent.recovery import BootManager
from agent.wechat_adapter import WeChatAdapter, WeChatBusyError, WeChatError

logger = logging.getLogger("wechat_agent.listener")

MessageCallback = Callable[[Message], None]


class MessageListener:
    """Poll configured chats and emit new or startup-unread messages."""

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
        self._snapshots: dict[str, list[str]] = {}
        self._seen_counts: dict[str, Counter[str]] = {}
        self._session_markers: dict[str, str] = {}
        self._last_forced_poll: dict[str, float] = {}
        self._last_sync_warning: dict[str, float] = {}
        self._chat_error_counts: dict[str, int] = {}
        self._empty_session_count = 0
        self._reconnect_required = False
        self._error_count = 0
        self._sync_ready_logged = False
        self._desktop_busy = False

    def start(self) -> None:
        if self._running:
            return
        init_db(self.db_path)
        self._running = True
        self._thread = threading.Thread(
            target=self._listen_loop, name="wechat-listener", daemon=True
        )
        self._thread.start()
        logger.info("Message listener started")

    def stop(self) -> None:
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        logger.info("Message listener stopped")

    def reconnect_needed(self) -> bool:
        return self._reconnect_required

    def reset_reconnect(self) -> None:
        self._reconnect_required = False
        self._error_count = 0
        self._chat_error_counts.clear()
        self._empty_session_count = 0

    def _listen_loop(self) -> None:
        chats = self._listen_chats()
        if not chats:
            logger.warning("No enabled contacts configured; listener is idle")
            return

        self._restore_checkpoints(chats)

        logger.info(
            "Listening to chats: %s (UI polling waits for desktop idle)",
            ", ".join(chats),
        )

        while self._running:
            try:
                poll_started = time.monotonic()
                # GetSession itself may update Windows' last-input timestamp.
                # Keep the snapshot and all chat reads in one outer automation
                # session so our own UI work cannot block the reads that follow.
                # Starting the session still requires the configured user-idle
                # period; the compatibility flag applies only after that gate.
                with self.adapter.automation_session(
                    allow_wechat_foreground=True,
                    allow_missing_foreground=True,
                    tolerate_automation_input=True,
                ):
                    if self._desktop_busy:
                        logger.info("UI polling resumed after the desktop became idle")
                        self._desktop_busy = False
                    sessions = self.adapter.get_session_snapshot()
                    if not sessions:
                        self._empty_session_count += 1
                        if (
                            self._empty_session_count
                            == get_config().recovery.max_consecutive_errors
                        ):
                            logger.warning(
                                "WeChat session list is empty; keeping listener idle and "
                                "retrying without reconnecting"
                            )
                    else:
                        self._empty_session_count = 0
                        self._poll_changed_chats(chats, sessions)
                        self._log_sync_readiness(chats, sessions)
                        self._error_count = 0
                    logger.debug(
                        "UI polling cycle completed in %.3fs",
                        time.monotonic() - poll_started,
                    )
            except WeChatBusyError:
                # Normal while the user is typing or switching windows.  Keep
                # every checkpoint pending and retry; never reconnect for this.
                if not self._desktop_busy:
                    logger.info(
                        "UI polling paused: waiting for %.1f seconds of user inactivity",
                        get_config().wechat.user_idle_seconds,
                    )
                    self._desktop_busy = True
            except WeChatError as exc:
                self._error_count += 1
                logger.error("Reading WeChat sessions failed: %s", exc)
                if self._error_count >= get_config().recovery.max_consecutive_errors:
                    self._reconnect_required = True
                    self._running = False
                    return
            time.sleep(2)

    def _restore_checkpoints(self, chats: list[str]) -> None:
        """Restore the last confirmed chat tails before polling after a restart."""
        conn = get_conn(self.db_path)
        for chat_name in chats:
            checkpoint = load_listener_checkpoint(conn, chat_name)
            if checkpoint is None:
                continue
            snapshots, seen_counts, session_marker = checkpoint
            self._snapshots[chat_name] = snapshots
            self._seen_counts[chat_name] = Counter(seen_counts)
            self._session_markers[chat_name] = session_marker
            logger.info("Restored listener checkpoint for %s", chat_name)

    def _save_checkpoint(self, chat_name: str) -> None:
        snapshots = self._snapshots.get(chat_name)
        if snapshots is None:
            return
        save_listener_checkpoint(
            get_conn(self.db_path),
            chat_name,
            snapshots,
            self._seen_counts.get(chat_name, Counter()),
            self._session_markers.get(chat_name, ""),
        )

    def _log_sync_readiness(
        self,
        chats: list[str],
        sessions: dict[str, dict[str, Any]],
    ) -> None:
        visible = [name for name in chats if name in sessions]
        pending = [name for name in visible if name not in self._snapshots]
        if pending:
            self._sync_ready_logged = False
            return
        if visible and not self._sync_ready_logged:
            absent = [name for name in chats if name not in sessions]
            logger.info(
                "Visible monitored chats synchronized: %s%s",
                ", ".join(visible),
                f"; waiting in session list: {', '.join(absent)}" if absent else "",
            )
            self._sync_ready_logged = True

    def _report_sync_pending(self, chat_name: str, reason: Exception) -> None:
        now = time.monotonic()
        last_report = self._last_sync_warning.get(chat_name, 0.0)
        if now - last_report < 30:
            return
        self._last_sync_warning[chat_name] = now
        logger.warning(
            "Synchronization pending for %s (%s); retrying without skipping messages",
            chat_name,
            reason,
        )

    def _listen_chats(self) -> list[str]:
        contacts = load_contacts()
        enabled = [
            name for name, contact in contacts.items()
            if contact.mode != ContactMode.DISABLED
        ]
        configured = get_config().wechat.listen_chats
        return [name for name in enabled if not configured or name in configured]

    def _poll_changed_chats(
        self,
        chats: list[str],
        sessions: dict[str, dict[str, Any]],
    ) -> None:
        now = time.monotonic()
        visible = [name for name in chats if name in sessions]
        ui_read_attempted = False

        def priority(chat_name: str) -> tuple[int, int]:
            info = sessions[chat_name]
            unread = self._unread_count(info)
            marker_changed = (
                chat_name in self._snapshots
                and self._session_marker(info) != self._session_markers.get(chat_name)
            )
            if unread > 0:
                return (0, chats.index(chat_name))
            if marker_changed:
                return (1, chats.index(chat_name))
            if chat_name not in self._snapshots:
                return (2, chats.index(chat_name))
            return (3, chats.index(chat_name))

        for chat_name in sorted(visible, key=priority):
            if not self._running:
                return

            info = sessions[chat_name]
            marker = self._session_marker(info)
            previous_marker = self._session_markers.get(chat_name)
            forced = now - self._last_forced_poll.get(chat_name, 0.0) >= 30.0
            changed = marker != previous_marker
            unread_count = self._unread_count(info)
            has_new = unread_count > 0

            needs_ui_read = (
                chat_name not in self._snapshots
                or changed
                or has_new
                or forced
            )
            if not needs_ui_read:
                continue

            # Limit each idle-gated session to one chat switch.  Remaining
            # chats keep their markers pending and are prioritized next cycle.
            if ui_read_attempted:
                break
            ui_read_attempted = True

            try:
                if chat_name not in self._snapshots:
                    self._establish_baseline(chat_name, unread_count)
                elif changed or has_new or forced:
                    self._poll_chat(
                        chat_name,
                        unread_count,
                        session_content=(
                            str(info.get("content", "")).strip()
                            if changed
                            else ""
                        ),
                    )
            except WeChatBusyError as exc:
                self._report_sync_pending(chat_name, exc)
                continue
            except WeChatError as exc:
                self._chat_error_counts[chat_name] = (
                    self._chat_error_counts.get(chat_name, 0) + 1
                )
                self._report_sync_pending(chat_name, exc)
                continue

            self._chat_error_counts[chat_name] = 0
            self._session_markers[chat_name] = marker
            self._last_forced_poll[chat_name] = now
            self._save_checkpoint(chat_name)

        max_errors = get_config().recovery.max_consecutive_errors
        repeatedly_failing = [
            name for name in visible
            if self._chat_error_counts.get(name, 0) == max_errors
        ]
        if repeatedly_failing:
            logger.warning(
                "Chat synchronization still pending after retries: %s; "
                "continuing without reconnecting WeChat",
                ", ".join(repeatedly_failing),
            )

    def _establish_baseline(self, chat_name: str, unread_count: int = 0) -> None:
        """Save the current chat tail and process only session-marked unread text.

        A chat must be read once before wxauto can provide its full tail.  The
        session snapshot is captured before that switch, so its unread marker is
        the only safe signal that a message arrived while this listener was
        starting.  Older history remains a baseline and is never replayed.
        """
        messages = self.adapter.get_chat_messages(chat_name, last_msg_count=30)
        signatures = [self._message_signature(raw) for raw in messages]
        self._snapshots[chat_name] = signatures
        self._seen_counts[chat_name] = Counter(signatures)
        logger.info("Baseline established for %s", chat_name)

        for raw in self._unread_messages_from_marker(messages, unread_count):
            self._process_message(
                chat_name, raw, self._make_key(raw, chat_name)
            )

    @staticmethod
    def _unread_count(info: dict[str, Any]) -> int:
        """Normalize wxauto's unread fields without treating strings as truthy."""
        value = info.get("new_count", 0)
        if isinstance(value, bool):
            count = int(value)
        else:
            try:
                count = int(str(value).strip() or "0")
            except (TypeError, ValueError):
                count = 0
        if count > 0:
            return count

        is_new = info.get("isnew", False)
        if isinstance(is_new, str):
            return 0 if is_new.strip().lower() in {"", "0", "false", "no", "none"} else 1
        return int(bool(is_new))

    @staticmethod
    def _unread_messages_from_marker(
        messages: list[dict[str, Any]], unread_count: int
    ) -> list[dict[str, Any]]:
        """Return incoming user messages covered by an unread marker.

        Images, files, and other non-text messages are retained for audit but
        remain unsupported by the reply processor.  Time separators and system
        notifications are not counted as user messages.
        """
        if unread_count <= 0:
            return []

        incoming_messages = [
            raw for raw in messages
            if raw.get("direction") != "sent"
            and raw.get("attr") != "self"
            and str(raw.get("type", "")).lower()
            not in {"time", "system", "sys", "notification"}
        ]
        return incoming_messages[-unread_count:]

    @staticmethod
    def _session_marker(info: dict[str, Any]) -> str:
        return "\0".join(
            str(info.get(key, ""))
            for key in ("time", "content", "isnew", "new_count")
        )

    def _poll_chat(
        self,
        chat_name: str,
        unread_count: int = 0,
        session_content: str = "",
    ) -> None:
        messages = self.adapter.get_chat_messages(chat_name, last_msg_count=30)
        current = [self._message_signature(raw) for raw in messages]
        previous = self._snapshots.get(chat_name, [])
        if current == previous:
            return

        start_index = self._new_message_start(previous, current)
        self._snapshots[chat_name] = current
        if start_index is None:
            self._merge_seen_counts(chat_name, current)
            recovered = self._unread_messages_from_marker(messages, unread_count)
            recovery_source = "unread"
            if not recovered and session_content:
                recovered = self._matching_session_preview(
                    messages,
                    session_content,
                )
                recovery_source = "session preview"
            for raw in recovered:
                self._process_message(
                    chat_name, raw, self._make_key(raw, chat_name)
                )
            if recovered:
                logger.warning(
                    "Message view for %s changed without overlap; recovered %d "
                    "%s message(s)",
                    chat_name,
                    len(recovered),
                    recovery_source,
                )
                return
            logger.warning(
                "Message view for %s changed without overlap; rebased safely",
                chat_name,
            )
            return

        new_indexes = self._unseen_indexes(
            current,
            self._seen_counts.setdefault(chat_name, Counter()),
            start_index,
        )
        for index in new_indexes:
            raw = messages[index]
            self._process_message(
                chat_name, raw, self._make_key(raw, chat_name)
            )

    @staticmethod
    def _matching_session_preview(
        messages: list[dict[str, Any]],
        session_content: str,
    ) -> list[dict[str, Any]]:
        """Recover the latest message represented by a changed session preview."""
        hint = session_content.strip()
        if not hint:
            return []
        normalized_hint = hint.strip("[]【】<> ").casefold()
        for raw in reversed(messages):
            raw_type = str(raw.get("type", "")).lower()
            if raw_type in {"time", "system", "sys", "notification"}:
                continue
            content = str(raw.get("content", "")).strip()
            normalized_content = content.strip("[]【】<> ").casefold()
            type_aliases = {
                "image": {"image", "图片"},
                "picture": {"picture", "图片"},
                "file": {"file", "文件"},
                "video": {"video", "视频"},
                "voice": {"voice", "语音"},
            }.get(raw_type, {raw_type})
            if (
                normalized_content
                and normalized_hint
                and (
                    normalized_content == normalized_hint
                    or normalized_content.startswith(normalized_hint)
                    or normalized_hint.startswith(normalized_content)
                    or normalized_hint in normalized_content
                )
            ) or normalized_hint in type_aliases:
                return [raw]
        return []

    @staticmethod
    def _message_signature(raw: dict[str, Any]) -> str:
        payload = "\0".join(
            [
                str(raw.get("sender", "")),
                str(raw.get("type", "")),
                str(raw.get("attr", "")),
                str(raw.get("time", "")),
                str(raw.get("content", "")),
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _merge_seen_counts(self, chat_name: str, current: list[str]) -> None:
        known = self._seen_counts.setdefault(chat_name, Counter())
        for signature, count in Counter(current).items():
            known[signature] = max(known[signature], count)

    @staticmethod
    def _unseen_indexes(
        current: list[str],
        known: Counter[str],
        start_index: int,
    ) -> list[int]:
        current_counts = Counter(current)
        allowances = {
            signature: max(0, count - known[signature])
            for signature, count in current_counts.items()
        }
        for signature, count in current_counts.items():
            known[signature] = max(known[signature], count)

        result: list[int] = []
        for index in range(start_index, len(current)):
            signature = current[index]
            if allowances[signature] > 0:
                result.append(index)
                allowances[signature] -= 1
        return result

    @staticmethod
    def _suffix_prefix_overlap(previous: list[str], current: list[str]) -> int:
        for size in range(min(len(previous), len(current)), 0, -1):
            if previous[-size:] == current[:size]:
                return size
        return 0

    @classmethod
    def _new_message_start(
        cls, previous: list[str], current: list[str]
    ) -> int | None:
        if not previous:
            return 0
        overlap = cls._suffix_prefix_overlap(previous, current)
        if overlap:
            return overlap

        # WeChat may prepend newly rendered old history. Anchor on the last
        # previously observed message and only accept items after it.
        last_seen = previous[-1]
        for index in range(len(current) - 1, -1, -1):
            if current[index] == last_seen:
                return index + 1
        return None

    def _process_message(
        self, chat_name: str, raw: dict[str, Any], message_key: str
    ) -> None:
        message_type = self._classify_message(raw)
        direction = (
            Direction.SENT
            if raw.get("direction") == "sent" or raw.get("attr") == "self"
            else Direction.RECEIVED
        )
        content = str(raw.get("content", ""))
        status = "received"
        if message_type != MessageType.TEXT:
            status = "unsupported"
            content = content or f"[{raw.get('type', 'unsupported')}]"

        message = Message(
            message_key=message_key,
            boot_id=self.boot_mgr.boot_id,
            chat_name=chat_name,
            sender_name=(
                "self" if direction == Direction.SENT
                else str(raw.get("sender") or chat_name)
            ),
            message_type=message_type,
            content=content,
            direction=direction,
            status=status,
            message_time=None,
            received_at=datetime.utcnow(),
        )

        conn = get_conn(self.db_path)
        if insert_message(conn, message):
            logger.info(
                "聊天消息 | 联系人=%s | 发送者=%s | 方向=%s | 类型=%s | 内容=%s",
                chat_name,
                message.sender_name,
                message.direction.value,
                message.message_type.value,
                message.content.replace("\r", "\\r").replace("\n", "\\n"),
            )
            self.on_message(message)

    @staticmethod
    def _classify_message(raw: dict[str, Any]) -> MessageType:
        raw_type = str(raw.get("type", "")).lower()
        if raw_type == "text":
            return MessageType.TEXT
        if raw_type in {"time", "system", "sys", "notification"}:
            return MessageType.SYSTEM
        return MessageType.UNSUPPORTED

    @staticmethod
    def _make_key(raw: dict[str, Any], chat_name: str) -> str:
        raw_id = str(raw.get("id", "")).strip()
        if raw_id:
            payload = f"{chat_name}\0{raw_id}"
        else:
            payload = "\0".join(
                [
                    chat_name,
                    str(raw.get("sender", "")),
                    str(raw.get("type", "")),
                    str(raw.get("content", "")),
                ]
            )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
