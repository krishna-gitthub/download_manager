"""Keep URL userinfo in memory while retaining the public transfer address."""
import hashlib
import re
from urllib.parse import unquote

_AUTHORITY = re.compile(r"(?i)(\b(?:https?|ftps?|ftp\+tls)://)[^\s/?#\"<>]*@")


def public_url(text):
    return _AUTHORITY.sub(r"\1", text)


def has_credentials(url):
    return _AUTHORITY.match(url) is not None


def account_tag(url, task_id):
    match = _AUTHORITY.match(url)
    if match:
        userinfo = url[match.end(1):match.end() - 1]
        username = unquote(userinfo.partition(":")[0])
        return hashlib.sha256((task_id + "\0" + username).encode("utf-8", errors="surrogatepass")).hexdigest()
    return ""


def safe_record(record, task_id):
    # Also clean URLs embedded in error messages retained by older versions.
    result = {key: public_url(value) if isinstance(value, str) else value
              for key, value in record.items()}
    if isinstance(record.get("url"), str) and has_credentials(record["url"]):
        result["requires_credentials"] = True
        result["account_tag"] = account_tag(record["url"], str(task_id))
    return result
