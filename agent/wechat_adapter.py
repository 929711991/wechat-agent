"""Small wxauto4 adapter used by the rest of the application."""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, TypeVar

from agent.config import get_config
from agent.desktop_guard import (
    DesktopState,
    can_automate,
    capture_desktop_state,
    is_wechat_foreground,
    restore_foreground,
)

logger = logging.getLogger("wechat_agent.wechat")


class WeChatError(Exception):
    """Base WeChat error."""


class WeChatNotAvailableError(WeChatError):
    """WeChat is not running, logged in, or compatible."""


class WeChatSendError(WeChatError):
    """Failed to send a message."""


class WeChatSwitchError(WeChatError):
    """Failed to switch to the requested chat."""


class WeChatBusyError(WeChatError):
    """The user is active, so UI automation must wait."""


class WeChatDraftConflictError(WeChatError):
    """The target input box already contains a human draft."""


F = TypeVar("F", bound=Callable[..., Any])


def _safe_call(func: F, error_msg: str, *args: Any, **kwargs: Any) -> Any:
    try:
        return func(*args, **kwargs)
    except ImportError as exc:
        raise WeChatNotAvailableError(f"wxauto4 not installed: {exc}") from exc
    except Exception as exc:
        logger.error("%s: %s", error_msg, exc)
        raise WeChatError(f"{error_msg}: {exc}") from exc


