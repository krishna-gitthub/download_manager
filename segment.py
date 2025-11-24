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
        
        self.downloaded = 0
        self.is_finished = False

        # Construct a unique temp path for this segment
        part_id = f"{start}-{end if end is not None else 'end'}"
        self.temp_path = os.path.join(dest_folder, f".{file_name}.part_{part_id}")

    def download(self, stop_event, pause_event):
        """Downloads this segment with retry logic and buffering."""
        if self.is_finished:
            return

        # --- CORE SETTINGS ---
        MAX_RETRIES = 10
        RETRY_DELAY = 2      # Seconds to wait before first retry
        CHUNK_SIZE = 131072  # 128KB network chunks
        BUFFER_SIZE = 1024 * 1024 # 1MB Disk Buffer
        # ---------------------

        retries = 0
        
        while retries < MAX_RETRIES:
            if stop_event.is_set():
                return

            try:
                # 1. Setup Headers
                headers = {"User-Agent": self.settings.user_agent}
                
                # Check existing file size for Resume
                if os.path.exists(self.temp_path):
                    self.downloaded = os.path.getsize(self.temp_path)
                else:
                    self.downloaded = 0

                # Calculate Range
                range_start = self.start + self.downloaded
                if self.end is not None:
                    if range_start > self.end:
                        self.is_finished = True
                        return
                    headers["Range"] = f"bytes={range_start}-{self.end}"
                elif range_start > 0:
                    headers["Range"] = f"bytes={range_start}-"

                # 2. Start Request (Session is faster for retries)
                with requests.Session() as s:
                    # stream=True is critical. timeout=(connect, read)
                    with s.get(self.url, headers=headers, stream=True, timeout=(10, 30)) as r:
                        # 416 Range Not Satisfiable means we are done
                        if r.status_code == 416:
                            self.is_finished = True
                            return
                            
                        r.raise_for_status()
                        
                        with open(self.temp_path, "ab") as f:
                            buffer = bytearray()
                            
                            for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                                if stop_event.is_set():
                                    return 

                                # Pause Logic
                                while not pause_event.is_set():
                                    if stop_event.is_set(): return
                                    time.sleep(0.2)

                                if chunk:
                                    buffer.extend(chunk)
                                    self.downloaded += len(chunk)
                                    
                                    # Reset retries on successful data reception
                                    retries = 0 

                                    # Flush buffer to disk when full
                                    if len(buffer) >= BUFFER_SIZE:
                                        f.write(buffer)
                                        buffer.clear()
                            
                            # Write remaining buffer
                            if buffer:
                                f.write(buffer)
                
                # If we exit the loop naturally, we are finished
                self.is_finished = True
                return

            except (requests.RequestException, IOError) as e:
                retries += 1
                if stop_event.is_set():
                    return
                    
                if retries >= MAX_RETRIES:
                    self.logger.error(f"Segment failed after {MAX_RETRIES} retries: {self.temp_path} - Error: {e}")
                    raise e # Propagate error to the task manager
                else:
                    # Exponential Backoff: Wait 2s, then 4s, then 8s...
                    wait_time = RETRY_DELAY * (2 ** (retries - 1))
                    time.sleep(wait_time)
