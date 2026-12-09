"""Queue and pause/resume integration tests with a local HTTP server."""
import datetime
import hashlib
import re
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from download_manager import DownloadManager
from video_downloader import VideoDownloadTask


def wait_for(condition):
    deadline = time.monotonic() + 10
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("Timed out waiting for download state")
        time.sleep(0.01)


class QueueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dest = folder.name
        settings = SimpleNamespace(user_agent="test", max_concurrent_downloads=4)
        self.manager = DownloadManager(Mock(), settings)

    def test_four_slots_and_scheduled_download(self):
        gates = [threading.Event() for _ in range(7)]
        running = set()
        peak = []
        lock = threading.Lock()

        def run(task):
            index = int(task.url.rsplit("/", 1)[-1])
            with lock:
                running.add(index)
                peak.append(len(running))
            gates[index].wait(10)
            with lock:
                running.remove(index)
            task.update_status("Completed")

        with patch.object(VideoDownloadTask, "run_download", run):
            try:
                tasks = [self.manager.add_download(f"https://youtu.be/{i}", self.dest, "", 1, None)
                         for i in range(6)]
                scheduled = self.manager.add_download("https://youtu.be/6", self.dest, "", 1,
                                                       datetime.datetime.now() + datetime.timedelta(days=1))
                scheduled.schedule_time = datetime.datetime.now()
                self.manager.check_scheduled_downloads()
                wait_for(lambda: len(running) == 4)
                self.assertEqual([t.status for t in tasks[4:] + [scheduled]], ["Queued"] * 3)
                self.manager.stop_task(tasks[5])
                gates[0].set()
                wait_for(lambda: 4 in running)
                gates[1].set()
                wait_for(lambda: 6 in running)
                self.assertEqual(max(peak), 4)
                self.assertEqual(tasks[5].status, "Stopped")
            finally:
                for gate in gates:
                    gate.set()
                wait_for(lambda: not self.manager._active)

    def test_pause_same_name_and_resume(self):
        first_chunk = threading.Event()
        release = threading.Event()
        payloads = {"/a": b"a" * 524288, "/b": b"b" * 524288}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payloads[self.path])))
                self.send_header("ETag", '"v1"')
                self.end_headers()

            def do_GET(self):
                data = payloads[self.path]
                start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers["Range"]).groups())
                if self.headers.get("If-Match") != '"v1"':
                    self.send_error(412)
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("ETag", '"v1"')
                self.end_headers()
                body = data[start:end + 1]
                if self.path == "/a" and start == 0:
                    self.wfile.write(body[:131072])
                    first_chunk.set()
                    release.wait(8)
                    body = body[131072:]
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        first = self.manager.add_download(base + "/a", self.dest, "model.gguf", 1, None)
        try:
            self.assertTrue(first_chunk.wait(5))
            wait_for(lambda: first._segments[0].downloaded >= 131072)
            self.manager.stop_task(first, pause_only=True)
            release.set()
            wait_for(lambda: first not in self.manager._active)
            second = self.manager.add_download(base + "/b", self.dest, "model.gguf", 1, None)
            wait_for(lambda: second.status == "Completed")
            self.manager.resume_task(first)
            wait_for(lambda: first.status == "Completed")
            self.assertNotEqual(first.final_filepath, second.final_filepath)
            for task, path in [(first, "/a"), (second, "/b")]:
                self.assertEqual(hashlib.sha256(Path(task.final_filepath).read_bytes()).digest(),
                                 hashlib.sha256(payloads[path]).digest())
        finally:
            release.set()
            self.manager.stop_all_tasks()
            wait_for(lambda: not self.manager._active)

    def test_download_options_follow_metadata(self):
        url = "https://example.invalid/download?id=123"
        with patch("link_preview.inspect_response") as probe:
            response = probe.return_value.__enter__.return_value
            response.url = url
            for mime, filename in (("application/octet-stream", "model.gguf"), ("video/mp4", "clip.mp4"),
                                   ("audio/mpeg", "track.mp3")):
                response.headers = {"Content-Type": mime, "Content-Length": "123"}
                response.url = "https://example.invalid/" + filename
                preview = self.manager.preview_url(url)
                self.assertEqual((preview.kind, preview.name, preview.size), ("file", filename, 123))
                scheduled = datetime.datetime.now() + datetime.timedelta(days=1)
                task = self.manager.add_download(url, self.dest, "", 1, scheduled, expected_sha256="ab" * 32)
                self.assertEqual(task.expected_sha256, "ab" * 32)
            probe.reset_mock()
            self.assertEqual(self.manager.classify_url("https://youtu.be/example"), "video")
            self.assertEqual(self.manager.preview_url("https://chatgpt.com/library?file_id=abc").kind, "browser")
            probe.assert_not_called()

    def test_video_preview_offers_source_heights_and_selected_sizes(self):
        formats = [{"format_id": str(h), "url": f"https://example.invalid/{h}.mp4", "ext": "mp4",
                    "height": h, "vcodec": "avc1", "acodec": "aac", "filesize": size}
                   for h, size in ((360, 1200), (1440, 6000))]
        info = dict(formats[-1], title="Example", formats=formats)
        with patch("link_preview.yt_dlp.YoutubeDL.extract_info", return_value=info):
            preview = self.manager.preview_url("https://youtu.be/example")
            self.assertEqual((preview.kind, preview.name, preview.size), ("video", "Example", 6000))
            self.assertEqual(preview.sizes_by_height, {1440: 6000, 360: 1200})
            with patch("link_preview.inspect_response") as probe:
                response = probe.return_value.__enter__.return_value
                response.url = "https://example.invalid/stream.m3u8"
                response.headers = {"Content-Type": "application/vnd.apple.mpegurl"}
                self.assertEqual(self.manager.preview_url(response.url).kind, "video")
