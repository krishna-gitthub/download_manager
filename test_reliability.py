"""Regression tests for persistent state, transfer identity and worker lifecycle."""
import datetime
import functools
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from download_history import DownloadHistory
from download_manager import DownloadManager
from file_metadata import validate_filename
from http_policy import retry_delay
from link_preview import inspect_link
from main import exception_hook
from settings import SettingsManager
from size_display import format_eta
from segmented_downloader import SegmentedDownloadTask

try:
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import FTPServer
except ImportError:
    FTPServer = None


def wait_for(predicate):
    deadline = time.monotonic() + 12
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for transfer state")
        time.sleep(.02)


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = SimpleNamespace(user_agent="test", max_concurrent_downloads=1)

    def test_custom_name_is_one_portable_leaf(self):
        for value in ("../escaped.bin", "a/b.bin", "C:\\report", "CON", "a:b", "name."):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "filename only"):
                validate_filename(value)
        self.assertEqual(validate_filename("100% done.zip"), "100% done.zip")

    def test_bad_history_records_are_preserved_and_legacy_rows_migrate(self):
        path = self.root / "history.db"
        history = DownloadHistory(path)
        self.addCleanup(history.close)
        manager = DownloadManager(Mock(), self.settings, history)
        valid = manager.add_download("https://example.invalid/a", str(self.root), "a", 1,
                                     datetime.datetime.now() + datetime.timedelta(days=1), download_kind="file")
        raw = json.loads(history.saved[valid.task_id])
        del raw["version"]
        history.close()
        with sqlite3.connect(path) as db:
            db.execute("UPDATE downloads SET record=?", (json.dumps(raw),))
            db.executemany("INSERT INTO downloads VALUES (?,?)", [
                (uuid4().hex, "{"), ("bad id", "{}"), (uuid4().hex, json.dumps(dict(raw, progress="x"))),
                (uuid4().hex, json.dumps(dict(raw, version=25)))])
        history = DownloadHistory(path)
        self.addCleanup(history.close)
        manager = DownloadManager(Mock(), self.settings, history)
        self.assertEqual([t.task_id for t in manager.tasks], [valid.task_id])
        manager.checkpoint()
        self.assertEqual(json.loads(history.saved[valid.task_id])["version"], 1)
        self.assertEqual(history.db.execute("SELECT count(*) FROM rejected_downloads").fetchone()[0], 4)

    def test_settings_and_log_paths_ignore_launch_directory(self):
        from logger import Logger
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        with patch("app_paths.QStandardPaths.writableLocation", return_value=str(self.root / "data")):
            first = SettingsManager()
            first.max_concurrent_downloads = 2
            first.save()
            os.chdir(self.root)
            second = SettingsManager()
            self.assertEqual(second.settings_file, first.settings_file)
            self.assertEqual(second.max_concurrent_downloads, 2)
            with patch("logger.logging.getLogger", return_value=__import__("logging").Logger("test")):
                logger = Logger()
            for handler in logger.logger.handlers:
                handler.close()
            self.assertTrue((Path(first.settings_file).parent / "idm_clone_log.txt").exists())
            self.assertFalse((self.root / "idm_clone_settings.json").exists())

    def test_console_free_hook_and_long_eta(self):
        with patch("builtins.input", side_effect=AssertionError), patch("main.logging.getLogger") as log:
            exception_hook(ValueError, ValueError("slot"), None)
        log.return_value.error.assert_called_once()
        self.assertEqual(format_eta(25 * 3600 + 9), "25:00:09")
        self.assertEqual(format_eta(10**18 * 3600), f"{10**18}:00:00")
        self.assertEqual(format_eta(float("inf")), "N/A")
        self.assertEqual(retry_delay({"Retry-After": "13"}, 0), 13)

    @unittest.skipUnless(FTPServer, "Optional FTP integration fixture requires pyftpdlib")
    def test_ftp_routes_to_segmented_transfer_and_resumes_with_hash(self):
        remote = self.root / "remote"
        remote.mkdir()
        data = bytes(range(256)) * 2048
        (remote / "file.bin").write_bytes(data)
        auth = DummyAuthorizer()
        auth.add_anonymous(str(remote))
        class Handler(FTPHandler):
            authorizer = auth
        server = FTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"timeout": .05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.close_all)
        url = f"ftp://127.0.0.1:{server.socket.getsockname()[1]}/file.bin"
        preview = inspect_link(url, "test")
        self.assertEqual((preview.kind, preview.size), ("file", len(data)))
        task = SegmentedDownloadTask(url, str(self.root), "out.bin", 4, None, Mock(), self.settings,
                                     hashlib.sha256(data).hexdigest())
        with patch("segmented_downloader.publish_file", side_effect=PermissionError):
            task.start()
        self.assertEqual(task.status, "Error")
        part = Path(task._segments[1].temp_path)
        part.write_bytes(part.read_bytes()[:123])
        self.assertEqual(task._segments[1].resume_offset(), 123)
        task.start()
        self.assertEqual(task.status, "Completed", task.error_message)
        self.assertEqual(Path(task.final_filepath).read_bytes(), data)

    def test_pausing_video_dispatches_next_job_and_remove_cleans_its_parts(self):
        data = bytes(range(256)) * 2048
        (self.root / "clip.mp4").write_bytes(data)
        server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(SimpleHTTPRequestHandler, directory=str(self.root)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        manager = DownloadManager(Mock(), self.settings)
        url = f"http://127.0.0.1:{server.server_port}/clip.mp4"
        def add_slow(task):
            task.speed_limiter.set_limit(48)
        first = manager.add_download(url, str(self.root), "first", 1, None, download_kind="video", on_created=add_slow)
        try:
            second = manager.add_download(url, str(self.root), "second", 1, None, download_kind="video")
            wait_for(lambda: first.status == "Downloading" and first.downloaded_bytes > 0)
            manager.stop_task(first, pause_only=True)
            wait_for(lambda: second.status == "Completed")
            self.assertEqual(first.status, "Paused")
            self.assertTrue(first._part_dir.is_dir())
            manager.resume_task(first)
            wait_for(lambda: first.status == "Downloading")
            manager.remove_task(first)
            wait_for(lambda: not first._part_dir.exists())
            self.assertFalse((self.root / "first.mp4").exists())
            self.assertEqual(Path(second.final_filepath).read_bytes(), data)
        finally:
            manager.stop_all_tasks()
            wait_for(manager.workers_finished)
