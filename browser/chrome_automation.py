"""Google Chrome automation for the N13 extension installer.

Each function implements one stage of the "Load unpacked" workflow:

    Stage 2  find/launch Chrome, bring the real window to the foreground
    Stage 3  open chrome://extensions/  (Ctrl+L → URL → Enter, polled)
    Stage 4  enable Developer mode (state-aware, verified via "Load unpacked")
    Stage 5  locate + activate the real "Load unpacked" button (UIA Invoke)
    Stage 6  detect the Windows folder-picker dialog
    Stage 7  enter the N13 extension path into the picker (verified)
    Stage 8  activate the real "Select Folder" button
    Stage 9  verify the N13 extension is present and enabled in Chrome

No hardcoded install paths, no blind TAB sequences, no fixed coordinates.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from browser.windows_ui import (
    ControlRef,
    desktop,
    focus_window,
    is_foreground,
    key_combo,
    poll_until,
    process_exe,
    process_of,
    search_control,
    send_keys,
    window_text,
)

log = logging.getLogger("n13")

TAG = "[N13 Extension]"

CHROME_MAIN_CLASS = "Chrome_WidgetWin_1"
CHROME_RENDER_CLASS = "Chrome_RenderWidgetHostHWND"
EXTENSIONS_PAGE = "chrome://extensions/"
PICKER_TITLE_MARKERS = ("extension directory", "select folder", "browse for folder")


class ChromeAutomationError(Exception):
    """A Chrome automation stage failed (message is user-presentable)."""


def _log(emit: Optional[Callable[[str], None]], message: str) -> None:
    line = f"{TAG} {message}"
    if emit is not None:
        try:
            emit(line)
        except Exception:
            pass
    log.info("%s %s", TAG, message)


# --------------------------------------------------------------------------- #
# Stage 2 — Chrome detection / launch                                         #
# --------------------------------------------------------------------------- #

def find_chrome_exe() -> Path:
    """Locate chrome.exe without assuming an installation directory."""
    import winreg

    # 1) Windows App Paths registry (user + machine, 64/32-bit views).
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(root, r"Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe", 0, winreg.KEY_READ | view) as key:
                    value, _ = winreg.QueryValueEx(key, None)
                    if value and Path(value).is_file():
                        return Path(value)
            except OSError:
                continue

    # 2) Well-known per-user / program-files locations (env-derived only).
    env_candidates = []
    for var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA", "ProgramW6432"):
        base = os.environ.get(var)
        if base:
            env_candidates.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
    for candidate in env_candidates:
        if candidate.is_file():
            return candidate

    # 3) PATH lookup.
    found = shutil.which("chrome")
    if found:
        return Path(found)

    raise ChromeAutomationError("Google Chrome could not be found.")


def chrome_main_windows() -> list[int]:
    """Visible Chrome main windows (class Chrome_WidgetWin_1) with a title."""
    from browser.windows_ui import find_window_handles

    wins: list[int] = []
    for hwnd in find_window_handles(CHROME_MAIN_CLASS):
        if not window_text(hwnd).strip():
            continue
        pid = process_of(hwnd)
        if pid and process_exe(pid) == "chrome.exe":
            wins.append(hwnd)
    return wins


def bring_chrome_to_front() -> int:
    """Bring the most likely user-facing Chrome window to the foreground."""
    wins = chrome_main_windows()
    if not wins:
        raise ChromeAutomationError("Google Chrome could not be found.")
    # Prefer the window with the longest title (a real page, not a shell).
    wins.sort(key=lambda h: len(window_text(h)), reverse=True)
    hwnd = wins[0]
    focus_window(hwnd)
    return hwnd


def find_extensions_window(wins: Optional[list[int]] = None) -> Optional[int]:
    """The Chrome window currently showing the Extensions page, if any.

    *wins* lets a caller reuse an already-enumerated Chrome window list instead
    of paying for a second ``EnumWindows``/process lookup pass.
    """
    for hwnd in (wins if wins is not None else chrome_main_windows()):
        if "extensions" in window_text(hwnd).lower():
            return hwnd
    return None


def _focus_verified(hwnd: int, attempts: int = 10) -> bool:
    """Bring *hwnd* to the foreground and confirm it actually is."""
    for _ in range(attempts):
        if is_foreground(hwnd):
            return True
        focus_window(hwnd)
        time.sleep(0.25)
    return is_foreground(hwnd)


def ensure_chrome_running(emit: Optional[Callable[[str], None]] = None) -> int:
    """Stage 2: attach to a running Chrome or launch it. Returns main HWND."""
    _log(emit, "Stage 2: opening Chrome...")
    existing = chrome_main_windows()
    if existing:
        # Reuse the Extensions window if one is already open (stable target).
        hwnd = find_extensions_window(existing) or existing[0]
        _focus_verified(hwnd)
        _log(emit, f"Chrome already running; reusing window (hwnd={hwnd}).")
        return hwnd

    chrome = find_chrome_exe()
    try:
        # Launch straight into the page we need.  If Chrome ignores the URL
        # (or reuses an existing process in an unexpected way), Stage 3 keeps
        # its keyboard-navigation fallback.
        subprocess.Popen([str(chrome), EXTENSIONS_PAGE], close_fds=True)
    except OSError as exc:
        raise ChromeAutomationError("Google Chrome could not be found.") from exc

    def _first_window() -> Optional[int]:
        wins = chrome_main_windows()
        return wins[0] if wins else None

    hwnd = poll_until(_first_window, timeout=25.0)
    if hwnd is None:
        raise ChromeAutomationError("Google Chrome could not be found.")
    _focus_verified(hwnd)
    _log(emit, "Chrome detected.")
    return hwnd


# --------------------------------------------------------------------------- #
# Stage 3 — chrome://extensions/                                              #
# --------------------------------------------------------------------------- #

def chrome_content_roots(hwnd: int) -> list[ControlRef]:
    """All render-widget host roots (one per tab) of the Chrome window."""
    import win32gui

    from browser.windows_ui import _uia

    children: list[int] = []

    def cb(child, _):
        children.append(child)
        return True

    win32gui.EnumChildWindows(hwnd, cb, None)
    render_hosts = [c for c in children
                    if win32gui.GetClassName(c) == CHROME_RENDER_CLASS]
    if not render_hosts:
        raise ChromeAutomationError("Could not inspect the Chrome page content.")
    return [ControlRef(_uia().ControlFromHandle(h)) for h in render_hosts]


def chrome_window_ref(hwnd: int, roots: Optional[list[ControlRef]] = None) -> ControlRef:
    """Primary UI Automation root for the web content of the Chrome window.

    Chrome exposes page content through child render-widget host windows
    (``Chrome_RenderWidgetHostHWND``), not through the main frame.  The root
    showing the Extensions page is preferred.  Chrome builds accessibility
    trees lazily, so each candidate gets a short bounded probe; if none is
    conclusive, the first root is returned and callers keep their all-roots
    fallback.
    """
    if roots is None:
        roots = chrome_content_roots(hwnd)
    if not roots:
        raise ChromeAutomationError("Could not inspect the Chrome page content.")
    # "Load unpacked" is the strongest signal that this is the Extensions tab;
    # "devMode" covers the moment before the button is exposed.
    for root in roots:
        if search_control(root, automation_id="loadUnpacked", timeout=0.35) is not None:
            return root
    for root in roots:
        if search_control(root, automation_id="devMode", timeout=0.35) is not None:
            return root
    return roots[0]


def extensions_page_ready(hwnd: int, deep: bool = True) -> bool:
    """True when the visible Extensions page has actually loaded.

    The title is the cheap, reliable signal for English UI.  When it is
    localized (or Chrome has not updated it yet), *deep* allows a short,
    deadline-bounded UIA look for the language-independent ``devMode``
    automation id before falling back to the English accessible name.
    """
    if "extensions" in window_text(hwnd).lower():
        return True
    if not deep:
        return False
    try:
        roots = chrome_content_roots(hwnd)
    except ChromeAutomationError:
        return False
    found = _search_all_roots(roots, automation_id="devMode", timeout=0.5)
    if found is not None:
        return True
    return _search_all_roots(roots, name="Developer mode", timeout=0.2) is not None


def open_extensions_page(hwnd: int, emit: Optional[Callable[[str], None]] = None) -> None:
    """Stage 3: navigate the focused Chrome window to chrome://extensions/."""
    _log(emit, "Stage 3: opening chrome://extensions/...")
    # Title-only check: navigating should not first walk the current tab's
    # accessibility tree when the title already proves the page is open.
    if extensions_page_ready(hwnd, deep=False):
        _log(emit, "Extensions page ready.")
        return
    _focus_verified(hwnd)
    key_combo("{Ctrl}l")
    send_keys(EXTENSIONS_PAGE)
    key_combo("{Enter}")

    if poll_until(lambda: extensions_page_ready(hwnd, deep=True), timeout=20.0) is None:
        raise ChromeAutomationError("Could not open Chrome Extensions page.")
    # Stage 4 searches for the controls it needs and retries while Chrome
    # builds the accessibility tree, so a second full-tree scan here is
    # redundant.  Only make sure the window is foreground for that work.
    if not is_foreground(hwnd):
        _focus_verified(hwnd)
    _log(emit, "Extensions page ready.")


