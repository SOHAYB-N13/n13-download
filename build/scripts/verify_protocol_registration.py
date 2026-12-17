#!/usr/bin/env python3
"""Verify the installed ``dldm://`` protocol registration (release checklist).

Runs on the machine where N13 is installed and proves, without touching any
hardcoded path:

1. ``HKCU\\Software\\Classes\\dldm\\shell\\open\\command`` exists and launches the
   installed ``N13.exe`` from its real installation directory;
2. the command never contains an interpreter, a console host or the internal
   ``dldm_handler.py`` developer module;
3. ``DefaultIcon`` points at the application, not an interpreter;
4. the installed executable is a GUI (no-console) binary, so invoking
   ``dldm://...`` can never flash a console window;
5. no stale machine-wide (``HKLM``) registration shadows it.

Usage::

    python build/scripts/verify_protocol_registration.py
    python build/scripts/verify_protocol_registration.py --exe "D:\\Apps\\N13\\N13.exe"
    python build/scripts/verify_protocol_registration.py --live

``--live`` additionally drives a real ``dldm://`` invocation through the Windows
shell (``ShellExecute``), asserts the application starts, asserts no console or
interpreter process appears, and asserts the URL reaches the application's own
log.  It only terminates an instance it started itself.

Exit code 0 = all checks passed.
"""

from __future__ import annotations

import argparse
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

try:
    import winreg
except ImportError:  # pragma: no cover - Windows-only tool
    print("This verification tool is Windows-only.")
    raise SystemExit(2)

PROTOCOL_KEY = r"Software\Classes\dldm"
COMMAND_KEY = PROTOCOL_KEY + r"\shell\open\command"
ICON_KEY = PROTOCOL_KEY + r"\DefaultIcon"

FORBIDDEN = (
    "dldm_handler",
    "python.exe",
    "pythonw.exe",
    "py.exe",
    "pyw.exe",
    "cmd.exe",
    "powershell",
    "pwsh.exe",
    "\\d.py",
    "n13_entry.py",
    "_internal",
)

IMAGE_SUBSYSTEM_WINDOWS_GUI = 2
IMAGE_SUBSYSTEM_WINDOWS_CUI = 3

#: Processes whose appearance around a ``dldm://`` launch means the handler
#: spawned an interpreter or a console instead of the GUI application.
CONSOLE_HOSTS = {
    "cmd.exe", "conhost.exe", "powershell.exe", "pwsh.exe",
    "python.exe", "pythonw.exe", "windowsterminal.exe",
}


def _process_names() -> set[str]:
    out = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, shell=False
    ).stdout
    names = set()
    for line in out.splitlines():
        parts = line.split('","')
        if parts and parts[0].startswith('"'):
            names.add(parts[0].strip('"'))
    return names


def _n13_pids() -> set[str]:
    out = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH", "/FI", "IMAGENAME eq N13.exe"],
        capture_output=True, text=True, shell=False,
    ).stdout
    pids = set()
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if parts and parts[0].lower() == "n13.exe" and len(parts) > 1:
            pids.add(parts[1])
    return pids


def _terminate(pids: set[str]) -> None:
    for pid in pids:
        subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True, shell=False)


def live_launch_check(url: str) -> list[str]:
    """Drive a real ``dldm://`` launch and report any problem found."""
    problems: list[str] = []
    log = Path(os.environ.get("LOCALAPPDATA", "")) / "N13" / "logs" / "n13_error.log"

    def read_log() -> str:
        try:
            return log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    before_log = read_log()
    before_names = _process_names()
    before_pids = _n13_pids()
    if before_pids:
        print(f"\n--live: N13.exe already running (pids {sorted(before_pids)}); "
              "the URL should be forwarded to it.")

    print(f"\n--live: invoking {url!r} through the shell (ShellExecute) ...")
    try:
        os.startfile(url)  # noqa: S606 - deliberate: exercise the real handler
    except OSError as exc:
        return [f"could not invoke {url!r}: {exc}"]

    seen_console: set[str] = set()
    started = False
    deadline = time.time() + 45
    while time.time() < deadline:
        names = _process_names()
        seen_console |= {n for n in names - before_names if n.lower() in CONSOLE_HOSTS}
        if _n13_pids():
            started = True
            break
        time.sleep(0.4)
    settle = time.time() + 6
    while time.time() < settle:
        names = _process_names()
        seen_console |= {n for n in names - before_names if n.lower() in CONSOLE_HOSTS}
        time.sleep(0.25)

    print(f"--live: N13.exe running after invocation: {started}")
    print(f"--live: console/interpreter processes seen: {sorted(seen_console) or 'NONE'}")
    if not started:
        problems.append("N13.exe did not start after the dldm:// invocation")
    if seen_console:
        problems.append(f"a console/interpreter process appeared: {sorted(seen_console)}")

    # Let the GUI finish initialising and drain the startup URL.
    time.sleep(6)
    new_lines = read_log()[len(before_log):]
    print("--live: new application log lines:")
    for line in new_lines.strip().splitlines():
        print("   ", line)
    if "Protocol request received" not in new_lines:
        problems.append("the application never logged the protocol request")

    if not before_pids:
        _terminate(_n13_pids() - before_pids)
    return problems


