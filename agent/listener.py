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
from agent.database import get_conn, init_db, insert_message
from agent.models import Direction, Message, MessageType
from agent.policy import ContactMode, load_contacts
from agent.recovery import BootManager
from agent.wechat_adapter import WeChatAdapter, WeChatBusyError, WeChatError

logger = logging.getLogger("wechat_agent.listener")

MessageCallback = Callable[[Message], None]


class MessageListener:
    """Poll only configured chats and emit messages not present at startup."""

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
        self._reconnect_required = False
        self._error_count = 0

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

    def _listen_loop(self) -> None:
        chats = self._listen_chats()
        if not chats:
            logger.warning("No enabled contacts configured; listener is idle")
            return

        logger.info(
            "Listening to chats: %s (UI polling waits for desktop idle)",
            ", ".join(chats),
        )

        while self._running:
            try:
                sessions = self.adapter.get_session_snapshot()
                self._poll_changed_chats(chats, sessions)
                self._error_count = 0
            except WeChatError as exc:
                self._error_count += 1
                logger.error("Reading WeChat sessions failed: %s", exc)
                if self._error_count >= get_config().recovery.max_consecutive_errors:
                    self._reconnect_required = True
                    self._running = False
                    return
            time.sleep(2)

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
        for chat_name in chats:
            if not self._running:
                return

            info = sessions.get(chat_name, {})
            marker = self._session_marker(info)
            previous_marker = self._session_markers.get(chat_name)
            forced = now - self._last_forced_poll.get(chat_name, 0.0) >= 30.0
            changed = marker != previous_marker
            has_new = bool(info.get("isnew") or info.get("new_count"))

            try:
                if chat_name not in self._snapshots:
                    self._establish_baseline(chat_name)
                elif changed or has_new or forced:
                    self._poll_chat(chat_name)
                else:
                    continue
            except WeChatBusyError:
                continue

            self._session_markers[chat_name] = marker
            self._last_forced_poll[chat_name] = now

    def _establish_baseline(self, chat_name: str) -> None:
        messages = self.adapter.get_chat_messages(chat_name, last_msg_count=30)
        signatures = [self._message_signature(raw) for raw in messages]
        self._snapshots[chat_name] = signatures
        self._seen_counts[chat_name] = Counter(signatures)
        logger.info("Baseline established for %s", chat_name)

    @staticmethod
    def _session_marker(info: dict[str, Any]) -> str:
        return "\0".join(
            str(info.get(key, ""))
            for key in ("time", "content", "isnew", "new_count")
        )

    def _poll_chat(self, chat_name: str) -> None:
        messages = self.adapter.get_chat_messages(chat_name, last_msg_count=30)
        current = [self._message_signature(raw) for raw in messages]
        previous = self._snapshots.get(chat_name, [])
        if current == previous:
            return

        start_index = self._new_message_start(previous, current)
        self._snapshots[chat_name] = current
        if start_index is None:
            self._merge_seen_counts(chat_name, current)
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
                "New message: %s/%s [%s]",
                chat_name,
                message.sender_name,
                message.message_type.value,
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
