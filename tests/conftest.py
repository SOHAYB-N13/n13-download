"""Shared test isolation for the real Windows user-data profile."""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def isolate_windows_user_data(tmp_path_factory, monkeypatch):
    """Keep every test's N13 config/DB/native-host state in its own temp dir.

    Production modules import ``config_dir``/``data_dir`` functions directly, so
    patching only ``core.paths`` symbols is not sufficient: those functions
    still read ``LOCALAPPDATA`` at call time.  Api.shutdown/save_config and the
    task store would otherwise write into the developer's real
    ``%LOCALAPPDATA%\\N13`` profile during a full-suite run.
    """
    if sys.platform == "win32":
        profile = tmp_path_factory.mktemp("n13-test-localappdata")
        monkeypatch.setenv("LOCALAPPDATA", str(profile))
    yield