def read_value(root, path, name=""):
    try:
        with winreg.OpenKey(root, path) as key:
            value, _type = winreg.QueryValueEx(key, name)
            return str(value)
    except OSError:
        return None


def pe_subsystem(exe: Path):
    """Return (subsystem_name, value) for a PE executable, or (None, None)."""
    try:
        with exe.open("rb") as fh:
            if fh.read(2) != b"MZ":
                return None, None
            fh.seek(0x3C)
            (e_lfanew,) = struct.unpack("<I", fh.read(4))
            fh.seek(e_lfanew)
            if fh.read(4) != b"PE\0\0":
                return None, None
            fh.seek(e_lfanew + 4 + 20 + 68)
            (subsystem,) = struct.unpack("<H", fh.read(2))
    except OSError:
        return None, None
    names = {
        IMAGE_SUBSYSTEM_WINDOWS_GUI: "WINDOWS_GUI (no console)",
        IMAGE_SUBSYSTEM_WINDOWS_CUI: "WINDOWS_CUI (console)",
    }
    return names.get(subsystem, f"unknown({subsystem})"), subsystem


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--exe",
        help="Installed N13.exe to check against (default: derived from the "
             "registered command).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Also invoke dldm://test through the Windows shell and assert the "
             "application starts, no console appears, and the URL arrives.",
    )
    parser.add_argument(
        "--live-url",
        default="dldm://test",
        help="URL used by --live (default: dldm://test).",
    )
    args = parser.parse_args()

    failures: list[str] = []

    print("=" * 72)
    print("N13 Download Manager — dldm:// protocol registration verification")
    print("=" * 72)

    command = read_value(winreg.HKEY_CURRENT_USER, COMMAND_KEY)
    icon = read_value(winreg.HKEY_CURRENT_USER, ICON_KEY)
    machine = read_value(winreg.HKEY_LOCAL_MACHINE, COMMAND_KEY)

    print(f"\nHKCU command      : {command}")
    print(f"HKCU DefaultIcon  : {icon}")
    print(f"HKLM command      : {machine or '(none)'}")

    if not command:
        failures.append("no per-user dldm:// registration found (HKCU)")
    else:
        lowered = command.lower()
        for token in FORBIDDEN:
            if token in lowered:
                failures.append(f"command references {token!r} — not a production command")
        if "n13.exe" not in lowered:
            failures.append("command does not launch N13.exe")

        # Derive the executable from the registered command itself.
        exe_arg = args.exe
        if not exe_arg and command.startswith('"'):
            exe_arg = command.split('"')[1]
        if not exe_arg:
            failures.append("could not derive the executable path from the command")
        else:
            exe = Path(exe_arg)
            print(f"\nRegistered exe    : {exe}")
            print(f"Exists            : {exe.is_file()}")
            if not exe.is_file():
                failures.append(f"registered executable does not exist: {exe}")
            else:
                name, subsystem = pe_subsystem(exe)
                print(f"PE subsystem      : {name}")
                if subsystem != IMAGE_SUBSYSTEM_WINDOWS_GUI:
                    failures.append(
                        f"registered executable is not a GUI build (subsystem={subsystem}) "
                        "— a console window would appear"
                    )
                exe_dir = str(exe.parent).lower()
                if exe_dir not in lowered.replace("/", "\\"):
                    failures.append(
                        "command does not use the installation directory of the "
                        "registered executable"
                    )

    if not icon:
        failures.append("DefaultIcon is not set")
    elif "python" in icon.lower():
        failures.append("DefaultIcon points at an interpreter")

    if machine:
        lowered_machine = machine.lower()
        if "n13" in lowered_machine or "dldm_handler" in lowered_machine:
            failures.append(
                "a stale machine-wide (HKLM) dldm:// registration still exists"
            )

    if args.live:
        print("\n" + "-" * 72)
        print("LIVE LAUNCH TEST")
        print("-" * 72)
        failures.extend(live_launch_check(args.live_url))

    print("\n" + "-" * 72)
    if failures:
        print("RESULT: FAIL")
        for item in failures:
            print(f"  - {item}")
        return 1

    print("RESULT: PASS — dldm:// launches the installed GUI application, "
          "path-independently.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
