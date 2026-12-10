import datetime
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QContextMenuEvent, QHelpEvent
from PyQt5.QtWidgets import QApplication, QMenu, QMessageBox

from main_window import IDMMainWindow


class RowActionTests(unittest.TestCase):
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
        self.directory = Path(folder.name)
        with patch("main_window.Logger"):
            self.window = IDMMainWindow(self.directory / "history.sqlite3")
        self.addCleanup(self.window.close)
        self.manager = self.window.download_manager
        later = datetime.datetime.now() + datetime.timedelta(days=1)
        self.tasks = [self.manager.add_download(
            f"https://example.invalid/{n}", folder.name, "same.zip", 1, later,
            on_created=self.window.add_task_to_table, download_kind="file",
        ) for n in (1, 2)]
        self.table = self.window.table
        self.window.show()
        self.app.processEvents()
        self.table.selectRow(0)
        self.target = self.tasks[1]

    def menu(self, label, row=1, column=3):
        pos = self.table.visualRect(self.table.model().index(row, column)).center()
        event = QContextMenuEvent(QContextMenuEvent.Mouse, pos, self.table.viewport().mapToGlobal(pos))
        states = {}

        def choose(menu, _):
            actions = {a.text(): a for a in menu.actions() if not a.isSeparator()}
            states.update({name: a.isEnabled() for name, a in actions.items()})
            return actions.get(label)

        with patch.object(QMenu, "exec_", new=choose):
            self.app.sendEvent(self.table.viewport(), event)
        return states

    def choose_delete(self, label, via_toolbar=False):
        observed = {}

        def choose(box):
            observed.update({b.text(): b.isEnabled() for b in box.buttons()})
            observed["message"] = box.informativeText()
            if label == "Cancel":
                box.button(QMessageBox.Cancel).click()
            else:
                next(b for b in box.buttons() if b.text() == label).click()

        with patch.object(QMessageBox, "exec_", new=choose):
            if via_toolbar:
                self.table.selectRow(1)
                self.window.delete_selected()
            else:
                self.menu("Delete…")
        return observed

    def complete(self):
        original = self.directory / "same.zip"
        original.write_bytes(b"original")
        final = self.directory / "same (1).zip"
        final.write_bytes(b"download")
        self.target.final_filepath = str(final)
        self.target.update_status("Completed")
        self.manager.checkpoint()
        return original, final

    def test_menu_targets_clicked_progress_cell_and_matches_status(self):
        states = self.menu("Copy URL")
        self.assertEqual(states, {"Open File": False, "Show in Folder": True, "Copy URL": True,
                                  "Resume": False, "Pause": False, "Stop": True, "Delete…": True})
        self.assertEqual(self.app.clipboard().text(), self.target.url)
        self.assertIs(self.window.get_selected_task(), self.target)
        with patch("main_window.QDesktopServices.openUrl", return_value=True) as launch:
            self.menu("Show in Folder")
            self.assertEqual(Path(launch.call_args.args[0].toLocalFile()), self.directory)
        self.target.update_status("Downloading")
        self.assertTrue(self.menu("Pause")["Pause"])
        self.assertEqual(self.target.status, "Paused")
        with patch.object(self.manager, "resume_task") as resume:
            self.assertTrue(self.menu("Resume")["Resume"])
            resume.assert_called_once_with(self.target)
        self.menu("Stop")
        self.assertEqual(self.target.status, "Stopped")
        self.assertEqual(self.tasks[0].status, "Scheduled")
        with patch.object(QMenu, "exec_") as popup:
            self.window.show_row_menu(QPoint(0, self.table.viewport().height() - 1))
            popup.assert_not_called()

    def test_tooltip_across_columns_includes_current_location(self):
        for completed in (False, True):
            location = self.complete()[1] if completed else self.directory
            for column in range(self.table.columnCount()):
                index = self.table.model().index(1, column)
                self.table.scrollTo(index)
                pos = self.table.visualRect(index).center()
                event = QHelpEvent(QEvent.ToolTip, pos, self.table.viewport().mapToGlobal(pos))
                with patch("main_window.QToolTip.showText") as show:
                    self.app.sendEvent(self.table.viewport(), event)
                    tooltip = show.call_args.args[1]
                    self.assertIn(self.target.url, tooltip)
                    self.assertIn(str(location), tooltip)

    def test_disk_delete_removes_recorded_output_and_history(self):
        original, final = self.complete()
        self.window.open_details_window(self.target)
        observed = self.choose_delete("Delete file from disk")
        self.assertIn(str(final), observed["message"])
        self.assertFalse(final.exists())
        self.assertEqual(original.read_bytes(), b"original")
        self.assertEqual(self.table.rowCount(), 1)
        self.assertNotIn(self.target, self.window.details_windows)
        self.assertEqual([key for key, _ in self.window.history.records()], [self.tasks[0].task_id])

    def test_cancel_and_remove_from_list_preserve_file(self):
        _, final = self.complete()
        self.choose_delete("Cancel")
        self.assertEqual(self.table.rowCount(), 2)
        self.choose_delete("Remove from list", via_toolbar=True)
        self.assertEqual(self.table.rowCount(), 1)
        self.assertEqual(final.read_bytes(), b"download")

    def test_unfinished_or_missing_output_only_allows_list_removal(self):
        original = self.directory / "same.zip"
        original.touch()
        self.assertFalse(self.choose_delete("Cancel")["Delete file from disk"])
        with self.assertRaises(ValueError):
            self.manager.remove_task(self.target, delete_file=True)
        self.target.final_filepath = str(self.directory / "missing.zip")
        self.target.update_status("Completed")
        self.assertFalse(self.choose_delete("Remove from list")["Delete file from disk"])
        self.assertTrue(original.exists())

    def test_failed_unlink_or_history_write_keeps_row_and_file(self):
        _, final = self.complete()
        for failure in (patch("download_manager.os.remove", side_effect=PermissionError("File is locked")),
                        patch.object(self.window.history, "save", side_effect=sqlite3.Error("Database is busy"))):
            with failure, patch.object(QMessageBox, "critical") as error:
                self.choose_delete("Delete file from disk")
                error.assert_called_once()
            self.assertEqual(self.table.rowCount(), 2)
            self.assertIn(self.target.task_id, dict(self.window.history.records()))
            self.assertTrue(final.exists())

    def test_remove_first_row_updates_remaining_action_target(self):
        self.table.selectRow(0)
        with patch.object(QMessageBox, "exec_", new=lambda box: next(
                b for b in box.buttons() if b.text() == "Remove from list").click()):
            self.window.delete_selected()
        self.assertEqual(self.window.task_row_map[self.target], 0)
        self.menu("Copy URL", row=0)
        self.assertEqual(self.app.clipboard().text(), self.target.url)
