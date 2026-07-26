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
    get_conn,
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
    TaskStatus,
)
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