# --------------------------------------------------------------------------- #
# Stage 4 — Developer mode                                                    #
# --------------------------------------------------------------------------- #

def _search_all_roots(roots: list[ControlRef], *args, **kwargs) -> Optional[ControlRef]:
    """Search every tab root; returns the first match across the window."""
    for root in roots:
        found = search_control(root, *args, **kwargs)
        if found is not None:
            return found
    return None


def find_developer_mode_switch(roots: list[ControlRef], timeout: float = 8.0) -> Optional[ControlRef]:
    """The real "Developer mode" control on the Extensions page."""
    found = _search_all_roots(
        roots, automation_id="devMode",
        type_names=("SwitchControl", "ToggleButtonControl", "ButtonControl", "CheckBoxControl", "CustomControl"),
        timeout=timeout,
    )
    if found is None:
        found = _search_all_roots(
            roots, name="Developer mode",
            type_names=("SwitchControl", "ToggleButtonControl", "ButtonControl", "CheckBoxControl", "CustomControl"),
            timeout=timeout,
        )
    return found


def load_unpacked_button(roots: list[ControlRef], timeout: float = 8.0) -> Optional[ControlRef]:
    """The real "Load unpacked" button (only exposed in Developer mode)."""
    found = _search_all_roots(
        roots, automation_id="loadUnpacked",
        type_names=("ButtonControl", "CustomControl", "HyperlinkControl"),
        timeout=timeout,
    )
    if found is None:
        found = _search_all_roots(
            roots, name="Load unpacked",
            type_names=("ButtonControl", "CustomControl", "HyperlinkControl"),
            timeout=timeout,
        )
    return found


