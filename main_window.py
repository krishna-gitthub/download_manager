#!/usr/bin/env python3
"""
main_window.py – Main window for IDM Clone Professional Edition.
"""

# ==============================================================================
# IMPORTS - Make sure 'math' is imported
# ==============================================================================
import sys
import datetime
import re
import os
import math # <-- Import math for the size calculation
from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QTableWidget, QTableWidgetItem, QProgressBar,
    QVBoxLayout, QWidget, QAction, QToolBar, QMenu, QDialog, QLabel, QLineEdit,
    QPushButton, QFileDialog, QSpinBox, QDateTimeEdit, QHBoxLayout, QMessageBox,
    QComboBox
)
from PyQt5.QtCore import Qt, QTimer, QDateTime

from download_manager import DownloadManager
from settings import SettingsManager
from logger import Logger
from download_details_window import DownloadDetailsWindow
# This import is needed to check the task type later
from video_downloader import VideoDownloadTask

# ==============================================================================
# ADD URL DIALOG CLASS
# ==============================================================================
class AddUrlDialog(QDialog):
    def __init__(self, default_folder, prefill_url=""):
        super().__init__()
        self.setWindowTitle("Add New Download")
        self.default_folder = default_folder
        self.init_ui(prefill_url)

    def init_ui(self, prefill_url):
        self.resize(450, 300)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("URL:"))
        self.url_edit = QLineEdit(prefill_url)
        layout.addWidget(self.url_edit)
        layout.addWidget(QLabel("Save As:"))
        folder_layout = QHBoxLayout()
        self.folder_edit = QLineEdit(self.default_folder)
        browse_btn = QPushButton("Browse")
        browse_btn.clicked.connect(self.browse_folder)
        folder_layout.addWidget(self.folder_edit)
        folder_layout.addWidget(browse_btn)
        layout.addLayout(folder_layout)
        layout.addWidget(QLabel("Custom File Name (optional):"))
        self.file_edit = QLineEdit()
        layout.addWidget(self.file_edit)
        options_layout = QHBoxLayout()
        seg_layout = QVBoxLayout()
        seg_layout.addWidget(QLabel("Segments:"))
        self.segments_spin = QSpinBox()
        self.segments_spin.setRange(1, 32)
        self.segments_spin.setValue(8)
        seg_layout.addWidget(self.segments_spin)
        options_layout.addLayout(seg_layout)
        res_layout = QVBoxLayout()
        res_layout.addWidget(QLabel("Resolution (Video):"))
        self.resolution_combo = QComboBox()
        self.resolution_combo.addItems(["Best", "1080p", "720p", "480p", "360p"])
        res_layout.addWidget(self.resolution_combo)
        options_layout.addLayout(res_layout)
        layout.addLayout(options_layout)
        layout.addWidget(QLabel("Schedule Download (optional):"))
        self.schedule_edit = QDateTimeEdit(QDateTime.currentDateTime())
        self.schedule_edit.setCalendarPopup(True)
        layout.addWidget(self.schedule_edit)
        btn_layout = QHBoxLayout()
        ok_btn = QPushButton("Start Download")
        cancel_btn = QPushButton("Cancel")
        ok_btn.clicked.connect(self.accept)
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addStretch()
        btn_layout.addWidget(ok_btn)
        btn_layout.addWidget(cancel_btn)
        layout.addLayout(btn_layout)

    def browse_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Destination Folder", self.default_folder)
        if folder:
            self.folder_edit.setText(folder)

    def get_info(self):
        schedule_dt = self.schedule_edit.dateTime().toPyDateTime()
        if schedule_dt <= datetime.datetime.now() + datetime.timedelta(seconds=10):
            schedule_dt = None
        return {
            "url": self.url_edit.text().strip(),
            "dest_folder": self.folder_edit.text().strip(),
            "file_name": self.file_edit.text().strip(),
            "segments": self.segments_spin.value(),
            "schedule_time": schedule_dt,
            "resolution": self.resolution_combo.currentText()
        }

