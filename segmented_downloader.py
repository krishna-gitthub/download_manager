"""
segmented_downloader.py - Handles segmented HTTP/FTP downloads.
"""
import os
import threading
import time
import requests
from base_task import BaseDownloadTask
from segment import Segment

class SegmentedDownloadTask(BaseDownloadTask):
    def __init__(self, url, dest_folder, file_name, num_segments, schedule_time, logger, settings):
        super().__init__(url, dest_folder, file_name, schedule_time, logger, settings)
        self.num_segments = num_segments
        if not self.file_name:
            self.file_name = os.path.basename(self.url.split('?')[0])
        self._segments = []

    def start(self):
        self.update_status("Initializing")
        try:
            self._fetch_file_info()
            if self._stop_event.is_set(): return
            
            self._create_segments()
            self.update_status("Downloading")
            
            monitor_thread = threading.Thread(target=self._monitor_progress, daemon=True)
            monitor_thread.start()

            segment_threads = []
            for seg in self._segments:
                t = threading.Thread(target=seg.download, args=(self._stop_event, self._pause_event), daemon=True)
                segment_threads.append(t)
                t.start()
            
            for t in segment_threads:
                t.join() # Wait for all segments to finish or be stopped

            if not self._stop_event.is_set() and all(s.is_finished for s in self._segments):
                self._merge_segments()
                self.update_status("Completed")
                self.signals.finished.emit(self)
        except Exception as e:
            error_msg = f"Failed to start download: {e}"
            self.logger.log(error_msg)
            self.update_status("Error")
            self.signals.error.emit(self, error_msg)

    def _fetch_file_info(self):
        self.logger.log(f"Fetching file info for {self.url}")
        try:
            headers = {"User-Agent": self.settings.user_agent}
            with requests.head(self.url, headers=headers, allow_redirects=True, timeout=15) as r:
                r.raise_for_status()
                self.file_size = int(r.headers.get('content-length', 0))
                
                # Update filename if not provided and can be inferred
                if not self.file_name and 'content-disposition' in r.headers:
                    cd = r.headers['content-disposition']
                    fn = re.findall('filename="?(.+)"?', cd)
                    if fn:
                        self.file_name = fn[0]
                
                self.signals.file_info.emit(self, self.file_name, self.file_size or None, False)
                self.logger.log(f"File size: {self.file_size} bytes. Name: {self.file_name}")

        except requests.RequestException as e:
            self.logger.log(f"Could not get file size for {self.url}: {e}")
            raise IOError(f"Network error: {e}")

    def _create_segments(self):
        self._segments.clear()
        if self.file_size > 0 and self.num_segments > 1:
            part_size = self.file_size // self.num_segments
            for i in range(self.num_segments):
                start = i * part_size
                end = start + part_size - 1
                if i == self.num_segments - 1:
                    end = self.file_size - 1
                self._segments.append(Segment(self.url, self.dest_folder, self.file_name, start, end, self.logger, self.settings))
        else: # Download as a single part if size is unknown or 1 segment requested
            self._segments.append(Segment(self.url, self.dest_folder, self.file_name, 0, self.file_size -1 if self.file_size > 0 else None, self.logger, self.settings))

    def _monitor_progress(self):
        last_total = 0
        last_time = time.time()
        
        while self.status == "Downloading" and not self._stop_event.is_set():
            if self._pause_event.is_set():
                current_total = sum(s.downloaded for s in self._segments)
                
                now = time.time()
                elapsed = now - last_time
                if elapsed > 0:
                    speed = (current_total - last_total) / elapsed
                    speed_kbs = speed / 1024.0
                    
                    progress = int(current_total / self.file_size * 100) if self.file_size > 0 else 0
                    
                    remaining_bytes = self.file_size - current_total
                    eta_str = time.strftime("%H:%M:%S", time.gmtime(remaining_bytes / speed)) if speed > 0 else "N/A"

                    self.signals.progress.emit(self, progress, speed_kbs, eta_str)
                    
                    last_total = current_total
                    last_time = now
            
            time.sleep(1)

    def _merge_segments(self):
        self.update_status("Merging")
        final_path = os.path.join(self.dest_folder, self.file_name)
        self.final_filepath = final_path
        
        # Buffer size for merging (10MB is a good balance for disk I/O)
        MERGE_BUFFER = 10 * 1024 * 1024 

        try:
            with open(final_path, "wb") as out_file:
                sorted_segments = sorted(self._segments, key=lambda s: s.start)
                
                for seg in sorted_segments:
                    if os.path.exists(seg.temp_path):
                        with open(seg.temp_path, "rb") as in_file:
                            # Stream the copy process
                            while True:
                                chunk = in_file.read(MERGE_BUFFER)
                                if not chunk:
                                    break
                                out_file.write(chunk)
                        
                        # Only delete the part file after it has been safely merged
                        try:
                            os.remove(seg.temp_path)
                        except OSError:
                            pass # If file is locked, ignore (OS cleanup will handle it eventually)

            self.logger.log(f"Successfully merged segments for {self.file_name}")
            
        except IOError as e:
            error_msg = f"Error merging segments: {e}"
            self.logger.error(error_msg)
            self.update_status("Error")
            self.signals.error.emit(self, error_msg)
