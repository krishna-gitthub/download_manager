import datetime as dt
import hashlib
import json
import math
import re
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bandwidth import BandwidthBudget, paced_read
from batch_jobs import MAIN_QUEUE, QueuePolicy, expand_urls
from download_history import DownloadHistory
from download_manager import DownloadManager
from segmented_downloader import SegmentedDownloadTask
from site_grabber import scan_site


def wait_for(check, seconds=8):
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() >= deadline:
            raise AssertionError("Timeout waiting for download state")
        time.sleep(.015)


class LocalSite(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except ConnectionResetError:
            pass  # A helper can finish its shortened response early.

    def log_message(self, *args):
        pass

    def send_bytes(self, status, data, mime, *, interval=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Type", mime)
        self.send_header("ETag", '"v1"')
        if interval:
            self.send_header("Content-Range", "bytes %d-%d/%d" % interval)
        self.end_headers()
        if self.command == "GET":
            try:
                self.wfile.write(data)
            except (ConnectionError, OSError):
                pass

    def serve(self):
        case = self.server.case
        path = self.path
        if path in case.pages:
            case.visits.append(path)
            self.send_bytes(200, case.pages[path].encode(), "text/html")
            return
        data = case.payload
        if self.command == "HEAD" and path == "/chunked":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            return
        if self.command == "HEAD":
            self.send_bytes(200, data, "application/octet-stream")
            return
        if path == "/chunked":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for pos in range(0, len(data), 65536):
                piece = data[pos:pos + 65536]
                self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            return
        header = self.headers.get("Range")
        if not header:
            self.send_bytes(200, data, "video/mp4" if path.endswith(".mp4") else "application/octet-stream")
            return
        first, last = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", header).groups())
        case.requests.append((first, last, self.client_address[1]))
        if first == 0 and case.delay_first:
            case.release.wait(5)
        self.send_bytes(206, data[first:last + 1], "application/octet-stream", interval=(first, last, len(data)))

    do_GET = do_HEAD = serve


class OrganizationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = SimpleNamespace(default_download_dir=folder.name, user_agent="local", max_concurrent_downloads=4)
        self.payload = bytes(range(251)) * 24576
        self.requests, self.visits, self.pages = [], [], {}
        self.delay_first = False
        self.release = threading.Event()

    def server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalSite)
        server.case = self
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def manager(self, filename="history.db"):
        history = DownloadHistory(self.root / filename)
        self.addCleanup(history.close)
        return DownloadManager(Mock(), self.settings, history)

    def test_batch_expansion_preserves_order_padding_and_ipv6(self):
        base = "http://[::1]/"
        urls = expand_urls("# shards\n" + base + "model-0000[1-4]-of-00004.gguf\n" + base + "model-00001-of-00004.gguf\n"
                           + base + "[a-b]/[09-11].zip")
        self.assertEqual(len(urls), 10)
        self.assertEqual(urls[:4], [base + f"model-0000{i}-of-00004.gguf" for i in range(1, 5)])
        self.assertEqual(urls[-3:], [base + f"b/{i:02}.zip" for i in (9, 10, 11)])
        for bad in ("[4-1]", "[0-100000]", "[a-Z]", "[1-c]"):
            with self.assertRaisesRegex(ValueError, "Line 1"):
                expand_urls(base + bad)

    def test_grabber_depth_base_filters_fragments_and_cycles(self):
        origin = self.server()
        self.pages.update({"/": '<base href="/files/"><a href="a.PDF?q=2#one">A</a><img src="x.png">'
                                '<a href="a.PDF?q=2#two">again</a><a href="/next">next</a>'
                                '<a href="https://example.invalid/elsewhere">external page</a>',
                           "/next": '<a href="/">back</a><a href="https://cdn.example.invalid/b.pdf">file</a>'
                                    '<a href="/third">deep</a>', "/third": '<a href="/end.pdf">end</a>'})
        options = dict(extensions="*.pdf, PNG", cancelled=lambda: False, agent="test")
        self.assertEqual(scan_site(origin + "/", depth=0, **options)[0],
                         [origin + "/files/a.PDF?q=2", origin + "/files/x.png"])
        urls, pages, failed, limited = scan_site(origin + "/", depth=1, **options)
        self.assertEqual((pages, failed, limited), (2, 0, False))
        self.assertEqual(urls[-1], "https://cdn.example.invalid/b.pdf")
        self.assertEqual(self.visits, ["/", "/", "/next"])

    def test_portable_jobs_validate_atomically_and_restore_held_queue(self):
        m = self.manager()
        m.create_queue("Overnight")
        later = (dt.datetime.now() + dt.timedelta(days=1)).isoformat()
        m.configure_queue("Overnight", QueuePolicy(False, later, None, "sleep", 45))
        jobs = [dict(url=f"https://sample:fixture@example.invalid/{i}", folder=str(self.root), queue="Overnight",
                     kind="file", requested=f"part-{i}.bin", limit_kib=35, expected_sha256="a" * 64) for i in range(2)]
        with self.assertRaises(ValueError):
            m.add_jobs([jobs[0], dict(jobs[1], requested="../invalid")])
        self.assertFalse(m.tasks)
        m.add_jobs(jobs)
        self.assertTrue(all(t.status == "Queued" for t in m.tasks))
        path = self.root / "list.json"
        m.export_jobs(path)
        self.assertNotIn("fixture", path.read_text())
        copied = self.manager("copy.db")
        data = json.loads(path.read_text())
        result = copied.import_jobs(data)
        self.assertEqual(len(result), 2)
        self.assertFalse(copied.import_jobs(data))
        self.assertEqual(copied.queues["Overnight"].start, later)
        self.assertEqual((result[0].queue_name, result[0].expected_sha256, result[0].speed_limiter.kib_per_second),
                         ("Overnight", "a" * 64, 35))
        self.assertTrue(all(t.status == "Stopped" and t.needs_credentials for t in result))
        m.begin_shutdown()
        m.checkpoint()
        m.history.close()
        restored = self.manager()
        self.assertTrue(all(t.needs_credentials for t in restored.tasks))
        self.assertEqual(restored.queues["Overnight"].delay, 45)

    def test_queue_schedule_stop_resume_and_completion_only_once(self):
        m = self.manager()
        m.create_queue("Night")
        gate = threading.Event()
        def slow(t):
            t.update_status("Downloading")
            while not gate.wait(.01):
                if t._stop_event.is_set():
                    return
            t.update_status("Completed")
        with patch.object(SegmentedDownloadTask, "run_download", slow):
            try:
                t, = m.add_jobs([dict(url="https://example.invalid/f", folder=str(self.root), kind="file", queue="Night")])
                past = (dt.datetime.now() - dt.timedelta(seconds=1)).isoformat()
                future = (dt.datetime.now() + dt.timedelta(hours=1)).isoformat()
                m.configure_queue("Night", QueuePolicy(False, past, future, "shutdown", 30))
                wait_for(lambda: t.status == "Downloading")
                m.queues["Night"].stop = past
                m.check_scheduled_downloads()
                wait_for(m.workers_finished)
                self.assertEqual(t.status, "Queued")
                self.assertFalse(m.queue_actions())
                m.run_queue("Night", True)
                wait_for(lambda: t.status == "Downloading")
                gate.set()
                wait_for(m.workers_finished)
                (name, revision, action, delay), = m.queue_actions()
                self.assertEqual((name, action, delay), ("Night", "shutdown", 30))
                self.assertFalse(m.queue_actions())
                self.assertTrue(m.queue_still_complete(name, revision))
                m.run_queue("Night", False)
                self.assertFalse(m.queue_still_complete(name, revision))
                m.run_queue("Night", True)
                self.assertFalse(m.queue_actions())
            finally:
                gate.set()
                wait_for(m.workers_finished)

    def test_dynamic_repartition_reuses_http_connection_and_resumes(self):
        base = self.server()
        self.delay_first = True
        digest = hashlib.sha256(self.payload).hexdigest()
        def make():
            return SegmentedDownloadTask(base + "/file.bin", str(self.root), "out.bin", 2, None, Mock(), self.settings, digest)
        task = make()
        worker = threading.Thread(target=task.run_download)
        worker.start()
        try:
            half = len(self.payload) // 2
            wait_for(lambda: any(0 < start < half for start, _, _ in self.requests))
            helper = next(port for start, _, port in self.requests if start == half)
            self.assertIn(helper, [port for start, _, port in self.requests if 0 < start < half])
            wait_for(lambda: any(s.is_finished and s.start >= half for s in task._segments))
            task.stop()
        finally:
            self.release.set()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertTrue((task._part_dir / "ranges.json").exists())
        self.requests.clear()
        restored = make()
        restored.task_id = task.task_id
        restored.run_download()
        self.assertEqual(restored.status, "Completed", restored.error_message)
        self.assertEqual(Path(restored.final_filepath).read_bytes(), self.payload)
        self.assertTrue(all(first < half for first, _, _ in self.requests))

    def test_quota_persists_and_waiter_resumes_as_allowance_expires(self):
        now = math.ceil(time.time())
        b = BandwidthBudget(dict(quota=1, samples=[[now - 3599, 999997]]))
        self.assertEqual(paced_read(lambda size: b"x" * size, 10, b, lambda: False), b"xxx")
        restored = BandwidthBudget(b.snapshot())
        self.assertEqual(restored.used, 1000000)
        with ThreadPoolExecutor(1) as pool:
            f = pool.submit(restored.reserve, 1024, lambda: False)
            self.assertFalse(f.done())
            self.assertEqual(f.result(timeout=3)[1], 1024)
        b.configure(0, 1, True)
        self.assertTrue(BandwidthBudget(b.snapshot()).spread)

    def test_shared_cap_applies_to_direct_file_and_spawned_video(self):
        base = self.server()
        self.payload = self.payload[:384 * 1024]
        m = self.manager()
        m.bandwidth.configure(256, 2)
        start = time.monotonic()
        tasks = m.add_jobs([dict(url=base + "/" + name, folder=str(self.root), kind=kind, requested=name, segments=2)
                            for name, kind in [("file.bin", "file"), ("clip.mp4", "video")]])
        wait_for(m.workers_finished, 18)
        for t in tasks:
            self.assertEqual(t.status, "Completed", t.error_message)
            self.assertEqual(Path(t.final_filepath).read_bytes(), self.payload)
        self.assertGreaterEqual(time.monotonic() - start, 2.70)
        self.assertGreaterEqual(m.bandwidth.used, 2 * len(self.payload))
        m.checkpoint()
        m.history.close()
        restored = self.manager()
        self.assertEqual(restored.bandwidth.used, m.bandwidth.used)

    def test_metered_read_is_durable_before_gui_checkpoint(self):
        m = self.manager()
        m.bandwidth.configure(0, 1)
        m.checkpoint()
        stamp, used = m.bandwidth.reserve(4096, lambda: False)
        # Reopen exactly the state a fresh process would see between two checkpoints.
        stale = json.loads(m.history.state_json)["bandwidth"]
        recovered = BandwidthBudget(stale, m.history)
        self.assertGreaterEqual(recovered.used, used)
        self.assertLessEqual(recovered.used, used + 65536)
        m.bandwidth.refund(stamp, 1000)
        m.checkpoint()
        self.assertEqual(BandwidthBudget(json.loads(m.history.state_json)["bandwidth"], m.history).used, used - 1000)

    def test_failed_member_suppresses_queue_action_and_other_queue_runs(self):
        m = self.manager()
        m.create_queue("Held")
        m.configure_queue(MAIN_QUEUE, QueuePolicy(True, action="sleep"))
        def complete(task):
            if task._requested_name == "bad":
                task.fail("fixture failure")
            else:
                task.update_status("Completed")
        with patch.object(SegmentedDownloadTask, "run_download", complete):
            jobs = [dict(kind="file", folder=str(self.root), requested=name, queue=q, url="http://example.invalid/" + name)
                    for name, q in [("good", MAIN_QUEUE), ("bad", MAIN_QUEUE), ("later", "Held")]]
            good, bad, later = m.add_jobs(jobs)
            wait_for(m.workers_finished)
        self.assertEqual((good.status, bad.status, later.status), ("Completed", "Error", "Queued"))
        self.assertFalse(m.queue_actions())

    def test_import_configuration_resources_without_side_effects(self):
        m = self.manager()
        m.configure_queue(MAIN_QUEUE, QueuePolicy(False, action="hibernate", delay=63))
        fresh_folder = self.root / "future"
        m.add_jobs([dict(url="https://example.invalid/file", folder=str(fresh_folder), kind="file")])
        path = self.root / "jobs.json"
        m.export_jobs(path)
        other = self.manager("other.db")
        task, = other.import_jobs(json.loads(path.read_text()))
        self.assertFalse(fresh_folder.exists())
        self.assertFalse(other.queue_actions())
        self.assertEqual((other.queues[MAIN_QUEUE].action, other.queues[MAIN_QUEUE].delay, task.status),
                         ("hibernate", 63, "Stopped"))

    def test_ftp_helper_reuses_login_and_respects_meter(self):
        from pyftpdlib.authorizers import DummyAuthorizer
        from pyftpdlib.handlers import FTPHandler
        from pyftpdlib.ioloop import IOLoop
        from pyftpdlib.servers import FTPServer
        from segment import Segment

        remote = self.root / "ftp"
        remote.mkdir()
        (remote / "model.bin").write_bytes(self.payload)
        calls = []
        class Handler(FTPHandler):
            def ftp_RETR(self, file):
                calls.append((self._restart_position, self.remote_port))
                return super().ftp_RETR(file)
        auth = DummyAuthorizer()
        auth.add_anonymous(str(remote))
        Handler.authorizer = auth
        server = FTPServer(("127.0.0.1", 0), Handler, ioloop=IOLoop())
        port = server.socket.getsockname()[1]
        threading.Thread(target=server.serve_forever, kwargs={"timeout": .02}, daemon=True).start()
        self.addCleanup(server.close_all)
        task = SegmentedDownloadTask(f"ftp://127.0.0.1:{port}/model.bin", str(self.root), "saved.bin", 8, None,
                                     Mock(), self.settings, hashlib.sha256(self.payload).hexdigest())
        task.bandwidth = BandwidthBudget(dict(quota=50))
        chunks = Segment._chunks
        def delay_first(seg, *args):
            if seg.start == 0:
                self.release.wait(6)
            yield from chunks(seg, *args)
        half = len(self.payload) // 2
        with patch.object(Segment, "_chunks", delay_first), ThreadPoolExecutor(1) as pool:
            future = pool.submit(task.run_download)
            try:
                wait_for(lambda: any(0 < start < half for start, _ in calls))
                helper = next(client for start, client in calls if start == half)
                self.assertIn(helper, [client for start, client in calls if 0 < start < half])
            finally:
                self.release.set()
            future.result(timeout=10)
        self.assertEqual(task.status, "Completed", task.error_message)
        self.assertEqual(Path(task.final_filepath).read_bytes(), self.payload)
        self.assertGreaterEqual(task.bandwidth.used, len(self.payload))

    def test_unknown_size_chunked_transfer_keeps_stream_across_meter_grants(self):
        base = self.server()
        self.payload = self.payload[:310000]
        m = self.manager()
        m.bandwidth.configure(333, 1)
        t, = m.add_jobs([dict(url=base + "/chunked", folder=str(self.root), kind="file", requested="unknown.bin")])
        wait_for(m.workers_finished)
        self.assertEqual(t.status, "Completed", t.error_message)
        self.assertEqual(Path(t.final_filepath).read_bytes(), self.payload)
        self.assertEqual(m.bandwidth.used, len(self.payload))

    def test_import_same_named_queue_with_different_schedule_keeps_both(self):
        src = self.manager()
        src.configure_queue("Night", QueuePolicy(False, action="sleep", delay=75))
        src.add_jobs([dict(url="http://example.invalid/report", kind="file", folder=str(self.root), queue="Night")])
        path = self.root / "list.json"
        src.export_jobs(path)
        imported = self.manager("destination.db")
        imported.configure_queue("Night", QueuePolicy(False, action="hibernate", delay=35))
        records = json.loads(path.read_text())
        job, = imported.import_jobs(records)
        self.assertNotEqual(job.queue_name, "Night")
        self.assertEqual(imported.queues[job.queue_name].delay, 75)
        self.assertEqual(imported.queues["Night"].action, "hibernate")
        self.assertEqual(imported.import_jobs(records), [])
        self.assertEqual(len(imported.queues), 3)
