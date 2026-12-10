"""One application-wide allowance for native transfer payloads."""
import math
import sqlite3
import threading
import time
from collections import deque


class BandwidthBudget:
    def __init__(self, state=None, journal=None):
        state = state or {}
        self.changed = threading.Condition()
        self.journal = journal
        self.grant_stamp = None
        self.grant_ceiling = 0
        self.refunded = set()
        self.samples = {}
        self.used = 0
        self.waiters = deque()
        cutoff = time.time() - 3600
        for stamp, count in state.get("samples", []):
            if type(stamp) is int and type(count) is int and count > 0 and stamp > cutoff:
                self.samples[stamp] = count
        if journal:
            for stamp, amount in journal.quota_samples():
                self.samples[stamp] = max(self.samples.get(stamp, 0), amount)
        self.samples = dict(sorted(self.samples.items()))
        self.used = sum(self.samples.values())
        self.configure(state.get("rate", 0), state.get("quota", 0), state.get("spread", False))

    def configure(self, rate, quota, spread=False):
        if any(type(n) is not int or not 0 <= n <= 1048576 for n in (rate, quota)):
            raise ValueError("Choose a non-negative rate and hourly quota.")
        with self.changed:
            self.spread = spread is True
            self.rate, self.quota = rate, quota  # KiB/s and decimal MB per rolling hour
            self.credit = 0
            self.updated = time.monotonic()
            self.changed.notify_all()

    @property
    def enabled(self):
        return bool(self.rate or self.quota)

    def _expire(self, now):
        while self.samples:
            stamp = next(iter(self.samples))
            if stamp > now - 3600:
                break
            self.used -= self.samples.pop(stamp)

    def _commit_grant(self, stamp, count):
        if not self.journal or not self.quota:
            return
        total = self.samples.get(stamp, 0) + count
        if stamp == self.grant_stamp and total <= self.grant_ceiling:
            return
        # Advance in blocks, bounded by the remaining hourly allowance.
        extra = min(65536, max(0, self.quota * 1000000 - self.used - count))
        updates = [(stamp, total + extra)]
        if self.grant_stamp is not None and self.grant_stamp != stamp:
            updates.append((self.grant_stamp, self.samples.get(self.grant_stamp, 0)))
        self.journal.write_quota(updates)
        self.grant_stamp, self.grant_ceiling = stamp, total + extra

    def snapshot(self, *, settle=False):
        with self.changed:
            self._expire(time.time())
            if settle and self.journal and (self.grant_stamp is not None or self.refunded):
                stamps = self.refunded.copy()
                if self.grant_stamp is not None:
                    stamps.add(self.grant_stamp)
                self.journal.write_quota([(s, self.samples.get(s, 0)) for s in stamps])
                self.grant_stamp, self.grant_ceiling = None, 0
                self.refunded.clear()
            return dict(rate=self.rate, quota=self.quota, spread=self.spread, samples=list(self.samples.items()))

    def reserve(self, wanted, cancelled):
        ticket = object()
        with self.changed:
            self.waiters.append(ticket)
            try:
                while not cancelled():
                    now = time.time()
                    self._expire(now)
                    available = min(wanted, 128 * 1024)
                    delay = .15
                    if self.quota:
                        available = min(available, self.quota * 1000000 - self.used)
                    rate = self.rate * 1024
                    if self.spread and self.quota:
                        hourly_rate = self.quota * 1000000 / 3600
                        rate = min(rate, hourly_rate) if rate else hourly_rate
                    if rate:
                        clock = time.monotonic()
                        self.credit = min(max(128, rate / 4), self.credit + (clock - self.updated) * rate)
                        self.updated = clock
                        target = min(available, max(128, int(rate // 16)))
                        if self.credit < target:
                            delay = min(delay, (target - self.credit) / rate)
                            available = 0
                        else:
                            available = target
                    if self.waiters[0] is ticket and available > 0:
                        if rate:
                            self.credit -= available
                        stamp = math.ceil(now)
                        self._commit_grant(stamp, available)
                        self.samples[stamp] = self.samples.get(stamp, 0) + available
                        self.used += available
                        return stamp, available
                    self.changed.wait(max(.002, delay))
                raise InterruptedError("Download stopped.")
            finally:
                self.waiters.remove(ticket)
                self.changed.notify_all()

    def refund(self, stamp, count):
        with self.changed:
            if stamp in self.samples:
                if self.journal and self.quota:
                    self.refunded.add(stamp)
                self.samples[stamp] -= count
                self.used -= count
                if not self.samples[stamp]:
                    del self.samples[stamp]
            self.changed.notify_all()


def paced_read(reader, size, budget, cancelled):
    if not size or budget is None:
        return reader(size)
    stamp, count = budget.reserve(size, cancelled)
    data = reader(count)
    if len(data) < count:
        budget.refund(stamp, count - len(data))
    return data


class WorkerBudget:
    """Fragment threads share a synchronous permission channel to the parent."""
    def __init__(self, pipe):
        self.pipe = pipe
        self.lock = threading.Lock()

    def request(self, message):
        with self.lock:
            self.pipe.send(message)
            reply = self.pipe.recv()
            if isinstance(reply, str):
                raise OSError(reply)
            return reply

    def reserve(self, count, cancelled):
        return self.request(("reserve", count))

    def refund(self, stamp, count):
        self.request(("refund", stamp, count))


def serve_budget(pipe, budget, stopped, external):
    external_count = 0
    try:
        while not stopped.is_set():
            if not pipe.poll(.1):
                continue
            op, *args = pipe.recv()
            if op == "reserve":
                try:
                    reply = budget.reserve(args[0], stopped.is_set)
                except sqlite3.Error as exc:
                    reply = f"Could not record metered usage: {exc}"
            elif op == "refund":
                reply = budget.refund(*args)
            elif op == "external":
                external_count += 1
                external.set()
                reply = not budget.enabled
            elif op == "native":
                external_count -= 1
                if external_count == 0:
                    external.clear()
                reply = True
            pipe.send(reply)
    except (InterruptedError, EOFError, OSError):
        pass
    finally:
        pipe.close()
