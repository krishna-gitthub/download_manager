"""
download_manager.py – Manages the list of downloads, scheduling, and task creation.
"""

import os
from uuid import uuid4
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
    def __init__(self, logger: Logger, settings: SettingsManager, history=None):
        self.logger = logger
        self.settings = settings
        self.tasks = []
        self._pending = []
        self._active = set()
        self._lock = threading.Lock()
        self._closing = False
        self.history = history
        if history is not None:
            self._restore_history()

    def _restore_history(self):
        for task_id, record in self.history.records():
            schedule = record["schedule"]
            args = dict(url=record["url"], dest_folder=record["folder"], file_name=record["requested"],
                        schedule_time=datetime.datetime.fromisoformat(schedule) if schedule else None,
                        logger=self.logger, settings=self.settings)
            if record["kind"] == "video":
                task = VideoDownloadTask(**args, resolution=record["resolution"])
            elif record["kind"] == "file":
                task = SegmentedDownloadTask(**args, num_segments=record["segments"],
                                             expected_sha256=record.get("expected_sha256", ""))
            else:
                raise ValueError("Unknown task type in download history")
            task.task_id = task_id
            task.file_name = record["name"]
            task.date_added = datetime.datetime.fromisoformat(record["added"])
            task.file_size = record["size"]
            task.size_is_estimate = record["estimated"]
            task.final_filepath = record["output"]
            task.saved_progress = record["progress"]
            task.error_message = record.get("error_message", "")
            if isinstance(task, VideoDownloadTask):
                task.downloaded_bytes = record["received"]
            status = record["status"]
            task.status = status if status in ("Scheduled", "Completed", "Error") else "Stopped"
            self.tasks.append(task)

    def checkpoint(self):
        if self.history is None:
            return
        records = []
        for task in self.get_all_tasks():
            video = isinstance(task, VideoDownloadTask)
            progress = getattr(task, "saved_progress", 0)
            if task.status == "Completed":
                progress = 100
            elif video and task.file_size and task.downloaded_bytes:
                progress = min(99, 100 * task.downloaded_bytes // task.file_size)
            elif not video and task.file_size and task._segments:
                received = sum(part.downloaded for part in task._segments)
                progress = min(99, 100 * received // task.file_size)
            records.append((task.task_id, dict(
                kind="video" if video else "file", url=task.url, folder=task.dest_folder,
                requested=task._requested_name, name=task.file_name, added=task.date_added.isoformat(),
                schedule=task.schedule_time.isoformat() if task.schedule_time else None,
                segments=None if video else task.num_segments, resolution=task.resolution if video else None,
                status=task.status, error_message=task.error_message, size=task.file_size, estimated=task.size_is_estimate,
                progress=progress, output=task.final_filepath,
                expected_sha256=None if video else task.expected_sha256,
                received=task.downloaded_bytes if video else None,
            )))
        self.history.save(records)

    def begin_shutdown(self):
        with self._lock:
            self._closing = True
            for task in self.tasks:
                if task.status not in ("Completed", "Scheduled", "Error", "Stopped"):
                    self._stop(task)
                elif task in self._active:
                    task._stop_event.set()

    def end_shutdown(self):
        with self._lock:
            self._closing = False

    def workers_finished(self):
        with self._lock:
            return not self._active

    def classify_url(self, url):
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        youtube_domains = ("youtube.com", "youtu.be", "youtube-nocookie.com")
        if any(host == domain or host.endswith("." + domain) for domain in youtube_domains):
            return "video"

        if is_library_page(url):
            return "file"

        fallback = "file"
        headers = {"User-Agent": self.settings.user_agent, "Accept-Encoding": "identity"}
        try:
            with inspect_response(url, headers, for_routing=True) as response:
                if response.ok:
                    disposition = response.headers.get("Content-Disposition", "")
                    mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
                    if disposition.partition(";")[0].strip().lower() == "attachment" or disposition_name(disposition):
                        return "file"
                    if "mpegurl" in mime or mime == "application/dash+xml":
                        fallback = "media"
                    elif mime.startswith(("video/", "audio/")):
                        return "media"  # One encoded file, with no selectable resolution.
                    elif mime and mime not in ("text/html", "application/xhtml+xml"):
                        return "file"
        except requests.RequestException:
            pass

        # Generic extraction can return an arbitrary binary URL as "unknown_video".
        try:
            with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
                info = ydl.extract_info(url, download=False, process=False)
            if not info or (info.get("direct") and info.get("ext") in (None, "unknown_video")):
                return fallback
            heights = {fmt["height"] for fmt in info.get("formats") or []
                       if fmt.get("height") and fmt.get("vcodec") != "none"}
            return "video" if len(heights) > 1 else "media"
        except Exception:
            return fallback

    def add_download(self, url, dest_folder, file_name, segments, schedule_time,
                     resolution="Best", on_created=None, expected_sha256="", download_kind=None):
        dest_folder = os.path.abspath(dest_folder or self.settings.default_download_dir)
        os.makedirs(dest_folder, exist_ok=True)
        task_args = {
            "url": url, "dest_folder": dest_folder, "file_name": file_name,
            "schedule_time": schedule_time, "logger": self.logger, "settings": self.settings,
        }
        kind = download_kind or self.classify_url(url)
        if kind in ("video", "media"):
            if expected_sha256 and expected_sha256.strip():
                raise ValueError("SHA-256 verification is available for direct file downloads only.")
            self.logger.log(f"Using Video Downloader for: {url}")
            task = VideoDownloadTask(**task_args, resolution=resolution if kind == "video" else "Best")
            task.task_id = uuid4().hex
        else:
            self.logger.log(f"Using Segmented Downloader for: {url}")
            task = SegmentedDownloadTask(**task_args, num_segments=segments, expected_sha256=expected_sha256)

        scheduled = schedule_time and schedule_time > datetime.datetime.now()
        if scheduled:
            task.update_status("Scheduled")
        with self._lock:
            self.tasks.append(task)
        try:
            self.checkpoint()
        except Exception:
            with self._lock:
                self.tasks.remove(task)
            raise
        if on_created is not None:
            on_created(task)
        if scheduled:
            self.logger.log(f"Download scheduled for {task.file_name} at {schedule_time}")
        else:
            with self._lock:
                self._enqueue(task)
        return task

    def _enqueue(self, task):
        # Caller holds the manager lock. A stopped worker may still be unwinding.
        if task not in self.tasks or task in self._pending:
            return
        self._pending.append(task)
        task.update_status("Queued")
        self._dispatch()

    def _dispatch(self):
        if self._closing:
            return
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
                task.fail(str(exc))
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
            if task not in self.tasks:
                return
            self._stop(task)
            index = self.tasks.index(task)
            self.tasks.pop(index)
            cleanup = task not in self._active
        try:
            self.checkpoint()
        except Exception:
            with self._lock:
                self.tasks.insert(index, task)
            raise
        if cleanup and isinstance(task, SegmentedDownloadTask):
            try:
                task.discard_parts()
            except OSError as exc:
                self.logger.error(f"Could not remove temporary parts: {exc}")

    def resume_task(self, task):
        with self._lock:
            if task.status == "Paused" and isinstance(task, VideoDownloadTask):
                task.resume()
            elif task.status in ("Error", "Stopped", "Paused"):
                self._enqueue(task)

    def _stop(self, task):
        if task in self._pending:
            self._pending.remove(task)
        if task.status != "Completed":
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
