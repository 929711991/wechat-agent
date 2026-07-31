from collections import Counter
from contextlib import contextmanager
import threading
import time
from unittest.mock import MagicMock

from agent.database import close_conn, get_conn, init_db
from agent.listener import MessageListener
from agent.models import MessageType
from agent.processor import MessageProcessor
from agent.wechat_adapter import WeChatBusyError


def test_listen_cycle_keeps_session_snapshot_and_chat_poll_in_one_automation_session(
    tmp_path,
):
    close_conn()
    init_db(tmp_path / "listener.db")
    events = []
    adapter = MagicMock()

    @contextmanager
    def automation_session(**kwargs):
        events.append(("enter", kwargs))
        yield
        events.append(("exit", kwargs))

    adapter.automation_session.side_effect = automation_session
    adapter.get_session_snapshot.side_effect = lambda: (
        events.append(("snapshot", None))
        or {
            "Alice": {
                "time": "10:00",
                "content": "",
                "isnew": False,
                "new_count": 0,
            }
        }
    )
    adapter.get_chat_messages.side_effect = lambda *args, **kwargs: (
        events.append(("messages", args[0])) or []
    )
    listener = MessageListener(
        adapter, MagicMock(), MagicMock(), tmp_path / "listener.db"
    )
    listener._listen_chats = MagicMock(return_value=["Alice"])
    listener._running = True
    thread = threading.Thread(target=listener._listen_loop)
    thread.start()

    deadline = time.monotonic() + 2
    while not any(event[0] == "messages" for event in events):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    listener._running = False
    thread.join(timeout=3)

    assert [event[0] for event in events[:4]] == [
        "enter",
        "snapshot",
        "messages",
        "exit",
    ]
    assert events[0][1] == {
        "allow_wechat_foreground": True,
        "allow_missing_foreground": True,
        "tolerate_automation_input": True,
    }


def test_busy_outer_poll_does_not_request_reconnect(tmp_path):
    close_conn()
    init_db(tmp_path / "listener.db")
    adapter = MagicMock()
    adapter.automation_session.side_effect = WeChatBusyError("active")
    listener = MessageListener(
        adapter, MagicMock(), MagicMock(), tmp_path / "listener.db"
    )
    listener._listen_chats = MagicMock(return_value=["Alice"])
    listener._running = True
    thread = threading.Thread(target=listener._listen_loop)
    thread.start()
    time.sleep(0.1)
    listener._running = False
    thread.join(timeout=3)

    assert listener.reconnect_needed() is False
    adapter.get_session_snapshot.assert_not_called()


def test_message_snapshot_unchanged_has_full_overlap():
    previous = ["a", "b", "c"]
    assert MessageListener._suffix_prefix_overlap(previous, previous) == 3


def test_message_snapshot_shift_emits_only_new_tail():
    previous = ["a", "b", "c"]
    current = ["b", "c", "d"]
    overlap = MessageListener._suffix_prefix_overlap(previous, current)
    assert current[overlap:] == ["d"]


def test_message_snapshot_without_overlap_rebases_safely():
    assert MessageListener._suffix_prefix_overlap(["a", "b"], ["x", "y"]) == 0


def test_prepended_history_uses_last_message_anchor():
    previous = ["b", "c"]
    current = ["a", "b", "c"]
    assert MessageListener._new_message_start(previous, current) == 3


def test_last_message_anchor_finds_new_tail():
    previous = ["a", "b"]
    current = ["old", "a", "b", "c"]
    start = MessageListener._new_message_start(previous, current)
    assert current[start:] == ["c"]


def test_stable_count_blocks_rerendered_old_messages():
    known = Counter(["a", "b"])
    assert MessageListener._unseen_indexes(["a", "b"], known, 0) == []


def test_stable_count_allows_added_duplicate_message():
    known = Counter(["a"])
    indexes = MessageListener._unseen_indexes(["a", "a"], known, 0)
    assert indexes == [0]


def test_unchanged_session_does_not_switch_chat(tmp_path):
    init_db(tmp_path / "listener.db")
    adapter = MagicMock()
    adapter.get_chat_messages.return_value = []
    listener = MessageListener(
        adapter,
        MagicMock(),
        MagicMock(),
        tmp_path / "listener.db",
    )
    listener._running = True
    info = {"time": "10:00", "content": "hello", "isnew": False, "new_count": 0}

    listener._poll_changed_chats(["Alice"], {"Alice": info})
    listener._poll_changed_chats(["Alice"], {"Alice": info})

    adapter.get_chat_messages.assert_called_once_with("Alice", last_msg_count=30)


def test_busy_desktop_leaves_changed_session_pending(tmp_path):
    init_db(tmp_path / "listener.db")
    adapter = MagicMock()
    adapter.get_chat_messages.return_value = []
    listener = MessageListener(
        adapter,
        MagicMock(),
        MagicMock(),
        tmp_path / "listener.db",
    )
    listener._running = True
    initial = {"time": "10:00", "content": "old", "isnew": False, "new_count": 0}
    changed = {"time": "10:01", "content": "new", "isnew": True, "new_count": 1}
    listener._poll_changed_chats(["Alice"], {"Alice": initial})
    old_marker = listener._session_markers["Alice"]
    listener._poll_chat = MagicMock(side_effect=WeChatBusyError("active"))

    listener._poll_changed_chats(["Alice"], {"Alice": changed})

    assert listener._session_markers["Alice"] == old_marker


