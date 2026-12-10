"""
logger.py – Logs messages to a file and prints to the console.
"""

import logging
import sys
import os
import tempfile
from pathlib import Path
from url_privacy import public_url
from app_paths import user_file

class SafeFormatter(logging.Formatter):
    def format(self, record):
        return public_url(super().format(record))


def clean_existing_log(path):
    if not path.is_file():
        return
    temporary = None
    try:
        with path.open(encoding="utf-8", errors="surrogateescape", newline="") as source:
            # Most launches have nothing to migrate. Only write a new file on a match.
            if all(public_url(line) == line for line in source):
                return
            source.seek(0)
            with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8",
                                             errors="surrogateescape", newline="", delete=False) as target:
                temporary = Path(target.name)
                for line in source:
                    target.write(public_url(line))
        os.replace(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


class Logger:
    def __init__(self, log_file=None):
        # Get a named logger to prevent duplicate handlers if instantiated multiple times
        self.logger = logging.getLogger("IDMCloneLogger")
        self.logger.propagate = False
        self.logger.setLevel(logging.DEBUG) # Set base level to DEBUG to capture all messages
        
        # Add handlers only if they haven't been added before
        if not self.logger.handlers:
            # Configure file handler
            path = Path(log_file or user_file("idm_clone_log.txt"))
            clean_existing_log(path)
            file_handler = logging.FileHandler(path, mode='a', encoding='utf-8')
            file_handler.setFormatter(
                SafeFormatter("%(asctime)s [%(levelname)s] - %(message)s")
            )
            self.logger.addHandler(file_handler)

            # Configure console handler
            if sys.stdout is None:
                return
            console_handler = logging.StreamHandler(sys.stdout)
            # Only show INFO and above on the console to keep it clean
            console_handler.setLevel(logging.INFO) 
            console_handler.setFormatter(
                SafeFormatter("[%(levelname)s] - %(message)s")
            )
            self.logger.addHandler(console_handler)

    def debug(self, msg, *args, **kwargs):
        """Passes a debug message to the logger."""
        self.logger.debug(msg, *args, **kwargs)

    def info(self, msg, *args, **kwargs):
        """Passes an info message to the logger."""
        self.logger.info(msg, *args, **kwargs)

    def warning(self, msg, *args, **kwargs):
        """Passes a warning message to the logger."""
        self.logger.warning(msg, *args, **kwargs)

    def error(self, msg, *args, **kwargs):
        """Passes an error message to the logger."""
        self.logger.error(msg, *args, **kwargs)

    def log(self, message):
        """An alias for the info method for backward compatibility within our project."""
        self.info(message)
