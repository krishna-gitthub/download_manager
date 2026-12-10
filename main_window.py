#!/usr/bin/env python3
"""
main_window.py – Main window for IDM Clone Professional Edition.
"""

import sys
import datetime
from html import escape
import sqlite3
import threading
from urllib.parse import urlsplit
from http_policy import describe_error
from file_metadata import validate_filename
from download_history import DownloadHistory, history_path
import subprocess
import os
from size_display import format_bytes
from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QTableWidget, QTableWidgetItem, QProgressBar,
    QVBoxLayout, QWidget, QAction, QToolBar, QMenu, QDialog, QLabel, QLineEdit,
    QPushButton, QFileDialog, QSpinBox, QDateTimeEdit, QHBoxLayout, QMessageBox,
    QComboBox, QToolTip, QSystemTrayIcon, QStyle
)
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtCore import QUrl, Qt, QTimer, QDateTime, QObject, pyqtSignal, QEvent, QProcess

from power_actions import POWER_ACTIONS, PowerCountdown, power_command
from download_manager import DownloadManager
from segmented_downloader import normalize_sha256, is_library_page
from link_preview import LinkPreview
from settings import SettingsManager
from logger import Logger
from download_details_window import DownloadDetailsWindow, resume_with_credentials
from url_privacy import public_url
from batch_jobs import MAIN_QUEUE
from organization_dialogs import BatchDialog, QueueDialog, LimitsDialog
from types import SimpleNamespace
import json

# ==============================================================================
# ADD URL DIALOG CLASS
# ==============================================================================
class LinkCheck(QObject):
    finished = pyqtSignal(int, object, str)


