"""Binary FTP metadata and bounded REST/RETR transfers."""
from contextlib import contextmanager, ExitStack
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
            self.finish_data()

    def finish_data(self):
        if isinstance(self.data, ssl.SSLSocket):
            self.data.unwrap().close()
        self.data.close()
        self.connection.voidresp()
        self.completed = True


class FTPWorkerSession:
    """Keep one verified control connection per worker while the server allows it."""
    def __init__(self, url, limit=FTP_CONNECTION_LIMIT, cancelled=None):
        self.url, self.limit, self.cancelled = url, limit, cancelled
        self.parsed = urlsplit(url)
        self.path = unquote(self.parsed.path)
        if not self.parsed.hostname or not self.path.rsplit("/", 1)[-1] or any(c in self.path for c in "\r\n\x00"):
            raise ValueError("Enter an FTP URL pointing to a file.")
        self.port = self.parsed.port or (990 if self.parsed.scheme == "ftps" else 21)
        self.stack = ExitStack()
        self.ftp = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close(graceful=exc_type is None)

    def close(self, graceful=False):
        try:
            if self.ftp and graceful:
                try:
                    self.ftp.quit()
                except ftplib.all_errors:
                    pass
        finally:
            self.stack.close()
            self.ftp = None

    def connect(self):
        if self.ftp:
            return self.ftp
        parsed = self.parsed
        self.stack.enter_context(connection_slot(parsed.hostname, self.port, self.limit, self.cancelled))
        try:
            if parsed.scheme == "ftp":
                ftp = ftplib.FTP(timeout=20)
            else:
                client = ImplicitFTP_TLS if parsed.scheme == "ftps" else ftplib.FTP_TLS
                ftp = client(context=ssl.create_default_context(), timeout=20)
            self.stack.callback(ftp.close)
            ftp.connect(parsed.hostname, self.port)
            ftp.login(unquote(parsed.username or "anonymous"), unquote(parsed.password or ""))
            if isinstance(ftp, ftplib.FTP_TLS):
                ftp.prot_p()
            ftp.voidcmd("TYPE I")
            self.ftp = ftp
            return ftp
        except BaseException:
            self.close()
            raise

    @contextmanager
    def response(self, headers, metadata=False):
        path = self.path
        result = FTPResponse(self.url)
        try:
            ftp = self.connect()
            result.connection = ftp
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
            if result.data is not None and not result.completed:
                # A shortened REST range may end before remote EOF. Reuse the
                # login only after the server confirms a clean transfer reply.
                result.data.close()
                if self.cancelled and self.cancelled():
                    self.close()
                else:
                    try:
                        ftp.sock.settimeout(1)
                        ftp.voidresp()
                        ftp.sock.settimeout(ftp.timeout)
                    except ftplib.all_errors:
                        self.close()
        except (ftplib.error_temp, EOFError, TimeoutError, ConnectionError) as exc:
            self.close()
            raise requests.ConnectionError(f"FTP connection failed: {exc}") from exc
        except BaseException:
            self.close()
            raise
        finally:
            if result.data is not None:
                result.data.close()


@contextmanager
def ftp_response(url, headers=None, *, metadata=False, limit=FTP_CONNECTION_LIMIT, cancelled=None):
    with FTPWorkerSession(url, limit, cancelled) as session:
        with session.response(headers or {}, metadata) as result:
            yield result
