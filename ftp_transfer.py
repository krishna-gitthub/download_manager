"""Binary FTP metadata and bounded REST/RETR transfers."""
from contextlib import contextmanager
import ftplib
import re
import socket
import ssl
import threading
from urllib.parse import unquote, urlsplit

import requests


FTP_CONNECTION_LIMIT = 2
_connections = {}
_connection_changed = threading.Condition()


def is_ftp(url):
    return urlsplit(url).scheme in ("ftp", "ftps", "ftp+tls")


@contextmanager
def connection_slot(host, port, limit, cancelled):
    key = (host.lower().rstrip("."), port)
    with _connection_changed:
        while _connections.get(key, 0) >= limit:
            if cancelled and cancelled():
                raise InterruptedError("Download stopped.")
            _connection_changed.wait(0.1)
        if cancelled and cancelled():
            raise InterruptedError("Download stopped.")
        _connections[key] = _connections.get(key, 0) + 1
    try:
        yield
    finally:
        with _connection_changed:
            _connections[key] -= 1
            if not _connections[key]:
                del _connections[key]
            _connection_changed.notify_all()


class ImplicitFTP_TLS(ftplib.FTP_TLS):
    """Implicit FTPS negotiates TLS before reading the server greeting."""
    def connect(self, host, port):
        self.host, self.port = host, port
        raw = socket.create_connection((host, port), self.timeout, self.source_address)
        try:
            self.sock = self.context.wrap_socket(raw, server_hostname=host)
        finally:
            raw.close()
        self.af = self.sock.family
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome


class FTPResponse:
    def __init__(self, url):
        self.url = url
        self.history = []
        self.status_code = 200
        self.headers = {"Content-Type": "application/octet-stream"}
        self.data = None
        self.remaining = None
        self.at_eof = False
        self.completed = False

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
            if isinstance(self.data, ssl.SSLSocket):
                self.data.unwrap().close()
            self.data.close()
            self.connection.voidresp()
            self.completed = True


@contextmanager
def ftp_response(url, headers=None, *, metadata=False, limit=FTP_CONNECTION_LIMIT, cancelled=None):
    parsed = urlsplit(url)
    if not parsed.hostname:
        raise ValueError("Enter an FTP host.")
    port = parsed.port or (990 if parsed.scheme == "ftps" else 21)
    with connection_slot(parsed.hostname, port, limit, cancelled):
        with _transfer(url, headers or {}, metadata, port) as result:
            yield result


@contextmanager
def _transfer(url, headers, metadata, port):
    parsed = urlsplit(url)
    path = unquote(parsed.path)
    if not path.rsplit("/", 1)[-1] or any(char in path for char in "\r\n\x00"):
        raise ValueError("Enter an FTP URL pointing to a file.")
    if parsed.scheme == "ftp":
        ftp = ftplib.FTP(timeout=20)
    else:
        client = ImplicitFTP_TLS if parsed.scheme == "ftps" else ftplib.FTP_TLS
        ftp = client(context=ssl.create_default_context(), timeout=20)
    result = FTPResponse(url)
    result.connection = ftp
    try:
        ftp.connect(parsed.hostname, port)
        ftp.login(unquote(parsed.username or "anonymous"), unquote(parsed.password or ""))
        if isinstance(ftp, ftplib.FTP_TLS):
            ftp.prot_p()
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
        if metadata or result.completed:
            # Wait for the server to release this login before handing out the slot.
            try:
                ftp.quit()
            except ftplib.all_errors:
                pass
    except (ftplib.error_temp, EOFError, TimeoutError, ConnectionError) as exc:
        raise requests.ConnectionError(f"FTP connection failed: {exc}") from exc
    finally:
        if result.data is not None:
            result.data.close()
        ftp.close()
