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
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog, QSystemTrayIcon, QPushButton

from power_actions import power_command
from main_window import IDMMainWindow
from speed_limiter import SpeedLimiter
from video_downloader import VideoDownloadTask


class TransferWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        paths = patch("app_paths.QStandardPaths.writableLocation", return_value=temp.name)
        paths.start()
        self.addCleanup(paths.stop)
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
        self.assertEqual(first.speed_limiter.kib_per_second, 0)
        details.apply_limit.click()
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


    def test_checkbox_retains_rate_while_unlimited_and_after_restart(self):
        task = self.add("rate.bin")
        details = self.window.details_windows[task]
        details.limit.setValue(256)
        self.assertEqual(task.speed_limiter.kib_per_second, 0)
        details.apply_limit.click()
        self.assertEqual(task.speed_limiter.kib_per_second, 256)
        details.limit.setValue(128)
        self.assertEqual(task.speed_limiter.kib_per_second, 128)
        details.apply_limit.click()
        self.assertEqual(task.speed_limiter.kib_per_second, 0)
        self.window.close()
        restored = self.new_window()
        task = restored.download_manager.tasks[0]
        restored.open_details_window(task)
        details = restored.details_windows[task]
        self.assertEqual(details.limit.value(), 128)
        self.assertFalse(details.apply_limit.isChecked())
        details.apply_limit.click()
        self.assertEqual(task.speed_limiter.kib_per_second, 128)

    def test_power_countdown_is_cancellable_and_never_replayed(self):
        task = self.add("cancel.bin")
        details = self.window.details_windows[task]
        details.after_download.setCurrentIndex(details.after_download.findData("shutdown"))
        self.assertFalse(details.delay.isHidden())
        details.delay.setValue(60)
        with patch.object(self.window.power_process, "start") as launch:
            task.update_status("Completed")
            task.signals.finished.emit(task)
            dialog = self.window.power_countdown
            self.assertTrue(dialog.isVisible())
            self.assertIn("1 minute", dialog.warning.text())
            QTest.keyClick(dialog, Qt.Key_Escape)
            self.assertIsNone(self.window.power_countdown)
            self.assertFalse(dialog.timer.isActive())
            task.signals.finished.emit(task)
            self.assertIsNone(self.window.power_countdown)
            launch.assert_not_called()
            task.completion_action = "shutdown"
            self.window.close()
            restored = self.new_window()
            self.assertIsNone(restored.power_countdown)

    def test_success_in_tray_warns_then_dispatches_once(self):
        task = self.add("background.bin")
        details = self.window.details_windows[task]
        details.after_download.setCurrentIndex(details.after_download.findData("sleep"))
        details.delay.setValue(1)
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True), \
                patch.object(self.window.power_process, "start") as launch:
            self.window.minimize_to_tray()
            self.assertFalse(details.isVisible())
            self.assertTrue(self.window.in_tray)
            task.update_status("Completed")
            task.signals.finished.emit(task)
            self.assertTrue(self.window.power_countdown.isVisible())
            launch.assert_not_called()
            QTest.qWait(1500)
            command = power_command("sleep")
            launch.assert_called_once_with(command[0], command[1:])
            self.assertIsNone(self.window.power_countdown)
            self.window.tray_activated(QSystemTrayIcon.Trigger)
            self.assertTrue(self.window.isVisible())
            self.assertTrue(details.isVisible())

    def test_close_cancels_countdown_and_overlapping_actions_keep_first_timer(self):
        first, second = self.add("one"), self.add("two")
        with patch.object(self.window.power_process, "start") as launch:
            for task, action in ((first, "sleep"), (second, "shutdown")):
                task.completion_action = action
                task.update_status("Completed")
                task.signals.finished.emit(task)
            self.assertIs(self.window.power_countdown.task, first)
            self.assertIn("skipped", self.window.power_countdown.notice.text())
            self.window.close()
            self.assertIsNone(self.window.power_countdown)
            launch.assert_not_called()

    def test_tray_from_transfer_window_restores_only_previously_visible_windows(self):
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            first, second = self.add("display.bin"), self.add("hidden.bin")
            visible = self.window.details_windows[first]
            hidden = self.window.details_windows[second]
            hidden.close()
            tray_button = next(b for b in visible.findChildren(QPushButton) if b.text() == "Minimize to tray")
            tray_button.click()
            self.assertTrue(self.window.in_tray)
            self.assertFalse(visible.isVisible())
            self.assertEqual(first.status, "Scheduled")
            self.window.restore_from_tray()
            self.assertTrue(visible.isVisible())
            self.assertFalse(hidden.isVisible())

    def test_countdown_delay_persists_and_is_only_shown_for_power_actions(self):
        task = self.add("delay.bin")
        details = self.window.details_windows[task]
        self.assertTrue(details.delay.isHidden())
        details.after_download.setCurrentIndex(details.after_download.findData("shutdown"))
        details.delay.setValue(90)
        self.window.close()
        restored = self.new_window()
        task = restored.download_manager.tasks[0]
        restored.open_details_window(task)
        details = restored.details_windows[task]
        self.assertEqual(details.after_download.currentData(), "shutdown")
        self.assertEqual(details.delay.value(), 90)
        self.assertFalse(details.delay.isHidden())
        details.after_download.setCurrentIndex(0)
        self.assertTrue(details.delay.isHidden())

    def test_minimize_preference_uses_tray_and_survives_restart(self):
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            self.window.set_auto_tray(True)
            self.window.show()
            self.window.showMinimized()
            QTest.qWait(50)
            self.assertTrue(self.window.in_tray)
            self.window.exit_from_tray()
            restored = self.new_window()
            self.assertTrue(restored.settings.minimize_to_tray)

    def test_windows_power_command_mapping(self):
        with patch("power_actions.sys.platform", "win32"):
            self.assertEqual(power_command("hibernate"), ["shutdown.exe", "/h"])
            self.assertEqual(power_command("shutdown"), ["shutdown.exe", "/s", "/t", "0"])
            self.assertIn("PowerState]::Suspend", power_command("sleep")[-1])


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
            task = VideoDownloadTask(url, temp, "100% saved", None, SimpleNamespace(user_agent="test"), Mock())
            task.speed_limiter.set_limit(96)
            start = time.monotonic()
            task.run_download()
            self.assertEqual(task.status, "Completed", task.error_message)
            self.assertGreaterEqual(time.monotonic() - start, .73)
            self.assertEqual(Path(task.final_filepath).read_bytes(), payload)
            self.assertEqual(Path(task.final_filepath).name, "100% saved.mp4")
            self.assertEqual(task.downloaded_bytes, len(payload))
            self.assertTrue(task.transfer_parts()[0][3])
            self.assertTrue(any("[generic]" in call.args[0] for call in task.logger.debug.call_args_list))
