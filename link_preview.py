"""Inspect links without starting a download or writing media files."""
import logging
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests
import yt_dlp
from http_policy import ServerCooldown
from ftp_transfer import is_ftp, FTP_CONNECTION_LIMIT

from file_metadata import disposition_name, inspect_response, suggested_name
from segmented_downloader import is_library_page
from video_downloader import video_format


@dataclass
class LinkPreview:
    kind: str
    name: str = ""
    size: int = None
    sizes_by_height: dict = field(default_factory=dict)


def is_youtube(url):
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    domains = ("youtube.com", "youtu.be", "youtube-nocookie.com")
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def stream_size(info):
    streams = info.get("requested_formats") or [info]
    sizes = [stream.get("filesize") or stream.get("filesize_approx") for stream in streams]
    return sum(sizes) if all(isinstance(n, (int, float)) and n > 0 for n in sizes) else None


def media_preview(url, user_agent, fallback=None):
    options = {"quiet": True, "logger": logging.getLogger("IDMCloneLogger"), "noplaylist": True, "playlistend": 1, "socket_timeout": 15,
               "format": video_format("Best"), "http_headers": {"User-Agent": user_agent}}
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise ValueError("No media information is available for this link.")
        if info.get("_type") in ("playlist", "multi_video"):
            return LinkPreview("media", info.get("title") or "Playlist")
        if fallback and info.get("direct"):
            return fallback
        formats = [f for f in info.get("formats") or [] if not f.get("has_drm")]
        heights = sorted({int(f["height"]) for f in formats if f.get("vcodec") != "none"
                          and isinstance(f.get("height"), (int, float)) and f["height"] > 0}, reverse=True)
        context = {"formats": formats,
                   "incomplete_formats": all(f.get("acodec") == "none" for f in formats)
                                         or all(f.get("vcodec") == "none" for f in formats),
                   "has_merged_format": any("none" not in (f.get("acodec"), f.get("vcodec")) for f in formats)}
        sizes = {}
        for height in heights:
            choose = ydl.build_format_selector(video_format(f"{height}p"))
            selected = next(iter(choose(context)), None)
            if selected and selected.get("height") == height:
                sizes[height] = stream_size(selected)
        return LinkPreview("video" if len(sizes) > 1 else "media", info.get("title") or "",
                           stream_size(info), sizes)


def inspect_link(url, user_agent, need_name=True, ftp_limit=FTP_CONNECTION_LIMIT):
    if is_library_page(url):
        return LinkPreview("browser", "ChatGPT Library")
    if is_ftp(url):
        with inspect_response(url, {}, ftp_limit=ftp_limit) as response:
            length = response.headers.get("Content-Length")
            return LinkPreview("file", suggested_name(response, url), int(length) if length is not None else None)
    if is_youtube(url):
        return media_preview(url, user_agent)

    headers = {"User-Agent": user_agent, "Accept-Encoding": "identity"}
    fallback = None
    try:
        with inspect_response(url, headers, need_name=need_name,
                              for_routing=True) as response:
            response.raise_for_status()
            disposition = response.headers.get("Content-Disposition", "")
            mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            name = suggested_name(response, url)
            length = response.headers.get("Content-Length", "")
            fallback = LinkPreview("file", name, int(length) if length.isdecimal() else None)
            manifest = ("mpegurl" in mime or mime == "application/dash+xml"
                        or name.lower().endswith((".m3u8", ".mpd"))
                        or urlsplit(response.url).path.lower().endswith((".m3u8", ".mpd")))
            attachment = disposition.partition(";")[0].strip().lower() == "attachment" or disposition_name(disposition)
            direct_media = not mime and name.lower().endswith((".mp3", ".mp4"))
            if not manifest and (attachment or direct_media or (mime and mime not in ("text/html", "application/xhtml+xml"))):
                return fallback
            if manifest or mime:
                fallback = None
    except ServerCooldown:
        raise
    except requests.HTTPError as exc:
        if exc.response.status_code in (408, 429):
            raise
    except requests.RequestException:
        # An extractor may still resolve a watch page whose HTTP probe failed.
        pass
    try:
        return media_preview(url, user_agent, fallback)
    except (ValueError, yt_dlp.utils.DownloadError):
        if fallback is None:
            raise
        return fallback
