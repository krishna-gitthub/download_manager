import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

TRANSIENT = {408, 429, 500, 502, 503, 504}


def http_date(text):
    try:
        date = parsedate_to_datetime(text)
        return date if date.tzinfo else date.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError, AttributeError):
        return None


def retry_delay(headers, attempt):
    value = headers.get("Retry-After", "").strip()
    if value.isascii() and value.isdecimal():
        return int(value[:12])
    date = http_date(value)
    if date:
        return max(0, (date - datetime.now(timezone.utc)).total_seconds())
    return min(30, 2 ** attempt)


class ServerCooldown(requests.HTTPError):
    def __init__(self, response, seconds):
        super().__init__(f"HTTP {response.status_code}. The server requested a wait of {seconds:.0f} seconds. "
                         "Resume after that interval.", response=response)


def describe_error(error):
    message = str(error).strip()
    if (re.search(r"\b429\b", message) and re.search(r"HTTP|Client Error|Too Many Requests", message, re.I)
            and "rate-limiting downloads" not in message):
        return "The site is rate-limiting downloads. Retry later.\n\n" + message
    return message
