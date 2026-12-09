"""
download_details_window.py – The separate window that appears
when a download starts or is resumed.
"""

from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QTabWidget, QWidget, QLabel, QProgressBar,
    QPushButton, QHBoxLayout, QSpinBox
)
import os
from size_display import format_bytes

class DownloadDetailsWindow(QDialog):
    def __init__(self, task, download_manager, logger, parent=None):
        super().__init__(parent)
        self.task = task
        self.download_manager = download_manager
        self.logger = logger
        
        self.setWindowTitle(f"Details - {os.path.basename(self.task.file_name)}")
        self.resize(500, 300)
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

        # Bottom Buttons
        btn_layout = QHBoxLayout()
        self.pause_resume_btn = QPushButton("Pause")
        self.stop_btn = QPushButton("Stop")
        self.close_btn = QPushButton("Close")

        btn_layout.addWidget(self.pause_resume_btn)
        btn_layout.addWidget(self.stop_btn)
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
        
        layout.addWidget(self.status_label)
        layout.addWidget(self.size_label)
        layout.addWidget(self.downloaded_label)
        layout.addWidget(self.speed_label)
        layout.addWidget(self.eta_label)
        layout.addWidget(self.progress_bar)

    def update_all_fields(self):
        self.update_status(self.task.status)
        size = self.task.file_size if self.task.status == "Completed" else self.task.file_size or None
        self.update_file_info(self.task.file_name, size, self.task.size_is_estimate)

    def update_status(self, status):
        """Public method to update the status from the main window."""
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
        self.setWindowTitle(f"Details - {os.path.basename(file_name)}")
        self.size_label.setText(f"<b>File Size:</b> {format_bytes(file_size, estimated)}")

    def update_progress(self, progress, speed_text, eta_str):
        """Public method to update progress from the main window."""
        self.progress_bar.setRange(0, 0 if progress < 0 else 100)
        if progress >= 0:
            self.progress_bar.setValue(progress)
        self.speed_label.setText(f"<b>Speed:</b> {speed_text}")
        self.eta_label.setText(f"<b>Time Left:</b> {eta_str}")
        
        downloaded_bytes = getattr(self.task, "downloaded_bytes", None)
        if downloaded_bytes is None and self.task.file_size and progress >= 0:
            downloaded_bytes = self.task.file_size * progress / 100
        self.downloaded_label.setText(f"<b>Downloaded:</b> {format_bytes(downloaded_bytes)}")

    def show_merge_bytes(self, copied, total):
        self.downloaded_label.setText(f"<b>Merged:</b> {format_bytes(copied)} of {format_bytes(total)}")

    def toggle_pause_resume(self):
        if self.task.status == "Downloading":
            self.download_manager.stop_task(self.task, pause_only=True)
        elif self.task.status in ("Paused", "Stopped", "Error"):
            self.download_manager.resume_task(self.task)

    def stop_download(self):
        self.download_manager.stop_task(self.task)
