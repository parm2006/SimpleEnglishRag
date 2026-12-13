import html
import ipaddress
import re
import socket
import urllib.parse
import uuid

import httpx

from ser.ingest.models import Document

_TAG_STRIP_RE = re.compile(
    r"<(script|style|nav|footer|header|aside|noscript|svg|form)[^>]*>.*?</\1>",
    re.DOTALL | re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_H2_RE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.IGNORECASE | re.DOTALL)
_H3_RE = re.compile(r"<h3[^>]*>(.*?)</h3>", re.IGNORECASE | re.DOTALL)
_P_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)

MAX_WEB_BYTES = 5 * 1024 * 1024  # 5 MB response cap
MAX_REDIRECTS = 5


def validate_public_url(url: str) -> None:
    """Blocks non-HTTP(S) URLs and private/loopback/link-local targets (SSRF guard)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Unsupported or invalid URL: {url}")

    host = parsed.hostname.strip("[]")
    if host.lower() in ("localhost", "ip6-localhost"):
        raise ValueError(f"Refusing to fetch private/loopback URL: {url}")

    try:
        addr_infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve hostname '{host}': {exc}") from None

    for info in addr_infos:
        ip_str = info[4][0].split("%")[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError(f"Refusing to fetch private/internal IP address ({ip_str}) for URL: {url}")


def extract_web_url(url: str) -> Document:
    """Fetches a public webpage safely (validating each redirect hop), strips boilerplate, and returns Markdown."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    }

    current_url = url
    chunks: list[bytes] = []
    encoding = "utf-8"

    for _ in range(MAX_REDIRECTS + 1):
        validate_public_url(current_url)
        with httpx.stream("GET", current_url, headers=headers, follow_redirects=False, timeout=15.0) as response:
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    raise ValueError(f"Redirect response missing Location header for {current_url}")
                current_url = urllib.parse.urljoin(current_url, location)
                continue

            response.raise_for_status()
            encoding = response.encoding or "utf-8"
            total_bytes = 0
            chunks = []
            for part in response.iter_bytes():
                total_bytes += len(part)
                if total_bytes > MAX_WEB_BYTES:
                    raise ValueError(f"Webpage exceeds maximum allowed size ({MAX_WEB_BYTES // (1024 * 1024)} MB).")
                chunks.append(part)
            break
    else:
        raise ValueError(f"Too many redirects (>{MAX_REDIRECTS}) for URL: {url}")

    raw_html = b"".join(chunks).decode(encoding, errors="replace")

    title_match = _TITLE_RE.search(raw_html)
    title = title_match.group(1).strip() if title_match else current_url

    cleaned = _TAG_STRIP_RE.sub("", raw_html)
    cleaned = _H1_RE.sub(r"\n# \1\n", cleaned)
    cleaned = _H2_RE.sub(r"\n## \1\n", cleaned)
    cleaned = _H3_RE.sub(r"\n### \1\n", cleaned)
    cleaned = _P_RE.sub(r"\n\1\n", cleaned)
    cleaned = _BR_RE.sub("\n", cleaned)

    plain_text = _HTML_TAG_RE.sub(" ", cleaned)
    decoded = html.unescape(plain_text)
    lines = [line.strip() for line in decoded.splitlines()]
    prose = "\n".join(line for line in lines if line)

    final_text = f"# {title}\n\n{prose}" if prose else ""
    page_id = str(uuid.uuid5(uuid.NAMESPACE_URL, url))

    return Document(
        page_id=page_id,
        title=title,
        url=url,
        text=final_text,
        source_type="web",
    )
