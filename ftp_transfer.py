"""Binary FTP metadata and bounded REST/RETR transfers."""
from contextlib import contextmanager
import ftplib
import re
from urllib.parse import unquote, urlsplit

import requests


class FTPResponse:
    def __init__(self, url):
        self.url = url
        self.history = []
        self.status_code = 200
        self.headers = {"Content-Type": "application/octet-stream"}
        self.data = None
        self.remaining = None
        self.at_eof = False

    def raise_for_status(self):
        pass  # FTP reply errors are raised by ftplib.

    def iter_content(self, chunk_size):
        while self.remaining is None or self.remaining > 0:
            count = chunk_size if self.remaining is None else min(chunk_size, self.remaining)
            data = self.data.recv(count)
            if not data:
                break
            if self.remaining is not None:
                self.remaining -= len(data)
            yield data
        if self.at_eof:
            self.data.close()
            self.connection.voidresp()


@contextmanager
def ftp_response(url, headers=None, *, metadata=False):
    parsed = urlsplit(url)
    path = unquote(parsed.path)
    if not path.rsplit("/", 1)[-1] or any(char in path for char in "\r\n\x00"):
        raise ValueError("Enter an FTP URL pointing to a file.")
    ftp = ftplib.FTP(timeout=20)
    result = FTPResponse(url)
    result.connection = ftp
    try:
        ftp.connect(parsed.hostname, parsed.port or 21)
        ftp.login(unquote(parsed.username or "anonymous"), unquote(parsed.password or ""))
        ftp.voidcmd("TYPE I")
        try:
            size = ftp.size(path)
        except ftplib.error_perm:
            size = None
        if size is not None:
            result.headers["Content-Length"] = str(size)
        try:
            modified = ftp.sendcmd("MDTM " + path)
            if size is not None and re.fullmatch(r"213 [0-9]{14}(?:\.[0-9]+)?", modified):
                result.headers["ETag"] = f'"ftp-{modified[4:]}-{size}"'
        except ftplib.error_perm:
            pass
        if metadata:
            try:
                ftp.sendcmd("REST 0")
            except ftplib.error_perm:
                result.headers["Accept-Ranges"] = "none"
        else:
            wanted = headers.get("If-Match")
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", headers.get("Range", ""))
            if wanted and wanted != result.headers.get("ETag"):
                result.status_code = 412
            elif match:
                start, end = map(int, match.groups())
                if size is None or end >= size:
                    result.status_code = 412
                else:
                    try:
                        result.data = ftp.transfercmd("RETR " + path, rest=start)
                    except ftplib.error_perm as exc:
                        if str(exc)[:3] not in ("500", "501", "502", "504"):
                            raise
                        # The caller will retry with a full transfer.
                    else:
                        result.status_code = 206
                        result.remaining = end - start + 1
                        result.at_eof = end == size - 1
                        result.headers.update({"Content-Length": str(result.remaining),
                                               "Content-Range": f"bytes {start}-{end}/{size}"})
            else:
                result.data = ftp.transfercmd("RETR " + path)
                result.at_eof = True
        yield result
    except (ftplib.error_temp, EOFError, TimeoutError, ConnectionError) as exc:
        raise requests.ConnectionError(f"FTP connection failed: {exc}") from exc
    finally:
        if result.data is not None:
            result.data.close()
        ftp.close()
