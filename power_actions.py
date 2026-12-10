"""Cancellable completion countdown and platform power commands."""
import math
import sys
import time

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import QDialog, QDialogButtonBox, QLabel, QVBoxLayout


POWER_ACTIONS = {"sleep": "Sleep", "shutdown": "Shut down", "hibernate": "Hibernate"}


def power_command(action):
    if action not in POWER_ACTIONS:
        raise ValueError("Unknown power action")
    if sys.platform == "win32":
        if action == "shutdown":
            return ["shutdown.exe", "/s", "/t", "0"]
        if action == "hibernate":
            return ["shutdown.exe", "/h"]
        script = ("$ErrorActionPreference = 'Stop'; Add-Type -AssemblyName System.Windows.Forms; "
                  "if (-not [System.Windows.Forms.Application]::SetSuspendState("
                  "[System.Windows.Forms.PowerState]::Suspend, $false, $false)) "
                  "{ throw 'Windows declined the sleep request.' }")
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
    if sys.platform.startswith("linux"):
        verb = {"shutdown": "poweroff", "sleep": "suspend", "hibernate": "hibernate"}[action]
        return ["systemctl", verb]
    if sys.platform == "darwin" and action != "hibernate":
        verb = "shut down" if action == "shutdown" else "sleep"
        return ["/usr/bin/osascript", "-e", f'tell application "System Events" to {verb}']
    raise ValueError(f"{POWER_ACTIONS[action]} is unavailable on this platform.")


def duration_text(seconds):
    if seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} minute" if minutes == 1 else f"{minutes} minutes"
    return f"{seconds} second" if seconds == 1 else f"{seconds} seconds"


class PowerCountdown(QDialog):
    expired = pyqtSignal(object, str)

    def __init__(self, task, action):
        # A top-level warning remains visible even when all download windows are in the tray.
        super().__init__(None, Qt.Dialog | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.task = task
        self.action = action
        self.setWindowTitle("Download complete")
        layout = QVBoxLayout(self)
        source = QLabel(task.file_name or task.display_url)
        source.setTextFormat(Qt.PlainText)
        source.setWordWrap(True)
        layout.addWidget(source)
        self.warning = QLabel()
        layout.addWidget(self.warning)
        self.notice = QLabel()
        self.notice.setTextFormat(Qt.PlainText)
        self.notice.setWordWrap(True)
        self.notice.hide()
        layout.addWidget(self.notice)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.Cancel).setDefault(True)
        layout.addWidget(buttons)
        self.deadline = time.monotonic() + task.completion_delay
        self.timer = QTimer(self, interval=200)
        self.timer.timeout.connect(self.tick)
        self.finished.connect(self.timer.stop)
        self.timer.start()
        self.tick()

    def tick(self):
        if not self.timer.isActive():
            return
        remaining = math.ceil(self.deadline - time.monotonic())
        if remaining <= 0:
            self.timer.stop()
            self.accept()
            self.expired.emit(self.task, self.action)
            return
        verb = {"sleep": "go to sleep", "shutdown": "shut down", "hibernate": "hibernate"}[self.action]
        self.warning.setText(f"Your computer will {verb} in {duration_text(remaining)}.")
