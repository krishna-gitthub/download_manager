"""
segmented_downloader.py - Handles segmented HTTP/FTP downloads.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import json
import hashlib
from ftp_transfer import is_ftp, FTP_CONNECTION_LIMIT, FTPWorkerSession
from disk_budget import DiskBudget
from uuid import uuid4
from file_metadata import inspect_response, suggested_name, publish_file
import shutil
import tempfile
import threading
import time
from pathlib import Path
import re
import requests
from size_display import format_eta
from base_task import BaseDownloadTask
from urllib.parse import urlsplit
from url_privacy import public_url, account_tag, has_credentials
from http_policy import http_date
from segment import IdentityChanged, RangeIgnored, Segment, check_file_response


def is_library_page(url):
    parsed = urlsplit(url)
    return (parsed.hostname or "").lower().rstrip(".") in ("chatgpt.com", "www.chatgpt.com") and parsed.path.rstrip("/") == "/library"


def normalize_sha256(value):
    digest = (value or "").strip().lower()
    if digest and not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Enter the 64 hexadecimal characters of the expected SHA-256, or leave it blank.")
    return digest


class SegmentedDownloadTask(BaseDownloadTask):
    def __init__(self, url, dest_folder, file_name, num_segments, schedule_time, logger, settings, expected_sha256=""):
        super().__init__(url, dest_folder, file_name, schedule_time, logger, settings)
        self.expected_sha256 = normalize_sha256(expected_sha256)
        self.resume_note = ""
        self.merge_counts = (0, 0)
        self.num_segments = num_segments
        self._requested_name = file_name
        if not self.file_name:
            self.file_name = os.path.basename(urlsplit(self.url).path)
        self.task_id = uuid4().hex
        self._budget = None
        self._segments = []
        self._run_lock = threading.Lock()
        self._attempt_stop = threading.Event()

    def pause(self):
        if self.status == "Downloading":
            self._attempt_stop.set()
            self._pause_event.clear()
            self.update_status("Paused")

    @property
    def _part_dir(self):
        return Path(self.dest_folder, ".download-" + self.task_id)

    def discard_parts(self):
        with self._run_lock:
            if self._part_dir.exists():
                shutil.rmtree(self._part_dir)

    def clean_legacy_manifest(self):
        folder = self._part_dir
        manifest = folder / "source.json"
        if folder.is_symlink() or manifest.is_symlink() or not manifest.is_file():
            return
        try:
            previous = json.loads(manifest.read_text(encoding="utf-8"))
        except (UnicodeError, ValueError):
            manifest.unlink()
            return
        if isinstance(previous, list) and previous and isinstance(previous[0], str) and has_credentials(previous[0]):
            if len(previous) != 5:
                manifest.unlink()
                return
            original_url = previous[0]
            previous[0] = public_url(original_url)
            previous.append(account_tag(original_url, self.task_id))
            self._write_manifest(manifest, previous)

    @staticmethod
    def _write_manifest(manifest, version):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=manifest.parent, mode="w", encoding="utf-8", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(version, handle)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(manifest)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)

    def _prepare_parts(self):
        # A partial file may outlive its Python process. Verify its origin before use.
        folder = self._part_dir
        manifest = folder / "source.json"
        version = [self.display_url, self._identity, self._expected_size, self.effective_segments, self.file_name]
        if has_credentials(self.url):
            version.append(account_tag(self.url, self.task_id))
        if folder.exists():
            try:
                previous = json.loads(manifest.read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                previous = None
            if self._identity and previous == version:
                return
            if isinstance(previous, list) and len(previous) >= 2 and previous[1] != self._identity:
                self._notify_restart("The remote file validator changed. Restarting from the beginning.")
            shutil.rmtree(folder)
        folder.mkdir()
        with manifest.open("x", encoding="utf-8") as handle:
            json.dump(version, handle)
            handle.flush()
            os.fsync(handle.fileno())

    def _notify_restart(self, message):
        self.resume_note = message
        self.logger.log(message)
        self.signals.notice.emit(self, message)

    def stop(self):
        super().stop()
        self._attempt_stop.set()

    def run_download(self):
        with self._run_lock:
            self._attempt_stop = threading.Event()
            if self._stop_event.is_set() or self.status in ("Paused", "Completed"):
                return
            self._run()

    # Direct file tasks also support the original synchronous entry point.
    start = run_download

    def _run(self):
        self.resume_note = ""
        monitor_done = threading.Event()
        self.update_status("Initializing")
        try:
            self._fetch_file_info()
            if self._attempt_stop.is_set(): return
            
            self._prepare_parts()
            self._budget = DiskBudget(self.dest_folder)
            self._create_segments()
            self._restore_ranges()
            # A full-response part cannot be resumed, including one left by a range fallback.
            Path(self._segment(0, None).temp_path).unlink(missing_ok=True)
            self._reserve_download_space()
            self.update_status("Downloading")
            
            monitor_thread = threading.Thread(target=self._monitor_progress, args=(monitor_done,), daemon=True)
            monitor_thread.start()

            try:
                self._download_parts()
            except RangeIgnored as exc:
                if self._attempt_stop.is_set():
                    return
                reason = "The remote file validator changed." if isinstance(exc, IdentityChanged) else "The server returned the full file to a range request."
                self._notify_restart(f"{reason} Restarting from the beginning with one full transfer.")
                for seg in self._segments:
                    Path(seg.temp_path).unlink(missing_ok=True)
                # A fresh full GET supplies its own size, including after an If-Range miss.
                self._expected_size = None
                self.file_size = 0
                self._etag = self._modified = None
                self._segments = [self._segment(0, None)]
                self._reserve_download_space()
                self._download_parts()

            if self._attempt_stop.is_set():
                return
            if len(self._segments) == 1:
                self._finish_single_part(self._segments[0])
            else:
                self._merge_segments()
            if not self.final_filepath:
                return
            try:
                shutil.rmtree(self._part_dir)
            except OSError as exc:
                self.logger.log(f"Could not remove temporary parts: {exc}")
            self.update_status("Completed")
            self.signals.finished.emit(self)
        except Exception as exc:
            if not self._attempt_stop.is_set():
                message = public_url(f"Download failed: {exc}")
                self.logger.error(message)
                self.fail(message)

        finally:
            monitor_done.set()
            if self._budget is not None:
                self._budget.release()

    def _reserve_download_space(self):
        if self._expected_size is None:
            return
        reusable = 0
        for seg in self._segments:
            seg.downloaded = seg.resume_offset()
            reusable += seg.downloaded
        required = self._expected_size - reusable
        if len(self._segments) > 1:
            self._budget.reserve(required + self._expected_size, "Downloading and merging")
        else:
            self._budget.reserve(required, "Downloading")

    def _restore_ranges(self):
        layout = self._part_dir / "ranges.json"
        if len(self._segments) < 2 or not layout.is_file():
            return
        try:
            rows = json.loads(layout.read_text(encoding="utf-8"))
            segments = []
            offset = 0
            for start, end, original_end in rows:
                if (any(type(n) is not int for n in (start, end, original_end))
                        or start != offset or not start <= end <= original_end < self.file_size):
                    raise ValueError("Invalid range layout")
                seg = self._segment(start, original_end)
                seg.end = end
                segments.append(seg)
                offset = end + 1
            if offset == self.file_size:
                self._segments = segments
        except (ValueError, TypeError):
            pass  # The static layout can still use any matching prefix parts.

    def _download_parts(self):
        abort = threading.Event()
        workers = min(len(self._segments), self.effective_segments)
        pending = list(reversed(self._segments))
        working = set()
        lock = threading.Lock()

        def take_work(previous):
            with lock:
                working.discard(previous)
                if self._attempt_stop.is_set() or abort.is_set():
                    return None
                if pending:
                    part = pending.pop()
                elif workers > 1 and working:
                    donor = max(working, key=lambda s: s.end - s.start + 1 - s.downloaded)
                    with donor.bounds:
                        remaining = donor.end - donor.start + 1 - donor.downloaded
                        if remaining < 1024 * 1024:
                            return None
                        middle = donor.end + 1 - remaining // 2
                        part = self._segment(middle, donor.end)
                        segments = sorted([*self._segments, part], key=lambda s: s.start)
                        rows = [[s.start, middle - 1 if s is donor else s.end, s.original_end] for s in segments]
                        self._write_manifest(self._part_dir / "ranges.json", rows)
                        donor.end = middle - 1
                        self._segments = segments
                else:
                    return None
                working.add(part)
                return part

        def worker():
            try:
                cancelled = lambda: self._attempt_stop.is_set() or abort.is_set()
                session = (FTPWorkerSession(self.url, getattr(self.settings, "ftp_connections_per_host", FTP_CONNECTION_LIMIT), cancelled)
                           if is_ftp(self.url) else requests.Session())
                with session:
                    part = take_work(None)
                    while part is not None:
                        part.download(self._attempt_stop, self._pause_event, abort, session)
                        part = take_work(part)
            except BaseException:
                abort.set()
                raise

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(worker) for _ in range(workers)]
            for future in as_completed(futures):
                future.result()

    def _fetch_file_info(self):
        if is_library_page(self.url):
            raise ValueError("Open this ChatGPT Library link in your signed-in browser and use Download to save the file.")
        self.logger.log(f"Fetching file info for {self.display_url}")
        try:
            headers = {"User-Agent": self.settings.user_agent, "Accept-Encoding": "identity"}
            with inspect_response(self.url, headers, need_name=not self._requested_name, cancel=self._attempt_stop,
                                  ftp_limit=getattr(self.settings, "ftp_connections_per_host", FTP_CONNECTION_LIMIT)) as r:
                r.raise_for_status()
                self.file_name = self._requested_name or suggested_name(r, self.url)
                check_file_response(r, self.file_name if self._requested_name else os.path.basename(urlsplit(self.url).path))
                tag = r.headers.get("ETag", "").strip()
                self._etag = tag if re.fullmatch(r'"[^"\s]*"', tag) else None
                modified = r.headers.get("Last-Modified")
                stamp, date = http_date(modified), http_date(r.headers.get("Date"))
                self._modified = modified if (not tag and stamp and date and (date - stamp).total_seconds() >= 60) else None
                self._identity = self._etag or self._modified or self.expected_sha256
                self._ranges_disabled = r.headers.get("Accept-Ranges", "").strip().lower() == "none"
                length = r.headers.get("Content-Length")
                self._expected_size = int(length) if length is not None else None
                self.file_size = self._expected_size or 0
                
                self.signals.file_info.emit(self, self.file_name, self.file_size or None, False)
                self.logger.log(f"File size: {self.file_size} bytes. Name: {self.file_name}")

        except requests.RequestException as e:
            self.logger.log(f"Could not get file size for {self.display_url}: {public_url(str(e))}")
            raise IOError(f"Network error: {e}")

    def _segment(self, start, end):
        return Segment(self.url, self._part_dir, self.file_name, start, end,
                       self.logger, self.settings, file_size=self._expected_size, etag=self._etag,
                       budget=self._budget, limiter=self.speed_limiter, modified=self._modified, bandwidth=self.bandwidth)

    @property
    def effective_segments(self):
        if is_ftp(self.url):
            return min(self.num_segments, getattr(self.settings, "ftp_connections_per_host", FTP_CONNECTION_LIMIT))
        return self.num_segments

    def _create_segments(self):
        count = min(self.effective_segments, self.file_size) if self._identity and not self._ranges_disabled else 0
        if count < 1:
            note = "Full transfer. Resume requires byte ranges, a known size, and a validator or expected SHA-256."
            self.resume_note = " ".join(filter(None, (self.resume_note, note)))
            self._segments = [self._segment(0, None)]
            return
        part_size = self.file_size // count
        self._segments = []
        for index in range(count):
            start = index * part_size
            end = self.file_size - 1 if index == count - 1 else start + part_size - 1
            self._segments.append(self._segment(start, end))

    def transfer_parts(self):
        return [(f"Segment {i}", s.downloaded, s.end - s.start + 1 if s.ranged else s.file_size, s.is_finished)
                for i, s in enumerate(self._segments, 1)]

    @property
    def downloaded_bytes(self):
        if self.status == "Completed":
            return self.file_size
        if self._segments:
            return sum(s.downloaded for s in self._segments)
        return self.saved_received

    def _monitor_progress(self, done):
        last_total = self.downloaded_bytes or 0
        last_time = time.monotonic()
        
        while not done.is_set() and not self._attempt_stop.is_set():
            if self.status == "Downloading" and self._pause_event.is_set():
                segments = self._segments
                if not self.file_size and len(segments) == 1 and segments[0].file_size:
                    self.file_size = segments[0].file_size
                    self.signals.file_info.emit(self, self.file_name, self.file_size, False)
                current_total = sum(s.downloaded for s in segments)
                
                now = time.monotonic()
                elapsed = now - last_time
                if elapsed > 0:
                    speed = max(0, current_total - last_total) / elapsed
                    speed_kbs = speed / 1024.0
                    
                    progress = int(current_total / self.file_size * 100) if self.file_size > 0 else -1
                    
                    remaining_bytes = self.file_size - current_total
                    eta_str = format_eta(remaining_bytes / speed) if speed > 0 and self.file_size and remaining_bytes >= 0 else "N/A"

                    self.signals.progress.emit(self, progress, speed_kbs, eta_str)
                    
                    last_total = current_total
                    last_time = now
            
            done.wait(1)

    def _finish_single_part(self, segment):
        path = Path(segment.temp_path)
        size = path.stat().st_size
        if not segment.is_finished or size != segment.downloaded:
            raise IOError("Downloaded part is incomplete or its size changed")
        if self._expected_size is not None and size != self._expected_size:
            raise IOError("Downloaded file size differs from expected size")
        if self.expected_sha256:
            self.update_status("Verifying")
            digest = hashlib.sha256()
            with path.open("rb") as part:
                while chunk := part.read(1024 * 1024):
                    if self._attempt_stop.is_set():
                        return
                    digest.update(chunk)
            self._check_digest(digest)
        if not self._attempt_stop.is_set():
            self._publish(path)

    def _merge_segments(self):
        total = sum(seg.downloaded for seg in self._segments)
        self.merge_counts = (0, total)
        self.update_status("Merging")
        self._budget.reserve(total, "Merging")
        digest = hashlib.sha256() if self.expected_sha256 else None
        copied = 0
        next_update = 0.0
        staging_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.dest_folder, delete=False) as merged:
                staging_path = merged.name
                for seg in self._segments:
                    if self._attempt_stop.is_set():
                        return
                    if not seg.is_finished:
                        raise IOError("Segment did not finish")
                    before = merged.tell()
                    with open(seg.temp_path, "rb") as part:
                        while chunk := part.read(1024 * 1024):
                            if self._attempt_stop.is_set():
                                return
                            self._budget.before_write("Merging")
                            merged.write(chunk)
                            self._budget.written(len(chunk))
                            if digest is not None:
                                digest.update(chunk)
                            copied += len(chunk)
                            now = time.monotonic()
                            if now >= next_update or copied == total:
                                self.merge_counts = (copied, total)
                                self.signals.merge_progress.emit(self, copied, total)
                                next_update = now + 0.2
                    if merged.tell() - before != seg.downloaded:
                        raise IOError("Segment size changed before merge")
            if self._expected_size is not None and os.path.getsize(staging_path) != self._expected_size:
                raise IOError("Merged file size differs from expected size")
            if self._attempt_stop.is_set():
                return
            self._check_digest(digest)
            self._publish(staging_path)
            staging_path = None
        finally:
            if staging_path is not None:
                os.remove(staging_path)

    def _check_digest(self, digest):
        if digest is not None and digest.hexdigest() != self.expected_sha256:
            # Invalidate these parts across restarts. A manual retry must fetch fresh bytes.
            (self._part_dir / "source.json").unlink(missing_ok=True)
            raise ValueError(f"SHA-256 mismatch.\nExpected: {self.expected_sha256}\n"
                             f"Received: {digest.hexdigest()}\n"
                             "Check the publisher’s hash. Resume will download a fresh copy.")

    def _publish(self, verified_path):
        target = Path(self.dest_folder, self.file_name)
        candidate = publish_file(verified_path, target)
        self.final_filepath = str(candidate)
        self.file_name = candidate.name
        self.file_size = candidate.stat().st_size
        self.signals.file_info.emit(self, self.file_name, self.file_size, False)