def _activate_verified(control: ControlRef,
                       verify: Callable[[], Optional[object]],
                       failure: str,
                       timeout: float = 10.0,
                       emit: Optional[Callable[[str], None]] = None) -> None:
    """DETECT → VERIFY → ACTIVATE → VERIFY RESULT.

    Activation order (never a blind mouse click on web content):
    1. native TogglePattern / InvokePattern
    2. keyboard activation of the confirmed focused control (Enter/Space)
    """
    control.focus()
    label = control.name or repr(control.type_name)
    if control.toggle():
        _log(emit, f"Toggled {label!r}.")
        if poll_until(verify, timeout=timeout) is not None:
            return
    if control.invoke():
        _log(emit, f"Invoked {label!r}.")
        if poll_until(verify, timeout=timeout) is not None:
            return
    if control.activate_keyboard("{Enter}"):
        _log(emit, f"Activated {label!r} via Enter.")
        if poll_until(verify, timeout=timeout) is not None:
            return
    if control.activate_keyboard("{Space}"):
        _log(emit, f"Activated {label!r} via Space.")
        if poll_until(verify, timeout=timeout) is not None:
            return
    raise ChromeAutomationError(failure)


def _page_roots_with_focus(hwnd: int, predicate: Callable[[list[ControlRef]], Optional[ControlRef]],
                           emit: Optional[Callable[[str], None]] = None,
                           attempts: int = 3,
                           root: Optional[ControlRef] = None) -> Optional[ControlRef]:
    """Search the window's tab roots, re-focusing between attempts.

    Chrome exposes a page's accessibility tree only while its window is in
    the foreground; the window may also be busy building the tree after a
    navigation, so a failed search triggers focus + retry instead of failing.

    When *root* is supplied it is tried first, but a stale/incorrect cached
    root never prevents the normal all-roots fallback on the next attempt.
    """
    for attempt in range(attempts):
        try:
            if root is not None and attempt == 0:
                roots = [root]
            else:
                roots = chrome_content_roots(hwnd)
        except ChromeAutomationError:
            roots = []
        found = predicate(roots) if roots else None
        if found is not None:
            return found
        if attempt < attempts - 1:
            _focus_verified(hwnd)
            time.sleep(0.3)
    return None