def test_contact_absent_from_session_list_does_not_block_visible_chat(tmp_path):
    init_db(tmp_path / "listener.db")
    adapter = MagicMock()
    adapter.get_chat_messages.return_value = []
    listener = MessageListener(
        adapter, MagicMock(), MagicMock(), tmp_path / "listener.db"
    )
    listener._running = True

    listener._poll_changed_chats(
        ["Absent", "Visible"],
        {"Visible": {"time": "10:00", "content": "", "isnew": False, "new_count": 0}},
    )

    adapter.get_chat_messages.assert_called_once_with("Visible", last_msg_count=30)


def test_unread_chat_is_polled_before_baseline_only_chat(tmp_path):
    init_db(tmp_path / "listener.db")
    adapter = MagicMock()
    adapter.get_chat_messages.return_value = []
    listener = MessageListener(
        adapter, MagicMock(), MagicMock(), tmp_path / "listener.db"
    )
    listener._running = True

    listener._poll_changed_chats(
        ["BaselineFirst", "UnreadSecond"],
        {
            "BaselineFirst": {
                "time": "10:00", "content": "old", "isnew": False, "new_count": 0,
            },
            "UnreadSecond": {
                "time": "10:01", "content": "new", "isnew": True, "new_count": 1,
            },
        },
    )

    assert adapter.get_chat_messages.call_count == 1
    assert adapter.get_chat_messages.call_args_list[0].args[0] == "UnreadSecond"


def test_only_one_chat_is_switched_per_poll_cycle(tmp_path):
    init_db(tmp_path / "listener.db")
    adapter = MagicMock()
    adapter.get_chat_messages.return_value = []
    listener = MessageListener(
        adapter, MagicMock(), MagicMock(), tmp_path / "listener.db"
    )
    listener._running = True

    sessions = {
        "Alice": {
            "time": "10:00", "content": "", "isnew": False, "new_count": 0,
        },
        "Bob": {
            "time": "10:00", "content": "", "isnew": False, "new_count": 0,
        },
    }
    listener._poll_changed_chats(["Alice", "Bob"], sessions)

    adapter.get_chat_messages.assert_called_once_with("Alice", last_msg_count=30)
    assert "Bob" not in listener._snapshots


def test_initial_unread_session_emits_only_marked_incoming_messages(tmp_path):
    init_db(tmp_path / "listener.db")
    adapter = MagicMock()
    old_received = {
        "sender": "Alice", "content": "old", "type": "text",
        "attr": "", "direction": "received",
    }
    old_sent = {
        "sender": "self", "content": "sent", "type": "text",
        "attr": "self", "direction": "sent",
    }
    new_received = {
        "sender": "Alice", "content": "new", "type": "text",
        "attr": "", "direction": "received",
    }
    adapter.get_chat_messages.return_value = [old_received, old_sent, new_received]
    listener = MessageListener(
        adapter,
        MagicMock(),
        MagicMock(),
        tmp_path / "listener.db",
    )
    listener._running = True
    listener._process_message = MagicMock()

    listener._poll_changed_chats(
        ["Alice"],
        {"Alice": {"time": "10:01", "content": "new", "isnew": True, "new_count": 1}},
    )

    listener._process_message.assert_called_once_with(
        "Alice", new_received, listener._make_key(new_received, "Alice")
    )
    assert listener._snapshots["Alice"]


def test_initial_unread_image_is_retained_for_audit(tmp_path):
    init_db(tmp_path / "listener.db")
    adapter = MagicMock()
    image = {
        "id": "image-1",
        "sender": "Alice",
        "content": "图片",
        "type": "image",
        "attr": "",
        "direction": "received",
    }
    adapter.get_chat_messages.return_value = [image]
    listener = MessageListener(
        adapter, MagicMock(), MagicMock(), tmp_path / "listener.db"
    )
    listener._running = True
    listener._process_message = MagicMock()

    listener._poll_changed_chats(
        ["Alice"],
        {"Alice": {"time": "10:01", "content": "[图片]", "isnew": True, "new_count": 1}},
    )

    listener._process_message.assert_called_once_with(
        "Alice", image, listener._make_key(image, "Alice")
    )


def test_initial_session_without_unread_marker_stays_baseline_only(tmp_path):
    init_db(tmp_path / "listener.db")
    adapter = MagicMock()
    old_received = {
        "sender": "Alice", "content": "old", "type": "text",
        "attr": "", "direction": "received",
    }
    adapter.get_chat_messages.return_value = [old_received]
    listener = MessageListener(
        adapter,
        MagicMock(),
        MagicMock(),
        tmp_path / "listener.db",
    )
    listener._running = True
    listener._process_message = MagicMock()

    listener._poll_changed_chats(
        ["Alice"],
        {"Alice": {"time": "10:00", "content": "old", "isnew": "false", "new_count": "0"}},
    )

    listener._process_message.assert_not_called()


