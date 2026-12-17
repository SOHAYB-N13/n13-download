#!/usr/bin/env python3
"""Frozen GUI entry point for N13 Download Manager.

This script is the PyInstaller entry target. It:
- redirects stdout/stderr to a log file when running without a console
- defaults to the graphical interface
- handles dldm:// / http(s) URL invocations by forwarding to a running instance
  or, if this is the first instance, launching the GUI and then forwarding the
  URL to the freshly-started live server
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if not getattr(sys, "frozen", False):
    # Running from source: make project root importable.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


def _ensure_stdio() -> None:
    """Provide usable stdout/stderr in a Windows GUI (no-console) process."""
    # Native-messaging mode talks to Chrome over the inherited stdio pipes.
    # Nothing may be redirected or written there.
    if "--native-host" in sys.argv:
        return
    try:
        from core.paths import logs_dir

        log_dir = logs_dir()
    except Exception:
        log_dir = Path.home() / "AppData" / "Local" / "N13" / "logs"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            log_dir = Path(tempfile.gettempdir())  # type: ignore[name-defined]

    if sys.stdout is None:
        try:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
        except Exception:
            pass
    if sys.stderr is None:
        try:
            err_path = log_dir / "n13_error.log"
            sys.stderr = open(err_path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
            sys.stderr.write(
                f"\n--- N13 started {datetime.now().isoformat()} pid={os.getpid()} ---\n"
            )
            sys.stderr.flush()
        except Exception:
            pass


def _ensure_windows_env() -> None:
    """Restore standard Windows shell folders a minimal launcher may omit.

    N13 can be started by Windows ShellExecute (the ``dldm://`` handler), the
    Chrome native-messaging host, Task Scheduler or another process with a
    stripped environment.  Third-party libraries imported on the GUI path read
    these variables at import time; a missing ``APPDATA`` used to abort startup
    silently (no window, nothing but a traceback in the error log).
    """
    if sys.platform != "win32":
        return
    if os.environ.get("APPDATA"):
        return
    profile = os.environ.get("USERPROFILE")
    if not profile:
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Volatile Environment") as key:
                profile = winreg.QueryValueEx(key, "USERPROFILE")[0]
        except Exception:
            profile = None
    if not profile:
        return
    os.environ["APPDATA"] = os.path.join(profile, "AppData", "Roaming")
    os.environ.setdefault("LOCALAPPDATA", os.path.join(profile, "AppData", "Local"))


_ensure_windows_env()
_ensure_stdio()


def _is_url_arg(arg: str) -> bool:
    return arg.startswith(("http://", "https://", "dldm://", "dldm:"))


def _decode_protocol_url(arg: str) -> str:
    """Strip the ``dldm://`` scheme and percent-decode the payload.

    The installer registers ``N13.exe "%1"``, so N13 receives the RAW protocol
    URL (e.g. ``dldm://https%3A%2F%2Fexample.com%2Ffile.zip``).  Decode it to
    the real target URL; plain http(s) invocations are returned untouched.
    """
    import urllib.parse

    if arg.startswith("dldm://"):
        encoded = arg[len("dldm://"):]
    elif arg.startswith("dldm:"):
        encoded = arg[len("dldm:"):]
    else:
        return arg

    encoded = encoded.rstrip("/")
    prev = encoded
    # Decode repeatedly to handle double-encoding from the shell/browser chain.
    for _ in range(5):
        decoded = urllib.parse.unquote(prev)
        if decoded == prev:
            break
        prev = decoded
    return prev.strip()


def _extract_protocol_url(args: list) -> str | None:
    """Return the URL carried by a protocol/browser invocation, else None.

    Handles both registration forms:
    * ``N13.exe dldm://<encoded>``            (installer registration)
    * ``N13.exe ...\\dldm_handler.py dldm://<encoded>``  (``--register`` form)
    """
    if len(args) == 1 and _is_url_arg(args[0]):
        return args[0]
    if len(args) >= 2 and _is_url_arg(args[-1]):
        if args[0].endswith(("dldm_handler.py", "dldm_handler")):
            return args[-1]
    return None


def _store_startup_url(url: str) -> None:
    """Park a cold-start URL for the GUI to consume once it is ready."""
    try:
        from core.startup import store

        store(url)
    except Exception as exc:
        if sys.stderr:
            sys.stderr.write(f"[n13_entry] failed to store startup URL: {exc}\n")
            sys.stderr.flush()


def _forward_when_ready(port: int, token: str, url: str, timeout: float = 30.0) -> bool:
    """Forward *url* to the running instance once its live server is ready.

    N13 may still be starting when a second dldm:// request arrives.  Retry with
    a bounded, readiness-aware loop instead of a short fixed sleep so the URL is
    never silently dropped while the first instance boots.
    """
    try:
        from core.single_instance import forward_url
    except Exception:
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if forward_url(port, token, url):
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def _handle_url(url: str) -> int:
    """Single-instance aware URL handler for dldm:// / browser invocations."""
    if sys.stderr:
        sys.stderr.write(f"[n13_entry][1] Protocol request received: {url}\n")
        sys.stderr.flush()
    url = _decode_protocol_url(url)
    if sys.stderr:
        sys.stderr.write(f"[n13_entry][2] Parsed URL: {url}\n")
        sys.stderr.flush()
    try:
        from config.loader import load_config
        from core.paths import config_dir
        from core.single_instance import (
            acquire_single_instance,
            release_single_instance,
        )
    except Exception as exc:
        if sys.stderr:
            sys.stderr.write(f"[n13_entry] failed to import single-instance: {exc}\n")
            sys.stderr.flush()
        return 1

    config = load_config()

    # "dldm://launch" is the popup's "Open N13" signal: open the app, no download.
    if url == "launch":
        if not acquire_single_instance(config_dir()):
            return 0  # already running; nothing to do
        release_single_instance()
        sys.argv = [sys.argv[0], "--gui"]
        from d import main as d_main
        return d_main()

    if not acquire_single_instance(config_dir()):
        # A running instance exists: hand the URL to its live server and exit.
        if sys.stderr:
            sys.stderr.write("[n13_entry][3] Existing instance detected; forwarding URL\n")
            sys.stderr.flush()
        _forward_when_ready(config.live_server_port, config.live_server_token, url)
        return 0

    # First instance (cold start): park the URL in the startup pipeline, release
    # the lock so the GUI process can own it, then start the GUI.  The GUI drains
    # the pending URL once the application is fully ready -- it is never POSTed
    # to a server that is not ready yet, so it can never be lost.
    if sys.stderr:
        sys.stderr.write("[n13_entry][3] No existing instance; cold start\n")
        sys.stderr.flush()
    _store_startup_url(url)
    release_single_instance()

    sys.argv = [sys.argv[0], "--gui"]
    from d import main as d_main

    return d_main()


def _configure_logging() -> None:
    """Wire the ``n13`` logger to the per-user log file (INFO level)."""
    try:
        from core.paths import logs_dir
        from ui.common import setup_logging

        setup_logging(logs_dir() / "n13.log")
    except Exception:
        pass


def _self_heal_protocol_registration() -> None:
    """Re-assert the per-user ``dldm://`` registration on every launch.

    This is what repairs EXISTING installations: an older N13 build registered
    a developer command shape (``N13.exe <...>\\_internal\\browser\\
    dldm_handler.py "%1"``), which survives until something rewrites it.  The
    registration is derived from *this* process's own executable path, so it is
    correct for any install directory, drive, or Windows user — and it is a
    no-op (zero registry writes) when the registration is already correct.

    Never fatal: a locked/absent registry must not stop the application.
    """
    if sys.platform != "win32":
        return
    try:
        from browser.protocol import ensure_protocol_registration

        ensure_protocol_registration()
    except Exception as exc:
        if sys.stderr:
            sys.stderr.write(f"[n13_entry] protocol self-heal skipped: {exc}\n")
            sys.stderr.flush()


def main() -> int:
    # Native-messaging mode MUST be handled before anything else: it owns
    # stdio (framed JSON to Chrome) and must emit no other output.
    if "--native-host" in sys.argv[1:]:
        from browser.native_host import main as native_host_main

        return native_host_main()

    _configure_logging()
    # Repair a stale/broken dldm:// registration before doing anything else, so
    # every existing user is fixed simply by launching (or upgrading) N13.
    _self_heal_protocol_registration()
    args = sys.argv[1:]

    # Diagnostic / automation entry: run the one-click Chrome extension
    # installer from the packaged binary itself (no GUI involved).
    if "--install-extension" in args:
        def _emit(line: str) -> None:
            if sys.stderr:
                sys.stderr.write(f"{line}\n")
                sys.stderr.flush()

        try:
            from browser.extension_installer import install_extension

            result = install_extension(emit=_emit)
        except Exception as exc:  # never hide the real exception from the log
            if sys.stderr:
                sys.stderr.write(f"[N13 Extension] FATAL: {exc!r}\n")
                sys.stderr.flush()
            return 1
        _emit(f"[N13 Extension] RESULT: ok={result.get('ok')} "
              f"dir={result.get('extension_dir', '')} id={result.get('extension_id', '')}")
        return 0 if result.get("ok") else 1

    # Default to the graphical interface when launched without arguments.
    if not args:
        sys.argv.append("--gui")
        from d import main as d_main

        return d_main()

    # A protocol/browser invocation is handled by the startup-safe URL flow.
    url = _extract_protocol_url(args)
    if url:
        return _handle_url(url)

    # Otherwise pass through to the standard CLI/TUI entry point.
    from d import main as d_main

    return d_main()


if __name__ == "__main__":
    raise SystemExit(main())
