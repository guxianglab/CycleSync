"""Shared utilities for platform adapters."""

import logging
import os
import re
from datetime import datetime
from html.parser import HTMLParser
from typing import Iterator, List, Optional, Sequence, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() in ("script", "style"):
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            text = data.strip()
            if text:
                self._parts.append(text)

    def get_text(self) -> str:
        return " ".join(self._parts)


def html_to_text(page_html: str) -> str:
    """Extract visible text from HTML using Python stdlib html.parser."""
    if not page_html:
        return ""
    parser = _TextExtractor()
    parser.feed(page_html)
    parser.close()
    return parser.get_text()


def create_retry_session():
    """Create a requests.Session with retry adapter."""
    import requests
    from requests.adapters import HTTPAdapter, Retry

    session = requests.Session()
    retry = Retry(
        total=5,
        backoff_factor=0.3,
        status_forcelist=(500, 502, 504),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def batch_files(file_list: Sequence[T], batch_size: int) -> Iterator[Sequence[T]]:
    """Yield slices of file_list of size batch_size."""
    size = max(1, int(batch_size or 1))
    for i in range(0, len(file_list), size):
        yield file_list[i : i + size]


def extract_datetimes_from_text(text: str) -> List[datetime]:
    """Extract YYYY-MM-DD[ HH:MM[:SS]] timestamps from free-form text."""
    if not text:
        return []

    normalized = text.replace("\xa0", " ").replace("/", "-").replace(".", "-")
    normalized = normalized.replace("年", "-").replace("月", "-").replace("日", " ")
    normalized = re.sub(r"\s+", " ", normalized).strip()

    patterns = [
        (r"20\d{2}-\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}:\d{2}", "%Y-%m-%d %H:%M:%S"),
        (r"20\d{2}-\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}", "%Y-%m-%d %H:%M"),
        (r"20\d{2}-\d{1,2}-\d{1,2}", "%Y-%m-%d"),
    ]

    results: List[datetime] = []
    seen = set()
    for pattern, fmt in patterns:
        for match in re.findall(pattern, normalized):
            try:
                parsed = datetime.strptime(match, fmt)
                key = parsed.strftime("%Y-%m-%d %H:%M:%S")
                if key not in seen:
                    seen.add(key)
                    results.append(parsed)
            except Exception:
                continue
    return results


def parse_user_datetime(value: str) -> datetime:
    """Parse a user-supplied CLI datetime string."""
    text = (value or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError as exc:
        raise ValueError(f"无法解析时间格式: {value}（支持 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS）") from exc


def parse_activity_time_from_filename(filename: str) -> Optional[datetime]:
    """Extract activity start time from a OneLap/FIT filename."""
    name = os.path.basename(str(filename or ""))
    for match in re.findall(r"(?<!\d)(1[6-9]\d{8,12})(?!\d)", name):
        try:
            raw = int(match)
            timestamp = raw / 1000 if raw > 10**11 else raw
            dt = datetime.fromtimestamp(timestamp)
            if dt.year >= 2000:
                return dt
        except Exception:
            continue

    date_patterns = [
        r"(20\d{2})[-_](\d{2})[-_](\d{2})[-_](\d{2})[-_](\d{2})[-_](\d{2})",
        r"(20\d{2})[-_](\d{2})[-_](\d{2})",
    ]
    for pattern in date_patterns:
        match = re.search(pattern, name)
        if not match:
            continue
        try:
            parts = [int(part) for part in match.groups()]
            if len(parts) == 3:
                parts.extend([0, 0, 0])
            dt = datetime(*parts)
            if dt.year >= 2000:
                return dt
        except Exception:
            continue
    return None


def sanitize_filename_component(value: str) -> str:
    """Sanitize a string for safe cross-platform filename usage."""
    text = str(value or "").strip()
    if not text:
        return "unknown"
    text = re.sub(r'[<>:"/\\|?*]+', "-", text)
    text = re.sub(r"\s+", " ", text).strip().strip(".")
    return text or "unknown"
