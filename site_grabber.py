"""Discover linked files on a site without executing page scripts."""
from collections import deque
import mimetypes
from html.parser import HTMLParser
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

import requests


class PageLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.base = None
        self.links = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "base" and self.base is None and a.get("href"):
            self.base = a["href"]
        if tag in ("a", "area", "link", "img", "source", "video", "audio"):
            ref = a.get("href" if tag in ("a", "area", "link") else "src")
            if ref:
                self.links.append((ref, tag in ("a", "area")))


def origin(url):
    p = urlsplit(url)
    return p.scheme, p.hostname, p.port or (443 if p.scheme == "https" else 80)


def scan_site(start, extensions, depth, cancelled, agent, page_limit=200):
    site = origin(start)
    if site[0] not in ("http", "https") or not site[1]:
        raise ValueError("Enter an HTTP or HTTPS starting page.")
    suffixes = tuple("." + ext.strip().lower().lstrip(".*") for ext in extensions.replace(" ", ",").split(",") if ext.strip())
    if not suffixes or "." in suffixes or not 0 <= depth <= 10:
        raise ValueError("Choose at least one extension and a depth between 0 and 10.")
    start = urldefrag(start).url
    pending, seen, matches = deque([(start, 0)]), {start}, {}
    pages = failures = 0
    with requests.Session() as session:
        session.headers["User-Agent"] = agent
        while pending and pages < page_limit and not cancelled():
            url, level = pending.popleft()
            pages += 1
            try:
                for _ in range(10):
                    with session.get(url, stream=True, timeout=(5, 10), allow_redirects=False) as response:
                        if response.is_redirect:
                            url = urldefrag(urljoin(url, response.headers["Location"])).url
                            if origin(url) != site or cancelled():
                                break
                            continue
                        response.raise_for_status()
                        if "html" not in response.headers.get("Content-Type", "").lower():
                            break
                        data = bytearray()
                        for block in response.iter_content(32768):
                            if cancelled():
                                return list(matches), pages, failures, False
                            data.extend(block)
                            if len(data) > 4 * 1024 * 1024:
                                raise ValueError("Page exceeds the HTML scan size limit.")
                        page = PageLinks()
                        page.feed(data.decode(response.encoding or "utf-8", errors="replace"))
                        base = urljoin(url, page.base or "")
                        for ref, navigable in page.links:
                            try:
                                link = urldefrag(urljoin(base, ref)).url
                                where = origin(link)
                            except ValueError:
                                continue
                            if where[0] not in ("http", "https") or not where[1]:
                                continue
                            path = unquote(urlsplit(link).path).lower()
                            if path.endswith(suffixes):
                                matches[link] = None
                                if len(matches) >= 10000:
                                    return list(matches), pages, failures, True
                            elif navigable and level < depth and where == site and link not in seen:
                                mime = mimetypes.guess_type(path)[0]
                                if mime is None or mime in ("text/html", "application/xhtml+xml"):
                                    seen.add(link)
                                    pending.append((link, level + 1))
                        break
            except (requests.RequestException, ValueError, LookupError) as exc:
                if pages == 1:
                    raise ValueError(f"Could not scan the starting page: {exc}") from exc
                failures += 1
    return list(matches), pages, failures, bool(pending)
