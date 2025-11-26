"""
video_downloader.py – Implements video downloading using yt-dlp.
Integrates with the GUI via signals and supports pause/resume/stop.
"""

import os
import time
import threading
import yt_dlp
from base_task import BaseDownloadTask

class VideoDownloadTask(BaseDownloadTask):
    def __init__(self, url, dest_folder, file_name, schedule_time, settings, logger, resolution="Best"):
        super().__init__(url, dest_folder, file_name, schedule_time, logger, settings)
        self.resolution = resolution

    def start(self):
        """Launches the download process in a separate thread."""
        thread = threading.Thread(target=self._run_download, daemon=True)
        thread.start()

    def _run_download(self):
        """The main download logic that runs in a background thread."""
        self.update_status("Initializing")
        
        # We generally want the output to be mp4, but we let yt-dlp handle the extension logic
        # based on the merge_output_format option below.
        if self.file_name:
            # We don't hardcode the extension here, allowing the merger to decide
            outtmpl = os.path.join(self.dest_folder, f"{self.file_name}.%(ext)s")
        else:
            outtmpl = os.path.join(self.dest_folder, '%(title)s.%(ext)s')

        ydl_opts = {
            'outtmpl': outtmpl,
            'progress_hooks': [self._progress_hook],
            'noplaylist': True,
            'logger': self.logger,
            'http_headers': {'User-Agent': self.settings.user_agent},
            'wait_for_video': True,
            'concurrent_fragment_downloads': 4,
            'retries': 10,
            'fragment_retries': 10,
            
            # --- NEW FIX: POST-PROCESS CONVERSION ---
            # This ensures the final file is ALWAYS an mp4, regardless of source format
            'merge_output_format': 'mp4', 
            # ----------------------------------------
        }

        # --- NEW FIX: RELAXED FORMAT SELECTION ---
        if self.resolution.lower() != "best":
            height = self.resolution.lower().replace("p", "")
            # We removed [ext=mp4]. We now ask for "Best video under X height + Best Audio"
            # yt-dlp will pick VP9 (WebM) if that's the only 1080p source, and FFmpeg will fix it later.
            ydl_opts['format'] = f'bestvideo[height<={height}]+bestaudio/best[height<={height}]'
        else:
            # Even for "Best", we prefer separate streams for max quality
            ydl_opts['format'] = 'bestvideo+bestaudio/best'
        # -----------------------------------------
            
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([self.url])

                if not self._stop_event.is_set() and self.status != "Error":
                     self.update_status("Completed")
                     self.signals.finished.emit(self)

        except yt_dlp.utils.DownloadError as e:
            if not self._stop_event.is_set():
                self.logger.error(f"yt-dlp error: {e}")
                self.update_status("Error")
                self.signals.error.emit(self, str(e))
        except Exception as e:
            if not self._stop_event.is_set():
                self.logger.error(f"An unexpected error occurred: {e}")
                self.update_status("Error")
                self.signals.error.emit(self, str(e))

    def _progress_hook(self, d):
        if self._stop_event.is_set():
            raise yt_dlp.utils.DownloadCancelled("Download stopped by user.")
        
        while not self._pause_event.is_set():
            time.sleep(0.5)
        
        # --- THIS LOGIC IS NOW CORRECTED ---
        # This block is crucial for capturing the final filename after merging.
        if d['status'] == 'finished':
            self.final_filepath = d.get('filename')
            self.signals.progress.emit(self, 100, 0, "00:00:00")
            if self.final_filepath:
                self.signals.file_info.emit(self, os.path.basename(self.final_filepath), self.file_size)
        
        # Using 'elif' is more efficient as the status can't be both 'finished' and 'downloading'.
        elif d['status'] == 'downloading':
            self.update_status("Downloading")
            total_bytes = d.get('total_bytes') or d.get('total_bytes_estimate')
            
            if not self.file_name: self.file_name = d.get('info_dict', {}).get('title', '')
            if not self.file_size and total_bytes:
                self.file_size = total_bytes
                clean_filename = d.get('info_dict', {}).get('filename')
                if clean_filename:
                    self.signals.file_info.emit(self, os.path.basename(clean_filename), self.file_size)

            if total_bytes and total_bytes > 0:
                downloaded_bytes = d.get('downloaded_bytes', 0)
                progress = int(downloaded_bytes / total_bytes * 100)
                speed_kbs = (d.get('speed') or 0) / 1024
                eta = d.get('eta', 0)
                eta_str = time.strftime("%H:%M:%S", time.gmtime(eta)) if eta else "N/A"
                self.signals.progress.emit(self, progress, speed_kbs, eta_str)
