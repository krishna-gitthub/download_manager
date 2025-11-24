"""
segment.py – Represents a single segment in a segmented download.
"""
import os
import requests
import time

class Segment:
    def __init__(self, url, dest_folder, file_name, start, end, logger, settings):
        self.url = url
        self.start = start
        self.end = end
        self.logger = logger
        self.settings = settings
        
        # Properties for progress tracking
        self.downloaded = 0
        self.is_finished = False

        # Construct a unique temp path for this segment
        part_id = f"{start}-{end if end is not None else 'end'}"
        self.temp_path = os.path.join(dest_folder, f".{file_name}.part_{part_id}")

    def download(self, stop_event, pause_event):
        """Downloads this segment, supporting resume, stop, and pause."""
        if self.is_finished:
            return

        headers = {"User-Agent": self.settings.user_agent}
        
        # Check for existing part file to resume download
        if os.path.exists(self.temp_path):
            self.downloaded = os.path.getsize(self.temp_path)
        else:
            self.downloaded = 0

        # Set the Range header for segmented download
        # The range is inclusive, so we start from self.start + already_downloaded_bytes
        range_start = self.start + self.downloaded
        if self.end is not None:
            # If the segment is already fully downloaded, mark as finished and exit.
            if range_start > self.end:
                self.is_finished = True
                return
            headers["Range"] = f"bytes={range_start}-{self.end}"
        elif range_start > 0: # For single-segment downloads of unknown size
            headers["Range"] = f"bytes={range_start}-"

        try:
            with requests.get(self.url, headers=headers, stream=True, timeout=20) as r:
                r.raise_for_status()
                with open(self.temp_path, "ab") as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        if stop_event.is_set():
                            return # Exit immediately if stopped

                        # Busy-wait loop for pausing
                        while not pause_event.is_set():
                            if stop_event.is_set(): return
                            time.sleep(0.2)

                        if chunk:
                            f.write(chunk)
                            self.downloaded += len(chunk)
            
            # If we reach here, the download stream for this segment completed.
            self.is_finished = True

        except requests.RequestException as e:
            self.logger.error(f"Segment download error for {self.temp_path}: {e}")
        except IOError as e:
            self.logger.error(f"File write error for {self.temp_path}: {e}")
