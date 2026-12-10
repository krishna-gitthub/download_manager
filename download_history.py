"""GUI-owned job history with a separate connection for metered byte reservations."""
from contextlib import closing
import time
import json
import sqlite3
from pathlib import Path
from uuid import UUID

from PyQt5.QtCore import QLockFile
from app_paths import user_file
from url_privacy import public_url, safe_record


def history_path():
    return user_file("downloads.sqlite3")


class DownloadHistory:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path.resolve()
        self.lock = QLockFile(str(path) + ".lock")
        self.lock.setStaleLockTime(0)
        if not self.lock.tryLock():
            raise OSError(f"Cannot lock download history. Close any other running copy and check access to {path.parent}.")
        try:
            self.db = sqlite3.connect(path)
            self.db.execute("CREATE TABLE IF NOT EXISTS downloads (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS rejected_downloads (id TEXT, record TEXT, reason TEXT)")
            self.db.execute("PRAGMA secure_delete=ON")
            self._clean_legacy_records()
            self.db.execute("CREATE TABLE IF NOT EXISTS manager_state (id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS quota_usage (second INTEGER PRIMARY KEY, bytes INTEGER NOT NULL)")
            row = self.db.execute("SELECT data FROM manager_state WHERE id=1").fetchone()
            self.state_json = row[0] if row else "{}"
            self.skipped = 0
            self.saved = dict(self.db.execute("SELECT id, record FROM downloads ORDER BY rowid"))
        except BaseException:
            self.close()
            raise

    def quota_samples(self):
        return self.db.execute("SELECT second, bytes FROM quota_usage WHERE second > ? ORDER BY second",
                               (time.time() - 3600,)).fetchall()

    def write_quota(self, samples):
        # Workers never touch the GUI's SQLite connection. A grant is durable
        # before a metered read, including if the process dies between checkpoints.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany("INSERT OR REPLACE INTO quota_usage VALUES (?, ?)", samples)
            db.execute("DELETE FROM quota_usage WHERE second <= ?", (time.time() - 3600,))

    def _clean_legacy_records(self):
        def clean(task_id, data):
            if isinstance(data, bytes):
                text = data.decode("utf-8", errors="surrogateescape")
                sanitized = clean(task_id, text)
                return sanitized.encode("utf-8", errors="surrogateescape")
            if not isinstance(data, str):
                return data
            try:
                raw = json.loads(data)
            except (ValueError, RecursionError):
                return public_url(data)
            if isinstance(raw, dict):
                record = safe_record(raw, task_id)
                if record != raw:
                    return public_url(json.dumps(record))
            return public_url(data)

        with self.db:
            for table in ("downloads", "rejected_downloads"):
                for row, task_id, data in self.db.execute(f"SELECT rowid, id, record FROM {table}"):
                    safe = clean(task_id, data)
                    if safe != data:
                        self.db.execute(f"UPDATE {table} SET record=? WHERE rowid=?", (safe, row))
            for row, reason in self.db.execute("SELECT rowid, reason FROM rejected_downloads"):
                if isinstance(reason, str) and public_url(reason) != reason:
                    self.db.execute("UPDATE rejected_downloads SET reason=? WHERE rowid=?", (public_url(reason), row))

    def records(self):
        for task_id, data in list(self.saved.items()):
            try:
                if UUID(task_id).hex != task_id:
                    raise ValueError("Invalid task ID")
                record = json.loads(data)
                if not isinstance(record, dict) or record.get("version", 0) not in (0, 1):
                    raise ValueError("Unsupported history record version")
            except (AttributeError, ValueError, TypeError, UnicodeError, RecursionError) as exc:
                self.reject(task_id, str(exc))
                continue
            yield task_id, record

    def reject(self, task_id, reason):
        with self.db:
            self.db.execute("INSERT INTO rejected_downloads VALUES (?, ?, ?)", (task_id, self.saved[task_id], public_url(reason)))
            self.db.execute("DELETE FROM downloads WHERE id IS ?", (task_id,))
        del self.saved[task_id]
        self.skipped += 1

    def save(self, records, state=None):
        current = {key: json.dumps(safe_record(value, key), ensure_ascii=False) for key, value in records}
        updated = [(key, value) for key, value in current.items() if self.saved.get(key) != value]
        deleted = self.saved.keys() - current.keys()
        state_json = self.state_json if state is None else json.dumps(state)
        if updated or deleted or state_json != self.state_json:
            with self.db:
                self.db.executemany(
                    "INSERT INTO downloads VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET record=excluded.record",
                    updated,
                )
                if state_json != self.state_json:
                    self.db.execute("INSERT OR REPLACE INTO manager_state VALUES (1,?)", (state_json,))
                self.db.executemany("DELETE FROM downloads WHERE id=?", [(key,) for key in deleted])
            self.saved = current
            self.state_json = state_json

    def close(self):
        if getattr(self, "db", None) is not None:
            self.db.close()
            self.db = None
        self.lock.unlock()
