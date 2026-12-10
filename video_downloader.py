"""
video_downloader.py – Implements video downloading using yt-dlp.
Integrates with the GUI via signals and supports pause/resume/stop.
"""

import os
from contextlib import contextmanager
from yt_dlp.downloader.external import ExternalFD
from pathlib import Path
from bandwidth import paced_read
from yt_dlp.downloader import get_suitable_downloader
from yt_dlp.downloader.http import HttpFD
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.downloader.dash import DashSegmentsFD
import shutil
from uuid import uuid4
from file_metadata import publish_file
from video_worker import run_worker
import threading
import yt_dlp
from yt_dlp.networking.common import Response
from yt_dlp.postprocessor.common import PostProcessor
from size_display import format_eta
from base_task import BaseDownloadTask

def video_format(resolution):
    if resolution.lower() == "best":
        return "bestvideo+bestaudio/best"
    height = resolution.lower().removesuffix("p")
    return f"bestvideo[height<={height}]+bestaudio/best[height<={height}]"


class MediaResponse(Response):
    """Pace native media reads, including reads by parallel fragment workers."""
    def __init__(self, response, task):
        super().__init__(response, response.url, response.headers, response.status,
                         response.reason, response.extensions)
        self.task = task
        length = response.headers.get("Content-Length", "")
        self.remaining = int(length) if length.isdecimal() and response.headers.get("Content-Encoding", "identity") == "identity" else None

    def read(self, amt=None):
        limiter = self.task.speed_limiter
        if amt is None or amt < 0:
            chunks = []
            while chunk := self.read(64 * 1024):
                chunks.append(chunk)
            return b"".join(chunks)
        if self.remaining == 0:
            return b""
        size = limiter.block_size(min(amt, self.remaining) if self.remaining is not None else amt)
        data = paced_read(self.fp.read, size, self.task.bandwidth, self.task._stop_event.is_set)
        if self.remaining is not None:
            self.remaining -= len(data)
        if not limiter.consume(len(data), self.task._stop_event.is_set):
            raise yt_dlp.utils.DownloadCancelled("Download stopped by user.")
        return data


@contextmanager
def guard_external_transfers(budget):
    # The pinned native HLS downloader may delegate to FFmpeg after parsing the
    # manifest. Intercept that handoff inside this isolated worker as well.
    original = ExternalFD.real_download
    def guarded(downloader, filename, info):
        try:
            if not budget.request(("external",)):
                raise ValueError("This stream requires an external downloader. Resume with global limits disabled.")
            return original(downloader, filename, info)
        finally:
            budget.request(("native",))
    if budget:
        ExternalFD.real_download = guarded
    try:
        yield
    finally:
        if budget:
            ExternalFD.real_download = original


class TransferYoutubeDL(yt_dlp.YoutubeDL):
    def dl(self, name, info, subtitle=False, test=False):
        budget = getattr(getattr(self, "media_task", None), "bandwidth", None)
        downloader = get_suitable_downloader(info, self.params, to_stdout=(name == "-"))
        external = budget and not issubclass(downloader, (HttpFD, HlsFD, DashSegmentsFD, ExternalFD))
        try:
            if external and not budget.request(("external",)):
                raise ValueError("This stream requires an external network downloader. Resume with global limits disabled.")
            return super().dl(name, info, subtitle, test)
        finally:
            if external:
                budget.request(("native",))

    def urlopen(self, request):
        response = super().urlopen(request)
        if (getattr(self, "media_task", None) is not None and isinstance(response, Response)
                and response.url.startswith(("http://", "https://", "ftp://", "ftps://"))):
            return MediaResponse(response, self.media_task)
        return response


class SelectedStreamsPP(PostProcessor):
    """Capture the formats selected for this output before the individual transfers."""

    def __init__(self, downloader, task):
        super().__init__(downloader)
        self.task = task

    def run(self, info):
        self._downloader.media_task = self.task
        self.task.set_selected_streams(info)
        return [], info


