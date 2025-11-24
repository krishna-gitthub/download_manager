"""
download_manager.py – Manages the list of downloads, scheduling, and task creation.
"""

import os
import threading
import datetime
from logger import Logger
from settings import SettingsManager
from segmented_downloader import SegmentedDownloadTask
from video_downloader import VideoDownloadTask

class DownloadManager:
    def __init__(self, logger: Logger, settings: SettingsManager):
        self.logger = logger
        self.settings = settings
        self.tasks = []
        self._lock = threading.Lock()

    def add_download(self, url, dest_folder, file_name, segments, schedule_time, resolution="Best"):
        if not dest_folder:
            dest_folder = self.settings.default_download_dir
        os.makedirs(dest_folder, exist_ok=True)

        task_class = SegmentedDownloadTask
        if any(domain in url.lower() for domain in ["youtube.com", "youtu.be", "vimeo", "dailymotion"]):
            task_class = VideoDownloadTask
            self.logger.log(f"Video URL detected. Using Video Downloader for: {url}")
            
        task_args = {
            "url": url, "dest_folder": dest_folder, "file_name": file_name,
            "schedule_time": schedule_time, "logger": self.logger, "settings": self.settings
        }
        if task_class is SegmentedDownloadTask:
            task_args["num_segments"] = segments
        else:
            task_args["resolution"] = resolution

        task = task_class(**task_args)

        with self._lock:
            self.tasks.append(task)

        if not schedule_time or schedule_time <= datetime.datetime.now():
            # Start the download in a new thread to not block the GUI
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