def developer_mode_preference() -> Optional[bool]:
    """Read Chrome's own Developer mode flag, if it is available.

    Chrome stores this as ``extensions.ui.developer_mode`` in Secure
    Preferences.  The value is only a fast path: the caller must still verify
    that "Load unpacked" is exposed before trusting it.
    """
    for pref_file in _preferences_files():
        if pref_file.name.lower() != "secure preferences":
            continue
        try:
            data = json.loads(pref_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        value = ((data.get("extensions") or {}).get("ui") or {}).get("developer_mode")
        if isinstance(value, bool):
            return value
    return None


def ensure_developer_mode(hwnd: int, emit: Optional[Callable[[str], None]] = None,
                          root: Optional[ControlRef] = None) -> Optional[ControlRef]:
    """Stage 4: Developer mode ON (state-aware, verified by "Load unpacked").

    Returns the confirmed "Load unpacked" control so Stage 5 can reuse it.
    """
    _log(emit, "Stage 4: checking Developer Mode...")

    # Fast path: Chrome's persisted flag saves a full switch search when the
    # user already enabled Developer mode.  The page still has to prove it by
    # exposing "Load unpacked"; otherwise we fall through to the UI path.
    if developer_mode_preference() is True:
        button = _page_roots_with_focus(
            hwnd, lambda roots: load_unpacked_button(roots, timeout=3.0),
            emit=None, attempts=1, root=root)
        if button is not None:
            _log(emit, "Developer Mode already enabled (Chrome preference).")
            _log(emit, "Developer Mode is ON (Load unpacked exposed).")
            return button
        _log(emit, "Developer Mode preference not confirmed by the page; checking the UI...")

    button: Optional[ControlRef] = None
    dev = _page_roots_with_focus(
        hwnd, lambda roots: find_developer_mode_switch(roots, timeout=6.0), emit,
        root=root)
    if dev is not None:
        state = dev.toggled_on()
        if state is True:
            _log(emit, "Developer Mode already enabled.")
        else:
            _log(emit, "Enabling Developer Mode...")

            def _dev_on() -> Optional[bool]:
                found = _page_roots_with_focus(
                    hwnd, lambda roots: load_unpacked_button(roots, timeout=0.5), emit=None,
                    attempts=1, root=root)
                return True if found is not None else None

            try:
                _activate_verified(dev, _dev_on, "Could not enable Developer Mode.", emit=emit)
            except ChromeAutomationError:
                # Before failing, give Chrome a moment to rebuild the page tree.
                if _page_roots_with_focus(
                        hwnd, lambda roots: load_unpacked_button(roots, timeout=5.0),
                        emit=None, attempts=1, root=root) is None:
                    raise
    else:
        # Control not exposed: rely on the Load unpacked signal.
        button = _page_roots_with_focus(
            hwnd, lambda roots: load_unpacked_button(roots, timeout=5.0),
            emit=None, root=root)
        if button is None:
            raise ChromeAutomationError("Could not enable Developer Mode.")
        _log(emit, "Developer Mode already enabled.")

    if button is None:
        button = _page_roots_with_focus(
            hwnd, lambda roots: load_unpacked_button(roots, timeout=10.0),
            emit=None, root=root)
    if button is None:
        raise ChromeAutomationError("Could not enable Developer Mode.")
    _log(emit, "Developer Mode is ON (Load unpacked exposed).")
    return button


# --------------------------------------------------------------------------- #
# Stage 5 — Load unpacked                                                     #
# --------------------------------------------------------------------------- #

def _load_unpacked_button_valid(button: Optional[ControlRef]) -> bool:
    """Whether *button* still refers to a visible Load unpacked control."""
    if button is None:
        return False
    try:
        if not button.visible:
            return False
        name = (button.name or "").lower()
        automation_id = (button.automation_id or "").lower()
        return automation_id == "loadunpacked" or "load unpacked" in name
    except Exception:
        return False


def click_load_unpacked(hwnd: int, emit: Optional[Callable[[str], None]] = None,
                        button: Optional[ControlRef] = None,
                        root: Optional[ControlRef] = None) -> Optional[ControlRef]:
    """Stage 5: find the real "Load unpacked" button and activate it.

    DETECT → VERIFY → ACTIVATE → VERIFY RESULT (folder picker appears).
    *button* may be the control already confirmed by Stage 4; it is validated
    before use and otherwise found again through the normal search.
    """
    _log(emit, "Stage 5: locating Load unpacked...")
    if not _load_unpacked_button_valid(button):
        button = _page_roots_with_focus(
            hwnd, lambda roots: load_unpacked_button(roots), emit, root=root)
    if not _load_unpacked_button_valid(button):
        raise ChromeAutomationError("Could not find Load unpacked.")
    _log(emit, "Load unpacked found.")

    picker_seen: list[ControlRef] = []

    def _picker_open() -> Optional[bool]:
        try:
            dialog = detect_folder_picker(timeout=0.5, fast=True)
            if dialog is not None:
                picker_seen.append(dialog)
                return True
        except ChromeAutomationError:
            pass
        return None

    _activate_verified(button, _picker_open, "Could not activate Load unpacked.", emit=emit)
    _log(emit, "Load unpacked activated.")
    return picker_seen[0] if picker_seen else None


# --------------------------------------------------------------------------- #
# Stage 6 — folder picker detection                                           #
# --------------------------------------------------------------------------- #

def _win32_picker_hwnd() -> Optional[int]:
    """Fast Win32 scan for Chrome's standard folder-picker dialog.

    Chrome uses a classic ``#32770`` dialog.  Reading the class/title through
    Win32 costs well under a millisecond, while a deep UIA desktop walk costs
    seconds.  Prefer a dialog with the known title or a Chrome owner, but keep
    the class match as the language-independent fallback.
    """
    import win32con
    import win32gui

    candidates: list[tuple[int, int]] = []

    def cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if win32gui.GetClassName(hwnd) != "#32770":
                return True
            title = (win32gui.GetWindowText(hwnd) or "").lower()
            owner = win32gui.GetWindow(hwnd, win32con.GW_OWNER)
            pid = process_of(owner or hwnd)
            exe = process_exe(pid) if pid else ""
            score = 1  # classic file-dialog class; keep the old broad match
            if any(marker in title for marker in PICKER_TITLE_MARKERS):
                score += 4
            if exe == "chrome.exe":
                score += 2
            if owner:
                score += 1
            candidates.append((score, hwnd))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _picker_from_hwnd(hwnd: int) -> Optional[ControlRef]:
    """Wrap an already-identified Win32 picker handle in a UIA reference."""
    try:
        from browser.windows_ui import _uia

        return ControlRef(_uia().ControlFromHandle(hwnd))
    except Exception:
        return None


def _picker_control_valid(picker: Optional[ControlRef]) -> bool:
    """Whether a cached picker reference still points at a visible dialog."""
    if picker is None:
        return False
    try:
        hwnd = picker.hwnd()
        if not hwnd:
            return False
        import win32gui

        if not (win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd)):
            return False
        title = (win32gui.GetWindowText(hwnd) or "").lower()
        return (win32gui.GetClassName(hwnd) == "#32770"
                or any(marker in title for marker in PICKER_TITLE_MARKERS))
    except Exception:
        return False