# ==============================================================================
# MAIN WINDOW CLASS
# ==============================================================================
class IDMMainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("IDM Clone - Professional Edition")
        self.resize(900, 600)
        self.settings = SettingsManager()
        self.logger = Logger()
        self.download_manager = DownloadManager(self.logger, self.settings)
        self.details_windows = {}
        self.task_row_map = {}
        self.init_ui()
        self.setup_timers()

    def init_ui(self):
        self.central_widget = QWidget()
        self.setCentralWidget(self.central_widget)
        self.layout = QVBoxLayout(self.central_widget)
        self.create_menu_bar()
        self.create_toolbar()
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels([
            "File Name", "Size", "Status", "Progress", "Speed", "Time Left", "Date Added"
        ])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.setColumnWidth(0, 250)
        self.table.setColumnWidth(3, 120)
        self.table.cellDoubleClicked.connect(self.on_table_double_click)
        self.layout.addWidget(self.table)

    def create_menu_bar(self):
        menubar = self.menuBar()
        tasks_menu = menubar.addMenu("Tasks")
        file_menu = menubar.addMenu("File")
        help_menu = menubar.addMenu("Help")
        actions = {
            "Add URL...": (tasks_menu, self.add_url_dialog), "Resume": (tasks_menu, self.resume_selected),
            "Stop": (tasks_menu, self.stop_selected), "Stop All": (tasks_menu, self.download_manager.stop_all_tasks),
            "Delete": (tasks_menu, self.delete_selected), "Set Default Download Directory": (file_menu, self.set_default_dir),
            "Exit": (file_menu, self.close), "About IDM Clone...": (help_menu, self.about_dialog),
        }
        for text, (menu, slot) in actions.items():
            action = QAction(text, self)
            action.triggered.connect(slot)
            menu.addAction(action)

    def create_toolbar(self):
        toolbar = QToolBar("Main Toolbar")
        self.addToolBar(toolbar)
        actions = {
            "Add URL": self.add_url_dialog, "Resume": self.resume_selected,
            "Stop": self.stop_selected, "Stop All": self.download_manager.stop_all_tasks,
            "Delete": self.delete_selected,
        }
        for text, slot in actions.items():
            action = QAction(text, self)
            action.triggered.connect(slot)
            toolbar.addAction(action)

    def setup_timers(self):
        self.clipboard_timer = QTimer(self)
        self.clipboard_timer.timeout.connect(self.check_clipboard)
        self.clipboard_timer.start(2000)
        self.schedule_timer = QTimer(self)
        self.schedule_timer.timeout.connect(self.download_manager.check_scheduled_downloads)
        self.schedule_timer.start(5000)

    def add_task_to_table(self, task):
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.task_row_map[task] = row
        name_item = QTableWidgetItem(task.file_name)
        name_item.setData(Qt.UserRole, task)
        self.table.setItem(row, 0, name_item)
        size_str = f"{task.file_size / 1024:.2f} KB" if task.file_size else "N/A"
        self.table.setItem(row, 1, QTableWidgetItem(size_str))
        self.table.setItem(row, 2, QTableWidgetItem(task.status))
        progress_bar = QProgressBar()
        progress_bar.setValue(0)
        progress_bar.setTextVisible(True)
        self.table.setCellWidget(row, 3, progress_bar)
        self.table.setItem(row, 4, QTableWidgetItem("0 KB/s"))
        self.table.setItem(row, 5, QTableWidgetItem("N/A"))
        self.table.setItem(row, 6, QTableWidgetItem(task.date_added.strftime("%b %d, %Y %H:%M")))
        task.signals.progress.connect(self.on_task_progress)
        task.signals.status_changed.connect(self.on_task_status_changed)
        task.signals.finished.connect(self.on_task_finished)
        task.signals.error.connect(self.on_task_error)
        task.signals.file_info.connect(self.on_task_file_info)

    def on_task_progress(self, task, progress, speed_kbs, eta_str):
        if task in self.task_row_map:
            row = self.task_row_map[task]
            self.table.cellWidget(row, 3).setValue(progress)
            self.table.setItem(row, 4, QTableWidgetItem(self.human_readable_speed(speed_kbs)))
            self.table.setItem(row, 5, QTableWidgetItem(eta_str))
            if task in self.details_windows:
                self.details_windows[task].update_progress(progress, speed_kbs, eta_str)

    def on_task_status_changed(self, task, status):
        if task in self.task_row_map:
            row = self.task_row_map[task]
            self.table.setItem(row, 2, QTableWidgetItem(status))
            if task in self.details_windows:
                self.details_windows[task].update_status(status)

    def on_task_file_info(self, task, file_name, file_size):
        if task in self.task_row_map:
            row = self.task_row_map[task]
            self.table.item(row, 0).setText(file_name)
            self.table.setItem(row, 1, QTableWidgetItem(self.human_readable_size(file_size)))
            if task in self.details_windows:
                self.details_windows[task].update_file_info(file_name, file_size)

    def on_task_finished(self, task):
        if task in self.task_row_map:
            row = self.task_row_map[task]
            self.table.setItem(row, 2, QTableWidgetItem("Completed"))
            self.table.cellWidget(row, 3).setValue(100)
            final_path = ""
            if isinstance(task, VideoDownloadTask):
                if task.final_filepath:
                     final_path = task.final_filepath
            else:
                final_path = task.final_filepath
            if final_path and os.path.exists(final_path):
                final_size = os.path.getsize(final_path)
                self.table.setItem(row, 1, QTableWidgetItem(self.human_readable_size(final_size)))
                self.table.item(row, 0).setText(os.path.basename(final_path))
            if task in self.details_windows:
                self.details_windows[task].update_status("Completed")

    def on_task_error(self, task, error_message):
        QMessageBox.critical(self, "Download Error", f"Error with {task.file_name}:\n{error_message}")
        if task in self.task_row_map:
            row = self.task_row_map[task]
            self.table.setItem(row, 2, QTableWidgetItem("Error"))
            if task in self.details_windows:
                self.details_windows[task].update_status("Error")

    def get_selected_task(self):
        selected_rows = self.table.selectionModel().selectedRows()
        if not selected_rows:
            return None
        first_row = selected_rows[0].row()
        return self.table.item(first_row, 0).data(Qt.UserRole)

    def add_url_dialog(self, prefill_url=""):
        if not isinstance(prefill_url, str):
            prefill_url = ""
        dialog = AddUrlDialog(self.settings.default_download_dir, prefill_url)
        if dialog.exec_() == QDialog.Accepted:
            info = dialog.get_info()
            task = self.download_manager.add_download(
                info['url'], info['dest_folder'], info['file_name'],
                info['segments'], info['schedule_time'], resolution=info['resolution']
            )
            self.add_task_to_table(task)

    def open_details_window(self, task):
        if task in self.details_windows and self.details_windows[task].isVisible():
            self.details_windows[task].raise_()
            self.details_windows[task].activateWindow()
        else:
            details_win = DownloadDetailsWindow(task, self.download_manager, self.logger)
            details_win.show()
            details_win.destroyed.connect(lambda: self.details_windows.pop(task, None))
            self.details_windows[task] = details_win

    def on_table_double_click(self, row, col):
        task = self.table.item(row, 0).data(Qt.UserRole)
        if task:
            self.open_details_window(task)

    def resume_selected(self):
        task = self.get_selected_task()
        if task:
            self.download_manager.resume_task(task)

    def stop_selected(self):
        task = self.get_selected_task()
        if task:
            self.download_manager.stop_task(task)

    def delete_selected(self):
        task = self.get_selected_task()
        if task:
            reply = QMessageBox.question(self, "Confirm Delete",
                                         f"Are you sure you want to delete this download?\n({task.file_name})",
                                         QMessageBox.Yes | QMessageBox.No)
            if reply == QMessageBox.Yes:
                row_to_remove = self.task_row_map.pop(task, -1)
                self.download_manager.remove_task(task)
                if row_to_remove != -1:
                    self.table.removeRow(row_to_remove)
                    for t, r in self.task_row_map.items():
                        if r > row_to_remove:
                            self.task_row_map[t] -= 1

    def set_default_dir(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Default Download Directory")
        if folder:
            self.settings.default_download_dir = folder
            self.settings.save()

    def check_clipboard(self):
        clipboard = QApplication.clipboard()
        text = clipboard.text().strip()
        pattern = re.compile(r'^(https?|ftp)://', re.IGNORECASE)
        if text and pattern.match(text) and text != getattr(self, '_last_clipboard_url', ''):
            self._last_clipboard_url = text
            reply = QMessageBox.question(self, "Download URL Detected",
                                         f"Detected URL in clipboard:\n{text}\nDo you want to download it?",
                                         QMessageBox.Yes | QMessageBox.No)
            if reply == QMessageBox.Yes:
                self.add_url_dialog(prefill_url=text)
                clipboard.clear()

    def about_dialog(self):
        QMessageBox.information(self, "About IDM Clone",
                                "IDM Clone - Professional Edition\nRefactored for Stability and Performance.")

    def closeEvent(self, event):
        self.download_manager.stop_all_tasks()
        event.accept()

    # --- HELPER METHODS ---
    # These methods are now correctly indented inside the class
    def human_readable_size(self, size_bytes):
        """Converts bytes to a readable format (KB, MB, GB)."""
        if size_bytes < 1: return "0 B"
        size_name = ("B", "KB", "MB", "GB", "TB")
        i = int(math.floor(math.log(size_bytes, 1024)))
        p = math.pow(1024, i)
        s = round(size_bytes / p, 2)
        return f"{s} {size_name[i]}"

    def human_readable_speed(self, speed_kbs):
        """Converts KB/s to a readable format (KB/s or MB/s)."""
        if speed_kbs < 1024:
            return f"{speed_kbs:.1f} KB/s"
        else:
            speed_mbs = speed_kbs / 1024
            return f"{speed_mbs:.2f} MB/s"
