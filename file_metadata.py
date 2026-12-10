"""Interpret HTTP response metadata for direct downloads."""
import os
import ntpath
import mimetypes
import re
from email.message import Message
from email.utils import collapse_rfc2231_value
from pathlib import PureWindowsPath
from urllib.parse import unquote, urlsplit

import requests
import time
from ftp_transfer import ftp_response, is_ftp, FTP_CONNECTION_LIMIT
from http_policy import TRANSIENT, retry_delay, ServerCooldown


def disposition_name(header):
    message = Message()
    message["Content-Disposition"] = header
    plain = ""
    for key, value in message.get_params(header="Content-Disposition", failobj=[])[1:]:
        if key.lower() == "filename":
            if isinstance(value, tuple):
                return collapse_rfc2231_value(value)
            plain = value
    return plain


def safe_leaf(value):
    name = PureWindowsPath(value).name
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(". ")
    reserved = ntpath.isreserved(name) if hasattr(ntpath, "isreserved") else PureWindowsPath(name).is_reserved()
    if not name or reserved:
        return ""
    return name


def validate_filename(name):
    if not isinstance(name, str) or (name and safe_leaf(name) != name):
        raise ValueError("Enter a filename only, without folders, reserved characters, or trailing dots or spaces.")
    if len(name.encode("utf-8")) > 255:
        raise ValueError("The filename is too long. Use at most 255 UTF-8 bytes.")
    return name


def suggested_name(response, original_url):
    chain = [response, *reversed(response.history)]
    for item in chain:
        name = safe_leaf(disposition_name(item.headers.get("Content-Disposition", "")))
        if name:
            return name

    urls = [original_url, response.url]
    names = [safe_leaf(unquote(urlsplit(url).path.rsplit("/", 1)[-1])) for url in urls]
    for name in names:
        if PureWindowsPath(name).suffix:
            return name
    name = next((candidate for candidate in names if candidate), "download")
    mime = response.headers.get("Content-Type", "").partition(";")[0].lower().strip()
    ext = mimetypes.guess_extension(mime) if mime and mime != "application/octet-stream" else ""
    return name + (ext or "")


def metadata_request(method, url, cancel=None, **kwargs):
    for attempt in range(3):
        response = method(url, **kwargs)
        if response.status_code not in TRANSIENT:
            return response
        wait = retry_delay(response.headers, attempt)
        if wait > 60:
            response.close()
            raise ServerCooldown(response, wait)
        if attempt == 2:
            return response
        response.close()
        if cancel is None:
            time.sleep(wait)
        elif cancel.wait(wait):
            raise requests.RequestException("Download stopped.")


def inspect_response(url, headers, need_name=False, for_routing=False, cancel=None, ftp_limit=FTP_CONNECTION_LIMIT):
    if is_ftp(url):
        return ftp_response(url, metadata=True, limit=ftp_limit, cancelled=cancel.is_set if cancel else None)
    response = metadata_request(requests.head, url, cancel, headers=headers, allow_redirects=True, timeout=15)
    # Some CDNs reject HEAD or only include disposition/type on GET. Stream the
    # probe so closing it does not read a large model into memory.
    needs_get = response.status_code in (400, 403, 405, 501)
    refine = response.ok and (
        (for_routing and not response.headers.get("Content-Type"))
        or (need_name and not disposition_name(response.headers.get("Content-Disposition", "")))
    )
    if not (needs_get or refine):
        return response
    try:
        probe = metadata_request(requests.get, url, cancel, headers=headers, stream=True, allow_redirects=True, timeout=15)
    except ServerCooldown:
        response.close()
        raise
    except requests.RequestException:
        if refine:
            return response
        response.close()
        raise
    if refine and not probe.ok:
        probe.close()
        return response
    response.close()
    return probe


def publish_file(verified_path, target):
    candidate = target
    index = 1
    while True:
        try:
            with candidate.open("xb"):
                pass
            break
        except FileExistsError:
            candidate = target.with_name(f"{target.stem} ({index}){target.suffix}")
            index += 1
    try:
        os.replace(verified_path, candidate)
    except OSError:
        candidate.unlink()
        raise
    return candidate
