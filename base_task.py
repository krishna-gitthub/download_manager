"""
base_task.py - Defines the abstract base class for all download tasks.
"""
import datetime
import re
import threading
from abc import ABC, abstractmethod
from http_policy import describe_error
from file_metadata import validate_filename
from speed_limiter import SpeedLimiter
from task_signals import TaskSignals

class BaseDownloadTask(ABC):
    def __init__(self, url, dest_folder, file_name, schedule_time, logger, settings):
        self.url = url
        self.dest_folder = dest_folder
        self.file_name = validate_filename(file_name)
        self.schedule_time = schedule_time
        self.logger = logger
        self.settings = settings
        
        self.speed_limiter = SpeedLimiter()
        self.completion_action = "none"
        self.completion_delay = 10
        self.saved_received = None
        self.signals = TaskSignals()
        self.date_added = datetime.datetime.now()
        self.status = "Queued"
        self.file_size = 0
        self.size_is_estimate = False
        self.final_filepath = ""
        self.error_message = ""
        
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set() # Not paused by default

    def update_status(self, new_status):
        if self.status != new_status:
            if new_status != "Error":
                self.error_message = ""
            self.status = new_status
            self.signals.status_changed.emit(self, self.status)

    def fail(self, reason):
        message = re.sub(r"\x1b\[[0-9;]*m", "", str(reason)).strip()
        message = describe_error(message)
        self.error_message = message
        self.update_status("Error")
        self.signals.error.emit(self, message)

    @abstractmethod
    def start(self):
        """Starts the download logic."""
        pass

    def stop(self):
        """Stops the download permanently."""
        self._stop_event.set()
        self.update_status("Stopped")
        self.logger.log(f"Stopping download: {self.file_name or self.url}")

    def pause(self):
        """Pauses the download."""
        if self.status == "Downloading":
            self._pause_event.clear()
            self.update_status("Paused")
            self.logger.log(f"Pausing download: {self.file_name or self.url}")

    def resume(self):
        """Resumes a paused download."""
        if self.status == "Paused":
            self._pause_event.set()
            # The running download thread will pick this up.
            self.update_status("Downloading")
            self.logger.log(f"Resuming download: {self.file_name or self.url}")
        elif self.status in ["Error", "Stopped"]:
            # Re-start the download from scratch in a new thread
            self.logger.log(f"Restarting download: {self.file_name or self.url}")
            self._stop_event.clear()
            self._pause_event.set()
            import threading
            threading.Thread(target=self.start, daemon=True).start()
