"""Tests for recovery logic (Step 27 + related)."""

import os
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent.database import (
    close_conn,
    create_reply_task,
    get_conn,
    get_pending_tasks,
    get_recoverable_tasks,
    get_task_by_id,
    init_db,
    save_boot,
    update_task_status,
)
from agent.models import (
    Action,
    BootRecord,
    ConversationState,
    Direction,
    Message,
    MessageType,
    ReplyTask,
    RiskLevel,
    TaskStatus,
)
from agent.processor import MessageProcessor
from agent.recovery import (
    BootManager,
    GracefulShutdown,
    InstanceLock,
    StartupRecovery,
)


@pytest.fixture
def tmp_db():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test.db"
        init_db(db_path)
        yield str(db_path)
        close_conn()


@pytest.fixture
def tmp_lock():
    with tempfile.TemporaryDirectory() as tmpdir:
        lock_path = Path(tmpdir) / "instance.lock"
        yield str(lock_path)


class TestInstanceLock:
    def test_acquire_and_release(self, tmp_lock):
        lock = InstanceLock(tmp_lock)
        assert lock.acquire() is True
        assert lock.acquired is True
        assert Path(tmp_lock).exists()
        lock.release()
        assert not Path(tmp_lock).exists()

    def test_stale_lock_cleanup(self, tmp_lock):
        """Stale lock (dead PID) should be cleaned up."""
        Path(tmp_lock).write_text("99999\n2024-01-01\nold\n", encoding="utf-8")
        lock = InstanceLock(tmp_lock)
        assert lock.acquire() is True

    def test_active_lock_rejection(self, tmp_lock):
        """Active lock (current PID) should reject second instance."""
        lock1 = InstanceLock(tmp_lock)
        assert lock1.acquire() is True

        lock2 = InstanceLock(tmp_lock)
        assert lock2.acquire() is False
        lock1.release()


class TestBootManager:
    def test_create_boot(self, tmp_db):
        mgr = BootManager(tmp_db)
        boot = mgr.start()
        assert boot.boot_id.startswith("boot_")
        assert mgr.boot_id == boot.boot_id

    def test_save_baseline(self, tmp_db):
        mgr = BootManager(tmp_db)
        mgr.start()
        mgr.save_baseline("msg_key_123", datetime(2024, 1, 1, 12, 0, 0))
        assert mgr.baseline_message_key == "msg_key_123"


def test_task_audit_fields_are_updated(tmp_db):
    conn = get_conn(tmp_db)
    task_id = create_reply_task(conn, ReplyTask(
        message_keys=["key1"],
        chat_name="chat1",
        contact_mode="draft",
        merged_content="hello",
        action=Action.IGNORE,
    ))

    update_task_status(
        conn,
        task_id,
        TaskStatus.DRAFT,
        action=Action.REPLY.value,
        intent="greeting",
        reason_code="safe_reply",
        risk_level=RiskLevel.LOW.value,
    )

    task = get_task_by_id(conn, task_id)
    assert task is not None
    assert task.action == Action.REPLY
    assert task.intent == "greeting"
    assert task.reason_code == "safe_reply"


def test_analysis_and_recovery_queues_are_separate(tmp_db):
    conn = get_conn(tmp_db)
    pending_id = create_reply_task(conn, ReplyTask(
        message_keys=["pending"],
        chat_name="chat1",
        contact_mode="draft",
        merged_content="hello",
        action=Action.IGNORE,
        status=TaskStatus.PENDING,
    ))
    waiting_id = create_reply_task(conn, ReplyTask(
        message_keys=["waiting"],
        chat_name="chat2",
        contact_mode="auto",
        merged_content="hello",
        action=Action.REPLY,
        status=TaskStatus.WAITING_SEND,
    ))

    assert [task.id for task in get_pending_tasks(conn)] == [pending_id]
    assert [task.id for task in get_recoverable_tasks(conn)] == [waiting_id]


