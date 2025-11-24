"""
logger.py – Logs messages to a file and prints to the console.
"""

import logging
import sys

class Logger:
    def __init__(self, log_file="idm_clone_log.txt"):
        # Get a named logger to prevent duplicate handlers if instantiated multiple times
        self.logger = logging.getLogger("IDMCloneLogger")
        self.logger.setLevel(logging.DEBUG) # Set base level to DEBUG to capture all messages
        
        # Add handlers only if they haven't been added before
        if not self.logger.handlers:
            # Configure file handler
            file_handler = logging.FileHandler(log_file, mode='a', encoding='utf-8')
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] - %(message)s")
            )
            self.logger.addHandler(file_handler)

            # Configure console handler
            console_handler = logging.StreamHandler(sys.stdout)
            # Only show INFO and above on the console to keep it clean
            console_handler.setLevel(logging.INFO) 
            console_handler.setFormatter(
                logging.Formatter("[%(levelname)s] - %(message)s")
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