class WeChatAdapter:
    """Thread-safe wrapper around the wxauto4 free API."""

    def __init__(self) -> None:
        self._wx: Any = None
        self._current_chat: str | None = None
        self._lock = threading.RLock()
        self._interaction_depth = 0
        self._desktop_state: DesktopState | None = None
        self._original_chat: str | None = None
        self._tolerate_automation_input = False

    def initialize(self) -> None:
        try:
            from wxauto4 import WeChat  # type: ignore[import-untyped]
        except ImportError as exc:
            raise WeChatNotAvailableError(f"wxauto4 not installed: {exc}") from exc

        try:
            with self._lock:
                self._wx = WeChat(debug=False, resize=False, ads=False)
                if not self._wx.IsOnline():
                    raise WeChatNotAvailableError("WeChat is not logged in")
                self._current_chat = self._chat_name()
        except WeChatNotAvailableError:
            raise
        except Exception as exc:
            raise WeChatNotAvailableError(
                f"Failed to initialize wxauto4 (requires WeChat 4.1.8.107): {exc}"
            ) from exc
        logger.info("WeChat adapter initialized")

    def is_available(self) -> bool:
        with self._lock:
            try:
                return bool(self._wx and self._wx.IsOnline())
            except Exception:
                return False

    def get_chat_list(self) -> list[str]:
        return list(self.get_session_snapshot())

    def get_session_snapshot(self) -> dict[str, dict[str, Any]]:
        """Return current session metadata keyed by chat name."""
        with self._lock:
            self._require_initialized()
            sessions = _safe_call(self._wx.GetSession, "Failed to get session list")
            result: dict[str, dict[str, Any]] = {}
            for item in sessions:
                info = dict(item.info)
                name = str(info.get("name", "")).strip()
                if name:
                    result[name] = info
            return result

    def get_current_chat_name(self) -> str | None:
        with self._lock:
            if self._wx is None:
                return None
            try:
                return self._chat_name()
            except Exception:
                return None

    def can_automate(
        self,
        min_idle_seconds: float | None = None,
        allow_wechat_foreground: bool = False,
        allow_missing_foreground: bool = False,
    ) -> bool:
        threshold = (
            min_idle_seconds
            if min_idle_seconds is not None
            else get_config().wechat.user_idle_seconds
        )
        return can_automate(
            threshold,
            allow_wechat_foreground,
            allow_missing_foreground,
        )

    def interaction_is_safe(self) -> bool:
        with self._lock:
            if self._interaction_depth == 0 or self._desktop_state is None:
                return self.can_automate()
            current = capture_desktop_state()
            if self._tolerate_automation_input:
                # Some wxauto reads update Windows' last-input timestamp.  Once
                # an idle-gated session has started, tolerate only that artifact.
                # A user bringing WeChat forward still aborts the operation.
                return bool(current.foreground_hwnd) and (
                    current.foreground_hwnd == self._desktop_state.foreground_hwnd
                    or not is_wechat_foreground(current)
                )
            if current.last_input_tick != self._desktop_state.last_input_tick:
                return False
            return (
                current.foreground_hwnd == self._desktop_state.foreground_hwnd
                or is_wechat_foreground(current)
            )

    @contextmanager
    def automation_session(
        self,
        min_idle_seconds: float | None = None,
        allow_wechat_foreground: bool = False,
        allow_missing_foreground: bool = False,
        tolerate_automation_input: bool = False,
    ) -> Iterator[None]:
        """Serialize UI work and restore the user's chat/window afterwards."""
        with self._lock:
            self._require_initialized()
            outermost = self._interaction_depth == 0
            if outermost:
                if not self.can_automate(
                    min_idle_seconds,
                    allow_wechat_foreground=allow_wechat_foreground,
                    allow_missing_foreground=allow_missing_foreground,
                ):
                    raise WeChatBusyError(
                        "Desktop is active, WeChat is foreground, or foreground is unavailable"
                    )
                self._desktop_state = capture_desktop_state()
                self._original_chat = self._chat_name()
                self._tolerate_automation_input = tolerate_automation_input
            self._interaction_depth += 1

            try:
                yield
            finally:
                self._interaction_depth -= 1
                if outermost:
                    state = self._desktop_state
                    original_chat = self._original_chat
                    self._desktop_state = None
                    self._original_chat = None
                    self._tolerate_automation_input = False

                    if (
                        original_chat
                        and state
                        and capture_desktop_state().last_input_tick
                        == state.last_input_tick
                    ):
                        try:
                            if self._chat_name() != original_chat:
                                self._switch_chat_unlocked(original_chat)
                        except Exception as exc:
                            logger.warning("Failed to restore original chat: %s", exc)
                    if state:
                        restore_foreground(state)

    def switch_chat(self, chat_name: str) -> None:
        with self.automation_session():
            self._switch_chat_unlocked(chat_name)

    def get_chat_messages(
        self, chat_name: str, last_msg_count: int = 20
    ) -> list[dict[str, Any]]:
        with self.automation_session(
            allow_wechat_foreground=True,
            allow_missing_foreground=True,
        ):
            self._switch_chat_unlocked(chat_name)
            if not self.interaction_is_safe():
                raise WeChatBusyError("User input detected during message polling")
            messages = _safe_call(
                self._wx.GetAllMessage, "Failed to get messages"
            )
            normalized: list[dict[str, Any]] = []
            time_context: str | None = None
            for message in messages:
                item = self._normalize_message(message)
                if item["type"] == "time":
                    time_context = item["content"]
                item["time"] = time_context
                normalized.append(item)
            return normalized[-last_msg_count:]

    def get_chat_tail(self, chat_name: str, count: int = 5) -> list[dict[str, Any]]:
        return self.get_chat_messages(chat_name, last_msg_count=count)

    def send_message(self, chat_name: str, content: str) -> bool | None:
        """Send a message and return wxauto's confirmation when available."""
        with self.automation_session():
            if not self.interaction_is_safe():
                raise WeChatBusyError("User input detected before send")
            if self._chat_name() != chat_name:
                raise WeChatSendError("Current chat no longer matches the send target")
            try:
                result = self._wx.SendMsg(content)
            except Exception as exc:
                raise WeChatSendError(f"Failed to send message: {exc}") from exc
            confirmed: bool | None = None
            if hasattr(result, "is_success"):
                confirmed = bool(result.is_success)
                if not confirmed:
                    raise WeChatSendError(f"wxauto4 rejected the message: {result}")
            self._current_chat = chat_name
            return confirmed

    def stage_draft(self, chat_name: str, content: str) -> None:
        """Put text in the target input box without clicking Send."""
        with self.automation_session():
            try:
                self._switch_chat_unlocked(chat_name)
                if not self.interaction_is_safe():
                    raise WeChatBusyError("User input detected before staging draft")

                editbox = self._wx.ChatBox.editbox
                existing = str(editbox.GetValuePattern().Value or "")
                if existing.strip():
                    raise WeChatDraftConflictError(
                        f"Input box for {chat_name!r} already contains text"
                    )

                self._wx.ChatBox.send_text(content)
                staged = str(editbox.GetValuePattern().Value or "")
                if content.strip() not in staged.strip():
                    raise WeChatError(
                        "Draft text could not be verified in the input box"
                    )
            except WeChatError:
                raise
            except Exception as exc:
                raise WeChatError(f"Failed to stage draft: {exc}") from exc

    def get_self_sent_messages(
        self, chat_name: str, count: int = 5
    ) -> list[dict[str, Any]]:
        messages = self.get_chat_messages(chat_name, last_msg_count=max(count * 3, 10))
        return [m for m in messages if m.get("attr") == "self"][-count:]

    def get_baseline_messages(
        self, chat_name: str, count: int = 20
    ) -> list[dict[str, Any]]:
        return self.get_chat_tail(chat_name, count=count)

    def cleanup(self) -> None:
        with self._lock:
            self._wx = None
            self._current_chat = None
        logger.info("WeChat adapter cleaned up")

    def _switch_chat_unlocked(self, chat_name: str) -> None:
        try:
            self._wx.ChatWith(chat_name, exact=True)
            time.sleep(0.25)
            actual = self._chat_name()
        except Exception as exc:
            raise WeChatSwitchError(f"Failed to switch to {chat_name}: {exc}") from exc
        if actual != chat_name:
            raise WeChatSwitchError(
                f"Chat mismatch after switch: expected {chat_name!r}, got {actual!r}"
            )
        self._current_chat = actual

    def _require_initialized(self) -> None:
        if self._wx is None:
            raise WeChatNotAvailableError("WeChat not initialized")

    def _chat_name(self) -> str | None:
        info = self._wx.ChatInfo()
        return info.get("chat_name") if isinstance(info, dict) else None

    @staticmethod
    def _normalize_message(message: Any) -> dict[str, Any]:
        sender = str(getattr(message, "sender", "") or "")
        attr = str(getattr(message, "attr", "") or "")
        return {
            "id": str(getattr(message, "id", "") or ""),
            "sender": sender,
            "content": str(getattr(message, "content", "") or ""),
            "type": str(getattr(message, "type", "") or ""),
            "attr": attr,
            "direction": "sent" if attr == "self" or sender == "self" else "received",
            "time": None,
        }
