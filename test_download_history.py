"""Exercise stop, application exit and resume in independent GUI processes."""
import datetime
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtWidgets import QApplication
from download_history import DownloadHistory
from main_window import IDMMainWindow


def run_session(action, folder, url, expected=""):
    os.chdir(folder)
    from unittest.mock import patch
    paths = patch("app_paths.QStandardPaths.writableLocation", return_value=folder)
    paths.start()
    app = QApplication([])
    window = IDMMainWindow(Path(folder, "downloads.sqlite3"))
    window.show()
    window.clipboard_timer.stop()
    manager = window.download_manager

    def until(condition):
        deadline = time.monotonic() + 10
        while not condition():
            if time.monotonic() >= deadline:
                raise AssertionError(f"Timed out in {action}")
            app.processEvents()
            time.sleep(0.005)

    if action in ("stop", "close-active"):
        task = manager.add_download(url, folder, "model.gguf", 1, None,
                                    on_created=window.add_task_to_table, expected_sha256=expected)
        until(lambda: task._segments and task._segments[0].downloaded >= 131072)
        if action == "stop":
            manager.stop_task(task)
            until(manager.workers_finished)
    elif action == "resume":
        task, = manager.get_all_tasks()
        assert task.expected_sha256 == expected.strip().lower()
        assert window.table.item(0, 2).text() == "Stopped"
        assert 0 < window.table.cellWidget(0, 3).value() < 100
        window.table.selectRow(0)
        window.resume_selected()
        until(lambda: task.status == "Completed")
        assert Path(task.final_filepath).name == "model.gguf"
    elif action == "delete-stopped":
        task, = manager.get_all_tasks()
        assert task.status == "Stopped" and task._part_dir.is_dir()
        manager.remove_task(task)
        assert not task._part_dir.exists()
    elif action == "delete":
        task, = manager.get_all_tasks()
        assert task.status == "Completed" and window.table.cellWidget(0, 3).value() == 100
        manager.remove_task(task)
    elif action == "empty":
        assert not manager.get_all_tasks()
    elif action == "schedule":
        later = datetime.datetime.now() + datetime.timedelta(days=1)
        manager.add_download("https://youtu.be/history-test", folder, "lecture", 2, later,
                             resolution="720p", on_created=window.add_task_to_table)
    elif action == "check-scheduled":
        task, = manager.get_all_tasks()
        assert task.status == "Scheduled" and task.schedule_time > datetime.datetime.now()
        assert task.resolution == "720p" and task._requested_name == "lecture"
    window.close()
    until(lambda: window.history.db is None)


class DownloadHistoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.data = bytes(range(256)) * 8192
        self.tag = '"v1"'
        self.ranges = []
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(case.data)))
                self.send_header("ETag", case.tag)
                self.end_headers()

            def do_GET(self):
                data = case.data
                start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers["Range"]).groups())
                case.ranges.append(start)
                if self.headers.get("If-Match") != case.tag:
                    self.send_error(412)
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("ETag", case.tag)
                self.end_headers()
                try:
                    for pos in range(start, end + 1, 65536):
                        self.wfile.write(data[pos:min(pos + 65536, end + 1)])
                        time.sleep(0.012)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/model.gguf"

    def session(self, action, digest=""):
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--session",
                                 action, str(self.folder), self.url, digest], capture_output=True,
                                text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def verify_output(self):
        saved = (self.folder / "model.gguf").read_bytes()
        self.assertEqual(hashlib.sha256(saved).digest(), hashlib.sha256(self.data).digest())
        self.assertFalse(list(self.folder.glob(".download-*")))

    def test_stopped_resume_and_delete_across_processes(self):
        self.session("stop")
        part, = self.folder.glob(".download-*/*.part_*")
        offset = part.stat().st_size
        self.assertGreater(offset, 0)
        self.session("resume")
        self.assertEqual(self.ranges, [0, offset])
        self.session("delete")
        self.session("empty")
        self.verify_output()

    def test_expected_sha256_survives_restart(self):
        digest = hashlib.sha256(self.data).hexdigest().upper()
        self.session("stop", digest)
        self.session("resume", digest)
        self.verify_output()

    def test_restore_old_history_without_hash(self):
        import json
        import sqlite3
        self.session("stop")
        db = sqlite3.connect(self.folder / "downloads.sqlite3")
        try:
            with db:
                task_id, raw = db.execute("SELECT id, record FROM downloads").fetchone()
                record = json.loads(raw)
                del record["expected_sha256"]
                db.execute("UPDATE downloads SET record=? WHERE id=?", (json.dumps(record), task_id))
        finally:
            db.close()
        self.session("resume")
        self.assertGreater(self.ranges[-1], 0)
        self.verify_output()

    def test_delete_stopped_removes_parts_and_history(self):
        self.session("stop")
        self.session("delete-stopped")
        self.session("empty")
        self.assertEqual(self.ranges, [0])
        self.assertFalse((self.folder / "model.gguf").exists())

    def test_close_active_then_replace_source_at_same_size(self):
        self.session("close-active")
        self.tag = '"v2"'
        self.data = self.data[::-1]
        self.session("resume")
        self.assertEqual(self.ranges, [0, 0])
        self.verify_output()

    def test_scheduled_video_survives_restart(self):
        self.session("schedule")
        self.session("check-scheduled")

    def test_second_instance_cannot_open_same_history(self):
        path = self.folder / "downloads.sqlite3"
        first = DownloadHistory(path)
        try:
            with self.assertRaises(OSError):
                DownloadHistory(path)
        finally:
            first.close()
        DownloadHistory(path).close()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--session"]:
        run_session(*sys.argv[2:])
    else:
        unittest.main()
