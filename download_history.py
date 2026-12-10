"""User-local download history. Only the GUI thread opens or writes the database."""
import json
import sqlite3
from pathlib import Path
from uuid import UUID

from PyQt5.QtCore import QLockFile
from app_paths import user_file


def history_path():
    return user_file("downloads.sqlite3")


class DownloadHistory:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = QLockFile(str(path) + ".lock")
        self.lock.setStaleLockTime(0)
        if not self.lock.tryLock():
            raise OSError(f"Cannot lock download history. Close any other running copy and check access to {path.parent}.")
        try:
            self.db = sqlite3.connect(path)
            self.db.execute("CREATE TABLE IF NOT EXISTS downloads (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS rejected_downloads (id TEXT, record TEXT, reason TEXT)")
            self.skipped = 0
            self.saved = dict(self.db.execute("SELECT id, record FROM downloads ORDER BY rowid"))
        except BaseException:
            self.close()
            raise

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
            self.db.execute("INSERT INTO rejected_downloads VALUES (?, ?, ?)", (task_id, self.saved[task_id], reason))
            self.db.execute("DELETE FROM downloads WHERE id IS ?", (task_id,))
        del self.saved[task_id]
        self.skipped += 1

    def save(self, records):
        current = {key: json.dumps(value, ensure_ascii=False) for key, value in records}
        updated = [(key, value) for key, value in current.items() if self.saved.get(key) != value]
        deleted = self.saved.keys() - current.keys()
        if updated or deleted:
            with self.db:
                self.db.executemany(
                    "INSERT INTO downloads VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET record=excluded.record",
                    updated,
                )
                self.db.executemany("DELETE FROM downloads WHERE id=?", [(key,) for key in deleted])
            self.saved = current

    def close(self):
        if getattr(self, "db", None) is not None:
            self.db.close()
            self.db = None
        self.lock.unlock()
