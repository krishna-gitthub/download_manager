"""
download_manager.py – Manages the list of downloads, scheduling, and task creation.
"""

import os
import threading
import datetime
from urllib.parse import urlsplit

import requests
import yt_dlp
from file_metadata import disposition_name, inspect_response
from logger import Logger
from settings import SettingsManager
from segmented_downloader import SegmentedDownloadTask, is_library_page
from video_downloader import VideoDownloadTask


class DownloadManager:
    def __init__(self, logger: Logger, settings: SettingsManager):
        self.logger = logger
        self.settings = settings
        self.tasks = []
        self._pending = []
        self._active = set()
        self._lock = threading.Lock()

    def _is_video_url(self, url):
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        youtube_domains = ("youtube.com", "youtu.be", "youtube-nocookie.com")
        if any(host == domain or host.endswith("." + domain) for domain in youtube_domains):
            return True

        if is_library_page(url):
            return False

        headers = {"User-Agent": self.settings.user_agent, "Accept-Encoding": "identity"}
        try:
            with inspect_response(url, headers, for_routing=True) as response:
                if response.ok:
                    disposition = response.headers.get("Content-Disposition", "")
                    mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
                    if disposition.partition(";")[0].strip().lower() == "attachment" or disposition_name(disposition):
                        return False
                    if mime.startswith(("video/", "audio/")) or "mpegurl" in mime or mime == "application/dash+xml":
                        return True
                    if mime and mime not in ("text/html", "application/xhtml+xml"):
                        return False
        except requests.RequestException:
            pass

        # Generic extraction can return an arbitrary binary URL as "unknown_video".
        try:
            with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
                info = ydl.extract_info(url, download=False, process=False)
            if not info:
                return False
            if info.get("direct") and info.get("ext") in (None, "unknown_video"):
                return False
            return True
        except Exception:
            return False

    def add_download(self, url, dest_folder, file_name, segments, schedule_time,
                     resolution="Best", on_created=None):
        dest_folder = dest_folder or self.settings.default_download_dir
        os.makedirs(dest_folder, exist_ok=True)
        task_args = {
            "url": url, "dest_folder": dest_folder, "file_name": file_name,
            "schedule_time": schedule_time, "logger": self.logger, "settings": self.settings,
        }
        if self._is_video_url(url):
            self.logger.log(f"Using Video Downloader for: {url}")
            task = VideoDownloadTask(**task_args, resolution=resolution)
        else:
            self.logger.log(f"Using Segmented Downloader for: {url}")
            task = SegmentedDownloadTask(**task_args, num_segments=segments)

        with self._lock:
            self.tasks.append(task)
        if on_created is not None:
            on_created(task)
        if not schedule_time or schedule_time <= datetime.datetime.now():
            with self._lock:
                self._enqueue(task)
        else:
            task.update_status("Scheduled")
            self.logger.log(f"Download scheduled for {task.file_name} at {schedule_time}")
        return task

    def _enqueue(self, task):
        # Caller holds the manager lock. A stopped worker may still be unwinding.
        if task not in self.tasks or task in self._pending:
            return
        self._pending.append(task)
        task.update_status("Queued")
        self._dispatch()

    def _dispatch(self):
        limit = max(1, int(self.settings.max_concurrent_downloads))
        for task in self._pending.copy():
            if len(self._active) >= limit:
                break
            if task in self._active:
                continue
            self._pending.remove(task)
            self._active.add(task)
            task._stop_event.clear()
            task._pause_event.set()
            task.update_status("Initializing")
            threading.Thread(target=self._run_task, args=(task,), daemon=True).start()

    def _run_task(self, task):
        try:
            if isinstance(task, VideoDownloadTask):
                task.run_download()
            else:
                task.start()
        except Exception as exc:
            if not task._stop_event.is_set():
                task.update_status("Error")
                task.signals.error.emit(task, str(exc))
        finally:
            with self._lock:
                self._active.remove(task)
                removed = task not in self.tasks
                self._dispatch()
            if removed and isinstance(task, SegmentedDownloadTask):
                task.discard_parts()

    def get_all_tasks(self):
        with self._lock:
            return list(self.tasks)

    def remove_task(self, task):
        with self._lock:
            self._stop(task)
            if task in self.tasks:
                self.tasks.remove(task)
            cleanup = task not in self._active
        if cleanup and isinstance(task, SegmentedDownloadTask):
            task.discard_parts()

    def resume_task(self, task):
        with self._lock:
            if task.status == "Paused" and isinstance(task, VideoDownloadTask):
                task.resume()
            elif task.status in ("Error", "Stopped", "Paused"):
                self._enqueue(task)

    def _stop(self, task):
        if task in self._pending:
            self._pending.remove(task)
        task.stop()

    def stop_task(self, task, pause_only=False):
        with self._lock:
            if pause_only:
                task.pause()
            else:
                self._stop(task)

    def stop_all_tasks(self):
        with self._lock:
            for task in self.tasks:
                self._stop(task)

    def check_scheduled_downloads(self):
        now = datetime.datetime.now()
        with self._lock:
            for task in self.tasks:
                if task.status == "Scheduled" and task.schedule_time <= now:
                    self._enqueue(task)
