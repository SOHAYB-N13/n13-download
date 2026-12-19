"""Focused tests for the auto-update system (core/updater.py).
Network access is emulated with local fixtures; one optional test hits the
real GitHub API and is skipped offline.
"""

import functools
import hashlib
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.version import VERSION, compare_versions, parse_version  # noqa: E402
from core import updater  # noqa: E402
from core.updater import (  # noqa: E402
    UpdateController,
    UpdateError,
    UpdateState,
    fetch_latest_release,
    is_newer,
    launch_powershell_updater,
    parse_checksum,
    sha256_file,
    verify_installer,
)


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

FAKE_INSTALLER = b"N13-fake-installer-for-tests\x00\x01\x02" * 4096
FAKE_MSI_INSTALLER = b"N13-fake-msi-package-for-tests\x00\x03\x04\x05" * 3072


def _release_json(version: str, port: int, with_checksum: bool = True,
                  installer_name: str = updater.INSTALLER_NAME,
                  with_msi: bool = False) -> dict:
    assets = [{
        "name": installer_name,
        "size": len(FAKE_INSTALLER),
        "browser_download_url": f"http://127.0.0.1:{port}/{installer_name}",
    }]
    if with_checksum:
        assets.append({
            "name": installer_name + ".sha256.txt",
            "size": 98,
            "browser_download_url": f"http://127.0.0.1:{port}/{installer_name}.sha256.txt",
        })
    if with_msi:
        msi_name = updater.MSI_INSTALLER_NAME
        assets.append({
            "name": msi_name,
            "size": len(FAKE_MSI_INSTALLER),
            "browser_download_url": f"http://127.0.0.1:{port}/{msi_name}",
        })
        if with_checksum:
            assets.append({
                "name": msi_name + ".sha256.txt",
                "size": 98,
                "browser_download_url": f"http://127.0.0.1:{port}/{msi_name}.sha256.txt",
            })
    return {
        "tag_name": f"v{version}",
        "name": f"N13 Download Manager v{version}",
        "draft": False,
        "prerelease": False,
        "published_at": "2026-08-12T00:00:00Z",
        "body": "Release notes\n- improvements",
        "html_url": f"https://example.test/releases/v{version}",
        "assets": assets,
    }


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):  # keep test output clean
        pass


@pytest.fixture()
def file_server(tmp_path):
    """Serve fake EXE + MSI installers and checksums over a loopback server."""
    (tmp_path / updater.INSTALLER_NAME).write_bytes(FAKE_INSTALLER)
    digest = hashlib.sha256(FAKE_INSTALLER).hexdigest()
    (tmp_path / (updater.INSTALLER_NAME + ".sha256.txt")).write_text(
        f"{digest}  {updater.INSTALLER_NAME}\n", encoding="ascii")
    (tmp_path / updater.MSI_INSTALLER_NAME).write_bytes(FAKE_MSI_INSTALLER)
    msi_digest = hashlib.sha256(FAKE_MSI_INSTALLER).hexdigest()
    (tmp_path / (updater.MSI_INSTALLER_NAME + ".sha256.txt")).write_text(
        f"{msi_digest}  {updater.MSI_INSTALLER_NAME}\n", encoding="ascii")
    handler = functools.partial(_QuietHandler, directory=str(tmp_path))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, tmp_path, digest
    server.shutdown()
    thread.join(timeout=5)


