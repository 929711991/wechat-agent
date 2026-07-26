"""wxauto4 adapter layer for wechat-agent.

All wxauto4 calls are centralized here. Business code never calls wxauto4 directly.
All exceptions are converted to project-specific errors — no exceptions are swallowed.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, TypeVar

logger = logging.getLogger("wechat_agent.wechat")


class WeChatError(Exception):
    """Base WeChat error."""


class WeChatNotAvailableError(WeChatError):
    """WeChat window not found or not logged in."""


class WeChatSendError(WeChatError):
    """Failed to send message."""


class WeChatSwitchError(WeChatError):
    """Failed to switch chat."""


F = TypeVar("F", bound=Callable[..., Any])


def _safe_call(func: F, error_msg: str, *args: Any, **kwargs: Any) -> Any:
    """Wrap a wxauto4 call with consistent error handling."""
    try:
        return func(*args, **kwargs)
    except ImportError as exc:
        raise WeChatNotAvailableError(f"wxauto4 not installed: {exc}") from exc
    except Exception as exc:
        logger.error("%s: %s", error_msg, exc)
        raise WeChatError(f"{error_msg}: {exc}") from exc


class WeChatAdapter:
    """Wrapper around wxauto4 WeChat instance."""

    def __init__(self) -> None:
        self._wx: Any = None
        self._current_chat: str | None = None

    def initialize(self) -> None:
        """Initialize connection to WeChat desktop app."""
        try:
            from wxauto import WeChat  # type: ignore[import-untyped]
        except ImportError as exc:
            raise WeChatNotAvailableError(f"wxauto4 not installed: {exc}") from exc

        self._wx = _safe_call(
            WeChat, "Failed to initialize WeChat connection"
        )()
        self._current_chat = None
        logger.info("WeChat adapter initialized")

    def is_available(self) -> bool:
        """Check if WeChat connection is alive."""
        if self._wx is None:
            return False
        try:
            # Quick check: try to get chat list
            self._wx.GetChatList()
            return True
        except Exception:
            return False

    def get_chat_list(self) -> list[str]:
        """Get list of available chat names."""
        if self._wx is None:
            raise WeChatNotAvailableError("WeChat not initialized")
        return _safe_call(
            self._wx.GetChatList, "Failed to get chat list"
        )

    def get_current_chat_name(self) -> str | None:
        """Get the name of the currently active chat."""
        if self._wx is None:
            return None
        try:
            return self._wx.CurrentChat()
        except Exception:
            return None

    def switch_chat(self, chat_name: str) -> None:
        """Switch to a specific chat. Raises on failure."""
        if self._wx is None:
            raise WeChatNotAvailableError("WeChat not initialized")
        _safe_call(
            self._wx.ChatWith, "Failed to switch chat", chat_name
        )
        time.sleep(0.3)  # Small delay for UI to settle
        self._current_chat = chat_name
        logger.debug("Switched to chat: %s", chat_name)

    def get_chat_messages(
        self, chat_name: str, last_msg_count: int = 20
    ) -> list[dict[str, Any]]:
        """Get messages from a chat."""
        if self._wx is None:
            raise WeChatNotAvailableError("WeChat not initialized")
        self.switch_chat(chat_name)
        return _safe_call(
            self._wx.GetAllMessage, "Failed to get messages", last_msg_count
        )

    def get_chat_tail(self, chat_name: str, count: int = 5) -> list[dict[str, Any]]:
        """Get the last N messages from a chat (for baseline and verification)."""
        msgs = self.get_chat_messages(chat_name, last_msg_count=count)
        return msgs[-count:] if msgs else []

    def send_message(self, chat_name: str, content: str) -> None:
        """Send a text message to a chat.

        IMPORTANT: Caller MUST have already called switch_chat and verified
        the current chat name matches chat_name.
        """
        if self._wx is None:
            raise WeChatNotAvailableError("WeChat not initialized")
        _safe_call(
            self._wx.SendMsg, "Failed to send message", content
        )
        self._current_chat = chat_name
        logger.debug("Sent message to %s (%d chars)", chat_name, len(content))

    def get_self_sent_messages(
        self, chat_name: str, count: int = 5
    ) -> list[dict[str, Any]]:
        """Get recently sent messages from self in a chat."""
        msgs = self.get_chat_messages(chat_name, last_msg_count=count)
        return [m for m in msgs if m.get("type") == "self"][-count:]

    def get_baseline_messages(self, chat_name: str, count: int = 20) -> list[dict[str, Any]]:
        """Get current chat tail for baseline establishment."""
        return self.get_chat_tail(chat_name, count=count)

    def cleanup(self) -> None:
        """Release resources."""
        self._wx = None
        self._current_chat = None
        logger.info("WeChat adapter cleaned up")
