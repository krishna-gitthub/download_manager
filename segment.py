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
        """Downloads this segment with optimized buffering."""
        if self.is_finished:
            return

        headers = {"User-Agent": self.settings.user_agent}
        
        # Resume logic
        if os.path.exists(self.temp_path):
            self.downloaded = os.path.getsize(self.temp_path)
        else:
            self.downloaded = 0

        range_start = self.start + self.downloaded
        if self.end is not None:
            if range_start > self.end:
                self.is_finished = True
                return
            headers["Range"] = f"bytes={range_start}-{self.end}"
        elif range_start > 0:
            headers["Range"] = f"bytes={range_start}-"

        # --- OPTIMIZATION SETTINGS ---
        CHUNK_SIZE = 131072  # 128KB network chunks (vs 8KB old)
        BUFFER_SIZE = 1024 * 1024  # 1MB Memory Buffer
        # -----------------------------

        try:
            # Use a Session for potentially better connection pooling
            with requests.Session() as s:
                with s.get(self.url, headers=headers, stream=True, timeout=20) as r:
                    r.raise_for_status()
                    
                    with open(self.temp_path, "ab") as f:
                        buffer = bytearray()
                        
                        for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                            if stop_event.is_set():
                                return 

                            while not pause_event.is_set():
                                if stop_event.is_set(): return
                                time.sleep(0.2)

                            if chunk:
                                buffer.extend(chunk)
                                self.downloaded += len(chunk)

                                # Only write to disk when buffer is full
                                if len(buffer) >= BUFFER_SIZE:
                                    f.write(buffer)
                                    buffer.clear()
                        
                        # Write any remaining data in the buffer at the end
                        if buffer:
                            f.write(buffer)
            
            self.is_finished = True

        except requests.RequestException as e:
            self.logger.error(f"Segment download error for {self.temp_path}: {e}")
        except IOError as e:
            self.logger.error(f"File write error for {self.temp_path}: {e}")