class AddUrlDialog(QDialog):
    def __init__(self, default_folder, preview_url, prefill_url="", queues=(MAIN_QUEUE,), selected=MAIN_QUEUE):
        super().__init__()
        self.setWindowTitle("Add New Download")
        self.preview_url = preview_url
        self.preview = None
        self.active_checks = 0
        self.waiting_to_check = False
        self.debounce = QTimer(self)
        self.debounce.setSingleShot(True)
        self.debounce.setInterval(350)
        self.debounce.timeout.connect(self.start_preview)
        self.link_check = LinkCheck()
        self.link_check.finished.connect(self.receive_preview)
        self.revision = 0
        self.kind = None
        self.default_folder = default_folder
        self.init_ui(prefill_url)
        self.queue_combo.addItems(queues)
        self.queue_combo.setCurrentText(selected)

    def init_ui(self, prefill_url):
        self.resize(450, 300)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("URL:"))
        self.url_edit = QLineEdit(prefill_url)
        layout.addWidget(self.url_edit)
        self.preview_label = QLabel()
        self.preview_label.setTextFormat(Qt.PlainText)
        self.preview_label.setWordWrap(True)
        layout.addWidget(self.preview_label)
        layout.addWidget(QLabel("Destination folder:"))
        folder_layout = QHBoxLayout()
        self.folder_edit = QLineEdit(self.default_folder)
        self.folder_edit.setPlaceholderText(self.default_folder)
        browse_btn = QPushButton("Browse")
        browse_btn.clicked.connect(self.browse_folder)
        folder_layout.addWidget(self.folder_edit)
        folder_layout.addWidget(browse_btn)
        layout.addLayout(folder_layout)
        queue_row = QHBoxLayout()
        queue_row.addWidget(QLabel("Queue"))
        self.queue_combo = QComboBox()
        queue_row.addWidget(self.queue_combo)
        layout.addLayout(queue_row)
        layout.addWidget(QLabel("Custom File Name (optional):"))
        self.file_edit = QLineEdit()
        layout.addWidget(self.file_edit)
        self.file_options = QWidget()
        file_layout = QVBoxLayout(self.file_options)
        file_layout.setContentsMargins(0, 0, 0, 0)
        file_layout.addWidget(QLabel("Expected SHA-256 (optional):"))
        self.hash_edit = QLineEdit()
        self.hash_edit.setPlaceholderText("Paste the publisher’s 64-character SHA-256")
        file_layout.addWidget(self.hash_edit)
        file_layout.addWidget(QLabel("Segments:"))
        self.segments_spin = QSpinBox()
        self.segments_spin.setRange(1, 32)
        self.segments_spin.setValue(8)
        file_layout.addWidget(self.segments_spin)
        layout.addWidget(self.file_options)
        self.video_options = QWidget()
        video_layout = QVBoxLayout(self.video_options)
        video_layout.setContentsMargins(0, 0, 0, 0)
        video_layout.addWidget(QLabel("Maximum video resolution:"))
        self.resolution_combo = QComboBox()
        self.resolution_combo.currentTextChanged.connect(self.update_preview_text)
        video_layout.addWidget(self.resolution_combo)
        layout.addWidget(self.video_options)
        layout.addWidget(QLabel("Schedule Download (optional):"))
        self.schedule_edit = QDateTimeEdit(QDateTime.currentDateTime())
        self.schedule_edit.setCalendarPopup(True)
        layout.addWidget(self.schedule_edit)
        btn_layout = QHBoxLayout()
        self.ok_btn = QPushButton()
        cancel_btn = QPushButton("Cancel")
        self.ok_btn.clicked.connect(self.accept)
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addStretch()
        btn_layout.addWidget(self.ok_btn)
        btn_layout.addWidget(cancel_btn)
        layout.addLayout(btn_layout)
        self.file_edit.textChanged.connect(self.update_preview_text)
        self.url_edit.textChanged.connect(self.reset_options)
        self.reset_options()

    def reset_options(self):
        self.revision += 1
        self.debounce.stop()
        self.waiting_to_check = False
        self.preview = None
        self.kind = None
        self.file_options.hide()
        self.video_options.hide()
        self.resolution_combo.clear()
        self.preview_label.clear()
        self.ok_btn.setText("Start Download")
        self.ok_btn.setEnabled(False)
        url = self.url_edit.text().strip()
        if not url:
            return
        try:
            parsed = urlsplit(url)
            valid = parsed.scheme in ("http", "https", "ftp", "ftps", "ftp+tls") and parsed.hostname and not any(c.isspace() for c in url)
        except ValueError:
            valid = False
        if not valid:
            self.preview_label.setText("Enter a complete download URL.")
        elif is_library_page(url):
            self.checked(self.revision, LinkPreview("browser", "ChatGPT Library"), "")
        else:
            self.preview_label.setText("Checking link…")
            self.debounce.start()

    def start_preview(self):
        self.ok_btn.setEnabled(False)
        self.preview_label.setText("Checking link…")
        if self.active_checks >= 2:
            self.waiting_to_check = True
            return
        self.active_checks += 1
        probe, signal = self.preview_url, self.link_check
        url, revision = self.url_edit.text().strip(), self.revision

        def check():
            try:
                result = probe(url)
            except Exception as exc:
                signal.finished.emit(revision, None, describe_error(public_url(str(exc))) or "Could not check this link.")
            else:
                signal.finished.emit(revision, result, "")

        threading.Thread(target=check, name="link-preview", daemon=True).start()

    def receive_preview(self, revision, preview, error):
        self.active_checks -= 1
        self.checked(revision, preview, error)
        if self.waiting_to_check:
            self.waiting_to_check = False
            self.start_preview()

    def checked(self, revision, preview, error):
        if revision != self.revision:
            return
        self.ok_btn.setEnabled(True)
        if error:
            self.preview_label.setText(error)
            self.ok_btn.setText("Retry preview")
            return
        self.preview = preview
        self.kind = preview.kind
        if self.kind == "browser":
            self.preview_label.setText("Open this ChatGPT Library link in your signed-in browser to download the file.")
            self.ok_btn.setText("Open in browser")
            return
        self.file_options.setVisible(self.kind == "file")
        self.video_options.setVisible(self.kind == "video")
        if self.kind == "video":
            self.resolution_combo.addItems(["Best", *(f"{h}p" for h in preview.sizes_by_height)])
        self.ok_btn.setText("Start Download")
        self.update_preview_text()

    def update_preview_text(self):
        if self.preview is None or self.kind == "browser":
            return
        size = self.preview.size
        choice = self.resolution_combo.currentText()
        if self.kind == "video" and choice.endswith("p"):
            size = self.preview.sizes_by_height[int(choice[:-1])]
        name = self.file_edit.text().strip() or self.preview.name or "Unknown"
        self.preview_label.setText(f"{name}\nSize: {format_bytes(size, self.kind != 'file')}")

    def done(self, result):
        self.revision += 1
        self.debounce.stop()
        self.waiting_to_check = False
        super().done(result)

    def accept(self):
        if not self.ok_btn.isEnabled():
            return
        if self.kind is None:
            self.start_preview()
            return
        if self.kind == "browser":
            if QDesktopServices.openUrl(QUrl(self.url_edit.text().strip())):
                self.reject()
            else:
                self.preview_label.setText("Could not open the default browser. Copy the link into your browser.")
            return
        try:
            validate_filename(self.file_edit.text().strip())
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid filename", str(exc))
            self.file_edit.setFocus()
            return
        try:
            if self.kind == "file":
                normalize_sha256(self.hash_edit.text())
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid SHA-256", str(exc))
            self.hash_edit.setFocus()
            return
        super().accept()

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
            "queue": self.queue_combo.currentText(),
            "dest_folder": self.folder_edit.text().strip(),
            "file_name": self.file_edit.text().strip(),
            "segments": self.segments_spin.value(),
            "expected_sha256": self.hash_edit.text().strip() if self.kind == "file" else "",
            "download_kind": self.kind,
            "schedule_time": schedule_dt,
            "resolution": self.resolution_combo.currentText() if self.kind == "video" else "Best"
        }

