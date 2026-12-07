"""Run from the project folder with py -m unittest test_transfer_display -v."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtWidgets import QApplication

from main_window import IDMMainWindow
from segmented_downloader import SegmentedDownloadTask


class TransferDisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        with patch("main_window.Logger"):
            self.window = IDMMainWindow(Path(folder.name, "history.sqlite3"))
        self.window.clipboard_timer.stop()
        self.window.schedule_timer.stop()
        self.addCleanup(self.window.close)
        self.task = SegmentedDownloadTask("https://example.invalid/model.gguf", folder.name,
                                          "model.gguf", 4, None, self.window.logger, self.window.settings)
        self.window.add_task_to_table(self.task)
        self.task.update_status("Downloading")
        self.task.signals.progress.emit(self.task, 34, 4990, "00:07:36")

    def check_view(self, percent, speed, eta):
        table = self.window.table
        self.assertEqual(table.cellWidget(0, 3).value(), percent)
        self.assertEqual(table.item(0, 4).text(), speed)
        self.assertEqual(table.item(0, 5).text(), eta)
        details = self.window.details_windows[self.task]
        self.assertEqual(details.progress_bar.value(), percent)
        self.assertTrue(details.speed_label.text().endswith(speed))
        self.assertTrue(details.eta_label.text().endswith(eta))

    def test_stop_with_progress_already_in_gui_queue(self):
        self.window.open_details_window(self.task)
        self.check_view(34, "4.87 MB/s", "00:07:36")
        worker = threading.Thread(target=self.task.signals.progress.emit,
                                  args=(self.task, 35, 5000, "00:07:35"))
        worker.start()
        worker.join()
        self.task.stop()
        self.app.processEvents()
        self.check_view(34, "0 KB/s", "N/A")

    def test_open_after_pause_and_resume(self):
        self.task.update_status("Paused")
        self.window.open_details_window(self.task)
        self.check_view(34, "0 KB/s", "N/A")
        self.task.update_status("Downloading")
        self.task.signals.progress.emit(self.task, 36, 150, "00:03:12")
        self.check_view(36, "150.0 KB/s", "00:03:12")

    def test_complete_with_details_open(self):
        self.window.open_details_window(self.task)
        self.task.final_filepath = str(Path("model.gguf").resolve())
        Path(self.task.final_filepath).write_bytes(b"data")
        self.task.update_status("Completed")
        self.task.signals.finished.emit(self.task)
        self.task.signals.progress.emit(self.task, 90, 2000, "00:00:01")
        self.check_view(100, "0 KB/s", "00:00:00")

    def test_error_clears_rate_and_eta(self):
        self.window.open_details_window(self.task)
        with patch("main_window.QMessageBox.critical"):
            self.task.update_status("Error")
            self.task.signals.error.emit(self.task, "Transfer failed")
        self.check_view(34, "0 KB/s", "N/A")