class VideoDownloadTask(BaseDownloadTask):
    def __init__(self, url, dest_folder, file_name, schedule_time, settings, logger, resolution="Best"):
        super().__init__(url, dest_folder, file_name, schedule_time, logger, settings)
        self.task_id = uuid4().hex
        self._state_lock = threading.RLock()
        self._worker_parts = None
        self.resolution = resolution
        self._requested_name = file_name
        self.file_size = None
        self.downloaded_bytes = 0
        self._finished_streams = set()
        self._stream_sizes = {}
        self._received = {}

    @property
    def _part_dir(self):
        return Path(self.dest_folder, ".video-" + self.task_id)

    def discard_parts(self):
        if self._part_dir.is_dir():
            shutil.rmtree(self._part_dir)

    def pause(self):
        with self._state_lock:
            if self.status == "Downloading":
                self._stop_event.set()
                self.update_status("Paused")

    def stop(self):
        with self._state_lock:
            if self.status != "Completed":
                super().stop()

    def run_download(self):
        if self._stop_event.is_set():
            return
        stage = self._part_dir
        stage.mkdir(parents=True, exist_ok=True)
        self._worker_parts = []
        try:
            result = run_worker(self, stage)
            with self._state_lock:
                if self._stop_event.is_set():
                    return
                path = Path(result)
                if path.parent.resolve() != stage.resolve() or path.is_symlink() or not path.is_file():
                    raise ValueError("Video output is outside this download's staging folder.")
                output = publish_file(path, Path(self.dest_folder, path.name))
                self._final_file(str(output))
                self.update_status("Completed")
                self.signals.finished.emit(self)
            try:
                self.discard_parts()
            except OSError as exc:
                self.logger.warning(f"Could not clean up video staging files: {exc}")
        except Exception as exc:
            if not self._stop_event.is_set():
                self.fail(str(exc))

    def _download_in_worker(self):
        if self._stop_event.is_set():
            return
        self.update_status("Initializing")
        
        # We generally want the output to be mp4, but we let yt-dlp handle the extension logic
        # based on the merge_output_format option below.
        if self._requested_name:
            # We don't hardcode the extension here, allowing the merger to decide
            outtmpl = self._requested_name.replace("%", "%%") + ".%(ext)s"
        else:
            outtmpl = '%(title)s.%(ext)s'

        ydl_opts = {
            'paths': {'home': self.dest_folder, 'temp': self.dest_folder},
            'outtmpl': outtmpl,
            'postprocessor_hooks': [self._postprocessor_hook],
            'format': video_format(self.resolution),
            'progress_hooks': [self._progress_hook],
            'post_hooks': [self._final_file],
            'noplaylist': True,
            'logger': self.logger,
            'noprogress': True,
            'http_headers': {'User-Agent': self.settings.user_agent},
            'hls_prefer_native': True,
            'concurrent_fragment_downloads': 4,
            'retries': 10,
            'fragment_retries': 10,
            
            # --- NEW FIX: POST-PROCESS CONVERSION ---
            # This ensures the final file is ALWAYS an mp4, regardless of source format
            'merge_output_format': 'mp4', 
            # ----------------------------------------
        }

        try:
            with guard_external_transfers(self.bandwidth), TransferYoutubeDL(ydl_opts) as ydl:
                ydl.add_post_processor(SelectedStreamsPP(ydl, self), when="before_dl")
                ydl.download([self.url])

                if not self._stop_event.is_set() and self.status != "Error":
                     self.update_status("Completed")
                     self.signals.finished.emit(self)

        except yt_dlp.utils.DownloadError as e:
            if not self._stop_event.is_set():
                self.logger.error(f"yt-dlp error: {e}")
                self.fail(str(e))
        except Exception as e:
            if not self._stop_event.is_set():
                self.logger.error(f"An unexpected error occurred: {e}")
                self.fail(str(e))

    def _postprocessor_hook(self, event):
        if event.get("status") == "started" and event.get("postprocessor") == "Merger":
            self.update_status("Merging")

    def set_selected_streams(self, info):
        self._finished_streams.clear()
        formats = info.get('requested_formats') or [info]
        self._stream_sizes = {
            fmt.get('format_id'): fmt.get('filesize') or fmt.get('filesize_approx')
            for fmt in formats
        }
        self._received = {}
        self.downloaded_bytes = 0
        self.final_filepath = ""
        self.file_name = self._requested_name or info.get('title') or info.get('id') or ""
        self._publish_total(force=True)

    def transfer_parts(self):
        if self._worker_parts is not None:
            return self._worker_parts
        return [(f"Stream {stream or '1'}", self._received.get(stream, 0), size, stream in self._finished_streams)
                for stream, size in self._stream_sizes.copy().items()]

    def _publish_total(self, force=False):
        sizes = self._stream_sizes.values()
        total = sum(sizes) if sizes and all(size and size > 0 for size in sizes) else None
        if force or total != self.file_size:
            self.file_size = total
            self.size_is_estimate = total is not None
            self.signals.file_info.emit(self, self.file_name, total, self.size_is_estimate)

    def _final_file(self, path):
        self.file_size = os.path.getsize(path)
        self.final_filepath = path
        self.file_name = os.path.basename(path)
        self.size_is_estimate = False
        self.downloaded_bytes = self.file_size
        self.signals.file_info.emit(self, self.file_name, self.file_size, False)
        self.signals.progress.emit(self, 100, 0, "00:00:00")

    def _progress_hook(self, event):
        while not self._pause_event.wait(0.5):
            if self._stop_event.is_set():
                break
        if self._stop_event.is_set():
            raise yt_dlp.utils.DownloadCancelled("Download stopped by user.")
        if event['status'] not in ('downloading', 'finished'):
            return

        self.update_status("Downloading")
        stream = event.get('info_dict', {}).get('format_id')
        total = event.get('total_bytes')
        received = event.get('downloaded_bytes')
        if event['status'] == 'finished':
            self._finished_streams.add(stream)
            total = total or received
            received = received or total
        if stream in self._stream_sizes and total:
            self._stream_sizes[stream] = total
            self._publish_total()
        if received is not None:
            self._received[stream] = received
        self.downloaded_bytes = sum(self._received.values())
        progress = -1
        if self.file_size:
            progress = min(99, int(100 * self.downloaded_bytes / self.file_size))
        speed = (event.get('speed') or 0) / 1024
        eta = event.get('eta')
        eta_str = format_eta(eta)
        self.signals.progress.emit(self, progress, speed, eta_str)