def _wait_state(controller: UpdateController, targets, timeout=30.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if controller.state in targets:
            break
        time.sleep(0.05)
    return controller.state


# --------------------------------------------------------------------------- #
# 1–2. Version detection + semantic comparison
# --------------------------------------------------------------------------- #

def test_current_version_detection():
    assert updater.get_current_version() == VERSION
    assert parse_version(VERSION) is not None


def test_semantic_version_comparison():
    assert compare_versions("1.0.9", "1.0.10") == -1
    assert compare_versions("1.0.10", "1.1.0") == -1
    assert compare_versions("1.9.0", "2.0.0") == -1
    assert compare_versions("2.0.0", "2.0.0") == 0
    assert compare_versions("2.0.1", "2.0.0") == 1
    assert is_newer("1.0.4", "1.0.3")
    assert not is_newer("1.0.3", "1.0.3")
    assert not is_newer("1.0.2", "1.0.3")


# --------------------------------------------------------------------------- #
# 3. Checksum parsing
# --------------------------------------------------------------------------- #

def test_parse_checksum_formats():
    digest = "a" * 64
    assert parse_checksum(f"{digest}  N13-Download-Manager-Setup.exe") == digest
    assert parse_checksum(digest) == digest
    assert parse_checksum(f"SHA256: {digest}") is None  # first token must be the hash
    assert parse_checksum("") is None
    assert parse_checksum("not-a-hash") is None


# --------------------------------------------------------------------------- #
# 4–6. Release discovery (fixtures over loopback HTTP)
# --------------------------------------------------------------------------- #

def test_fetch_latest_release_update_available(file_server, monkeypatch, tmp_path):
    server, _, _ = file_server
    release = _release_json("9.9.9", server.server_port)
    fixture = tmp_path / "latest.json"
    fixture.write_text(json.dumps(release), encoding="utf-8")
    monkeypatch.setenv("N13_UPDATE_API_URL", fixture.as_uri())

    info, err = fetch_latest_release("owner/repo")
    assert err is None
    assert info is not None
    assert info.version == "9.9.9"
    assert info.installer_url.endswith(updater.INSTALLER_NAME)
    assert info.checksum_url.endswith(".sha256.txt")
    assert is_newer(info.version, VERSION)


def test_fetch_latest_release_includes_exe_and_msi_with_exact_checksums(
        file_server, monkeypatch, tmp_path):
    server, _, _ = file_server
    release = _release_json("9.9.9", server.server_port, with_msi=True)
    fixture = tmp_path / "latest.json"
    fixture.write_text(json.dumps(release), encoding="utf-8")
    monkeypatch.setenv("N13_UPDATE_API_URL", fixture.as_uri())

    info, err = fetch_latest_release("owner/repo")
    assert err is None and info is not None
    assert info.installer_name == updater.INSTALLER_NAME
    assert info.checksum_url.endswith(updater.INSTALLER_NAME + ".sha256.txt")
    assert info.msi_installer_name == updater.MSI_INSTALLER_NAME
    assert info.msi_installer_url.endswith(updater.MSI_INSTALLER_NAME)
    assert info.msi_checksum_url.endswith(updater.MSI_INSTALLER_NAME + ".sha256.txt")
    assert info.msi_checksum_url != info.checksum_url

    exe_asset = info.installer_for_channel("exe")
    msi_asset = info.installer_for_channel("msi")
    assert exe_asset is not None and exe_asset.filename.endswith(".exe")
    assert msi_asset is not None and msi_asset.filename.endswith(".msi")
    assert msi_asset.url.endswith(updater.MSI_INSTALLER_NAME)
    assert msi_asset.checksum_url.endswith(updater.MSI_INSTALLER_NAME + ".sha256.txt")


def test_detect_install_channel_reads_msi_marker(monkeypatch):
    monkeypatch.setattr(updater, "_read_install_channel_marker", lambda: "MSI")
    assert updater.detect_install_channel() == "msi"
    monkeypatch.setattr(updater, "_read_install_channel_marker", lambda: "msi")
    assert updater.detect_install_channel() == "msi"
    monkeypatch.setattr(updater, "_read_install_channel_marker", lambda: "EXE")
    assert updater.detect_install_channel() == "exe"
    monkeypatch.setattr(updater, "_read_install_channel_marker", lambda: "")
    assert updater.detect_install_channel() == "exe"
    monkeypatch.setattr(updater, "_read_install_channel_marker", lambda: None)
    assert updater.detect_install_channel() == "exe"


def test_fetch_latest_release_no_update(file_server, monkeypatch, tmp_path):
    server, _, _ = file_server
    fixture = tmp_path / "latest.json"
    fixture.write_text(json.dumps(_release_json("0.0.1", server.server_port)), encoding="utf-8")
    monkeypatch.setenv("N13_UPDATE_API_URL", fixture.as_uri())

    info, err = fetch_latest_release("owner/repo")
    assert err is None
    assert info is not None
    assert not is_newer(info.version, VERSION)


def test_fetch_latest_release_ignores_prerelease(monkeypatch, tmp_path):
    data = _release_json("9.9.9", 1)
    data["prerelease"] = True
    fixture = tmp_path / "latest.json"
    fixture.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setenv("N13_UPDATE_API_URL", fixture.as_uri())
    info, err = fetch_latest_release("owner/repo")
    assert info is None and err == UpdateError.NO_RELEASE


def test_fetch_latest_release_network_failure(monkeypatch):
    # Port 1 is closed locally — connection must fail fast and cleanly.
    monkeypatch.setenv("N13_UPDATE_API_URL", "http://127.0.0.1:1/releases/latest")
    info, err = fetch_latest_release("owner/repo")
    assert info is None
    assert err == UpdateError.NETWORK


# --------------------------------------------------------------------------- #
# 7–10. Download, progress, cancel, verification
# --------------------------------------------------------------------------- #

def _controller_to_available(monkeypatch, tmp_path, port, version="9.9.9",
                             with_checksum=True, with_msi=False, channel="exe"):
    fixture = tmp_path / "latest.json"
    fixture.write_text(
        json.dumps(_release_json(version, port, with_checksum, with_msi=with_msi)),
        encoding="utf-8",
    )
    monkeypatch.setenv("N13_UPDATE_API_URL", fixture.as_uri())
    monkeypatch.setattr(updater, "detect_install_channel", lambda: channel)
    controller = UpdateController(config=None)
    controller.check()
    assert _wait_state(controller, {UpdateState.AVAILABLE}) == UpdateState.AVAILABLE
    return controller


def test_download_progress_and_verify_success(file_server, monkeypatch, tmp_path):
    server, _, digest = file_server
    controller = _controller_to_available(monkeypatch, tmp_path, server.server_port)
    controller.download()
    state = _wait_state(controller, {UpdateState.READY_TO_INSTALL, UpdateState.FAILED})
    assert state == UpdateState.READY_TO_INSTALL
    snapshot = controller.get_state()
    assert snapshot["progress"]["percent"] == 100
    assert snapshot["progress"]["downloaded_bytes"] == len(FAKE_INSTALLER)
    path = Path(snapshot["download_path"])
    assert path.is_file()
    assert sha256_file(path) == digest
    # Staging lives under %TEMP%\N13-Updater, never in the install dir.
    assert str(tmp_path) not in str(path)
    assert updater.TEMP_ROOT_NAME in str(path)
    controller._cleanup_staging()


def test_msi_channel_downloads_msi_and_its_own_checksum(
        file_server, monkeypatch, tmp_path):
    server, _, _ = file_server
    controller = _controller_to_available(
        monkeypatch, tmp_path, server.server_port, with_msi=True, channel="msi")
    controller.download()
    state = _wait_state(controller, {UpdateState.READY_TO_INSTALL, UpdateState.FAILED})
    assert state == UpdateState.READY_TO_INSTALL
    snapshot = controller.get_state()
    assert snapshot["installer_channel"] == "msi"
    path = Path(snapshot["download_path"])
    assert path.name == updater.MSI_INSTALLER_NAME
    assert path.is_file()
    assert path.read_bytes() == FAKE_MSI_INSTALLER
    assert sha256_file(path) == hashlib.sha256(FAKE_MSI_INSTALLER).hexdigest()
    controller._cleanup_staging()


def test_exe_channel_still_downloads_exe_when_msi_asset_exists(
        file_server, monkeypatch, tmp_path):
    server, _, _ = file_server
    controller = _controller_to_available(
        monkeypatch, tmp_path, server.server_port, with_msi=True, channel="exe")
    controller.download()
    state = _wait_state(controller, {UpdateState.READY_TO_INSTALL, UpdateState.FAILED})
    assert state == UpdateState.READY_TO_INSTALL
    snapshot = controller.get_state()
    assert snapshot["installer_channel"] == "exe"
    path = Path(snapshot["download_path"])
    assert path.name == updater.INSTALLER_NAME
    assert path.read_bytes() == FAKE_INSTALLER
    controller._cleanup_staging()


def test_msi_channel_missing_msi_asset_fails_without_using_exe(
        file_server, monkeypatch, tmp_path):
    server, _, _ = file_server
    controller = _controller_to_available(
        monkeypatch, tmp_path, server.server_port, with_msi=False, channel="msi")
    controller.download()
    state = _wait_state(controller, {UpdateState.READY_TO_INSTALL, UpdateState.FAILED})
    assert state == UpdateState.FAILED
    snapshot = controller.get_state()
    assert snapshot["error"]["code"] == UpdateError.NO_INSTALLER
    assert "MSI" in snapshot["error"]["message"]
    assert snapshot["download_path"] is None
    assert controller._staging is None


def test_install_hands_msi_channel_to_updater(file_server, monkeypatch, tmp_path):
    server, _, _ = file_server
    controller = _controller_to_available(
        monkeypatch, tmp_path, server.server_port, with_msi=True, channel="msi")
    controller.download()
    assert _wait_state(controller, {UpdateState.READY_TO_INSTALL}) == UpdateState.READY_TO_INSTALL
    captured = {}

    def fake_launch(**kwargs):
        captured.update(kwargs)
        return True, None

    monkeypatch.setattr(updater, "launch_powershell_updater", fake_launch)
    ok, err = controller.install()
    assert ok and err is None
    assert captured["channel"] == "msi"
    assert Path(captured["installer_path"]).name == updater.MSI_INSTALLER_NAME
    controller._cleanup_staging()


def test_download_checksum_mismatch_rejected(file_server, monkeypatch, tmp_path):
    server, serve_dir, _ = file_server
    # Corrupt the published checksum so verification must fail.
    (serve_dir / (updater.INSTALLER_NAME + ".sha256.txt")).write_text(
        "0" * 64 + f"  {updater.INSTALLER_NAME}\n", encoding="ascii")
    controller = _controller_to_available(monkeypatch, tmp_path, server.server_port)
    controller.download()
    state = _wait_state(controller, {UpdateState.READY_TO_INSTALL, UpdateState.FAILED})
    assert state == UpdateState.FAILED
    snapshot = controller.get_state()
    assert snapshot["error"]["code"] == UpdateError.CHECKSUM_MISMATCH
    assert snapshot["download_path"] is None  # invalid installer deleted


def test_download_missing_checksum_rejected(file_server, monkeypatch, tmp_path):
    server, _, _ = file_server
    controller = _controller_to_available(
        monkeypatch, tmp_path, server.server_port, with_checksum=False)
    controller.download()
    state = _wait_state(controller, {UpdateState.READY_TO_INSTALL, UpdateState.FAILED})
    assert state == UpdateState.FAILED
    assert controller.get_state()["error"]["code"] == UpdateError.NO_CHECKSUM


def test_download_cancellation(file_server, monkeypatch, tmp_path):
    server, _, _ = file_server
    controller = _controller_to_available(monkeypatch, tmp_path, server.server_port)

    orig = updater.download_file

    def slow_download(url, dest, progress_cb=None, cancel_event=None):
        # Dribble the file out so the cancel event lands mid-download.
        with open(dest, "wb") as f:
            for i in range(0, len(FAKE_INSTALLER), 1024):
                if cancel_event is not None and cancel_event.is_set():
                    raise updater.DownloadCancelled()
                f.write(FAKE_INSTALLER[i:i + 1024])
                f.flush()
                if progress_cb:
                    progress_cb(i + 1024, len(FAKE_INSTALLER), 1.0, 1.0)
                time.sleep(0.005)
        return None

    monkeypatch.setattr(updater, "download_file", slow_download)
    controller.download()
    time.sleep(0.2)  # let the download get going
    controller.cancel_download()
    state = _wait_state(controller, {UpdateState.CANCELLED, UpdateState.FAILED}, timeout=10)
    monkeypatch.setattr(updater, "download_file", orig)
    assert state == UpdateState.CANCELLED
    snapshot = controller.get_state()
    assert snapshot["download_path"] is None


def test_verify_installer_requires_checksum(tmp_path):
    f = tmp_path / "setup.exe"
    f.write_bytes(FAKE_INSTALLER)
    assert verify_installer(f, hashlib.sha256(FAKE_INSTALLER).hexdigest())
    assert not verify_installer(f, None)
    assert not verify_installer(f, "")
    assert not verify_installer(f, "0" * 64)


# --------------------------------------------------------------------------- #
# 11. State machine guards
# --------------------------------------------------------------------------- #

def test_state_machine_rejects_invalid_transitions():
    controller = UpdateController(config=None)
    assert controller.state == UpdateState.IDLE
    controller.download()  # no release -> stays IDLE
    assert controller.state == UpdateState.IDLE
    assert not controller._transition(UpdateState.DOWNLOADING)
    assert controller.state == UpdateState.IDLE
    ok, err = controller.install()
    assert not ok and err == UpdateError.NOT_READY


# --------------------------------------------------------------------------- #
# 12. PowerShell updater — script content + standalone guard behaviour
# --------------------------------------------------------------------------- #

def test_updater_script_contains_mandatory_stages(tmp_path):
    script = tmp_path / updater.PS1_NAME
    script.write_text(updater.POWERSHELL_UPDATER, encoding="utf-8")
    text = script.read_text(encoding="utf-8")
    for token in (
        "UPDATER_START",
        "N13_EXIT",
        "USER_DATA_PRESERVE",
        "INSTALL",
        "INSTALL_VERIFY",
        "RESTART",
        "CLEANUP",
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/NOCANCEL",
        "/DIR=",
        "System.Security.Cryptography.SHA256",
        "LocalApplicationData",
        "$N13Pid",
    ):
        assert token in text, f"missing token {token!r} in update.ps1"
    # The updater must be explicitly parameterised, never hard-coded paths.
    assert "InstallDir" in text
    assert "ExpectedVersion" in text


def test_msi_updater_script_contract():
    text = updater.POWERSHELL_UPDATER
    for token in (
        "InstallerType",
        "msiexec.exe",
        '"/i"',
        '"/qn"',
        '"/norestart"',
        "INSTALLFOLDER=",
        '"/l*v"',
        "msi-install.log",
        "INSTALL_CANCELLED",
        "1602",
        "1223",
        "1603",
        "3010",
        "1641",
        "msiChannel",
        "msi-install-last.log",
        "update-error.txt",
        "Publish-MsiLog",
        'Start-Process -FilePath "msiexec.exe"',
    ):
        assert token in text, f"missing MSI updater token {token!r}"
    # Acknowledge only after checksum validation so pre-flight failures keep N13 open.
    verify_index = text.index("$actual -ne $ExpectedSha256")
    marker_index = text.index('Set-Content -LiteralPath (Join-Path $WorkDir "update.started")')
    assert marker_index > verify_index
    # The updater changes out of WorkDir before deleting it after success.
    assert "Set-Location -LiteralPath ([System.IO.Path]::GetTempPath())" in text
    assert text.index("Set-Location -LiteralPath ([System.IO.Path]::GetTempPath())") < text.index("Remove-Item -LiteralPath $WorkDir")


def test_updater_never_deletes_user_data():
    """Regression: updates must preserve %LOCALAPPDATA%\\N13.

    An older updater ran the uninstaller and then removed the whole user-data
    directory.  That silently destroyed configuration, databases, logs and
    saved links.  The script must contain no such operation.
    """
    text = updater.POWERSHELL_UPDATER
    assert "USER_DATA_DELETE" not in text
    assert "unins000" not in text
    assert "Uninstaller" not in text
    # No recursive delete of the user-data directory (or its parent).
    lowered = text.lower()
    assert "remove-item -literalpath $userdatadir" not in lowered
    assert "remove-item -literalpath $localappdata" not in lowered
    assert "remove-item -literalpath $installDir".lower() not in lowered
    # The installer is run as an in-place upgrade into the captured directory.
    assert '"/DIR=`"$InstallDir`""' in text or '/DIR=' in text


def test_launch_updater_requires_install_dir(tmp_path):
    # A source checkout has no install dir -> DEV_MODE, never UPDATER_FAILED.
    ok, err = launch_powershell_updater(
        staging=tmp_path,
        installer_path=tmp_path / "setup.exe",
        expected_checksum="",
        expected_version="1.0.4",
        app_install_dir=None,
    )
    assert not ok
    assert err == UpdateError.DEV_MODE


def test_launch_updater_requires_installed_exe(tmp_path):
    fake_dir = tmp_path / "install"
    fake_dir.mkdir()
    ok, err = launch_powershell_updater(
        staging=tmp_path,
        installer_path=tmp_path / "setup.exe",
        expected_checksum="",
        expected_version="1.0.4",
        app_install_dir=fake_dir,
    )
    assert not ok
    assert err == UpdateError.UPDATER_FAILED


def test_launch_updater_does_not_require_uninstaller(tmp_path, monkeypatch):
    """In-place upgrades need the installed EXE, not unins000.exe."""
    fake_dir = tmp_path / "install"
    fake_dir.mkdir()
    (fake_dir / "N13.exe").write_bytes(b"x")
    installer = tmp_path / "setup.exe"
    installer.write_bytes(b"x")

    captured = {}

    class _FakeProc:
        pid = 4242
        returncode = None

        def poll(self):
            return None

    def fake_popen(args, **kwargs):
        captured["args"] = args
        # The updater acknowledges by creating update.started in staging.
        (tmp_path / updater.UPDATER_START_MARKER).write_text("ok", encoding="ascii")
        return _FakeProc()

    monkeypatch.setattr(updater.subprocess, "Popen", fake_popen)
    ok, err = launch_powershell_updater(
        staging=tmp_path,
        installer_path=installer,
        expected_checksum="a" * 64,
        expected_version="1.0.4",
        app_install_dir=fake_dir,
    )
    assert ok and err is None
    assert "-Uninstaller" not in captured["args"]
    assert "-InstallDir" in captured["args"]
    assert str(fake_dir) in captured["args"]
    assert captured["args"][captured["args"].index("-InstallerType") + 1] == "EXE"


def test_launch_updater_passes_msi_type_and_retries_without_breakaway(
        tmp_path, monkeypatch):
    fake_dir = tmp_path / "install"
    fake_dir.mkdir()
    (fake_dir / "N13.exe").write_bytes(b"x")
    staging = tmp_path / "stage"
    staging.mkdir()
    installer = staging / updater.MSI_INSTALLER_NAME
    installer.write_bytes(b"x")
    breakaway = 0x01000000
    base = 0x04000000
    monkeypatch.setattr(updater, "_BREAKAWAY_FROM_JOB", breakaway)
    monkeypatch.setattr(updater, "_CREATE_FLAGS", base | breakaway)
    calls = []

    class _FakeProc:
        pid = 4243
        returncode = None

        def poll(self):
            return None

    def fake_popen(args, **kwargs):
        calls.append((list(args), dict(kwargs)))
        if len(calls) == 1:
            raise PermissionError(13, "Access is denied", None, 5)
        (staging / updater.UPDATER_START_MARKER).write_text("ok", encoding="ascii")
        return _FakeProc()

    monkeypatch.setattr(updater.subprocess, "Popen", fake_popen)
    ok, err = launch_powershell_updater(
        staging=staging,
        installer_path=installer,
        expected_checksum="a" * 64,
        expected_version="1.5.9",
        app_install_dir=fake_dir,
        pid=123,
        channel="msi",
    )
    assert ok and err is None
    assert len(calls) == 2
    args = calls[0][0]
    assert args[args.index("-InstallerType") + 1] == "MSI"
    assert calls[0][1]["creationflags"] == base | breakaway
    assert calls[1][1]["creationflags"] == base


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
def test_updater_script_standalone_guard(tmp_path):
    script = tmp_path / updater.PS1_NAME
    script.write_text(updater.POWERSHELL_UPDATER, encoding="utf-8")
    # A missing install dir must make the standalone script fail fast (code 11).
    r = subprocess.run(
        [
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(script),
            "-N13Pid", "0",
            "-ExePath", str(tmp_path / "missing" / "N13.exe"),
            "-InstallDir", str(tmp_path / "missing"),
            "-Installer", str(tmp_path / "setup.exe"),
            "-ExpectedVersion", "1.0.4",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 11
    log_file = tmp_path / "update.log"
    assert log_file.is_file()
    assert "PREPARE" in log_file.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 13. Live GitHub check (optional; skipped when offline)
# --------------------------------------------------------------------------- #

def test_live_github_latest_release():
    pytest.importorskip("urllib.request")
    try:
        info, err = updater.fetch_latest_release(updater.DEFAULT_REPO)
    except Exception:
        pytest.skip("GitHub unreachable")
    if info is None:
        pytest.skip(f"GitHub unreachable ({err})")
    assert parse_version(info.version) is not None
    assert info.installer_url.endswith(".exe")
