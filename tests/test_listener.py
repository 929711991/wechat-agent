from collections import Counter
from unittest.mock import MagicMock

from agent.listener import MessageListener
from agent.wechat_adapter import WeChatBusyError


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
