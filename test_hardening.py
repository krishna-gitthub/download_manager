"""Integration coverage for credential storage, secure FTP and worker diagnostics."""
import ctypes
import datetime
import hashlib
import json
import logging
import multiprocessing
import os
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from pyftpdlib.authorizers import DummyAuthorizer
from pyftpdlib.handlers import TLS_FTPHandler
from pyftpdlib.ioloop import IOLoop
from pyftpdlib.servers import FTPServer

from download_history import DownloadHistory
from download_manager import DownloadManager
from file_metadata import metadata_request
from http_policy import ServerCooldown
from ftp_transfer import ftp_response
from link_preview import inspect_link
from logger import Logger
from segmented_downloader import SegmentedDownloadTask
from settings import SettingsManager
from url_privacy import public_url
from video_worker import WorkerLogHandler, stop_worker


class PrivateTransferTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_history_log_and_staging_migrate_and_require_credentials(self):
        raw = "ftp://bob:p%40ss@[::1]:2121/f.bin"
        safe = "ftp://[::1]:2121/f.bin"
        self.assertEqual(public_url(raw), safe)
        log_path = self.root / "client.log"
        log_path.write_text(f"Old transfer {raw}\n", encoding="utf-8")
        with patch("logger.logging.getLogger", return_value=logging.Logger("test")), patch("logger.sys.stdout", None):
            logger = Logger(log_path)
        for handler in logger.logger.handlers:
            self.addCleanup(handler.close)
        try:
            raise ValueError(raw)
        except ValueError:
            logger.error("Cannot fetch %s", raw, exc_info=True)
        db_path = self.root / "history.sqlite3"
        history = DownloadHistory(db_path)
        self.addCleanup(history.close)
        settings = SimpleNamespace(max_concurrent_downloads=1, user_agent="test")
        manager = DownloadManager(logger, settings, history)
        later = datetime.datetime.now() + datetime.timedelta(days=1)
        task = manager.add_download(raw, str(self.root), "f.bin", 2, later, download_kind="file")
        task._identity, task._expected_size = '"v1"', 10
        task._prepare_parts()
        manifest = task._part_dir / "source.json"
        self.assertEqual(json.loads(manifest.read_text())[0], safe)
        record = json.loads(history.saved[task.task_id])
        self.assertTrue(record["requires_credentials"])
        for source in (history.saved[task.task_id], log_path.read_text(), manifest.read_text()):
            self.assertNotIn("bob", source)
            self.assertNotIn("p%40ss", source)
        history.close()
        record.pop("requires_credentials")
        record.pop("account_tag")
        record.update(url=raw, error_message=f"Could not fetch {raw}")
        manifest.write_text(json.dumps([raw, '"v1"', 10, 2, "f.bin"]))
        with sqlite3.connect(db_path) as db:
            db.execute("UPDATE downloads SET record=?", (json.dumps(record),))
            db.execute("INSERT INTO rejected_downloads VALUES (?, ?, ?)", ("bad", f"corrupt {raw}", raw))
        history = DownloadHistory(db_path)
        self.addCleanup(history.close)
        manager = DownloadManager(logger, settings, history)
        restored, = manager.tasks
        self.assertEqual((restored.status, restored.url), ("Stopped", safe))
        self.assertTrue(restored.needs_credentials)
        self.assertEqual(json.loads(manifest.read_text())[0], safe)
        self.assertNotIn("p%40ss", manifest.read_text())
        self.assertNotIn("bob", "".join(history.db.iterdump()))
        with patch.object(manager, "_enqueue") as enqueue:
            manager.check_scheduled_downloads()
            for url in (None, raw.replace("bob", "mary"), raw.replace("f.bin", "other.bin")):
                with self.assertRaises(ValueError):
                    manager.resume_task(restored, url)
            enqueue.assert_not_called()
            manager.resume_task(restored, raw)
            enqueue.assert_called_once_with(restored)
        self.assertEqual(restored.url, raw)
        restored._identity, restored._expected_size = '"v1"', 10
        part = manifest.parent / ".f.bin.part_0-4"
        part.write_bytes(b"123")
        restored._prepare_parts()
        self.assertEqual(part.read_bytes(), b"123")
        manager.checkpoint()
        self.assertNotIn("p%40ss", "".join(history.db.iterdump()))

    def test_invalid_concurrency_dispatches_with_default(self):
        config = self.root / "settings.json"
        for value, expected in [("abc", 4), ({}, 4), (True, 4), (None, 4), ("3", 3), (0, 1), (500, 128)]:
            config.write_text(json.dumps({"max_concurrent_downloads": value}))
            settings = SettingsManager(config)
            self.assertEqual(settings.max_concurrent_downloads, expected)
        settings.max_concurrent_downloads = "broken"
        manager = DownloadManager(Mock(), settings)
        with patch.object(SegmentedDownloadTask, "run_download", autospec=True) as run:
            task = manager.add_download("http://example.invalid/f.bin", str(self.root), "", 1, None, download_kind="file")
            for _ in range(100):
                if manager.workers_finished():
                    break
                time.sleep(.01)
            run.assert_called_once_with(task)
            self.assertTrue(manager.workers_finished())

    def test_metadata_returns_cooldown_even_on_last_attempt(self):
        immediate = Mock(status_code=503, headers={"Retry-After": "0"})
        cooldown = Mock(status_code=429, headers={"Retry-After": "120"})
        request = Mock(side_effect=[immediate, immediate, cooldown])
        with self.assertRaisesRegex(ServerCooldown, "120 seconds") as raised:
            metadata_request(request, "https://example.invalid/f.bin")
        self.assertIs(raised.exception.response, cooldown)
        cooldown.close.assert_called_once()

    def test_worker_forwards_diagnostics_with_original_levels(self):
        send = Mock()
        logger = logging.Logger("yt-dlp", logging.DEBUG)
        logger.addHandler(WorkerLogHandler(send))
        for level in ("debug", "warning", "error"):
            getattr(logger, level)("extractor %s", "https://user:secret@localhost/video")
            send.assert_called_with("log", level, "extractor https://localhost/video")

    def test_windows_invocation_uses_system_directory_and_hides_console(self):
        from video_worker import windows_kill_tree

        def system_directory(buffer, capacity):
            buffer.value = r"C:\Windows\System32"
            return len(buffer.value)

        kernel = SimpleNamespace(GetSystemDirectoryW=system_directory)
        with patch.dict(os.environ, clear=True), patch("ctypes.windll", SimpleNamespace(kernel32=kernel), create=True), \
                patch("subprocess.CREATE_NO_WINDOW", 0x08000000, create=True), patch("subprocess.run") as run:
            windows_kill_tree(42)
        self.assertEqual(run.call_args.args[0], [r"C:\Windows\System32\taskkill.exe", "/PID", "42", "/T", "/F"])
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)
        self.assertEqual(run.call_args.kwargs["env"]["SystemRoot"], r"C:\Windows")
        self.assertTrue(run.call_args.kwargs["check"])

    def test_windows_stop_fallback_joins_worker_and_surfaces_tree_failure(self):
        process, logger = Mock(), Mock()
        with patch("video_worker.os.name", "nt"), patch("video_worker.windows_kill_tree", side_effect=OSError("missing")):
            stop_worker(process, logger)
        process.kill.assert_called_once()
        process.join.assert_called_once()
        logger.warning.assert_called_once()

    def test_tls_transfers_verify_host_certificate_and_honor_login_limit(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=1))
                .not_valid_after(now + datetime.timedelta(days=1))
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .add_extension(x509.KeyUsage(True, False, True, False, False, True, True, None, None), critical=True)
                .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
                .sign(key, hashes.SHA256()))
        cert_path, key_path = self.root / "cert.pem", self.root / "key.pem"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
        remote = self.root / "remote"
        remote.mkdir()
        payload = bytes(range(256)) * 512
        (remote / "f.bin").write_bytes(payload)
        authorizer = DummyAuthorizer()
        authorizer.add_user("fixture", "password", str(remote), perm="elr")
        for scheme in ("ftp+tls", "ftps"):
            with self.subTest(scheme=scheme):
                class Handler(TLS_FTPHandler):
                    certfile = str(cert_path)
                    keyfile = str(key_path)
                    tls_control_required = tls_data_required = True
                    def handle(self):
                        if scheme == "ftps":
                            self.secure_connection(self.ssl_context)
                        else:
                            super().handle()
                    def handle_ssl_established(self):
                        if scheme == "ftps":
                            super().handle()

                Handler.authorizer = authorizer
                loop = IOLoop()
                server = FTPServer(("127.0.0.1", 0), Handler, ioloop=loop)
                server.max_cons_per_ip = 1
                thread = threading.Thread(target=server.serve_forever, kwargs={"timeout": .01}, daemon=True)
                thread.start()
                try:
                    port = server.socket.getsockname()[1]
                    url = f"{scheme}://fixture:password@localhost:{port}/f.bin"
                    with self.assertRaises(ssl.SSLCertVerificationError):
                        inspect_link(url, "test")
                    with patch.dict(os.environ, SSL_CERT_FILE=str(cert_path)):
                        with self.assertRaises(ssl.SSLCertVerificationError):
                            inspect_link(url.replace("localhost", "127.0.0.1"), "test")
                        with ftp_response(url, metadata=True, limit=1), ThreadPoolExecutor(1) as pool:
                            cancelled = threading.Event()
                            queued = pool.submit(wait_for_slot, url, cancelled)
                            cancelled.set()
                            with self.assertRaises(InterruptedError):
                                queued.result(timeout=3)
                        settings = SimpleNamespace(user_agent="test", ftp_connections_per_host=1)
                        tasks = [SegmentedDownloadTask(url, str(self.root), f"out-{i}.bin", 8, None, Mock(), settings,
                                                       hashlib.sha256(payload).hexdigest()) for i in range(2)]
                        with ThreadPoolExecutor(3) as pool:
                            preview = pool.submit(inspect_link, url, "test", ftp_limit=1)
                            futures = [pool.submit(t.run_download) for t in tasks]
                            self.assertEqual((preview.result().kind, preview.result().size), ("file", len(payload)))
                            for future in futures:
                                future.result(timeout=20)
                        for task in tasks:
                            self.assertEqual(task.status, "Completed", task.error_message)
                            self.assertEqual(len(task._segments), 1)
                            self.assertEqual(Path(task.final_filepath).read_bytes(), payload)
                finally:
                    server.close_all()
                    thread.join(2)


def wait_for_slot(url, cancelled):
    with ftp_response(url, metadata=True, limit=1, cancelled=cancelled.is_set):
        pass


def launch_descendant(channel):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(45)"])
    channel.send(child.pid)
    channel.close()
    child.wait()


@unittest.skipUnless(sys.platform == "win32", "requires native Windows process handles")
class WindowsProcessTests(unittest.TestCase):
    def test_stops_worker_and_descendant_without_systemroot_variable(self):
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe(False)
        worker = ctx.Process(target=launch_descendant, args=(child,))
        worker.start()
        child.close()
        self.addCleanup(parent.close)
        try:
            self.assertTrue(parent.poll(15))
            pid = parent.recv()
            handle = kernel.OpenProcess(0x00100000, False, pid)
            self.assertTrue(handle)
            self.addCleanup(kernel.CloseHandle, handle)
            with patch.dict(os.environ):
                os.environ.pop("SystemRoot", None)
                stop_worker(worker)
            self.assertFalse(worker.is_alive())
            self.assertEqual(kernel.WaitForSingleObject(handle, 5000), 0)
        finally:
            if worker.is_alive():
                stop_worker(worker)
            worker.close()
