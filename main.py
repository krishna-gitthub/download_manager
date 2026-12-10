#!/usr/bin/env python3
"""
main.py – Entry point for the IDM Clone.
Run with: python main.py
"""

import sys
import logging
import multiprocessing
import sqlite3


# Global exception hook to capture and display any unhandled exceptions.
def exception_hook(exctype, value, tb):
    logging.getLogger("IDMCloneLogger").error("Unhandled application error", exc_info=(exctype, value, tb))
    from PyQt5.QtWidgets import QApplication
    window = QApplication.activeWindow()
    if window and hasattr(window, "statusBar"):
        window.statusBar().showMessage("An unexpected error occurred. See the download manager log.", 15000)

def main():
    from PyQt5.QtWidgets import QApplication, QMessageBox
    from main_window import IDMMainWindow
    sys.excepthook = exception_hook
    app = QApplication(sys.argv)
    try:
        window = IDMMainWindow()
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        QMessageBox.critical(None, "Cannot open download history", str(exc))
        return 1
    window.show()
    return app.exec_()

if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