def test_checkpoint_restores_tail_and_emits_message_received_while_restarting(tmp_path):
    db_path = tmp_path / "listener.db"
    init_db(db_path)
    old_received = {
        "sender": "Alice", "content": "old", "type": "text",
        "attr": "", "direction": "received",
    }
    new_received = {
        "sender": "Alice", "content": "new", "type": "text",
        "attr": "", "direction": "received",
    }
    initial_info = {"time": "10:00", "content": "old", "isnew": False, "new_count": 0}
    updated_info = {"time": "10:01", "content": "new", "isnew": False, "new_count": 0}

    first_adapter = MagicMock()
    first_adapter.get_chat_messages.return_value = [old_received]
    first_listener = MessageListener(
        first_adapter, MagicMock(), MagicMock(), db_path
    )
    first_listener._running = True
    first_listener._poll_changed_chats(["Alice"], {"Alice": initial_info})

    second_adapter = MagicMock()
    second_adapter.get_chat_messages.return_value = [old_received, new_received]
    second_listener = MessageListener(
        second_adapter, MagicMock(), MagicMock(), db_path
    )
    second_listener._process_message = MagicMock()
    second_listener._restore_checkpoints(["Alice"])
    second_listener._running = True
    second_listener._poll_changed_chats(["Alice"], {"Alice": updated_info})

    second_listener._process_message.assert_called_once_with(
        "Alice", new_received, second_listener._make_key(new_received, "Alice")
    )


def test_rebased_view_recovers_session_marked_unread_message(tmp_path):
    db_path = tmp_path / "listener.db"
    init_db(db_path)
    adapter = MagicMock()
    new_received = {
        "sender": "Alice", "content": "new", "type": "text",
        "attr": "", "direction": "received",
    }
    adapter.get_chat_messages.return_value = [new_received]
    listener = MessageListener(adapter, MagicMock(), MagicMock(), db_path)
    listener._snapshots["Alice"] = ["missing-anchor"]
    listener._seen_counts["Alice"] = Counter(["missing-anchor"])
    listener._process_message = MagicMock()

    listener._poll_chat("Alice", unread_count=1)

    listener._process_message.assert_called_once_with(
        "Alice", new_received, listener._make_key(new_received, "Alice")
    )


def test_rebased_view_recovers_changed_session_preview_after_unread_was_cleared(
    tmp_path,
):
    db_path = tmp_path / "listener.db"
    init_db(db_path)
    adapter = MagicMock()
    new_received = {
        "sender": "Alice",
        "content": "new message",
        "type": "text",
        "attr": "",
        "direction": "received",
    }
    adapter.get_chat_messages.return_value = [new_received]
    listener = MessageListener(adapter, MagicMock(), MagicMock(), db_path)
    listener._snapshots["Alice"] = ["missing-anchor"]
    listener._seen_counts["Alice"] = Counter(["missing-anchor"])
    listener._process_message = MagicMock()

    listener._poll_chat(
        "Alice",
        unread_count=0,
        session_content="new message",
    )

    listener._process_message.assert_called_once_with(
        "Alice", new_received, listener._make_key(new_received, "Alice")
    )


def test_rebased_view_recovers_file_from_changed_session_preview(tmp_path):
    db_path = tmp_path / "listener.db"
    init_db(db_path)
    adapter = MagicMock()
    sent_file = {
        "id": "file-1",
        "sender": "self",
        "content": "文件\n999.png\n微信电脑版",
        "type": "file",
        "attr": "self",
        "direction": "sent",
    }
    adapter.get_chat_messages.return_value = [sent_file]
    listener = MessageListener(adapter, MagicMock(), MagicMock(), db_path)
    listener._snapshots["Alice"] = ["missing-anchor"]
    listener._seen_counts["Alice"] = Counter(["missing-anchor"])
    listener._process_message = MagicMock()

    listener._poll_chat(
        "Alice",
        unread_count=0,
        session_content="[文件]",
    )

    listener._process_message.assert_called_once_with(
        "Alice", sent_file, listener._make_key(sent_file, "Alice")
    )


def test_received_file_is_persisted_but_never_creates_reply_task(tmp_path):
    db_path = tmp_path / "listener.db"
    init_db(db_path)
    boot_mgr = MagicMock()
    boot_mgr.boot_id = "boot-1"
    on_message = MagicMock()
    listener = MessageListener(MagicMock(), boot_mgr, on_message, db_path)
    raw = {
        "id": "file-2",
        "sender": "Alice",
        "content": "文件\n999.png",
        "type": "file",
        "attr": "",
        "direction": "received",
    }

    listener._process_message("Alice", raw, listener._make_key(raw, "Alice"))

    message = on_message.call_args.args[0]
    assert message.message_type == MessageType.UNSUPPORTED
    MessageProcessor(db_path)._process_single(message)
    conn = get_conn(db_path)
    assert conn.execute("SELECT COUNT(*) FROM message").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM reply_task").fetchone()[0] == 0
