"""Download one byte range, or one complete response when ranges are unavailable."""
import os
import re
import time

import requests


def check_file_response(response, filename):
    mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    if mime in ("text/html", "application/xhtml+xml"):
        attachment = response.headers.get("Content-Disposition", "").partition(";")[0].strip().lower()
        if attachment != "attachment" and not filename.lower().endswith((".htm", ".html", ".xhtml")):
            raise ValueError("This link returned a web page. Open it in your browser and use its Download button.")


class RangeIgnored(Exception):
    """The server returned a full response to a range request."""


class Segment:
    MAX_ATTEMPTS = 10

    def __init__(self, url, dest_folder, file_name, start, end, logger, settings,
                 file_size=None, etag=None, budget=None, limiter=None):
        self.file_name = file_name
        self.url = url
        self.start = start
        self.end = end
        self.logger = logger
        self.settings = settings
        self.etag = etag
        self.budget = budget
        self.limiter = limiter
        self.file_size = file_size
        self.ranged = end is not None
        self.downloaded = 0
        self.is_finished = False
        part_id = f"{start}-{end}" if self.ranged else "full"
        self.temp_path = os.path.join(dest_folder, f".{file_name}.part_{part_id}")

    def resume_offset(self):
        if self.ranged and os.path.isfile(self.temp_path):
            size = os.path.getsize(self.temp_path)
            if size <= self.end - self.start + 1:
                return size
        return 0

    def download(self, stop_event, pause_event, abort_event=None):
        def cancelled():
            return stop_event.is_set() or (abort_event is not None and abort_event.is_set())

        expected = self.end - self.start + 1 if self.ranged else self.file_size
        with requests.Session() as session:
            for attempt in range(self.MAX_ATTEMPTS):
                if cancelled():
                    return
                offset = self.resume_offset()
                if self.ranged and offset == expected:
                    self.downloaded = offset
                    self.is_finished = True
                    return

                headers = {"User-Agent": self.settings.user_agent, "Accept-Encoding": "identity"}
                first = self.start + offset
                if self.ranged:
                    headers["Range"] = f"bytes={first}-{self.end}"
                if self.etag:
                    headers["If-Match"] = self.etag
                try:
                    with session.get(self.url, headers=headers, stream=True, timeout=(10, 30)) as response:
                        if response.status_code == 412 or (self.etag and response.headers.get("ETag", self.etag) != self.etag):
                            raise ValueError("The remote file changed. Resume to download the new version.")
                        response.raise_for_status()
                        check_file_response(response, self.file_name)
                        if self.ranged and response.status_code == 200:
                            raise RangeIgnored()
                        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                            raise ValueError("Unexpected encoding for byte-counted download")
                        if self.ranged:
                            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""), re.I)
                            if response.status_code != 206 or not match:
                                raise ValueError("Missing or invalid Content-Range")
                            start, end, total = map(int, match.groups())
                            if (start, end) != (first, self.end) or total <= end or (self.file_size is not None and total != self.file_size):
                                raise ValueError("Server returned a different byte range or file size")
                        elif response.status_code != 200:
                            raise ValueError(f"Expected a full response, received HTTP {response.status_code}")

                        limit = expected
                        length = response.headers.get("Content-Length")
                        if length is not None:
                            announced = offset + int(length)
                            if expected is not None and announced != expected:
                                raise ValueError("Response length differs from the requested size")
                            limit = announced
                        self.downloaded = offset
                        self.file_size = limit if not self.ranged else self.file_size
                        with open(self.temp_path, "ab" if offset else "wb") as part:
                            if self.budget and not self.ranged and limit is not None:
                                # A GET can reveal a size that was absent from HEAD.
                                # A retry of a full response starts after truncating its old part.
                                self.budget.reserve(limit, "Downloading")
                            read_size = self.limiter.block_size(128 * 1024) if self.limiter else 128 * 1024
                            for chunk in response.iter_content(chunk_size=read_size):
                                while not pause_event.is_set() and not cancelled():
                                    time.sleep(0.1)
                                if cancelled():
                                    return
                                if limit is not None and self.downloaded + len(chunk) > limit:
                                    part.truncate(offset)
                                    raise ValueError("Response exceeds the expected byte count")
                                pos = 0
                                while pos < len(chunk):
                                    size = len(chunk) - pos
                                    if self.limiter:
                                        size = self.limiter.block_size(size)
                                        if not self.limiter.consume(size, cancelled):
                                            return
                                    if self.budget:
                                        if limit is None:
                                            self.budget.reserve(size, "Downloading")
                                        else:
                                            self.budget.before_write("Downloading")
                                    part.write(memoryview(chunk)[pos:pos + size])
                                    if self.budget:
                                        self.budget.written(size)
                                    pos += size
                                    self.downloaded += size
                        if limit is not None and self.downloaded != limit:
                            raise requests.ConnectionError("Transfer ended before the expected byte count")
                    self.is_finished = True
                    return
                except requests.RequestException as exc:
                    if isinstance(exc, requests.HTTPError) and 400 <= exc.response.status_code < 500:
                        raise
                    if attempt + 1 == self.MAX_ATTEMPTS:
                        raise
                    deadline = time.monotonic() + min(30, 2 ** attempt)
                    while not cancelled() and time.monotonic() < deadline:
                        time.sleep(0.1)