def detect_folder_picker(emit: Optional[Callable[[str], None]] = None,
                         timeout: float = 15.0,
                         fast: bool = False,
                         existing: Optional[ControlRef] = None) -> ControlRef:
    """Stage 6: detect Chrome's Windows folder-picker dialog.

    Strategy order:
    1. Fast Win32 top-level scan for the classic ``#32770`` dialog.
    2. UIA top-level title scan / deep class search (compatibility fallback).
    3. pywinauto desktop enumeration (fallback for exotic UIA states; skipped
       in ``fast`` mode used for quick result checks).
    4. Walk up from the focused control to its owning window.
    """
    if not fast:
        _log(emit, "Stage 6: waiting for the folder picker...")

    if existing is not None and _picker_control_valid(existing):
        if not fast:
            _log(emit, "Folder picker detected.")
        return existing

    def _class_search(timeout: float = 0.4) -> Optional[ControlRef]:
        """Deep search for the classic file-dialog window (class #32770).

        Chrome's picker is an *owned* dialog: in some process types it is
        nested under the Chrome window instead of the desktop root, so a
        top-level-only scan misses it.  The class name is unambiguous.  This
        is only a fallback after the fast Win32 scan.
        """
        return search_control(
            desktop(), class_name="#32770",
            type_names=("WindowControl", "PaneControl"),
            timeout=timeout,
        )

    def _top_level_picker() -> Optional[ControlRef]:
        """Match only TOP-LEVEL windows by title — deep panes can false-positive."""
        root = desktop()._c
        try:
            windows = root.GetChildren()
        except Exception:
            return None
        for win in windows:
            try:
                ref = ControlRef(win)
                name = ref.name.lower()
                if any(m in name for m in PICKER_TITLE_MARKERS):
                    if ref.type_name in ("WindowControl", "PaneControl"):
                        return ref
            except Exception:
                continue
        return None

    deadline = time.time() + timeout
    next_uia_check = time.time() + 0.5
    while time.time() < deadline:
        hwnd = _win32_picker_hwnd()
        if hwnd is not None:
            picker = _picker_from_hwnd(hwnd)
            if picker is not None:
                if not fast:
                    _log(emit, "Folder picker detected.")
                return picker
        if not fast and time.time() >= next_uia_check:
            # A nested/owned dialog can be invisible to EnumWindows.  Probe the
            # UIA fallbacks periodically while keeping the fast path primary.
            picker = _top_level_picker()
            if picker is None:
                picker = _class_search(timeout=0.3)
            if picker is not None:
                _log(emit, "Folder picker detected.")
                return picker
            next_uia_check = time.time() + 1.0
        time.sleep(0.05)

    picker: Optional[ControlRef] = None
    if not fast:
        # Compatibility fallbacks.  These are deliberately after the Win32
        # path so normal installs never pay for a desktop UIA walk.
        picker = _top_level_picker()
        if picker is None:
            picker = _class_search(timeout=0.4)
    else:
        # Keep the nested-dialog fallback even for fast result checks, but
        # give it a very short deadline.
        picker = _class_search(timeout=0.15)
    if picker is not None:
        if not fast:
            _log(emit, "Folder picker detected.")
        return picker
    if not fast:
        try:
            import warnings

            warnings.filterwarnings("ignore", message="Revert to STA COM threading mode")
            from pywinauto import Desktop

            fallback_deadline = time.time() + 1.0
            while time.time() < fallback_deadline and picker is None:
                for win in Desktop(backend="uia").windows():
                    title = (win.window_text() or "").lower()
                    if any(m in title for m in PICKER_TITLE_MARKERS):
                        picker = ControlRef(win)
                        break
                if picker is None:
                    time.sleep(0.1)
        except Exception:
            picker = None
    if picker is None and not fast:
        # Fallback: walk up from the focused element — but only accept a
        # result that looks like a real folder-picker dialog.
        from browser.windows_ui import window_containing_focus

        def _focused_dialog() -> Optional[ControlRef]:
            candidate = window_containing_focus()
            if candidate is None:
                return None
            name = candidate.name.lower()
            if candidate.class_name == "#32770" or any(m in name for m in PICKER_TITLE_MARKERS):
                return candidate
            return None

        picker = poll_until(_focused_dialog, timeout=1.0)
    if picker is None:
        raise ChromeAutomationError("Could not detect Chrome folder picker.")
    if not fast:
        _log(emit, "Folder picker detected.")
    return picker


