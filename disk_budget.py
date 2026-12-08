"""Account for upcoming part and merge writes by active direct downloads on each volume."""
import os
import shutil
import threading
import time

from size_display import format_bytes


class DiskBudget:
    _lock = threading.Lock()
    _active = set()

    def __init__(self, folder):
        self.folder = folder
        self.volume = os.stat(folder).st_dev
        self.remaining = 0
        self.next_check = 0.0

    def _reserve(self, required, phase):
        # Caller holds the lock. Disk free space already excludes bytes written.
        free = shutil.disk_usage(self.folder).free
        promised = sum(job.remaining for job in self._active
                       if job is not self and job.volume == self.volume)
        available = max(0, free - promised)
        if required > available:
            raise OSError(f"{phase} needs {format_bytes(required)} of additional space in {self.folder}. "
                          f"{format_bytes(available)} is available after other active downloads. "
                          f"Free another {format_bytes(required - available)}, then click Resume.")
        self.remaining = required
        self._active.add(self)
        self.next_check = time.monotonic() + 2

    def reserve(self, required, phase):
        with self._lock:
            self._reserve(required, phase)

    def before_write(self, phase):
        if time.monotonic() >= self.next_check:
            with self._lock:
                if time.monotonic() >= self.next_check:
                    self._reserve(self.remaining, phase)

    def written(self, count):
        with self._lock:
            self.remaining -= count

    def release(self):
        with self._lock:
            self._active.discard(self)
