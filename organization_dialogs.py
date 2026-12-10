"""Desktop controls for batch sources, named queues and shared transfer limits."""
import sqlite3
import threading
from pathlib import Path

from PyQt5.QtCore import QDateTime, QObject, Qt, pyqtSignal
from PyQt5.QtWidgets import (QCheckBox, QComboBox, QDateTimeEdit, QDialog, QDialogButtonBox, QFileDialog,
                             QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMessageBox,
                             QPlainTextEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget)
from batch_jobs import QueuePolicy, expand_urls
from ftp_transfer import is_ftp
from link_preview import is_youtube
from site_grabber import scan_site
from url_privacy import public_url


class BackgroundResult(QObject):
    ready = pyqtSignal(object, str)


def number(low, high, value, suffix=""):
    box = QSpinBox()
    box.setRange(low, high)
    box.setValue(value)
    box.setSuffix(suffix)
    return box


class BatchDialog(QDialog):
    def __init__(self, parent, site=False):
        super().__init__(parent)
        self.manager = parent.download_manager
        self.jobs = []
        self.cancel = threading.Event()
        self.worker_result = BackgroundResult()
        self.worker_result.ready.connect(self.complete)
        self.setWindowTitle("Site grabber" if site else "Batch downloads")
        self.resize(690, 530)
        layout = QVBoxLayout(self)
        self.inputs = QWidget()
        layout.addWidget(self.inputs)
        form = QFormLayout(self.inputs)
        if site:
            self.page, self.filters = QLineEdit(), QLineEdit("pdf, png, jpg, zip")
            self.depth = number(0, 10, 0)
            form.addRow("Starting page", self.page)
            form.addRow("File extensions", self.filters)
            form.addRow("Link depth (0 = this page)", self.depth)
            scan = QPushButton("Scan for files")
            scan.clicked.connect(self.scan)
            form.addRow(scan)
        else:
            load = QPushButton("Load URLs from text file…")
            load.clicked.connect(self.read_urls)
            form.addRow(load)
        self.urls = QPlainTextEdit()
        self.urls.setPlaceholderText("https://example.com/model-0000[1-4]-of-00004.gguf\nhttps://example.com/archive-[a-c].zip")
        form.addRow("URLs to queue (one per line)", self.urls)
        preview = QPushButton("Expand ranges and remove duplicates")
        preview.clicked.connect(self.preview)
        form.addRow(preview)
        self.folder = QLineEdit(self.manager.settings.default_download_dir)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self.choose_folder)
        row = QHBoxLayout()
        row.addWidget(self.folder)
        row.addWidget(browse)
        form.addRow("Destination", row)
        self.queue = QComboBox()
        self.queue.addItems(self.manager.queues)
        self.queue.setCurrentText(parent.selected_queue())
        form.addRow("Queue", self.queue)
        self.segments = number(1, 128, 8)
        form.addRow("Segments per file", self.segments)
        self.kind = QComboBox()
        self.kind.addItems(["Detect file or video", "Direct files", "Video"])
        if site:
            self.kind.setCurrentIndex(1)
        form.addRow("Download type", self.kind)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setTextFormat(Qt.PlainText)
        layout.addWidget(self.note)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Add to queue")
        self.buttons.accepted.connect(self.prepare)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.finished.connect(lambda _: self.cancel.set())

    def choose_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Destination folder", self.folder.text())
        if folder:
            self.folder.setText(folder)

    def read_urls(self):
        path, _ = QFileDialog.getOpenFileName(self, "Load URL list", "", "Text files (*.txt);;All files (*)")
        if path:
            try:
                self.urls.setPlainText(Path(path).read_text(encoding="utf-8-sig"))
            except (ValueError, OSError) as exc:
                self.note.setText(str(exc))

    def preview(self):
        try:
            urls = expand_urls(self.urls.toPlainText())
            self.urls.setPlainText("\n".join(urls))
            self.note.setText(f"{len(urls)} unique URLs")
        except ValueError as exc:
            self.note.setText(str(exc))

    def background(self, work, message):
        self.inputs.setEnabled(False)
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(False)
        self.note.setText(message)
        def run():
            try:
                result = work()
            except Exception as exc:
                if not self.cancel.is_set():
                    self.worker_result.ready.emit(None, public_url(str(exc)))
            else:
                if not self.cancel.is_set():
                    self.worker_result.ready.emit(result, "")
        threading.Thread(target=run, daemon=True).start()

    def scan(self):
        page, ext, depth = self.page.text().strip(), self.filters.text(), self.depth.value()
        def work():
            return ("scan", scan_site(page, ext, depth, self.cancel.is_set, self.manager.settings.user_agent))
        self.background(work, "Scanning linked pages…")

    def prepare(self):
        try:
            urls = expand_urls(self.urls.toPlainText())
            folder = self.folder.text().strip()
            if not folder:
                raise ValueError("Choose a destination folder.")
        except ValueError as exc:
            self.note.setText(str(exc))
            return
        mode, segments, queue = self.kind.currentIndex(), self.segments.value(), self.queue.currentText()
        def work():
            jobs = []
            for url in urls:
                if self.cancel.is_set():
                    break
                if mode == 2 or (mode == 0 and is_youtube(url)):
                    kind = "video"
                elif mode == 1 or is_ftp(url):
                    kind = "file"
                else:
                    kind = self.manager.classify_url(url)
                    if kind == "browser":
                        raise ValueError("This link must be opened in a signed-in browser.")
                jobs.append(dict(url=url, folder=folder, kind=kind, segments=segments, queue=queue))
            return "jobs", jobs
        self.background(work, f"Preparing {len(urls)} jobs…")

    def complete(self, result, error):
        if self.cancel.is_set():
            return
        self.inputs.setEnabled(True)
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(True)
        if error:
            self.note.setText(error)
        elif result[0] == "scan":
            urls, pages, failures, truncated = result[1]
            self.urls.setPlainText("\n".join(urls))
            self.note.setText(f"{len(urls)} matching URLs from {pages} page requests. {failures} failed."
                              + (" Scan limit reached." if truncated else ""))
        else:
            self.jobs = result[1]
            self.accept()


class QueueDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.manager = parent.download_manager
        self.setWindowTitle("Manage queues")
        form = QFormLayout(self)
        self.names = QComboBox()
        self.names.addItems(self.manager.queues)
        self.names.setCurrentText(parent.selected_queue())
        form.addRow("Queue", self.names)
        buttons = QHBoxLayout()
        for label, callback in (("New…", self.create), ("Rename…", self.rename), ("Delete empty queue", self.remove)):
            button = QPushButton(label)
            button.clicked.connect(callback)
            buttons.addWidget(button)
        form.addRow(buttons)
        self.running = QCheckBox("Allow downloads to run")
        form.addRow(self.running)
        self.times = []
        for title in ("Start at", "Stop at"):
            check, edit = QCheckBox(title), QDateTimeEdit()
            edit.setCalendarPopup(True)
            edit.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
            check.toggled.connect(edit.setEnabled)
            form.addRow(check, edit)
            self.times.append((check, edit))
        self.action = QComboBox()
        for title, key in (("Do nothing", "none"), ("Sleep", "sleep"), ("Shut down", "shutdown"), ("Hibernate", "hibernate")):
            self.action.addItem(title, key)
        self.delay = number(1, 86400, 10, " s")
        form.addRow("When all jobs succeed", self.action)
        form.addRow("Warning countdown", self.delay)
        self.status = QLabel()
        form.addRow(self.status)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Close)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.names.currentTextChanged.connect(self.load)
        self.load(self.names.currentText())

    def load(self, name):
        if name not in self.manager.queues:
            return
        q = self.manager.queues[name]
        self.running.setChecked(q.running)
        for (check, edit), value in zip(self.times, (q.start, q.stop)):
            edit.setDateTime(QDateTime.fromString(value, Qt.ISODate) if value else QDateTime.currentDateTime().addSecs(3600))
            check.setChecked(bool(value))
            edit.setEnabled(bool(value))
        self.action.setCurrentIndex(self.action.findData(q.action))
        self.delay.setValue(q.delay)
        self.status.setText("")

    def save(self):
        times = [e.dateTime().toPyDateTime().isoformat() if c.isChecked() else None for c, e in self.times]
        try:
            self.manager.configure_queue(self.names.currentText(), QueuePolicy(self.running.isChecked(), *times,
                                                                               self.action.currentData(), self.delay.value()))
            self.accept()
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.status.setText(str(exc))

    def create(self):
        name, ok = QInputDialog.getText(self, "New queue", "Queue name")
        if ok:
            try:
                self.manager.create_queue(name)
                self.names.addItem(name.strip())
                self.names.setCurrentText(name.strip())
            except (ValueError, OSError, sqlite3.Error) as exc:
                self.status.setText(str(exc))

    def rename(self):
        old = self.names.currentText()
        new, ok = QInputDialog.getText(self, "Rename queue", "Queue name", text=old)
        if ok:
            try:
                self.manager.rename_queue(old, new)
                self.names.setItemText(self.names.currentIndex(), new.strip())
            except (ValueError, OSError, sqlite3.Error) as exc:
                self.status.setText(str(exc))

    def remove(self):
        try:
            self.manager.delete_queue(self.names.currentText())
            self.names.removeItem(self.names.currentIndex())
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.status.setText(str(exc))


class LimitsDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Global transfer limits")
        self.manager = parent.download_manager
        budget = self.manager.bandwidth
        form = QFormLayout(self)
        self.rate = number(0, 1048576, budget.rate, " KiB/s")
        self.quota = number(0, 1048576, budget.quota, " MB")
        self.rate.setSpecialValueText("Unlimited")
        self.quota.setSpecialValueText("Unlimited")
        form.addRow("Combined download rate", self.rate)
        form.addRow("Data per rolling hour", self.quota)
        used = sum(n for _, n in budget.snapshot()["samples"])
        self.spread = QCheckBox("Spread the hourly allowance evenly")
        self.spread.setChecked(budget.spread)
        form.addRow(self.spread)
        form.addRow("Last hour", QLabel(f"{used / 1000000:,.2f} MB"))
        note = QLabel("When the quota fills, transfers wait for earlier bytes to leave the one-hour window.")
        note.setWordWrap(True)
        form.addRow(note)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