# --------------------------------------------------------------------------- #
# Stage 7 — enter the extension path                                          #
# --------------------------------------------------------------------------- #

def _control_alive(control: Optional[ControlRef]) -> bool:
    """Best-effort check that a cached UIA control still exists."""
    if control is None:
        return False
    try:
        hwnd = control.hwnd()
        if not hwnd:
            return True
        import win32gui

        return bool(win32gui.IsWindow(hwnd))
    except Exception:
        return False


def _address_edit(dialog: ControlRef, timeout: float = 1.2) -> Optional[ControlRef]:
    """The picker's path/address edit control.

    Classic dialog: the "Folder:" edit shows the current folder NAME once
    navigation has completed (and the full typed path while navigating).
    Modern picker: the "Address" edit shows the full path.

    The candidate probes share one short deadline instead of each waiting for
    a quarter of a five-second budget; a missing modern picker must not cost
    several seconds before the keyboard fallback runs.
    """
    deadline = time.time() + timeout
    probes = (
        ("Folder:", ("EditControl",)),
        ("Folder", ("EditControl",)),
        ("Address:", ("EditControl", "ComboBoxControl", "CustomControl")),
        ("Address", ("EditControl", "ComboBoxControl", "CustomControl")),
    )
    for name, type_names in probes:
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        found = search_control(
            dialog, name=name,
            type_names=type_names,
            timeout=min(0.3, remaining),
        )
        if found is not None:
            return found
    return None


