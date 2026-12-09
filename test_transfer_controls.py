import datetime
import functools
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtWidgets import QApplication, QDialog

from main_window import IDMMainWindow
from speed_limiter import SpeedLimiter
from video_downloader import VideoDownloadTask, MediaResponse


class TransferWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(temp.name)
        self.history = Path(temp.name, "history.db")
        self.window = self.new_window()

    def new_window(self):
        with patch("main_window.Logger"):
            window = IDMMainWindow(self.history)
        self.addCleanup(window.close)
        return window

    def add(self, filename):
        later = datetime.datetime.now() + datetime.timedelta(days=1)
        with patch("main_window.AddUrlDialog") as dialog:
            dialog.return_value.exec_.return_value = QDialog.Accepted
            dialog.return_value.get_info.return_value = dict(
                url="https://example.invalid/" + filename, dest_folder=os.getcwd(),
                file_name=filename, segments=4, schedule_time=later,
                expected_sha256="", resolution="Best", download_kind="file")
            self.window.add_url_dialog()
        return self.window.download_manager.tasks[-1]

    def test_new_windows_are_independent_and_controls_survive_restart(self):
        first, second = self.add("first.bin"), self.add("second.bin")
        details = self.window.details_windows[first]
        self.assertTrue(details.isVisible())
        self.assertFalse(details.isModal())
        self.assertTrue(self.window.details_windows[second].isVisible())
        self.assertEqual([details.tab_widget.tabText(i) for i in range(3)],
                         ["Download Status", "Speed Limiter", "Upon Completion"])
        details.limit.setValue(64)
        details.after_download.setCurrentIndex(details.after_download.findData("folder"))
        self.assertEqual(second.speed_limiter.kib_per_second, 0)
        self.assertEqual(second.completion_action, "none")
        details.close()
        self.assertEqual(first.status, "Scheduled")
        self.window.open_details_window(first)
        self.assertIs(self.window.details_windows[first], details)
        self.window.close()
        restored = self.new_window()
        self.assertFalse(restored.details_windows)
        restored_first = restored.download_manager.tasks[0]
        self.assertEqual(restored_first.speed_limiter.kib_per_second, 64)
        self.assertEqual(restored_first.completion_action, "folder")

    def test_hidden_window_runs_selected_action_once_on_success(self):
        task = self.add("archive.zip")
        details = self.window.details_windows[task]
        details.after_download.setCurrentIndex(details.after_download.findData("open"))
        details.close()
        task.final_filepath = str(Path("archive (1).zip").resolve())
        Path(task.final_filepath).touch()
        with patch("main_window.QDesktopServices.openUrl", return_value=True) as launch:
            task.update_status("Stopped")
            task.signals.finished.emit(task)
            launch.assert_not_called()
            task.update_status("Completed")
            task.signals.finished.emit(task)
            task.signals.finished.emit(task)
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(launch.call_args.args[0].toLocalFile(), task.final_filepath)
            task.completion_action = "open"  # Completed history saved before the action was consumed.
            self.window.close()
            restored = self.new_window()
            self.assertEqual(launch.call_count, 1)
            self.assertFalse(restored.details_windows)

    def test_exact_segment_bytes_when_total_is_unknown(self):
        task = self.add("partial.bin")
        task._segments = [SimpleNamespace(ranged=False, downloaded=715, file_size=None, is_finished=False)]
        task.update_status("Downloading")
        details = self.window.details_windows[task]
        details.refresh_parts()
        self.assertIn("715 B", details.downloaded_label.text())
        self.assertEqual(details.parts.item(0, 0).text(), "Segment 1")
        self.assertEqual(details.parts.item(0, 2).text(), "Unknown")
        self.assertEqual(details.parts.cellWidget(0, 3).maximum(), 0)
        details.after_download.setCurrentIndex(details.after_download.findData("close"))
        task.update_status("Completed")
        task.signals.finished.emit(task)
        self.assertFalse(details.isVisible())


class LimiterTests(unittest.TestCase):
    def test_wait_responds_to_limit_change_and_cancellation(self):
        limiter = SpeedLimiter()
        stopped = threading.Event()
        for disable in (False, True):
            limiter.set_limit(1)
            result = []
            stopped.clear()
            worker = threading.Thread(target=lambda: result.append(limiter.consume(1024 * 1024, stopped.is_set)))
            worker.start()
            if disable:
                limiter.set_limit(0)
            else:
                stopped.set()
            worker.join(2)
            self.assertEqual(result, [disable])

    def test_native_video_reads_share_the_task_limiter(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp, "clip.mp4")
            payload = bytes(range(256)) * 384
            source.write_bytes(payload)
            handler = functools.partial(SimpleHTTPRequestHandler, directory=temp)
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{server.server_port}/clip.mp4"
            task = VideoDownloadTask(url, temp, "saved", None, SimpleNamespace(user_agent="test"), Mock())
            task.speed_limiter.set_limit(96)
            start = time.monotonic()
            with patch.object(MediaResponse, "read", autospec=True, side_effect=MediaResponse.read) as read:
                task.run_download()
            self.assertEqual(task.status, "Completed", task.error_message)
            self.assertTrue(read.called)
            self.assertGreaterEqual(time.monotonic() - start, .73)
            self.assertEqual(Path(task.final_filepath).read_bytes(), payload)
            self.assertEqual(task.downloaded_bytes, len(payload))
            self.assertTrue(task.transfer_parts()[0][3])