# ==============================================================================
# MAIN WINDOW CLASS
# ==============================================================================
class DownloadTable(QTableWidget):
    def viewportEvent(self, event):
        if event.type() == QEvent.ToolTip:
            row = self.rowAt(event.pos().y())
            item = self.item(row, 0) if row >= 0 else None
            task = item.data(Qt.UserRole) if item else None
            if task:
                location = task.final_filepath or task.dest_folder
                lines = [f"URL: {task.display_url}", f"Location: {location}"]
                if getattr(task, "resume_note", ""):
                    lines.append(task.resume_note)
                if task.needs_credentials and task.status != "Completed":
                    lines.append("Resume to re-enter credentials.")
                if task.status == "Error" and task.error_message:
                    lines.append(task.error_message)
                tooltip = "<qt>" + "<br>".join(escape(line) for line in lines).replace("\n", "<br>") + "</qt>"
                QToolTip.showText(event.globalPos(), tooltip, self.viewport())
                return True
        return super().viewportEvent(event)


class IDMMainWindow(QMainWindow):
    def __init__(self, database_path=None):
        super().__init__()
        self.setWindowTitle("IDM Clone - Professional Edition")
        self.resize(900, 600)
        self.settings = SettingsManager()
        self.logger = Logger()
        self.history = DownloadHistory(database_path or history_path())
        try:
            self.download_manager = DownloadManager(self.logger, self.settings, self.history)
        except Exception:
            self.history.close()
            raise
        self._closing = False
        self.power_countdown = None
        self.power_process = QProcess(self)
        self.power_process.setProcessChannelMode(QProcess.MergedChannels)
        self.power_process.finished.connect(self.power_request_finished)
        self.power_process.errorOccurred.connect(self.power_request_error)
        self.tray_tasks = set()
        self.in_tray = False
        self.details_windows = {}
        self.task_row_map = {}
        self.init_ui()
        for task in self.download_manager.get_all_tasks():
            self.add_task_to_table(task)
        self.setup_timers()
        if self.history.skipped:
            self.statusBar().showMessage(f"Recovered download history. {self.history.skipped} invalid entries were saved separately in the history database.")

    def init_ui(self):
        self.central_widget = QWidget()
        self.setCentralWidget(self.central_widget)
        self.layout = QVBoxLayout(self.central_widget)
        self.create_menu_bar()
        self.create_toolbar()
        self.table = DownloadTable(0, 8)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.show_row_menu)
        self.table.setHorizontalHeaderLabels([
            "File Name", "Size", "Status", "Progress", "Speed", "Time Left", "Date Added", "Queue"
        ])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.setColumnWidth(0, 250)
        self.table.setColumnWidth(3, 120)
        self.table.setColumnWidth(2, 190)
        self.table.itemSelectionChanged.connect(self.update_file_actions)
        self.table.cellDoubleClicked.connect(self.on_table_double_click)
        self.layout.addWidget(self.table)

    def create_menu_bar(self):
        menubar = self.menuBar()
        tasks_menu = menubar.addMenu("Tasks")
        file_menu = menubar.addMenu("File")
        queues = menubar.addMenu("Queues")
        queues.addAction("Manage queues…", self.manage_queues)
        self.queue_start_action = queues.addAction("Start selected queue", lambda: self.set_queue_running(True))
        self.queue_stop_action = queues.addAction("Stop selected queue", lambda: self.set_queue_running(False))
        queues.addAction("Global transfer limits…", self.edit_limits)
        file_menu.addAction("Batch downloads…", lambda: self.batch_dialog(False))
        file_menu.addAction("Site grabber…", lambda: self.batch_dialog(True))
        file_menu.addAction("Import job list…", self.import_job_list)
        file_menu.addAction("Export job list…", self.export_job_list)
        help_menu = menubar.addMenu("Help")
        actions = {
            "Add URL...": (tasks_menu, self.add_url_dialog), "Resume": (tasks_menu, self.resume_selected),
            "Stop": (tasks_menu, self.stop_selected), "Stop All": (tasks_menu, self.download_manager.stop_all_tasks),
            "Delete": (tasks_menu, self.delete_selected), "Set Default Download Directory": (file_menu, self.set_default_dir),
            "Exit": (file_menu, self.close), "About IDM Clone...": (help_menu, self.about_dialog),
        }
        self.open_action = file_menu.addAction("Open file", self.open_selected_file)
        self.folder_action = file_menu.addAction("Show in folder", self.show_selected_in_folder)
        self.open_action.setEnabled(False)
        self.folder_action.setEnabled(False)
        self.tray = QSystemTrayIcon(self.style().standardIcon(QStyle.SP_ArrowDown), self)
        self.tray.setToolTip("Download Manager")
        tray_menu = QMenu(self)
        tray_menu.addAction("Show Download Manager", self.restore_from_tray)
        tray_menu.addAction("Exit", self.exit_from_tray)
        self.tray.setContextMenu(tray_menu)
        self.tray.activated.connect(self.tray_activated)
        tray_available = QSystemTrayIcon.isSystemTrayAvailable()
        file_menu.addAction("Minimize to tray", self.minimize_to_tray).setEnabled(tray_available)
        auto_tray = file_menu.addAction("Send to tray when minimized")
        auto_tray.setEnabled(tray_available)
        auto_tray.setCheckable(True)
        auto_tray.setChecked(self.settings.minimize_to_tray)
        auto_tray.toggled.connect(self.set_auto_tray)
        clipboard_action = file_menu.addAction("Prompt for copied links")
        clipboard_action.setCheckable(True)
        clipboard_action.setChecked(self.settings.prompt_for_copied_links)
        clipboard_action.toggled.connect(self.set_clipboard_prompt)
        for text, (menu, slot) in actions.items():
            action = QAction(text, self)
            action.triggered.connect(slot)
            menu.addAction(action)

    def set_auto_tray(self, enabled):
        self.settings.minimize_to_tray = enabled
        self.settings.save()

    def changeEvent(self, event):
        super().changeEvent(event)
        if (event.type() == QEvent.WindowStateChange and self.isMinimized()
                and self.settings.minimize_to_tray):
            QTimer.singleShot(0, self.tray_if_minimized)

    def tray_if_minimized(self):
        if self.isMinimized():
            self.minimize_to_tray()

    def minimize_to_tray(self):
        if self.in_tray or self._closing or not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray.show()
        self.in_tray = True
        self.tray_tasks = {task for task, details in self.details_windows.items() if details.isVisible()}
        for task in self.tray_tasks:
            self.details_windows[task].hide()
        self.hide()

    def tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.restore_from_tray()

    def restore_from_tray(self):
        if self._closing:
            return
        self.in_tray = False
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()
        for task in self.tray_tasks:
            self.details_windows[task].show()
        self.tray_tasks.clear()
        self.tray.hide()

    def exit_from_tray(self):
        self.restore_from_tray()
        self.close()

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

        toolbar.addSeparator()
        toolbar.addWidget(QLabel(" Queue "))
        self.queue_filter = QComboBox()
        self.refresh_queue_filter()
        self.queue_filter.currentIndexChanged.connect(self.filter_rows)
        toolbar.addWidget(self.queue_filter)
        toolbar.addAction("Batch…", lambda: self.batch_dialog(False))
        toolbar.addSeparator()
        toolbar.addAction(self.open_action)
        toolbar.addAction(self.folder_action)

    def setup_timers(self):
        self.budget_status = QLabel()
        self.budget_status.setToolTip("Shared transfer limits")
        self.statusBar().addPermanentWidget(self.budget_status)
        self.copied_link = ""
        self.add_copied_btn = QPushButton("Add copied link")
        self.statusBar().addPermanentWidget(self.add_copied_btn)
        self.add_copied_btn.hide()
        self.add_copied_btn.clicked.connect(self.add_copied_link)
        self.clipboard_timer = QTimer(self)
        self.clipboard_timer.timeout.connect(self.check_clipboard)
        self.clipboard_timer.setInterval(2000)
        if self.settings.prompt_for_copied_links:
            self.clipboard_timer.start()
        self.schedule_timer = QTimer(self)
        self.schedule_timer.timeout.connect(self.poll_queues)
        self.schedule_timer.start(1000)
        self.history_timer = QTimer(self)
        self.history_timer.timeout.connect(self.save_history)
        self.history_timer.start(2000)

    def save_history(self):
        try:
            self.download_manager.checkpoint()
            if getattr(self, "_history_error", False):
                self.statusBar().clearMessage()
            self._history_error = False
            return True
        except (OSError, sqlite3.Error) as exc:
            self.statusBar().showMessage(f"Could not save download history: {exc}")
            self._history_error = True
            return False

    def add_task_to_table(self, task):
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.task_row_map[task] = row
        name_item = QTableWidgetItem()
        name_item.setData(Qt.UserRole, task)
        self.table.setItem(row, 0, name_item)
        self.table.setItem(row, 7, QTableWidgetItem(task.queue_name))
        self.table.setRowHidden(row, bool(self.queue_filter.currentData() and task.queue_name != self.selected_queue()))
        self.table.setItem(row, 2, QTableWidgetItem(task.status))
        self.show_status_text(task)
        progress_bar = QProgressBar()
        progress_bar.setAttribute(Qt.WA_TransparentForMouseEvents)
        progress = getattr(task, "saved_progress", 0)
        progress_bar.setRange(0, 0 if progress < 0 else 100)
        if progress >= 0:
            progress_bar.setValue(progress)
        progress_bar.setTextVisible(True)
        self.table.setCellWidget(row, 3, progress_bar)
        self.table.setItem(row, 4, QTableWidgetItem("0 KB/s"))
        self.table.setItem(row, 5, QTableWidgetItem("N/A"))
        self.table.setItem(row, 6, QTableWidgetItem(task.date_added.strftime("%b %d, %Y %H:%M")))
        task.signals.notice.connect(self.on_transfer_notice)
        task.signals.merge_progress.connect(self.on_merge_progress)
        task.signals.progress.connect(self.on_task_progress)
        task.signals.status_changed.connect(self.on_task_status_changed)
        task.signals.finished.connect(self.on_task_finished)
        task.signals.finished.connect(self.apply_completion_action)
        task.signals.error.connect(self.on_task_error)
        task.signals.file_info.connect(self.on_task_file_info)
        # A fast worker may already have published its metadata.
        size = task.file_size if task.status == "Completed" else task.file_size or None
        self.on_task_file_info(task, task.file_name, size, task.size_is_estimate)
        if task.status == "Completed":
            self.on_task_finished(task)

    def on_task_progress(self, task, progress, speed_kbs, eta_str):
        if task not in self.task_row_map or task.status != "Downloading":
            return
        task.saved_progress = progress
        self._show_transfer(task, progress, self.human_readable_speed(speed_kbs), eta_str)

    def on_merge_progress(self, task, copied, total):
        if task not in self.task_row_map or task.status != "Merging":
            return
        percent = 100 * copied // total if total else 0
        self._show_transfer(task, percent, "0 KB/s", "N/A")
        if task in self.details_windows:
            self.details_windows[task].show_merge_bytes(copied, total)

    def _show_transfer(self, task, progress, speed_text, eta_text):
        row = self.task_row_map[task]
        bar = self.table.cellWidget(row, 3)
        bar.setRange(0, 0 if progress < 0 else 100)
        if progress >= 0:
            bar.setValue(progress)
        self.table.item(row, 4).setText(speed_text)
        self.table.item(row, 5).setText(eta_text)
        if task in self.details_windows:
            self.details_windows[task].update_progress(progress, speed_text, eta_text)

    def _displayed_progress(self, row):
        bar = self.table.cellWidget(row, 3)
        return -1 if bar.maximum() == 0 else bar.value()

    def on_transfer_notice(self, task, message):
        if task in self.task_row_map:
            self.statusBar().showMessage(f"{task.file_name or task.display_url} — {message}", 15000)
            self.show_status_text(task)

    def show_status_text(self, task):
        item = self.table.item(self.task_row_map[task], 2)
        reason = task.error_message if task.status == "Error" else ""
        item.setText(f"Error — {' '.join(reason.split())}" if reason else task.status)
        item.setToolTip(reason or getattr(task, "resume_note", ""))
        row = item.row()
        default_height = self.table.verticalHeader().defaultSectionSize()
        if reason:
            self.table.resizeRowToContents(row)
            self.table.setRowHeight(row, min(self.table.rowHeight(row), default_height * 3))
        else:
            self.table.setRowHeight(row, default_height)

    def on_task_status_changed(self, task, status):
        if task not in self.task_row_map or status != task.status:
            return
        row = self.task_row_map[task]
        previous = self.table.item(row, 2).text()
        self.show_status_text(task)
        self.update_file_actions()
        if status == "Merging" and hasattr(task, "merge_counts"):
            self.on_merge_progress(task, *task.merge_counts)
        elif status != "Downloading":
            complete = status == "Completed"
            progress = 100 if complete else self._displayed_progress(row)
            if previous == "Merging" and not complete:
                progress = 99 if task.file_size else 0
            self._show_transfer(task, progress, "0 KB/s", "00:00:00" if complete else "N/A")
        if task in self.details_windows:
            self.details_windows[task].update_status(status)

    def on_task_file_info(self, task, file_name, file_size, estimated=False):
        if task in self.task_row_map:
            row = self.task_row_map[task]
            self.table.item(row, 0).setText(file_name or task.display_url)
            self.table.setItem(row, 1, QTableWidgetItem(format_bytes(file_size, estimated)))
            if task in self.details_windows:
                self.details_windows[task].update_file_info(file_name, file_size, estimated)

    def on_task_finished(self, task):
        if task in self.task_row_map and task.status == "Completed":
            self.on_task_status_changed(task, "Completed")
            final_path = task.final_filepath
            if final_path and os.path.isfile(final_path):
                task.file_size = os.path.getsize(final_path)
                self.on_task_file_info(task, os.path.basename(final_path), task.file_size)

    def apply_completion_action(self, task):
        if self._closing or task not in self.task_row_map or task.status != "Completed":
            return
        action = task.completion_action
        task.completion_action = "none"  # Consume the action before opening any nested dialogs.
        if action == "close" and task in self.details_windows:
            self.tray_tasks.discard(task)
            self.details_windows[task].close()
        elif action in ("folder", "open") and task.final_filepath:
            self.open_output(task, action == "folder")
        elif action in POWER_ACTIONS:
            self.show_power_countdown(task, action)

    def show_power_countdown(self, task, action):
        if self.power_countdown is not None:
            dialog = self.power_countdown
            dialog.notice.setText(f"{task.file_name or task.display_url} also finished. "
                                  f"Its {POWER_ACTIONS[action].lower()} action was skipped "
                                  "because this countdown was already running.")
            dialog.notice.show()
            dialog.raise_()
            return
        dialog = PowerCountdown(task, action)
        self.power_countdown = dialog
        dialog.expired.connect(self.run_power_action)
        dialog.finished.connect(self.clear_power_countdown)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        QApplication.alert(dialog)

    def clear_power_countdown(self):
        dialog = self.power_countdown
        self.power_countdown = None
        if dialog is not None:
            dialog.deleteLater()

    def run_power_action(self, task, action):
        if self._closing:
            return
        if hasattr(task, "queue_revision"):
            if not self.download_manager.queue_still_complete(task.file_name, task.queue_revision):
                return
        elif task not in self.task_row_map or task.status != "Completed":
            return
        if not self.save_history():
            QMessageBox.warning(self, "Power action cancelled", self.statusBar().currentMessage())
            return
        try:
            program, *args = power_command(action)
        except ValueError as exc:
            QMessageBox.warning(self, "Power action unavailable", str(exc))
            return
        if self.power_process.state() != QProcess.NotRunning:
            QMessageBox.warning(self, "Power action skipped", "Another power request is still running.")
            return
        self.power_process.start(program, args)

    def power_request_error(self, error):
        if error == QProcess.FailedToStart:
            QMessageBox.warning(self, "Power action failed", self.power_process.errorString())

    def power_request_finished(self, code, status):
        output = bytes(self.power_process.readAllStandardOutput()).decode(errors="replace").strip()
        if code or status != QProcess.NormalExit:
            QMessageBox.warning(self, "Power action failed",
                                output or "The operating system declined the power request.")

    def on_task_error(self, task, error_message):
        if self._closing or task not in self.task_row_map:
            return
        if task.status == "Error" and error_message == task.error_message:
            self.on_task_status_changed(task, "Error")
            QMessageBox.critical(self, "Download Error", f"{task.file_name or task.display_url}\n\n{error_message}")

    def single_selection(self):
        if len(self.table.selectionModel().selectedRows()) == 1:
            return self.get_selected_task()
        return None

    def update_file_actions(self):
        task = self.single_selection()
        self.open_action.setEnabled(bool(task and task.status == "Completed" and task.final_filepath))
        self.folder_action.setEnabled(bool(task and (task.dest_folder or task.final_filepath)))

    def open_selected_file(self):
        self.open_output(self.single_selection(), False)

    def show_selected_in_folder(self):
        self.open_output(self.single_selection(), True)

    def open_output(self, task, reveal):
        if not task:
            return
        completed = task.status == "Completed" and bool(task.final_filepath)
        if not reveal and not completed:
            return
        path = os.path.abspath(task.final_filepath) if completed else ""
        folder = os.path.dirname(path) if completed else os.path.abspath(task.dest_folder)
        try:
            if reveal and not os.path.isdir(folder):
                raise OSError(f"The download folder could not be found.\n{folder}")
            if not reveal and not os.path.isfile(path):
                raise OSError(f"The downloaded file could not be found.\n{path}")
            if reveal and os.path.isfile(path):
                if sys.platform == "win32":
                    subprocess.Popen(["explorer.exe", "/select,", os.path.normpath(path)])
                    return
                if sys.platform == "darwin":
                    subprocess.Popen(["open", "-R", path])
                    return
            target = folder if reveal else path
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(target)):
                raise OSError(f"Could not open {target}")
        except OSError as exc:
            QMessageBox.warning(self, "Download location", str(exc))

    def get_selected_task(self):
        selected_rows = self.table.selectionModel().selectedRows()
        if not selected_rows:
            return None
        first_row = selected_rows[0].row()
        item = self.table.item(first_row, 0)
        return item.data(Qt.UserRole) if item is not None else None

    def add_url_dialog(self, prefill_url=""):
        if not isinstance(prefill_url, str):
            prefill_url = ""
        dialog = AddUrlDialog(self.settings.default_download_dir, self.download_manager.preview_url, prefill_url,
                              self.download_manager.queues, self.selected_queue())
        if dialog.exec_() == QDialog.Accepted:
            info = dialog.get_info()
            try:
                self.download_manager.add_download(
                    info['url'], info['dest_folder'], info['file_name'],
                    info['segments'], info['schedule_time'], resolution=info['resolution'],
                    on_created=self.show_new_download, expected_sha256=info["expected_sha256"],
                    download_kind=info["download_kind"], queue=info.get("queue", self.selected_queue()),
                )
            except (OSError, sqlite3.Error, ValueError) as exc:
                QMessageBox.critical(self, "Could not add download", str(exc))

    def show_new_download(self, task):
        self.add_task_to_table(task)
        self.open_details_window(task)

    def open_details_window(self, task):
        if task not in self.details_windows:
            self.details_windows[task] = DownloadDetailsWindow(task, self.download_manager, self.logger, self)
        details = self.details_windows[task]
        row = self.task_row_map[task]
        details.update_progress(self._displayed_progress(row), self.table.item(row, 4).text(),
                                self.table.item(row, 5).text())
        if task.status == "Merging" and hasattr(task, "merge_counts"):
            self.on_merge_progress(task, *task.merge_counts)
        details.show()
        details.raise_()
        details.activateWindow()

    def on_table_double_click(self, row, col):
        task = self.table.item(row, 0).data(Qt.UserRole)
        if task:
            self.open_details_window(task)

    def resume_selected(self):
        task = self.get_selected_task()
        if task:
            resume_with_credentials(self, self.download_manager, task)

    def stop_selected(self):
        task = self.get_selected_task()
        if task:
            self.download_manager.stop_task(task)

    def show_row_menu(self, pos):
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        row = index.row()
        task = self.table.item(row, 0).data(Qt.UserRole)
        self.table.clearSelection()
        self.table.selectRow(row)
        menu = QMenu(self)
        completed = task.status == "Completed" and bool(task.final_filepath)
        open_file = menu.addAction("Open File")
        open_file.setEnabled(completed)
        show_folder = menu.addAction("Show in Folder")
        show_folder.setEnabled(bool(task.dest_folder or task.final_filepath))
        copy_url = menu.addAction("Copy URL")
        menu.addSeparator()
        resume = menu.addAction("Resume")
        resume.setEnabled(task.status in ("Paused", "Stopped", "Error"))
        pause = menu.addAction("Pause")
        pause.setEnabled(task.status == "Downloading")
        stop = menu.addAction("Stop")
        stoppable = ("Queued", "Scheduled", "Initializing", "Downloading", "Paused", "Merging", "Verifying")
        stop.setEnabled(task.status in stoppable)
        menu.addSeparator()
        delete = menu.addAction("Delete…")

        destinations = {}
        others = [name for name in self.download_manager.queues if name != task.queue_name]
        if others:
            move = menu.addMenu("Move to queue")
        for name in others:
            action = move.addAction(name)
            destinations[action] = name
        chosen = menu.exec_(self.table.viewport().mapToGlobal(pos))
        menu.deleteLater()
        if chosen is None or task not in self.task_row_map:
            return
        if chosen == open_file or chosen == show_folder:
            self.open_output(task, chosen == show_folder)
        elif chosen in destinations:
            self.download_manager.move_task(task, destinations[chosen])
            self.filter_rows()
        elif chosen == copy_url:
            QApplication.clipboard().setText(task.display_url)
        elif chosen == resume:
            resume_with_credentials(self, self.download_manager, task)
        elif chosen == pause:
            self.download_manager.stop_task(task, pause_only=True)
        elif chosen == stop and task.status in stoppable:
            self.download_manager.stop_task(task)
        elif chosen == delete:
            self.confirm_removal(task)

    def delete_selected(self):
        task = self.get_selected_task()
        if task:
            self.confirm_removal(task)

    def confirm_removal(self, task):
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Remove download")
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(task.file_name or task.display_url)
        explanation = "Remove from list keeps the finished file. It clears this entry and its temporary download files."
        output = task.final_filepath if task.status == "Completed" else ""
        if output:
            explanation += f"\n\nDelete file from disk also permanently deletes this file:\n{output}"
        dialog.setInformativeText(explanation)
        remove = dialog.addButton("Remove from list", QMessageBox.ActionRole)
        delete = dialog.addButton("Delete file from disk", QMessageBox.DestructiveRole)
        delete.setEnabled(bool(output) and os.path.isfile(output))
        cancel = dialog.addButton(QMessageBox.Cancel)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec_()
        choice = dialog.clickedButton()
        dialog.deleteLater()
        if choice not in (remove, delete):
            return
        try:
            self.download_manager.remove_task(task, delete_file=choice == delete)
        except (OSError, sqlite3.Error, ValueError) as exc:
            QMessageBox.critical(self, "Could not remove download", str(exc))
            return
        if self.power_countdown is not None and self.power_countdown.task is task:
            self.power_countdown.reject()
        self.tray_tasks.discard(task)
        row = self.task_row_map.pop(task)
        details = self.details_windows.pop(task, None)
        if details is not None:
            details.close()
            details.deleteLater()
        self.table.removeRow(row)
        for other, old_row in self.task_row_map.items():
            if old_row > row:
                self.task_row_map[other] = old_row - 1

    def set_default_dir(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Default Download Directory")
        if folder:
            self.settings.default_download_dir = folder
            self.settings.save()

    def set_clipboard_prompt(self, enabled):
        self.settings.prompt_for_copied_links = enabled
        self.settings.save()
        self.copied_link = ""
        self.add_copied_btn.hide()
        if enabled:
            self.clipboard_timer.start()
            self.check_clipboard()
        else:
            self.clipboard_timer.stop()

    def check_clipboard(self):
        if not self.settings.prompt_for_copied_links:
            return
        text = QApplication.clipboard().text().strip()
        try:
            parsed = urlsplit(text)
            valid = parsed.scheme in ("http", "https", "ftp", "ftps", "ftp+tls") and parsed.hostname and not any(c.isspace() for c in text)
        except ValueError:
            valid = False
        link = text if valid else ""
        if link != self.copied_link:
            self.copied_link = link
            self.add_copied_btn.setVisible(bool(link))
            self.add_copied_btn.setToolTip(public_url(link))
            if link:
                self.add_copied_btn.setText(f"Add copied link ({parsed.hostname})")

    def add_copied_link(self):
        offered = self.copied_link
        self.check_clipboard()
        if self.copied_link != offered:
            return
        if self.settings.prompt_for_copied_links and self.copied_link:
            self.add_copied_btn.hide()
            self.add_url_dialog(prefill_url=self.copied_link)

    def selected_queue(self):
        return self.queue_filter.currentData() or MAIN_QUEUE

    def refresh_queue_filter(self):
        selected = self.queue_filter.currentData()
        self.queue_filter.blockSignals(True)
        self.queue_filter.clear()
        self.queue_filter.addItem("All queues", None)
        for name in self.download_manager.queues:
            self.queue_filter.addItem(name, name)
        self.queue_filter.setCurrentIndex(max(0, self.queue_filter.findData(selected)))
        self.queue_filter.blockSignals(False)
        self.filter_rows()

    def filter_rows(self):
        self.queue_start_action.setText(f"Start {self.selected_queue()}")
        self.queue_stop_action.setText(f"Stop {self.selected_queue()}")
        name = self.queue_filter.currentData()
        for task, row in self.task_row_map.items():
            self.table.item(row, 7).setText(task.queue_name)
            self.table.setRowHidden(row, bool(name and task.queue_name != name))

    def manage_queues(self):
        dialog = QueueDialog(self)
        dialog.exec_()
        self.refresh_queue_filter()
        self.queue_filter.setCurrentIndex(max(0, self.queue_filter.findData(dialog.names.currentText())))

    def set_queue_running(self, running):
        name = self.selected_queue()
        try:
            self.download_manager.run_queue(name, running)
        except (sqlite3.Error, OSError) as exc:
            QMessageBox.warning(self, "Could not save queue state", str(exc))
            return
        self.statusBar().showMessage(f"{name} {'started' if running else 'stopped'}.", 5000)

    def poll_queues(self):
        self.download_manager.check_scheduled_downloads()
        budget = self.download_manager.bandwidth
        text = []
        if budget.rate:
            text.append(f"{budget.rate:,} KiB/s global cap")
        if budget.quota:
            samples = budget.snapshot()["samples"]
            used = sum(n for _, n in samples)
            if used >= budget.quota * 1000000:
                text.append("Hourly quota reached · waiting for allowance")
            else:
                text.append(f"{used / 1000000:.2f} / {budget.quota:,} MB this hour")
        self.budget_status.setText("  ·  ".join(text))
        if self.power_countdown:
            source = self.power_countdown.task
            if hasattr(source, "queue_revision") and not self.download_manager.queue_still_complete(source.file_name, source.queue_revision):
                self.power_countdown.reject()
        for name, revision, action, delay in self.download_manager.queue_actions():
            source = SimpleNamespace(file_name=name, completion_delay=delay, queue_revision=revision)
            self.show_power_countdown(source, action)

    def edit_limits(self):
        dialog = LimitsDialog(self)
        if dialog.exec_() == QDialog.Accepted:
            self.download_manager.bandwidth.configure(dialog.rate.value(), dialog.quota.value(), dialog.spread.isChecked())
            self.save_history()

    def batch_dialog(self, site):
        dialog = BatchDialog(self, site)
        if dialog.exec_() == QDialog.Accepted:
            try:
                tasks = self.download_manager.add_jobs(dialog.jobs, on_created=self.add_task_to_table)
                self.statusBar().showMessage(f"Added {len(tasks)} downloads.", 8000)
            except (ValueError, OSError, sqlite3.Error) as exc:
                QMessageBox.warning(self, "Could not add batch", str(exc))

    def import_job_list(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import job list", "", "Download job lists (*.json)")
        if path:
            try:
                with open(path, encoding="utf-8-sig") as stream:
                    tasks = self.download_manager.import_jobs(json.load(stream))
                for t in tasks:
                    self.add_task_to_table(t)
                self.refresh_queue_filter()
                self.statusBar().showMessage(f"Imported {len(tasks)} new jobs. Start their queue to download.", 10000)
            except (ValueError, OSError, sqlite3.Error) as exc:
                QMessageBox.warning(self, "Could not import job list", str(exc))

    def export_job_list(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export all jobs and queues", "download-jobs.json", "Download job lists (*.json)")
        if path:
            try:
                self.download_manager.export_jobs(path)
                self.statusBar().showMessage(f"Exported {len(self.download_manager.tasks)} jobs.", 6000)
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "Could not export job list", str(exc))

    def about_dialog(self):
        QMessageBox.information(self, "About IDM Clone",
                                "IDM Clone - Professional Edition\nRefactored for Stability and Performance.")

    def closeEvent(self, event):
        if self.history.db is None:
            event.accept()
            return
        if not self._closing:
            self._closing = True
            if self.power_countdown is not None:
                self.power_countdown.reject()
            self.clipboard_timer.stop()
            self.schedule_timer.stop()
            self.history_timer.stop()
            self.setEnabled(False)
            self.statusBar().showMessage("Saving downloads and waiting for transfers to stop…")
            self.download_manager.begin_shutdown()
        if not self.download_manager.workers_finished():
            event.ignore()
            QTimer.singleShot(100, self.close)
            return
        if not self.save_history():
            event.ignore()
            self._closing = False
            self.download_manager.end_shutdown()
            self.setEnabled(True)
            if self.settings.prompt_for_copied_links:
                self.clipboard_timer.start()
            self.schedule_timer.start()
            self.history_timer.start()
            QMessageBox.warning(self, "History could not be saved", self.statusBar().currentMessage())
            return
        self.tray.hide()
        self.history.close()
        event.accept()

    # --- HELPER METHODS ---
    # These methods are now correctly indented inside the class
    def human_readable_speed(self, speed_kbs):
        """Converts KB/s to a readable format (KB/s or MB/s)."""
        if speed_kbs < 1024:
            return f"{speed_kbs:.1f} KB/s"
        else:
            speed_mbs = speed_kbs / 1024
            return f"{speed_mbs:.2f} MB/s"