def enter_extension_path(dialog: ControlRef, ext_dir: Path,
                         emit: Optional[Callable[[str], None]] = None) -> None:
    """Stage 7: point the picker at *ext_dir* and verify acceptance.

    Verification waits for the navigation to COMPLETE (the folder edit shows
    the extension folder name); the on-disk manifest check is only a final
    fallback.  Never accepts the pre-navigation full-path state.
    """
    _log(emit, "Stage 7: selecting extension directory...")
    path_text = str(ext_dir)
    dialog.focus()

    edit = _address_edit(dialog)
    if edit is not None:
        if not edit.set_value(path_text):
            edit.focus()
            key_combo("{Ctrl}a")
            send_keys(path_text)
    else:
        # Classic picker: Ctrl+L opens the address bar, then type the path.
        key_combo("{Ctrl}l")
        # Small keyboard-delivery settle; this path has no edit control whose
        # focus we can poll, and the old 200 ms was much larger than needed.
        time.sleep(0.05)
        key_combo("{Ctrl}a")
        send_keys(path_text)
    key_combo("{Enter}")

    folder = ext_dir.name

    def _navigated() -> Optional[bool]:
        nonlocal edit
        if not _control_alive(edit):
            edit = _address_edit(dialog, timeout=0.25)
        if edit is not None:
            current = edit.value().strip().replace("/", "\\")
            if current == folder or current.lower().endswith("\\" + folder.lower()):
                return True
        return None

    if poll_until(_navigated, timeout=3.0) is None:
        # Final fallback: the manifest must exist at the exact target.
        if not (ext_dir / "manifest.json").is_file():
            raise ChromeAutomationError("Could not select N13 extension directory.")
        _log(emit, "Navigation not observed; accepted via manifest check.")
    _log(emit, f"Extension directory selected: {ext_dir}")


# --------------------------------------------------------------------------- #
# Stage 8 — Select Folder                                                     #
# --------------------------------------------------------------------------- #

def click_select_folder(dialog: ControlRef, emit: Optional[Callable[[str], None]] = None) -> None:
    """Stage 8: find the real "Select Folder" button, verify, then activate.

    The dialog may still be settling after navigation, so a busy/ignored
    activation is retried (never blindly) before failing.
    """
    _log(emit, "Stage 8: locating Select Folder...")

    def _find_button() -> Optional[ControlRef]:
        button = search_control(
            dialog, name="Select Folder",
            type_names=("ButtonControl", "CustomControl"),
            timeout=6.0,
        )
        if button is None:
            # Fallback: standard file-dialog OK button (AutomationId "1").
            button = search_control(dialog, automation_id="1",
                                    type_names=("ButtonControl", "CustomControl"),
                                    timeout=3.0)
        return button

    button = _find_button()
    if button is None:
        raise ChromeAutomationError("Could not activate Select Folder.")
    if not button.visible:
        raise ChromeAutomationError("Could not activate Select Folder.")
    _log(emit, "Select Folder found.")

    # VERIFY RESULT: the picker must disappear after activation.
    def _picker_closed() -> Optional[bool]:
        return True if _picker_visible() is None else None

    for attempt in range(3):
        try:
            _activate_verified(button, _picker_closed,
                               "Could not activate Select Folder.",
                               timeout=8.0, emit=emit)
            break
        except ChromeAutomationError:
            if attempt == 2:
                raise
            _log(emit, "Select Folder did not close the picker; retrying...")
            time.sleep(0.4)
            dialog.focus()
            button = _find_button()
            if button is None or not button.visible:
                raise ChromeAutomationError("Could not activate Select Folder.")
    _log(emit, "Select Folder activated.")