def test_manual_reply_cancels_unsent_task(tmp_db):
    conn = get_conn(tmp_db)
    task_id = create_reply_task(conn, ReplyTask(
        message_keys=["incoming"],
        chat_name="廖上发",
        contact_mode="auto",
        merged_content="hello",
        action=Action.REPLY,
        status=TaskStatus.WAITING_SEND,
    ))
    processor = MessageProcessor(tmp_db)
    processor._process_single(Message(
        message_key="manual",
        boot_id="boot",
        chat_name="廖上发",
        sender_name="self",
        message_type=MessageType.TEXT,
        content="我来回复",
        direction=Direction.SENT,
    ))

    task = get_task_by_id(conn, task_id)
    assert task is not None
    assert task.status == TaskStatus.CANCELLED_BY_USER
    assert task.reason_code == "human_reply"


def test_observed_auto_reply_confirms_uncertain_send(tmp_db):
    conn = get_conn(tmp_db)
    task_id = create_reply_task(conn, ReplyTask(
        message_keys=["incoming"],
        chat_name="Alice",
        contact_mode="auto",
        merged_content="hello",
        action=Action.REPLY,
        reply_text="automatic reply",
        status=TaskStatus.SEND_UNCERTAIN,
    ))
    processor = MessageProcessor(tmp_db)

    processor._process_single(Message(
        message_key="observed-auto-reply",
        boot_id="boot",
        chat_name="Alice",
        sender_name="self",
        message_type=MessageType.TEXT,
        content="automatic reply",
        direction=Direction.SENT,
    ))

    task = get_task_by_id(conn, task_id)
    assert task is not None
    assert task.status == TaskStatus.SENT
    assert task.sent_at is not None


class TestStartupRecovery:
    def _create_task(self, conn, status: TaskStatus) -> int:
        from agent.database import create_reply_task
        task = ReplyTask(
            message_keys=["key1"],
            chat_name="chat1",
            contact_mode="auto",
            merged_content="test message",
            action=Action.REPLY,
            status=status,
            confidence=0.9,
            reply_text="test reply",
        )
        return create_reply_task(conn, task)

    def test_recover_analyzing_to_pending(self, tmp_db):
        """ANALYZING tasks should be reset to PENDING."""
        conn = get_conn(tmp_db)
        task_id = self._create_task(conn, TaskStatus.ANALYZING)

        adapter = MagicMock()
        recovery = StartupRecovery(tmp_db, adapter)
        count = recovery.recover()
        assert count >= 1

        # Verify task is now PENDING
        task = self._get_task(conn, task_id)
        assert task.status == TaskStatus.PENDING

    def test_recover_sending_to_send_uncertain(self, tmp_db):
        """SENDING tasks without matching tail should become SEND_UNCERTAIN."""
        conn = get_conn(tmp_db)
        task_id = self._create_task(conn, TaskStatus.SENDING)

        adapter = MagicMock()
        adapter.get_chat_tail.return_value = []  # No messages found
        recovery = StartupRecovery(tmp_db, adapter)
        recovery.recover()

        task = self._get_task(conn, task_id)
        assert task.status == TaskStatus.SEND_UNCERTAIN

    def test_recover_sending_to_sent(self, tmp_db):
        """SENDING tasks with matching tail should become SENT."""
        conn = get_conn(tmp_db)
        task_id = self._create_task(conn, TaskStatus.SENDING)

        # Mock tail with matching message
        adapter = MagicMock()
        adapter.get_chat_tail.return_value = [
            {"type": "self", "content": "test reply"},
        ]
        recovery = StartupRecovery(tmp_db, adapter)
        recovery.recover()

        task = self._get_task(conn, task_id)
        assert task.status == TaskStatus.SENT

    def _get_task(self, conn, task_id: int) -> ReplyTask:
        from agent.database import get_task_by_id
        task = get_task_by_id(conn, task_id)
        assert task is not None
        return task


class TestGracefulShutdown:
    def test_programmatic_request(self):
        shutdown = GracefulShutdown()

        shutdown.request("test")

        assert shutdown.should_stop()

    def test_shutdown_signal(self):
        """Shutdown should be triggered by signal."""
        shutdown = GracefulShutdown()
        assert not shutdown.should_stop()

        def trigger():
            shutdown._shutdown_event.set()

        import threading
        t = threading.Thread(target=trigger)
        t.start()
        shutdown.wait(timeout=2.0)
        t.join()
        assert shutdown.should_stop()
