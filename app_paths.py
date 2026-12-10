from pathlib import Path
from PyQt5.QtCore import QStandardPaths


def user_file(name):
    directory = Path(QStandardPaths.writableLocation(QStandardPaths.GenericDataLocation)) / "IDMClone"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / name
