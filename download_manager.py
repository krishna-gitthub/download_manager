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

#experiment2 code extension to download videos from platforms besides youtube
import yt_dlp

class DownloadManager:
    def __init__(self, logger: Logger, settings: SettingsManager):
        self.logger = logger
        self.settings = settings
        self.tasks = []
        self._lock = threading.Lock()

    #experiment2
    def add_download(self, url, dest_folder, file_name, segments, schedule_time, resolution="Best"):
            if not dest_folder:
                dest_folder = self.settings.default_download_dir
            os.makedirs(dest_folder, exist_ok=True)

            # --- [START CHANGE] Replaced the hardcoded list with smart detection ---
            is_video_site = False
            try:
                # We ask yt-dlp: "Do you know how to handle this URL?"
                # process=False means "don't actually download or process anything yet"
                with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
                    ydl.extract_info(url, download=False, process=False)
                    is_video_site = True
            except:
                # If yt-dlp raises an error, it's likely a standard file (PDF, EXE, ZIP)
                is_video_site = False

            if is_video_site:
                task_class = VideoDownloadTask
                self.logger.log(f"Video URL detected by yt-dlp. Using Video Downloader for: {url}")
            else:
                task_class = SegmentedDownloadTask
                # If the user pasted a video link but yt-dlp failed, this might download the HTML page.
                # But usually, this correctly falls back for standard files.
                self.logger.log(f"Standard URL detected. Using Segmented Downloader for: {url}")
            # --- [END CHANGE] ------------------------------------------------------

            # The rest of the logic remains exactly the same as your image
            task_args = {
                "url": url, "dest_folder": dest_folder, "file_name": file_name,
                "schedule_time": schedule_time, "logger": self.logger, "settings": self.settings
            }
            
            # Configure specific arguments based on the task type
            if task_class is SegmentedDownloadTask:
                task_args["num_segments"] = segments
            else:
                task_args["resolution"] = resolution

            task = task_class(**task_args)

            with self._lock:
                self.tasks.append(task)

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
