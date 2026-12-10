"""
download_manager.py – Manages the list of downloads, scheduling, and task creation.
"""

import os
import threading
import datetime
from link_preview import inspect_link, is_youtube

from ftp_transfer import FTP_CONNECTION_LIMIT
from logger import Logger
from settings import SettingsManager, concurrency_limit
from url_privacy import account_tag, has_credentials, public_url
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
            try:
                self._restore_task(task_id, record)
            except (ValueError, TypeError, KeyError, OverflowError, OSError) as exc:
                self.history.reject(task_id, str(exc))
                self.logger.warning(f"Skipped invalid history entry {task_id}: {exc}")

    def _restore_task(self, task_id, record):
        for key in ("url", "folder", "requested", "name", "added", "status", "output"):
            if not isinstance(record[key], str) or "\x00" in record[key]:
                raise ValueError(f"Invalid {key}")
        if not record["folder"] or not record["url"]:
            raise ValueError("Missing destination or URL")
        for key in ("size", "received"):
            value = record.get(key)
            if value is not None and (type(value) is not int or not 0 <= value <= 2**63-1):
                raise ValueError(f"Invalid {key}")
        for key, default, low, high in (("progress", 0, -1, 100), ("limit_kib", 0, 0, 1048576),
                                         ("configured_kib", 1024, 1, 1048576), ("completion_delay", 10, 1, 86400)):
            value = record.get(key, default)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"Invalid {key}")
        if not isinstance(record.get("error_message", ""), str) or not isinstance(record.get("completion_action", "none"), str):
            raise ValueError("Invalid history text")
        if type(record["estimated"]) is not bool:
            raise ValueError("Invalid size estimate flag")
        if record["kind"] == "file" and (type(record["segments"]) is not int or not 1 <= record["segments"] <= 128
                                         or not isinstance(record.get("expected_sha256", ""), str)):
            raise ValueError("Invalid file options")
        if record["kind"] == "video" and not isinstance(record["resolution"], str):
            raise ValueError("Invalid video resolution")
        schedule = record["schedule"]
        if schedule is not None and not isinstance(schedule, str):
            raise ValueError("Invalid schedule")
        scheduled_at = datetime.datetime.fromisoformat(schedule) if schedule else None
        if record["status"] == "Scheduled" and scheduled_at is None:
            raise ValueError("Missing schedule")
        if scheduled_at and scheduled_at.tzinfo:
            scheduled_at = scheduled_at.astimezone().replace(tzinfo=None)
        args = dict(url=record["url"], dest_folder=record["folder"], file_name=record["requested"],
                    schedule_time=scheduled_at,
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
        task.needs_credentials = record.get("requires_credentials") is True
        task.saved_account = record.get("account_tag", "")
        if isinstance(task, SegmentedDownloadTask) and task.needs_credentials:
            try:
                task.clean_legacy_manifest()
            except OSError as exc:
                self.logger.warning(f"Could not clean saved transfer metadata for {task.display_url}: {exc}")
        task.date_added = datetime.datetime.fromisoformat(record["added"])
        task.file_size = record["size"]
        task.size_is_estimate = record["estimated"]
        task.final_filepath = record["output"]
        task.saved_progress = record["progress"]
        task.saved_received = record.get("received")
        task.speed_limiter.configured_kib = record.get("configured_kib", 1024)
        task.speed_limiter.set_limit(record.get("limit_kib", 0))
        task.completion_delay = max(1, min(86400, int(record.get("completion_delay", 10))))
        task.completion_action = record.get("completion_action", "none")
        task.error_message = record.get("error_message", "")
        if isinstance(task, VideoDownloadTask):
            task.downloaded_bytes = record["received"]
        status = record["status"]
        task.status = status if status in ("Scheduled", "Completed", "Error") else "Stopped"
        if task.needs_credentials and task.status == "Scheduled":
            task.status = "Stopped"
        self.tasks.append(task)

    def checkpoint(self, *, exclude=None):
        if self.history is None:
            return
        records = []
        for task in self.get_all_tasks():
            if task is exclude:
                continue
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
                version=1, kind="video" if video else "file", url=task.display_url, folder=task.dest_folder,
                requires_credentials=task.needs_credentials or has_credentials(task.url),
                account_tag=task.saved_account or account_tag(task.url, task.task_id),
                requested=task._requested_name, name=task.file_name, added=task.date_added.isoformat(),
                schedule=task.schedule_time.isoformat() if task.schedule_time else None,
                segments=None if video else task.num_segments, resolution=task.resolution if video else None,
                status=task.status, error_message=task.error_message, size=task.file_size, estimated=task.size_is_estimate,
                progress=progress, output=task.final_filepath,
                expected_sha256=None if video else task.expected_sha256,
                received=task.downloaded_bytes, limit_kib=task.speed_limiter.kib_per_second,
                configured_kib=task.speed_limiter.configured_kib,
                completion_action=task.completion_action, completion_delay=task.completion_delay,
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

    def preview_url(self, url):
        return inspect_link(url, self.settings.user_agent, ftp_limit=getattr(self.settings, "ftp_connections_per_host", FTP_CONNECTION_LIMIT))

    def classify_url(self, url):
        if is_youtube(url):
            return "video"
        if is_library_page(url):
            raise ValueError("Open this ChatGPT Library link in your signed-in browser.")
        return inspect_link(url, self.settings.user_agent, need_name=False,
                            ftp_limit=getattr(self.settings, "ftp_connections_per_host", FTP_CONNECTION_LIMIT)).kind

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
            self.logger.log(f"Using Video Downloader for: {public_url(url)}")
            task = VideoDownloadTask(**task_args, resolution=resolution if kind == "video" else "Best")
        else:
            self.logger.log(f"Using Segmented Downloader for: {public_url(url)}")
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
        limit = concurrency_limit(self.settings.max_concurrent_downloads)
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
            task.run_download()
        except Exception as exc:
            if not task._stop_event.is_set():
                task.fail(str(exc))
        finally:
            with self._lock:
                removed = task not in self.tasks
                if not removed:
                    self._active.remove(task)
                    self._dispatch()
            if removed:
                # Keep the worker active until its files are closed and removed.
                # Otherwise a simultaneous app exit can abandon cleanup.
                try:
                    task.discard_parts()
                except OSError as exc:
                    self.logger.warning(f"Could not clean up temporary files: {exc}")
                finally:
                    with self._lock:
                        self._active.remove(task)
                        self._dispatch()

    def get_all_tasks(self):
        with self._lock:
            return list(self.tasks)

    def remove_task(self, task, *, delete_file=False):
        if task not in self.get_all_tasks():
            return
        if delete_file and (task.status != "Completed" or not task.final_filepath):
            raise ValueError("This download has no recorded completed file.")

        # Commit the history change before stopping a transfer or unlinking its output.
        self.checkpoint(exclude=task)
        if delete_file:
            try:
                os.remove(task.final_filepath)
            except OSError:
                self.checkpoint()  # Keep the entry available for another attempt.
                raise
        with self._lock:
            self._stop(task)
            self.tasks.remove(task)
            cleanup = task not in self._active
        if cleanup:
            try:
                task.discard_parts()
            except OSError as exc:
                self.logger.error(f"Could not remove temporary parts: {exc}")

    def resume_task(self, task, authenticated_url=None):
        with self._lock:
            if task.status not in ("Error", "Stopped", "Paused"):
                return
            if task.needs_credentials:
                if not authenticated_url or not has_credentials(authenticated_url) or public_url(authenticated_url) != task.display_url:
                    raise ValueError("Enter the original URL with credentials for this download.")
                if task.saved_account and account_tag(authenticated_url, task.task_id) != task.saved_account:
                    raise ValueError("Use the same account that started this download.")
                task.url = authenticated_url
                task.needs_credentials = False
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