def _picker_visible() -> Optional[ControlRef]:
    """Whether a folder picker dialog is currently on screen (best-effort)."""
    try:
        return detect_folder_picker(timeout=0.2, fast=True)
    except ChromeAutomationError:
        return None


# --------------------------------------------------------------------------- #
# Stage 9 — installation verification                                         #
# --------------------------------------------------------------------------- #

def _preferences_files() -> list[Path]:
    """Chrome profile Preferences / Secure Preferences files (read-only scan)."""
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data"
    if not base.is_dir():
        return []
    files: list[Path] = []
    for profile in base.iterdir():
        if not profile.is_dir():
            continue
        for name in ("Secure Preferences", "Preferences"):
            candidate = profile / name
            if candidate.is_file():
                files.append(candidate)
    return files


def extension_in_preferences(ext_dir: Path, name: str) -> Optional[dict]:
    """Scan Chrome's own profile data for the installed N13 extension.

    Returns {"extension_id":..., "state":...} or None.  This is Chrome's own
    persistent record — the UI itself is confirmed separately via UIA.
    """
    target = str(ext_dir.resolve()).lower().rstrip("\\/")
    for pref_file in _preferences_files():
        try:
            data = json.loads(pref_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        settings = (data.get("extensions") or {}).get("settings") or {}
        for ext_id, info in settings.items():
            if not isinstance(info, dict):
                continue
            path = str(info.get("path", "")).lower().rstrip("\\/")
            manifest = info.get("manifest") or {}
            if path and path == target:
                return {
                    "extension_id": ext_id,
                    "state": info.get("state"),
                    "path": info.get("path"),
                    "name": manifest.get("name", ""),
                    "disable_reasons": info.get("disable_reasons"),
                }
        # Also match by manifest name (covers a copy at another path).
        for ext_id, info in settings.items():
            if not isinstance(info, dict):
                continue
            manifest = info.get("manifest") or {}
            manifest_name = str(manifest.get("name", ""))
            if manifest_name and name.lower() in manifest_name.lower():
                return {
                    "extension_id": ext_id,
                    "state": info.get("state"),
                    "path": info.get("path"),
                    "name": manifest_name,
                    "disable_reasons": info.get("disable_reasons"),
                }
    return None


def verify_extension_installed(hwnd: int, ext_dir: Path, name: str,
                               emit: Optional[Callable[[str], None]] = None,
                               root: Optional[ControlRef] = None) -> dict:
    """Stage 9: confirm the N13 extension is present and enabled.

    Combines two independent confirmations:
    * Chrome's own Preferences record (path matches what we selected)
    * the visible chrome://extensions/ page (UIA text search)

    When *root* is supplied, the visible-page search starts with that single
    Extensions root; an all-roots search remains the fallback.
    """
    _log(emit, "Stage 9: verifying installation...")

    def _pref() -> Optional[dict]:
        return extension_in_preferences(ext_dir, name)

    record = poll_until(_pref, timeout=20.0)
    if record is None:
        raise ChromeAutomationError("Chrome did not install the N13 extension.")

    if root is not None:
        roots = [root]
    else:
        try:
            roots = chrome_content_roots(hwnd)
        except ChromeAutomationError:
            roots = []
    ui_visible = _search_all_roots(roots, name=name, timeout=8.0) is not None
    if not ui_visible and root is not None:
        # The cached root may have gone stale; retry the normal all-tabs path.
        try:
            roots = chrome_content_roots(hwnd)
        except ChromeAutomationError:
            roots = []
        ui_visible = _search_all_roots(roots, name=name, timeout=4.0) is not None
    if not ui_visible:
        # The tree may not be exposed while the window is background.
        ui_visible = _page_roots_with_focus(
            hwnd, lambda roots: _search_all_roots(roots, name=name, timeout=6.0),
            emit, attempts=2) is not None
    if not ui_visible:
        raise ChromeAutomationError("Chrome did not install the N13 extension.")

    # Unpacked extensions carry no explicit state (None == enabled by
    # default); state 0 or a non-empty disable_reasons means disabled.
    state = record.get("state")
    reasons = record.get("disable_reasons") or []
    enabled = int(state or 1) != 0 and not reasons
    _log(emit, f"Extension installed successfully (id={record['extension_id']}, enabled={enabled}).")
    return {"extension_id": record["extension_id"], "enabled": enabled, "path": record["path"]}
