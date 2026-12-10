"""
download_details_window.py – The separate window that appears
when a download starts or is resumed.
"""

from PyQt5.QtWidgets import (
    QInputDialog, QLineEdit, QMessageBox, QDialog, QVBoxLayout, QTabWidget, QWidget, QLabel, QProgressBar,
    QPushButton, QHBoxLayout, QSpinBox, QTableWidget, QTableWidgetItem, QHeaderView,
    QAbstractItemView, QGridLayout, QFormLayout, QComboBox, QCheckBox, QSystemTrayIcon
)
from PyQt5.QtCore import Qt, QTimer
import os
from power_actions import POWER_ACTIONS, power_command
from size_display import format_bytes

def resume_with_credentials(parent, manager, task):
    if not task.needs_credentials:
        manager.resume_task(task)
        return
    url, ok = QInputDialog.getText(parent, "Credentials required",
                                   f"Enter the authenticated URL for {task.display_url}", QLineEdit.Password)
    if ok:
        try:
            manager.resume_task(task, url.strip())
        except ValueError as exc:
            QMessageBox.warning(parent, "Credentials required", str(exc))


class DownloadDetailsWindow(QDialog):
    def __init__(self, task, download_manager, logger, parent=None):
        super().__init__(parent)
        self.task = task
        self.download_manager = download_manager
        self.logger = logger
        
        self.setWindowTitle(f"Details - {os.path.basename(self.task.file_name)}")
        self.resize(610, 470)
        self.init_ui()
        self.update_all_fields()

    def init_ui(self):
        self.tab_widget = QTabWidget(self)
        main_layout = QVBoxLayout(self)
        main_layout.addWidget(self.tab_widget)

        # Create tabs
        self.status_tab = QWidget()
        self.tab_widget.addTab(self.status_tab, "Download Status")
        self.init_status_tab()
        self.init_options_tabs()
        self.refresh_timer = QTimer(self, interval=350)
        self.refresh_timer.timeout.connect(self.refresh_parts)

        # Bottom Buttons
        btn_layout = QHBoxLayout()
        self.pause_resume_btn = QPushButton("Pause")
        self.stop_btn = QPushButton("Stop")
        self.close_btn = QPushButton("Close")

        btn_layout.addWidget(self.pause_resume_btn)
        btn_layout.addWidget(self.stop_btn)
        if self.parent() and QSystemTrayIcon.isSystemTrayAvailable():
            tray_btn = QPushButton("Minimize to tray")
            tray_btn.clicked.connect(self.parent().minimize_to_tray)
            btn_layout.addWidget(tray_btn)
        btn_layout.addWidget(self.close_btn)
        main_layout.addLayout(btn_layout)

        # Connect signals
        self.pause_resume_btn.clicked.connect(self.toggle_pause_resume)
        self.stop_btn.clicked.connect(self.stop_download)
        self.close_btn.clicked.connect(self.accept)

    def init_status_tab(self):
        layout = QVBoxLayout(self.status_tab)
        self.status_label = QLabel()
        self.size_label = QLabel()
        self.downloaded_label = QLabel()
        self.speed_label = QLabel()
        self.eta_label = QLabel()
        self.progress_bar = QProgressBar()
        
        self.filename_label = QLabel()
        self.filename_label.setTextFormat(Qt.PlainText)
        self.filename_label.setWordWrap(True)
        self.filename_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.filename_label)
        layout.addWidget(self.status_label)
        layout.addWidget(self.progress_bar)
        stats = QGridLayout()
        stats.addWidget(self.downloaded_label, 0, 0)
        stats.addWidget(self.size_label, 0, 1)
        stats.addWidget(self.speed_label, 1, 0)
        stats.addWidget(self.eta_label, 1, 1)
        layout.addLayout(stats)
        self.parts = QTableWidget(0, 4)
        self.parts.setHorizontalHeaderLabels(["Part", "Downloaded", "Total", "Progress"])
        self.parts.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.parts.verticalHeader().hide()
        self.parts.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.resume_note = QLabel()
        self.resume_note.setWordWrap(True)
        layout.addWidget(self.resume_note)
        self.parts_note = QLabel()
        layout.addWidget(self.parts_note)
        layout.addWidget(self.parts)

    def init_options_tabs(self):
        speed_tab = QWidget()
        form = QFormLayout(speed_tab)
        self.apply_limit = QCheckBox("Apply speed limit")
        self.apply_limit.setChecked(bool(self.task.speed_limiter.kib_per_second))
        form.addRow(self.apply_limit)
        self.limit = QSpinBox()
        self.limit.setRange(1, 1048576)
        self.limit.setSuffix(" KiB/s")
        self.limit.setKeyboardTracking(False)
        self.limit.setValue(self.task.speed_limiter.configured_kib)
        self.limit.valueChanged.connect(self.apply_speed_setting)
        self.apply_limit.toggled.connect(self.apply_speed_setting)
        form.addRow("Maximum download rate", self.limit)
        note = QLabel("The limit is shared by all parts of this download. "
                      "Changes apply during transfer. External media downloaders such as FFmpeg "
                      "manage their own network reads.")
        note.setWordWrap(True)
        form.addRow(note)
        self.tab_widget.addTab(speed_tab, "Speed Limiter")

        actions_tab = QWidget()
        form = QFormLayout(actions_tab)
        self.after_download = QComboBox()
        for text, value in (("Do nothing", "none"), ("Open downloaded file", "open"),
                            ("Show in folder", "folder"), ("Close this window", "close")):
            self.after_download.addItem(text, value)
        for key, label in POWER_ACTIONS.items():
            try:
                power_command(key)
            except ValueError:
                continue
            self.after_download.addItem(label, key)
        self.after_download.setCurrentIndex(max(0, self.after_download.findData(self.task.completion_action)))
        self.after_download.currentIndexChanged.connect(self.set_completion_action)
        form.addRow("After successful completion", self.after_download)
        self.delay = QSpinBox()
        self.delay.setRange(1, 86400)
        self.delay.setSuffix(" seconds")
        self.delay.setValue(self.task.completion_delay)
        self.delay.valueChanged.connect(self.set_delay)
        form.addRow("Warning countdown", self.delay)
        self.delay_label = form.labelForField(self.delay)
        self.show_delay_option()
        self.tab_widget.addTab(actions_tab, "Upon Completion")

    def set_delay(self, seconds):
        self.task.completion_delay = seconds

    def show_delay_option(self):
        power = self.after_download.currentData() in POWER_ACTIONS
        self.delay.setVisible(power)
        self.delay_label.setVisible(power)

    def apply_speed_setting(self):
        limiter = self.task.speed_limiter
        limiter.configured_kib = self.limit.value()
        limiter.set_limit(self.limit.value() if self.apply_limit.isChecked() else 0)

    def set_completion_action(self):
        self.task.completion_action = self.after_download.currentData()
        self.show_delay_option()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_parts()
        if self.task.status in ("Initializing", "Downloading", "Merging", "Verifying"):
            self.refresh_timer.start()

    def hideEvent(self, event):
        self.refresh_timer.stop()
        super().hideEvent(event)

    def refresh_parts(self):
        note = getattr(self.task, "resume_note", "")
        self.resume_note.setText(note)
        self.resume_note.setVisible(bool(note))
        rows = self.task.transfer_parts()
        self.parts.setVisible(bool(rows))
        self.parts_note.setVisible(not rows)
        self.parts_note.setText("No part details recorded." if self.task.status in ("Completed", "Stopped", "Error")
                                else "Waiting for transfer details…")
        self.parts.setRowCount(len(rows))
        for row, (name, received, total, finished) in enumerate(rows):
            for col, text in enumerate((name, format_bytes(received), format_bytes(total))):
                item = self.parts.item(row, col)
                if item is None:
                    self.parts.setItem(row, col, QTableWidgetItem(text))
                elif item.text() != text:
                    item.setText(text)
            bar = self.parts.cellWidget(row, 3)
            if bar is None:
                bar = QProgressBar()
                self.parts.setCellWidget(row, 3, bar)
            bar.setRange(0, 100 if total or finished else 0)
            if finished:
                bar.setValue(100)
            elif total:
                bar.setValue(min(100, received * 100 // total))
        if self.task.status == "Merging" and hasattr(self.task, "merge_counts"):
            self.show_merge_bytes(*self.task.merge_counts)
        else:
            self.show_downloaded_bytes()

    def show_downloaded_bytes(self):
        count = self.task.downloaded_bytes
        if count is None and self.task.status in ("Initializing", "Queued", "Scheduled"):
            count = 0
        self.downloaded_label.setText(f"<b>Downloaded:</b> {format_bytes(count)}")

    def update_all_fields(self):
        self.update_status(self.task.status)
        size = self.task.file_size if self.task.status == "Completed" else self.task.file_size or None
        self.update_file_info(self.task.file_name, size, self.task.size_is_estimate)

    def update_status(self, status):
        """Public method to update the status from the main window."""
        self.apply_limit.setEnabled(status != "Completed")
        self.delay.setEnabled(status != "Completed")
        self.limit.setEnabled(status != "Completed")
        self.after_download.setEnabled(status != "Completed")
        if self.isVisible():
            if status in ("Initializing", "Downloading", "Merging", "Verifying"):
                self.refresh_timer.start()
            else:
                self.refresh_timer.stop()
            self.refresh_parts()
        text = status
        if status == "Completed" and getattr(self.task, "expected_sha256", ""):
            text = "Completed (SHA-256 verified)"
        self.status_label.setText(f"<b>Status:</b> {text}")
        self.stop_btn.setEnabled(status in ("Downloading", "Paused", "Queued", "Scheduled", "Initializing", "Merging", "Verifying"))
        if status == "Downloading":
            self.pause_resume_btn.setText("Pause")
            self.pause_resume_btn.setEnabled(True)
        elif status in ("Paused", "Stopped", "Error"):
            self.pause_resume_btn.setText("Resume")
            self.pause_resume_btn.setEnabled(True)
        else:
            self.pause_resume_btn.setEnabled(False)

    def update_file_info(self, file_name, file_size, estimated=False):
        """Public method to update file info."""
        self.filename_label.setText(file_name or self.task.display_url)
        self.setWindowTitle(f"Download — {file_name or self.task.display_url}")
        self.size_label.setText(f"<b>Total size:</b> {format_bytes(file_size, estimated)}")

    def update_progress(self, progress, speed_text, eta_str):
        """Public method to update progress from the main window."""
        self.progress_bar.setRange(0, 0 if progress < 0 else 100)
        if progress >= 0:
            self.progress_bar.setValue(progress)
        self.speed_label.setText(f"<b>Speed:</b> {speed_text}")
        self.eta_label.setText(f"<b>Time Left:</b> {eta_str}")
        
        self.show_downloaded_bytes()

    def show_merge_bytes(self, copied, total):
        self.downloaded_label.setText(f"<b>Downloaded:</b> {format_bytes(total)}<br>"
                                      f"<b>Merged:</b> {format_bytes(copied)} of {format_bytes(total)}")

    def toggle_pause_resume(self):
        if self.task.status == "Downloading":
            self.download_manager.stop_task(self.task, pause_only=True)
        elif self.task.status in ("Paused", "Stopped", "Error"):
            resume_with_credentials(self, self.download_manager, self.task)

    def stop_download(self):
        self.download_manager.stop_task(self.task)
