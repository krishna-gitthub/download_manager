"""Run yt-dlp and its external tools in an independently cancellable process."""
import logging
import multiprocessing
import ntpath
import os
import signal
import subprocess
import threading
import time
from types import SimpleNamespace

from bandwidth import WorkerBudget, serve_budget
from url_privacy import public_url


class WorkerLogHandler(logging.Handler):
    def __init__(self, send):
        super().__init__()
        self.send = send

    def emit(self, record):
        self.send("log", record.levelname.lower(), public_url(self.format(record)))


def worker_main(channel, config, meter=None):
    if os.name != "nt":
        os.setsid()
    from PyQt5.QtCore import Qt
    from video_downloader import VideoDownloadTask
    url, staging, name, resolution, agent, initial_limit = config
    send_lock = threading.Lock()

    def send(*event):
        with send_lock:
            channel.send(event)

    worker_log = logging.Logger("yt-dlp", level=logging.DEBUG)
    worker_log.addHandler(WorkerLogHandler(send))
    task = VideoDownloadTask(url, staging, name, None, SimpleNamespace(user_agent=agent), worker_log, resolution)
    if meter is not None:
        task.bandwidth = WorkerBudget(meter)
    task.speed_limiter.set_limit(initial_limit)

    def listen():
        try:
            while True:
                task.speed_limiter.set_limit(channel.recv())
        except (EOFError, OSError):
            pass

    threading.Thread(target=listen, daemon=True).start()
    last_progress = 0.0

    def progress(_, percent, rate, eta):
        nonlocal last_progress
        now = time.monotonic()
        if now - last_progress >= 0.15 or percent >= 99:
            last_progress = now
            send("progress", percent, rate, eta, task.downloaded_bytes, task.transfer_parts())

    task.signals.progress.connect(progress, Qt.DirectConnection)
    task.signals.file_info.connect(lambda _, *fields: send("info", *fields), Qt.DirectConnection)
    task.signals.status_changed.connect(lambda _, state: send("status", state), Qt.DirectConnection)
    try:
        task._download_in_worker()
        if task.status != "Completed" or not task.final_filepath:
            raise IOError(task.error_message or "Video download produced no output.")
        send("finished", task.final_filepath, task.transfer_parts())
    except Exception as exc:
        send("error", public_url(str(exc)))
    finally:
        channel.close()
        if meter is not None:
            meter.close()


def windows_kill_tree(pid):
    import ctypes
    directory = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(directory, len(directory))
    if not 0 < length < len(directory):
        raise OSError("Cannot locate the Windows system directory.")
    env = os.environ.copy()
    if "SystemRoot" not in os.environ:
        env["SystemRoot"] = ntpath.dirname(directory.value)
    subprocess.run([ntpath.join(directory.value, "taskkill.exe"), "/PID", str(pid), "/T", "/F"],
                   env=env, capture_output=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)


def stop_worker(process, logger=None):
    if not process.is_alive():
        return
    if os.name == "nt":
        # Stop FFmpeg and fragment helpers as well as the Python worker.
        try:
            windows_kill_tree(process.pid)
        except (OSError, subprocess.SubprocessError) as exc:
            if logger and process.is_alive():
                logger.warning(f"Could not confirm that Windows stopped the entire video process tree: {exc}")
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # Cancellation may precede setsid() in the new interpreter.
    if process.is_alive():
        process.kill()
    process.join()


def run_worker(task, staging):
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    limit = task.speed_limiter.kib_per_second
    config = (task.url, str(staging), task._requested_name, task.resolution, task.settings.user_agent, limit)
    meter, remote = context.Pipe() if task.bandwidth is not None else (None, None)
    meter_done, external = threading.Event(), threading.Event()
    process = context.Process(target=worker_main, args=(child, config, remote))
    try:
        process.start()
        child.close()
        if remote is not None:
            remote.close()
            threading.Thread(target=serve_budget, args=(meter, task.bandwidth, meter_done, external), daemon=True).start()
        while not task._stop_event.is_set():
            if external.is_set() and task.bandwidth.enabled:
                raise IOError("Global limits are active. This stream requires an external network downloader.")
            if parent.poll(0.1):
                try:
                    event, *fields = parent.recv()
                except EOFError:
                    break
                if event == "error":
                    raise IOError(fields[0])
                if event == "finished":
                    path, task._worker_parts = fields
                    process.join(1)
                    return path
                if event == "log" and fields[0] in ("debug", "info", "warning", "error", "critical"):
                    level, message = fields
                    getattr(task.logger, "error" if level == "critical" else level)(message)
                elif event == "info":
                    task.file_name, task.file_size, task.size_is_estimate = fields
                    task.signals.file_info.emit(task, *fields)
                elif event == "progress":
                    pct, rate, eta, task.downloaded_bytes, task._worker_parts = fields
                    task.signals.progress.emit(task, pct, rate, eta)
                elif event == "status" and fields[0] in ("Downloading", "Merging"):
                    with task._state_lock:
                        if not task._stop_event.is_set():
                            task.update_status(fields[0])
            elif not process.is_alive():
                break
            if limit != task.speed_limiter.kib_per_second:
                limit = task.speed_limiter.kib_per_second
                parent.send(limit)
        if not task._stop_event.is_set():
            raise IOError("Video worker exited before publishing its output.")
    finally:
        meter_done.set()
        if remote is not None:
            remote.close()
            if process.pid is None:
                meter.close()
        if process.pid is not None:
            try:
                stop_worker(process, task.logger)
            finally:
                process.join(1)
                if not process.is_alive():
                    process.close()
        parent.close()
        child.close()
