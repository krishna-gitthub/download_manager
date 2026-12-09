"""Interpret HTTP response metadata for direct downloads."""
import mimetypes
import re
from email.message import Message
from email.utils import collapse_rfc2231_value
from pathlib import PureWindowsPath
from urllib.parse import unquote, urlsplit

import requests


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
    if not name or PureWindowsPath(name).is_reserved():
        return ""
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


def inspect_response(url, headers, need_name=False, for_routing=False):
    response = requests.head(url, headers=headers, allow_redirects=True, timeout=15)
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
        probe = requests.get(url, headers=headers, stream=True, allow_redirects=True, timeout=15)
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
