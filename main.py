#!/usr/bin/env python3
"""
main.py – Entry point for the IDM Clone.
Run with: python main.py
"""

import sys
import traceback
import sqlite3
from PyQt5.QtWidgets import QApplication, QMessageBox
from main_window import IDMMainWindow

# Global exception hook to capture and display any unhandled exceptions.
def exception_hook(exctype, value, tb):
    """Logs any uncaught exception to the console."""
    traceback.print_exception(exctype, value, tb)
    print("Unhandled exception caught. Please check the console output.")
    input("Press Enter to exit...")
    sys.exit(1)

def main():
    sys.excepthook = exception_hook
    app = QApplication(sys.argv)
    try:
        window = IDMMainWindow()
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        QMessageBox.critical(None, "Cannot open download history", str(exc))
        return 1
    window.show()
    sys.exit(app.exec_())

if __name__ == "__main__":
    sys.exit(main())
