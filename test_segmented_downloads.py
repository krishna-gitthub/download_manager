"""Run with python -m unittest test_segmented_downloads from the project directory."""
import hashlib
import re
import tempfile
import time
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from segmented_downloader import SegmentedDownloadTask
from disk_budget import DiskBudget
from segment import Segment


class SegmentedTests(unittest.TestCase):
    def setUp(self):
        self.payload = bytes(range(256)) * 4
        self.mode = "range"
        self.etag = '"v1"'
        self.requests = []
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                if case.mode == "modified":
                    self.send_header("Last-Modified", "Tue, 15 Nov 1994 12:45:26 GMT")
                if case.mode == "no_ranges":
                    self.send_header("Accept-Ranges", "none")
                if case.etag:
                    self.send_header("ETag", case.etag)
                if case.mode not in ("unknown", "chunked"):
                    self.send_header("Content-Length", str(getattr(case, "announced_size", len(case.payload))))
                self.end_headers()

            def do_GET(self):
                body = case.payload
                header = self.headers.get("Range")
                case.requests.append(header)
                if case.mode == "retry" and case.replies:
                    self.send_response(case.replies.pop(0))
                    self.send_header("Retry-After", case.retry_after)
                    self.end_headers()
                    return
                if case.mode == "different_get_tag" and self.headers.get("If-Match"):
                    self.send_error(412)
                    return
                if case.mode == "modified" and header:
                    case.conditions.append(self.headers.get("If-Range"))
                if case.mode == "changed_during_transfer":
                    if self.headers.get("If-Match") != '"v2"':
                        self.send_error(412)
                        return
                if header and case.mode != "ignore":
                    start, end = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", header).groups())
                    if case.mode == "unsatisfiable":
                        self.send_error(416)
                        return
                    if case.mode == "fail" and start == 256:
                        self.send_error(503)
                        return
                    self.send_response(206)
                    reported = start + 1 if case.mode == "wrong" else start
                    self.send_header("Content-Range", f"bytes {reported}-{end}/{len(body)}")
                    body = body[start:end + 1]
                else:
                    self.send_response(200)
                if case.mode == "short":
                    body = body[:-1]
                if case.mode != "chunked":
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "test.bin")
        self.task = SegmentedDownloadTask(f"http://127.0.0.1:{server.server_port}/test.bin",
                                          folder.name, self.path.name, 4, None, Mock(),
                                          SimpleNamespace(user_agent="regression-test"))
        self.states = []
        self.task.signals.status_changed.connect(lambda task, status: self.states.append(status))

    def check_success(self):
        self.task.start()
        self.assertEqual(self.task.status, "Completed")
        self.assertEqual(Path(self.task.final_filepath).read_bytes(), self.payload)

    def test_rate_limit_is_shared_across_all_four_ranges(self):
        self.payload *= 96
        self.task.speed_limiter.set_limit(96)
        start = time.monotonic()
        self.check_success()
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, .73)  # Allow the limiter's quarter-second burst.
        self.assertEqual(len(self.requests), 4)
        for _, received, size, finished in self.task.transfer_parts():
            self.assertTrue(finished)
            self.assertEqual(received, size)

    def check_failure(self):
        self.task.start()
        self.assertEqual(self.task.status, "Error")
        self.assertNotIn("Completed", self.states)

    def test_ranges_ignored(self):
        self.mode = "ignore"
        self.check_success()
        self.assertEqual(self.requests.count(None), 1)

    def test_failed_publish_preserves_destination_and_parts(self):
        self.path.write_bytes(b"previous download")
        with patch("segmented_downloader.os.replace", side_effect=PermissionError("busy")):
            self.check_failure()
        self.assertEqual(self.path.read_bytes(), b"previous download")
        self.assertEqual(len(list(self.path.parent.glob(".download-*/*.part_*"))), 4)
        self.requests.clear()
        self.check_success()
        self.assertEqual(self.requests, [])

    def test_failed_worker_and_retry(self):
        self.mode = "fail"
        with patch.object(Segment, "MAX_ATTEMPTS", 2):
            self.check_failure()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.requests.count("bytes=256-511"), 2)
        self.assertTrue(any(p.stat().st_size == 256 for p in self.path.parent.glob(".download-*/*.part_*")))
        self.mode = "range"
        self.check_success()

    def test_incorrect_range(self):
        self.mode = "wrong"
        self.check_failure()
        self.assertFalse(self.path.exists())

    def test_incorrect_length(self):
        self.mode = "short"
        self.check_failure()
        self.assertFalse(self.path.exists())

    def test_short_file(self):
        self.payload = b"a"
        self.check_success()

    def test_empty_file(self):
        self.payload = b""
        self.check_success()

    def test_unknown_size(self):
        self.mode = "unknown"
        self.check_success()

    def test_range_rejected(self):
        self.mode = "unsatisfiable"
        self.check_failure()
        self.assertFalse(self.path.exists())

    def test_last_modified_or_hash_allows_tagless_resume(self):
        for mode in ("modified", "hash"):
            self.etag = None
            self.mode = mode
            self.conditions = []
            self.states.clear()
            self.task.expected_sha256 = hashlib.sha256(self.payload).hexdigest() if mode == "hash" else ""
            self.task.update_status("Queued")
            with patch("segmented_downloader.os.replace", side_effect=PermissionError("busy")):
                self.check_failure()
            part = next(self.task._part_dir.glob("*.part_0-255"))
            part.write_bytes(self.payload[:80])
            self.requests.clear()
            self.check_success()
            self.assertEqual(self.requests, ["bytes=80-255"])
            if mode == "modified":
                self.assertTrue(all(self.conditions))

    def test_head_get_disagreement_restarts_cleanly(self):
        self.mode = "different_get_tag"
        notices = []
        self.task.signals.notice.connect(lambda _, note: notices.append(note))
        self.check_success()
        self.assertIn("validator changed", notices[-1])
        self.assertEqual(self.requests.count(None), 1)

    def test_retry_statuses_and_rate_limit_message(self):
        self.task.num_segments = 1
        self.mode = "retry"
        self.retry_after = "0"
        self.replies = [408, 429]
        self.check_success()
        self.assertEqual(len(self.requests), 3)
        self.task.update_status("Queued")
        self.states.clear()
        self.retry_after = "120"
        self.replies = [429]
        self.check_failure()
        self.assertIn("rate-limiting", self.task.error_message)
        self.assertIn("120 seconds", self.task.error_message)

    def test_partial_resume(self):
        with patch("segmented_downloader.os.replace", side_effect=PermissionError("busy")):
            self.check_failure()
        part = next(self.path.parent.glob(".download-*/*.part_0-255"))
        part.write_bytes(self.payload[:64])
        self.check_success()
        self.assertIn("bytes=64-255", self.requests)

    def test_changed_etag_same_size(self):
        with patch("segmented_downloader.os.replace", side_effect=PermissionError("busy")):
            self.check_failure()
        self.etag = '"v2"'
        self.payload = bytes(reversed(self.payload))
        self.check_success()
        self.assertIn("validator changed", self.task.resume_note)

    def test_weak_or_absent_etag_uses_one_full_response(self):
        for tag in (None, 'W/"v1"'):
            self.task.update_status("Queued")
            self.etag = tag
            self.requests.clear()
            self.check_success()
            self.assertEqual(self.requests, [None])

    def test_change_between_metadata_and_range_request(self):
        self.mode = "changed_during_transfer"
        self.check_failure()
        self.assertFalse(self.path.exists())
        self.etag = '"v2"'
        self.check_success()

    def test_tampered_part_blocked_and_clean_retry(self):
        self.task.expected_sha256 = hashlib.sha256(self.payload).hexdigest()
        self.path.write_bytes(b"keep this destination")
        with patch("segmented_downloader.os.replace", side_effect=PermissionError("busy")):
            self.check_failure()
        part = next(self.task._part_dir.glob("*.part_0-255"))
        changed = bytearray(part.read_bytes())
        changed[0] ^= 1
        part.write_bytes(changed)
        self.requests.clear()
        self.check_failure()
        self.assertEqual(self.requests, [])
        self.assertEqual(self.path.read_bytes(), b"keep this destination")
        self.assertEqual(list(self.path.parent.glob("* (1).*")), [])
        self.assertFalse((self.task._part_dir / "source.json").exists())
        self.check_success()
        self.assertEqual(len(self.requests), 4)

    def test_space_shortfall_before_staging_then_retry(self):
        errors = []
        self.task.signals.error.connect(lambda _, message: errors.append(message))
        with patch("disk_budget.shutil.disk_usage", side_effect=[SimpleNamespace(free=2048), SimpleNamespace(free=128)]), \
             patch("segmented_downloader.tempfile.NamedTemporaryFile") as staging:
            self.check_failure()
            staging.assert_not_called()
        self.assertIn("Free another 896 B", errors[-1])
        self.requests.clear()
        self.check_success()
        self.assertEqual(self.requests, [])

    def test_stop_during_merge(self):
        self.payload *= 8192
        self.task.signals.merge_progress.connect(lambda *_: self.task.stop())
        self.task.start()
        self.assertEqual(self.task.status, "Stopped")
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.path.parent.iterdir()), [self.task._part_dir])
        self.assertTrue((self.task._part_dir / "source.json").is_file())

    def test_verified_empty_file(self):
        self.payload = b""
        self.task.expected_sha256 = hashlib.sha256(b"").hexdigest()
        self.check_success()

    def test_huge_file_rejected_before_workers_start(self):
        self.announced_size = round(342.83 * 1024 ** 3)
        errors = []
        self.task.signals.error.connect(lambda _, message: errors.append(message))
        with patch("disk_budget.shutil.disk_usage", return_value=SimpleNamespace(free=400 * 1024 ** 3)):
            self.check_failure()
        self.assertNotIn("Downloading", self.states)
        self.assertIn("685.66 GB", errors[-1])
        self.assertEqual(self.requests, [])
        self.assertFalse(list(self.task._part_dir.glob("*.part_*")))

    def test_existing_valid_parts_count_towards_fit(self):
        with patch("segmented_downloader.os.replace", side_effect=PermissionError("busy")):
            self.check_failure()
        partial = next(self.task._part_dir.glob("*.part_0-255"))
        partial.write_bytes(self.payload[:128])
        self.requests.clear()
        # 128 missing transfer bytes plus 1024 merge bytes.
        with patch("disk_budget.shutil.disk_usage", return_value=SimpleNamespace(free=1151)):
            self.check_failure()
        self.assertEqual(self.requests, [])
        self.assertEqual(partial.read_bytes(), self.payload[:128])
        with patch("disk_budget.shutil.disk_usage", return_value=SimpleNamespace(free=1152)):
            self.check_success()
        self.assertEqual(self.requests, ["bytes=128-255"])

    def test_single_part_uses_one_copy_and_preserves_existing_destination(self):
        self.task.num_segments = 1
        self.task.expected_sha256 = hashlib.sha256(self.payload).hexdigest()
        self.path.write_bytes(b"original")
        with patch("disk_budget.shutil.disk_usage", return_value=SimpleNamespace(free=1536)), \
             patch("segmented_downloader.tempfile.NamedTemporaryFile", side_effect=AssertionError("extra copy")):
            self.check_success()
        self.assertIn("Verifying", self.states)
        self.assertNotIn("Merging", self.states)
        self.assertEqual(Path(self.task.final_filepath).name, "test (1).bin")
        self.assertEqual(self.path.read_bytes(), b"original")

    def test_single_part_retry_and_checksum_mismatch(self):
        self.task.num_segments = 1
        self.task.expected_sha256 = "0" * 64
        self.check_failure()
        self.assertFalse(self.path.exists())
        self.assertFalse((self.task._part_dir / "source.json").exists())
        self.task.expected_sha256 = hashlib.sha256(self.payload).hexdigest()
        with patch("segmented_downloader.os.replace", side_effect=PermissionError("busy")):
            self.check_failure()
        self.requests.clear()
        self.check_success()
        self.assertEqual(self.requests, [])

    def test_declared_no_ranges_reserves_one_copy(self):
        self.mode = "no_ranges"
        with patch("disk_budget.shutil.disk_usage", return_value=SimpleNamespace(free=len(self.payload))):
            self.check_success()
        self.assertEqual(self.requests, [None])

    def test_unknown_head_length_checked_before_first_write(self):
        self.mode = "unknown"
        with patch("disk_budget.shutil.disk_usage", return_value=SimpleNamespace(free=1023)):
            self.check_failure()
        self.assertEqual(self.requests, [None])
        self.assertEqual(next(self.task._part_dir.glob("*.part_full")).stat().st_size, 0)
        with patch("disk_budget.shutil.disk_usage", return_value=SimpleNamespace(free=1024)):
            self.check_success()

    def test_stream_without_length_checks_each_chunk(self):
        self.mode = "chunked"
        self.payload *= 512
        with patch("disk_budget.shutil.disk_usage",
                   side_effect=[SimpleNamespace(free=128 * 1024), SimpleNamespace(free=0)]):
            self.check_failure()
        self.assertEqual(next(self.task._part_dir.glob("*.part_full")).stat().st_size, 128 * 1024)
        self.assertFalse(self.path.exists())

    def test_parallel_task_accounts_for_space_on_same_drive(self):
        # A job in another folder needs another 1500 bytes on this drive.
        other = DiskBudget(self.path.parent.parent)
        with patch("disk_budget.shutil.disk_usage", return_value=SimpleNamespace(free=3500)):
            try:
                other.reserve(1500, "Downloading and merging")
                self.check_failure()
                self.assertEqual(self.requests, [])
            finally:
                other.release()
            self.check_success()
