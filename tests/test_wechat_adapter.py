from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest

from agent.wechat_adapter import (
    WeChatAdapter,
    WeChatBusyError,
    WeChatDraftConflictError,
)


class ValuePattern:
    def __init__(self, value: str = "") -> None:
        self.Value = value


def make_draft_adapter(existing: str = "") -> tuple[WeChatAdapter, MagicMock]:
    adapter = WeChatAdapter()
    wx = MagicMock()
    wx.ChatInfo.return_value = {"chat_name": "Alice"}
    pattern = ValuePattern(existing)
    wx.ChatBox.editbox.GetValuePattern.return_value = pattern
    wx.ChatBox.send_text.side_effect = lambda text: setattr(pattern, "Value", text)
    adapter._wx = wx
    adapter.automation_session = MagicMock(return_value=nullcontext())
    adapter.interaction_is_safe = MagicMock(return_value=True)
    return adapter, wx


def test_stage_draft_fills_input_without_sending():
    adapter, wx = make_draft_adapter()
    with patch("agent.wechat_adapter.time.sleep"):
        adapter.stage_draft("Alice", "draft reply")

    wx.ChatBox.send_text.assert_called_once_with("draft reply")
    wx.SendMsg.assert_not_called()


def test_stage_draft_never_overwrites_human_text():
    adapter, wx = make_draft_adapter("my unfinished reply")
    with patch("agent.wechat_adapter.time.sleep"):
        with pytest.raises(WeChatDraftConflictError):
            adapter.stage_draft("Alice", "AI draft")

    wx.ChatBox.send_text.assert_not_called()
    wx.SendMsg.assert_not_called()


def test_send_message_returns_wxauto_confirmation():
    adapter, wx = make_draft_adapter()
    result = MagicMock()
    result.is_success = True
    wx.SendMsg.return_value = result

    assert adapter.send_message("Alice", "reply") is True
    wx.SendMsg.assert_called_once_with("reply")


def test_automation_input_tolerance_never_bypasses_initial_idle_gate():
    adapter = WeChatAdapter()
    adapter._wx = MagicMock()
    adapter._wx.ChatInfo.return_value = {"chat_name": "Alice"}
    adapter.can_automate = MagicMock(return_value=False)

    with pytest.raises(WeChatBusyError):
        with adapter.automation_session(tolerate_automation_input=True):
            pass

    adapter.can_automate.assert_called_once_with(
        None,
        allow_wechat_foreground=False,
        allow_missing_foreground=False,
    )
