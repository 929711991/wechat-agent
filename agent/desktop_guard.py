"""Protect the interactive Windows desktop from WeChat UI automation."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass

import psutil
import win32gui
import win32process


@dataclass(frozen=True)
class DesktopState:
    foreground_hwnd: int
    last_input_tick: int
    idle_seconds: float
    foreground_process: str


def capture_desktop_state() -> DesktopState:
    buffer = ctypes.create_string_buffer(8)
    ctypes.c_uint32.from_buffer(buffer).value = 8
    ctypes.windll.user32.GetLastInputInfo(buffer)
    last_input_tick = ctypes.c_uint32.from_buffer(buffer, 4).value
    idle_seconds = max(
        0.0,
        (ctypes.windll.kernel32.GetTickCount64() - last_input_tick) / 1000.0,
    )

    hwnd = int(win32gui.GetForegroundWindow() or 0)
    process_name = ""
    if hwnd:
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            process_name = psutil.Process(pid).name().lower()
        except (OSError, psutil.Error):
            pass

    return DesktopState(
        foreground_hwnd=hwnd,
        last_input_tick=last_input_tick,
        idle_seconds=idle_seconds,
        foreground_process=process_name,
    )


def is_wechat_foreground(state: DesktopState | None = None) -> bool:
    state = state or capture_desktop_state()
    return state.foreground_process in {
        "weixin.exe",
        "wechat.exe",
        "wechatappex.exe",
    }


def can_automate(
    min_idle_seconds: float,
    allow_wechat_foreground: bool = False,
    allow_missing_foreground: bool = False,
    allow_active_background: bool = False,
) -> bool:
    state = capture_desktop_state()
    background_activity_allowed = (
        allow_active_background
        and bool(state.foreground_hwnd)
        and not is_wechat_foreground(state)
    )
    return (
        (bool(state.foreground_hwnd) or allow_missing_foreground)
        and (
            state.idle_seconds >= min_idle_seconds
            or background_activity_allowed
        )
        and (allow_wechat_foreground or not is_wechat_foreground(state))
    )


def restore_foreground(state: DesktopState) -> None:
    """Restore focus only when automation left WeChat in the foreground."""
    if not state.foreground_hwnd or not win32gui.IsWindow(state.foreground_hwnd):
        return

    current = capture_desktop_state()
    if current.foreground_hwnd == state.foreground_hwnd:
        return

    if current.last_input_tick != state.last_input_tick:
        return

    # Never override a window the user selected while automation was running.
    if current.foreground_hwnd and not is_wechat_foreground(current):
        return

    try:
        win32gui.SetForegroundWindow(state.foreground_hwnd)
    except Exception:
        pass
