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
            threading.Thread(target=task.start, daemon=True).start()
        else:
            task.update_status("Scheduled")
            self.logger.log(f"Download scheduled for {task.file_name} at {schedule_time}")
        return task

    def get_all_tasks(self):
        with self._lock:
            return list(self.tasks)

    def remove_task(self, task):
        task.stop()
        with self._lock:
            if task in self.tasks:
                self.tasks.remove(task)

    def resume_task(self, task):
        task.resume()

    def stop_task(self, task, pause_only=False):
        if pause_only:
            task.pause()
        else:
            task.stop()

    def stop_all_tasks(self):
        for task in self.get_all_tasks():
            self.stop_task(task)

    def check_scheduled_downloads(self):
        now = datetime.datetime.now()
        for task in self.get_all_tasks():
            if task.status == "Scheduled" and task.schedule_time and task.schedule_time <= now:
                self.logger.log(f"Starting scheduled download: {task.file_name}")
                threading.Thread(target=task.start, daemon=True).start()
