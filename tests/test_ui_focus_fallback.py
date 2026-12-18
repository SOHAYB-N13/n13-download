"""Regression tests for approval-free Chrome foreground handoff."""

from __future__ import annotations

import sys
import types
from unittest import mock

from browser.windows_ui import focus_window


def test_focus_window_continues_after_windows_foreground_lock_error():
    """A pywintypes error from SetForegroundWindow must not skip fallbacks."""
    state = {"foreground": 100, "set_calls": 0, "attached": [], "keys": []}

    def set_foreground(hwnd):
        state["set_calls"] += 1
        if state["set_calls"] == 1:
            # win32gui.SetForegroundWindow raises pywintypes.error when denied.
            raise RuntimeError("foreground lock denied")
        state["foreground"] = hwnd

    win32gui = types.SimpleNamespace(
        SW_RESTORE=9,
        ShowWindow=lambda hwnd, command: True,
        GetForegroundWindow=lambda: state["foreground"],
        SetForegroundWindow=set_foreground,
        BringWindowToTop=lambda hwnd: None,
    )
    win32api = types.SimpleNamespace(
        GetCurrentThreadId=lambda: 1,
        keybd_event=lambda key, scan, flags, extra: state["keys"].append((key, flags)),
    )
    win32con = types.SimpleNamespace(
        SW_RESTORE=9, VK_MENU=18, KEYEVENTF_KEYUP=2
    )
    win32process = types.SimpleNamespace(
        GetWindowThreadProcessId=lambda hwnd: (200, 0),
        AttachThreadInput=lambda a, b, attach: state["attached"].append((a, b, attach)),
    )
    fakes = {
        "win32gui": win32gui,
        "win32api": win32api,
        "win32con": win32con,
        "win32process": win32process,
    }
    with mock.patch.dict(sys.modules, fakes):
        assert focus_window(555) is True

    assert state["foreground"] == 555
    assert state["set_calls"] == 2
    assert state["keys"] == [(18, 0), (18, 2)]
    assert state["attached"] == [(1, 200, True), (1, 200, False)]
