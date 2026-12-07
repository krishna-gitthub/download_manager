"""User-local download history. Only the GUI thread opens or writes the database."""
import json
import sqlite3
from pathlib import Path
from uuid import UUID

from PyQt5.QtCore import QLockFile, QStandardPaths


def history_path():
    base = QStandardPaths.writableLocation(QStandardPaths.GenericDataLocation)
    return Path(base) / "IDMClone" / "downloads.sqlite3"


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
            self.saved = dict(self.db.execute("SELECT id, record FROM downloads ORDER BY rowid"))
        except BaseException:
            self.close()
            raise

    def records(self):
        for task_id, data in self.saved.items():
            if UUID(task_id).hex != task_id:
                raise ValueError("Invalid task ID in download history")
            yield task_id, json.loads(data)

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
