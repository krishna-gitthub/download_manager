"""Shared per-download bandwidth allowance for concurrent transfer workers."""
import threading
import time


class SpeedLimiter:
    def __init__(self):
        self.kib_per_second = 0
        self.configured_kib = 1024
        self._changed = threading.Condition()
        self._updated = time.monotonic()
        self._credit = 0.0

    def set_limit(self, kib_per_second):
        with self._changed:
            self.kib_per_second = max(0, int(kib_per_second))
            if self.kib_per_second:
                self.configured_kib = self.kib_per_second
            self._credit = 0.0
            self._updated = time.monotonic()
            self._changed.notify_all()

    def block_size(self, maximum):
        rate = self.kib_per_second
        return min(maximum, max(128, rate * 128)) if rate else maximum

    def consume(self, count, cancelled):
        """Account for actual bytes, waking on a limit change or cancellation."""
        with self._changed:
            while count > 0 and self.kib_per_second:
                if cancelled():
                    return False
                now = time.monotonic()
                rate = self.kib_per_second * 1024
                self._credit = min(rate / 4, self._credit + (now - self._updated) * rate)
                self._updated = now
                used = min(count, self._credit)
                count -= used
                self._credit -= used
                if count > 0:
                    self._changed.wait(min(0.1, count / rate))
        return not cancelled()
