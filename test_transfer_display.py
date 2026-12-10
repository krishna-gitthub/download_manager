"""Run from the project folder with py -m unittest test_transfer_display -v."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtWidgets import QApplication

from link_preview import LinkPreview
from main_window import IDMMainWindow, AddUrlDialog
from segmented_downloader import SegmentedDownloadTask


class TransferDisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        paths = patch("app_paths.QStandardPaths.writableLocation", return_value=folder.name)
        paths.start()
        self.addCleanup(paths.stop)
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

    def test_restored_credentials_prompt_from_details_and_toolbar(self):
        self.task.needs_credentials = True
        self.task.update_status("Stopped")
        self.window.table.selectRow(0)
        self.window.open_details_window(self.task)
        supplied = "https://user:test@example.invalid/model.gguf"
        with patch("download_details_window.QInputDialog.getText", return_value=(supplied, False)), \
                patch.object(self.window.download_manager, "resume_task") as resume:
            self.window.resume_selected()
            resume.assert_not_called()
        with patch("download_details_window.QInputDialog.getText", return_value=(supplied, True)), \
                patch.object(self.window.download_manager, "resume_task") as resume:
            self.window.details_windows[self.task].toggle_pause_resume()
            resume.assert_called_once_with(self.task, supplied)

    def test_restart_notice_reaches_main_queue(self):
        notice = "The remote file validator changed. Restarting from the beginning."
        self.task.resume_note = notice
        self.task.signals.notice.emit(self.task, notice)
        self.assertIn(notice, self.window.statusBar().currentMessage())
        self.assertIn(notice, self.window.table.item(0, 2).toolTip())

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
            self.task.fail("Transfer failed")
        self.check_view(34, "0 KB/s", "N/A")

    def test_failure_reason_survives_reopen_and_clears_on_retry(self):
        self.window.download_manager.tasks.append(self.task)
        with patch("main_window.QMessageBox.critical"):
            self.task.fail("Disk full\nFree 2 GB")
        self.window.close()
        with patch("main_window.Logger"):
            restored = IDMMainWindow(Path("history.sqlite3"))
        self.addCleanup(restored.close)
        task, = restored.download_manager.tasks
        cell = restored.table.item(0, 2)
        self.assertIn("Disk full", cell.text())
        self.assertEqual(cell.toolTip(), "Disk full\nFree 2 GB")
        task.update_status("Queued")
        self.assertEqual(cell.text(), "Queued")
        self.assertEqual(cell.toolTip(), "")

    def test_completed_actions_use_final_output_and_handle_missing_file(self):
        self.window.table.selectRow(0)
        self.assertFalse(self.window.open_action.isEnabled())
        output = Path("model (1).gguf").resolve()
        output.touch()
        self.task.final_filepath = str(output)
        self.task.update_status("Completed")
        self.assertTrue(self.window.open_action.isEnabled())
        with patch("main_window.QDesktopServices.openUrl", return_value=True) as launch:
            self.window.open_action.trigger()
            self.assertEqual(Path(launch.call_args.args[0].toLocalFile()), output)
            output.unlink()
            self.window.folder_action.trigger()
            self.assertEqual(Path(launch.call_args.args[0].toLocalFile()), output.parent)
            with patch("main_window.QMessageBox.warning") as warning:
                self.window.open_action.trigger()
                warning.assert_called_once()
        self.window.table.clearSelection()
        self.assertFalse(self.window.folder_action.isEnabled())

    def test_show_in_folder_requests_native_selection(self):
        output = Path("download with spaces (1).zip").resolve()
        output.touch()
        self.task.final_filepath = str(output)
        self.task.update_status("Completed")
        self.window.table.selectRow(0)
        for platform, command in (("win32", ["explorer.exe", "/select,", str(output)]),
                                  ("darwin", ["open", "-R", str(output)])):
            with self.subTest(platform=platform), patch("main_window.sys.platform", platform), patch("main_window.subprocess.Popen") as launch:
                self.window.folder_action.trigger()
                launch.assert_called_once_with(command)

    def test_clipboard_prompt_is_optional_and_preserves_copied_link(self):
        from settings import SettingsManager
        link = "https://example.invalid/file"
        clipboard = self.app.clipboard()
        clipboard.setText(link)
        self.window.check_clipboard()
        btn = self.window.add_copied_btn
        self.assertTrue(btn.isHidden())
        self.window.set_clipboard_prompt(True)
        self.assertTrue(SettingsManager().prompt_for_copied_links)
        self.assertFalse(btn.isHidden())
        with patch.object(self.window, "add_url_dialog") as add:
            btn.click()
            add.assert_called_once_with(prefill_url=link)
            self.assertEqual(clipboard.text(), link)
            self.window.check_clipboard()
            self.assertTrue(btn.isHidden())
            clipboard.setText("another value")
            self.window.check_clipboard()
            self.assertTrue(btn.isHidden())
        self.window.set_clipboard_prompt(False)
        self.assertFalse(self.window.clipboard_timer.isActive())
        self.assertFalse(SettingsManager().prompt_for_copied_links)

    def test_merge_progress_uses_large_byte_counts(self):
        self.task.file_size = 16 * 1024 ** 3
        self.task.update_status("Merging")
        self.window.open_details_window(self.task)
        self.task.signals.merge_progress.emit(self.task, 4 * 1024 ** 3, self.task.file_size)
        self.check_view(25, "0 KB/s", "N/A")
        label = self.window.details_windows[self.task].downloaded_label.text()
        self.assertIn("4.00 GB of 16.00 GB", label)
        self.task.signals.progress.emit(self.task, 99, 1000, "00:00:01")
        self.check_view(25, "0 KB/s", "N/A")

    def test_invalid_checksum_keeps_dialog_open(self):
        dialog = AddUrlDialog(os.getcwd(), lambda url: LinkPreview("file"), "https://example.invalid/file")
        dialog.checked(dialog.revision, LinkPreview("file", "model.gguf", 2048), "")
        dialog.hash_edit.setText("not a checksum")
        with patch("main_window.QMessageBox.warning") as warning:
            dialog.accept()
        warning.assert_called_once()
        self.assertFalse(dialog.result())
        dialog.hash_edit.setText("AB" * 32)
        dialog.accept()
        self.assertTrue(dialog.result())
        self.assertEqual(dialog.get_info()["expected_sha256"], "AB" * 32)

    def test_options_follow_current_url_only(self):
        dialog = AddUrlDialog(os.getcwd(), lambda url: LinkPreview("video", "Example title", 2048, {1440: 2048, 720: 1024}))
        self.assertTrue(dialog.video_options.isHidden())
        dialog.url_edit.setText("https://youtu.be/example")
        old = dialog.revision
        from PyQt5.QtTest import QTest
        for _ in range(100):
            if dialog.kind:
                break
            QTest.qWait(10)
        self.assertEqual(dialog.kind, "video")
        self.assertFalse(dialog.video_options.isHidden())
        self.assertTrue(dialog.file_options.isHidden())
        self.assertEqual([dialog.resolution_combo.itemText(i) for i in range(3)], ["Best", "1440p", "720p"])
        dialog.resolution_combo.setCurrentText("720p")
        self.assertIn("Example title", dialog.preview_label.text())
        self.assertIn("1.00 KB", dialog.preview_label.text())
        self.assertEqual(dialog.get_info()["resolution"], "720p")
        dialog.url_edit.setText("https://example.invalid/download")
        dialog.checked(old, LinkPreview("video"), "")
        self.assertIsNone(dialog.kind)
        dialog.checked(dialog.revision, LinkPreview("file", "model.gguf", 2048), "")
        self.assertTrue(dialog.video_options.isHidden())
        self.assertFalse(dialog.file_options.isHidden())
        self.assertEqual(dialog.get_info()["resolution"], "Best")
        dialog.hash_edit.setText("AB" * 32)
        dialog.url_edit.setText("https://example.invalid/audio")
        dialog.checked(dialog.revision, LinkPreview("media"), "")
        self.assertTrue(dialog.video_options.isHidden())
        self.assertEqual(dialog.get_info()["expected_sha256"], "")


    def test_library_opens_browser_without_queuing(self):
        url = "https://chatgpt.com/library?file_id=test"
        dialog = AddUrlDialog(os.getcwd(), lambda _: self.fail("unexpected network check"), url)
        self.assertEqual(dialog.ok_btn.text(), "Open in browser")
        with patch("main_window.QDesktopServices.openUrl", return_value=True) as launch:
            dialog.ok_btn.click()
        self.assertEqual(launch.call_args.args[0].toString(), url)
        self.assertEqual(dialog.result(), dialog.Rejected)
