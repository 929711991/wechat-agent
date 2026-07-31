from unittest.mock import patch

from agent.desktop_guard import DesktopState, can_automate


def test_active_user_blocks_automation():
    state = DesktopState(1, 100, 2.0, "notepad.exe")
    with patch("agent.desktop_guard.capture_desktop_state", return_value=state):
        assert can_automate(15.0) is False


def test_wechat_foreground_blocks_automation_even_when_idle():
    state = DesktopState(1, 100, 60.0, "weixin.exe")
    with patch("agent.desktop_guard.capture_desktop_state", return_value=state):
        assert can_automate(15.0) is False


def test_idle_wechat_foreground_can_be_explicitly_allowed():
    state = DesktopState(1, 100, 60.0, "wechatappex.exe")
    with patch("agent.desktop_guard.capture_desktop_state", return_value=state):
        assert can_automate(15.0, allow_wechat_foreground=True) is True


def test_idle_background_desktop_allows_automation():
    state = DesktopState(1, 100, 60.0, "notepad.exe")
    with patch("agent.desktop_guard.capture_desktop_state", return_value=state):
        assert can_automate(15.0) is True


def test_unknown_foreground_window_blocks_automation():
    state = DesktopState(0, 100, 60.0, "")
    with patch("agent.desktop_guard.capture_desktop_state", return_value=state):
        assert can_automate(15.0) is False


def test_missing_foreground_can_be_explicitly_allowed_when_idle():
    state = DesktopState(0, 100, 60.0, "")
    with patch("agent.desktop_guard.capture_desktop_state", return_value=state):
        assert can_automate(15.0, allow_missing_foreground=True) is True


def test_active_non_wechat_desktop_can_be_allowed_for_background_polling():
    state = DesktopState(123, 100, 0.0, "code.exe")
    with patch("agent.desktop_guard.capture_desktop_state", return_value=state):
        assert can_automate(15.0, allow_active_background=True) is True


def test_active_wechat_foreground_still_blocks_background_polling():
    state = DesktopState(123, 100, 0.0, "weixin.exe")
    with patch("agent.desktop_guard.capture_desktop_state", return_value=state):
        assert (
            can_automate(
                15.0,
                allow_wechat_foreground=True,
                allow_active_background=True,
            )
            is False
        )
