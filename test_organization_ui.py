import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtWidgets import QApplication, QDialog
from batch_jobs import QueuePolicy
from main_window import IDMMainWindow
from organization_dialogs import BatchDialog, LimitsDialog, QueueDialog
from segmented_downloader import SegmentedDownloadTask


class OrganizationWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        with patch("app_paths.QStandardPaths.writableLocation", return_value=temp.name), patch("main_window.Logger"):
            self.window = IDMMainWindow(self.root / "history.sqlite3")
        self.addCleanup(self.window.close)
        self.window.schedule_timer.stop()
        self.m = self.window.download_manager
        self.m.create_queue("Night")
        self.window.refresh_queue_filter()

    def test_batch_text_file_wildcards_filter_and_move(self):
        window = self.window
        window.queue_filter.setCurrentText("Night")
        dialog = BatchDialog(window)
        self.addCleanup(dialog.close)
        path = self.root / "links.txt"
        path.write_text("https://example.invalid/model-0000[1-4]-of-00004.gguf", encoding="utf-8-sig")
        with patch("organization_dialogs.QFileDialog.getOpenFileName", return_value=(str(path), "")):
            dialog.read_urls()
        dialog.preview()
        self.assertEqual(len(dialog.urls.toPlainText().splitlines()), 4)
        dialog.folder.setText(str(self.root))
        dialog.kind.setCurrentIndex(1)
        dialog.prepare()
        deadline = time.monotonic() + 3
        while dialog.result() != QDialog.Accepted:
            self.app.processEvents()
            if time.monotonic() > deadline:
                self.fail("Batch dialog did not complete")
        self.assertEqual(len(dialog.jobs), 4)
        tasks = self.m.add_jobs(dialog.jobs, on_created=window.add_task_to_table)
        self.assertEqual(window.table.rowCount(), 4)
        self.m.create_queue("Extra")
        self.m.move_task(tasks[0], "Extra")
        window.filter_rows()
        self.assertTrue(window.table.isRowHidden(0))
        self.assertFalse(window.table.isRowHidden(1))

    def test_queue_countdown_validates_membership_again_before_power_call(self):
        window = self.window
        self.m.configure_queue("Night", QueuePolicy(True, action="shutdown", delay=60))
        def finish(t):
            t.update_status("Completed")
        with patch.object(SegmentedDownloadTask, "run_download", finish):
            self.m.add_jobs([dict(url="http://example.invalid/f", kind="file", folder=str(self.root), queue="Night")],
                            on_created=window.add_task_to_table)
            deadline = time.monotonic() + 4
            while not self.m.workers_finished() and time.monotonic() < deadline:
                time.sleep(.01)
        with patch.object(window.power_process, "start") as launch:
            window.poll_queues()
            warning = window.power_countdown
            self.assertEqual(warning.task.file_name, "Night")
            self.assertEqual(warning.action, "shutdown")
            self.m.run_queue("Night", False)
            window.poll_queues()
            self.assertIsNone(window.power_countdown)
            window.run_power_action(warning.task, "shutdown")
            launch.assert_not_called()

    def test_queue_editor_and_progressive_limit_controls(self):
        editor = QueueDialog(self.window)
        self.addCleanup(editor.close)
        editor.names.setCurrentText("Night")
        editor.action.setCurrentIndex(editor.action.findData("sleep"))
        editor.delay.setValue(90)
        editor.save()
        self.assertEqual(self.m.queues["Night"].delay, 90)
        self.assertEqual(self.m.queues["Night"].action, "sleep")
        def choose(dialog):
            dialog.rate.setValue(500)
            dialog.quota.setValue(15)
            dialog.spread.setChecked(True)
            return QDialog.Accepted
        with patch.object(LimitsDialog, "exec_", new=choose):
            self.window.edit_limits()
        self.assertEqual((self.m.bandwidth.rate, self.m.bandwidth.quota, self.m.bandwidth.spread), (500, 15, True))
