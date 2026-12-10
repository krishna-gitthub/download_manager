"""
task_signals.py - Defines PyQt signals for thread-safe communication
from download tasks to the GUI.
"""

from PyQt5.QtCore import QObject, pyqtSignal

class TaskSignals(QObject):
    """
    Defines signals available from a running download task.
    """
    # Emits (task, progress_percent, speed_kbs, eta_str)
    progress = pyqtSignal(object, int, float, str)
    
    # Python integers keep byte counts above 2 GiB intact.
    merge_progress = pyqtSignal(object, object, object)

    # Emits (task, status_string)
    notice = pyqtSignal(object, str)
    status_changed = pyqtSignal(object, str)

    # Emits (task, file_name, file_size_bytes_or_None, estimated)
    file_info = pyqtSignal(object, str, object, bool)
    
    # Emits (task)
    finished = pyqtSignal(object)
    
    # Emits (task, error_message)
    error = pyqtSignal(object, str)
