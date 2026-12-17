"""Backend regression tests for the downloaded-file Open folder action."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.task import TaskStatus
from ui.api import Api
from ui.common import DownloadRequest, TaskSnapshot


class _ManagerStub:
    def __init__(self, snapshots):
        self._snapshots = snapshots

    def get(self, task_id):
        return self._snapshots.get(task_id)


class OpenFolderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="n13-open-folder-"))
        self.default_dir = self.root / "Default Downloads"
        self.actual_dir = self.root / "Custom Destination" / "子文件夹 with spaces"
        self.default_dir.mkdir(parents=True)
        self.actual_dir.mkdir(parents=True)
        self.actual_file = self.actual_dir / "报告 final (1).pdf"
        self.actual_file.write_bytes(b"downloaded bytes")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _api(self, snapshots):
        api = object.__new__(Api)
        api._manager = _ManagerStub(snapshots)
        return api

    def _snapshot(self, task_id, directory, filename, resolved_path=""):
        return TaskSnapshot(
            id=task_id,
            request=DownloadRequest(
                url="https://example.test/report.pdf",
                directory=str(directory),
                label=filename,
            ),
            state=TaskStatus.COMPLETED,
            filename=filename,
            resolved_path=resolved_path,
        )

    def test_reveals_resolved_file_instead_of_stale_request_directory(self):
        snap = self._snapshot(
            "task-1", self.default_dir, self.actual_file.name,
            str(self.actual_file),
        )
        api = self._api({"task-1": snap})
        with patch("ui.api.subprocess.Popen") as popen:
            api.open_folder("task-1")
        popen.assert_called_once()
        args = popen.call_args.args[0]
        self.assertEqual(args[0], "explorer")
        self.assertEqual(args[1], f"/select,{self.actual_file}")
        self.assertNotIn(str(self.default_dir), " ".join(args))

    def test_legacy_record_without_resolved_path_uses_custom_destination(self):
        file_path = self.actual_dir / "legacy файл (2).bin"
        file_path.write_bytes(b"legacy")
        snap = self._snapshot("task-legacy", self.actual_dir, file_path.name)
        api = self._api({"task-legacy": snap})
        with patch("ui.api.subprocess.Popen") as popen:
            api.open_folder("task-legacy")
        popen.assert_called_once_with(
            ["explorer", f"/select,{file_path}"]
        )

    def test_missing_file_opens_actual_containing_folder(self):
        missing = self.actual_dir / "already moved.pdf"
        snap = self._snapshot(
            "task-missing-file", self.default_dir, missing.name, str(missing),
        )
        api = self._api({"task-missing-file": snap})
        with patch("ui.api.subprocess.Popen") as popen:
            api.open_folder("task-missing-file")
        popen.assert_called_once_with(["explorer", str(self.actual_dir)])

    def test_missing_directory_unknown_id_and_launch_failure_are_silent(self):
        missing_dir_file = self.root / "removed" / "file.bin"
        missing = self._snapshot(
            "task-missing-dir", self.default_dir, "file.bin",
            str(missing_dir_file),
        )
        present = self._snapshot(
            "task-launch-fail", self.default_dir, self.actual_file.name,
            str(self.actual_file),
        )
        api = self._api({
            "task-missing-dir": missing,
            "task-launch-fail": present,
        })
        with patch("ui.api.subprocess.Popen") as popen:
            api.open_folder("task-missing-dir")
            api.open_folder("unknown-task")
            popen.assert_not_called()
            popen.side_effect = OSError("Explorer unavailable")
            api.open_folder("task-launch-fail")

    def test_task_snapshot_exposes_engine_resolved_path(self):
        from ui.common import TaskManager

        class PathRunner:
            last_error = ""

            def analyze(self, task_id, request, control):
                return SimpleNamespace(
                    ok=True, total_size=3, supports_range=True,
                    filename="report.pdf", content_type="application/pdf",
                    server="test", etag="", last_modified="",
                )

            def download(
                self, task_id, request, analysis, progress, control,
                status_callback=None, path_callback=None, smart_callback=None,
            ):
                status_callback("DOWNLOADING")
                path_callback(str(self.actual))
                progress(3, 3)
                return True

        runner = PathRunner()
        runner.actual = self.actual_file
        manager = TaskManager(runner, self.root, max_concurrent=1)
        self.addCleanup(manager.close)
        task_id = manager.add(
            DownloadRequest(
                url="https://example.test/report.pdf",
                directory=str(self.default_dir),
                label="report.pdf",
            ),
            autostart=True,
        )
        import time

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = manager.get(task_id)
            if snap and snap.state == TaskStatus.COMPLETED:
                break
            time.sleep(0.01)
        self.assertEqual(snap.state, TaskStatus.COMPLETED)
        self.assertEqual(snap.resolved_path, str(self.actual_file))


if __name__ == "__main__":
    unittest.main()
