"""Run yt-dlp and its external tools in an independently cancellable process."""
import logging
import multiprocessing
import os
import signal
import subprocess
import threading
import time
from types import SimpleNamespace

from PyQt5.QtCore import Qt


def worker_main(channel, config):
    if os.name != "nt":
        os.setsid()
    from video_downloader import VideoDownloadTask
    url, staging, name, resolution, agent, initial_limit = config
    task = VideoDownloadTask(url, staging, name, None, SimpleNamespace(user_agent=agent),
                             logging.getLogger("yt-dlp"), resolution)
    task.speed_limiter.set_limit(initial_limit)
    send_lock = threading.Lock()

    def send(*event):
        with send_lock:
            channel.send(event)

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
        send("error", str(exc))
    finally:
        channel.close()


def stop_worker(process):
    if not process.is_alive():
        return
    if os.name == "nt":
        # Stop FFmpeg and fragment helpers as well as the Python worker.
        utility = os.path.join(os.environ["SystemRoot"], "System32", "taskkill.exe")
        try:
            subprocess.run([utility, "/PID", str(process.pid), "/T", "/F"],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
        finally:
            if process.is_alive():
                process.kill()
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
    process = context.Process(target=worker_main, args=(child, config))
    try:
        process.start()
        child.close()
        while not task._stop_event.is_set():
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
                if event == "info":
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
        if process.pid is not None:
            try:
                stop_worker(process)
            finally:
                process.join(1)
                if not process.is_alive():
                    process.close()
        parent.close()
        child.close()
