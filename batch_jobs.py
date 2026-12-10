"""Portable job lists and user-entered URL patterns."""
import datetime as dt
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit

from file_metadata import validate_filename
from segmented_downloader import normalize_sha256

MAIN_QUEUE = "Main Queue"
MAX_BATCH = 10000
RANGE = re.compile(r"\[([0-9]+|[A-Za-z])-([0-9]+|[A-Za-z])\]")


def check_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https", "ftp", "ftp+tls", "ftps") or not parsed.hostname
            or any(c.isspace() or ord(c) < 32 for c in url)):
        raise ValueError("Enter a complete HTTP, HTTPS, FTP or FTPS URL.")
    parsed.port  # Validate an explicitly supplied port.
    return url


def expand_urls(text):
    result = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            # IPv6 literals use brackets in the authority, never as a wildcard.
            scheme, sep, rest = line.partition("://")
            host = re.split(r"[/#?]", rest, maxsplit=1)[0]
            prefix = scheme + sep + host
            suffix = line[len(prefix):]
            pieces = [prefix]
            last = 0
            for match in RANGE.finditer(suffix):
                left, right = match.groups()
                numeric = left.isdecimal() and right.isdecimal()
                if numeric:
                    start, end = int(left), int(right)
                    width = max(len(left), len(right)) if left.startswith("0") or right.startswith("0") else 0
                elif left.isalpha() and right.isalpha() and left.islower() == right.islower():
                    start, end = ord(left), ord(right)
                else:
                    raise ValueError("Use two numbers or two letters of the same case in a range.")
                if end < start or (end - start + 1) * len(pieces) > MAX_BATCH:
                    raise ValueError("Use ascending ranges and at most 10,000 URLs per batch.")
                literal = suffix[last:match.start()]
                pieces = [part + literal + (str(i).zfill(width) if numeric else chr(i))
                          for part in pieces for i in range(start, end + 1)]
                last = match.end()
            for part in pieces:
                result[check_url(part + suffix[last:])] = None
                if len(result) > MAX_BATCH:
                    raise ValueError("A batch can contain up to 10,000 URLs.")
        except ValueError as exc:
            raise ValueError(f"Line {number}: {exc}") from exc
    if not result:
        raise ValueError("Enter at least one URL.")
    return list(result)


def queue_name(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 80 or any(ord(c) < 32 for c in value):
        raise ValueError("Enter a queue name of 1 to 80 printable characters.")
    return value.strip()


def local_time(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Invalid schedule.")
    t = dt.datetime.fromisoformat(value)
    return t.astimezone().replace(tzinfo=None) if t.tzinfo else t


def bounded(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label} must be an integer from {low} to {high}.")
    return value


@dataclass
class QueuePolicy:
    running: bool = True
    start: str = None
    stop: str = None
    action: str = "none"
    delay: int = 10

    @classmethod
    def parse(cls, record):
        if not isinstance(record, dict):
            raise ValueError("Invalid queue settings.")
        fields = {k: v for k, v in record.items() if k in cls.__dataclass_fields__}
        q = cls(**fields)
        start, stop = local_time(q.start), local_time(q.stop)
        if start and stop and start >= stop:
            raise ValueError("The stop time must follow the start time.")
        if type(q.running) is not bool or q.action not in ("none", "sleep", "shutdown", "hibernate"):
            raise ValueError("Invalid queue action or running state.")
        bounded(q.delay, 1, 86400, "Countdown")
        return q


def job_options(record):
    if not isinstance(record, dict):
        raise ValueError("Invalid job entry.")
    kind = record.get("kind")
    if kind not in ("file", "video", "media"):
        raise ValueError("Invalid download type.")
    url, folder = record.get("url"), record.get("folder")
    if not isinstance(url, str) or not isinstance(folder, str) or not folder or "\0" in folder:
        raise ValueError("Each job needs a URL and destination folder.")
    resolution = record.get("resolution", "Best")
    if not isinstance(resolution, str) or not re.fullmatch(r"Best|[0-9]{1,5}p", resolution):
        raise ValueError("Invalid media resolution.")
    action = record.get("completion_action", "none")
    if action not in ("none", "open", "folder", "close", "sleep", "hibernate", "shutdown"):
        raise ValueError("Invalid completion action.")
    digest = record.get("expected_sha256", "")
    if not isinstance(digest, str) or (digest and kind != "file"):
        raise ValueError("Invalid file checksum.")
    return dict(url=check_url(url), folder=folder, requested=validate_filename(record.get("requested", "")),
                kind=kind, segments=bounded(record.get("segments", 4), 1, 128, "Segments"),
                queue=queue_name(record.get("queue", MAIN_QUEUE)), resolution=resolution,
                schedule=local_time(record.get("schedule")), expected_sha256=normalize_sha256(digest),
                limit_kib=bounded(record.get("limit_kib", 0), 0, 1048576, "Speed limit"),
                configured_kib=bounded(record.get("configured_kib", 1024), 1, 1048576, "Configured speed"),
                completion_action=action, completion_delay=bounded(record.get("completion_delay", 10), 1, 86400, "Countdown"))


def write_job_list(path, queues, jobs):
    path = Path(path)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
            temp = Path(stream.name)
            json.dump(dict(format="download-manager-jobs", version=1, queues={n: asdict(q) for n, q in queues.items()},
                           jobs=jobs), stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)
