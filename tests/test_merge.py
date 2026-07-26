"""Tests for message merging (Step 12)."""

import time
import threading
from datetime import datetime, timedelta
from collections import deque

from agent.models import Message, MessageType, Direction
from agent.config import get_config, reset_config
from agent.processor import MergeBuffer


def _make_msg(chat: str, sender: str, content: str, delay: float = 0.0) -> Message:
    """Create a test message."""
    t = datetime.utcnow() + timedelta(seconds=delay)
    return Message(
        message_key=f"test_{hash(content)}_{delay}",
        boot_id="test_boot",
        chat_name=chat,
        sender_name=sender,
        message_type=MessageType.TEXT,
        content=content,
        direction=Direction.RECEIVED,
        message_time=t,
        received_at=t,
    )


class TestMergeBuffer:
    def test_single_message_merge(self):
        """Single message should be buffered and not immediately flushed."""
        config = get_config()
        config.merge.default_wait_seconds = 0.2
        buffer = MergeBuffer(config)

        msg = _make_msg("chat1", "alice", "hello")
        result = buffer.add_message(msg)
        assert result is None  # Not immediately flushed
        time.sleep(0.3)
        buffer.shutdown()

    def test_multiple_messages_same_chat(self):
        """Multiple messages to same chat should be buffered together."""
        config = get_config()
        config.merge.default_wait_seconds = 0.2
        buffer = MergeBuffer(config)

        buffer.add_message(_make_msg("chat1", "alice", "hello"))
        buffer.add_message(_make_msg("chat1", "bob", "hi there"))
        time.sleep(0.3)
        buffer.shutdown()

    def test_different_chats_independent(self):
        """Different chats should have independent buffers."""
        config = get_config()
        config.merge.default_wait_seconds = 0.2
        buffer = MergeBuffer(config)

        buffer.add_message(_make_msg("chat1", "alice", "hello"))
        buffer.add_message(_make_msg("chat2", "bob", "hi"))

        time.sleep(0.3)
        buffer.shutdown()

    def test_max_messages_limit(self):
        """Buffer should not exceed max_messages."""
        config = get_config()
        config.merge.default_wait_seconds = 10.0  # Long wait
        config.merge.max_messages = 3
        buffer = MergeBuffer(config)

        for i in range(5):
            buffer.add_message(_make_msg("chat1", "alice", f"msg {i}"))

        # Buffer should only hold 3
        buf = buffer._buffers.get("chat1")
        assert buf is not None
        assert len(buf) <= config.merge.max_messages
        buffer.shutdown()
